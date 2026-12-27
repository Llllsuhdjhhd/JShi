"""Browse the records behind the conversation sidebar and confirm a place for this visit."""
from time import time
from uuid import uuid4

from jshi.situation import SPATIAL_SCOPE
from jshi.longtermexperience.view import experience_sections
from jshi.voice.identity import INTERNAL_PREFIX
from jshi.vision.scene import current_place_id, place_name
from jshi.vision.store import image_current


def field_archive(process,subject,kind,anchor):
    if not anchor:
        return []
    with process.situation._transaction() as db:
        if not db.execute("select 1 from sqlite_master where name='field_profiles'").fetchone():
            return []
        from jshi.situation.field_experience import recall
        return recall(db,subject,[(kind,anchor)])


def field_sources(process,subject,kind,anchor):
    import json
    with process.situation._transaction() as db:
        if not anchor or not db.execute("select 1 from sqlite_master where name='field_profiles'").fetchone():
            return []
        rows=db.execute("""select distinct i.id,i.text,i.source,i.captured,i.meta from field_profiles p
            join field_experiences e on e.profile=p.id join field_inputs i on i.id in
            (select value from json_each(e.basis)) where p.subject=? and p.kind=? and p.anchor=?
            and i.subject=p.subject and p.active=1 and e.active=1 order by i.captured desc limit 24""",(subject,kind,anchor))
        result=[]
        for r in rows:
            meta=json.loads(r['meta'])
            frames=[ref for ref in meta.get('evidence',[]) if db.execute(
                'select 1 from field_frames where subject=? and frame=?',(subject,ref)).fetchone()]
            result.append({'来源':r['source'],'采集':r['captured'],'原描述':meta.get('原描述') or r['text'],'原图':frames})
        return result


def place_catalog(process, subject):
    places = {}
    names = {}
    vision = getattr(process, 'vision', None)
    if vision:
        with vision.store.db() as db:
            for key, stamp in db.execute("""select place_id,max(captured) from active_place_facts
                    where subject=? group by place_id union all select visit,max(seen)
                    from witnessed_place_views where subject=? group by visit""", (subject, subject)):
                places[key] = max(places.get(key, 0), stamp)
    with process.situation._transaction() as db:
        for key, stamp in db.execute("""select m.reference,max(e.occurred_at) from situation_field_members m
                join situation_events e on e.event_id=m.event_id where m.subject=? and m.kind='place'
                group by m.reference""", (subject,)):
            places[key] = max(places.get(key, 0), stamp)
    with process.reflection_memory.connect() as db:
        for (key,) in db.execute("select distinct scope_key from situation_experiences where subject=? and scope='place'", (subject,)):
            places.setdefault(key, 0)
    with process.situation._transaction() as db:
        if db.execute("select 1 from sqlite_master where name='field_profiles'").fetchone():
            from jshi.situation.field_places import person_names, suspect
            people = person_names(db, subject)
            for anchor,name,category in db.execute("select anchor,name,category from field_profiles where subject=? and kind='place' and active=1",(subject,)):
                if suspect(name, category, people):
                    continue
                places.setdefault(anchor,0)
                names[anchor]=name or '未命名空间单元'
    # A grounded unnamed visit remains in the audit trail under its original key.
    for visit, _, _ in process.situation.named_visits(subject):
        places.pop(visit, None)
    return [{'id': key, 'name': names.get(key) or place_name(key), 'seen': places[key]}
            for key in sorted(filter(None, places), key=places.get, reverse=True)]


def live_sample(process, subject, capture):
    vision = getattr(process, 'vision', None)
    if vision and capture:
        sample = vision.store.latest_sample(subject, read_only=True)
        if (sample and image_current(sample, time()) and (sample.get('envelope') or {}).get('source') != 'photo'
                and vision.store.frame_is_live(subject, sample['frame'], capture)):
            return sample


def place_details(process, subject, key, level='L0'):
    items = process.reflection_memory.situation_experiences(subject, 'place', key, limit=100)
    learned = [i for i in items if i.get('kind') not in ('observation','historical_presence')]
    witnessed = [i for i in items if i.get('kind') == 'historical_presence']
    statement = process.situation.latest_place_statement(subject, key)
    profiles=field_archive(process,subject,'place',key)
    sections=[(p['称呼']+' · '+p['位置关系'] if p['位置关系'] else p['称呼'],
               [{'content':e['类别']+' · '+e['内容']} for e in p['经验条目']]) for p in profiles]
    return experience_sections([*sections,('地点经验', learned), ('地点命名依据', [{'content':statement}] if statement else []),
                                ('有依据的以往到访', witnessed)], level)


def inspect(process, subject, session, capture, place='', person='', level='L0'):
    from jshi.longtermexperience.view import LEVELS
    level = level if level in LEVELS else 'L0'
    places = place_catalog(process, subject)
    people = [{'id': p.object_id, 'name': p.label} for p in process.profiles.list() if p.status != 'rejected' and p.label and not p.label.startswith(INTERNAL_PREFIX)
              and p.label != '声音归属待定' and p.source != 'voice_scene']
    sample = live_sample(process, subject, capture)
    current = current_place_id(sample or {})
    from jshi.situation.spatial import reported_place
    current = reported_place(process.situation.current(subject, session), current, (sample or {}).get('captured', 0))
    place_ids = {p['id'] for p in places}
    place = place if place in place_ids else current if current in place_ids else next((p['id'] for p in places), '')
    person = person if any(p['id'] == person for p in people) else ''
    memory = process.reflection_memory
    person_sections = []
    if person:
        reader = getattr(getattr(process, 'long_term_experience', None), 'stored_portrait', None)
        portrait = reader(subject, person) if reader else None
        maintained, handled = memory.person_review_state(subject, person)
        reviewed = memory.situation_experiences(subject, 'person', person, limit=100)
        if portrait and not reviewed and not maintained:
            stamp = (portrait.get('updated_at') or '')[:10]
            title = f"长期相处经验 · 第 {portrait['version']} 版"
            person_sections.append((title + (' · ' + stamp if stamp else ''), [portrait]))
        for profile in field_archive(process,subject,'person',person):
            person_sections.append(('从环境场整理的人物经验',[{'content':e['类别']+' · '+e['内容']} for e in profile['经验条目']]))
        insights = memory.experiences(subject, 'person_experience', object_id=person, limit=30)
        person_sections.append(('从交往中整理的经验', reviewed))
        person_sections.append(('自省所得，待对照旧经验', [i for i in insights if ('reflection',i['id']) not in handled]))
        person_sections = experience_sections(person_sections, level)
    def review_status(scope, key):
        if not key:
            return None
        with process.situation._transaction() as db:
            if db.execute("select 1 from sqlite_master where name='field_review_cursor'").fetchone():
                from jshi.situation.field_journal import version
                cursor=db.execute('select version from field_review_cursor where subject=?',(subject,)).fetchone()
                revision=cursor[0] if cursor else 0
                return {'revision':revision,'pending':version(db,subject)>revision}
        from jshi.reflection.experience_updates import checkpoint
        with memory.connect() as db:
            revision = checkpoint(db, (subject, scope, key))
        pending = process.situation.review_page(subject, after_revision=revision, limit=1,
                        **{'place_id' if scope == 'place' else 'person_id': key})
        return {'revision': revision, 'pending': bool(pending)}
    return dict(places=places, people=people, current=current, current_name=place_name(current),
                session=session, capture=capture, place=place, person=person,
                environment=place_details(process, subject, place, level) if place else [], personal=person_sections,
                place_sources=field_sources(process,subject,'place',place),person_sources=field_sources(process,subject,'person',person),
                place_review=review_status('place', place), person_review=review_status('person', person))


def set_place(process, subject, session, capture, key, name):
    if key:
        picked = next((p for p in place_catalog(process, subject) if p['id'] == key), None)
        if not picked or picked['name'] == '未命名地点':
            raise ValueError('请选择已有的具名地点，或输入地点名称')
        name = picked['name']
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 100:
        raise ValueError('地点名称须为 1 至 100 字')
    name = name.strip()
    source = 'sidebar-place:' + uuid4().hex
    scene = process.situation
    frozen = scene.current(subject, session)
    sample = live_sample(process, subject, capture)
    from jshi.situation.spatial import report_key
    key = key or report_key(subject, frozen, name, source, visual=sample)
    note = '用户在侧栏将当前环境设为' + name
    if sample:
        frame = sample['frame']
        vision = process.vision.store
        vision.record_place(subject, frame, name, '', note, source, sample.get('detections', ()),
                            selected_place=key, current_capture=capture)
        segment = vision.live_spatial_scope(subject, frame, capture)
        if segment:
            linked = scene.name_observed_space(subject, frozen, scene=segment, label=name, place_id=key,
                quote=note, input_id=source, snapshot=frame, frame=frame, at=time())
            if linked and SPATIAL_SCOPE in linked['applied_fields']:
                return key
    # A selection without a grounded camera scene is still an explicit location report.
    field = '地点陈述' if SPATIAL_SCOPE in frozen['fields'] else SPATIAL_SCOPE
    result = scene.apply(scene.propose(subject, session_id=session, source='place_statement', source_id=source,
             occurred_at=time(), changes={field: note}, evidence=(source,), place_id=key, live_fields=(field,)))
    if field not in result['applied_fields']:
        if (old := scene.current(subject, session)['fields'].get(field)) and old['session_id'] == session and old['support'].get('place_id') == key:
            return key
        raise ValueError('当前环境场已变化，请刷新后重新选择')
    return key
