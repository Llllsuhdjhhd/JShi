"""Choose a byte-bounded representative gallery, independently for each person."""

from collections import Counter
from datetime import datetime, timezone
import json


def initialize(db):
    db.execute(
        'create table if not exists portrait_budget(subject text,person text,capacity integer not null,primary key(subject,person))'
    )
    db.execute(
        'create table if not exists portrait_traits(id text primary key,appearance text,observations text)'
    )
    db.execute(
        'create table if not exists portrait_descriptions(subject text,frame text,description text,primary key(subject,frame,description))'
    )


def enforce(db, subject, person, default):
    row = db.execute(
        'select capacity from portrait_budget where subject=? and person=?', (subject, person)
    ).fetchone()
    limit = row[0] if row else default
    samples = db.execute(
        '''select h.id,length(image),captured,last_seen,status,basis,appearance,observations
        from person_photo_history h left join portrait_traits t on h.id=t.id
        where subject_id=? and object_id=? order by last_seen desc,h.id''',
        (subject, person),
    ).fetchall()
    if sum(r[1] for r in samples) > limit:

        def features(r):
            year = datetime.fromtimestamp(r[2], timezone.utc).year if r[2] else 'unknown'
            return [('year', year), ('view', r[6]), *[('observation', v) for v in json.loads(r[7] or '[]')]]

        covered = Counter()
        remaining = limit
        while affordable := [r for r in samples if r[1] <= remaining]:

            def merit(r):
                novelty = sum(1 / (1 + covered[f]) for f in features(r))
                return (remaining == limit and r[4] == 'confirmed', novelty, r[5] == 'manual', r[3])

            best = max(affordable, key=merit)
            covered.update(features(best))
            remaining -= best[1]
            samples.remove(best)
        db.executemany('delete from portrait_traits where id=?', [(r[0],) for r in samples])
        db.executemany('delete from person_photo_history where id=?', [(r[0],) for r in samples])
    latest = db.execute(
        "select image,last_seen from person_photo_history where subject_id=? and object_id=? and status='confirmed' order by last_seen desc limit 1",
        (subject, person),
    ).fetchone()
    if latest:
        db.execute('insert or replace into person_photos values(?,?,?,?)', (subject, person, *latest))
    else:
        db.execute('delete from person_photos where subject_id=? and object_id=?', (subject, person))
