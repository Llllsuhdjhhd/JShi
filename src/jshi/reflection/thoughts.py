"""同一模型能力框架，不同的思考任务与输出契约。"""
from jshi.skill.base import Skill, SkillError


class MemoryThought(Skill[dict]):
    required = ()
    max_output_tokens: int | None = None

    def run(self, request):
        updates = {}
        if not getattr(request, 'output_schema', None) and self.schema:
            updates['output_schema'] = self.schema
        if self.max_output_tokens and not getattr(request, 'max_output_tokens', None):
            updates['max_output_tokens'] = self.max_output_tokens
        if updates:
            from dataclasses import replace
            request = replace(request, **updates)
        return super().run(request)

    def parse(self, data):
        if any(key not in data for key in self.required):
            raise SkillError('missing thought output')
        for key in self.required:
            expected = str if key == 'standard' else list
            if not isinstance(data[key], expected):
                raise SkillError('invalid thought output')
        return dict(data)

    def _fallback(self, raw_text):
        raise SkillError('invalid reflection output; retain task for retry')


class RecallEvaluationThought(MemoryThought):
    name = 'recall_evaluation'
    required = ('feedback',)

    def parse(self, data):
        value = super().parse(data)
        deduped = []
        seen = {}
        for item in value['feedback']:
            if not (isinstance(item, dict)
                    and isinstance(item.get('event_id'), str)
                    and isinstance(item.get('judgment'), str)
                    and item.get('judgment') in {'helpful', 'irrelevant', 'misleading', 'neutral'}
                    and isinstance(item.get('reason'), str) and item['reason'].strip()):
                continue
            eid = item['event_id']
            judgment = item['judgment']
            if eid in seen:
                if seen[eid] != judgment:
                    raise SkillError('conflicting duplicate recall feedback: ' + eid)
                continue
            seen[eid] = judgment
            deduped.append(item)
        value['feedback'] = deduped
        if not isinstance(value.get('coverage'), str) or value['coverage'] not in {'sufficient', 'thin', 'missing', 'unknown'}:
            value['coverage'] = 'unknown'
        value['gap_query'] = value.get('gap_query', '') if isinstance(value.get('gap_query', ''), str) else ''
        value['needs_reprocess'] = value.get('needs_reprocess') is True
        reason = value.get('reprocess_reason', '')
        value['reprocess_reason'] = reason.strip() if isinstance(reason, str) else ''
        return value

    instruction = """用途：评价一次回忆，为后续检索提供有依据的反馈。
输入：当时的问题、候选事件、主认知实际可见与使用声明、回应交付状态及相关后续交流。事件代号仅在本请求有效。
目标任务：
候选相关性、进入上下文、实际使用、确实帮助了结果是不同的事情。没有后续证据时只评相关性，
不要宣称解决了问题。只能评价材料里有 event_id 的事件，不对没看过的事件评分。
对方后来的原话只作核对线索，区分纠正旧误和后来改主意，不能倒推当时已知。
零结果不自动表示失败；旁聊可能无需回忆，询问旧约定却缺证据才可能有缺口。计划不等于已交付，未引用不等于无用，未知不当成否定。
只有材料支持纠正旧认识、出现冲突或新的关系线索时才建议再加工；仅仅被召回或不相关不构成新认识。
输出：
输出 feedback 数组，每项 event_id、judgment(helpful/irrelevant/misleading/neutral)、reason。
每个 event_id 最多评价一次，不重复；凡标注「已送入回答模型」的事件必须逐条评价，不遗漏；「未送入回答模型（仅召回候选）」的条目可按相关性评价，用于排查排序是否误淘汰。
仅出现相同普通物件（如饮水机、白墙等）不足以证明是同一地点或支持结论；可能引起错误联想的标 misleading，仅局部相似但不足以支持判断的标 neutral，不要标 helpful。
说明具体贡献或问题，主观判断保留不确定性。遗漏只能在理由中说明，不能编造事件 ID。理由中引用原话只用「」括起，不用英文双引号。
可补充 coverage(sufficient/thin/missing/unknown)、gap_query、needs_reprocess(布尔)、reprocess_reason；缺乏依据时coverage为unknown，needs_reprocess为false。"""
    schema = {'type': 'object', 'additionalProperties': False, 'properties': {'feedback': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'properties': {'event_id': {'type': 'string'},
        'judgment': {'enum': ['helpful', 'irrelevant', 'misleading', 'neutral']},
        'reason': {'type': 'string'}}, 'required': ['event_id', 'judgment', 'reason']}}},
        'required': ['feedback']}
    schema['properties'].update({
        'coverage': {'enum': ['sufficient', 'thin', 'missing', 'unknown']},
        'gap_query': {'type': 'string'}, 'needs_reprocess': {'type': 'boolean'},
        'reprocess_reason': {'type': 'string'},
    })


class RecallReprocessingThought(MemoryThought):
    name = 'recall_reprocessing'
    required = ('candidates',)
    instruction = """你在回顾几段旧经历，发现新关系或修正原来的理解。
输出 candidates 数组，每项 content(新认识)、source_ids(所引用的 event_id)、relation(关系与依据)。
保留‘我现在认为’的认识性质，区分事实、解释与联想；不能把推测改写成当年的事实。
有 later_user_statement 时，它是当时回应之后的原话。能核实确有修订才提候选，同时引用旧原件和新原话，区分纠正旧误和后来变化。
不复制原事件，不因为被召回就生成新认识；没有新内容返回空数组。正文与理由中引用原话只用「」括起，不用英文双引号。
如果材料都是自省产生的认识，不对它们递归生成另一层回忆事件。"""
    schema = {'type': 'object', 'additionalProperties': False, 'properties': {'candidates': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'properties': {'content': {'type': 'string'},
        'source_ids': {'type': 'array', 'items': {'type': 'string'}}, 'relation': {'type': 'string'}},
        'required': ['content', 'source_ids', 'relation']}}}, 'required': ['candidates']}


class SituationReviewThought(MemoryThought):
    name = 'situation_review'
    required = ('operations',)
    instruction = """先读这个人、地点或行程已有的经验。回顾自身时只读我自己的行为经验。再逐项比较新材料改变了哪句话。没有旧经验时可以建立第一条；已有相同意思就沿用。补充、存疑、修正和撤回都要指出对应旧项和依据。每份 E 都须处置；sources 只引支持该项的 E。先判断这次多知道了什么，哪些下次仍能帮助我理解处境、熟悉关系或自然行动。已有认识能说明的细节和普通流水账可合并为一个 skip。
人物材料也可来自白描修订。人物、地点和自身经验都可由已接纳的自省提出修订，整理时间不能代替事发时间。给出的同源提示表示有重叠，换种说法不增加独立见证。新解释可以质疑旧判断，只有独立依据才可增强把握；若同一事件还支持一条内容确实不同的新经验，在 add 的 distinct_from 列出同源旧项 A，reason 写明新学到了哪一点。矛盾暂未解开时可将原项修为有条件、待核实的认识。
op 选 add 新增、merge 合并独立依据、revise 修正、withdraw 撤回、skip 不写。旧条目用本轮 A 代号，merge、revise、withdraw 必须指定 target；add、skip 的 target 为空。
effect 在 revise、withdraw 时区分 changed（后来才改变）与 mistaken（原判断当时就错了），其他填 none。content 是独立可读的完整新经验，撤回或不写时说明原因。要留存时，可给 brief（90字内）和 essence（40字内）供不同容量的视图选择；保留时间、适用条件、例外和不确定性，压缩会失真就省略。可用 cues 写至多六个下次适用时可能听到的说法，每个不超过24字，尤其是自身经验。省略无关的名字和隐私，不把本轮代号写进经验或 cues。
value 选 temporary、impact 或 reusable，reason 说明只对当时有用、对我的具体影响或下次如何使用。普通路过只在行程保留；连续见证的无名停留有明确影响或可复用价值时可保留独立地点经验。
保留人物与地点归属、适用条件和时间。一次性物品、偶然举动不写成长期特征。进入商店可以是同一行程中的一次停留。品牌、相似装潢和后来知道的商场名不能确定具体门店或回填其他停留，只使用能连回本次观察的归属。
【人物归属硬约束】地点或行程回顾中，只要某条操作的 content 出现具体人名，该操作 sources 列出的每一条 E 都必须在「本段已确认的人物」中列有此人；严禁把「未提供实名归属」的 E 与已确认人物的 E 合并进同一条含人名的操作。遇到同时有空间描述与人物在场时，必须拆成两条：含人名的操作只引已确认该人的 E，纯空间布局或无归属特征的操作只引其余 E 且正文不写任何具体人名。"""
    schema = {'type':'object','additionalProperties':False,'properties':{'operations':{'type':'array','items':{
        'type':'object','additionalProperties':False,'properties':{
            'op':{'enum':['add','merge','revise','withdraw','skip']},
            'target':{'type':'string'},'effect':{'enum':['none','changed','mistaken']},
            'value':{'enum':['temporary','impact','reusable']},'reason':{'type':'string'},
            'distinct_from':{'type':'array','uniqueItems':True,'items':{'type':'string'}},
            'cues':{'type':'array','maxItems':6,'items':{'type':'string','maxLength':24}},
            'content':{'type':'string'},'brief':{'type':'string','maxLength':90},
            'essence':{'type':'string','maxLength':40},'sources':{'type':'array','items':{'type':'string'}}},
        'required':['op','target','effect','value','reason','content','sources']}}},'required':['operations']}


class PressureComparisonThought(MemoryThought):
    name = 'pressure_comparison'
    required = ('ordered_ids', 'standard', 'admit_ids', 'discard_ids', 'outlets', 'reasons')
    max_output_tokens = 6144
    instruction = """评价匠石这次看到的自省候选。S 是待选整理，P 是人物范围，L 是地点，E 是来源，R 是仍有效的整理记忆。代号仅在本次有效。来源相同不等于独立佐证。
逐条看它比原经历多认识了什么，给出的依据支持到哪里，今后在哪种情境值得记住。个人经历本身的意义也可以构成理由。
有具体用途且依据足够的放进 admit_ids，并在 outlets 为每条选一个或多个去处。admit_ids 中的每一项都必须在 outlets 中给出对应出口，数量与编号须一一对应；未放进 admit_ids 的条目不必写进 outlets。memory 保存值得再想起的认识；personal_experience 保存匠石自身可借鉴的经验；person_experience 保存与该 P 相处的经验，仅有明确人物范围时可选；place_experience 仅用于有 L 依据的地点经验。每条 S 的 allowed_outlets 列出了该条按归属实际可选的出口，outlets.kinds 只能从中选择（未列出的 person_experience / place_experience 不可选）。仅选经验也可以。不要把一次交往概括为对方一贯如此。
先看已有记录。budget 按字节列出现有占用、总额、日和年余额与收紧起点。宽松时有独立用途即可收，收紧后普通项只能等量或减量替换。关键例外、明确约定或难以重建的联系才标 important，说明独立增加的理由。热度和近期未用均不能证明价值。
memory 可在 replace 列出同一事项的 R。只有新内容完整保留整组独有条件、原件和例外且优于维持原状才合并。仅在有直接纠错原件且旧说法确已失效时设 correction 为真。纠错替换可超日额和收紧线，仍受年额与总额限制，无需为此标 important。临时例外不可撤销长期约定，明确失效时间才填带时区的 valid_until，其余填空字符串。证据不足、范围不符或没看全就不替换。
只有复述、重复或缺乏保留理由的放进 discard_ids。其余留在试验区观察，说明还缺什么。两份名单都允许为空，二者不能重叠。容量有余也可以全部放弃。
ordered_ids 列出本次所有 S 各一次，按相对保留偏好排列。reasons 对每个 S 写 id 和 reason，交代该项去留的依据。推测要写明不确定性，不能声称见过未提供的原文或后续效果。
要求更新时，standard 用跨批可理解的文字总结取舍条件、与旧标准的变化及仍有疑问的地方，不写请求内代号。其余时候沿用旧标准。"""
    schema = {'type': 'object', 'additionalProperties': False, 'properties': {
        'ordered_ids': {'type': 'array', 'items': {'type': 'string'}}, 'standard': {'type': 'string'},
        'admit_ids': {'type': 'array', 'items': {'type': 'string'}},
        'discard_ids': {'type': 'array', 'items': {'type': 'string'}},
        'outlets': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False, 'properties': {
            'id': {'type': 'string'}, 'kinds': {'type': 'array', 'items': {
                'enum': ['memory', 'personal_experience', 'person_experience', 'place_experience']}},
            'important': {'type': 'boolean'}, 'replace': {'type': 'array', 'items': {'type': 'string'}},
            'correction': {'type': 'boolean'}, 'valid_until': {'type': 'string'}},
            'required': ['id', 'kinds']}},
        'reasons': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False, 'properties': {
            'id': {'type': 'string'}, 'reason': {'type': 'string'}}, 'required': ['id', 'reason']}}},
        'required': ['ordered_ids', 'standard', 'admit_ids', 'discard_ids', 'outlets', 'reasons']}


class ExperienceBudgetThought(MemoryThought):
    name = 'experience_budget'
    required = ()
    TIER_KEYS = ('l0', 'l1', 'l2', 'l3', 'l4')
    TIER_INSTRUCTION = """用途：将同一对象（人物、地点或匠石自身）的活跃经验按需压缩为比原文更短的完整中文视图。
经验共五档：l0（详档，默认 5000 字）、l1（较详，默认 2000 字）、l2（标准，默认 800 字）、l3（简要，默认 300 字）、l4（要点，默认 100 字）。程序只会把比原文更短、确实需要压缩的档位放进 limits；未列出的更高档位由程序直接沿用原文，绝不为高档位硬凑字数。
输入：回顾范围与对象名称、活跃经验条目 E1..En、本次需要生成的 limits（仅含待压档位及字数上限），以及可选的预算收紧提示。
要求：
1. 严格只输出 limits 中要求的档位字段与 reason。越靠前的档位保留越多关系、时间、适用条件、例外与不确定性；越短的档位越聚焦最关键边界与习惯。
2. 压缩可以删减次要细节与举例，但绝不能提高原有认识的确定程度：不得把推测、倾向、待核线索或「更稳妥的做法」改写成已证实的事实判断或肯定动机；必须保留原有确定度、关键适用条件、重要例外与已发生的纠正。
3. 每一档都必须是自然、独立可读的完整句子，绝不硬截断，不编造输入里没有的事实，也不出现 E1 等内部代号。
4. 严控每个输出档位的字数，目标写到 limits 上限的 75% 左右，绝对不要超过 limits 硬上限，保证完整收句不截断。
5. 正文与理由中引用原话只用「」括起，不用英文双引号。
6. 输出 JSON 对象，包含 limits 中的全部档位字段及 reason 字符串字段。"""
    BUDGET_INSTRUCTION = """用途：当某类经验（人物、地点或匠石自身）超出长期有效经验字节预算或显式设置的对象数量上限时，由匠石自主决定保留、压缩还是退场。
输入：预算情况（当前总字节数、字节上限、至少需腾出字节数；若设置了对象数量上限，则同时给出当前对象数、上限与需腾出名额），以及候选列表（名称、占用字节数、占用字数、条目数、最近更新/使用时间、可用动作、当前要点）。
要求：
1. 重要与否由匠石综合关系深度、长期可用价值、关键边界/禁忌与未完约定判断，不能只看字数多少或最近是否用过。
2. 严格只从每个候选项标注的「可用动作」中选择：keep（保留现状）、compress_l1（压到 2000 字档）、compress_l2（压到 800 字档）、compress_l3（压到 300 字档）、compress_l4（压到 100 字档）、retire（移除出活跃经验以腾出空间）。
3. 匠石自身范围下，O1..Ok 为单条经验，仅支持 keep 或 retire（不能选 compress_l*）；整体压档只能作用于 O0（匠石自身整体视图，且不能选 retire）。
4. 若某对象的当前字数本来就不超过目标压缩档位上限，或候选列表未开放该压缩档位，不要选无效压缩。
5. 必须切实释放超出部分：若超对象数量上限，至少要对相应数量的对象选 retire；若超字节上限，至少要让合计压缩或退场切实腾出空间。
6. 只允许引用输入里出现的代号，每个代号最多出现一次；reason 说明取舍理由，引用原话只用「」括起，不用英文双引号。
7. 输出 JSON 对象，包含 decisions 数组，每项含 id、action、reason。"""

    @classmethod
    def budget_schema(cls, data=None):
        all_actions = ('keep', 'compress_l1', 'compress_l2', 'compress_l3', 'compress_l4', 'retire')
        allowed: list[str] = []
        candidates = data.get('候选列表') if isinstance(data, dict) else None
        if isinstance(candidates, list) and candidates:
            seen = set()
            for item in candidates:
                if isinstance(item, dict) and isinstance(item.get('可用动作'), list):
                    for act in item['可用动作']:
                        if act in all_actions and act not in seen:
                            seen.add(act)
                            allowed.append(act)
        enum_values = allowed or list(all_actions)
        return {
            'type': 'object',
            'additionalProperties': False,
            'properties': {
                'decisions': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'additionalProperties': False,
                        'properties': {
                            'id': {'type': 'string'},
                            'action': {'enum': enum_values},
                            'reason': {'type': 'string'},
                        },
                        'required': ['id', 'action', 'reason'],
                    },
                },
            },
            'required': ['decisions'],
        }

    @classmethod
    def tier_schema(cls, keys=None):
        chosen = tuple(k for k in (keys or cls.TIER_KEYS) if k in cls.TIER_KEYS) or cls.TIER_KEYS
        props = {k: {'type': 'string'} for k in chosen}
        props['reason'] = {'type': 'string'}
        return {
            'type': 'object',
            'additionalProperties': False,
            'properties': props,
            'required': [*chosen, 'reason'],
        }

    TIER_SCHEMA = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'l0': {'type': 'string'},
            'l1': {'type': 'string'},
            'l2': {'type': 'string'},
            'l3': {'type': 'string'},
            'l4': {'type': 'string'},
            'reason': {'type': 'string'},
        },
        'required': ['l0', 'l1', 'l2', 'l3', 'l4', 'reason'],
    }
    BUDGET_SCHEMA = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'decisions': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'properties': {
                        'id': {'type': 'string'},
                        'action': {
                            'enum': [
                                'keep',
                                'compress_l1',
                                'compress_l2',
                                'compress_l3',
                                'compress_l4',
                                'retire',
                            ]
                        },
                        'reason': {'type': 'string'},
                    },
                    'required': ['id', 'action', 'reason'],
                },
            },
        },
        'required': ['decisions'],
    }
    instruction = TIER_INSTRUCTION
    schema = TIER_SCHEMA

    def _payload_from_request(self, request):
        import json
        raw = getattr(request, 'input_text', '') or ''
        try:
            data = json.loads(raw) if isinstance(raw, str) else {}
        except (TypeError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _stage_from_request(self, request):
        data = self._payload_from_request(request)
        if data.get('stage') == 'budget' or '候选列表' in data:
            return 'budget'
        return 'tier'

    def run(self, request):
        from dataclasses import replace
        data = self._payload_from_request(request)
        stage = 'budget' if (data.get('stage') == 'budget' or '候选列表' in data) else 'tier'
        if stage == 'budget':
            inst, sch = self.BUDGET_INSTRUCTION, self.budget_schema(data)
        else:
            limits = data.get('limits') if isinstance(data.get('limits'), dict) else {}
            keys = [k for k in self.TIER_KEYS if k in limits]
            inst, sch = self.TIER_INSTRUCTION, self.tier_schema(keys)
        previous = self.instruction, self.schema
        self.instruction, self.schema = inst, sch
        try:
            if not getattr(request, 'output_schema', None):
                request = replace(request, output_schema=sch)
            return super().run(request)
        finally:
            self.instruction, self.schema = previous

    def parse(self, data):
        if not isinstance(data, dict):
            raise SkillError('invalid experience budget output')
        if 'decisions' in data:
            items = data['decisions']
            if not isinstance(items, list):
                raise SkillError('invalid experience budget decisions')
            allowed = {'keep', 'compress_l1', 'compress_l2', 'compress_l3', 'compress_l4', 'retire'}
            cleaned = []
            for item in items:
                if (not isinstance(item, dict)
                        or not isinstance(item.get('id'), str) or not item['id'].strip()
                        or item.get('action') not in allowed
                        or not isinstance(item.get('reason'), str) or not item['reason'].strip()):
                    raise SkillError('invalid experience budget decision item')
                cleaned.append({
                    'id': item['id'].strip(),
                    'action': item['action'],
                    'reason': item['reason'].strip(),
                })
            return {'decisions': cleaned}
        if 'reason' not in data or not isinstance(data['reason'], str) or not data['reason'].strip():
            raise SkillError('empty experience view reason')
        tier_keys = [k for k in self.TIER_KEYS if k in data]
        if not tier_keys:
            raise SkillError('missing experience view tier fields')
        result = {'reason': data['reason'].strip()}
        for key in tier_keys:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                raise SkillError('empty experience view field: ' + key)
            result[key] = value.strip()
        return result
