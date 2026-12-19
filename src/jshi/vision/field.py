"""A bounded, frame-addressed view of one camera's recent observations."""
from collections import Counter
import json

from jshi.textutil import query_terms
from .contact_sheet import sample_time
from .evidence import face_basis, frame_faces, previous_face_observation, visible_people
from .labels import annotation_revision, frame_evidence
from .scene import layout_signature, place_experience
from .familiarity import observation_note


_OBSERVATIONS = """select f.id as frame,f.source,f.captured,f.asset,f.rowid as seq,f.field_stream,
    s.description,s.change_degree,s.change_reason,
    coalesce(s.detections,(select json_extract(e.data,'$.result.detections') from evidence e
        where e.frame=f.id and e.module='local_detection'),(select d.detections from snapshots d where d.frame=f.id
        and d.subject=f.subject and d.model='local' order by d.completed desc limit 1)) as detections,
    s.field_record,s.familiarity from frames f left join snapshots s on s.id=(
        select ss.id from snapshots ss where ss.frame=f.id and ss.subject=f.subject
        and ss.frame=ss.description_frame and ss.described_at>0 and ss.model!='local'
        and ss.reason not in ('observation_result','recall_image','main_image','sample','local_detection')
        order by ss.completed desc,ss.rowid desc limit 1) """


def _selection(c, anchor, inclusive):
    row = c.execute("""select * from field_selections where stream=?
        and (captured,seq)<=(?,?) order by captured desc,seq desc limit 1""",
        (anchor['field_stream'],anchor['captured'],anchor['seq']-int(not inclusive))).fetchone()
    return (json.loads(row['members']),row['start_seq'],row) if row else ([],0,None)


def _member_rows(c, subject, members):
    return c.execute(_OBSERVATIONS + """where f.subject=? and f.id in (select value from json_each(?))
        order by f.captured,f.rowid""", (subject,json.dumps(members))).fetchall()


def _rank_views(c, subject, rows, config, preferred=()):
    """Prefer independent evidence over repeated views of the same state."""
    if not rows:
        return []
    newest = rows[-1]
    chosen = [newest]
    terms, cues = {}, {}
    for row in rows:
        frame = row['frame']
        terms[frame] = query_terms(row['description'])
        cues[frame] = set(layout_signature(json.loads(row['detections'] or '[]')))
        if config.face_enabled:
            people = visible_people({'analysis':frame_evidence(c,subject,frame),
                                     'frame':frame, 'captured':row['captured']})
            cues[frame].update('person:'+owner for owner in people)
        for place in c.execute('select distinct place from active_place_facts where subject=? and frame=?',
                               (subject,frame)):
            cues[frame].add('place:'+place[0])
    while len(chosen) < config.field_capacity:
        candidates = [r for r in rows if r not in chosen and (r['frame'] in preferred or all(
            r['description']!=k['description'] or cues[r['frame']]!=cues[k['frame']]
            for k in chosen))]
        if not candidates:
            break
        known_cues = set().union(*(cues[k['frame']] for k in chosen))
        def priority(r):
            frame = r['frame']
            words = terms[frame]
            new_content = min(len(words-terms[k['frame']])/max(len(words),1) for k in chosen)
            # Freshness is a soft preference. A distinctive layout or a visible
            # transition can justify retaining a much earlier frame indefinitely.
            freshness = 1 / (1 + (newest['captured']-r['captured']) / config.recent_scene_seconds)
            score = (len(cues[frame]-known_cues) + new_content +
                     0.7*(r['change_degree'] in ('medium','high')) + 0.15*freshness)
            return frame in preferred, score, r['captured']
        chosen.append(max(candidates,key=priority))
    return [r['frame'] for r in chosen]


def update_selection(c, subject, frame, config, reviewed_views=None):
    """Save the evidence set for this observation; earlier calls keep their own boundary."""
    anchor = c.execute('select rowid as seq,* from frames where subject=? and id=?',(subject,frame)).fetchone()
    previous, start_seq, preceding = _selection(c,anchor,False)
    if not previous and anchor['field_stream'] != frame:
        # Bootstrap old independent observations still available on upgrade.
        legacy = c.execute(_OBSERVATIONS + """where f.field_stream=? and f.captured>=?
            and (f.captured,f.rowid)<(?,?) and s.description is not null order by f.captured,f.rowid""",
            (anchor['field_stream'],anchor['captured']-config.recent_scene_seconds,
             anchor['captured'],anchor['seq'])).fetchall()
        for i in range(len(legacy)-1,-1,-1):
            if legacy[i]['change_degree']=='high':
                start_seq = legacy[i]['seq']
                legacy = legacy[i:]
                break
        previous = _rank_views(c, subject, legacy, config)
    rows = _member_rows(c,subject,[*previous,frame])
    if not rows or rows[-1]['frame']!=frame or not rows[-1]['description']:
        return
    # Optical cuts bound the comparison sheet. Physical moves bound the current place;
    # a disconnected view also breaks the chain used to learn a name or landmark.
    current = rows[-1]
    field = json.loads(current['field_record'] or '{}')
    place_start = witness_start = None
    if 'place_relation' in field:
        from .observed_places import scene_at
        place_start = witness_start = 0
        if preceding:
            place_start = preceding['place_start']
            if place_start is None:
                legacy_scene = scene_at(c,subject,preceding['frame'])
                place_start = legacy_scene[1] if legacy_scene else preceding['start_seq']
            witness_start = preceding['witness_start'] if preceding['witness_start'] is not None else place_start
        if preceding and field['place_relation']=='same' and field.get('previous_frame'):
            # A recovered visual anchor can reconnect the place after an occlusion.
            reference = scene_at(c,subject,field['previous_frame'])
            if reference == (anchor['field_stream'],place_start):
                witness_start = scene_at(c,subject,field['previous_frame'],witness=True)[1]
        if field['place_relation']=='changed':
            place_start = witness_start = anchor['seq']
        elif field['place_relation']=='unknown' and preceding:
            witness_start = anchor['seq']
    if current['change_degree']=='high':
        rows = rows[-1:]
        start_seq = anchor['seq']
    kept = set()
    if reviewed_views is not None:
        examined, kept = reviewed_views
        rows = [r for r in rows if r['frame'] not in examined or r['frame'] in kept]
    chosen = _rank_views(c, subject, rows, config, kept)
    c.execute('''insert or replace into field_selections
        (frame,stream,captured,seq,start_seq,members,place_start,witness_start) values(?,?,?,?,?,?,?,?)''',
        (frame,anchor['field_stream'],anchor['captured'],anchor['seq'],start_seq,json.dumps(chosen),place_start,witness_start))


def _representatives(rows, limit):
    """Keep the latest state, then the temporal baseline and marked transitions."""
    if not rows:
        return []
    selected = {rows[-1]['frame']: rows[-1]}
    changes = [r for r in reversed(rows) if r['change_degree'] in ('medium', 'high')]
    seen = {(rows[-1]['asset'], rows[-1]['description'])}
    # Preserve change points even when an earlier and later view agree again.
    for row in [rows[0], *changes, *reversed(rows[1:-1])]:
        if len(selected) >= limit:
            break
        key = row['asset'], row['description']
        if key not in seen or row['change_degree'] in ('medium', 'high'):
            selected.setdefault(row['frame'], row)
            seen.add(key)
    return sorted(selected.values(), key=lambda r: r['captured'])


def _clip(text, size):
    if size <= 0:
        return ''
    return text if len(text) <= size else text[:size - 1] + '…'


def _frame_people(analysis, row, label, aliases):
    faces = frame_faces(analysis, row['frame'], row['captured'])
    people = []
    for index, face in enumerate(faces, 1):
        ref = face.get('face')
        ambiguous = face.get('ambiguous')
        owner = '' if ambiguous else face.get('object_id') or ''
        known_ref = ref and not ambiguous
        if not known_ref:
            ref = f"图{row['seq']}面{index}"
        basis = face_basis(face)
        if owner:
            name = label(owner) if label else None
            if not name:
                name = aliases.setdefault(owner, '关联人物' + str(len(aliases) + 1))
        else:
            name = ref
        if (owner or face.get('candidate_object_id')) and face.get('association_basis'):
            basis += '；' + ('' if owner else '待确认档案的') + face['association_basis']
            if face.get('association_reason'):
                basis += '，依据：' + face['association_reason']
            if face.get('association_at'):
                basis += '（关联于' + sample_time(face['association_at']) + '）'
        box = face.get('box') or ()
        if (len(box) == 4 and all(type(v) in (float, int) and 0 <= v <= 1 for v in box)
                and box[0] < box[2] and box[1] < box[3]):
            x = (box[0] + box[2]) / 2
            basis += '，位于画面' + ('左侧' if x < 1/3 else '右侧' if x > 2/3 else '中部')
        prior = previous_face_observation(face)
        people.append({'label': name, 'face_ref': ref, 'basis': basis, 'object_id': owner,
                       **({'prior_face_observation':prior} if prior else {})})
    return people


def _labels(c, subject, row, label, aliases, face_enabled):
    frame = row['frame']
    people = _frame_people(frame_evidence(c, subject, frame), row, label, aliases) if face_enabled else []
    info = place_experience(c, subject, frame, json.loads(row['detections'] or '[]'))
    place = {'name':info['place'], 'status':info['status']} if info.get('place') else {}
    result = {'people':people, 'place':place}
    if row['familiarity'] and info['status'] in ('unknown','previously_reported'):
        result['familiarity'] = observation_note(row['familiarity'])
    return result


def _local_cues(c, row):
    data = c.execute("select data from evidence where frame=? and module='local_detection'", (row['frame'],)).fetchone()
    if not data:
        return ''
    evidence = json.loads(data[0])
    if evidence.get('status') != 'completed' or evidence.get('observed_at') != row['captured']:
        return ''
    result = evidence.get('result') or {}
    detector = result.get('detector')
    method = {'pixels':'本地像素差异检测','yolo':'本地物体检测（YOLO）'}.get(detector,'本地检测')
    objects = Counter(str(d['class'])[:32] for d in result.get('detections',()) if d.get('class'))
    notes = [method + '已完成']
    if objects:
        notes.append('检出' + '、'.join(f'{name}×{count}' for name,count in objects.most_common(8)))
    if result.get('comparable') and isinstance(result.get('changed'),bool):
        if detector == 'pixels':
            difference = '超过' if result['changed'] else '未超过'
            comparison = f'整幅缩略灰度图的平均差{difference}阈值。物体、颜色和局部动作仍需看图确认'
        elif detector == 'yolo':
            difference = '有变化' if result['changed'] else '未触发变化标记'
            comparison = f'物体类别、跟踪或大致位置的检测结果{difference}。颜色和手势仍需看图确认'
        else:
            comparison = '本地检测器' + ('标出了变化' if result['changed'] else '未标出变化') + '，具体变化内容待看图'
        notes.append('与本路采样基准相比，' + comparison)
    return '。'.join(notes) + '。'


def _pending_rows(c, store, subject, anchor, inclusive, cutoff):
    # A slow observation can take longer than the narrative interval. Read the
    # full available suffix, but load labels and pixels only for the chosen rows.
    after = (cutoff['captured'], cutoff['seq']) if cutoff else (0, 0)
    through = (anchor['captured'], anchor['seq'] - int(not inclusive))
    span = """from frames f where f.subject=? and f.field_stream=? and f.sample_ready=1 and f.environment_sample=1
        and (f.captured,f.rowid)>(?,?) and (f.captured,f.rowid)<=(?,?)"""
    bounds = (subject, anchor['field_stream'], *after, *through)
    total = c.execute('select count(*) ' + span, bounds).fetchone()[0]
    if not total:
        return [], 0, {}
    states = store.observation_states()
    limit = store.config.field_pending_limit
    recent = [r[0] for r in c.execute('select f.id ' + span +
              ' order by f.captured desc,f.rowid desc limit ?', (*bounds, limit))]
    active = [r[0] for r in c.execute('select f.id ' + span +
              ' and f.id in (select value from json_each(?)) order by f.captured desc,f.rowid desc',
              (*bounds,json.dumps(list(states))))] if states else []
    chosen = list(dict.fromkeys([recent[0], *sorted(active, key=lambda f: states[f]!='observing'), *recent]))[:limit]
    return _member_rows(c, subject, chosen), total, states


def recent_field(store, subject, *, anchor_frame=None, label=None, include_anchor=True):
    config = store.config
    result = {'as_of': None, 'formed_through': None, 'text_start': None, 'frames': [],
              'description': '', 'pending': [], 'pending_total': 0}
    with store.db() as c:
        c.execute('begin')
        if anchor_frame is None:
            current = c.execute('select frame from sample_current where subject=?', (subject,)).fetchone()
            if not current:
                return result
            anchor_frame = current['frame']
        anchor = c.execute('select rowid as seq,* from frames where subject=? and id=? and sample_ready=1',
                           (subject, anchor_frame)).fetchone()
        if not anchor:
            return result
        result['label_revision'] = annotation_revision(c,subject)
        result['as_of'] = anchor['captured']
        start = anchor['captured'] - config.recent_scene_seconds
        ranked, start_seq, cutoff = _selection(c, anchor, include_anchor)
        result['scene_start_seq'] = start_seq
        result['place_start'] = (cutoff['place_start'] if cutoff is not None and cutoff['place_start'] is not None else start_seq)
        result['anchor_seq'] = anchor['seq']
        if cutoff is None:
            cutoff = c.execute(_OBSERVATIONS + """where f.subject=? and f.field_stream=?
                and (f.captured,f.rowid)<=(?,?) and s.description is not null
                order by f.captured desc,f.rowid desc limit 1""", (subject,anchor['field_stream'],
                anchor['captured'],anchor['seq']-int(not include_anchor))).fetchone()
        if cutoff:
            boundary = _member_rows(c,subject,[cutoff['frame']])[0]
            result['formed_through'] = {'frame':boundary['frame'], 'captured':boundary['captured'],
                                        'description':boundary['description']}
        # Recent observations supply narrative detail and pending input. Independently
        # retained evidence may be much older than this advisory time horizon.
        samples = c.execute(_OBSERVATIONS + """where f.subject=? and f.field_stream=? and f.sample_ready=1 and f.captured>=? and f.rowid>=?
            and (f.captured,f.rowid)<=(?,?) order by f.captured,f.rowid""",
            (subject,anchor['field_stream'],start,start_seq,anchor['captured'],anchor['seq']-int(not include_anchor))).fetchall()
        if ranked:
            rows = {r['frame']:r for r in _member_rows(c,subject,ranked)}
            rows.update((r['frame'],r) for r in samples)
            samples = sorted(rows.values(),key=lambda r:(r['captured'],r['seq']))
        # A confirmed whole-scene break starts a new field on that frame.
        for index in range(len(samples)-1, -1, -1):
            if samples[index]['change_degree'] == 'high':
                samples = samples[index:]
                break
        described = [row for row in samples if row['description']]
        # An old interpretation remains in the snapshot archive. Do not recycle
        # it as a fresh caption after the same stream has resolved the overlap.
        corrections = []
        for row in reversed(described):
            record = json.loads(row['field_record'] or '{}')
            correction = record.get('visual_correction') or record.get('visual_recheck')
            if correction:
                corrections.append((row['captured'], correction['old']))
        if corrections:
            described = [row for row in described if not any(
                row['captured'] < at and term in row['description'] for at, term in corrections)]
            result['corrected_terms'] = corrections
        pending, result['pending_total'], states = _pending_rows(c,store,subject,anchor,include_anchor,cutoff)
        aliases = {}
        if not include_anchor:
            row = _member_rows(c, subject, [anchor_frame])[0]
            result['anchor_context'] = {'captured':anchor['captured'], 'source':anchor['source'],
                                         'local_cues':_local_cues(c,row),
                                         **_labels(c,subject,row,label,aliases,config.face_enabled)}
            if cutoff:
                reference = json.loads(boundary['field_record'] or '{}').get('comparison_anchor')
                if reference:
                    rows = _member_rows(c, subject, [reference])
                    if rows and rows[0]['field_stream'] == anchor['field_stream']:
                        row = rows[0]
                        result['comparison_anchor'] = {
                            'frame':reference, 'captured':row['captured'], 'source':row['source'],
                            'description':row['description'], 'local_cues':_local_cues(c,row),
                            **_labels(c,subject,row,label,aliases,config.face_enabled)}
        result['pending'] = [
            {'frame':row['frame'], 'captured':row['captured'], 'source':row['source'],
             'status':states.get(row['frame'], 'sampled'),
             'local_cues':_local_cues(c,row),
             **_labels(c,subject,row,label,aliases,config.face_enabled)} for row in pending]
        if not ranked:  # A store upgraded in the middle of an existing capture.
            ranked = _rank_views(c, subject, described, config)
        pictures = {frame:rank for rank,frame in enumerate(ranked[:config.field_capacity],1)}
        if not pictures or not described:
            return result
        # Allocate one share per narrative observation; the sum of all rendered lines AND
        # separators fits the budget. Descriptions are excerpts of this exact frame.
        # Stage two consumes independent observations and pixels; the previous
        # synopsis never feeds back into the next model request.
        account = ''
        budget = config.field_text_chars
        source_times = {r['captured'] for r in samples}
        if include_anchor:
            last = described[-1]
            record = json.loads(last['field_record'] or '{}')
            since = record.get('scene_since')
            covered = since in source_times and since <= last['captured']
            if covered and record.get('scene_account'):
                first_age = round(anchor['captured']-since, 1)
                last_age = round(anchor['captured']-last['captured'], 1)
                heading = (f'{first_age:g}秒前至本帧' if last_age == 0 else f'{first_age:g}至{last_age:g}秒前') + '的场景：'
                motion = record.get('observer_motion')
                motion_note = ('观察点' + motion + '：' + record['observer_basis'].rstrip('。') + '。'
                               if motion and record.get('observer_basis') else '')
                account = _clip(heading + motion_note + record['scene_account'], budget // 2)
            elif record.get('observer_motion'):
                observer = ('观察点' + record['observer_motion'] + '：' + record.get('observer_basis','')
                            if covered else '观察点：无法判断。当前场内缺少可用的前后比较。')
                account = _clip(observer, budget // 2)
            budget -= len(account) + bool(account)
        timeline = _representatives(described, max(1, budget // 150))
        result['text_start'] = min(timeline[0]['captured'], since) if account and covered else timeline[0]['captured']
        selected = {r['frame'] for r in timeline}
        needed = selected | pictures.keys()
        share = (budget - len(timeline) + 1) // len(timeline)
        lines = [account] if account else []
        for row in described:
            if row['frame'] not in needed:
                continue
            frame, captured = row['frame'], row['captured']
            record = json.loads(row['field_record'] or '{}')
            unresolved = bool(record.get('comparison_anchor'))
            labels = _labels(c,subject,row,label,aliases,config.face_enabled)
            people, place = labels['people'], labels['place']
            name = place.get('name')
            at = round(anchor['captured'] - captured, 1)
            heading = '本帧' if captured == anchor['captured'] else f'{at:g}秒前'
            if captured < start:
                heading += '（较早依据）'
            if unresolved:
                heading = '（与原场关系待核对）' + heading
            tags = [{'reported':'当时陈述', 'consistent':'布局支持', 'candidate':'地点候选'}.get(place['status'],place['status'])
                    + '：' + name] if name else []
            if people:
                tags.append('画面人物候选：' + '、'.join(p['label'] for p in people))
            if include_anchor and tags:
                heading += '（' + '；'.join(tags) + '）'
            reason = row['change_reason'] if row['change_degree'] in ('medium', 'high', 'low') else ''
            reason = _clip(reason, share // 3)
            tail = '；变化：' + reason if reason else ''
            heading = _clip(heading, max(12,share // 3)) + '：'
            desc = _clip(row['description'], max(0,share - len(heading) - len(tail)))
            if frame in selected:
                lines.append(_clip(heading + desc + tail, share))
            if frame not in pictures:
                continue
            since = record.get('scene_since')
            has_reference = since in source_times and since <= captured
            motion = record.get('observer_motion', '无法判断') if has_reference else '无法判断'
            motion_basis = record.get('observer_basis', '') if has_reference else '当前场内缺少前后比较依据。'
            result['frames'].append({'frame': frame, 'captured': captured, 'source':row['source'], 'description': desc,
                                     'retention_rank':pictures[frame], 'change_degree': row['change_degree'], 'change_reason': reason,
                                     **({'observed_description': row['description'], 'comparison_reason': row['change_reason'],
                                         'spatial_observation': record.get('spatial_observation', '')}
                                        if not include_anchor else {}),
                                     **({'scene_relation':record['scene_relation'], 'within_scene_change':record['change_degree']}
                                        if 'scene_relation' in record and 'change_degree' in record else {}),
                                     **({'unresolved_scene':True} if unresolved else {}),
                                     'next_check':record.get('next_check',''), 'people': people, 'place': place,
                                     **({'familiarity':labels['familiarity']} if labels.get('familiarity') else {}),
                                     'observer_motion':motion, 'observer_basis':motion_basis})
        result['description'] = '\n'.join(lines)[:config.field_text_chars]
    return result
