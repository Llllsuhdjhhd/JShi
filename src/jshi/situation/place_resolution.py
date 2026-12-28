"""Resolve rooms for both live pointing and the archive using the same observation ledger."""
import json

from .place_read import independent_view
from . import place_evidence, place_segments as segments, place_view_audit
from .place_overlap_match import strong_overlap

AMBIGUOUS = '原图与房间归属有冲突'
UNCERTAIN = '尚不能区分转向和换房'
HORIZON = 90
MAX_REFERENCES = 5


def observation(db, subject, ident):
    return db.execute("""select * from field_place_observations
        where subject=? and input_id=?""", (subject, ident)).fetchone()


def _anchors(db, subject, view, retrospective=False):
    # Use capture time, not worker completion order. A background record can
    # precede the voice commit even though it was not in the speaker's visit.
    return db.execute("""select o.*,a.profile,a.revision,p.parent from field_place_observations o
        join field_place_assignments a on a.revision=(select max(revision)
            from field_place_assignments where subject=o.subject and input_id=o.input_id)
        join field_profiles p on p.subject=o.subject and p.id=a.profile
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        where o.subject=? and o.session=? and o.captured between ? and ?
          and a.tentative=0 and a.reason<>? and o.input_id<>?
          and p.active=1 and p.kind='place' and p.category<>'住宅' and p.anchor not like 'home:%'
        order by o.frame=? desc,abs(o.captured-?),o.input_id desc limit 24""",
        (subject, view['session'], view['captured']-HORIZON, view['captured'] + (HORIZON if retrospective else 0),
         segments.GROWTH, view['input_id'], view['frame'], view['captured'])).fetchall()


def match(db, subject, view, home=None, *, retrospective=False):
    """Return (room, source observation) only for a unique direct match.

    A short interval, shared noun, consecutive segments or a recognition guess
    never establish identity. A match to a different household is a conflict.
    """
    if not view or not view['frame'] or place_evidence.withdrawn(db, subject, view['frame']):
        return None
    refs = _anchors(db, subject, view, retrospective)
    if not refs:
        return None
    flags = place_view_audit.profile_flags(db, subject)
    matches, seen, checked_rooms = {}, set(), set()
    # Consider different rooms first so that one room's many views cannot
    # exhaust the comparison budget by themselves.
    first = {}
    for ref in refs:
        first.setdefault(ref['profile'], ref)
    for ref in [*first.values(), *refs]:
        room, frame = ref['profile'], ref['frame']
        if room in flags or room in matches or frame in seen or not _uninterrupted(db, subject, view, ref):
            continue
        if (segments.frame_status(db, subject, frame, room) != 'confirmed'
                or place_evidence.withdrawn(db, subject, frame)):
            continue
        if len(seen) >= MAX_REFERENCES:
            if room not in checked_rooms:
                raise ValueError(UNCERTAIN)
            continue
        seen.add(frame)
        checked_rooms.add(room)
        if frame != view['frame'] and not strong_overlap(db, subject, frame, view['frame']):
            continue
        if (matches or home and ref['parent'] not in (None, home)
                or segments.frame_status(db, subject, view['frame'], room) == 'conflict'):
            raise ValueError(AMBIGUOUS)
        matches[room] = ref['input_id']
    return next(iter(matches.items()), None)


def archive_room(db, subject, visuals, home):
    """Redirect an entire proposed archive entry or defer it. Never move mixed evidence."""
    found = [match(db, subject, observation(db, subject, r['id']), home, retrospective=True) for r in visuals]
    rooms = {pair[0] for pair in found if pair}
    if not rooms:
        return None
    if len(rooms) != 1 or not all(found):
        raise ValueError(AMBIGUOUS)
    return rooms.pop()


def _uninterrupted(db, subject, view, ref):
    times = sorted((ref['captured'], view['captured']))
    scope = (subject, view['session'], *times)
    return not db.execute("""select 1 from field_place_segments
        where subject=? and session=? and started>? and started<=?
          and reason not in ('视角中断','现场自述')
        union all select 1 from field_place_visits v
        left join field_place_statements s on s.subject=v.subject and s.input_id=v.last_input
        where v.subject=? and v.session=? and v.confirmed_at>? and v.confirmed_at<=?
          and (v.boundary or v.conflict<>'' or s.other=1 and s.target not in (?,?))
        limit 1""", (*scope,*scope,ref['input_id'],view['input_id'])).fetchone()


def _independent(db, subject, view):
    row = db.execute('select meta from field_inputs where subject=? and id=?', (subject, view['input_id'])).fetchone()
    return row and independent_view(view['source'], view['frame'], json.loads(row[0]))


def prepare_growth(db, subject, ids):
    """Bounded visual work before the write lock. Growth is never a new seed."""
    for ident in ids:
        view = observation(db, subject, ident)
        if (not view or not view['original'] or segments.owner(db, subject, ident)['revision']
                or not _independent(db, subject, view)):
            continue
        try:
            pair = match(db, subject, view)
        except ValueError:
            continue
        if pair:
            room, origin = pair
            ref = observation(db, subject, origin)
            if _independent(db, subject, ref):
                return ident, origin, room, segments.owner(db, subject, origin)['revision']
    return None


def grow(db, subject, proof, *, recognized=''):
    if not proof:
        return
    ident, origin, room, version = proof
    src, dst = (segments.owner(db, subject, i) for i in (origin, ident))
    if (not src or not dst or recognized and recognized != src['room_anchor']
            or src['revision'] != version or src['room'] != room
            or src['held'] or src['tentative'] or dst['revision'] or dst['held']):
        return
    view, ref = (observation(db, subject, i) for i in (ident, origin))
    try:
        current = match(db, subject, view)
    except ValueError:
        return
    if (not _independent(db, subject, view) or not _independent(db, subject, ref)
            or not _uninterrupted(db, subject, view, ref)
            or segments.frame_status(db, subject, ref['frame'], room) != 'confirmed'
            or segments.frame_status(db, subject, view['frame'], room) != 'legacy'
            or current != (room, origin)):
        return
    segments.revise(db, subject, {ident: 0}, room, [origin, ident], segments.GROWTH)


def missing_anchors(db, subject):
    """Restore unavailable originals as source material only, never create an attribution."""
    rows = db.execute("""select o.frame,a.profile from field_place_assignments a
        join field_place_observations o on o.subject=a.subject and o.input_id=a.input_id
        join field_profiles p on p.subject=a.subject and p.id=a.profile
        where a.subject=? and a.tentative=0 and p.active=1 and p.kind='place' and p.category<>'住宅'
          and o.frame<>'' and a.revision=(select max(revision) from field_place_assignments
              where subject=a.subject and input_id=a.input_id)
          and not exists(select 1 from field_frames f where f.subject=a.subject and f.frame=o.frame)
        order by a.revision desc limit 12""", (subject,)).fetchall()
    if not rows:
        return []
    flags = place_view_audit.profile_flags(db, subject)
    return [frame for frame, room in rows if room not in flags and not place_evidence.withdrawn(db,subject,frame)
            and segments.frame_status(db,subject,frame,room)=='confirmed'][:4]
