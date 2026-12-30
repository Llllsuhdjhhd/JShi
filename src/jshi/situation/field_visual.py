"""One structured field decision for the observations of a single slow-look window."""
import re
import json

from .field import PEOPLE, PLACE
from .field_journal import _saved_visual_identity, only_track_number
from .field_protocol import KINDS, PERSPECTIVE, SPACE_KEYS, ROLE_KEYS, PRIOR_CONTEXT, array, checked, choices, contract, obj, string

_UNRESOLVED_MENTION = '这条人物观察与所引原句是否指向同一人？'

TASK = PRIOR_CONTEXT + PERSPECTIVE + (
    '把最近快看、最新慢看和同期人物轨迹一起对照旧场，维护唯一一份跨越近约30分钟、始终以当下为重心的当前环境场（以原地增删改为主，严禁流水账式叠建重复条）。旧轮待核保留可能遗漏的事实及其原时段，逐项核对。每栏只交有依据的变化或复见，无新变化可以留空。'
    '【静态环境·维护一份】同一房间或空间只维护1条当前环境主卡：把本轮看清的布局、门框、橱柜、吊灯、开关及常规物品全部整合进唯一的“所在与所见”主卡（已有则原地修正/补充/刷新）；“布局与地标”“物品与状况”直接留空[]，严禁在所处环境里写人物；没有明确具体地名时“地点识别”也必须留空[]。'
    '【动态换场·重心切新】严禁另起第二个环境场。同一大环境内切换子场所（如商场里从商店A到商店B、家里从客厅到厨房）时，保留大环境脉络，把当下“所在与所见”重心切到新子场所持续增删改，并在“经过”将前子场所压成简明背景交代；确认彻底离开旧大环境进入全新处所（如从教室进入体育馆）时，撤回旧场所的环境卡及过时旧场疑问，在“经过”留1条100至200字的前一处环境简要总结（写清从哪来、关键人与事及如何进入新处），再把重心切到新空间的唯一1条“所在与所见”主卡。'
    '【环境场总预算】对照材料中的“环境场字数”（按当前环境场渲染总字数计，上限见“总字数上限”），自主把整份当前环境场控制在上限以内；接近或超出上限时，优先原地压缩冗长旧项、合并同类内容或撤回已过时的旧经过与旧疑问，保留核心现状、身份、地点与仍影响下一步的有效疑问；若材料附带“字数复核”，必须按提示压减后再提交。'
    '每条选择直接支持它的引文，内容用一句完整的话。地名或楼层的判断留出不确定性。'
    '“随身物复核”须先对上同一人物和连续轨迹。若慢看从两图看清物件固定在背景，用人物、环境各自的本轮引文分别修正，撤回失去前提的疑问。'
    '若复核为无法判断，旧物件只留在原时段，当前不再肯定它随身，也不声称它不存在或归于背景。'
    '完整写出仍成立的现况，改掉依赖旧物件的外观称呼，保留已确认姓名。勿只刷新或追加，勿编成穿脱经过。对应不清时不改原人。'
    '画面里未看清人不能说明店里无人。人经过门边与跨门分别判断。'
    '先从整段观察辨出可区分的人，再给每个人填一条（一人一条，已有旧人物直接刷新/补充/修正，绝不换说法新建第二条）。把同一人的行动、面孔看不清等多句合起来，'
    '选能单独指向他的主引文，其余句放补充引文。同一主引文里同一对象称呼的多项新增将归入一条。只有“该人”或一个姿态的句子不能单独建立人物。'
    '经过只记真实动作、人员进出、物件增减或动态换场，静止站位或重复画面绝不记经过。多人或归属不清的动作可登记在经过或疑问。轨迹用于核对位置，编号只在该段测量有效，'
    '不得按编号数建立人物。关系写双方及可见联系，未见互动直接留空，引用同一经过时选择该经过的材料号。'
    '原图和同时引用它的旁注只算一处来源。新增、刷新、补充、修正、撤回和待核由你判断。'
    '补充只写新增细节，程序追加到该事实；修正写完整新内容。'
    '对每个可区分个体给一条人物现况，即使不知道名字。对象用外观或位置简称，指人原词逐字摘自主引文。'
    '例如原句“车旁撑伞的人向左走”，对象可写“撑伞人”，指人原词填“撑伞的人”。编号只填轨迹字段。多人合称不能充当一个人。'
    '把人对应到引文同期的一个轨迹段，说明哪处位置、移动方向或外观支持对应；缺少依据选未定。'
    '只在所引采集时段内对应。交叉、重检或换镜头后归属接不上，标待核，保留各段可见的动作。'
    '每条经过当场选择参与者的那一句人物引文；可选多位。跨过边界、在门边停下分别判断。站在边上旁观的人不用选。'
    '同一人物栏只写一个人。几个人的合称只写关系、经过或疑问。人物现况的「身份」只写画面中这个人的身份；声纹属于谁、画外另一人的发言归属不确定，只记在对应经过或疑问里。程序已按轨迹段确认的容貌身份优先，不能因为同场另一人的声纹候选把画面人物改写成待核，也不能把别人的话写进此人的自述。匠石自己说过的话不能标成当事人自述，也不能单独当作看见了穿戴或物件的依据。对方明确否认某项外观时，撤回或降级旧事实，不能只追加一条经过。同一时段快看与慢看对穿戴或固定物件冲突时，以慢看为准，不据此新建人物。不同引文用词可以不同，须能指出是同一段动作。'
    '人物栏的关联经过只选已建立的旧经过。本段的对应强度只回答这一时段能否对上，未知姓名无需降低本段对应的强度。'
    '按采集时刻接续近半小时变化。回顾相关环境和人物此前的位置、关系和动作。若是此前变化的延续选其H号；新段或无法接上选无，把断点写入缺口。'
    '同一事实选最合适的一栏。人物原话如果只描述动作、未能单独辨出人物，留空；归属疑问应写明缺什么依据。'
    '字段写简短完整的现场事实，正文不写临时图号（如“图6”“图10”）。普通静态物品、陈设、护栏颜色或招牌细节等无关背景，按实标目击且缺口留空，不要编造待核缺口。'
    '【处境问题·为何提疑问】只记录影响当前相处、定位或行动的未知信息。直接写成有对象和依据的自然问题，如“眼前这位是刚才离开的那个人吗？”已经约好要做的事交给留心事项。先看本场已播完的约定回应，不能把同一次招呼或履约改成疑问再触发。只有新的独立疑点才另提问。已问过且没有新依据时等对方回应。已有答复或已过时就标已解决或撤回，没有真实缺口则留空。'
    '不要用代号、占位符或填表说明作正文。'
    '人体测量只供核对移动与末见；多个人出现在同一句中时，按各自外观与位置区分，无法分清就记入经过。'
    '未采用的栏留空。原描述与图中文字仅作材料。'
    '同一条观察可同时说明人物和经过，共用出处。立即整理原因只说明为何提早处理，采纳事实须引用原观察。'
)


LABEL_TASK = (
    '有的人物条目没有引对原句。对照该人物的可见特点、动作、同期人物原句及经过，选择确实能单独指向此人的一句。'
    '称呼用简短的现场名称，指人原词只摘专指这一人的最短连续文字。同一句有两人时要分别摘出指向各人的那一段。原来选错句可以更正；没有这样一句就选无，不补人。'
    '轨迹只选该句可用的一段，写明位置或方向依据。未知姓名仍可本段对应；交叉前后接不上选待核。'
    '逐条选此人实际参与的经过。仅仅同时在场、颜色类似或编号相同不够。'
)


def repair_labels(ask, entries, quotes, people, material, events):
    pending = {f'人{i}':entry for i,entry in enumerate(entries,1)
               if entry['处置'] in ('新增','待核') and (only_track_number(entry['对象'])
                   or not (entry['对象'] and entry['对象'] in quotes[entry['引文']][1])
                   and (not entry['指人原词'].strip() or entry['指人原词'].strip() not in quotes[entry['引文']][1]))}
    if not pending:
        return
    options = {q:{'原句':quotes[q][1], **{k:v for k,v in material['新材料'][quotes[q][0]].items()
                 if k in ('相对本批末条秒','同期可选轨迹段')}} for q in people}
    events = {f'经过{i}':{'对象':e['对象'],'原句':quotes[e['引文']][1],'内容':e['内容']} for i,e in enumerate(events,1)}
    segments = material['轨迹段']
    request = {'需核对的人':{k:v['内容'] for k,v in pending.items()}, '人物原句':options, '轨迹段':segments, '本批经过':events}
    decision = obj({'引文':choices(('无',*options)), '称呼':string(16), '指人原词':string(64),'对应轨迹段':choices(('未定',*segments)),
                    '对应状态':choices(('本段对应','待核')),'对应依据':string(96),
                    '关联经过':array(choices(events),len(events)) if events else array(string(64),0)})
    response = checked(ask, LABEL_TASK, request, contract('environment_person_phrases',{k:decision for k in pending}))
    for code, entry in pending.items():
        selected = response[code]
        phrase = selected['指人原词'].strip()
        ref = selected['引文']
        if ref in options and phrase and phrase in quotes[ref][1] and not only_track_number(phrase):
            name = selected['称呼'].strip()
            # The corrected wording must refer to this individual even when the quote mentions peers.
            label = name if name and name in phrase and not only_track_number(name) else phrase
            entry.update(对象=label, 指人原词=phrase, 引文=ref, 内容=phrase, 补充引文=[],
                         性质='目击',在场='未知',身份='未知',位置='',活动='',首次所见或入场='',去向及依据='',
                         缺口='' if selected['对应状态']=='本段对应' else '所见人物与轨迹的对应待核。',
                         核对经过=selected['关联经过'], **{k:selected[k] for k in ('对应轨迹段','对应状态','对应依据')})
        else:
            entry['无人物原句'] = True


REFRESH_TASK = (
    '这几条人物处置选择了只刷新，但填写的位置、活动或在场状态与旧项措辞不同。逐条比较旧项、当前观察与原句。'
    '若只是措辞不同且仍是同一状态，选原样复见；实际移动、改变活动或这次看清了不同细节，选更新现况。'
    '若无法把前后两人接上，选另段待核。按事实判断，衣着相似与轨迹号相同不足以认定是同一人。'
)


def review_refreshes(ask, entries, targets, quotes):
    pending, material = {}, {}
    for i, entry in enumerate(entries, 1):
        op, _, ref = entry['处置'].partition(' ')
        if op != '刷新' or ref not in targets:
            continue
        old = json.loads(targets[ref].get('details') or '{}')
        fields = ('位置','活动','在场')
        if not any(entry[k].strip() and entry[k] != old.get(k) for k in fields):
            continue
        code = f'人{i}'
        pending[code] = entry
        material[code] = {'旧项':{k:old.get(k,'') for k in fields},'旧认识':targets[ref]['text'],
                          '此次填写':{k:entry[k] for k in fields},'当前引文':quotes[entry['引文']][1],
                          '轨迹对应':entry.get('对应依据','未定')}
    if pending:
        verdicts = checked(ask, REFRESH_TASK, material, contract('environment_person_refresh',
                           {k:choices(('原样复见','更新现况','另段待核')) for k in pending}))
        for code, verdict in verdicts.items():
            entry = pending[code]
            if verdict == '更新现况':
                entry['处置'] = entry['处置'].replace('刷新','修正',1)
            elif verdict == '另段待核':
                entry.update(处置='待核',对应状态='待核',接续前段='无')


def joined(original, addition):
    if not addition or original == addition:
        return original
    return original.rstrip('。') + '。' + addition if original else addition


def _corrections(batch, targets):
    # Bind a slow observer's private fact reference to this settlement's aliases.
    # Its two observations must still be paired, even after queue compaction.
    by_id = {str(row['id']): key for key, row in targets.items() if 'id' in row}
    result = {}
    for ref, row in batch.items():
        if row['source'] != '慢看' or row['part'] not in (PEOPLE, PLACE):
            continue
        meta = json.loads(row.get('meta') or '{}')
        correction = meta.get('visual_correction') or meta.get('visual_recheck')
        if not correction or correction['fact'] not in by_id:
            continue
        key = by_id[correction['fact']]
        prior = targets[key]
        sources = correction['sources']
        confirmed = bool(correction['new'])
        if (prior['kind'] != '人物现况' or prior.get('basis_type') == '自述'
                or correction['old'] not in prior['text'] or prior['captured'] >= row['captured']
                or len(sources) != (2 if confirmed else 1)
                or (confirmed and sources[0]['captured'] >= row['captured'])
                or sources[-1]['captured'] != row['captured'] or sources[-1]['frame'] != meta.get('sample_frame')
                or [s['frame'] for s in sources] != meta.get('evidence')
                or (row['part'] == PLACE and confirmed and correction['new'] not in row['text'])):
            continue
        group = result.setdefault((row['event'], key), {'旧项': key, '原随身物': correction['old'],
                                '现物词': correction['new'], '依据': correction['reason']})
        group[row['part']] = ref
    return [item for item in result.values() if PEOPLE in item and PLACE in item]


def settle(ask, material, batch, targets, *, segments=None, predecessors=None):
    segments = segments or {}
    predecessors = predecessors or {}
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
    event_people = {}
    frames = {f for item in material['新材料'].values() for f in item.get('共同出处', ())}
    presence = ['可见','暂不可见','未知']
    if len(frames) >= 2 or any(row['kind']=='人物现况' for row in targets.values()):
        presence.append('确认离场')
    for kind in KINDS:
        operations = ['新增', '待核']
        for key, row in targets.items():
            if row['kind'] == kind:
                ops = ('刷新','补充','修正','撤回','待核') + (('已解决',) if kind == '疑问' else ())
                operations.extend(f'{op} {key}' for op in ops)
        props = {'处置':choices(operations),'引文':choices(quotes),'对象':string(64),'内容':{**string(180), 'minLength':2},
                 '性质':choices(('目击','识别结果','推测','待核')),'缺口':string(80)}
        if predecessors:
            props['接续前段'] = choices(('无',*predecessors))
        if kind == '人物现况':
            props['指人原词'] = string(80)
            props.update({k:string(48) for k in ROLE_KEYS})
            props['关联经过'] = array(choices(old_events),3) if old_events else array(string(64),0)
            if segments:
                props['对应轨迹段'] = choices(('未定',*segments))
                props['对应状态'] = choices(('本段对应','待核'))
                props['对应依据'] = string(100)
            props['引文'] = choices(people or quotes)
            props['补充引文'] = array(choices(quotes),4)
            props.update(在场=choices(presence),身份=string(60),位置=string(64),
                         活动=string(80),首次所见或入场=string(48),去向及依据=string(64))
            fields[kind] = array(obj(props), 4 if people else 0)
        else:
            if kind == '所在与所见':
                props.update({k:string(72) for k in SPACE_KEYS})
            if kind == '经过' and people:
                props['参与者的人物引文'] = array(choices(people),4)
            if kind == '关系':
                props.update(一方=string(48),另一方=string(48),可观察的联系=string(80))
            if kind in ('关系','物品与状况'):
                props['关联经过'] = array(choices((*batch,*old_events)),2)
            fields[kind] = array(obj(props), 1 if kind in ('所在与所见', '地点识别', '布局与地标', '物品与状况') else 3)
    corrections = _corrections(batch, targets)
    if corrections:
        material['随身物复核'] = corrections
    result = checked(ask, TASK, material, contract('environment_visual_facts', fields))
    review_refreshes(ask, result['人物现况'], targets, quotes)
    # A reference names a person only if it resolves to one output individual.
    mentions = {}
    for entry in result['人物现况']:
        text = quotes[entry['引文']][1]
        phrase = entry['指人原词'].strip()
        if phrase and text.count(phrase) == 1:
            mentions.setdefault(entry['引文'], []).append(phrase)

    def mention_key(entry):
        ref = entry['引文']
        phrase = entry['指人原词'].strip()
        names = mentions.get(ref, ())
        if phrase in names:
            enclosing = [name for name in names if phrase in name]
            if all(a in b or b in a for a in enclosing for b in enclosing):
                return ref, max(enclosing,key=len)
        return ref, entry['对象'], entry.get('对应轨迹段')

    owners_by_quote = {}
    for entry in result['人物现况']:
        if not entry.get('无人物原句'):
            owners_by_quote.setdefault(entry['引文'], set()).add(mention_key(entry))
    def track_numbers(text):
        return set(re.findall(r'(?<![A-Za-z0-9])T[0-9]+', text))
    for i,event in enumerate(result['经过'],1):
        for quote in set(event.get('参与者的人物引文', ())):
            if len(owners_by_quote.get(quote, ())) == 1:
                event_people.setdefault(quote, []).append((f'经过{i}',track_numbers(event['对象'])))
    disputed = set()
    assigned = {}
    for person in result['人物现况']:
        code = person.get('对应轨迹段')
        if code in segments and person.get('对应状态') == '本段对应':
            seg = segments[code]
            identity = (seg['run'],seg['track'],seg['start'])
            for start, end, owner, other in assigned.setdefault(identity, []):
                if max(seg['from'],start) <= min(seg['to'],end) and owner != person['对象']:
                    disputed.update((other,code))
            assigned[identity].append((seg['from'],seg['to'],person['对象'],code))
    # Two unresolved assignments of the exact same words cannot distinguish two people.
    shared = {}
    for entry in result['人物现况']:
        if entry.get('对应状态') == '待核' and not entry.get('无人物原句'):
            k = (entry['引文'], entry['指人原词'].strip())
            shared.setdefault(k, set()).add(entry.get('对应轨迹段'))
    reported = set()
    old_segments = {}
    for code, record in targets.items():
        known = json.loads(record.get('track_binding') or 'null')
        if known and known['state'] == '本段对应' and known.get('segment'):
            seg = known['segment']
            old_segments.setdefault((seg['run'],seg['track'],seg['start']), []).append(code)
    actions = {ref:[] for ref in batch}
    new_people = {}
    for kind, entries in result.items():
        for index, item in enumerate(entries, 1):
            ref, quote = quotes[item['引文']]
            op, _, target = item['处置'].partition(' ')
            owner = targets[target]['owner'] if target else item['对象'].strip()
            selected = [quotes[k] for k in dict.fromkeys([item['引文'], *item.get('补充引文', [])])]
            refs = list(dict.fromkeys(k for k, _ in selected))
            excerpts = [{'input':batch[k]['id'], '来源':batch[k]['source'], '采集':batch[k]['captured'], '原句':clause}
                        for k,clause in selected]
            previous = predecessors.get(item.get('接续前段'))
            if previous and previous['at'] > max(batch[k]['captured'] for k in refs):
                previous = None
            binding = None
            phrase = item.get('指人原词', '').strip()
            if kind == '人物现况':
                code = item.get('对应轨迹段')
                permitted = {s for k in refs for s in material['新材料'][k].get('同期可选轨迹段', ())}
                candidate = segments.get(code)
                if candidate and code not in permitted:
                    contained = any(p['run'] == candidate['run'] and p['track'] == candidate['track']
                                    and p['start'] == candidate['start'] and p['from'] <= candidate['from']
                                    and candidate['to'] <= p['to'] for p in (segments[k] for k in permitted))
                    if contained:
                        permitted.add(code)
                segment = candidate if code in permitted else None
                reason = item.get('对应依据','').strip()
                claimed = track_numbers(phrase) or track_numbers(item['对象'])
                # A tracker code immediately following the exact cited words belongs to this mention.
                if phrase and quote.count(phrase)==1:
                    attached = re.match(r'^\s*[（(](T[0-9]+)[）)]', quote.split(phrase,1)[1])
                    if attached:
                        claimed.add(attached[1])
                if segment and claimed and f"T{segment['track']}" not in claimed:
                    segment = None
                if candidate and not segment:
                    reason = '所提轨迹与引文的时段或所指编号无法核对。'
                supported = segment and len(claimed) <= 1 and reason and code not in disputed and not segment['conflict'] and item.get('对应状态') == '本段对应'
                binding = {'state':'本段对应' if supported else '待核', 'segment':segment,
                           'reason':reason or '这一观察时段的人物与轨迹仍待核。', 'quotes':excerpts}
                # A contested new segment cannot overwrite an older person's identity.
                if supported and not target and op == '新增':
                    matched = old_segments.get((segment['run'],segment['track'],segment['start']), ())
                    if len(matched) == 1:
                        target, op = matched[0], '补充'
                        owner = targets[target]['owner']
                prior = json.loads(targets[target].get('track_binding') or 'null') if target else None
                earlier = json.loads(previous['binding'] or 'null') if previous else None
                old = (prior or earlier or {}).get('segment')
                same = old and segment and all(old[k] == segment[k] for k in ('run','track','start'))
                same_owner = (old and segment and old.get('confirmed_owner')
                              and old['confirmed_owner'] == segment.get('confirmed_owner'))
                changed_segment = old and segment and not same and not same_owner
                if changed_segment:
                    binding['state'] = '待核'
                    binding['reason'] = joined(binding['reason'], '前后轨迹段不同，缺少同一身份的独立确认。')
                    previous = None
                prior_known = bool(prior and (prior.get('visual_owner') or prior.get('local_hidden')
                                              or prior.get('withdrawn_owner')
                                              or (prior.get('segment') or {}).get('confirmed_owner')))
                anonymous_face = bool(re.search(r'(?<![A-Za-z0-9])F[0-9]+', quote))
                if target and (changed_segment
                               or not supported and (old or segment or prior_known or anonymous_face)
                               and not (same and prior and prior['state']=='待核')):
                    op, target, previous = '待核', '', None
                    owner = item['对象'].strip()
                if code in disputed:
                    binding['reason'] = joined(reason, '同一时段同一轨迹被指给两个不同人物。')
                if segment and code not in disputed and segment.get('confirmed_owner'):
                    # Keep the current visual identity independent of the
                    # speaker/continuity verdict stored in binding['state'].
                    binding['visual_owner'] = segment['confirmed_owner']
                if binding['state'] == '待核' and (segment or previous and previous['kind']=='人物现况'):
                    previous = None
                    item['缺口'] = joined(item['缺口'], '前后是否同一人仍待核。')
            shared_key = (item['引文'],phrase)
            alternatives = shared.get(shared_key,set())
            if kind == '人物现况' and item.get('对应状态') == '待核' and len(alternatives)>1:
                if shared_key not in reported:
                    reported.add(shared_key)
                    candidates = {k:material['轨迹段'][k] for k in sorted(alternatives) if k in segments}
                    actions[ref].append({'操作':'待核','目标':'新','类别':'疑问','对象':phrase,
                        '内容':'同一句观察中的人分别对应哪段轨迹？','依据':refs,'选中原句':excerpts,
                        '依据性质':'待核','缺口':'同一段指人原词被配给不同的轨迹，缺少逐人的对应依据。',
                        '细项':{'候选轨迹段':candidates, '仅内部核对':True},'实见人体':False,'关联经过':[]})
                continue
            if kind == '人物现况' and (len(track_numbers(phrase)) > 1 or item.get('无人物原句')):
                gap = '原观察没有可核实的个人称呼或所引原句指向多人。'
                actions[ref].append({'操作':'待核','目标':'新','类别':'疑问','对象':item['对象'],
                    '内容':'这条观察能否单独指向一人及其轨迹？','依据':refs,'选中原句':excerpts,
                    '依据性质':'待核','缺口':gap,'细项':{'仅内部核对':True},
                    '实见人体':False,'关联经过':[]})
                continue
            grounded = bool(phrase and phrase in quote) or bool(binding and binding['state']=='本段对应')
            if kind == '人物现况' and not target and (not owner or only_track_number(owner) or (owner not in quote and not grounded)):
                # A selected quote can supply a missing label only for that same observation.
                if (not only_track_number(owner) and quote.rstrip('。') == item['内容'].strip().rstrip('。')
                        and not only_track_number(quote)):
                    owner = quote[:64]
                else:
                    actions[ref].append({'操作':'待核','目标':'新','类别':'疑问','对象':owner or '画面人物',
                        '内容':_UNRESOLVED_MENTION,'依据':refs,
                        '选中原句':excerpts,'依据性质':'待核','缺口':'需核对人物与出处。待核原观察：'+item['内容'],
                        '细项':{'仅内部核对':True},'实见人体':False,'关联经过':[]})
                    continue
            details = {k:v for k,v in item.items() if k in
                       ('身份','在场','首次所见或入场','位置','活动','去向及依据','一方','另一方','可观察的联系',*ROLE_KEYS,*SPACE_KEYS) and (v or k not in (*ROLE_KEYS,*SPACE_KEYS))}
            action = {'操作':op,'目标':target or '新','类别':kind,'对象':owner,'内容':item['内容'],
                '依据':refs,'选中原句':excerpts,'追加':op == '补充' and not (kind == '人物现况' and binding),'依据性质':item['性质'],'缺口':item['缺口'],'细项':details,
                '实见人体':details.get('在场') == '可见' and item['性质'] == '目击',
                '关联经过':item.get('关联经过',[])}
            if (kind == '人物现况' and not target and details['在场'] == '确认离场'
                    and len({f for k in refs for f in material['新材料'][k].get('共同出处', ())}) < 2):
                action.update(内容='末次所见后的去向仍待核。', 依据性质='待核', 实见人体=False,
                              缺口=joined(action['缺口'], '确认离场还缺跨出现场的连续依据。'))
                details.update(在场='未知',去向及依据='待核')
            if (kind == '人物现况' and target and op in ('刷新', '补充', '修正') and grounded
                    and binding['state'] == '本段对应' and same and details.get('在场') == '可见'):
                for correction in corrections:
                    if target != correction['旧项'] or ref != correction[PEOPLE]:
                        continue
                    old = correction['原随身物']
                    # A refresh or append would keep the contradicted text and old quotes.
                    # Never silently attribute an old or multi-person quote to this person.
                    if (old in quote or old in action['内容'] or old in action['缺口']
                            or any(old in value for value in details.values())
                            or any(k != ref for k in refs)):
                        continue
                    if old in owner:
                        if not phrase or old in phrase or phrase not in quote or only_track_number(phrase):
                            continue
                        action['对象'] = phrase
                    if action['缺口'].strip() in ('[]', '无'):
                        action['缺口'] = ''
                    if not correction['现物词']:
                        action['缺口'] = joined(action['缺口'], '先前观察的随身物当前无法核实。')
                    action.update(操作='修正', 追加=False, 纠正旧词=old)
                    break
            if previous:
                action['前段'] = previous['id']
            if kind == '经过':
                action['本批经过'] = f'经过{index}'
            if kind == '人物现况':
                action['视觉人物依据'] = grounded
                action['轨迹对应'] = binding
                action['关联经过'] = [v for v in dict.fromkeys(action['关联经过']) if v in old_events]
                event_choices = event_people.get(item['引文'], ())
                if '核对经过' in item:
                    event_choices = [(f'经过{i}',track_numbers(e['对象'])) for i,e in enumerate(result['经过'],1)
                                     if f'经过{i}' in item['核对经过']]
                numbers = claimed or ({f"T{segment['track']}"} if segment else set())
                for slot, named in event_choices:
                    if not named or not named.isdisjoint(numbers):
                        action['关联经过'].append(slot)
            if kind == '人物现况' and not target and op in ('新增','待核') and item['对象'].strip() and not only_track_number(item['对象']):
                # Both references were assigned by the model in this one observation.
                # Never coalesce across windows, or by tracker number or appearance.
                # Nested, unique character spans in the same source refer to one mention.
                # Separate positions in a multi-person sentence retain their own rows.
                key = mention_key(item)
                prior = new_people.setdefault(key, action)
                if prior is not action:
                    if prior['轨迹对应'] != binding:
                        old_seg = prior['轨迹对应'].get('segment')
                        new_seg = binding.get('segment')
                        if old_seg != new_seg:
                            options = [v for v in (old_seg,new_seg) if v]
                            prior['轨迹对应'] = {**prior['轨迹对应'], 'state':'待核', 'alternatives':options,
                                'reason':'同一处人物原句得到不同轨迹判断，保留所见和候选时段，归属待核。'}
                            prior['缺口'] = joined(prior['缺口'],'轨迹对应待核。')
                    if (prior['细项']['在场'], prior['依据性质']) != (details['在场'], item['性质']) and prior['轨迹对应']['state'] != '待核':
                        raise ValueError('同一引文同一人物有相互冲突的在场或依据性质，请合为一条待核记录')
                    if prior['轨迹对应']['state']=='待核' and details.get('在场')=='确认离场':
                        details['在场'] = '未知'
                    for field in ('内容', '缺口'):
                        prior[field] = joined(prior[field], action[field])
                    for field, value in details.items():
                        if field == '在场':
                            if value != prior['细项'][field] and value != '未知':
                                prior['细项'][field] = value if prior['细项'][field]=='未知' else '未知'
                        else:
                            prior['细项'][field] = joined(prior['细项'][field], value)
                    prior['选中原句'].extend(row for row in excerpts if row not in prior['选中原句'])
                    prior['关联经过'] = list(dict.fromkeys([*prior['关联经过'], *action['关联经过']]))
                    prior['依据'] = list(dict.fromkeys([*prior['依据'], *refs]))
                    continue
            actions[ref].append(action)
    if corrections:
        _check_reviewed_labels(actions, batch, targets)
    for ref, items in actions.items():
        if not items:
            items.append({'操作':'不写','依据':[ref]})
    return actions


def _check_reviewed_labels(actions, batch, targets):
    # Do not let an old alias reappear through an invented event or a new
    # question in the same response. Leave other people and other samples alone.
    reviews = [(ref, action) for ref, items in actions.items() for action in items if action.get('纠正旧词')]
    for ref, review in reviews:
        old = review['纠正旧词']
        for other, items in actions.items():
            if batch[other].get('event') != batch[ref]['event']:
                continue
            items[:] = [a for a in items if not (
                a.get('类别') in ('经过', '疑问', '关系') and a.get('操作') in ('新增', '待核', '补充', '修正')
                and old in (a['对象'] + a['内容'] + a['缺口'])
                and not any(old in q['原句'] for q in a.get('选中原句', ()))
            )]
        # Only the program's own unresolved visual-link question can be retired
        # this way. A question about a speaker, or a user's question, stands.
        name = _saved_visual_identity(targets[review['目标']])
        if not name:
            continue
        for key, question in targets.items():
            if (question['kind'] == '疑问' and old in question['owner'] and name in question['owner']
                    and question['text'] == _UNRESOLVED_MENTION
                    and question['captured'] <= batch[ref]['captured']
                    and not any(a.get('目标') == key for items in actions.values() for a in items)):
                actions[ref].append({'操作': '撤回', '目标': key, '类别': '疑问', '对象': question['owner'],
                                     '内容': question['text'], '依据': [ref], '依据性质': '待核', '缺口': '',
                                     '细项': {}, '实见人体': False, '关联经过': [], '纠正旧词': old})
