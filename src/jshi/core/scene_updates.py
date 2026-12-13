"""Explicit, scoped changes of understanding; never fabricated utterances."""
from collections.abc import Mapping

from .scene_context import FIELD_KINDS, SCENE_GROUNDING_RULE


SCENE_UPDATES_SCHEMA = {
    'type': 'array', 'maxItems': 2,
    'items': {'type': 'object', 'properties': {
        'scope': {'type': 'string', 'minLength': 1, 'maxLength': 100},
        'understanding': {'type': 'string', 'minLength': 1, 'maxLength': 180},
        'basis': {'type': 'string', 'minLength': 1, 'maxLength': 180},
        'operation': {'type': 'string', 'enum': ['start', 'end', 'clear']},
        'ongoing': {'type': 'boolean'},
        'scope_ref': {'type': 'string', 'pattern': '^知[1-9][0-9]*$'},
        'recheck_ref': {'type': 'string', 'pattern': '^核[1-9][0-9]*$'},
        'decision': {'enum': ['accept', 'keep', 'unknown']},
        'supersedes': {'type': 'boolean'},
        'evidence_refs': {'type':'array','maxItems':6,'uniqueItems':True,
                          'items':{'type':'string','pattern':'^(N|M|V)[1-9][0-9]*$'}},
    }, 'required': ['scope', 'understanding', 'basis'], 'additionalProperties': False},
}


def scoped_scene_schema(refs):
    base = SCENE_UPDATES_SCHEMA['items']
    props = {k:v for k,v in base['properties'].items()
             if k not in {'scope_ref','recheck_ref','decision','supersedes','evidence_refs'}}
    props['kind'] = {'type':'string','enum':list(FIELD_KINDS)}
    if scopes := refs.get('scopes'):
        props['scope_ref'] = {'type':'string','enum':list(scopes)}
    if reviews := refs.get('reviews'):
        props.update(recheck_ref={'type':'string','enum':list(reviews)}, decision=base['properties']['decision'])
    if evidence := refs.get('evidence'):
        props['evidence_refs'] = {'type':'array','minItems':1,'maxItems':min(6,len(evidence)), 'uniqueItems':True,
                                  'items':{'type':'string','enum':list(evidence)}}
        if scopes:
            props['supersedes'] = {'type':'boolean'}
    return {**SCENE_UPDATES_SCHEMA, 'items':{**base,'properties':props}}

SCENE_UPDATE_NOTE = SCENE_GROUNDING_RULE + '''

【认识更新】
信封现场材料保留输入到来时已取得的线索。文字观察按描述所及使用，本次附图按采样时刻核对。后来有人报告变化，原话能说明他报告了什么；旧画面只说明变化前，变化后的细节没有新依据就保留未知。结合本批原话独立判断受话对象与是否开口。发现入口或旧片场把旁聊当成与匠石交谈，且本轮实际上下文足以修正时，选择合适的ignore/wait并写scene_updates；不必为解释误接再插一句。沉默时也可形成或深化认识。
人物归属存疑时，用该句的声音候选、对时的画面与交往经过复核谁在说话。后来一条明确纠正也可改变对先前某句的判断。把有依据的修正写入scene_updates，指明哪句、原先归谁、现在倾向谁及把握；证据仍缺就保留疑问。
有人回答你先前的问题时，先对上问的是谁、哪件事或哪个地方。回答弄清了原来的疑点，就在scene_updates里写清所涉范围、原话依据和现在知道了什么。保留观察与推测的区别。以后再遇到时，先核对已有认识是否适用于眼前。需要留存地点或关联面孔时，按本轮视觉材料提供的动作和条件办理。只有拿到保存成功的记录，才说已存下。
结合【当前环境场】、眼前观察、原话与相关回忆，想清自己怎样理解正在发生的事、哪里还拿不准；上一会话的人和地点须由本轮证据重新核对。新形成、深化或修正的理解写scene_updates，最多2条；没有变化填[]。当前地方、观察位置及布局的逐步认识用独立scope“所处空间”，新视角要接上仍有依据的特征。用“现场综述”承接整段的在场人物、关系、活动主题及变化，有依据的暂定认识也可写。逐句判断留在交往片场，值得保留的独立线索沿用原scope；understanding写当前理解、适用范围及疑点；basis写具体依据和所改变的旧认识。用到回忆可标材料中的M号。认识只作用于所指事项，不自动改档案或执行任务。通常省略operation。有依据另起一段独立活动才用start，当前过程明确结束用end，撤掉已失效的栏目用clear。换会话本身不代表换过程。现场状态默认仅指本次会话；经核实可留到下次的地点特征或约定可标ongoing为true，下次身在何处仍需当时依据。'''

COMPACT_SCENE_UPDATE_NOTE = SCENE_GROUNDING_RULE + '''

【认识更新】
画面只及采样时所见，人话只及所报告的事。结合当时声音、画面、交往核对谁对谁说。已有理解如误接旁聊或认错人，可安静修正。
结合【当前环境场】、眼前观察与回忆深化理解。跨会话的人地重核；先前问题得到回答时分清原话和推测，地点或面孔按本轮动作核实。
scene_updates至多2条，无变化填[]，沉默也可写。关于自己在哪里、周围布局怎样变化，单独续写scope“所处空间”；整段的人物关系、活动及变化续写“现场综述”，可保留有依据的推测；逐句判断留在交往片场，独立线索沿用原名，understanding写新理解、范围及疑点，basis写新依据与旧判断，可引M号。仅影响该事项。通常省略operation；另起独立活动用start，明确结束用end，移除失效栏目用clear。跨次有效的地点特征或约定可标ongoing为true。'''

SCENE_UPDATE_READING = ('认识更新是主认知根据新依据作出的理解修正，不是人物发言。'
    '在其适用范围内用新理解修正旧推断，保留原话和实际播放事实；'
    '不以旧JEV判断或自身插话反驳新依据，也不扩大成永久禁答。新证据仍可修正它。')

SCENE_WRITE_READING = (
    '信封现场材料的画面描述按采样时刻理解，只记文字能支持的所见。后到的标注只修正对应画面，区分何时看到、何时确认。'
    '主认知的认识更新只修正所指的人物、事件或活动，保留原话和实际交付记录。自己的插话和快思考先前的判断不能证明对方接过了话。'
)


def parse_scene_updates(value):
    if not isinstance(value, (list, tuple)):
        return ()
    result = []
    for row in value[:2]:
        if not isinstance(row, Mapping):
            continue
        item = {}
        for key, limit in (('scope', 100), ('understanding', 180), ('basis', 180)):
            text = row.get(key)
            if not isinstance(text, str) or not text.strip() or len(text.strip()) > limit:
                break  # Do not truncate away a qualifier or invent a missing reason.
            item[key] = text.strip()
        if len(item) != 3:
            continue
        if row.get('kind') in FIELD_KINDS:
            item['kind'] = row['kind']
        if 'operation' in row:
            if row['operation'] not in ('start', 'end', 'clear'):
                continue
            item['operation'] = row['operation']
        if row.get('ongoing') is True:
            item['ongoing'] = True
        if row.get('supersedes') is True:
            item['supersedes'] = True
        if row.get('decision') in ('accept', 'keep', 'unknown'):
            item['decision'] = row['decision']
        for key in ('scope_ref', 'recheck_ref'):
            if isinstance(row.get(key), str):
                item[key] = row[key]
        refs = row.get('evidence_refs')
        if isinstance(refs, (tuple, list)) and 0 < len(refs) <= 6 and all(isinstance(r, str) for r in refs):
            item['evidence_refs'] = list(dict.fromkeys(refs))
        if item not in result:
            result.append(item)
    return tuple(result)


def render_update(row, *, source='main_cognition'):
    header = {'visual_annotation': '【视觉标注更新·非人物原话】',
              'input_attribution':'【本句人物复核·非人物原话】'}.get(source,'【主认知认识更新·非人物原话】')
    return (header + '范围：' + row['scope'] +
            '\n当前理解：' + row['understanding'] + '\n依据：' + row['basis'])


def shared_update_context(events, now_ms, *, limit=3, cap=1500, max_age_seconds=86400):
    """Recent scoped corrections survive either writer consuming its queue.

    Preserve whole updates and their evidence times; never infer new human
    speech or refresh an old fact's age from its inclusion in this request.
    """
    import math
    rows = []
    for event in events:
        if event.get('kind') != 'understanding_update':
            continue
        at = event.get('at')
        valid_time = type(at) in (int, float) and math.isfinite(at)
        if valid_time and at > now_ms:
            continue
        updates = parse_scene_updates([event.get('update')])
        if not updates:
            continue
        if max_age_seconds and valid_time and (now_ms - at) > max_age_seconds * 1000 and not updates[0].get('ongoing'):
            continue
        rows.append((at if valid_time else None, updates[0], event.get('source')))
    rows.sort(key=lambda pair: (pair[0] is not None, pair[0] or 0), reverse=True)
    selected, size = [], 0
    for at, update, source in rows:
        age = int(max(0, now_ms-at)/1000) if at is not None else None
        stamp = ('更新时间未知' if age is None else f'{age}秒前更新' if age < 60
                 else f'{age//60}分钟前更新' if age < 3600 else f'{age//3600}小时前更新')
        text = stamp + '\n' + render_update(update, source=source)
        if size + len(text) > cap:
            continue
        selected.append(text)
        size += len(text)
        if len(selected) >= limit:
            break
    if not selected:
        return ''
    return ('【共享现场认识更新】\n以下为此前有范围的理解修正，按所述事件和依据使用；更新时间不刷新原事件，'
            '不代替本轮原话，也不证明旧活动仍在继续。\n' + '\n\n'.join(reversed(selected)))
