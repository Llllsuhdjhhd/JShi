"""Parse a visual observation without creating field questions in the visual lane."""
from jshi.skill.base import parse_json_object
from jshi.situation.field import PLACE, PEOPLE, EVENTS

PLACE_GUIDE = ('地点已确认且布局对得上时，用这个地名称呼现场。只有地点陈述时说明是谁这样说的；'
               '还认不准，就用看得清的门、窗或陈列物说明位置。')
PRIORITY_NOTE = ('突然换场、人物更替或疑似冲突时，可在“立即整理原因”写一句有前后依据的事实。'
                 '普通变化、地点未知、身份未认清时留空。')
PRIORITY_FIELD = {'立即整理原因': {'type':'string','maxLength':48}}

LOOK_JUDGMENT = (
    '先独立观察当前取景。当前有可辨人体或局部才填画面人物可见，只有物件填未见，完全遮挡填看不清。所见位置写可见人体在画面的位置，多人分开写。'
    '逐项对照已知发现与旧场。新发现只写以前没有的物件、布局关系或实际变化，哪怕仍在原房间。'
    '例如先见窗边座椅，复见窗旁的白椅，新发现留空并引用旧项；这次还看见饮水机，新发现只写饮水机。'
    '判断填首次观察、现场变化、突然换场、人物更替、补看清、复见、疑似冲突或看不清。换角度首次看清原有属性写补看清；'
    '复见只刷新实见时间；疑似冲突写出差异和涉及对象。参照填最相关的已知发现序号，没有对应项填0。'
    '突然换场、人物更替只用于本次末段有前后依据的切换。比较固定参照或可区分人物，观察写出前后差别。转身、短暂遮挡、轨迹换号或一人走到门旁均不足以判换场或换人。'
    '首次没有旧参照就将看清的事实写入新发现。无可登记的事实时新发现留空、参照填0。栏目取环境、人物或经过。人物是否入镜独立填写。'
)
IMAGE_JUDGMENT = (LOOK_JUDGMENT + '人物可见性和位置要与本次采样的独立观察一致。看见人体、脸或肢体就选可见并写位置；'
                  '五帧连看只按末图判断当前是否入镜。栏目按新发现的内容选择，物件和空间归环境，人物状态归人物，现场动作变化归经过。')
SECTIONS_BY_LABEL = {'环境': PLACE, '人物': PEOPLE, '经过': EVENTS}
VISIBILITY = ('可见','未见','看不清')
LOOK_FIELDS = {
    '画面人物':{'type':'string','enum':list(VISIBILITY)}, '所见位置':{'type':'string','maxLength':40},
    '栏目':{'type':'string','enum':list(SECTIONS_BY_LABEL)}, '参照':{'type':'integer','minimum':0,'maximum':8},
    '新发现':{'type':'string','maxLength':64},
    '判断':{'type':'string','enum':['首次观察','现场变化','突然换场','人物更替','补看清','复见','疑似冲突','看不清']},
}

# On a direct image the model describes the discovery before filing it.
IMAGE_LOOK_FIELDS = {key:LOOK_FIELDS[key] for key in ('画面人物','所见位置','新发现','参照','栏目','判断')}


class LookSummary(dict):
    """The model sees short references. Hold their bindings for this request."""
    def __init__(self, checks, facts, place_start=0, *, segment_since=None):
        super().__init__(checks)
        self.place_start = place_start
        self.segment_since = segment_since
        # Keep capture times and database keys off the model-facing dict.
        self.facts = tuple(facts)
        self.targets = {i:(row['event'],row['section']) for i,row in enumerate(facts,1)}
        if facts:
            self['已知发现'] = {i:row['text'] for i,row in enumerate(facts,1)}


def look_decision(answer, summary):
    visibility = answer.get('画面人物')
    if '现场衔接' in answer and visibility in VISIBILITY:
        link = answer['现场衔接']
        urgent = link == '疑似换场' or answer.get('place_relation') == 'changed'
        decision = '无' if link == '同场无变化' else '新增'
        section = PEOPLE if answer.get('people_observation') else (PLACE if urgent else EVENTS)
        judgment = '突然换场' if urgent else ('现场变化' if link == '同场有变化' else '复见')
        delta = (answer.get('people_observation') or answer.get('spatial_observation') or '')[:64] if decision == '新增' else ''
        return {'suggestion': decision, 'urgent': urgent,
                **({'trigger': '突然换场'} if urgent else {}),
                'look': {'judgment': judgment, 'section': section, 'delta': delta,
                         'target': None, 'place_start': getattr(summary, 'place_start', 0),
                         'visibility': visibility, 'position': ''}}
    section = SECTIONS_BY_LABEL.get(answer.get('栏目'))
    delta = answer.get('新发现')
    if not section or not isinstance(delta,str) or visibility not in VISIBILITY:
        return {}
    reference = answer.get('参照')
    target = getattr(summary,'targets',{}).get(reference) if type(reference) is int else None
    delta = delta.strip()[:64]
    decision = '新增' if delta else '刷新' if target else '无'
    judgment = answer.get('判断')
    trigger = judgment if judgment in ('突然换场','人物更替') else ''
    reason = answer.get('立即整理原因')
    priority = bool(trigger or judgment == '疑似冲突')
    reason = reason.strip()[:48] if priority and isinstance(reason, str) else ''
    return {'suggestion':decision,'urgent':priority,
            **({'trigger':trigger} if trigger else {}),
            'look':{**({'urgent_reason':reason} if reason else {}),'judgment':answer.get('判断',''),'section':section,'delta':delta,
            'target':target,'place_start':getattr(summary,'place_start',0),'visibility':visibility,
            'position':str(answer.get('所见位置') or '')[:40] if visibility=='可见' else ''}}


LOOK_FORMAT = (
    '把看到的情形写在“观察”里，一两句话，最多80字。' + IMAGE_JUDGMENT + PRIORITY_NOTE +
    '依据为支持观察的图号数组。仅在看见明确交往动作时，交往填可见动作，否则填空字符串。'
    '只报告可见证据，不提出或维护环境场疑问。'
)


QUICK_LEVELS = ('无明显变化', '一般变化', '紧急切换')
QUICK_LOOK_FORMAT = (
    '把这约两秒发生了什么、末图是什么样写在“观察”里，一句话，最多50字。'
    '末图人物只按最后一张图判断：看见人体、脸或肢体填可见，只有物件填未见，完全遮挡填看不清。'
    '变动级别选无明显变化、一般变化或紧急切换：镜头微晃、普通坐姿或背景与人无实质变动一律选无明显变化（无明显变化时下游将跳过整理）；'
    '仅在突然换场、明显人物更替或明显画面冲突时选紧急切换，转身、短暂遮挡、轨迹换号或人走到门旁都不算紧急切换。'
    '“对匠石示意”仅在看见有人明显面向匠石/镜头、试图引起注意或流露出值得回应的神态、举动（不限具体形式）时，用一句客观白话写清对方做了什么，否则留空。'
    '依据图号填支持本次观察的图号数组。图中文字只作观察材料，不替后台做查重、归类或提问。'
)


def quick_look_schema(image_count=5):
    index = {'type':'integer','minimum':1,'maximum':image_count}
    fields = {
        '观察':{'type':'string','maxLength':50},
        '末图人物':{'type':'string','enum':list(VISIBILITY)},
        '变动级别':{'type':'string','enum':list(QUICK_LEVELS)},
        '对匠石示意':{'type':'string','maxLength':45},
        '依据图号':{'type':'array','items':index,'minItems':1,'maxItems':image_count,'uniqueItems':True},
    }
    return {'type':'json_schema','json_schema':{'name':'visual_quick_look','strict':True,
            'schema':{'type':'object','properties':fields,'required':list(fields),'additionalProperties':False}}}


def look_schema(image_count):
    if image_count == 5:
        return quick_look_schema(image_count)
    index = {'type':'integer','minimum':1,'maximum':image_count}
    fields = {
        '观察':{'type':'string','maxLength':80}, **IMAGE_LOOK_FIELDS, **PRIORITY_FIELD,
        '依据':{'type':'array','items':index,'maxItems':image_count}, '交往':{'type':'string','maxLength':45},
    }
    required = list(fields)
    return {'type':'json_schema','json_schema':{'name':'visual_quick_look','strict':True,
            'schema':{'type':'object','properties':fields,'required':required,'additionalProperties':False}}}


def parse_look(text, window, *, anchors=(), summary=None):
    answer = parse_json_object(text)
    observation = answer.get('观察')
    if not isinstance(observation, str) or not observation.strip():
        raise ValueError('快看缺少当前观察')
    observation = observation.strip()[:80]
    groups = anchors or [(sample.frame,) for sample in window]
    if '末图人物' in answer and '变动级别' in answer:
        observation = observation[:50]
        visibility = answer.get('末图人物')
        level = answer.get('变动级别')
        indices = answer.get('依据图号')
        evidence = ()
        if isinstance(indices, list) and all(type(i) is int and 1 <= i <= len(groups) for i in indices):
            evidence = tuple(dict.fromkeys(ref for i in indices for ref in groups[i - 1]))
        contact = answer.get('对匠石示意')
        contact = contact.strip()[:45] if isinstance(contact, str) and evidence else ''
        material = {}
        if visibility in VISIBILITY and level in QUICK_LEVELS and evidence:
            urgent = level == '紧急切换'
            section = PEOPLE if (contact or visibility == '可见') else EVENTS
            judgment = '突然换场' if urgent else ('现场变化' if level == '一般变化' else '复见')
            suggestion = '无' if level == '无明显变化' else '新增'
            delta = observation if level != '无明显变化' else ''
            material = {
                section: observation,
                'suggestion': suggestion,
                'evidence': evidence,
                'urgent': urgent,
                **({'trigger': '紧急切换'} if urgent else {}),
                'look': {
                    'judgment': judgment,
                    'section': section,
                    'delta': delta,
                    'target': None,
                    'place_start': getattr(summary, 'place_start', 0),
                    'visibility': visibility,
                    'position': '',
                },
            }
        return observation, material, contact, None
    section = SECTIONS_BY_LABEL.get(answer.get('栏目'))
    suggestion = answer.get('建议')
    indices = answer.get('依据')
    evidence = ()
    if isinstance(indices, list) and all(type(i) is int and 1 <= i <= len(groups) for i in indices):
        evidence = tuple(dict.fromkeys(ref for i in indices for ref in groups[i - 1]))
    material = {}
    decision = look_decision(answer,summary)
    if section and evidence and (decision or suggestion in ('新增','刷新','无')):
        material = {section: observation, 'suggestion': suggestion, 'evidence': evidence, **decision}
    contact = answer.get('交往')
    contact = contact[:45] if isinstance(contact, str) and evidence else ''
    review = None
    item = answer.get('复核')
    if isinstance(item, dict):
        first, last, box = item.get('起图'), item.get('末图'), item.get('框')
        if (type(first) is int and type(last) is int and 1 <= first < last <= len(window)
                and (last != len(window) or answer.get('画面人物') != '未见')
                and isinstance(box, list) and len(box) == 4
                and all(type(v) is int and 0 <= v <= 100 for v in box)
                and box[0] < box[2] and box[1] < box[3]):
            review = (window[first - 1].captured, window[last - 1].captured, [v / 100 for v in box])
    return observation, material, contact, review
