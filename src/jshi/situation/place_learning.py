"""Local, bounded collection around a confirmed room, independent of text settlement.

A job is a request to compare two originals, never an assignment. Only the
original anchor can start jobs. A tour can also supply two independent views
of a different direction, but pictures learned here cannot extend the tour.
"""
from dataclasses import dataclass
import json
from time import time

from . import place_evidence, place_gallery, place_overlap, place_resolution as resolution, place_segments as segments
from . import place_view_audit as audit
from .place_read import independent_view


LOOK_BACK = 12
INTRODUCTION_WINDOW = 24


@dataclass(frozen=True)
class View:
    ident: int
    frame: str
    digest: str
    segment: int
    revision: int
    boxes: frozenset
    room: int | None
    tentative: bool
    guess: str
    anchor: str


def initialize(db):
    from . import place_sweep
    place_sweep.initialize(db)
    db.execute("""create table if not exists field_place_learning(
        input_id integer primary key, subject text not null, origin integer not null,
        version integer not null, retry real not null default 0, attempts integer not null default 0)""")


def _enqueue(db, subject, pairs):
    db.executemany("""insert into field_place_learning(input_id,subject,origin,version)
        values(?,?,?,?) on conflict(input_id) do update set origin=excluded.origin,
        version=excluded.version,attempts=0,retry=0 where excluded.version>version""",
        ((ident,subject,origin,version) for ident,origin,version in pairs))


def queue_view(db, subject, ident):
    """A fresh observation need not survive the organizer's real-time coalescing."""
    view = resolution.observation(db, subject, ident)
    if not view or view['source'] != '慢看' or not view['original']:
        return
    refs = resolution._anchors(db, subject, view)
    for ref in refs:
        if (ref['frame'] != view['frame'] and _same_camera(view, ref)
                and resolution._uninterrupted(db, subject, view, ref)):
            _enqueue(db, subject, [(ident, ref['input_id'], ref['revision'])])
            break


def _same_camera(view, ref):
    return all(view[k] == ref[k] for k in ('session', 'capture', 'stream', 'marker'))


def queue_return(db, subject, ident):
    """Request a recheck only for an uncached model comparison to a first-hand reference."""
    pair = db.execute("""select o.input_id,a.revision from field_place_overlaps l
        join field_place_observations o on o.subject=l.subject and o.frame=l.reference
        join field_place_observations v on v.subject=l.subject and v.input_id=l.input_id
        join field_place_assignments a on a.revision=(select max(revision) from field_place_assignments
            where subject=o.subject and input_id=o.input_id)
        where l.subject=? and l.input_id=? and o.session<>v.session and o.captured<v.captured
          and a.profile=l.profile and a.reason<>? and a.tentative=0
        order by a.revision desc limit 1""", (subject, ident, segments.GROWTH)).fetchone()
    if pair:
        _enqueue(db, subject, [(ident, *pair)])


def queue_anchor(db, subject, ident):
    """The camera may have advanced by the time the speaker's statement is processed."""
    anchor = resolution.observation(db, subject, ident)
    assignment = segments._latest(db, subject, ident)
    if (not anchor or not assignment or assignment['tentative'] or assignment['reason']==segments.GROWTH
            or not segments.owner(db, subject, ident)['room']):
        return
    rows = db.execute("""select o.input_id from field_place_observations o
        where o.subject=? and o.session=? and o.capture=? and o.stream=? and o.source='慢看'
          and o.original<>'' and o.captured between ? and ? and o.frame<>?
          and not exists(select 1 from field_place_assignments a where a.revision=(
            select max(revision) from field_place_assignments where subject=o.subject and input_id=o.input_id)
            and a.tentative=0)
        order by abs(o.captured-?),o.input_id limit 24""",
        (subject,anchor['session'],anchor['capture'],anchor['stream'],anchor['captured']-INTRODUCTION_WINDOW,
         anchor['captured']+resolution.HORIZON,anchor['frame'],anchor['captured'])).fetchall()
    _enqueue(db, subject, [(r[0],ident,assignment['revision']) for r in rows])


def pending(db):
    row = db.execute("""select * from field_place_learning where retry<=?
        order by input_id limit 1""", (time(),)).fetchone()
    if row:
        return row['subject'], dict(row)
    sweep = db.execute("""select * from field_place_sweeps where retry<=?
        order by version,input_id limit 1""", (time(),)).fetchone()
    return (sweep['subject'], dict(sweep)) if sweep else None


def failed(db, job, now, *, busy=False):
    # Keep raw observations. A corrupt original must not block other subjects.
    args = (job['input_id'], job['version'])
    table = 'field_place_sweeps' if 'guided' in job else 'field_place_learning'
    if busy:
        # No inference took place. Defer this version without spending a bad-input retry.
        db.execute(f'update {table} set retry=? where input_id=? and version=?', (now+10,*args))
    elif job['attempts'] >= 2:
        db.execute(f'delete from {table} where input_id=? and version=?', args)
    else:
        db.execute(f"""update {table} set attempts=attempts+1,retry=?
            where input_id=? and version=?""", (now+10,*args))


def _state(db, subject, row, room):
    """Freeze the image, attribution and occlusions, including those on other passes."""
    if not row or not row['original'] or not row['frame']:
        return
    ident, frame = row['input_id'], row['frame']
    raw = db.execute("""select f.hash,i.meta from field_inputs i join field_frames f
        on f.subject=i.subject and f.frame=? join field_pixels p on p.hash=f.hash
        where i.subject=? and i.id=?""", (frame,subject,ident)).fetchone()
    if not raw or place_evidence.withdrawn(db, subject, frame):
        return
    meta = json.loads(raw[1])
    if not independent_view(row['source'], frame, meta):
        return
    owner = segments.owner(db, subject, ident)
    if (owner['held'] or owner['room'] not in (None,room) or owner['home'] and not owner['room']
            or segments.frame_status(db, subject, frame, room)=='conflict'):
        return
    boxes = audit.frame_boxes(db, subject, [frame])[frame] | audit.track_boxes(meta)
    return View(ident, frame, raw[0], row['segment'], owner['revision'], frozenset(boxes),
                owner['room'], owner['tentative'], meta.get('recognized_unit') or '', owner['room_anchor'])


def _scope(db, subject, job):
    anchor = resolution.observation(db, subject, job['origin'])
    view = resolution.observation(db, subject, job['input_id'])
    if not view or not anchor or view['source'] != '慢看':
        return
    revisit = view['session'] != anchor['session']
    if not revisit and (not _same_camera(view, anchor)
                        or not -INTRODUCTION_WINDOW <= view['captured']-anchor['captured'] <= resolution.HORIZON
                        or not resolution._uninterrupted(db,subject,view,anchor)):
        return
    ref = segments._latest(db,subject,job['origin'])
    if (not ref or not ref['profile'] or ref['tentative'] or ref['reason']==segments.GROWTH
            or ref['revision']!=job['version']):
        return
    room = ref['profile']
    if room in audit.profile_flags(db,subject):
        return
    origin = _state(db,subject,anchor,room)
    other = _state(db,subject,view,room)
    if (not origin or not other or origin.room != room or (other.revision and not other.tentative)
            or other.digest == origin.digest or (other.guess and other.guess != origin.anchor)):
        return
    # If another room is plausible, leave the decision to an explicit comparison.
    refs = resolution._anchors(db,subject,view,retrospective=True)
    if any(r['profile']!=room and resolution._uninterrupted(db,subject,view,r) for r in refs):
        return
    if revisit:
        second = _return_witness(db, subject, origin, other, view)
        if not second:
            return
        return origin, other, second
    before = anchor['captured'] - view['captured']
    if before > LOOK_BACK or (before > 0 and db.execute(
            'select 1 from field_place_statements where subject=? and target=? and other=1',
            (subject, job['origin'])).fetchone()):
        # Arrival can precede "we're here". Two independent earlier views
        # must each match the confirmed endpoint as well as each other.
        witnesses = []
        for row in db.execute("""select * from field_place_observations where subject=? and session=?
                and source='慢看' and segment=? and captured between ? and ? and captured<>?
                order by captured desc limit 4""",
                (subject,view['session'],view['segment'],max(view['captured']-LOOK_BACK,
                 anchor['captured']-INTRODUCTION_WINDOW),min(anchor['captured'],view['captured']+LOOK_BACK),
                 view['captured'])):
            if not _same_camera(row,anchor) or not resolution._uninterrupted(db,subject,row,anchor):
                continue
            state = _state(db, subject, row, room)
            if (state and not state.revision and not state.guess
                    and state.digest not in (origin.digest, other.digest)):
                witnesses.append(state)
        if witnesses:
            return origin, other, tuple(witnesses)
        return
    return origin, other, None


def _return_witness(db, subject, origin, other, view):
    # Recognizing a familiar room is another opportunity, even without a
    # spoken introduction. Verify the exact reference, masks and a second
    # independent camera sample. No cached or intermediate match can do this.
    if not other.tentative or other.guess != origin.anchor:
        return
    hit = db.execute("""select * from field_place_overlaps where subject=? and input_id=?
        and frame=? and segment=? and digest=? and masks=? and profile=? and reference=?
        and original_hash=? and original_masks=?""",
        (subject, other.ident, other.frame, other.segment, other.digest, place_overlap._masks(other.boxes),
         origin.room, origin.frame, origin.digest, place_overlap._masks(origin.boxes))).fetchone()
    if not hit or not any(r['frame'] == origin.frame and not r['reasons']
                          for r in audit.references(db, subject, profile=origin.room)):
        return
    previous = db.execute("""select * from field_place_observations where subject=? and segment=?
        and source='慢看' and captured>=? and captured<? order by captured desc,input_id desc limit 1""",
        (subject, other.segment, view['captured']-LOOK_BACK, view['captured'])).fetchone()
    if previous and _same_camera(view, previous) and resolution._uninterrupted(db,subject,view,previous):
        state = _state(db, subject, previous, origin.room)
        if (state and state.digest not in (other.digest, origin.digest)
                and state.guess in ('', origin.anchor) and (not state.revision or state.tentative)):
            return state


def _tour(db, subject, origin, other):
    """Only angles verified as part of the *original statement* and their raw witnesses."""
    anchor = resolution.observation(db,subject,origin.ident)
    view = resolution.observation(db,subject,other.ident)
    if view['captured'] <= anchor['captured']:
        return {}
    room = origin.room
    rows = db.execute("""select o.*,a.basis from field_place_observations o
        join field_place_assignments a on a.revision=(select max(revision) from field_place_assignments
            where subject=o.subject and input_id=o.input_id)
        join field_place_statements s on s.subject=o.subject and s.target=?
            and s.input_id=json_extract(a.basis,'$[2]')
        join field_place_visits v on v.subject=s.subject and v.last_input=s.input_id
            and v.room=a.profile and v.conflict='' and v.boundary=0
        where o.subject=? and o.session=? and o.capture=? and o.stream=? and o.captured between ? and ?
          and a.profile=? and a.reason=? and a.tentative=0 and json_extract(a.basis,'$[0]')=s.target
        order by o.captured desc limit 8""",
        (origin.ident,subject,anchor['session'],anchor['capture'],anchor['stream'],
         anchor['captured']-resolution.HORIZON,anchor['captured'],room,segments.GROWTH))
    angles = {}
    for row in rows:
        if not resolution._uninterrupted(db,subject,view,row):
            continue
        state = _state(db,subject,row,room)
        if not state or state.digest in (origin.digest,other.digest):
            continue
        angles[state.ident] = (state, None)
        # A complementary angle was admitted only with a second original.
        # That picture can corroborate this exact view, never a different link.
        basis = json.loads(row['basis'])
        if len(basis)!=5:
            continue
        witness = resolution.observation(db,subject,basis[-1])
        if (not witness or witness['segment']!=row['segment']
                or any(witness[k]!=row[k] for k in ('session','stream','capture'))
                or abs(witness['captured']-row['captured'])>12):
            continue
        second = _state(db,subject,witness,room)
        if (second and (not second.room or second.tentative) and second.guess in ('', origin.anchor)
                and second.digest not in (state.digest, origin.digest, other.digest)):
            angles[second.ident] = (second, state.ident)
    return angles


def _adds_angle(db, subject, scope):
    origin, view, _ = scope
    current = [v for v in audit.references(db, subject, profile=origin.room)
               if v['profile'] == origin.room and not v['reasons']]
    return place_gallery.adds_background(db, subject, view.frame, view.boxes, current)


def _compare(db, subject, scope):
    origin, view, second = scope
    direct = resolution.strong_overlap(db, subject, origin.frame, view.frame)
    if isinstance(second,tuple):
        if direct:
            for witness in second:
                if (resolution.strong_overlap(db,subject,origin.frame,witness.frame)
                        and resolution.strong_overlap(db,subject,view.frame,witness.frame)):
                    return (witness,)
        return
    if second:
        if direct and resolution.strong_overlap(db, subject, origin.frame, second.frame):
            return (second,)
        return
    if direct:
        return ()
    angles = _tour(db,subject,origin,view)
    matched = {}
    for state, required in angles.values():
        if required and required not in matched:
            continue
        if not resolution.strong_overlap(db,subject,state.frame,view.frame):
            continue
        for ident, other in matched.items():
            if other.digest != state.digest and (not required or ident == required):
                return other, state
        if not required:
            matched[state.ident] = state


def _bridge(db, subject, scope, *, expected=None):
    """One short forward pan. Require two overlapping steps across a distinct middle view."""
    origin, view, second = scope
    if second or view.revision or view.guess:
        return
    a, b = (resolution.observation(db, subject, v.ident) for v in (origin, view))
    if not _same_camera(a,b) or not 0 < b['captured']-a['captured'] <= LOOK_BACK:
        return
    has_statement = db.execute("""select 1 from field_place_statements s join field_place_visits v
            on v.subject=s.subject and v.last_input=s.input_id
            where s.subject=? and s.target=? and v.room=? and v.boundary=0 and v.conflict=''""",
            (subject, origin.ident, origin.room)).fetchone()
    if not has_statement:
        # Also allow a confirmed non-tentative archive anchor (depth=1 only, never GROWTH or tentative)
        # when no later boundary or conflict invalidated the visit before `b`.
        latest_ref = segments._latest(db, subject, origin.ident)
        if (not latest_ref or latest_ref['profile'] != origin.room or latest_ref['tentative']
                or latest_ref['reason'] != '原件确认'):
            return
        if db.execute("""select 1 from field_place_visits where subject=? and session=?
                and confirmed_at>? and confirmed_at<=? and (boundary=1 or conflict<>'') limit 1""",
                (subject, a['session'], a['captured'], b['captured'])).fetchone():
            return
    rows = db.execute("""select o.* from field_place_observations o
        join field_inputs i on i.subject=o.subject and i.id=o.input_id
        where o.subject=? and o.session=? and o.captured>? and o.captured<?
          and (o.source='慢看' or (o.source='快看' and json_extract(i.meta,'$.independent_view')=1))
        order by o.captured,o.input_id limit 7""",
        (subject,a['session'],a['captured'],b['captured'])).fetchall()
    if not rows or len(rows)>6:
        return
    candidates = []
    for row in rows:
        mid = _state(db, subject, row, origin.room)
        # A quick observation may omit the slow observer's place marker.
        same_camera = (_same_camera(a, row) or
                       (row['source'] == '快看' and not row['marker'] and a['capture']
                        and row['capture'] == a['capture'] and row['stream'] == a['stream']))
        if (not mid or not same_camera or mid.guess not in ('',origin.anchor)
                or not resolution._uninterrupted(db,subject,b,row)):
            return
        if mid.digest not in (origin.digest,view.digest):
            candidates.append(mid)
    # The immutable states include pixel hashes, occlusions and attribution revisions.
    # Do not repeat geometric matching under the write lock.
    if expected is not None:
        return expected if expected in candidates else None
    if not candidates or not place_gallery.inspectable(db, subject, view.frame):
        return
    for mid in candidates:
        if (resolution.strong_overlap(db,subject,origin.frame,mid.frame)
                and resolution.strong_overlap(db,subject,mid.frame,view.frame)):
            return mid


def process(store, subject, job, *, ask=None):
    """Match without a writer. Recheck provenance and only retain an admitted new angle."""
    if 'guided' in job:
        from . import place_sweep
        return place_sweep.process(store, subject, job, ask)
    with store._transaction() as db:
        scope = _scope(db,subject,job)
        fresh = scope and _adds_angle(db, subject, scope)
        links = _compare(db, subject, scope) if fresh else None
        bridge = _bridge(db, subject, scope) if fresh and links is None and ask else None
        if bridge:
            from . import place_sweep
            images = place_sweep.pan_images(db,subject,scope[0],bridge,scope[1])
    if bridge and place_sweep.check_pan(ask,images):
        links = (bridge,)
    with store._transaction(write=True) as db:
        claimed = db.execute('delete from field_place_learning where input_id=? and subject=? and version=?',
                             (job['input_id'],subject,job['version']))
        if not claimed.rowcount or links is None or _scope(db,subject,job)!=scope:
            return
        origin, view, second = scope
        if bridge:
            if _bridge(db, subject, scope, expected=bridge) != bridge:
                return
        elif links and not second:
            angles = _tour(db,subject,origin,view)
            if any(state.ident not in angles or angles[state.ident][0] != state for state in links):
                return
        room = origin.room
        db.execute('savepoint add_angle')
        try:
            segments.revise(db,subject,{view.ident:view.revision},room,
                            [origin.ident,view.ident,*(state.ident for state in links)],segments.GROWTH)
            if not db.execute("""select 1 from field_place_views where subject=? and profile=?
                    and frame=?""", (subject,room,view.frame)).fetchone():
                db.execute('rollback to add_angle')
                return
        finally:
            db.execute('release add_angle')
        if not links:
            from . import place_sweep
            place_sweep.queue(db,subject,origin.ident,view.ident)
        return view.ident
