"""One intermediate observation for two independent visual comparisons.

The index records which pair to recheck, not a room assignment or a gallery
entry. No text, thumbnails or additional copy of a photograph are retained.
"""
import json
from math import dist, isfinite

from . import place_alignment as geometry, place_segments as segments, place_view_audit as views

MAX_AGE = 7 * 86400
MAX_PER_ROOM = 4


def initialize(db):
    db.execute("""
        create table if not exists field_place_overlaps(
          subject text, input_id integer, frame text not null, digest text not null, captured real not null,
          segment integer not null, masks text not null, profile integer not null, reference text not null,
          original_hash text not null, original_masks text not null, features text not null,
          primary key(subject,input_id))""")
    db.execute("create index if not exists place_overlap_room on field_place_overlaps(subject,profile,captured desc)")
    db.execute("""
        create trigger if not exists place_overlap_withdraw after delete on field_frames begin
          delete from field_place_overlaps where subject=old.subject and (frame=old.frame or reference=old.frame);
        end;
    """)


def _masks(boxes):
    return json.dumps(sorted(boxes), separators=(',', ':'))


def observation(db, subject, session, frame, at):
    if not isinstance(at, (int, float)) or not isfinite(at) or at <= 0 or not views._has(db, 'field_place_observations'):
        return None
    row = db.execute("""select o.input_id,o.segment,f.hash from field_place_observations o
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        where o.subject=? and o.frame=? and o.session=? and o.captured=? and o.source in ('慢看','固定场景')
        order by o.input_id desc limit 1""", (subject, frame, session, at)).fetchone()
    if row:
        owner = segments.owner(db, subject, row[0])
        if owner and not owner['held']:
            return (*row, owner['revision'], owner['room'])
    return None


def note(db, subject, current, frame, at, boxes, features, origin):
    """Only a fresh, single, directly verified comparison may supply a middle image."""
    ident, segment, digest, _, room = current
    target = origin['profile']
    if room not in (None, target) or digest == origin['hash']:
        return
    if segments.frame_status(db, subject, frame, target) == 'conflict':
        return
    # Replaying an old observation must not overwrite newer angles or move a match.
    past = db.execute("""select captured,digest,features from field_place_overlaps
        where subject=? and profile=? order by captured desc,input_id desc""", (subject, target)).fetchall()
    if any(t > at or d == digest or at-t < MAX_AGE and dist(json.loads(v), features) < .38
           for t, d, v in past):
        return
    db.execute("""insert or ignore into field_place_overlaps values(?,?,?,?,?,?,?,?,?,?,?,?)""",
               (subject, ident, frame, digest, at, segment, _masks(boxes), target, origin['frame'],
                origin['hash'], _masks(origin['boxes']), json.dumps(features)))
    db.execute("""delete from field_place_overlaps where subject=? and profile=? and input_id not in
        (select input_id from field_place_overlaps where subject=? and profile=?
          order by captured desc,input_id desc limit ?)""", (subject,target,subject,target,MAX_PER_ROOM))


def options(db, subject, current, at, shortlist, values):
    """Return at most two earlier views per shortlisted place. Resolve both originals anew."""
    if not current or not views._has(db, 'field_place_overlaps'):
        return []
    from .place_recall import image

    found = []
    for group in shortlist:
        originals = {r['frame']:(data, r) for data, r in group}
        target = group[0][1]['profile']
        if current[-1] not in (None, target):
            continue
        rows = db.execute("""select l.* from field_place_overlaps l
            join field_place_observations o on o.subject=l.subject and o.input_id=l.input_id
              and o.frame=l.frame and o.captured=l.captured and o.segment=l.segment
            join field_frames f on f.subject=l.subject and f.frame=l.frame and f.hash=l.digest
            where l.subject=? and l.profile=? and l.captured>=? and l.captured<?
            and l.digest<>? and l.original_hash<>? order by l.captured desc,l.input_id desc""",
            (subject, target, at-MAX_AGE, at, current[2], current[2])).fetchall()
        start = len(found)
        for row in sorted(rows, key=lambda x:dist(values, json.loads(x['features']))):
            if row['reference'] not in originals:
                continue
            data, origin = originals[row['reference']]
            if (origin['hash'] != row['original_hash'] or _masks(origin['boxes']) != row['original_masks']):
                continue
            owner = segments.owner(db, subject, row['input_id'])
            if (not owner or owner['held'] or owner['room'] not in (None, target)
                    or segments.frame_status(db, subject, row['frame'], target) == 'conflict'):
                continue
            masks = tuple(sorted(views.frame_boxes(db, subject, [row['frame']])[row['frame']]))
            if _masks(masks) != row['masks']:
                continue
            middle = image(db, subject, row['frame'])
            if middle:
                token = (row['input_id'], row['digest'], row['segment'], owner['revision'], masks,
                         target, row['reference'], origin['hash'], row['frame'])
                found.append((token, middle, data, origin))
                if len(found) - start == 2:
                    break
    return found


def compare(detail, options):
    """The old-to-gallery edge must still pass distributed alignment. No transitive guesses."""
    from PIL import Image

    if not options:
        return None
    current = detail.edges
    if current is None:
        return None
    candidate = None
    for token, middle, data, origin in options:
        if candidate and origin['profile'] == candidate[0][5]:
            continue
        masks = token[4]
        try:
            other = detail.references.gradients(middle, masks, token[1])
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
        if not geometry.supported(current, other) and not detail.tilted(middle, masks, other, token[1]):
            continue
        if not geometry.supported(other, detail.references.gradients(data, origin['boxes'], origin['hash'])):
            continue
        if candidate:
            return None  # Even two good chains cannot break a tie between distinct rooms.
        candidate = (token, middle, dict(origin, frame=token[-1], description='', hash=token[1], boxes=masks))
    return candidate
