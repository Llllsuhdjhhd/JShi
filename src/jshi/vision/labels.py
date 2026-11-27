"""Resolve scoped visual labels against the same object IDs used by speech."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def _reference_path(c):
    main = next(r[2] for r in c.execute('pragma database_list') if r[1] == 'main')
    return Path(main).parent.parent / 'face_references.sqlite3'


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
        bindings = {key:(owner,basis) for key,owner,basis in refs.execute(
            f'select face,object_id,basis from faces where subject=? and face in ({placeholders})',
            (subject,*keys))}
    for face in faces:
        binding = bindings.get(face['face'])
        if binding and binding[0] and face.get('object_id') != binding[0]:
            face.update(object_id=binding[0], certainty='tentative',
                        association_basis={'manual':'人工关联', 'spoken_identity_confirmation':'现场问答确认'}.get(binding[1],'主认知关联'))
    return rows
