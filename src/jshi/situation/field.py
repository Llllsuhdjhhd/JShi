"""Four-section reading and the two ways of adding to it. All judgments come from the caller."""
from datetime import datetime
from time import time

from .budget import cost

PLACE, PEOPLE, EVENTS, QUESTIONS = SECTIONS = ('所处环境', '现场人物与关系', '近期过程', '未解疑问')
FEEDBACK_NOTE = ('读取当前环境场。仅在解答已有疑问或发现矛盾时，在本次 JSON 附「反馈」列表。'
                 '回答用本轮问题代号，写内容、记入栏目、进度；部分解决时写仍待解。'
                 '矛盾写对象、原说法和新线索，保留自述、候选和推测的区别。其余省略反馈。')
VERSIONED_FEEDBACK_NOTE = ('读取当前环境场。有反馈时给出所读场版本。回答引用问题代号、本轮新证据，写结论、记入栏目和进度。'
                           '部分解决时写仍待解。矛盾引用问题或事实代号及新证据，写对象、原说法和新线索。'
                           '保留自述、候选和推测的区别。核对过问题但暂无线索时可引用问题并将新证据留空。其余省略反馈。')
FIELD_READING = ('先对准本轮问的时刻和对象，把当前环境场、尚待整理的观察和信封一起读。'
                 '每个说法核对它自己的采集时刻、依据性质、原句和缺口。待整理观察可用于本轮判断，保留来源和不确定性。'
                 '同一原图的观察、被转述的原话和此前自己的答复都不能增加独立佐证。对外用可辨的外观、位置和动作称呼人物，省去内部轨迹号、条目号和采样号。提问人的身份只有影响回答时才提。')
FAST_FIELD_NOTE = (FIELD_READING + '分别判断怎样接话、现场有什么可以反馈。对方明确回答已有问题且所指清楚时，'
                   '本轮直接填“回答”，引用所读版本、问题号和对应原话，保留自述性质。正常决定快答或安静。'
                   '疑似身份或地点矛盾只提请：引用原事实或疑问、新证据及具体分歧，由慢思考复核。'
                   '需要复杂理解时交主认知并点明要核对的一步。单纯提问不能作为现场陈述。'
                   '部分解答只更新对应问题，注明仍待解；其余无反馈时省略。')
SLOW_FIELD_NOTE = (FIELD_READING + '利用经过和关系串起人物，但分别判断看见的移动、动作是否完成、身份是否接续和是否互动。'
                   '旁人介绍只作转述，区分说话人和被介绍者。没有独立依据不声称认出了本人，没有保存回执不声称已记住或建档。'
                   '两端位置或一句待核摘要单独不能证明中间过程。涉及边界时分别看是否走到边上、是否看清穿过边界、前后能否接到同一人。说清能确认到哪一步，缺哪一步；若完整过程有独立依据，可以明确说明。'
                   '对方只是要你描述所见时，直接回答。复核争议时引用旧事实和独立新材料，给出成立、排除或仍待核实及理由。'
                   '确有解答才按所读版本反馈对应问题，部分解答保留缺口；现场陈述只摘说话人实际陈述的原话。')
LOOK_NOTE = '用「环境：」「人物：」「经过：」或「疑问：」标明本条材料的栏目。人脸候选和推测保留原意。'
PREFIXES = dict(zip(('环境：','人物：','经过：','疑问：'), SECTIONS))


def question_rows(material):
    material = material or {}
    return material.get('当前环境场', material.get('环境场四部分', {})).get(QUESTIONS, material.get('相关疑问', {}))


def open_refs(context):
    from .questions import CLOSED, LABELS
    closed = {LABELS[state] for state in CLOSED}
    return tuple(code for code, item in context.items() if item.get('状态') not in closed)


def feedback_schema(refs, *, version=None, evidence=(), facts=(), native=False, slow=False):
    text = {'type':'string','minLength':1,'maxLength':84}
    def item(kind, fields, optional=()):
        properties = {'类型':{'type':'string','enum':[kind]}, **fields}
        if version is not None:
            properties['场版本'] = {'type':'integer','enum':[version]}
            if kind == '暂无线索':
                properties['新证据'] = {'type':'array','maxItems':0,'items':{'type':'string'}}
            else:
                properties['新证据'] = {'type':'array','items':{'type':'string','enum':list(evidence)},
                                     'minItems':1,'maxItems':max(1,len(evidence)), 'uniqueItems':True}
        return {'type':'object','properties':properties,'required':[k for k in properties if k not in optional],
                'additionalProperties':False}
    conflict = {'对象':text,'原说法':text,'新线索':text}
    if native and slow:
        conflict.update({'复核结论':{'type':'string','enum':['成立','排除','仍待核实']},'复核理由':text})
    variants = [item('矛盾', conflict)] if version is None else []
    if version is not None and evidence:
        for key, targets in (('事实',facts),('问题',refs)):
            if targets:
                variants.append(item('矛盾',{**conflict,key:{'type':'string','enum':list(targets)}}))
    if native and evidence:
        speech=[ref for ref in evidence if ref.startswith(('I','N'))]
        if speech:
            statement=item('现场陈述',{'摘录':text})
            statement['properties']['新证据']['items']['enum']=speech
            variants.append(statement)
    if refs:
        answer = {'问题':{'type':'string','enum':list(refs)},'内容':text,
                  '记入':{'type':'string','enum':list(('所处环境','现场人物','关系','近期经过') if native else SECTIONS[:3])}}
        for progress in ('部分解决','已解决') if version is None or evidence else ():
            fields = {**answer,'进度':{'type':'string','enum':[progress]}}
            if progress == '部分解决':
                fields['仍待解'] = text
            variants.append(item('回答',fields))
        if version is not None:
            variants.append(item('暂无线索', {'问题':{'type':'string','enum':list(refs)}}))
    return {'type':'array','maxItems':4,'items':{'anyOf':variants}} if variants else {
        'type':'array','maxItems':0,'items':{'type':'object'}}


def add_material(db, subject, process, session, source, event, at, section, text):
    db.execute('insert or ignore into environment_material values(?,?,?,?,?,?,?,?)',
               (subject,process,session,source,event,at,section,text))


def recent_material(db, subject, process):
    rows = []
    for section in SECTIONS[:3]:
        # Reserve slots for resolved answers even after many camera samples.
        for sources, count in ((('快思考','慢思考'), 12), (('快看','慢看'), 24)):
            rows.extend(dict(row) for row in db.execute(
                'select session,source,event,at,section,text from environment_material where subject=? and process=? '
                'and section=? and source in (?,?) order by at desc,rowid desc limit ?',
                (subject,process,section,*sources,count)))
        rows.extend(dict(row) for row in db.execute(
            "select session,source,event,at,section,text from environment_material where subject=? and process=? "
            "and section=? and source='环境场' order by at desc,rowid desc limit 12", (subject,process,section)))
    return rows


def reading_facts(snap):
    """Resolve the short fact references against the exact frozen reading."""
    rows = snap.get('environment_material', ())
    summaries = snap.get('environment_assessment', {}).get('概况', {})
    return [*(summaries[s] for s in SECTIONS[:3] if s in summaries), *rows]


def sections(snap, questions, *, limit, references=True):
    """Whole entries only. Preserve time and session when a previous observation is shown."""
    if 'field_state' in snap:
        from .field_journal import view
        return view(snap['field_state'],limit)
    result = {section:{} for section in SECTIONS}
    def put(section, label, value):
        bucket = result[section]
        if label in bucket:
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
    groups = {section:[] for section in SECTIONS[:3]}
    assessment = snap.get('environment_assessment', {})
    live = snap.get('environment_live', ())
    session = snap['session_id']
    current_assessment = assessment.get('session', session) == session
    summaries = assessment.get('概况', {})
    conflicted = {}
    for row in live:
        for key in row.conflicts:
            conflicted[key] = max(row.at, conflicted.get(key, 0))
    for section, check in ((PLACE,'地点'), (PEOPLE,'交谈对象')):
        if current_assessment and (row := assessment.get('检查', {}).get(check)):
            reconnected = any(r.capture and row.get('capture') and r.capture!=row['capture']
                              and r.at>=row.get('captured_at',assessment['timestamp']) for r in live)
            put(section, check+'检查', '待确认' if reconnected else row['状态'])
        elif assessment or snap.get('environment_material') or live:
            put(section, check+'检查', '待确认')
    pending = assessment.get('待复核身份') if current_assessment else None
    if pending and not any(r.at >= pending['at'] and (r.source=='人物' or
                           (r.capture and pending['capture'] and r.capture!=pending['capture'])) for r in live):
        put(PEOPLE,'身份待复核',pending['text'])
    latest_visibility = {}
    for r in live:
        if (r.session==session and r.look and r.look['visibility']!='看不清' and
                (r.capture not in latest_visibility or r.at>latest_visibility[r.capture].at)):
            latest_visibility[r.capture] = r
    unseen = [r for r in latest_visibility.values() if r.look['visibility']=='未见']
    if current_assessment and assessment.get('现场人物'):
        from .organizer import mark_unseen
        person_rows = [dict(r) for r in assessment['现场人物']]
        for r in unseen:
            mark_unseen(person_rows,r.at,r.capture)
        people = [{**{k:v for k,v in row.items() if k not in ('依据','captured_at','evidence','last_seen_at','capture')},
                   **({'最后看见时间':datetime.fromtimestamp(seen).strftime('%m-%d %H:%M:%S')}
                      if (seen:=row.get('last_seen_at',row.get('captured_at') if row['在场']=='现在在场' else None)) else {}),
                   **({'依据时刻':datetime.fromtimestamp(row['captured_at']).strftime('%m-%d %H:%M:%S')} if row.get('captured_at') else {})}
                  for row in person_rows if not any(
                      key in conflicted and conflicted[key] >= row.get('captured_at',assessment['timestamp'])
                      for key in (row.get('对象'),row.get('身份'),row.get('候选')))]
        if people:
            put(PEOPLE,'人物表',people)
    summary_rows = [summaries[s] for s in SECTIONS[:3] if s in summaries]
    for index, fact in enumerate(summary_rows,1):
        if not fact['text'] or fact['session'] != session or (fact['section'] == PEOPLE and conflicted):
            continue
        if any(r.capture and fact.get('capture') and r.capture!=fact['capture'] and r.at>=fact['at'] for r in live):
            continue
        if fact['section']==PEOPLE and any(r.at>=fact['at'] for r in unseen):
            continue
        label = '当前认识'
        put(fact['section'], f'F{index} · {label}' if references else label, fact['text'])
    for row in live:
        for section, text in row.text.items():
            if row.session != session:
                continue
            if row.look and not row.look['delta'] and not row.conflicts:
                if section!=PEOPLE or row.look['visibility']!='可见':
                    continue
            summary = summaries.get(section)
            if (summary and summary['session']==session and row.at < summary['at'] and not row.conflicts):
                continue
            if (summary and summary['session']==session and summary['text'] and row.suggestion=='刷新'
                    and not row.conflicts and (not row.capture or summary.get('capture')==row.capture)):
                continue
            put(section, '最新线索 · '+row.source, text)
    for status, fields in snap.get('context',{}).items():
        for key, value in fields.items():
            if snap.get('fields',{}).get(key,{}).get('source') in ('快看','慢看'):
                continue
            section = PLACE if key=='所处空间' else PEOPLE if key=='最近看见的交往' else EVENTS
            if key in ('所处空间','现场综述','最近看见的交往') and section in summaries and current_assessment:
                continue
            groups[section].append((status+' · '+key, value))

    # Old databases hold a row per exposure. A row is an observation, so
    # keep one labelled fallback when no synthesized account covers the section.
    candidates = sorted(enumerate(snap.get('environment_material', ()),len(summary_rows)+1),
                        key=lambda item:(item[1]['session']==session, item[1]['at']), reverse=True)
    selected = set()
    for index, row in candidates:
        section = row['section']
        if current_assessment and '概况' in assessment:
            continue
        visual = row['source'] in ('快看','慢看')
        slot = (section, visual)
        historical = row['session'] != session
        if slot in selected or historical:
            continue
        if visual and (groups[section] or section==EVENTS and now-row['at']>1800):
            continue
        if section==PEOPLE and (conflicted or (visual and current_assessment and assessment.get('现场人物'))):
            continue
        selected.add(slot)
        when = datetime.fromtimestamp(row['at']).strftime('%m-%d %H:%M')
        label = '最近所见' if visual else '最近认识'
        code = f'F{index} · ' if assessment and references and not visual else ''
        groups[section].append((f'{code}{label}（{when}）', row['text']))
    # Give each section a turn before filling remaining space.
    for i in range(max(map(len,groups.values()),default=0)):
        for section, items in groups.items():
            if i<len(items):
                label,value = items[i]
                if label in result[section] and result[section][label]!=value:
                    label += ' · '+str(i+1)
                put(section,label,value)
    return result


def visible_facts(view):
    return tuple(label.split(' · ',1)[0] for section in view if isinstance(view.get(section), dict) for label in view[section]
                 if label.startswith('F') and label.partition(' · ')[0][1:].isdigit())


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
