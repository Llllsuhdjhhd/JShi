"""Wire contract for one combined voice decision. Host-side records stay complete."""
from __future__ import annotations

import json
import re

from jshi.models.base import iter_top_level_json_values

from jshi.core.scene_context import SCENE_GROUNDING_RULE
from jshi.core.scene_updates import SCENE_UPDATE_READING
from .jev_prompts import ENTRY_OUTPUT_RULES, PREPARATION_OUTPUT_RULES


def combined_instruction():
    return f"""【用途】
你是匠石。一次读完本批现场和交往，处理原表达，选出现在能办的原话。只返回一个 JSON 对象，先写 preparation。不调用工具、不改档案。

【依据】
{SCENE_GROUNDING_RULE}
按原话发生时间、最新观察和实际已播内容判断。同人紧邻的未答半句和续句连读，自动句号可能有误，保留前句的否定、程度和时间限定。转写修订是同一次发言，原意已答且未变不重复回答。待播、已生成、已执行、已送达分别看依据。环境场的所在、眼前所见、透过门看到的远处和曾见分开。旧描述不能证明新画面。沿用现场确认的人物与地点，只核对本句归属和冲突。
逐句判断发言者。明确绑定的文字沿用绑定。在场、持机、单帧口部姿态不能证明发声或口型同步。续句和转写修订沿用原话的不确定性，换人须有本句依据。按本句声纹、分类、同期观察和相邻问答核对。未分档分数不可直接当概率，重复短音、局部或有限样本不单独确认。冲突时保留不确定性。已有本句分数确认时先采用该归属。推翻它须有具体现场反证，填 score_override 并写进 why。不同人不拼句。

【控制与去向】
participation 只审查原表达。空闲 idle，依据仍在 continue，明确撤回 withdraw，缺依据 uncertain。撤回或在说时参与依据不清就 stop，停止相关生成和待播，独立工具任务保留。keep 保留原表达，redirect 让位于新回应。内容纠正不等于撤回。暂停时 keep 会允许续播。结合上下文区分附和与收束。受话人示意解释到此为止时，选 withdraw、stop 和 background，有 work_playback 时也选 stop。
interaction 先看原话叫谁、要求谁行动。点名嘱咐旁人选 none 和 background，即使说话人面向镜头或刚和你聊天。向你提问、转述或请你代为传话再按对你的请求处理。向匠石发问或承接刚才的问答为 direct，有关联但方向待核为 uncertain，无依据为 none。旁聊、媒体或单纯停说选 background。语义已足够为 complete，确须本人继续才懂为 incomplete，混合或难判为 uncertain。不要把缺任务参数当作话没说完。wait 只等人接着说，只填 pending_refs，不能同时选 complete。已有能处理的原话选 prepare，process_refs 和 pending_refs 不得重叠。转镜头追问新对象可处理，不能沿用旧画面的答案。后句只补动作时沿用前句约定时机。

【preparation】
background 或 wait 填 null。prepare 选下列一种，快答未获许可，只影响由谁回答。
先核对约定的时机。带人或转镜头的预告只向提出请求的人确认，同轮登记视觉留心。对方正带你看某人时，核对最新画面。约好见面问候且所指的人已可见，就向本人问好，姓名不明可省称呼。专门约定认出特定人时才需相应的身份依据。
对方质疑你的问法，核对实际已播原话和前提，直接回应疑点，不换个问法继续追问。简短肯定或否定先对准对方承接的具体问题，别换成相邻话题。反馈只引用同一对象的疑问。介绍他人时分清谁在说话和正在介绍谁。
快答写 {{"route":"self_reply","reply":"完整答语"}}。须 short_chat.allowed、交往明确、话已说完、无待续或叠音、可接话且本轮材料足够。通用许可或身份待定不称名、不用私人经历。个人许可核对归属。不能用口头承诺代替执行。已知姓名或一句确认就能答完的约定可直接回答。对方纠正你的误解、邀请你听介绍或直接推迟回答你刚问的问题，宜简短接话。推迟时结束话题，不追问、不新增催问或提醒。明确要求停说仍按 stop。
交主认知写 {{"route":"main","level":2}}，按需增加以下字段。查证、工具、执行或核对交付选 1，拿不准是否要工具也选 1。无需工具的展开理解选 2，简单交谈选 3。停说后另办独立事项选 1 并保持安静。
需查地点经验或往事才写 recall_memory=true。默认查选中的原话。仅当指代、追问需要补明对象时写 recall_query，最多40字符。问身处何地而现场未确认就查地点经验。按所问层级回答，只说确认到的范围，别用门口陈设代替所在，也不追索更详细住址。区分创建者、取名人和原因，典故不能证明取名动机。身份未确认不按姓名查私事。当面介绍第三人、核实或要求记人交主认知。不要声称查过、没有记录或已记住。
文字不足、要核对原图且 image_available=true 才写 main_image=include。只按实际收到的材料回答。
过渡语填 waiting_reply。仅 waiting.allowed=true、对方明确在等、话已完整且无叠音或待续时考虑。按所选档预计耗时，不足1.5秒留空，1.5至3秒要查记忆或核图时宜简短接话，3秒以上优先接话。按 max_chars 限发音字数，标点空白不计，整句最多16字符。可说“我想想”或“稍等”，不抢答、追问、承诺结果或时限。正在说话或生成、近期刚接过话、需要安静或一句能答完时留空。
紧凑单行 JSON，不缩进。省略空的可选字段和内层 reason。why 只写归属证据，basis 只写原表达状态，decision_reason 写受话关系和去向。三项各用一个短语，通常各不超过15字。有冲突写清反证。不重复原话。普通续听、当前答话或想继续追问不建留心。只为约定的后续行动留心，别把旧事项改成新任务。新增留心不填编号，更新、兑现或取消只用当前留心编号，不套用在途慢思考编号。decision_refs 引用实际依据，只有本批原话解答了待判断视觉线索才引 V0。
{ENTRY_OUTPUT_RULES}
{PREPARATION_OUTPUT_RULES}

{SCENE_UPDATE_READING}"""


COMPACT_DIRECT = '本轮可将快答直接写成 preparation 的字符串。交主认知仍用对象。'


def expand_preparation(value):
    """Expand the sparse wire form without coercing explicit values."""
    if not isinstance(value, dict):
        return value
    if value.get('route') == 'self_reply' and 'reply' in value:
        defaults = {'level': 3}
    elif value.get('route') == 'main' and 'level' in value:
        # A supplied search query is itself a request for recall. Explicit
        # false always wins. Never infer this on a direct answer.
        query = value.get('recall_query')
        defaults = {'reply': '', 'recall_memory': isinstance(query, str) and bool(query.strip())}
    else:
        return None
    return {'waiting_reply': '', 'recall_memory': False, **defaults,
            'recall_query': '', 'main_image': 'omit', **value}


def entry_field(material):
    """Keep current evidence, unanswered questions and their original references.

    The full experience collections and retrospective timeline remain available
    to main cognition. Do not apply this projection to the legacy field protocol.
    """
    if not material or not material.get('当前环境场'):
        return material
    return {key: value for key, value in material.items()
            if key not in ('历史经验', '近半小时变化', '相关人物的以往经验')}


def place_confirmed(field):
    # A more recent live transition outranks an older verbal identification.
    live = (field.get('实时现场') or {}).get('空间')
    if live:
        return live.get('状态') == '已确认' and bool(live.get('房间'))
    place = field.get('现场清晰度', '').partition('；')[0]
    return place.startswith('地点：已确认') or (
        place.startswith('地点：自述确认（') and '具体房间未命名' not in place and '视觉暂认' not in place)


def entry_snapshot(snapshot):
    """Project uncontested acoustic matches; never hide alternative speakers."""
    evidence = []
    for original in snapshot['evidence']:
        item = original
        joint = item.get('joint', {})
        confirmed = joint.get('confirmation') or {}
        owner = confirmed.get('p')
        candidates = item.get('candidates', ())
        voice = item.get('voice', {})
        if (owner and not joint.get('confirmation_conflict') and joint.get('state') == 'agreement'
                and all(joint.get(k, {}).get('p') == owner for k in ('voice', 'mlp'))
                and voice.get('pick', owner) == owner
                and all(c.get('p') == owner and c.get('source') in ('voiceprint', 'personal_classifier')
                        and not c.get('sample_limited') and not c.get('stale_labels') for c in candidates)):
            item = {**item, 'joint': {'state': 'agreement', 'confirmation': confirmed},
                    'voice': {k: v for k, v in voice.items() if k not in ('score', 'gap')},
                    'candidates': [{k: v for k, v in c.items() if k not in ('similarity', 'support')}
                                   for c in candidates]}
        evidence.append(item)
    availability = {k: v for k, v in snapshot['availability'].items() if k != 'memory'}
    return {**snapshot, 'evidence': evidence, 'availability': availability}


def can_stream_reply(gate, batch, snapshot, handoff):
    """Before items arrive, only independent evidence can grant a personal reply."""
    if (len(batch) != 1 or batch[0].get('source') == 'visual_environment'
            or snapshot['state'].get('state') not in ('idle', 'completed')
            or handoff.get('在途慢思考') or handoff.get('仍需重新判断的原话')):
        return False
    short = snapshot['short_chat']
    if short.get('scope') == 'general':
        return short.get('person') is None and not short.get('recent')
    code = short.get('person_code')
    if not code or code == 'unknown':
        return False
    row = batch[0]
    bound = gate._selected_text(row)
    if bound:
        return bound == code
    joint = row.get('joint_evidence') or {}
    return (not joint.get('confirmation_conflict') and (joint.get('confirmation') or {}).get('p') == code
            and (code == str(row.get('who') or '').split('（', 1)[0]
                 or any(c.get('who') == code for c in row.get('candidates', ()))))


def early_reply(raw, *, compact):
    """Release a closed direct answer before the rest of the entry is written.

    The answer object is deliberately tiny. Inspect all its fields before
    committing audio. A waiting acknowledgement always needs the full verdict.
    """
    # The final parser can recover a JSON object from prose. The first
    # object in a draft or explanation is unsafe for speculative playback.
    start = raw.find('{')
    if start < 0:
        return None
    if raw[:start].strip().lower() not in ('', '```', '```json'):
        return ''
    fields = dict(iter_top_level_json_values(iter((raw,))))
    if 'preparation' not in fields:
        return None
    for key, allowed in (('route', ('prepare',)), ('interaction', ('direct',)),
                         ('control', ('keep', 'redirect')), ('utterance_complete', ('complete',))):
        if key in fields and json.loads(fields[key]) not in allowed:
            return ''
    if 'pending_refs' in fields and json.loads(fields['pending_refs']):
        return ''
    plan = expand_preparation(json.loads(fields['preparation']))
    if isinstance(plan, str) and compact:
        return plan.strip() if len(plan) <= 160 else ''
    if not isinstance(plan, dict) or plan.get('route') != 'self_reply':
        return ''
    from .jev_serial import preparation_schema, validate
    try:
        validate(plan, preparation_schema(embedded=True))
    except ValueError:
        return ''
    if (plan['waiting_reply'].strip() or plan['level'] != 3 or plan['recall_memory']
            or plan['recall_query'].strip() or plan['main_image'] != 'omit'):
        return ''
    return plan['reply'].strip()


def unfinished_selection(data, refs, state):
    """Keep a single unfinished fragment instead of answering it.

    Require an explicit pending reference or an unambiguous revision of
    one existing answer. reconcile_wait validates the work before holding it.
    """
    if (len(refs) != 1 or state not in ('completed', 'idle', 'thinking')
            or data.get('interaction') != 'direct' or data.get('control') not in ('keep', 'redirect')
            or data.get('route') != 'prepare' or data.get('utterance_complete') != 'incomplete'
            or data.get('process_refs') != list(refs)
            or not isinstance(data.get('decision_refs'), list) or refs[0] not in data['decision_refs']):
        return data
    if data.get('pending_refs') != list(refs):
        target, updates = data.get('work_target'), data.get('work_updates')
        if (data.get('pending_refs') != [] or not isinstance(target, str) or not target
                or not isinstance(updates, dict) or updates.get(target) != 'revise'
                or data.get('work_links') != {refs[0]: target}):
            return data
    result = {**data, 'route': 'wait', 'pending_refs': list(refs), 'process_refs': [],
              'control': 'keep', 'preparation': None}
    if 'work_coverage' in result:
        result['work_coverage'] = {}
    return result


def introduction_invitation(text):
    """Accepting an offer to explain a room requires no visual assertions."""
    return bool(re.fullmatch(
        r'(?:你|您)(?:想|想不想|要不要)(?:再)?(?:了解|听我(?:介绍|讲讲|说说))(?:一下)?'
        r'(?:这个房间|这间房|这里|这儿)(?:吗|么|呢)?', text))


def explicit_deferral(text):
    return bool(re.fullmatch(
        r'(?:嗯|好吧|那)?(?:我)?(?:下次|回头|改天|晚点|以后)(?:我)?再'
        r'(?:(?:跟你|和你|给你)?(?:说|讲|聊)|告诉你)(?:吧|啊|哈|啦)?', text))


def related_tasks(snapshot):
    """Drop unrelated old task cards before building both the text and the Q enum."""
    from jshi.tool.service import UNCONSUMED_TTL_S, refers_to_prior_task
    query = ' '.join(row.get('text') or '' for row in snapshot['lines']
                     if row.get('source') != 'visual_environment')
    # updated_at is seconds relative to the request. Missing clocks never
    # establish age. Keep original Q references even if this leaves gaps.
    return [task for task in snapshot['task_context']
            if task.get('running') or not isinstance(task.get('updated_at'), (int, float))
            or task['updated_at'] >= -UNCONSUMED_TTL_S
            or refers_to_prior_task(query, ' '.join([task.get('purpose') or '', *task.get('waiting_for', ())]))]
