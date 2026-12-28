"""Choose a byte-bounded representative gallery, independently for each person."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3


def important(path, subject, person, *, timeout=0):
    """Read the existing archive choice. A failed read must not shrink a gallery."""
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)) as db:
        if not db.execute("select 1 from sqlite_master where name='archive_tiers'").fetchone():
            return False
        return bool(db.execute("""select 1 from archive_tiers where subject=?
            and kind='person' and owner=? and tier='important'""", (subject, person)).fetchone())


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


def enforce(db, subject, person, limit):
    used = db.execute('''select coalesce(sum(length(image)),0) from person_photo_history
                         where subject_id=? and object_id=?''', (subject, person)).fetchone()[0]
    if used > limit:
        # Give the newest example of a year, appearance or trait the most
        # credit. Rank once instead of rescanning the whole gallery per photo.
        rows = db.execute(
            '''select h.id,length(image),captured,last_seen,status,basis,appearance,observations
            from person_photo_history h left join portrait_traits t on h.id=t.id
            where subject_id=? and object_id=? and length(image)<=?
            order by (status='confirmed') desc, (basis in ('track_context','withdrawn_face_match')),
                     last_seen desc,h.id''', (subject, person, limit))
        seen = Counter()
        ranked = []
        for key, size, captured, at, status, basis, appearance, observations in rows:
            year = datetime.fromtimestamp(captured, timezone.utc).year if captured else 'unknown'
            traits = [('year', year), ('view', appearance),
                      *(('observation', v) for v in json.loads(observations or '[]'))]
            diversity = sum(1 / (1 + seen[f]) for f in traits)
            seen.update(traits)
            # A context crop only uses space left after more reliable material.
            priority = (status == 'confirmed', basis != 'withdrawn_face_match',
                        basis != 'track_context', basis == 'manual', diversity, at, key)
            ranked.append((priority, key, size))
        kept = set()
        remaining = limit
        for _, key, size in sorted(ranked, reverse=True):
            if size <= remaining:
                kept.add(key)
                remaining -= size
        removed = [row for row in db.execute('''select id from person_photo_history
                       where subject_id=? and object_id=?''', (subject, person)) if row[0] not in kept]
        db.executemany('delete from portrait_traits where id=?', removed)
        db.executemany('delete from person_photo_history where id=?', removed)
    latest = db.execute(
        "select image,last_seen from person_photo_history where subject_id=? and object_id=? and status='confirmed' order by last_seen desc limit 1",
        (subject, person),
    ).fetchone()
    if latest:
        db.execute('insert or replace into person_photos values(?,?,?,?)', (subject, person, *latest))
    else:
        db.execute('delete from person_photos where subject_id=? and object_id=?', (subject, person))
