"""Eligibility of place reference images. Auditing a snapshot never changes its contents."""

from collections import Counter, defaultdict
import json
from math import isfinite

from . import field_places, place_segments


def _has(db, table):
    return bool(db.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone())


def initialize(db):
    db.execute("""create table if not exists field_place_quarantine(
        subject text, profile integer, reason text, primary key(subject,profile,reason))""")
    db.execute("""create table if not exists field_place_view_masks(
        subject text, frame text, boxes text, primary key(subject,frame))""")
    db.execute("""create trigger if not exists field_place_mask_withdraw after delete on field_frames
        begin delete from field_place_view_masks where subject=old.subject and frame=old.frame; end""")
    db.execute("""create index if not exists field_view_track_frame on field_inputs(
        subject,json_extract(meta,'$.sample_frame')) where source='人物' and json_valid(meta)""")
    db.execute("""create index if not exists field_view_past_names on field_inputs(
        subject,json_extract(meta,'$.recognized_unit'),json_extract(meta,'$.unit_name'))
        where json_valid(meta) and json_extract(meta,'$.recognized_unit') is not null""")
    # The journal adds aliases later on first creation. An empty journal needs no backfill.
    if 'aliases' in {r[1] for r in db.execute('pragma table_info(field_profiles)')}:
        for subject, in db.execute('select distinct subject from field_place_views'):
            preserve_flags(db, subject)


def profile_flags(db, subject):
    """Re-check name history, including superseded labels. Never interpret request-local L codes as ids."""
    names = field_places.person_names(db, subject)
    flags = defaultdict(set)
    if _has(db, 'field_place_quarantine'):
        for ident, reason in db.execute('select profile,reason from field_place_quarantine where subject=?', (subject,)):
            flags[ident].add(reason)
    for ident, name, category, aliases in db.execute(
            "select id,name,category,aliases from field_profiles where subject=? and kind='place'", (subject,)):
        if field_places.suspect(name, category, names):
            flags[ident].add('suspect_profile')
        if any(field_places.suspect(label, '', names) for label in json.loads(aliases or '[]')):
            flags[ident].add('suspect_label_history')
    if _has(db, 'field_place_bindings'):
        for ident, label in db.execute('select place_unit,label from field_place_bindings where subject=?', (subject,)):
            if field_places.suspect(label, '', names):
                flags[ident].add('suspect_label_history')
    for ident, label in db.execute("""
            select distinct p.id,json_extract(i.meta,'$.unit_name') from field_inputs i join field_profiles p
            on p.subject=i.subject and p.kind='place' and p.anchor=json_extract(i.meta,'$.recognized_unit')
            where i.subject=? and json_valid(i.meta) and json_extract(i.meta,'$.recognized_unit') is not null
            and p.anchor!=''""", (subject,)):
        if isinstance(label, str) and field_places.suspect(label, '', names):
            flags[ident].add('suspect_label_history')
    for ident, in db.execute("""
            select distinct p.id from field_profiles p join field_experiences e on e.profile=p.id
            where p.subject=? and p.kind='place' and e.category in ('身份与肖像','活动与习惯')""", (subject,)):
        flags[ident].add('person_entry')
    return flags


def preserve_flags(db, subject):
    """Write only at migration or archival time. A rename cannot release a quarantined profile."""
    db.executemany('insert or ignore into field_place_quarantine values(?,?,?)',
                   ((subject, ident, reason) for ident, reasons in profile_flags(db, subject).items()
                    for reason in reasons))


def track_boxes(meta):
    boxes = set()
    for track in meta.get('tracks') or ():
        if not isinstance(track, dict) or track.get('presence', 'present') != 'present':
            continue
        box = track.get('box')
        if (isinstance(box, (tuple, list)) and len(box) == 4
                and all(isinstance(v, (int, float)) and isfinite(v) and 0 <= v <= 1 for v in box)
                and box[0] < box[2] and box[1] < box[3]):
            boxes.add(tuple(box))
    return boxes


def frame_boxes(db, subject, frames):
    """Only exact-frame, present measurements. Trajectory evidence can span several different rooms."""
    boxes = defaultdict(set)
    args = (subject, json.dumps(list(frames)))
    if _has(db, 'field_place_view_masks'):
        for frame, saved in db.execute("""select frame,boxes from field_place_view_masks
                where subject=? and frame in (select value from json_each(?))""", args):
            boxes[frame].update(map(tuple, json.loads(saved)))
    for frame, meta in db.execute("""select json_extract(meta,'$.sample_frame'),meta from field_inputs
            where subject=? and source='人物' and json_valid(meta)
            and json_extract(meta,'$.sample_frame') in (select value from json_each(?))""", args):
        boxes[frame].update(track_boxes(json.loads(meta)))
    return boxes


def references(db, subject):
    """Shared eligibility for comparison and read-only audit, including pre-migration snapshots."""
    flags = profile_flags(db, subject)
    withdrawn = set()
    if _has(db, 'withdrawn_frames'):
        withdrawn = {r[0] for r in db.execute('select frame from withdrawn_frames where subject=?', (subject,))}
    rows = [dict(r) for r in db.execute("""
        select v.profile,v.frame,v.vector,v.description,p.name,p.anchor,p.parent,p.active,
               f.hash,exists(select 1 from field_pixels where hash=f.hash) as available
        from field_place_views v left join field_profiles p on p.id=v.profile and p.subject=v.subject
          and p.kind='place' left join field_frames f on f.subject=v.subject and f.frame=v.frame
        where v.subject=? order by v.profile,v.frame""", (subject,))]
    boxes = frame_boxes(db, subject, (row['frame'] for row in rows))
    for row in rows:
        reasons = set(flags.get(row['profile'], ()))
        if not row['active'] or not row['anchor']:
            reasons.add('inactive_or_missing_profile')
        if not place_segments.frame_eligible(db, subject, row['frame'], row['profile']):
            reasons.add('suspended_or_reassigned')
        if row['frame'] in withdrawn:
            reasons.add('withdrawn')
        elif not row['available']:
            reasons.add('missing_image')
        try:
            features = json.loads(row['vector'])
            if (not isinstance(features, list) or len(features) not in (48, 192)
                    or not all(isinstance(v, (float, int)) and isfinite(v) for v in features)):
                raise ValueError
            row['features'] = features
        except (ValueError, TypeError, OverflowError):
            reasons.add('invalid_vector')
        row['reasons'] = sorted(reasons)
        row['boxes'] = tuple(sorted(boxes[row['frame']]))
        yield row


def audit(db, subject):
    """Return anonymous, local codes only. A readable image still requires an independent review of attribution."""
    from .place_recall import image, vector
    profiles, frames, pictures, items = {}, {}, {}, []
    for row in references(db, subject):
        profile = profiles.setdefault(row['profile'], f'L{len(profiles) + 1}')
        frame = frames.setdefault(row['frame'], f'F{len(frames) + 1}')
        reasons = row['reasons']
        picture = None
        if row['available'] and 'withdrawn' not in reasons:
            picture = pictures.setdefault(row['hash'], f'I{len(pictures) + 1}')
            if not vector(image(db, subject, row['frame'])):
                reasons.append('invalid_image')
        items.append({'profile': profile, 'frame': frame, 'picture': picture, 'reasons': reasons,
                      'max_person_box_fraction': max((round((r-l)*(b-t), 3) for l,t,r,b in row['boxes']), default=None)})
    counts = Counter(r['picture'] for r in items if r['picture'])
    return {'profiles': len(profiles), 'frames': len(frames), 'pictures': len(pictures),
            'references': len(items), 'excluded': sum(bool(r['reasons']) for r in items),
            'repeated_pictures': sorted(k for k, n in counts.items() if n > 1), 'items': items}
