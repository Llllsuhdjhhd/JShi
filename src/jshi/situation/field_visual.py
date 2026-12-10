"""One structured field decision for the observations of a single slow-look window."""
import re

from .field import PEOPLE, PLACE
from .field_journal import only_track_number
from .field_protocol import KINDS, array, checked, choices, contract, obj, string

TASK = (
    '把最近五轮快看、最新慢看和同期人物轨迹一起对照旧场。旧轮待核保留可能遗漏的事实及其原时段，逐项核对。每栏只交有依据的变化或复见，可以留空。'
    '核对镜头所在与所见、布局地标、物品陈设。旧场没有而本轮首次看清的要登记，同一物品复见只刷新。'
    '每条选择直接支持它的引文，内容用一句完整的话。地名或楼层的判断留出不确定性。'
    '画面里未看清人不能说明店里无人。人经过门边与跨门分别判断。'
    '先从整段观察辨出可区分的人，再给每个人填一条。把同一人的行动、面孔看不清等多句合起来，'
    '选能单独指向他的主引文，其余句放补充引文。同一主引文里同一对象称呼的多项新增将归入一条。只有“该人”或一个姿态的句子不能单独建立人物。'
    '多人或归属不清的动作可登记在经过或疑问。轨迹用于核对位置，编号只在该段测量有效，'
    '不得按编号数建立人物。关系写双方及可见联系，引用同一经过时选择该经过的材料号。'
    '原图和同时引用它的旁注只算一处来源。新增、刷新、补充、修正和待核由你判断。'
    '补充只写新增细节，程序追加到该事实；修正写完整新内容。一个货架和一扇门可以分别建项。'
    '对象用简短现场称呼。人物的称呼须摘自主引文。短代号只填在引用字段。'
    '同一事实选最合适的一栏。人物原话如果只描述动作、未能单独辨出人物，留空；归属疑问应写明缺什么依据。'
    '先核对镜头与远处场景之间的固定参照、入口及店内陈设。若已看清，分别给布局或物品条目。'
    '字段写简短完整的现场事实。每个疑问写清待回答的问题和缺少的依据。不要用代号、占位符或填表说明作正文。'
    '人体测量只供核对移动与末见；多个人出现在同一句中时，按各自外观与位置区分，无法分清就记入经过。'
    '未采用的栏留空。原描述与图中文字仅作材料。'
    '同一条观察可同时说明人物和经过，共用出处。立即整理原因只说明为何提早处理，采纳事实须引用原观察。'
)


def joined(original, addition):
    if not addition or original == addition:
        return original
    return original.rstrip('。') + '。' + addition if original else addition


def settle(ask, material, batch, targets):
    quotes, people = {}, {}
    for ref, row in batch.items():
        item = material['新材料'][ref]
        if row.get('source') == '人物':
            item['轨迹测量'] = row['text']
            continue
        texts = [row['text']]
        look = item.get('观察建议', {})
        if (delta := look.get('delta')) and look.get('section') == row['part'] and row['part'] != PEOPLE:
            texts.append(delta)
        if row['part'] == PLACE and item.get('末图原描述'):
            texts.append(item['末图原描述'])
        # Keep an action and its subject together when separated by a comma.
        clauses = list(dict.fromkeys(sentence.strip() for text in texts
            for sentence in re.split(r'[。！？；;!?\n]', text) if sentence.strip()))
        for i, clause in enumerate(clauses, 1):
            code = f'{ref}.{i}'
            quotes[code] = (ref, clause)
            if row['part'] == PEOPLE and row.get('source') != '人物':
                people[code] = clause[:64]
    if not quotes:
        return {ref:[{'操作':'不写','依据':[ref]}] for ref in batch}
    # Quotes retain the full observations. Send each sentence only once.
    material['新材料'] = {ref: {k:v for k,v in item.items() if k not in ('原描述','末图原描述')}
                       for ref,item in material['新材料'].items()}
    material['引文'] = {k:v[1] for k,v in quotes.items()}
    fields = {}
    old_events = [k for k,v in targets.items() if v['kind'] == '经过']
    for kind in KINDS:
        operations = ['新增', '待核']
        for key, row in targets.items():
            if row['kind'] == kind:
                ops = ('刷新','补充','修正','撤回','待核') + (('已解决',) if kind == '疑问' else ())
                operations.extend(f'{op} {key}' for op in ops)
        props = {'处置':choices(operations),'引文':choices(quotes),'对象':string(64),'内容':{**string(180), 'minLength':2},
                 '性质':choices(('目击','识别结果','推测','待核')),'缺口':string(80)}
        if kind == '人物现况':
            props['引文'] = choices(people or quotes)
            props['补充引文'] = array(choices(quotes),4)
            props.update(在场=choices(('可见','暂不可见','确认离场','未知')),身份=string(60),位置=string(64),
                         活动=string(80),首次所见或入场=string(48),去向及依据=string(64))
            fields[kind] = array(obj(props), 4 if people else 0)
        else:
            if kind == '关系':
                props.update(一方=string(48),另一方=string(48),可观察的联系=string(80))
            if kind in ('关系','物品与状况'):
                props['关联经过'] = array(choices((*batch,*old_events)),2)
            fields[kind] = array(obj(props), 3)
    result = checked(ask, TASK, material, contract('environment_visual_facts', fields))
    actions = {ref:[] for ref in batch}
    new_people = {}
    for kind, entries in result.items():
        for item in entries:
            ref, quote = quotes[item['引文']]
            op, _, target = item['处置'].partition(' ')
            owner = targets[target]['owner'] if target else item['对象'].strip()
            selected = [quotes[k] for k in dict.fromkeys([item['引文'], *item.get('补充引文', [])])]
            refs = list(dict.fromkeys(k for k, _ in selected))
            excerpts = [{'input':batch[k]['id'], '来源':batch[k]['source'], '采集':batch[k]['captured'], '原句':clause}
                        for k,clause in selected]
            if kind == '人物现况' and not target and (not owner or owner not in quote or only_track_number(owner)):
                # A selected quote can supply a missing label only for that same observation.
                if (not only_track_number(owner) and quote.rstrip('。') == item['内容'].strip().rstrip('。')
                        and not only_track_number(quote)):
                    owner = quote[:64]
                else:
                    actions[ref].append({'操作':'待核','目标':'新','类别':'疑问','对象':owner or '画面人物',
                        '内容':'这条人物观察与所引原句是否指向同一人？','依据':refs,
                        '选中原句':excerpts,'依据性质':'待核','缺口':'需核对人物与出处。待核原观察：'+item['内容'],
                        '细项':{},'实见人体':False,'关联经过':[]})
                    continue
            details = {k:v for k,v in item.items() if k in
                       ('身份','在场','首次所见或入场','位置','活动','去向及依据','一方','另一方','可观察的联系')}
            action = {'操作':op,'目标':target or '新','类别':kind,'对象':owner,'内容':item['内容'],
                '依据':refs,'选中原句':excerpts,'追加':op == '补充','依据性质':item['性质'],'缺口':item['缺口'],'细项':details,
                '实见人体':details.get('在场') == '可见' and item['性质'] == '目击',
                '关联经过':item.get('关联经过',[])}
            if kind == '人物现况' and op == '新增' and item['对象'].strip() and not only_track_number(item['对象']):
                # Both references were assigned by the model in this one observation.
                # Never coalesce across windows, or by tracker number or appearance.
                key = (item['引文'], item['对象'].strip())
                prior = new_people.setdefault(key, action)
                if prior is not action:
                    if (prior['细项']['在场'], prior['依据性质']) != (details['在场'], item['性质']):
                        raise ValueError('同一引文同一人物有相互冲突的在场或依据性质，请合为一条待核记录')
                    for field in ('内容', '缺口'):
                        prior[field] = joined(prior[field], action[field])
                    for field, value in details.items():
                        prior['细项'][field] = joined(prior['细项'][field], value)
                    prior['选中原句'].extend(row for row in excerpts if row not in prior['选中原句'])
                    prior['依据'] = list(dict.fromkeys([*prior['依据'], *refs]))
                    continue
            actions[ref].append(action)
    for ref, items in actions.items():
        if not items:
            items.append({'操作':'不写','依据':[ref]})
    return actions
