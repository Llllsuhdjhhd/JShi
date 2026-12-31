"""Recover a revisited angle and verify a guided pan before the field writer runs.

Geometry can establish a return to a particular view. Only an identified
speaker's explicit tour and selected, independently corroborated originals
can establish which *different* directions belong to that room.
"""
from dataclasses import dataclass, field
import json
from math import dist

from . import place_dialogue, place_evidence, place_resolution as resolution
from . import place_segments as segments, place_view_audit as audit
from .place_read import independent_view


@dataclass
class Walk:
    target: int
    states: dict = field(default_factory=dict)
    additions: dict = field(default_factory=dict)
    existing: tuple = ()
    bridge: tuple = ()
    conflict: bool = False
    history: tuple = ()
    closure: int | None = None
    guided: bool = False


def _history(db, subject, view):
    """Confirmed originals only, including restored pixels not yet in retrieval."""
    flags = audit.profile_flags(db, subject)
    rooms = {}
    for ref in db.execute("""with ranked as (
            select o.*,a.profile,a.revision,i.meta,f.hash,
                   row_number() over (partition by a.profile order by a.revision desc) as position
            from field_place_assignments a
            join field_place_observations o on o.subject=a.subject and o.input_id=a.input_id
            join field_inputs i on i.subject=o.subject and i.id=o.input_id
            join field_profiles p on p.subject=a.subject and p.id=a.profile
            join field_frames f on f.subject=o.subject and f.frame=o.frame
            where a.subject=? and o.session<>? and o.captured<? and a.tentative=0
              and p.kind='place' and p.active=1 and p.category<>'住宅' and p.anchor not like 'home:%'
              and a.reason<>? and a.revision=(select max(revision) from field_place_assignments
                  where subject=o.subject and input_id=o.input_id)
            ) select * from ranked where position<=3 order by revision desc""",
            (subject,view['session'],view['captured'],segments.GROWTH)):
        room = ref['profile']
        if (room in rooms or room in flags or place_evidence.withdrawn(db, subject, ref['frame'])
                or not independent_view(ref['source'], ref['frame'], json.loads(ref['meta']))
                or segments.frame_status(db, subject, ref['frame'], room) != 'confirmed'):
            continue
        rooms[room] = ref
    return rooms


def _version(history):
    return tuple((room, r['input_id'], r['revision'], r['hash']) for room, r in history.items())


def _shortlist(db, subject, history, witnesses):
    """A cheap ranker orders comparisons only. No colour match can confirm a room."""
    if len(history) <= 12:
        return history

    def centered(row):
        cells = segments._samples(db, subject, row['frame'])
        if not cells:
            return ()
        mean = sum(cells)/len(cells)
        return tuple(x-mean for x in cells)

    recent = list(history)[:4]
    angles = [v for r in witnesses if (v := centered(r))]

    def score(room):
        grid = centered(history[room])
        return min((dist(grid, v) for v in angles if grid), default=float('inf'))

    # Reserve places for the most recently confirmed rooms even when the
    # lighting changed. The other slots may recall a much older room.
    remaining = sorted(list(history)[4:], key=score)
    return {room: history[room] for room in [*recent,*remaining[:8]]}


def _state(db, subject, row):
    state = place_dialogue._target_state(db, subject, row['input_id'])
    if not state or not state[2]:
        return None
    masks = audit.frame_boxes(db, subject, [row['frame']])[row['frame']]
    return (*state, row['frame'], frozenset(masks))


def _continuous(db, subject, view, start):
    # A spoken transition can be delivered after the camera already cut.
    # In that case it need not have created a separate segment of its own.
    args = (subject, view['session'], start, view['captured'])
    return not db.execute("""select 1 from field_place_segments
        where subject=? and session=? and started>? and started<=?
        and reason not in ('视角中断','现场自述')
        union all select 1 from field_place_visits v
        left join field_place_statements s on s.subject=v.subject and s.input_id=v.last_input
        where v.subject=? and v.session=? and v.confirmed_at>? and v.confirmed_at<=?
          and (s.other=1 or v.boundary or v.conflict<>'')
        union all select 1 from field_place_observations o join field_place_assignments a
          on a.revision=(select max(revision) from field_place_assignments
              where subject=o.subject and input_id=o.input_id)
        where o.subject=? and o.session=? and o.captured>? and o.captured<=?
          and a.tentative=0 limit 1""", (*args,*args,*args)).fetchone()


def _originals(db, subject, view, selected):
    seen = set()
    for r in db.execute("""select o.*,i.meta,f.hash from field_place_observations o
            join field_inputs i on i.id=o.input_id and i.subject=o.subject
            join field_frames f on f.frame=o.frame and f.subject=o.subject
            where o.subject=? and o.session=? and o.captured between ? and ?
              and o.capture=? and o.stream=? and o.original<>''
              and (o.source='慢看' or o.input_id in (select value from json_each(?)))
              and not exists(select 1 from field_place_assignments a
                  where a.subject=o.subject and a.input_id=o.input_id)
            order by o.captured desc, o.input_id=? desc, o.source='慢看' desc limit 48""",
            (subject,view['session'],view['captured']-resolution.HORIZON,view['captured'],
             view['capture'],view['stream'],json.dumps([*selected,view['input_id']]),view['input_id'])):
        if not _continuous(db, subject, view, r['captured']):
            break
        meta = json.loads(r['meta'])
        if (r['hash'] in seen or meta.get('recognized_unit')
                or not independent_view(r['source'],r['frame'],meta)
                or place_evidence.withdrawn(db,subject,r['frame'])
                or segments.frame_status(db,subject,r['frame'],-1) != 'legacy'):
            continue
        seen.add(r['hash'])
        yield r


def _extra_witness(db, subject, view, rows, ref, overlaps):
    """Use the pixels of a tentative observation, never the guess as proof.

    A recognizer can run before the conversation worker, leaving just one
    unassigned witness. A second shot must align directly with both the new
    angle and the same first-hand historical reference. Never relearn it.
    """
    seen = {r['hash'] for r in rows.values()} | {ref['hash']}
    for row in db.execute("""select o.*,i.meta,f.hash from field_place_observations o
            join field_inputs i on i.subject=o.subject and i.id=o.input_id
            join field_frames f on f.subject=o.subject and f.frame=o.frame
            join field_place_assignments a on a.revision=(select max(revision)
                from field_place_assignments where subject=o.subject and input_id=o.input_id)
            where o.subject=? and o.segment=? and o.source='慢看' and o.original<>''
              and o.capture=? and o.stream=? and o.captured between ? and ?
              and a.tentative=1 and a.reason='原图复认' and a.profile=?
            order by o.captured desc limit 6""",
            (subject, view['segment'], view['capture'], view['stream'], view['captured']-resolution.HORIZON,
             view['captured']-1.5, ref['profile'])):
        if (row['hash'] in seen or not independent_view(row['source'], row['frame'], json.loads(row['meta']))
                or segments.frame_status(db, subject, row['frame'], -1) != 'tentative'
                or not _continuous(db, subject, view, row['captured'])):
            continue
        if overlaps(row, ref) and overlaps(row, view):
            return row


def prepare(db, subject, view, selected):
    """Bound geometry to the statement, never run an all-pairs search or grow recursively."""
    target = view['input_id']
    rows = {r['input_id']:r for r in _originals(db, subject, view, selected or ())}
    if target not in rows or len(rows) < 2:
        return
    proof = Walk(target)
    pairs = {}

    def overlaps(a, b):
        key = tuple(sorted((a['frame'], b['frame'])))
        if key not in pairs:
            pairs[key] = resolution.strong_overlap(db, subject, *key)
        return pairs[key]

    def near(row, candidates):
        t = rows[row]['captured']
        return sorted((k for k in candidates if 0 < abs(rows[k]['captured'] - t) <= 12),
                      key=lambda k: abs(rows[k]['captured'] - t))[:6]

    slow = [k for k,r in rows.items() if r['source']=='慢看' and k!=target]
    # Sample different directions before spending CPU on near duplicates.
    angles = {}
    for k in slow:
        angles.setdefault(rows[k]['segment'], k)
    shortlist = list(dict.fromkeys([*angles.values(), *slow]))[:12]
    direct = sorted((k for k in shortlist if overlaps(view, rows[k])),
                    key=lambda k: rows[k]['captured'], reverse=True)
    if not direct:
        return
    proof.additions.update({k:() for k in direct[:3]})
    # A current close-up may only overlap the prior broad view. Require
    # *two* different originals to back a link from that view to an old room.
    # No inferred or grown ownership can serve as one of these witnesses.
    history = _history(db, subject, view)
    proof.history = _version(history)
    if history:
        witnesses = {target: ()}
        for link in dict.fromkeys([direct[0], direct[-1]]):
            witnesses[link] = ()
            for k in near(link, slow):
                if len(witnesses) < 6 and overlaps(rows[link],rows[k]):
                    witnesses.setdefault(k,(link,))
        candidates = _shortlist(db, subject, history, (rows[k] for k in witnesses))
        hits = {room: [k for k in witnesses if overlaps(rows[k],ref)]
                for room,ref in candidates.items()}
        hits = {room: keys for room,keys in hits.items() if keys}
        if len(hits) == 1:
            room, keys = next(iter(hits.items()))
            ref = history[room]
            extra = None
            if any(r['hash']==ref['hash'] for other,r in history.items() if other!=room):
                proof.conflict = True
            elif len(keys) == 1:
                extra = _extra_witness(db, subject, view, rows, ref, overlaps)
                if extra:
                    proof.bridge = (extra['input_id'],)
                    proof.states[extra['input_id']] = _state(db, subject, extra)
            if not proof.conflict and (len(keys) >= 2 or extra):
                proof.existing = (room,ref['input_id'])
                proof.states[ref['input_id']] = _state(db,subject,ref)
                proof.bridge += tuple(dict.fromkeys(k for i in keys for k in (*witnesses[i],i) if k!=target))
                proof.additions.update({i:(ref['input_id'],*witnesses[i]) for i in keys if i!=target})
        elif hits:
            proof.conflict = True
    # A confirmed round trip encloses the model-selected complementary
    # views. Each still needs another independent shot with common geometry.
    first = direct[-1]
    samples = sorted({r['captured'] for r in rows.values() if r['captured'] >= rows[first]['captured']})
    if any(b-a > 12 for a,b in zip(samples,samples[1:])):
        selected = ()  # No evidence for what happened while the camera stopped.
    elif first in proof.additions:
        proof.closure = first
        proof.guided = selected is not None
    for ident in selected or ():
        if (ident not in rows or ident in proof.additions
                or not rows[first]['captured'] < rows[ident]['captured'] < view['captured']):
            continue
        for other in near(ident, slow):
            if rows[other]['captured'] >= rows[first]['captured'] and overlaps(rows[ident],rows[other]):
                proof.additions[ident] = (first,other)
                break
    for ident in {target,*proof.additions,*proof.bridge,*(k for v in proof.additions.values() for k in v)}:
        if ident in rows:
            proof.states[ident] = _state(db, subject, rows[ident])
    return proof


def verify(db, subject, view, proof):
    """Recheck immutable pixels, occlusion masks, revisions and boundaries under the writer."""
    if not proof:
        return
    if proof.conflict or not view or proof.target!=view['input_id']:
        raise ValueError(resolution.AMBIGUOUS)
    if _version(_history(db,subject,view)) != proof.history:
        raise ValueError(resolution.UNCERTAIN)
    for ident, state in proof.states.items():
        row = resolution.observation(db, subject, ident)
        if (not row or not state or _state(db, subject, row)!=state
                or not resolution._independent(db,subject,row)):
            raise ValueError(resolution.UNCERTAIN)
        if proof.existing and ident == proof.existing[1]:
            continue
        status = segments.frame_status(db, subject, row['frame'], -1)
        if status == 'tentative' and ident in proof.bridge:
            owner = segments.owner(db, subject, ident)
            if (owner['held'] or not owner['tentative'] or owner['room'] != proof.existing[0]
                    or row['segment'] != view['segment']):
                raise ValueError(resolution.UNCERTAIN)
        elif status != 'legacy':
            raise ValueError(resolution.UNCERTAIN)
        if not _continuous(db, subject, view, row['captured']):
            raise ValueError(resolution.UNCERTAIN)


def learn(db, subject, proof, room, statement):
    """Learn only selected originals. The speaker's anchor remains the sole seed."""
    if not proof:
        return
    if proof.closure:
        from . import place_sweep
        place_sweep.queue(db,subject,proof.target,proof.closure,statement=statement,guided=proof.guided)
    for ident, support in proof.additions.items():
        segments.revise(db, subject, {ident:0}, room,
                        [proof.target,ident,statement,*support], segments.GROWTH)
