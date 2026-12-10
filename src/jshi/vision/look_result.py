"""Parse a visual observation without creating field questions in the visual lane."""
from jshi.skill.base import parse_json_object
from jshi.situation.field import PLACE, PEOPLE, EVENTS

LOOK_JUDGMENT = (
    '先独立观察当前取景。当前有可辨人体或局部才填画面人物可见，只有物件填未见，完全遮挡填看不清。所见位置写可见人体在画面的位置，多人分开写。'
    '逐项对照已知发现与旧场。新发现只写以前没有的物件、布局关系或实际变化，哪怕仍在原房间。'
    '例如先见窗边座椅，复见窗旁的白椅，新发现留空并引用旧项；这次还看见饮水机，新发现只写饮水机。'
    '物件改称、换角度、补写颜色或仅见已知布局的一部分都只刷新。参照填最相关的已知发现序号，没有对应项填0。'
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
}

# On a direct image the model describes the discovery before filing it.
IMAGE_LOOK_FIELDS = {key:LOOK_FIELDS[key] for key in ('画面人物','所见位置','新发现','参照','栏目')}


class LookSummary(dict):
    """The model sees short references. Hold their bindings for this request."""
    def __init__(self, checks, facts, place_start=0):
        super().__init__(checks)
        self.place_start = place_start
        self.targets = {i:(row['event'],row['section']) for i,row in enumerate(facts,1)}
        if facts:
            self['已知发现'] = {i:row['text'] for i,row in enumerate(facts,1)}


PLACE_GUIDE = '地点已经确认、眼前的布局也对得上时，用这个地名称呼现场。地点还认不准，就用门、桌、窗等看得清的参照说清位置。'
FIELD_GUIDE = (
    '给环境场的记录：画面人物按末图填可见、未见或看不清。看见人就写所见位置。把这次才知道的一件事填进新发现，栏目选环境、人物或经过。'
    '已有发现能说明同一件事，就留空并填它的参照序号；没有对应项填0。'
    '如果现在就需要重整对现场的认识，在“立即整理原因”里写出触发它的事实，例如有人刚进门加入交谈。'
    '平常观察、已经处理过的事都留空。'
)
PRIORITY_FIELD = {'立即整理原因': {'type':'string','maxLength':48}}


def look_decision(answer, summary):
    section = SECTIONS_BY_LABEL.get(answer.get('栏目'))
    delta = answer.get('新发现')
    visibility = answer.get('画面人物')
    if not section or not isinstance(delta,str) or visibility not in VISIBILITY:
        return {}
    reference = answer.get('参照')
    target = getattr(summary,'targets',{}).get(reference) if type(reference) is int else None
    delta = delta.strip()[:64]
    if delta.rstrip('。') in ('无', *SECTIONS_BY_LABEL):
        delta = ''
    decision = '新增' if delta else '刷新' if target else '无'
    reason = answer.get('立即整理原因')
    reason = reason.strip()[:48] if isinstance(reason,str) else ''
    return {'suggestion':decision,'look':{'section':section,'delta':delta,
            **({'urgent_reason':reason} if reason and reason.rstrip('。') != '无' else {}),
            'target':target,'place_start':getattr(summary,'place_start',0),'visibility':visibility,
            'position':str(answer.get('所见位置') or '')[:40] if visibility=='可见' else ''}}


LOOK_FORMAT = (
    '\n把看到的情形写在“观察”里，一两句话，最多80字。依据填支持这段话的图号。交往填看清的互动动作，没有就留空。'
    '\n' + FIELD_GUIDE
)


def look_schema(image_count):
    index = {'type':'integer','minimum':1,'maximum':image_count}
    fields = {
        '观察':{'type':'string','maxLength':80}, **IMAGE_LOOK_FIELDS, **PRIORITY_FIELD,
        '依据':{'type':'array','items':index,'maxItems':image_count}, '交往':{'type':'string','maxLength':45},
    }
    required = list(fields)
    if image_count == 5:
        fields['复核'] = {'type':'object','properties':{'起图':index,'末图':index,
            '框':{'type':'array','minItems':4,'maxItems':4,'items':{'type':'integer','minimum':0,'maximum':100}}},
            'required':['起图','末图','框'],'additionalProperties':False}
    return {'type':'json_schema','json_schema':{'name':'visual_quick_look','strict':True,
            'schema':{'type':'object','properties':fields,'required':required,'additionalProperties':False}}}


def parse_look(text, window, *, anchors=(), summary=None):
    answer = parse_json_object(text)
    observation = answer.get('观察')
    if not isinstance(observation, str) or not observation.strip():
        raise ValueError('快看缺少当前观察')
    observation = observation.strip()[:80]
    section = SECTIONS_BY_LABEL.get(answer.get('栏目'))
    suggestion = answer.get('建议')
    indices = answer.get('依据')
    groups = anchors or [(sample.frame,) for sample in window]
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
