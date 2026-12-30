"""Eligibility of place reference images. Auditing a snapshot never changes its contents."""

from collections import Counter, defaultdict
import json
from math import isfinite

from . import field_places, place_gallery, place_segments


def _has(db, table):
    return bool(db.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone())


def initialize(db):
    db.execute("create index if not exists field_place_same_pixels on field_frames(subject,hash)")
    db.execute("create index if not exists field_place_same_frame on field_place_views(subject,frame)")
    db.execute("""create table if not exists field_place_spare_views(
        subject text, profile integer, frame text, primary key(subject,profile,frame)) without rowid""")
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
    db.execute("""create index if not exists field_view_guess_frame on field_inputs(
        subject,coalesce(nullif(json_extract(meta,'$.sample_frame'),''),json_extract(meta,'$.evidence[0]')))
        where json_valid(meta) and json_extract(meta,'$.recognized_unit') is not null
        and json_extract(meta,'$.recognized_unit')!=''""")
    # The journal adds aliases later on first creation. An empty journal needs no backfill.
    if 'aliases' in {r[1] for r in db.execute('pragma table_info(field_profiles)')}:
        for subject, in db.execute('select distinct subject from field_place_views'):
            preserve_flags(db, subject)
            compact(db, subject)


def compact(db, subject, profile=None):
    """Persist the bounded selection only on migration or legacy imports."""
    if not db.execute("""select 1 from field_place_views v where v.subject=? and (? is null or v.profile=?)
            and not exists(select 1 from field_place_spare_views x where x.subject=v.subject
                           and x.profile=v.profile and x.frame=v.frame)
            group by v.profile having count(*)>? limit 1""",
            (subject, profile, profile, place_gallery.VIEW_LIMIT)).fetchone():
        return
    for row in references(db, subject, profile=profile):
        if row['reasons'] == ['gallery_capacity'] and (profile is None or profile == row['profile']):
            place_gallery.shelve(db, subject, row['profile'], [row['frame']])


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


def references(db, subject, *, profile=None, same_pixels_as=None, audit_all=False):
    """Shared eligibility for comparison and read-only audit, including pre-migration snapshots."""
    scope = ''
    args = [subject]
    spare_join, spare_flag = '', '0'
    if same_pixels_as is None and _has(db, 'field_place_spare_views'):
        spare_join = """ left join field_place_spare_views x on x.subject=v.subject
                        and x.profile=v.profile and x.frame=v.frame"""
        spare_flag = 'x.frame is not null'
        if not audit_all:
            # A second legacy owner can reference a shelved frame. Both must
            # still take part in the conflict check before gallery selection.
            scope += """ and (x.frame is null or exists(select 1 from field_place_views peer
                where peer.subject=v.subject and peer.frame=v.frame and peer.profile<>v.profile))"""
    if profile is not None:
        # Keep conflicting owners of the same frame visible to this audit.
        scope += ' and v.frame in (select frame from field_place_views where profile=? and subject=?)'
        args.extend((profile, subject))
    if same_pixels_as is not None:
        # Apply exactly the same eligibility tests to duplicate imports at admission.
        scope += """ and (v.frame=? or v.frame in
            (select f.frame from field_frames f join field_frames original
              on original.hash=f.hash and original.subject=f.subject
              where f.subject=? and original.frame=?))"""
        args.extend((same_pixels_as, subject, same_pixels_as))
    rows = [dict(r) for r in db.execute("""
        select v.profile,v.frame,v.vector,v.description,p.name,p.anchor,p.parent,p.active,p.category,
               f.hash,exists(select 1 from field_pixels where hash=f.hash) as available,
               """ + spare_flag + """ as spare
        from field_place_views v""" + spare_join + """
          left join field_profiles p on p.id=v.profile and p.subject=v.subject and p.kind='place'
          left join field_frames f on f.subject=v.subject and f.frame=v.frame
        where v.subject=?""" + scope + ' order by v.profile,v.frame', args)]
    if not rows:
        return
    flags = profile_flags(db, subject)
    grounded_ids = {
        r['profile']
        for r in rows
        if r.get('parent') is not None or (r.get('name') or '').strip()
    }
    if _has(db, 'field_place_visits'):
        grounded_ids.update(
            r[0] for r in db.execute(
                'select distinct room from field_place_visits where subject=? and room is not null',
                (subject,),
            )
        )
    if _has(db, 'field_place_bindings'):
        grounded_ids.update(
            r[0] for r in db.execute(
                "select distinct place_unit from field_place_bindings where subject=? and status='active'",
                (subject,),
            )
        )
    withdrawn = set()
    if _has(db, 'withdrawn_frames'):
        withdrawn = {r[0] for r in db.execute('select frame from withdrawn_frames where subject=?', (subject,))}
    boxes = frame_boxes(db, subject, (row['frame'] for row in rows))
    # Before the assignment ledger, a location guessed by a recognizer could
    # be copied into its own reference set. Read these traces without changing
    # old records or discarding unrelated, clean views of the same room.
    guesses = {r[0] for r in db.execute("""select coalesce(nullif(json_extract(meta,'$.sample_frame'),''),
            json_extract(meta,'$.evidence[0]')) from field_inputs where subject=? and json_valid(meta)
            and json_extract(meta,'$.recognized_unit') is not null and json_extract(meta,'$.recognized_unit')!=''
            and source in ('慢看','快看','固定场景')
            and coalesce(nullif(json_extract(meta,'$.sample_frame'),''),json_extract(meta,'$.evidence[0]'))
                in (select value from json_each(?))""", (subject, json.dumps([row['frame'] for row in rows])))}
    accepted = defaultdict(set)
    for row in rows:
        reasons = set(flags.get(row['profile'], ()))
        if not row['active'] or not row['anchor']:
            reasons.add('inactive_or_missing_profile')
        if row['category'] == '住宅' or (row['anchor'] or '').startswith('home:'):
            reasons.add('parent_only')
        status = place_segments.frame_status(db, subject, row['frame'], row['profile'])
        row['confirmed'] = status == 'confirmed'
        if status == 'conflict':
            reasons.add('suspended_or_reassigned')
        elif status == 'tentative' or status == 'legacy' and row['frame'] in guesses:
            reasons.add('unverified_attribution')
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
        row['grounded'] = row['profile'] in grounded_ids
        row['boxes'] = tuple(sorted(boxes[row['frame']]))
        if not reasons:
            accepted[row['frame']].add(row['profile'])
    eligible = defaultdict(list)
    for row in rows:
        if not row['reasons'] and len(accepted[row['frame']]) > 1:
            row['reasons'].append('conflicting_owners')
        if row.pop('spare'):
            row['reasons'].append('gallery_capacity')
        if not row['reasons']:
            eligible[row['profile']].append(row)
    # Keep the same bound for a read-only snapshot predating gallery maintenance.
    # Ownership checks, in contrast, must see every matching original.
    if same_pixels_as is None:
        for group in eligible.values():
            if len(group) > place_gallery.VIEW_LIMIT:
                excluded = place_gallery.overflow(group)
                for row in group:
                    if row['frame'] in excluded:
                        row['reasons'].append('gallery_capacity')
    yield from rows


def audit(db, subject):
    """Return anonymous, local codes only. A readable image still requires an independent review of attribution."""
    from .place_recall import image, vector
    profiles, frames, pictures, items = {}, {}, {}, []
    for row in references(db, subject, audit_all=True):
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
