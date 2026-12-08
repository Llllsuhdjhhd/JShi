"""Resolve scoped visual labels against the same object IDs used by speech."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from jshi.recognition.face_register import profile_statuses


def _reference_path(c):
    main = next(r[2] for r in c.execute('pragma database_list') if r[1] == 'main')
    return Path(main).parent.parent / 'face_references.sqlite3'


def associable_faces(measured):
    counts = Counter(face.get('face') for face in measured)
    return {face['face']: face for face in measured
            if face.get('face') and counts[face['face']] == 1 and not face.get('ambiguous')
            and face.get('basis') != '人体轨迹延续'}


def annotation_revision(c, subject, *, timeout=5):
    place = c.execute('select max(seq) from place_labels where subject=?', (subject,)).fetchone()[0]
    path = _reference_path(c)
    face = None
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=timeout)) as refs:
            if refs.execute("select 1 from sqlite_master where name='face_labels'").fetchone():
                face = refs.execute('select max(seq) from face_labels where subject=?', (subject,)).fetchone()[0]
    return face or 0, place or 0


def frame_evidence(c, subject, frame):
    rows = [json.loads(row[0]) for row in c.execute(
        'select e.data from evidence e join frames f on f.id=e.frame where f.subject=? and f.id=? order by e.module',
        (subject,frame))]
    faces = [face for row in rows if row.get('module') in ('face','face_review') and row.get('status')=='completed'
             for face in (row.get('result') or {}).get('faces', ()) if face.get('face') and not face.get('ambiguous')]
    if not faces:
        return rows
    path = _reference_path(c)
    if not path.is_file():
        return rows
    keys = sorted({f['face'] for f in faces})
    placeholders = ','.join('?' for _ in keys)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as refs:
        # Older reference stores may predate the annotation log or its optional reasons.
        tables = {r[0] for r in refs.execute("select name from sqlite_master where type='table'")}
        join = ''
        recorded, reason = 'NULL', 'NULL'
        if 'face_labels' in tables:
            join = ("left join face_labels l on l.seq=(select max(h.seq) from face_labels h "
                    "where h.subject=f.subject and h.face=f.face and h.owner=f.object_id)")
            recorded = 'l.recorded'
            if 'face_label_reasons' in tables:
                join += ' left join face_label_reasons r on r.seq=l.seq'
                reason = 'r.reason'
        bindings = {key: (owner, basis, at, why) for key, owner, basis, at, why in refs.execute(
            f"select f.face,f.object_id,f.basis,{recorded},{reason} from faces f {join} "
            f"where f.subject=? and f.face in ({placeholders})", (subject, *keys))}
    measured_owners = {bindings[f['face']][0] for f in faces if f.get('match_pool') and f['face'] in bindings}
    statuses = profile_statuses(path.parent, measured_owners - {''})
    for face in faces:
        binding = bindings.get(face['face'])
        if not binding:
            continue
        owner, basis, at, why = binding
        if not (owner or at):
            continue
        if face.get('match_pool'):
            face.pop('candidate_object_id', None)
            if statuses.get(owner)=='provisional':
                face['candidate_object_id'] = owner
            if statuses.get(owner)!='confirmed':
                owner = ''
        if owner:
            face.pop('prior_face_observation', None)
        if owner != face.get('object_id'):
            face.update(object_id=owner, certainty='tentative' if owner else 'unknown')
        if basis:
            face['association_basis'] = {'manual': '人工关联', 'spoken_identity_confirmation': '现场语音确认',
                                         'main_visual_association': '主认知按帧关联'}.get(basis, basis)
        if why:
            face['association_reason'] = why
        if at:
            face['association_at'] = at
    return rows
