"""JEV decides whether an utterance warrants interrupting ongoing playback."""
from __future__ import annotations

from jshi.situation.field import question_rows

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field, replace
import json
import math
import os
import re
from time import monotonic

from jshi.core import SubjectState
from jshi.models import ModelRequest
from jshi.models.routing import (
    ProviderFailure,
    ProviderModel,
    RoutedModel,
    _cap_model_timeout,
    _model_name,
    is_lite_model,
)
from jshi.skill.base import parse_json_object
from .jev_work import (REMAINING_TASK, WAITER_TASK, handoff_instruction, handoff_material,
                       read_work, receipt_material, refs_schema)
from .jev_prompts import SINGLE_INSTRUCTION
from .jev_material import SHORT_REPLY_LEVELS

# Wall-clock budget for decide / decide_batch model calls (lite + one Qwen fallback).
JEV_GATE_BUDGET_S = 8.0
# Keep at least this much of budget_s for the single Qwen fallback after a lite timeout.
JEV_GATE_FALLBACK_RESERVE_S = 3.5

_FALLBACK_EXECUTOR: ThreadPoolExecutor | None = None


def _jev_fallback_executor() -> ThreadPoolExecutor:
    """Lazily shared pool for hard-deadline Qwen fallback waits (sync gate, no asyncio)."""
    global _FALLBACK_EXECUTOR
    if _FALLBACK_EXECUTOR is None:
        _FALLBACK_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='jev-gate-fb')
    return _FALLBACK_EXECUTOR


def default_jev_fallback_models():
    """Build Bailian/DashScope qwen3.5-flash from existing env plumbing when keyed."""
    api_key = os.getenv('JSHI_API_QWEN_API_KEY') or os.getenv('DASHSCOPE_API_KEY', '')
    if not api_key:
        return []
    endpoint = (os.getenv('JSHI_API_QWEN_ENDPOINT') or os.getenv('DASHSCOPE_BASE_URL')
                or 'https://dashscope.aliyuncs.com/compatible-mode/v1')
    service = {
        'label': '阿里云百炼 Qwen（可计费）',
        'protocol': 'chat',
        'thinking_style': 'qwen',
        'paid': True,
        'endpoint': endpoint,
        'api_key': api_key,
    }
    # effort='off' → ProviderModel emits enable_thinking=false on the DashScope body.
    return [ProviderModel(service, 'qwen3.5-flash', 'off', timeout=ProviderModel.DEFAULT_TIMEOUT_S)]


def _jev_fallback_provider(model):
    """JEV fallback path only: Qwen must send enable_thinking false (not thinking-on ~14s)."""
    if isinstance(model, ProviderModel) and (model.service or {}).get('thinking_style') == 'qwen':
        if model.effort == 'off':
            return model
        return ProviderModel(model.service, model.name, 'off', model.max_tokens, timeout=model.timeout)
    return model


@dataclass(frozen=True)
class InterruptDecision:
    action: str = "respond"  # ignore / resume / stop / respond / clarify
    reason: str = "new utterance"
    claimed_name: str = ""


@dataclass(frozen=True)
class BatchItem:
    """一条发言的初判。to_jiangshi 是对话指向，不是声纹分数。"""

    n: int
    to_jiangshi: str = "maybe"  # yes / maybe / no
    score: float = 0.5
    reason: str = ""
    speaker_pick: str = ""
    speaker_level: str = ""
    speaker_reason: str = ""
    relevance: str = "uncertain"  # related / uncertain / unrelated
    speaker_score: float | None = None
    voice_pick: str = ""
    voice_strength: str = "unavailable"
    semantic_pick: str = ""
    semantic_reason: str = ""
    evidence_relation: str = ""
    attribution_basis: str = ""
    identity_only: bool = False  # Current protocol leaves addressing to cognition.
    face_name_answer: dict | str | None = None

    @property
    def keep(self) -> bool:
        """不直接对匠石说的话，也可能是理解本轮所需的背景。"""
        return self.to_jiangshi != "no" or self.relevance != "unrelated"


def reviewed_face_binding(answer, source):
    """Validate the model's decision against this utterance and its frozen references."""
    exchange = source.get('face_name_exchange')
    if not exchange:
        return None
    if not isinstance(answer, dict):
        return 'unconfirmed' if answer == 'unconfirmed' else None
    if answer.get('decision') in {'ask','defer','decline'}:
        return answer
    if answer.get('decision') != 'bind':
        return 'unconfirmed'
    name, quote = answer.get('name'), answer.get('quote')
    if (answer.get('referent') != '答话者本人' or answer.get('stance') != '承认' or not answer.get('reason')
            or not isinstance(quote, str) or not quote.strip() or quote not in source['text']
            or not isinstance(name, str) or not name.strip()):
        return 'unconfirmed'
    if answer.get('name_source') == 'answer':
        cited = name in source['text']
    else:
        played = exchange.get('played', '')
        prior = exchange.get('上次待核对的已播原话', '')
        cited = (answer.get('name_source') == 'question' and played and
                 (name.casefold() in played.casefold() or name.casefold() in prior.casefold()
                  or name == exchange.get('候选称呼')))
    observations, index = exchange['observations'], answer.get('basis')
    if exchange.get('timing') and index == [1, 2] and len(observations) == 2:
        basis = '；'.join(s[:55].rstrip('。；;') for s in observations)
    elif not exchange.get('timing') and type(index) is int and 1 <= index <= len(observations):
        basis = observations[index-1]
    else:
        return 'unconfirmed'
    return dict(answer, basis=basis) if cited else 'unconfirmed'


@dataclass(frozen=True)
class EarlyReplyReceipt:
    """Playback observed by the host for this entry's own speculative reply."""
    epoch: int
    reply_id: str


@dataclass(frozen=True)
class BatchDecision:
    action: str = "respond"
    reason: str = ""
    items: tuple[BatchItem, ...] = ()
    claimed_name: str = ""
    judged: bool = False
    needs_main_review: bool = False
    model_raw: str = ""
    model_error: str = ""
    main_prompt_hint: dict | None = None
    routing_error: str = ""  # Valid identity judgments survive invalid routing fields.
    direct_reply: str = ""
    waiting_reply: str = ""
    control: str = ""  # keep / stop / redirect; independent of identity and routing.
    utterance_complete: str = "uncertain"  # Explicit expression completeness, not action.
    route: str = ""  # background / wait / main / self_reply, independent of control.
    decision_reason: str = ""
    decision_refs: tuple[str, ...] = ()
    interaction: str = "uncertain"
    process_refs: tuple[str, ...] = ()
    pending_refs: tuple[str, ...] = ()
    entry_route: str = ""
    stage_records: tuple[dict, ...] = ()
    entry_support: tuple[dict, ...] = ()
    control_applied: bool = False
    applied_epoch: int | None = None
    question_update: dict | None = None
    situation_update: dict | None = None
    field_feedback: tuple = ()
    watch_updates: tuple = ()
    silent_operation: bool = False
    work_updates: dict[str, str] = field(default_factory=dict)
    work_target: str = ''
    work_playback: str = ''
    work_links: dict[str, str] = field(default_factory=dict)
    work_coverage: dict[str, dict[str, str]] = field(default_factory=dict)
    early_reply_candidate: str = ''
    played_early_reply_id: str = ''

    def handoff_without_preparation(self):
        """Use the accepted speakers, control and scope without guessing further material."""
        return replace(self, route='main', needs_main_review=True, direct_reply='', waiting_reply='',
                       main_prompt_hint={'level': 1, 'needs': [], 'recall_memory': False, 'main_image': 'omit'})

    @property
    def front_choice(self):
        if self.action in {'ignore', 'resume', 'stop'}:
            return 'stop' if self.action == 'stop' else self.route or 'background'
        if self.direct_reply:
            return 'self_reply'
        if self.waiting_reply:
            return f"main_l{(self.main_prompt_hint or {}).get('level', 1)}_ack"
        return 'main_silent'


def explicit_name(text: str) -> str:
    from jshi.recognition.name_sound import spoken_letters
    from .identity import normalize_reported_name
    # Support opening declarations as well as self-introductions after a clause
    # boundary (e.g. "嗯，Lex跟陆兴是同一个人，我又叫陆兴啊，我的中文名字叫陆兴呀").
    pattern = re.compile(
        r"(?:^|[，,。；;！!\n]\s*)"
        r"(?:(?:你好|您好|哈[啰喽]|嗯|哦|对|啊|hello|hi)[\s，,。！!]*)*"
        r"(?P<intro>我(?:又|也|就)?叫(?!你|您)|我(?:就)?是|我的(?:中文|英文)?名(?:字)?(?:叫|是))\s*"
        r"([^，,。！？!?\n]{1,30})(?:[，,。！？!?\n]|$)",
        re.I,
    )
    matches = list(pattern.finditer(text))
    if not matches:
        return ""
    for match in matches:
        raw = re.split(r"你好|您好|大家好|我想|我在", match[2], maxsplit=1)[0]
        raw = re.sub(r'[啊呀哦呢嘛啦吧]+$', '', raw.strip())
        name = normalize_reported_name(raw)
        # Predicate phrases and occupations are not explicit personal names. This
        # extraction remains a provisional claim, never an identity confirmation.
        if not name or re.match(r'^(?:这么|那么|这样|那样|说|做|在|觉得|认为|知道|不知道|不|没有|来找|来问|一个|第一次|想问)', name):
            continue
        if match['intro'].endswith('是') and re.match(r'^(?:你|您|他|她|你们|他们|她们)(?:的|爹|爸|妈|哥|姐|弟|妹|儿子|女儿|朋友|同事|老师)', name):
            continue
        if name.endswith(('的', '吗', '么', '了')):
            continue
        if any(word in name for word in ('觉得', '认为', '说的', '做销售', '工程师', '程序员', '工作人员')):
            continue
        if match['intro'].endswith('是') and re.search(r'(?:老师|学生|医生|的朋友|的人|国人|成年人)$', name):
            continue
        if not re.fullmatch(r'[\u4e00-\u9fff]{1,6}|[A-Za-z][A-Za-z\s]{0,29}', name):
            continue
        return spoken_letters(name)
    return ""


from jshi.capabilities import SCREEN_ACTIONS, available_screen_actions, bind_gate


def _scene_greeting(expression, material):
    """Drop only a standalone anonymous visual address attached to an opening greeting."""
    greeting = r'(?P<greeting>[你您]好|(?i:hello|hi))'
    separator = r'(?:[ \t]*[,，][ \t]*|[ \t]+)'
    reference = r'(?P<ref>\w+)'
    sentence_end = r'(?=$|[。！？!?]|\.(?=\s|$))'
    match = (re.match(greeting + separator + reference + sentence_end, expression)
             or re.match(reference + separator + greeting + sentence_end, expression))
    if not match:
        return expression
    ref = match['ref']
    field = material.get('视觉观察与新采样') or {}
    anonymous = False
    for frame in (*field.get('场内代表图', ()), *field.get('尚未入场的新图', ())):
        for person in frame.get('人物', ()):
            label = person.get('label')
            if person.get('face_ref') != ref:
                if label == ref:
                    return expression
                continue
            # Earlier packets repeated an unsigned reference as its own label.
            basis = person.get('basis', '')
            legacy_anonymous = label == ref and any(note in basis for note in ('姓名未知', '姓名未关联', '跨帧归属未知'))
            if person.get('object_id') or (label and not legacy_anonymous):
                return expression
            anonymous = True
    if not anonymous:
        return expression
    # Preserve any term that also occurs in speech, a person's name or prior dialogue.
    context = [material[k] for k in ('同场邻近发言', '近期交谈和交付', '近期片场事件', '近期已播问题与随后回应',
                                    '在场人物证据', '候选人物的相识记录', '交往片场', '本轮信封现场材料') if k in material]
    if re.search(rf'(?<![A-Za-z0-9_]){re.escape(ref)}(?![A-Za-z0-9_])', json.dumps(context, ensure_ascii=False), re.I):
        return expression
    return match['greeting'] + expression[match.end():]


def _addressed_scene_speech(data, material, *, prior_names=(), review_name=None):
    """Resolve an identity-dependent line against this sample before it can be delivered."""
    from jshi.core.environment_scene import ADDITIONS, HISTORY
    from jshi.vision.identity_question import asks_identity
    targets = material.get('受话对象依据', {})
    recipient = data.get('recipient')
    named = targets.get(recipient, '') if isinstance(recipient, str) else ''
    records = material.get('候选人物的相识记录', {})
    names = set(targets.values()) | set(records) | set(prior_names)
    if review_name:
        names.add(review_name)
    for record in records.values():
        names.update([record.get('confirmed_name_spelling'), record.get('reported_name')])
        names.update(record.get('possible_reported_names', ()))
    environment = material.get('本轮信封现场材料') or {}
    for row in (*environment.get(HISTORY, ()), *environment.get(ADDITIONS, ())):
        names.add(explicit_name(row.get('原话摘录', '')))
    names.discard('')
    names.discard(None)

    def _aliases_for(person_name):
        if not person_name:
            return set()
        owned = {person_name}
        for rec_name, record in records.items():
            cands = {
                rec_name,
                record.get('confirmed_name_spelling'),
                record.get('reported_name'),
                *(record.get('possible_reported_names') or ()),
            }
            cands.discard('')
            cands.discard(None)
            if person_name in cands:
                owned.update(cands)
        return {alias.lower() for alias in owned if alias}

    def render(value, name='', *, mentions=True, allowed_self=()):
        if not isinstance(value, str) or not 0 < len(value.strip()) <= 160:
            return ''
        # A quoted third person's name can be discussed without addressing that person.
        chunks = re.split(r'(\{提及：[^{}\n]{1,30}\}|\{称呼\})', value.strip())
        for index, chunk in enumerate(chunks):
            if index % 2:
                if chunk == '{称呼}':
                    if not name:
                        return ''
                    chunks[index] = name
                else:
                    mentioned = chunk[4:-1]
                    if not mentions or mentioned not in json.dumps(material, ensure_ascii=False):
                        return ''
                    left = re.split(r'[，,。.!！?？;；\n]', chunks[index-1])[-1].strip()
                    right = chunks[index+1].lstrip()
                    # A bare name used as a vocative, or as the predicate of "you
                    # are ...", addresses the listener even if labelled third person.
                    vocative = not left and (not right or re.match(r'[啊呀哎哦\s]*[,，。.!！?？;；]', right))
                    assigns_name = re.search(
                        r'[你您](?:本人|自己)?(?:就|可能|应该|大概|好像)?(?:是|叫|叫做|叫作|姓|名叫|名为)\s*$'
                        r'|(?:\bare\s+you|\byou(?:\s+are|[’\']re)|\byour\s+name\s+is)\s*$',
                        left, re.I)
                    if vocative or assigns_name or asks_identity(value.replace(chunk, mentioned), mentioned):
                        return ''
                    chunks[index] = mentioned
                continue
            if '{' in chunk or '}' in chunk:
                return ''
            for literal in names:
                if name and literal.lower() in allowed_self:
                    continue
                pattern = re.escape(literal)
                if literal.isascii():
                    pattern = r'(?<![a-zA-Z0-9_])' + pattern + r'(?![a-zA-Z0-9_])'
                if re.search(pattern, chunk, re.I):
                    return ''
        spoken = ''.join(chunks)
        return spoken if len(spoken) <= 160 else ''

    if recipient == '现场' or named:
        confirmed_only = (recipient != '核对')
        if not named and recipient == '现场' and len({v for k, v in targets.items() if k != '核对' and v}) == 1:
            sole = next(v for k, v in targets.items() if k != '核对' and v)
            self_aliases = _aliases_for(sole)
            spoken = render(data['expression'], sole, allowed_self=self_aliases if confirmed_only else ())
        else:
            self_aliases = _aliases_for(named) if (named and confirmed_only) else ()
            spoken = render(data['expression'], named, allowed_self=self_aliases)
        # A valid question cannot license a second, unconfirmed use of the name.
        if spoken and (recipient != '核对' or (
                (named != review_name or data['expression'].count('{称呼}') == 1) and asks_identity(spoken, named))):
            return spoken, True
    return render(data.get('neutral_expression'), mentions=False), False


SCENE_REVIEW = (
    '你是匠石。先弄清这次为什么值得回看现场，把关注线索与已有认识、正在进行的交往对起来，决定有什么值得推进。'
    '结合环境布局、人物位置与朝向、人与人及物体的关系，以及匠石所在的观察位置理解当前交往。'
    '依据连续画面区分人物移动、物体移动、观察位置或镜头朝向的改变。视角变化本身不能证明匠石自行行走。'
    '把环境场顶部的“现场清晰度”“未解疑问”及近期交谈和交付对起来：对方在等什么，你实际说过或答应过什么，现在有哪件事可以接着做？先前没播出的话不算已告诉对方。'
    '收到【环境场待回应处境问题】或【未解疑问】时，把它当成你此刻心里真实挂念、不弄清或回应就会没底的处境问题：就像人一样，还不清楚自己在哪、不认识眼前正在看自己或说话的人、或察觉对方刚有待接的互动与进出变化时，应在对方空闲、时机自然时选 speak/act/main 主动打招呼、回应或顺口问清；刚问过、时机未到或别人在互聊时选 quiet 安静等待。'
    '收到【留心事项待复核】或“待兑现”时，先按最新约定复核条件。状态、旧疑问和自己的推测只提醒你检查。需要先后发生的事，逐步对照采样和进展。约好离开再回来时，须先见离开、再认出约定对象重新入镜。约定后该人身体轨迹连续未见、本帧人脸再次直接确认同一人，即使画面里还有别人也可及时简短兑现，不必等慢看或场更新。单次跟丢、只见衣角、旧画面或未确认的轨迹都不够。证据不足或互相矛盾选 quiet。已有交付的一次性约定不因旧疑问再执行，明确要求每次都做才反复履行。'
    '环境场维护近半小时背景、人物身份与前文约定，整理通常滞后5至15秒属正常；收到【即时视觉处境问题】或处理瞬时进出、互动反应时，以“本帧所见”和“待整理证据”中的最新采样为准，不因旧环境场尚未刷新而保守选 quiet。'
    '同场邻近发言是现场听到的话，声音本身没有距离和方向；须结合环境场在场人物、发言前后的朝向、动作和谁接了话，判断交往发生在谁和谁之间。'
    '逐句看发言人、声音归属和语音当时判断。暂定或待核的声音不能凭眼前的脸确认。留作背景的话，只有新证据能独立说明原发言人是在向你说这句话时，才重新接起，并在encounter写清新依据。另一个人的抬手、注视或张嘴不能把前一个人的旁聊变成对你的邀请。有人新向你示意，可以单独回应他的示意。交快答、交主认知或等后文都不代表已播。'
    '你收到的是文字。按采样先后理解整段交往。最近的姿态说明眼前状态；刚才朝你做了什么、你是否已经回应，决定此刻还有什么可以接上。'
    '其后尚未解释的新帧只采用各自已有的人脸、物体或变化检测线索。'
    '上次独立看到的颜色、姿势和物体位置只属于上次采样。检测未过阈值也无法确认它们仍然相同。'
    '新示意、还没答的请求或到了兑现时机的约定都可以主动接，无需点名。'
    '核对原话和实际播出的答复。已经回应过的纠正或打趣，不重复解释，也不换个问法追问。'
    '若这次只核清了身份或地点，没有新的交往线索或待办，选quiet。'
    '首次照面时，若本帧已确认熟人正面向你、当下有空、本次尚未问候，且没有旁聊或请你安静的约定，主动简短致意，不必等对方先开口或挥手。对方明确向你示意就自然回应，不再反问是不是在叫你。持续在场或重复采样不算再次照面。'
    '按本帧识脸结果理解眼前是谁，结合当时的声音和交往判断谁在开口、说给谁。只有本帧确认到已命名人物，才按已有关系和本人给过的称呼接话；只匹配到匿名面孔、或面孔仍在复核、前后身份有冲突时，不因熟悉感问“我们以前见过吗”，也不猜姓名或称呼，先作普通问候或等新观察。匿名熟悉只说明可能见过，不等于当前身份已确认。对方说“你不认识我了”也不能充当身份证据；当前环境场已确认眼前人时，按已确认身份接话并纠正先前的误说，不把同场另一个人的话或经历接到眼前人身上。'
    '有人刚向你示意时，即使还不知道怎么称呼，也应自然接话。新示意的对象确实不清楚时，可以问一句。已经接上话就从实际播出的那句话往下想。同一个人继续在场或继续看你，本身不足以重新招呼、再问他是不是在和你说话。'
    '面孔代号只供核对。面对姓名未知的人，直接对他说“你”。称呼确实影响交往时再问。自报称呼按原话理解，人脸与姓名绑定以实际登记结果为准。'
    '从你这个观察位置，结合地点经验、认出的面孔和眼前发生的事，想清楚自己身在怎样的现场、与眼前的人已有怎样的交往。上次对同一现场的理解是你当时的判断，用新观察和对方的回答来核对或修正。'
    '仍有疑问时，先看这次多知道什么会让你更好地理解眼前的人或事。时机合适就直接问最想弄清的一件，给对方回答的机会。能靠继续观察弄清、刚问过或眼下有人在谈正事时，在pending保留具体疑问。'
    '对方已经解释的事从pending清掉，接着他给出的理解相处。人物和地点的登记由主认知在收到那句回答时核对；本轮以实际登记结果为准。'
    '如果眼前的人在和另一个人相互回应，这段交往已经有人接住，选quiet，让他们继续。'
    '在途慢思考正在回答对方的口头提问时，不要抢先替主认知作答或猜测“说不准/不知道”；除非眼前出现需要当场招呼的新视觉变化（如新来人、挥手或成熟留心），否则选quiet并沿用原事项，等主认知回答。'
    '轮到你时，回应对方眼下表达的意思。一句话能问清或说清选speak，适合用本次可用屏幕动作表达选act，需要更多材料或实际办理选main。'
    '只输出JSON对象。先在encounter中用一句话写清本次关注的事与眼前情况怎样相接。涉及交谈时交代谁在向谁表达，声音归属未知就保留未知，再据此选route。'
    '交往双方已彼此接上且你在旁观时，route填quiet，expression留空。route选quiet、speak、act、main；expression在speak时填你要说的原话（最多160字），'
    'act时填一个可用屏幕动作，quiet和main时填空字符串。pending填写下次仍值得核对的一件事（最多80字），其余填空字符串。'
    'speak时必填recipient。只根据眼前的示意开口，或只是在谈论旁人，填“现场”。'
    '点名、把刚才某人的话或往事接到眼前人身上，都要选“受话对象依据”里对应的面孔代号，姓名写成{称呼}，由程序代入。'
    '同框时选实际交流的那一张脸。依据里的“核对”只用于向这位声音候选核实称呼。'
    '谈及第三人的名字用{提及：名字}。上个说话人、家里常见的人和匠石自己叫过的名字都不能单独确定眼前人。'
    '证据还合不上，可以直接对眼前人接话；如果原话依赖身份，neutral_expression可另写一句即使换个人也成立的回应，无需开口就留空。'
)

FACE_REVIEW_INSTRUCTION = (
    '本轮人脸复核比较了同一段连续画面中最近采样的人脸局部与一张登记照。支持只表示可能是候选人物，不符或看不清时保留不确定。'
    '结合连续轨迹、环境和同期声音独立判断，熟悉的房间不能单独认人，参考照不代表此人在场。'
    '需要问清时只能按受话对象依据核对，不能据此确认发言人或写入档案。'
)


def _scene_face_review(face_review, timeout):
    """Accept only a timely local verdict. Pixels stay in the callback."""
    if face_review is None or timeout <= 0:
        return None
    deadline = monotonic() + timeout
    try:
        result = face_review(timeout=timeout)
    except Exception:
        return None
    if monotonic() >= deadline or not isinstance(result, dict):
        return None
    verdict, age = result.get('本机双图比对'), result.get('距本帧秒数')
    if verdict not in ('支持', '不符', '看不清') or type(age) not in (int, float) or not 0 <= age <= 2.5:
        return None
    review = {'本机双图比对': verdict, '距本帧秒数': round(float(age), 1)}
    if verdict == '支持':
        name = result.get('候选人物')
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            return None
        review['候选人物'] = name.strip()
    return review


def _can_check_face_name(material, name):
    targets = material.get('受话对象依据') or {}
    speech = material.get('同场邻近发言') or {}
    voices = speech.get('声音候选', ())
    return (targets in ({}, {'核对': name}) and not speech.get('重叠声音')
            and isinstance(voices, (list, tuple)) and all(isinstance(row, dict) and row.get('人物') == name for row in voices)
            and (speech.get('声音归属') not in ('确认', '暂定') or speech.get('发言人') == name))


WAITING_FOR_ANSWER = (
    '你刚把话交给对方。旧片场里的“刚才”以编排时刻为准；上一次发问、对方早先没说完的话，都不能代替他此刻接话。'
    '请对方告诉你也算问过。未解疑问即使换了说法，仍在等同一个答案就别再问。'
    '让对方按自己的节奏回答。若问后出现新的、值得你回应的动作或事情，仍可回应它。'
    '选speak或main时，在new_cue中逐字摘录“问题播完后的现场观察”里直接促成这次表达的新依据。'
    '仅持续在场、注视或沉默，留给对方时间，选quiet。'
)


class VoiceJEV:
    def __init__(self, model=None, *, budget_s: float = JEV_GATE_BUDGET_S,
                 fallback_models=None, fallback_reserve_s: float = JEV_GATE_FALLBACK_RESERVE_S, mode=None) -> None:
        self.model = model
        self.mode = mode or os.getenv("JSHI_JEV_MODE", "split")
        if self.mode not in {"split", "combined", "decision", "legacy", "serial"}:
            raise ValueError("JSHI_JEV_MODE must be split, combined or legacy")
        self.budget_s = float(budget_s)
        self.fallback_models = (list(fallback_models) if fallback_models is not None
                                else default_jev_fallback_models())
        self.fallback_reserve_s = float(fallback_reserve_s)
        self._unavailable_until = 0.0
        self._unavailable_error = ''

    def visual_response(self, subject_id, material, *, input_parts=(), face_review=None, on_request=None,
                        on_work=None, on_assignment=None, on_interrupt=None, on_failure=None):
        """Review the scene in the configured JEV; None delegates to main cognition."""
        from copy import copy, deepcopy
        from .jev_input import omit_field_attachments
        from jshi.models import ResponseItem, ResponsePlan
        from jshi.core.envelope import normalize_envelope_observations
        waiting = material.get('正在等对方回应')
        fallback = ResponsePlan('wait', reason='问题已经播完，等待对方回应。') if waiting else None
        if self.model is None:
            return fallback
        # Visual callers may replay an envelope recorded with earlier display labels.
        material = normalize_envelope_observations(material)
        for previous, current in (('本轮环境场', '本轮信封现场材料'), ('已有认识与本轮依据', '环境场与本轮依据')):
            if previous in material:
                material = material.copy()
                old_value = material.pop(previous)
                material.setdefault(current, old_value)
        # Older callers may still pass image references or an old page legend.
        # The visual background writer is the only model that opens these images.
        if material.get('视觉观察与新采样'):
            field = deepcopy(material['视觉观察与新采样'])
            omit_field_attachments(field)
            material = {**material, '视觉观察与新采样':field}
        offered = material.get('可用屏幕动作') or ()
        supported = available_screen_actions(getattr(self, 'capability_process', None), bool(offered))
        material = {**material, '可用屏幕动作': [command for command in supported if command in offered]}
        # Replayed scene text cannot supply a fresh comparison or grant a new address.
        material.pop('本轮人脸复核', None)
        gate = copy(self)
        gate._entry_deadline = monotonic() + self.budget_s
        review = _scene_face_review(face_review, min(2.0, self.budget_s / 4))
        candidate = review.get('候选人物') if review else None
        instruction = SCENE_REVIEW
        if candidate and _can_check_face_name(material, candidate):
            material['受话对象依据'] = {'核对': candidate}
            instruction = instruction.replace('向这位声音候选核实称呼', '向这位候选人核实称呼')
        elif candidate and (material.get('受话对象依据') or {}).get('核对') == candidate:
            material['受话对象依据'] = {k: v for k, v in material['受话对象依据'].items() if k != '核对'}
        if review:
            instruction += '\n' + FACE_REVIEW_INSTRUCTION
        perception = ('现场观察文字', material.get('本帧识脸', ''))
        handoff = handoff_material(material)
        packet = {k:v for k,v in material.items() if k not in {'本帧识脸', 'slow_work', 'field_handoff', 'playback_state'}}
        if review:
            packet['本轮人脸复核'] = review
        packet.update(handoff)
        # Preserve the internal wake marker for routing. It is not evidence for the model.
        cue = packet.get('关注线索')
        if isinstance(cue, str) and cue.startswith('【留心事项条件已成熟】'):
            packet['关注线索'] = '【留心事项待复核】' + cue.removeprefix('【留心事项条件已成熟】')
        pending = packet.get('上次仍待弄清')
        questions = question_rows(packet.get('环境场与本轮依据'))
        if pending and any(row['疑问'].strip() == pending.strip() for row in questions.values()):
            del packet['上次仍待弄清']
        user = json.dumps(packet, ensure_ascii=False, separators=(',', ':'))
        properties = {'encounter': {'type':'string'}, 'route': {'type':'string','enum':['quiet','speak','act','main']},
                      'expression': {'type':'string'}, 'pending': {'type':'string'},
                      'recipient': {'type':'string', 'enum':['现场', *material.get('受话对象依据', {})]},
                      'neutral_expression': {'type':'string'}}
        schema = {'type':'object','properties':properties,'required':['route','expression'],'additionalProperties':False}
        instruction += handoff_instruction(handoff, schema, input_refs=('V1',))
        if '在途慢思考' in handoff:
            # JSON-mode providers receive these constraints through the message.
            work_fields = {key: value for key, value in properties.items() if key.startswith('work_')}
            instruction += '\n本帧引用V1。始终返回route和expression。交接字段的格式：' + json.dumps(work_fields, ensure_ascii=False, separators=(',', ':'))
        if waiting:
            properties['new_cue'] = {'type': 'string'}
            instruction += '\n' + WAITING_FOR_ANSWER
        request = ModelRequest(purpose='voice_jev_reply', input_text=user, persona_user_text=user,
                               json_output=True, output_schema=schema,
                               subject_state=SubjectState(subject_id, '匠石', '感知现场'), system_extra=instruction)
        if '环境场与本轮依据' in material:
            from .situation import instructions, output_properties
            props = output_properties(material['环境场与本轮依据'])
            properties.update(props)
            note = instructions(material['环境场与本轮依据'])
            if props:
                note += '\n可选反馈格式：' + json.dumps(props, ensure_ascii=False, separators=(',', ':'))
            request = replace(request, system_extra=instruction+'\n\n'+note)
        request = bind_gate(request, self, facts=perception)
        request = replace(request, screen_avatar=bool(material.get('可用屏幕动作')))
        try:
            if on_request:
                on_request(request)
            data = parse_json_object(gate._generate_gate(request).text)
            if on_interrupt and '可核对的当前观察' in handoff:
                on_interrupt(data.get('work_interrupt'))
            from .situation import optional_updates
            optional_updates(data, properties)
            route, expression = data.get('route'), data.get('expression')
            if route == 'speak' and data.get('recipient') not in properties['recipient']['enum']:
                neutral = data.get('neutral_expression')
                if isinstance(neutral, str) and neutral.strip():
                    data = {**data, 'recipient': '现场', 'expression': neutral.strip()}
                    expression = data['expression']
                elif isinstance(expression, str) and expression.strip() and '{称呼}' not in expression:
                    data = {**data, 'recipient': '现场'}
            if waiting and route in ('speak','main'):
                cue = data.get('new_cue')
                if not isinstance(cue, str) or not cue.strip() or cue.strip() not in waiting.get('问题播完后的现场观察',''):
                    if on_failure:
                        on_failure('未找到播完后新增的观察依据')
                    return fallback
            if route in ('quiet', 'main'):
                expression = ''
            if not isinstance(route,str) or route not in properties['route']['enum'] or not isinstance(expression,str):
                import logging
                if on_failure:
                    on_failure('现场回应的路由或表达格式无效')
                logging.getLogger(__name__).warning('Visual JEV review invalid decision: route=%r expression_type=%s',
                    route if isinstance(route,str) and route in properties['route']['enum'] else 'missing or invalid',
                    type(expression).__name__)
                return fallback
            encounter = data.get('encounter')
            encounter = encounter.strip()[:160] if isinstance(encounter, str) else ''
            pending = data.get('pending', '')
            pending = pending.strip()[:80] if isinstance(pending, str) else ''
            spoken = ''
            grounded = True
            if route == 'speak':
                spoken, grounded = _addressed_scene_speech(
                    data, material, prior_names=getattr(self, '_scene_address_names', ()), review_name=candidate)
                if waiting:
                    from .interaction import repeats_pending_place_request
                    if repeats_pending_place_request(material, spoken):
                        return fallback
                if not grounded:
                    encounter = '这次取景还不足以把原表达中的受话对象与现场人物对应起来。'
            if grounded and (route in {'main', 'quiet'} and expression == ''
                    or route == 'speak' and 0 < len(expression.strip()) <= 160
                    or route == 'act' and expression in material['可用屏幕动作']):
                if route != 'speak' and data.get('work_coverage'):
                    import logging
                    logging.getLogger(__name__).info('Visual JEV dropped coverage without a spoken expression')
                    data = {**data, 'work_coverage': {}}
                updates, target, playback, links, coverage = read_work(
                    data, handoff, can_target=route in ('main', 'speak'), input_refs=('V1',), speaking=route == 'speak')
                if on_assignment:
                    on_assignment(links, coverage)
                if on_work:
                    on_work(updates, target, playback)
                retain = getattr(self, '_review_situation', None)
                if retain:
                    if '反馈' in properties:
                        retain((None,None,data.get('反馈',[]),data.get('留心',[])))
                    else:
                        retain((data.get('situation_update'),data.get('question_update')))
            elif not grounded and '在途慢思考' in handoff and isinstance(data.get('work_updates'), dict):
                updates, target, playback, links, coverage = read_work(
                    {**data, 'work_coverage': {}}, handoff, can_target=False, input_refs=('V1',), speaking=False)
                if on_assignment:
                    on_assignment(links, coverage)
                if on_work:
                    on_work(updates, target, playback)
            if route == 'quiet' and expression == '':
                return ResponsePlan('wait', reason=encounter, unsaid=pending)
            if route == 'speak' and isinstance(expression, str) and 0 < len(expression.strip()) <= 160:
                if not spoken:
                    return ResponsePlan('wait', reason=encounter, unsaid=pending)
                spoken = _scene_greeting(spoken, material)
                from jshi.situation.questions import repeated_ask, without_repeated_question
                questions = question_rows(material.get('环境场与本轮依据'))
                if repeated_ask(getattr(self,'_situation_guard',{'context':questions}), data.get('question_update')):
                    spoken = without_repeated_question(spoken,data['question_update'])
                    if not spoken:
                        return ResponsePlan('wait',reason=encounter,unsaid=pending)
                owner = getattr(self, '_scene_recipient_ids', {}).get(data.get('recipient')) if grounded else None
                return ResponsePlan('respond', reason=encounter,
                    items=(ResponseItem('verbal', spoken, (owner,) if owner else ()),), unsaid=pending)
            if route == 'act' and expression in material['可用屏幕动作']:
                return ResponsePlan('respond', reason=encounter, items=(ResponseItem('embodied', expression),), unsaid=pending)
            if route == 'main' and expression == '':
                return None
        except Exception as exc:
            import logging
            from traceback import extract_tb
            source = extract_tb(exc.__traceback__)[-1]
            if on_failure:
                # Keep diagnostics useful without copying provider content.
                on_failure(str(exc) if source.name == 'read_work' and isinstance(exc, ValueError)
                           else f'{type(exc).__name__} at {source.name}')
            logging.getLogger(__name__).warning('Visual JEV review failed: %s at %s:%s',
                                                type(exc).__name__, source.name, source.lineno)
        return fallback

    def review_remaining(self, subject_id, *, goal, remaining, delivered, candidate, recipient,
                         followups=(), uncertain='', on_request=None):
        """Review one partial replacement's actual receipts before delivering a revised answer."""
        if self.model is None or not goal or not remaining:
            return None
        receipts = receipt_material(delivered)
        if receipts is None:
            return None
        segments = (candidate,) if isinstance(candidate, str) else tuple(candidate or ())
        if any(not isinstance(text, str) or not text.strip() for text in segments):
            return None
        material = {'原目标': goal, '仍需处理': remaining, '当前受话人': recipient,
                    '已确认交付': receipts, '候选慢答': {str(i): t for i, t in enumerate(segments, 1)}}
        if followups:
            material['后续交代'] = list(followups)
        if uncertain:
            material['已开播但未确认播完'] = uncertain
        schema = {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['keep', 'covered', 'hold']},
            'keep_segments': refs_schema(range(1, len(segments) + 1), 'integer'),
            'receipt_refs': refs_schema(receipts),
            'after_delivery_remaining': {'type': 'string', 'maxLength': 160},
            'reason': {'type': 'string', 'minLength': 1, 'maxLength': 180}},
            'required': ['action', 'keep_segments', 'receipt_refs', 'reason'], 'additionalProperties': False}
        data = self._review_work(subject_id, REMAINING_TASK, material, schema, on_request)
        if data is None:
            return None
        action, retained, refs = data['action'], data['keep_segments'], data['receipt_refs']
        if data.get('after_delivery_remaining'):
            if action != 'keep' and data['after_delivery_remaining'].strip():
                return None
            data['after_delivery_remaining'] = data['after_delivery_remaining'].strip()
        if (action == 'keep') != bool(retained) or retained != sorted(retained):
            return None
        if action == 'covered' and (not refs or any(not receipts[ref]['交付对象'] for ref in refs)):
            return None
        return data

    def review_waiters(self, subject_id, *, goal, delivered, waiters, on_request=None):
        """Decide once which linked inputs this delivered result actually answered."""
        receipts = receipt_material(delivered)
        if self.model is None or not goal or not receipts or not waiters:
            return None
        questions = {}
        for i, row in enumerate(waiters, 1):
            if (not isinstance(row, dict) or not isinstance(row.get('recipient'), str)
                    or not isinstance(row.get('text'), str) or not row['text'].strip()):
                return None
            questions[f'K{i}'] = {'等答人': row['recipient'], '原话': row['text']}
        material = {'旧事项原目标': goal, '已确认交付': receipts, '要逐句核对的原话': questions}
        item = {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['covered', 'recheck']}, 'receipt_refs': refs_schema(receipts),
            'reason': {'type': 'string', 'minLength': 1, 'maxLength': 180}},
            'required': ['action', 'receipt_refs', 'reason'], 'additionalProperties': False}
        schema = {'type': 'object', 'properties': {ref: item for ref in questions},
                  'required': list(questions), 'additionalProperties': False}
        data = self._review_work(subject_id, WAITER_TASK, material, schema, on_request)
        if data is None:
            return None
        for ref, answer in data.items():
            if answer['action'] == 'covered':
                cited, person = answer['receipt_refs'], questions[ref]['等答人']
                if not cited or not person or any(person not in receipts[d]['交付对象'] for d in cited):
                    return None
        return data

    def _review_work(self, subject_id, instruction, material, schema, on_request):
        from copy import copy
        from .jev_serial import validate

        system = instruction + '\nJSON Schema：' + json.dumps(schema, ensure_ascii=False, separators=(',', ':'))
        user = json.dumps(material, ensure_ascii=False, separators=(',', ':'))
        request = ModelRequest(purpose='voice_jev_work_review', input_text=user, persona_user_text=user,
                               subject_state=SubjectState(subject_id, '匠石', '核对续办交付'),
                               json_output=True, output_schema=schema, system_extra=system)
        gate = copy(self)
        gate._entry_deadline = monotonic() + self.budget_s
        try:
            if on_request:
                on_request(request)
            data = parse_json_object(gate._generate_gate(request).text)
            validate(data, schema)
            return data
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('Remaining work review held: %s', type(exc).__name__)
            return None

    def _generate_gate(self, request):
        from jshi.capabilities import confirm
        result = self._generate_with_fallback(request)
        confirm(getattr(self, 'capability_process', None), request, getattr(self, 'capability_activity', ''))
        return result

    def _generate_with_fallback(self, request):
        """Call the gate model within ``budget_s``; lite timeout → one ``fallback_models`` try.

        Never retries lite. Lite per-call timeout is capped at
        ``min(timeout, budget remaining − fallback_reserve_s)`` so Qwen keeps a reserve
        (default 3.5s; ≈4.5s lite with budget 8). The Qwen call runs in a worker thread and
        is waited with ``future.result(timeout=remaining)`` so a hung provider cannot exceed
        the wall-clock budget; on wait timeout raise for ``_unavailable_hold`` (never respond).
        """
        deadline = min(monotonic() + self.budget_s, getattr(self, '_entry_deadline', float('inf')))

        def remaining():
            return deadline - monotonic()

        def call_one(model, *, reserve=0.0):
            usable = remaining() - reserve
            if usable <= 0:
                raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted')
            target = _cap_model_timeout(model, usable)
            speak = getattr(self, '_on_spoken', None)
            inner = getattr(target, '_model', target)
            if (speak is not None and request.purpose in {'voice_jev', 'voice_jev_entry', 'voice_jev_reply'}
                    and hasattr(inner, 'generate_stream')):
                from jshi.models.base import ModelResponse
                from jshi.voice.speech_stream import consume_spoken
                feed = getattr(self, '_sentence_feed', None) if request.purpose == 'voice_jev_entry' else None
                compact = getattr(self, '_combined_compact', None) if request.purpose == 'voice_jev' else None
                on_recall = getattr(self, '_on_recall', None) if compact is not None else None
                text = consume_spoken(target.generate_stream(request), speak, feed, combined_compact=compact,
                                      on_recall=on_recall)
                if not text.strip():
                    raise RuntimeError('模型未返回正文')
                return ModelResponse(text=text, model=getattr(target, 'name', ''), metadata={'stream': True})
            return target.generate(request)

        def lite_reserve():
            # Only reserve when a fallback provider is configured.
            return self.fallback_reserve_s if self.fallback_models else 0.0

        def try_fallback(from_exc):
            left = remaining()
            if left <= 0:
                raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted') from from_exc
            if not self.fallback_models:
                raise from_exc
            # Exactly one Qwen (or injected) call; force thinking off; hard wall-clock wait.
            fb = _jev_fallback_provider(self.fallback_models[0])
            target = _cap_model_timeout(fb, left)
            future = _jev_fallback_executor().submit(target.generate, request)
            try:
                return future.result(timeout=left)
            except FuturesTimeoutError:
                # Orphaned call may still run; do not block the sync gate on it.
                raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted') from from_exc

        primary = self.model
        if isinstance(primary, RoutedModel):
            chain = primary._snapshot()
            failed = []
            for index, model in enumerate(chain):
                try:
                    with primary._observe(model):
                        primary._notify_paid(model)
                        reserve = lite_reserve() if is_lite_model(model) else 0.0
                        result = call_one(model, reserve=reserve)
                    reason = failed[0]['reason'] if failed else ''
                    primary._note(model, index, degraded=bool(failed), fallback_reason=reason, failed=failed)
                    return result
                except Exception as exc:
                    failed.append({'model': _model_name(model), 'reason': RoutedModel._fallback_reason(exc)})
                    timed_out = RoutedModel._is_timeout(exc)
                    if timed_out and is_lite_model(model):
                        # Do not retry lite or continue the primary chain past it.
                        primary._note(model, index, degraded=True, fallback_reason='timeout', failed=failed)
                        result = try_fallback(exc)
                        fb = self.fallback_models[0]
                        primary._note(fb, index + 1, degraded=True, fallback_reason='timeout', failed=failed)
                        return result
                    if index + 1 == len(chain) or not primary._retryable(exc) or remaining() <= 0:
                        if remaining() <= 0:
                            primary._note(model, index, degraded=bool(failed), fallback_reason='timeout', failed=failed)
                            raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted') from exc
                        primary._note(model, index, degraded=bool(failed),
                                      fallback_reason=RoutedModel._fallback_reason(exc), failed=failed)
                        raise
            raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted')

        try:
            reserve = lite_reserve() if is_lite_model(primary) else 0.0
            return call_one(primary, reserve=reserve)
        except Exception as exc:
            # Lite timeout only: do not retry lite; one fallback_models call with remaining budget.
            if RoutedModel._is_timeout(exc) and is_lite_model(primary):
                return try_fallback(exc)
            raise

    def decide_envelope(self, subject_id, envelope, delivery, *, vision=None, on_request=None, is_current=None):
        from jshi.core.inputpack import packet
        delivery = dict(delivery)
        packed = delivery.pop('_input_packet', None)
        delivery['envelope'] = packed if packed is not None else packet(
            envelope, vision, subject_id, label=delivery.get('_field_labels', {}).get)
        selected_code = delivery.get('selected_person_code', 'P1')
        lines = envelope.current_utterances
        batch = [{'n': i, 'text': u.text, 'at': u.received_at_ms,
                  'who': selected_code if u.speaker.method == 'user_selected' else 'unknown', 'source': envelope.source, 'speaker': {'method': u.speaker.method},
                  'voice_evidence': {'strength': 'unavailable', 'basis': u.identity_note}}
                 for i, u in enumerate(lines, 1)]
        if not batch:
            batch = [{'n': 1, 'text': envelope.text, 'who': selected_code if envelope.speaker.method == 'user_selected' else 'unknown', 'at': delivery.get('now'),
                      'source': envelope.source, 'speaker': {'method': envelope.speaker.method},
                      'voice_evidence': {'strength': 'unavailable', 'basis': '非声音输入，无声纹证据'}}]
        return self.decide_batch(subject_id, batch, delivery.get('unwritten', []), delivery, overlap=envelope.overlap, on_request=on_request, is_current=is_current)

    def decide(self, subject_id: str, text: str, speaker: dict, delivery: dict, *, overlap: bool = False, on_request=None) -> InterruptDecision:
        normalized = text.strip().rstrip("。！!，,？?").strip()
        active = bool(delivery) and delivery.get("state") in {"playing", "paused", "queued"}
        if overlap:
            return InterruptDecision("resume" if active else "ignore", "overlapping speech; avoid blind interruption")
        if not normalized:
            return InterruptDecision("resume", "no utterance")
        claimed = explicit_name(text)
        if self.model is None:
            return InterruptDecision("resume" if active else "respond", "JEV rule fallback", claimed)
        from .jev_input import compact_jev_input
        # Retain conversational context, not the full host envelope and records.
        context = {k:delivery[k] for k in ('state', 'spoken', 'pending', 'names_for_jiangshi',
            'attention', 'scene', 'main_scene', 'person_portraits', 'collection') if k in delivery}
        payload = compact_jev_input({'utterance':text, 'speaker':speaker,
                                     'delivery':context, 'now':delivery.get('now')})
        request = ModelRequest(
            purpose="voice_jev",
            input_text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
            subject_state=SubjectState(subject_id, "匠石", "判断当前插话如何接续"),
            system_extra=SINGLE_INSTRUCTION,
        )
        request = bind_gate(request, self, facts=('本句文字',))
        try:
            if on_request is not None:
                on_request(request)
            data = parse_json_object(self._generate_gate(request).text)
            action = data.get("action")
            if action not in {"ignore", "resume", "stop", "respond", "clarify"}:
                raise ValueError("invalid JEV action")
            # Bind only explicit self-introductions verified by the program.
            return InterruptDecision(action, str(data.get("reason", ""))[:200], claimed)
        except Exception:
            # Unavailable must not fail-open into respond (false_respond on garbage/ASR noise).
            action, reason = self._unavailable_hold(delivery)
            return InterruptDecision(action, reason, claimed)

    @staticmethod
    def _selected_text(row):
        who = str(row.get('who') or '').split('（', 1)[0]
        return who if (row.get('source') == 'web_text'
                       and (row.get('speaker') or {}).get('method') == 'user_selected'
                       and re.fullmatch(r'P\d+', who)) else ''

    def decide_batch(self, subject_id: str, batch: list, context: list, delivery: dict, *, overlap: bool = False, on_request=None, on_entry=None, is_current=None, on_spoken=None, retract_unplayed=None) -> BatchDecision:
        review_face = any(r.get('face_name_exchange') for r in batch)
        if (self.mode != 'legacy' or review_face) and self.model is not None and any(str(r.get('text', '')).strip() for r in batch):
            from .jev_serial import decide_serial
            result = decide_serial(self, subject_id, batch, context, delivery, overlap=overlap,
                                   on_request=on_request, on_entry=on_entry, is_current=is_current,
                                   on_spoken=on_spoken, retract_unplayed=retract_unplayed)
            from jshi.situation.questions import repeated_ask, without_repeated_question
            questions = question_rows(delivery.get('_situation_material'))
            if result.direct_reply and repeated_ask(getattr(self,'_situation_guard',{'context':questions}),result.question_update):
                remaining = without_repeated_question(result.direct_reply,result.question_update)
                if not remaining:
                    return result.handoff_without_preparation()
                result = replace(result,direct_reply=remaining)
            return result
        result = self._decide_batch(subject_id, batch, context, delivery, overlap=overlap, on_request=on_request)
        result = self.enforce_completeness(result)
        bound = {row['n']: self._selected_text(row) for row in batch if self._selected_text(row)}
        if not bound:
            return result
        items = tuple(replace(item, speaker_pick=bound[item.n], speaker_level='确定',
            speaker_score=1.0, speaker_reason='文字输入由用户选择人物',
            to_jiangshi='yes', score=1.0, relevance='related', identity_only=False,
            reason='用户选择人物，文字直接对匠石说', evidence_relation='user_selected')
            if item.n in bound else item for item in result.items)
        # An idle text message is already a submitted request, even if entry routing fails.
        if len(bound) == len(batch) and result.control != 'stop' and result.utterance_complete != 'incomplete' and delivery.get('state') not in {'thinking', 'playing', 'paused', 'queued'}:
            result = replace(result, action='respond', control='redirect', judged=True,
                route=result.route if result.route in {'main', 'self_reply'} else 'main')
        return replace(result, items=items)

    @staticmethod
    def enforce_completeness(result):
        """An explicit unfinished expression cannot open a new response, even if routing conflicts."""
        if result.utterance_complete == 'incomplete':
            stopped = result.control == 'stop' or result.action == 'stop'
            background = result.route == 'background' and result.action == 'ignore'
            return replace(result, control='stop' if stopped else 'keep',
                action='stop' if stopped else 'ignore', route='background' if stopped or background else 'wait', direct_reply='', waiting_reply='',
                reason=result.reason if stopped or background else 'JEV判断表达未完，等待后续接续')
        return result

    def _decide_batch(self, subject_id: str, batch: list, context: list, delivery: dict, *, overlap: bool = False, on_request=None) -> BatchDecision:
        """一次判断整批。旧的单条 action JSON 仍接受，便于已有调用。"""
        texts = [str(item.get("text") or "") for item in batch]
        joined = "\n".join(texts)
        speaker = batch[-1].get("speaker") or {} if batch else {}
        rules = VoiceJEV().decide(subject_id, joined, speaker, delivery, overlap=overlap)
        if batch and all(row.get('source') in {'web_text', 'visual_environment'} for row in batch):
            rules = InterruptDecision('respond', '已封装的文字或观察输入', rules.claimed_name)
        if overlap:
            # Overlap weakens identity evidence; it does not make speech unrelated.
            batch = [{**row, 'who': 'unknown', 'candidates': [], 'overlap': True,
                      'voice_evidence': {'strength': 'unavailable', 'basis': '重叠音频，不能确认人物'}}
                     if row.get('overlap', True) else row for row in batch]
            if self.model is None:
                return BatchDecision('respond', '重叠发言保留给主认知',
                    tuple(BatchItem(row['n'], 'maybe', reason='重叠音频，身份未明', identity_only=True) for row in batch))
        if self.model is None or not joined.strip():
            return self._from_legacy(rules, batch)
        owner = getattr(self, '_cooldown_owner', self)
        if monotonic() < owner._unavailable_until:
            action, reason = self._unavailable_hold(delivery, batch_reason='JEV接口暂不可用')
            return BatchDecision(action, reason, self._items_for(batch, 'no', '入口判断失败'),
                                 model_error=owner._unavailable_error + '；60秒冷却期间不重复请求')
        from .jev_prompts import LEGACY_ENTRY_INSTRUCTION as ENTRY_INSTRUCTION
        thin_batch, payload, packed, _source_ids = self._build_material(batch, context, delivery)
        decision_refs = [r['evidence_ref'] for r in (*thin_batch, *payload['conversation'])]
        if ((packed or {}).get('visual_field') or {}).get('待判断的视觉线索'):
            decision_refs.append('V0')
        schema = {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "i": {"type": "integer", "enum": [row['n'] for row in batch]}, "person": {"type": "string", "enum": sorted({"unknown", *[
                    c["p"] for line in thin_batch for c in line.get("candidates", []) if c.get('source') != 'temporary_voice'], *[
                    line["p"] for line in thin_batch if line.get('identity') != 'unresolved']})},
                "certainty": {"enum": ["confirmed", "tentative", "unknown"]},
                "why": {"type": "string", "maxLength": 80},
                "score_override": {"type": "boolean"}},
                "required": ["i", "person", "certainty", "why"], "additionalProperties": False},
                "minItems": len(batch), "maxItems": len(batch)},
            "level": {"type": "integer", "enum": [1, 2, 3]},
            "recall_memory": {"type":"boolean"},
            "main_image": {"enum":["omit", "include"]},
            "utterance_complete": {"enum": ["complete", "incomplete", "uncertain"]},
            "control": {"enum": ["keep", "stop", "redirect"]},
            "route": {"enum":["background", "wait", "main", "self_reply"] if delivery.get('short_chat', {}).get('allowed') is True else ["background", "wait", "main"]},
            "decision_reason": {"type":"string", "minLength":1, "maxLength":120},
            "decision_refs": {"type":"array", "uniqueItems":True, "minItems":1, "maxItems":6,
                "items":{"type":"string", "enum":decision_refs}},
            "reply": {"type":"string", "maxLength":160 if delivery.get('short_chat', {}).get('allowed') is True else 0},
            "waiting_reply": {"type":"string", "maxLength":16}},
            "required": ["items", "level", "recall_memory", "main_image", "utterance_complete", "control", "route", "reply", "decision_reason", "decision_refs"], "additionalProperties": False}
        if count := max((len(line.get('speaker_evidence', ())) for line in thin_batch), default=0):
            schema['properties']['items']['items']['properties']['independent_basis'] = {
                'type':'integer','minimum':1,'maximum':count}
        from jshi.core.person_names import PersonNames
        names = PersonNames(delivery.get('named_people', {}))
        from .situation import pending_question_material
        if questions := pending_question_material(delivery.get('_situation_material')):
            payload['环境场的待解疑问'] = questions
        handoff = handoff_material(delivery)
        payload.update(handoff)
        input_refs = tuple(r['evidence_ref'] for r in thin_batch)
        instruction = ENTRY_INSTRUCTION + handoff_instruction(handoff, schema, input_refs=input_refs, speech=True)
        request = ModelRequest(purpose="voice_jev", input_text=json.dumps(names.value(payload), ensure_ascii=False, separators=(",", ":")),
            subject_state=SubjectState(subject_id, "匠石", "快速入口判断"),
            system_extra=instruction + "\nJSON Schema：" + json.dumps(names.schema(schema), ensure_ascii=False, separators=(",", ":")),
            input_parts=tuple(p for p in (packed or {}).get('parts', ()) if p.get('kind') != 'image'))
        request = bind_gate(request, self, batch, delivery)
        raw_text = ""
        try:
            if on_request is not None:
                on_request(request)
            raw_text = self._generate_gate(request).text
            data = names.value(parse_json_object(raw_text), reverse=True)
            if isinstance(data.get("items"), list):
                from jshi.core.prompt_profile import normalize_hint
                modern = "level" in data or any("i" in row for row in data["items"] if isinstance(row, dict))
                if modern:
                    result = self._from_current(data["items"], batch, rules.claimed_name, why_limit=80)
                    hint = normalize_hint({"level": data.get("level"), "recall_memory": data.get("recall_memory"),
                                           "main_image": data.get("main_image", "omit")})
                    if not hint:
                        hint = {"level": 1, "needs": [], "recall_memory": False}
                        result = replace(result, routing_error='JEV档位或回忆开关缺失/无效；保留人物终审，回退完整档且不追加历史召回')
                else:
                    result = self._from_items(data["items"], batch, rules.claimed_name, needs_main_review=data.get("needs_main_review") is True)
                completeness = data.get("utterance_complete")
                result = replace(result, utterance_complete=completeness if completeness in ("complete", "incomplete", "uncertain") else "uncertain")
                control = data.get("control")
                active = delivery.get("state") in {"thinking", "playing", "paused", "queued"}
                if control in {'keep', 'stop', 'redirect'}:
                    result = replace(result, control=control,
                        action='stop' if control == 'stop' else 'respond' if control == 'redirect' else 'ignore',
                        reason={'stop':'JEV语义判断：停止当前任务','keep':'JEV语义判断：不干预当前任务',
                                'redirect':'JEV语义判断：接续或改向'}[control])
                elif modern and (control is not None or active):
                    result = replace(result, control='keep', action='ignore',
                        routing_error='播放控制无效，本批保留为观察，不中断当前任务')
                elif not modern and control == "continue" and active and all(r.to_jiangshi == "no" for r in result.items):
                    result = replace(result, action="resume")
                # New routing separates continuing a task from reviewing a new input.
                # Missing rationale is accepted only as the historical protocol.
                reason = data.get('decision_reason')
                if modern and data.get('route') in {'background', 'wait'} and not (isinstance(reason, str) and reason.strip()):
                    return replace(result, control='keep', action='ignore', route='background',
                        model_raw=raw_text, main_prompt_hint=hint, routing_error='新路由缺少交往依据，维持当前任务')
                if modern and isinstance(reason, str) and reason.strip():
                    route = data.get('route')
                    allowed_refs = set(decision_refs)
                    refs = data.get('decision_refs', [])
                    if (control not in {'keep', 'stop', 'redirect'}
                            or route not in {'background', 'wait', 'main', 'self_reply'} or len(reason) > 120
                            or not isinstance(refs, list) or not 1 <= len(refs) <= 6
                            or any(not isinstance(ref, str) or ref not in allowed_refs for ref in refs)
                            or len(set(refs)) != len(refs)):
                        return replace(result, control='keep', action='ignore', route='background',
                            direct_reply='', waiting_reply='', model_raw=raw_text, main_prompt_hint=hint,
                            routing_error='JEV交往路由或依据引用无效；保留人物判断并维持当前任务')
                    if control == 'stop':
                        action, route = 'stop', 'background'
                    elif route in {'background', 'wait'}:
                        # Background and unfinished speech must never cancel a live task.
                        action, control = 'ignore', 'keep'
                    else:
                        action = 'respond'
                    result = replace(result, action=action, control=control, route=route,
                        reason=reason.strip(), decision_reason=reason.strip(), decision_refs=tuple(refs),
                        needs_main_review=route == 'main')
                direct = data.get('reply', '')
                if modern and data.get('route') == 'self_reply' and delivery.get('short_chat', {}).get('allowed') is not True:
                    result = replace(result, routing_error='本轮没有直接回答许可；保留人物终审，交主认知')
                if (modern and data.get('route') == 'self_reply' and delivery.get('short_chat', {}).get('allowed') is True
                        and result.control != 'stop' and result.action == 'respond'
                        and result.utterance_complete != 'incomplete'
                        and not overlap and not any(row.get('source') == 'visual_environment' for row in batch)
                        and hint.get('level') == 3 and hint.get('recall_memory') is False
                        and hint.get('main_image', 'omit') == 'omit'
                        and result.judged and not result.routing_error
                        and isinstance(direct, str) and 0 < len(direct.strip()) <= 160
                        and all(row.speaker_pick == delivery['short_chat'].get('person_code', row.speaker_pick)
                                for row in result.items)
                        and all(row.speaker_level in SHORT_REPLY_LEVELS for row in result.items)):
                    result = replace(result, direct_reply=direct.strip(), reason='短时聊天，由JEV我回答')
                if result.route == 'self_reply' and not result.direct_reply:
                    result = replace(result, route='main', needs_main_review=True)
                waiting = delivery.get('waiting', {})
                brief = data.get('waiting_reply', '')
                budget = waiting.get('levels', {}).get(f"L{hint.get('level')}", {}) if modern else {}
                if (modern and data.get('route') == 'main' and waiting.get('allowed') is True
                        and result.action == 'respond' and result.control != 'keep'
                        and not overlap and not result.routing_error and result.judged
                        and result.utterance_complete != 'incomplete'
                        and not any(row.get('source') == 'visual_environment' for row in batch)
                        and budget.get('expected_seconds', 0) >= 2
                        and isinstance(brief, str) and 0 < len(brief.strip()) <= min(16, budget.get('max_chars', 0))):
                    result = replace(result, waiting_reply=brief.strip())
                if modern and result.judged and not result.routing_error and result.decision_reason:
                    if data.get('work_coverage') and not (result.direct_reply or result.waiting_reply):
                        data = {**data, 'work_coverage': {}}
                        result = replace(result, stage_records=({'stage': 'legacy_work', 'mode': 'legacy',
                            'status': 'completed', 'discarded_coverage': '本轮没有拟交付的快答，保留原事项和等待关系'},))
                    try:
                        updates, target, playback, links, coverage = read_work(
                            data, handoff, can_target=result.route in ('main', 'self_reply'), input_refs=input_refs,
                            speaking=bool(result.direct_reply or result.waiting_reply))
                    except ValueError as exc:
                        result = replace(result, stage_records=({'stage':'legacy_work', 'mode':'legacy', 'status':'held', 'work_error':str(exc)},))
                    else:
                        result = replace(result, work_updates=updates, work_target=target, work_playback=playback,
                                         work_links=links, work_coverage=coverage)
                return replace(result, model_raw=raw_text,
                    main_prompt_hint=hint if modern else normalize_hint(data.get("main_prompt_hint")) or None)
            action = data.get("action")
            if action in {"ignore", "resume", "stop", "respond", "clarify"}:
                return replace(self._from_legacy(InterruptDecision(action, str(data.get("reason", ""))[:200], rules.claimed_name), batch), model_raw=raw_text)
            raise ValueError("invalid JEV batch")
        except Exception as exc:
            from .jev_errors import local_cooldown_status
            if status := local_cooldown_status(exc):
                owner = getattr(self, '_cooldown_owner', self)
                owner._unavailable_until = monotonic() + 60
                owner._unavailable_error = f'{type(exc).__name__}: HTTP {status}'
            action, reason = self._unavailable_hold(delivery, batch_reason='未能初判')
            return BatchDecision(action, reason, self._items_for(batch, "no", "未能初判"), rules.claimed_name, False,
                model_raw=raw_text, model_error=f"{type(exc).__name__}: {exc}")

    def _build_material(self, batch, context, delivery):
        thin_batch = []
        for row in batch:
            who = str(row.get("who") or "")
            code = who.split("（", 1)[0]
            thin = {"i": row["n"], "p": code if re.fullmatch(r"P\d+", code) else "unknown", "at": row.get("at", row.get("at_ms")),
                    "text": row["text"], "voice": dict(row.get("voice_evidence") or {})}
            if row.get('face_name_exchange'):
                thin['face_name_exchange'] = row['face_name_exchange']
            for key in ('人物档案核对', '此前听写'):
                if row.get(key):
                    thin[key] = row[key]
            if row.get('speaker_evidence'):
                thin['speaker_evidence'] = row['speaker_evidence']
            if '临时声音连续性' in str(thin['voice'].get('basis','')):
                thin['identity'] = 'unresolved'
                thin['continuity'] = {**thin['voice'], 'scope':'continuity_only'}
                thin['voice'] = {'pick':'', 'strength':'weak', 'basis':'本句候选比较见candidates；程序未确认实名'}
            if thin["p"] != "unknown" and who != code:
                thin["name"] = who[len(code):].strip("（）")
            if "track" in row:
                thin["track"] = row["track"]
            candidates = [{"p": c["who"],
                           ("classification_score" if c.get('source') == 'personal_classifier' else "similarity"):
                               round(c["score"], 3) if isinstance(c.get("score"), (int, float)) else None,
                           "source": c.get("source", "voice"), "names": c.get("names", [])}
                          for c in row.get("candidates", [])]
            for packed,original in zip(candidates,row.get('candidates',[])):
                if packed['source'] == 'visual_presence':
                    packed.pop('similarity', None)
                    packed['applicability'] = original['applicability']
                if packed['source']=='personal_classifier':
                    packed['validation']='limited' if original.get('verified') is False else 'cross_session'
                    if isinstance(original.get('threshold'),(int,float)):
                        packed['threshold']=round(original['threshold'],3)
            if row.get('joint_evidence'):
                thin['joint_evidence']=row['joint_evidence']
            if candidates:
                thin["candidates"] = candidates
                ranked = sorted((c for c in candidates if isinstance(c.get('similarity'),(int,float))),key=lambda c:c['similarity'],reverse=True)
                if ranked:
                    thin['voice_ranking'] = {'first':ranked[0]['p'], 'similarity':ranked[0]['similarity']}
                    if len(ranked)>1:
                        thin['voice_ranking'].update(second=ranked[1]['p'],gap=round(ranked[0]['similarity']-ranked[1]['similarity'],3))
                recent = [r for r in context if isinstance(r, dict) and r.get('p') in {c['p'] for c in candidates}
                          and r.get('status') == 'recognized' and isinstance(r.get('at'), (int,float))
                          and isinstance(thin['at'], (int,float)) and 0 <= thin['at'] - r['at'] <= 30000]
                if recent:
                    r = max(recent, key=lambda v:v['at'])
                    thin['recent_confirmed'] = {'p':r['p'], 'gap_ms':round(thin['at']-r['at']),
                        'same_track':bool(r.get('track') and r.get('track') == thin.get('track'))}
            # Weak / unresolved / unidentified: attach same-track cluster continuity
            # so JEV can keep one speaker without inventing a new recognized person.
            voice_strength = str((thin.get('voice') or {}).get('strength')
                                 or (row.get('voice_evidence') or {}).get('strength') or '')
            needs_cluster = (thin.get('identity') == 'unresolved'
                             or voice_strength in {'weak', 'unavailable'})
            if needs_cluster and thin.get('track') and isinstance(thin.get('at'), (int, float)):
                same_cluster = [r for r in context if isinstance(r, dict)
                                and r.get('track') and r.get('track') == thin['track']
                                and isinstance(r.get('at'), (int, float))
                                and 0 <= thin['at'] - r['at'] <= 30000]
                if same_cluster:
                    prior = max(same_cluster, key=lambda v: v['at'])
                    cont = dict(thin.get('continuity') or {'scope': 'continuity_only'})
                    cont.update(same_cluster=True, prior_p=prior.get('p'),
                                gap_ms=round(thin['at'] - prior['at']))
                    judgment = prior.get('judgment') if isinstance(prior.get('judgment'), dict) else {}
                    if judgment.get('person') and judgment['person'] not in {'', 'unknown', 'new'}:
                        cont['prior_judgment'] = judgment['person']
                    thin['continuity'] = cont
            if row.get("short_voice_hint"):
                thin["short_voice_hint"] = "同一短句重复拼接，辅助比较，不是新增证据"
            if row.get('source'):
                thin['source'] = row['source']
            if row.get('overlap'):
                thin['overlap'] = True
            if row.get('person_scope'):
                thin['person_scope'] = row['person_scope']
            if row.get('asr_previous'):
                thin['asr_previous'] = row['asr_previous']
            if row.get('audio_delivery'):
                thin['audio_delivery'] = row['audio_delivery']
            if self._selected_text(row):
                thin['binding'] = {'person': thin['p'], 'certainty': 'confirmed', 'to_jiangshi': 'yes'}
            thin_batch.append(thin)
        from .scene_material import dialogue_row
        payload = {"input": {"state": delivery.get("state", ""), "names": delivery.get("names_for_jiangshi", ["匠石"]),
                             "unwritten": [dialogue_row(row) for row in context], "lines": thin_batch},
                   "scene": delivery.get("jev_scene", ""), "now": delivery.get("now")}
        for line in thin_batch:
            line['evidence_ref'] = 'I' + str(line['i'])
        # Scene and dialogue are mirrors of one recorded input. Match before
        # stripping IDs, without guessing identity from equal words or clocks.
        seen_inputs = {(row['input_id'], row.get('text')) for row in context
                       if isinstance(row.get('input_id'), str) and row['input_id']}
        conversation = [row for row in delivery.get('conversation', [])
                        if not (isinstance(row.get('input_id'), str) and row['input_id']
                                and (row['input_id'], row.get('text')) in seen_inputs)]
        payload['conversation'] = [{**row, 'evidence_ref': f'C{i}'}
            for i, row in enumerate(conversation, 1)]
        source_ids = {(view, i): row['input_id']
                      for view, rows in (('unwritten', context), ('conversation', conversation))
                      for i, row in enumerate(rows)
                      if isinstance(row.get('input_id'), str) and row['input_id']}
        if delivery.get('utterance_context'):
            payload['utterance_context'] = delivery['utterance_context']
        payload['playback'] = {k: delivery[k] for k in ('state', 'spoken', 'pending', 'expression_under_review') if k in delivery}
        if delivery.get('environment'):
            payload['environment'] = delivery['environment']
        payload['short_chat'] = delivery.get('short_chat', {'allowed':False})
        payload['waiting'] = delivery.get('waiting', {'allowed':False})
        packed = delivery.get('envelope')
        if packed:
            payload['input']['envelope'] = {**packed, 'parts':[
                {k:v for k,v in p.items() if k not in {'image_url', 'source_frames'}} for p in packed.get('parts', ()) if p.get('kind') != 'image']}
        from .jev_input import compact_jev_input
        if delivery.get("task_context"):
            payload["task_context"] = delivery["task_context"]
        payload = compact_jev_input(payload)
        return thin_batch, payload, packed, source_ids

    @staticmethod
    def _unavailable_hold(delivery: dict | None, *, batch_reason: str = '') -> tuple[str, str]:
        """When JEV cannot judge, prefer no-answer over false respond.

        Keep playing only when playback is clearly in progress; otherwise wait/ignore.
        """
        active = bool(delivery) and delivery.get("state") in {"playing", "paused", "queued"}
        if active:
            return "resume", batch_reason or "JEV unavailable; keep playing"
        return "ignore", batch_reason or "JEV unavailable; wait"

    def _from_current(self, raw, batch, claimed, *, model_explained=True, why_limit=120):
        expected = {int(r["n"]) for r in batch}
        seen, items = set(), []
        for row in raw:
            if not isinstance(row, dict) or type(row.get("i")) is not int or row["i"] not in expected or row["i"] in seen:
                raise ValueError("JEV输出编号重复或不属于本批")
            seen.add(row["i"])
            source = next(r for r in batch if r["n"] == row["i"])
            allowed = {c["who"] for c in source.get("candidates", [])}
            unresolved = '临时声音连续性' in str((source.get('voice_evidence') or {}).get('basis',''))
            # Codes resting only on temporary voice continuity: shown and selectable, never confirmed.
            supported = {c['who'] for c in source.get('candidates', []) if c.get('source') != 'temporary_voice'}
            continuity_only = {c['who'] for c in source.get('candidates', []) if c.get('source') == 'temporary_voice'}
            who = str(source.get("who") or "").split("（", 1)[0]
            if re.fullmatch(r"P\d+", who):
                allowed.add(who)
                if unresolved:
                    continuity_only.add(who)
            continuity_only -= supported
            bound = self._selected_text(source)
            pick = bound or row.get("person")
            certainty = "confirmed" if bound else row.get("certainty")
            if not bound and (pick in continuity_only or source.get("person_scope") == "scene_only") and certainty == "confirmed":
                certainty = "tentative"
            # Accept only exact labels supplied for this row; never guess a name's ID.
            if pick == source.get("who"):
                pick = who if re.fullmatch(r"P\d+", who) else "unknown" if certainty == "unknown" else pick
            if pick not in allowed | {"unknown"} or certainty not in {"confirmed", "tentative", "unknown"}:
                raise ValueError(f"JEV输出非法人物或确定程度：i={row['i']} pick={pick!r} certainty={certainty!r} allowed={sorted(allowed)}")
            if pick != 'unknown' and certainty == 'unknown':
                raise ValueError('JEV已选人物却标为未知')
            voice = source.get("voice_evidence") or {}
            if not isinstance(row.get('why'), str) or not row['why'].strip() or len(row['why']) > why_limit:
                raise ValueError(f'JEV人物依据缺失或超过{why_limit}字符')
            why = row['why']
            # Contrary final attribution must carry independently checkable grounds.
            if pick != voice.get("pick") and pick != "unknown" and not why:
                raise ValueError("JEV调整人物归属缺少依据")
            if pick == "unknown" and voice.get("strength") == "clear" and not why:
                raise ValueError("JEV反驳明确声纹缺少依据")
            if pick == "unknown":
                certainty = "unknown"
            joint = source.get('joint_evidence') or {}
            confirmation = joint.get('confirmation') or {}
            scored_person = confirmation.get('p')
            evidence_index = row.get('independent_basis')
            evidence = source.get('speaker_evidence', ())
            grounded = bool(model_explained and type(evidence_index) is int and 1 <= evidence_index <= len(evidence))
            if grounded and evidence_index in source.get('_prior_speaker_refs', {}):
                grounded = source['_prior_speaker_refs'][evidence_index] == pick
            explicit_override = grounded and row.get('score_override') is True and row.get('media_playback') is not True
            candidates = source.get('candidates', ())
            repeated = (bool(source.get('short_voice_hint')) or any(c.get('source') == 'repeated_short_audio'
                        or c.get('repeated_short_audio') for c in candidates)
                        or bool((joint.get('mlp') or {}).get('repeated_short_audio')))
            visible = any(c.get('source') == 'visual_presence' and c['who'] == pick for c in candidates)
            acoustic_support = ((pick == voice.get('pick') and voice.get('strength') == 'clear')
                                or (pick == (joint.get('mlp') or {}).get('p') and joint.get('mlp_high')))
            inherited = source.get('basis') == 'voice_continuity' and unresolved and pick == voice.get('pick')
            name_claim = (source.get('_spoken_name_claim') or explicit_name(source.get('text') or '')
                          or pick in source.get('_introduced_speakers', ()))
            weak_name = (name_claim and not (pick == voice.get('pick') and voice.get('strength') == 'clear')
                         and source.get('basis') != 'manual_annotation')
            if ((repeated or weak_name or (visible or inherited) and not acoustic_support) and not bound and not confirmation
                    and certainty == 'confirmed' and not grounded):
                certainty = 'tentative'
            # A different visible person can be selected provisionally. Confirming
            # that alternative requires an independent observation of this turn.
            visual_alternative = (model_explained and not bound and not joint.get('confirmation_conflict')
                                  and scored_person in allowed and pick not in ('unknown', scored_person)
                                  and visible)
            media = (model_explained and row.get('media_playback') is True and pick == 'unknown'
                     and source.get('source') == 'voice' and not bound and not source.get('overlap')
                     and source.get('basis') not in ('manual_annotation', 'context_score_override', 'self_introduction'))
            override = explicit_override or visual_alternative or media
            if visual_alternative and not grounded:
                certainty = 'tentative'
            if not bound and not override and scored_person in allowed and not joint.get('confirmation_conflict'):
                pick, certainty = scored_person, 'confirmed'
                why = '程序按同人三档分数条件确认：' + confirmation.get('rule', '')
            prior_override = (not bound and explicit_override and
                              source.get('basis') in {'manual_annotation', 'context_score_override'})
            relation = ('media_playback' if media else 'attribution_revision' if prior_override else
                        'score_override' if confirmation and override else
                        'scene_attribution' if grounded and pick != 'unknown' else
                        "voice_only" if pick == voice.get("pick") else "semantic_only" if pick != "unknown" else "insufficient")
            if relation == 'semantic_only' and any(c['who'] == pick and c.get('source') in
                    {'scene', 'visual_presence', 'recent_speaker', 'partial_audio', 'partial_audio_conflict'} for c in source.get('candidates', [])):
                relation = 'scene_attribution'
            answer = None if media else reviewed_face_binding(row.get('face_name_answer'), source)
            items.append(BatchItem(row["i"], "", reason=why, relevance="", identity_only=True, face_name_answer=answer,
                attribution_basis=evidence[evidence_index-1] if grounded else '',
                speaker_pick=pick, speaker_level={"confirmed": "确定", "tentative": "可能", "unknown": "不确定"}[certainty],
                speaker_reason=why, voice_pick=voice.get("pick", ""), voice_strength=voice.get("strength", "unavailable"),
                semantic_pick=pick if relation in {"semantic_only", "scene_attribution"} else "unknown", semantic_reason=why, evidence_relation=relation))
        if seen != expected:
            raise ValueError("JEV输出遗漏本批发言")
        items = tuple(sorted(items, key=lambda r:r.n))
        return BatchDecision("respond", "人物终审完成，是否回应交主认知", items, claimed, True)

    @staticmethod
    def _items_for(batch, mark: str, reason: str) -> tuple[BatchItem, ...]:
        return tuple(BatchItem(int(item.get("n") or i + 1), mark, 0.5, reason,
                              relevance="unrelated" if mark == "no" else "uncertain") for i, item in enumerate(batch))

    def _from_legacy(self, decision: InterruptDecision, batch: list) -> BatchDecision:
        if decision.action == "stop":
            mark = "no"
        elif decision.action in {"ignore", "resume"}:
            mark = "no"
        else:
            mark = "yes"
        action = {"stop": "stop", "ignore": "ignore", "resume": "resume"}.get(decision.action, "respond")
        return BatchDecision(action, decision.reason, self._items_for(batch, mark, decision.reason), decision.claimed_name, True)

    def _from_items(self, raw, batch: list, claimed: str, *, needs_main_review=False) -> BatchDecision:
        by_n = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                n = int(item.get("n"))
            except (TypeError, ValueError):
                continue
            mark = item.get("to_jiangshi")
            if mark not in {"yes", "maybe", "no"}:
                mark = "maybe"
            try:
                score = float(item.get("score", 0.5))
            except (TypeError, ValueError):
                score = 0.5
            if not math.isfinite(score):
                score = 0.5
            relevance = item.get("relevance")
            if relevance not in {"related", "uncertain", "unrelated"}:
                relevance = "uncertain"
            speaker = item.get("speaker") if isinstance(item.get("speaker"), dict) else {}
            try:
                speaker_score = float(speaker.get("score"))
                speaker_score = max(0.0, min(1.0, speaker_score)) if math.isfinite(speaker_score) else None
            except (TypeError, ValueError):
                speaker_score = None
            level = speaker.get("level") if speaker.get("level") in {"确定", "可能", "不太可能", "不确定"} else ""
            pick = str(speaker.get("pick") or "")
            if pick not in {"unknown", "new"} and not re.fullmatch(r"P\d+", pick):
                pick = ""
            from jshi.core.conversation_review import parse_evidence_support
            source = next((row for i, row in enumerate(batch, 1) if int(row.get("n") or i) == n), {})
            voice = source.get("voice_evidence") or {}
            support = parse_evidence_support(speaker, voice=voice,
                allowed={row.get("who") for row in source.get("candidates", [])})
            if support["evidence_relation"] == "conflict" and level == "确定":
                level = "可能"
            elif support["evidence_relation"] == "insufficient":
                level, pick = "不确定", "unknown"
            by_n[n] = BatchItem(n, mark, max(0.0, min(1.0, score)), str(item.get("reason", ""))[:80],
                                pick, level, str(speaker.get("reason") or "")[:80], relevance, speaker_score,
                                voice.get("pick", ""), voice.get("strength", "unavailable"), **support)
        items = tuple(by_n.get(int(item.get("n") or i + 1), BatchItem(int(item.get("n") or i + 1))) for i, item in enumerate(batch))
        review = (bool(needs_main_review) or any(item.evidence_relation == "conflict" for item in items)) and any(item.keep for item in items)
        if any(item.to_jiangshi in {"yes", "maybe"} for item in items):
            action, reason = "respond", "至少一条可能在对匠石说"
        elif review:
            action, reason = "respond", "相关人物或指向有疑问，另交独立判断，不要求开口"
        else:
            action, reason = "ignore", "本批没有需要接话的内容"
        return BatchDecision(action, reason, items, claimed, True, review)
