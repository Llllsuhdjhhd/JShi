"""Four-section reading and the two ways of adding to it. All judgments come from the caller."""
from datetime import datetime
from time import time

from .budget import cost

PLACE, PEOPLE, EVENTS, QUESTIONS = SECTIONS = ('所处环境', '现场人物与关系', '近期过程', '未解疑问')
FEEDBACK_NOTE = ('读取当前环境场。仅在解答已有疑问或发现矛盾时，在本次 JSON 附「反馈」列表。'
                 '回答用本轮问题代号，写内容、记入栏目、进度；部分解决时写仍待解。'
                 '矛盾写对象、原说法和新线索，保留自述、候选和推测的区别。其余省略反馈。')
LOOK_NOTE = '用「环境：」「人物：」「经过：」或「疑问：」标明本条材料的栏目。人脸候选和推测保留原意。'
PREFIXES = dict(zip(('环境：','人物：','经过：','疑问：'), SECTIONS))


def question_rows(material):
    material = material or {}
    return material.get('环境场四部分', {}).get(QUESTIONS, material.get('相关疑问', {}))


def open_refs(context):
    from .questions import CLOSED, LABELS
    closed = {LABELS[state] for state in CLOSED}
    return tuple(code for code, item in context.items() if item.get('状态') not in closed)


def feedback_schema(refs):
    text = {'type':'string','minLength':1,'maxLength':84}
    def item(kind, fields, optional=()):
        properties = {'类型':{'type':'string','enum':[kind]}, **fields}
        return {'type':'object','properties':properties,'required':[k for k in properties if k not in optional],
                'additionalProperties':False}
    variants = [item('矛盾', {'对象':text,'原说法':text,'新线索':text})]
    if refs:
        answer = {'问题':{'type':'string','enum':list(refs)},'内容':text,
                  '记入':{'type':'string','enum':list(SECTIONS[:3])}}
        for progress in ('部分解决','已解决'):
            fields = {**answer,'进度':{'type':'string','enum':[progress]}}
            if progress == '部分解决':
                fields['仍待解'] = text
            variants.append(item('回答',fields))
    return {'type':'array','maxItems':4,'items':{'anyOf':variants}}


def add_material(db, subject, process, session, source, event, at, section, text):
    db.execute('insert or ignore into environment_material values(?,?,?,?,?,?,?,?)',
               (subject,process,session,source,event,at,section,text))


def recent_material(db, subject, process):
    rows = []
    for section in SECTIONS[:3]:
        # Reserve slots for resolved answers even after many camera samples.
        for sources, count in ((('快思考','慢思考'), 12), (('快看','慢看'), 24)):
            rows.extend(dict(row) for row in db.execute(
                'select session,source,at,section,text from environment_material where subject=? and process=? '
                'and section=? and source in (?,?) order by at desc,rowid desc limit ?',
                (subject,process,section,*sources,count)))
    return rows


def sections(snap, questions, *, limit):
    """Whole entries only. Preserve time and session when a previous observation is shown."""
    result = {section:{} for section in SECTIONS}
    def put(section, label, value):
        bucket = result[section]
        if value in bucket.values() or label in bucket:
            return
        bucket[label] = value
        if cost(result) > limit:
            del bucket[label]
    open_codes = open_refs({k:v for k,v in questions.items() if isinstance(v,dict)})
    for code, question in questions.items():
        if isinstance(question, dict) and code not in open_codes:
            continue
        put(QUESTIONS, code, question)
    now = time()
    rows = snap.get('environment_material', ())
    groups = {section:[] for section in SECTIONS[:3]}
    for row in rows:
        if row['section']==EVENTS and now-row['at']>1800 and row['source'] in ('快看','慢看'):
            continue
        when = datetime.fromtimestamp(row['at']).strftime('%m-%d %H:%M:%S')
        previous = '此前会话 ' if row['session']!=snap['session_id'] else ''
        groups[row['section']].append((previous+when+' '+row['source'], row['text']))
    for status, fields in snap.get('context',{}).items():
        for key, value in fields.items():
            if snap.get('fields',{}).get(key,{}).get('source') in ('快看','慢看'):
                continue
            section = PLACE if key=='所处空间' else PEOPLE if key=='最近看见的交往' else EVENTS
            groups[section].append((status+' · '+key, value))
    # Give each section a turn before filling remaining space.
    for i in range(max(map(len,groups.values()),default=0)):
        for section, items in groups.items():
            if i<len(items):
                label,value = items[i]
                if label in result[section] and result[section][label]!=value:
                    label += ' · '+str(i+1)
                put(section,label,value)
    return result


def register(store, ledger, subject, snap, frozen, feedback, *, source, event, at, evidence=()):
    from jshi.models.schema_check import validate
    if not ledger or not event or not isinstance(feedback,(list,tuple)) or not feedback:
        return
    options = feedback_schema(open_refs(frozen.get('context',{})))['items']
    for index, row in enumerate(feedback[:4]):
        try:
            validate(row,options)
        except (ValueError,TypeError):
            continue
        receipt = store.ensure_process(subject, session_id=snap['session_id'],source=source,source_id=event,
            occurred_at=at,process_id=snap['process_id'],base_revision=snap['revision'])
        pid = receipt['process_id']
        if not pid or receipt['status']=='stale':
            return
        material = None
        if row['类型']=='矛盾':
            question = {'ref':'new','scope':'situation','action':'retain','question':row['对象']+'：'+row['原说法']+'？',
                        'basis':row['原说法']+'；新线索：'+row['新线索']}
        else:
            ref = row['问题']
            question = {'ref':ref,'action':'answered' if row['进度']=='已解决' else 'retain',
                        'question':frozen['context'][ref]['疑问'],
                        'basis':row['内容']+('。仍待解：'+row['仍待解'] if '仍待解' in row else '')}
            material = (row['记入'], row['内容'])
        ledger.accept(subject,pid,frozen,question,evidence_id=f'{source}:{event}:{index}',occurred_at=at,
                      target_ids=frozen.get('targets_by_ref',{}).get(question['ref'],()),session_id=snap['session_id'],
                      evidence_refs=evidence, field_material=material, material_source=source, reported_conflict=row['类型']=='矛盾')


def record_observation(store, ledger, subject, session, source, frame, at, material, *, place=''):
    """Publish a completed camera observation even if no conversation turn is running."""
    if not session or not any(material.values()):
        return
    rows = {key:text for key,text in material.items() if key in SECTIONS[:3] and text}
    provenance = dict(session_id=session,source=source,source_id=frame,occurred_at=at,evidence=(frame,),place_id=place)
    if rows:
        changes = {source+' · '+section:text for section,text in rows.items()}
        proposal = store.propose(subject,changes=changes,live_fields=changes,**provenance)
        receipt = store.apply(proposal,visual_material=rows)
    else:
        receipt = store.ensure_process(subject,**provenance)
    pid = receipt['process_id']
    if not pid or receipt['status'] in ('ended','stale'):
        return
    if question := material.get(QUESTIONS):
        frozen = ledger.read(subject,pid)
        ledger.accept(subject,pid,frozen,{'ref':'new','scope':'situation','action':'retain',
            'question':question[:180],'basis':source+'在本次观察中留下的待解之处'},evidence_id=source+':'+frame,
            occurred_at=at,session_id=session,evidence_refs=(frame,))
