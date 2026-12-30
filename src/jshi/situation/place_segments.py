"""Capture-time continuity, immutable observations and revisable place attribution.

A segment is an index into evidence, never a room key. Only explicitly selected
observations change owners. All writes share the caller's journal transaction.
"""
import json
import re
from collections import OrderedDict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from statistics import correlation, fmean, median, pstdev
from threading import Lock
from time import time


GROWTH = '多视角原图核对'


def initialize(db):
    from . import place_learning
    place_learning.initialize(db)
    db.execute("""create table if not exists field_place_segments(
        id integer primary key, subject text not null, session text not null,
        started real not null, first_input integer not null, reason text not null,
        unique(subject,first_input))""")
    db.execute("""create index if not exists place_segment_time on
        field_place_segments(subject,session,started,id)""")
    db.execute("""create table if not exists field_place_observations(
        input_id integer primary key, subject text not null, session text not null,
        segment integer not null, captured real not null, frame text not null,
        capture text not null, marker integer not null, source text not null, original text not null,
        stream text not null)""")
    db.execute("""create index if not exists place_session_time on
        field_place_observations(subject,session,captured)""")
    db.execute("""create index if not exists place_segment_observations on
        field_place_observations(subject,segment,captured,input_id)""")
    db.execute("""create index if not exists place_frame_observations on
        field_place_observations(subject,frame)""")
    db.execute("""create index if not exists place_slow_observations on
        field_place_observations(subject,segment,captured,input_id) where source='慢看'""")
    db.execute("""create table if not exists field_place_assignments(
        revision integer primary key, subject text not null, input_id integer not null,
        profile integer, previous integer, basis text not null, reason text not null, created real not null,
        tentative integer not null default 0)""")
    if 'tentative' not in {r[1] for r in db.execute('pragma table_info(field_place_assignments)')}:
        db.execute("alter table field_place_assignments add column tentative integer not null default 0")
        db.execute("update field_place_assignments set tentative=1 where reason='原图复认'")
    db.execute("""create index if not exists place_assignment_versions on
        field_place_assignments(subject,input_id,revision)""")
    db.execute("""create table if not exists field_place_growth_restores(
        revision integer primary key, restored_from integer not null, reason text not null)""")
    db.execute("""create table if not exists field_place_proposals(
        subject text not null, evidence integer not null, versions text, result text,
        attempts integer not null default 0, retry real not null default 0,
        primary key(subject,evidence))""")
    db.execute("""create table if not exists field_place_answers(
        question integer primary key, segment integer not null, target integer not null, reply integer unique,
        subject text not null, session text not null, played real not null, words text not null)""")


def active(db, subject, session, at):
    return db.execute("""select * from field_place_segments where subject=? and session=? and started<=?
        order by started desc,id desc limit 1""", (subject, session, at)).fetchone()


_PLACE_OWNER = re.compile(r'(?:当前|所在|所处|眼前|本次|本)?(?:场所|地点|房间|环境|空间|场景)(?:身份|名称|核对|识别)?')
_PLACE_QUESTION = re.compile(
    r'(?:当前|现在|此刻|这里|此处|我们)(?:所?在|所处)?的?(?:具体)?(?:地点|位置|场所|房间|环境)(?:是|叫)(?:什么|哪里|哪儿|哪一间)'
    r'|(?:房间|屋子|住所|空间|场所|区域|地点|环境)(?:的)?(?:归属|用途|所属|属于谁|是谁的|是哪一|叫什么)|'
    r'(?:这(?:里|儿|个地方|个房间|间房间?)?|此处|眼前|当前|我们|^)(?:现在|究竟|到底|具体|还是|是|在|到了|属于){0,3}'
    r'(?:什么(?:地方|地点|场所|房间|空间|区域|环境)|哪(?:一?个(?:地方|地点|场所|房间|空间|区域)|一?间(?:房间|房)?|里|儿)|谁(?:的)?家)'
    r'(?:呢|啊|吗)?(?:[？?，。！,：]|$)'
    r'|(?:这(?:里|儿|个地方|个房间|间房间?)|此处)(?:(?:的?(?:具体)?名称是|叫(?:作|做)?)(?:什么|啥)|怎么称呼)'
)


def is_place_question(owner, text, details=None):
    """Questions about this place expire, unlike questions about people in it."""
    if isinstance(details, str):
        details = json.loads(details or '{}')
    return bool((details or {}).get('空间核对') is not None or _PLACE_OWNER.fullmatch(owner or '')
                or _PLACE_QUESTION.search(text or ''))


def anonymous_scene_item(kind, owner):
    # A request-local quotation code is not a real-world subject.
    return kind in ('疑问', '经过') and (not owner or bool(re.fullmatch(r'E[0-9]+(?:[.][0-9]+)?', owner)))


def local_scene_facts(db, subject, session, ids):
    # A view may be written as an event or an open question. Require positive
    # provenance in the location column and no support from people or speech.
    if not ids:
        return set()
    from .field import PLACE
    return {r[0] for r in db.execute("""select f.id from field_facts f
            join json_each(f.sources) s join field_inputs i on i.id=s.value and i.subject=f.subject
            where f.subject=? and f.session=? and f.kind in ('疑问','经过')
              and f.id in (select value from json_each(?))
            group by f.id having min(i.part=? and i.source in ('快看','慢看','固定场景'))=1""",
            (subject, session, json.dumps(ids), PLACE))}


def start(db, subject, session, at, ident, reason):
    previous = active(db, subject, session, at)
    sid = db.execute("""insert into field_place_segments(subject,session,started,first_input,reason)
        values(?,?,?,?,?)""", (subject, session, at, ident, reason)).lastrowid
    if previous:
        # A late slow pass may supply the first reliable boundary for a frame
        # whose quick pass and immediate successors have already been recorded.
        # Re-index only the tail of this segment. Never change a frame's owner.
        moved = db.execute("""update field_place_observations set segment=? where subject=?
            and session=? and segment=? and captured>=?""", (sid, subject, session, previous['id'], at))
        if moved.rowcount:
            db.execute("""update field_place_answers set segment=? where subject=? and session=?
                and segment=? and target in (select input_id from field_place_observations
                    where subject=? and segment=?)""", (sid, subject, session, previous['id'], subject, sid))
            db.execute("""update field_place_statements set segment=? where subject=? and segment=?
                and target in (select input_id from field_place_observations
                    where subject=? and segment=?)""", (sid, subject, previous['id'], subject, sid))
    if reason not in ('首次观察', '现场自述'):
        # A refresh advances captured without removing the old card's text.
        # Check its evidence as well as its clock, including on a late cut.
        candidates = db.execute("""select id,kind,owner,text,details from field_facts
            where subject=? and session=? and active=1
            and kind in ('所在与所见','布局与地标','物品与状况','地点识别','疑问','经过')
            and (captured<? or exists (
                select 1 from json_each(field_facts.sources) e join field_inputs i on i.id=e.value
                where i.subject=field_facts.subject and i.session=field_facts.session and i.captured<?))""",
                   (subject, session, at, at)).fetchall()
        local = local_scene_facts(db, subject, session, [
            r['id'] for r in candidates if anonymous_scene_item(r['kind'], r['owner'])])
        stale = [(r['id'],) for r in candidates if r['kind'] not in ('疑问', '经过') or r['id'] in local
                 or r['kind'] == '疑问' and is_place_question(r['owner'], r['text'], r['details'])]
        db.executemany('update field_facts set active=0 where id=?', stale)
    return sid


def last_view(db, subject, segment, at):
    return db.execute("""select * from field_place_observations where subject=? and segment=?
        and captured<=? order by captured desc,input_id desc limit 1""", (subject, segment, at)).fetchone()


def fixed_seen(text, meta):
    """Legacy reviews either contain plain sight or a comparison followed by the sight."""
    if '原描述' in meta:
        return meta['原描述'] or ''
    if '画面看到：' in text:
        return text.rsplit('画面看到：', 1)[1]
    return '' if '复核依据' in text or '所在房间已确认' in text else text


# Only the coarse luminance samples are cached, never the source images. The
# content digest already belongs to field_frames. No cross-frame identity or
# image-to-room lookup is inferred from a similar view.
_thumbs = OrderedDict()
_thumb_lock = Lock()


def _thumbnail(digest, data):
    with _thumb_lock:
        if digest in _thumbs:
            return _thumbs[digest]
    from PIL import Image
    try:
        with Image.open(BytesIO(data)) as image:
            image.draft('L', (16, 12))
            samples = image.convert('L').resize((16, 12)).tobytes()
    except (OSError, ValueError, Image.DecompressionBombError):
        samples = b''
    with _thumb_lock:
        _thumbs[digest] = samples
        if len(_thumbs) > 64:
            _thumbs.popitem(last=False)
    return samples


def _alert(meta):
    return (meta.get('trigger') == '突然换场'
            or (meta.get('look') or {}).get('judgment') == '突然换场'
            and meta.get('trigger') != '紧急切换')


def prepare_view(source, meta, data):
    """Precompute outside the journal write transaction for the inputs we compare."""
    if not data or not (source == '慢看' or _alert(meta) or meta.get('scene_relation') in ('new', 'changed')):
        return
    _thumbnail(sha256(data).hexdigest(), data)


def _samples(db, subject, frame):
    row = db.execute('select hash from field_frames where subject=? and frame=?', (subject, frame)).fetchone()
    if not row:
        return b''
    with _thumb_lock:
        if row[0] in _thumbs:
            return _thumbs[row[0]]
    data = db.execute('select data from field_pixels where hash=?', (row[0],)).fetchone()
    return _thumbnail(row[0], data[0]) if data else b''


def _view_change(before, after):
    """True: discontinuous view. False: stable background. None: inconclusive.

    Exclude the centre, offset exposure changes and bound each cell's influence.
    A stable side can disprove a camera cut when a person crosses the other side.
    Neither different pixels nor a look alert demonstrates entering a new room.
    """
    if not before or not after:
        return None

    def measure(indices):
        a, b = ([sample[i] for i in indices] for sample in (before, after))
        delta = [x-y for x, y in zip(a, b)]
        offset = median(delta)
        residual = fmean(min(64, abs(v-offset)) for v in delta)
        similarity = correlation(a, b) if min(pstdev(a), pstdev(b)) >= 10 else None
        return residual, similarity

    change, agreement = measure([i for i in range(192) if i % 16 < 4 or i % 16 >= 12 or i < 48 or i >= 144])
    if agreement is None:
        return None
    if agreement >= .8:
        return False
    sides = [measure([i for i in range(192) if i % 16 in strip]) for strip in (range(5), range(11, 16))]
    if any(diff < 12 and corr is not None and corr >= .85 for diff, corr in sides):
        return False
    if change >= 32 and agreement < .45 and all(diff >= 24 for diff, _ in sides):
        return True
    return None


PAN_GAP = 4.0
_PATCH = tuple(y * 16 + x for y in range(3) for x in range(4))


@lru_cache(maxsize=64)
def shifted_overlap(before, after):
    """Veto a pixel jump only for one clear offset across all four corners.

    On the 16x12 grid retain at least three quarters of each dimension.
    Use a common brightness offset and distributed texture, never a single
    matching edge or a periodic pattern. Reuse this test in the slow observer.
    """
    if not before or not after:
        return False
    found = False
    for dx in range(-4, 5):
        for dy in range(-3, 4):
            if dx == dy == 0:
                continue
            corners = [x + y * 16 for x in (max(0, -dx), min(0, -dx) + 12)
                       for y in (max(0, -dy), min(0, -dy) + 9)]
            offset = dx + 16 * dy
            left = [before[c + k] for c in corners for k in _PATCH]
            right = [after[c + k + offset] for c in corners for k in _PATCH]
            delta = [a-b for a,b in zip(left, right)]
            exposure = fmean(delta)
            errors = [abs(d-exposure) for d in delta]
            if abs(exposure) > 40 or fmean(errors) > 12:
                continue
            if any(fmean(errors[i:i+12]) > 16 or min(pstdev(v[i:i+12]) for v in (left,right)) < 12
                   for i in range(0, 48, 12)):
                continue
            if correlation(left, right) < .9:
                continue
            if found:
                return False
            found = True
    return found


def _linked_pan(db, subject, reference, at, frame, capture, stream, before, after):
    if (not stream or stream != reference['stream'] or not capture or capture != reference['capture']
            or not 0 < at - reference['captured'] <= PAN_GAP or not shifted_overlap(before, after)):
        return False
    # Do not accumulate small shifts into an unlimited tour. Require
    # direct overlap with the segment's first slow view as well.
    from .place_evidence import withdrawn
    first = db.execute("""select frame,input_id,stream,capture from field_place_observations
        where subject=? and segment=? and source='慢看' order by captured,input_id limit 1""",
        (subject, reference['segment'])).fetchone()
    if (not first or first['stream'] != stream or first['capture'] != capture
            or withdrawn(db, subject, frame)
            or any(owner(db, subject, ident)['held'] for ident in {first['input_id'], reference['input_id']})):
        return False
    if first['frame'] == reference['frame']:
        return True
    anchor = _samples(db, subject, first['frame'])
    return anchor == after or shifted_overlap(anchor, after)


def _boundary(db, subject, segment, at, source, frame, meta, capture, stream, marker):
    if not segment:
        return '首次观察'
    # Compare against the preceding *frame*, not the preceding notification.
    # A quick pass may lack stream/marker information available to the slow pass.
    args = (subject, segment['id'], at, frame)
    previous = db.execute("""select * from field_place_observations where subject=? and segment=?
        and captured<=? and frame<>? order by captured desc,input_id desc limit 1""", args).fetchone()
    if not previous:
        return ''
    slow = db.execute("""select * from field_place_observations where subject=? and segment=?
        and captured<=? and frame<>? and source='慢看' order by captured desc,input_id desc limit 1""", args).fetchone()
    reference = slow or previous
    old_capture = previous['capture'] or reference['capture']
    old_stream = previous['stream'] or reference['stream']
    old_marker = previous['marker'] or reference['marker']
    if (capture and old_capture and capture != old_capture) or (stream and old_stream and stream != old_stream):
        return '采集重启'
    if meta.get('place_relation') == 'changed':
        return '换场'
    if marker and old_marker and marker != old_marker:
        return '观察中断'
    if meta.get('place_relation') == 'same':
        return ''
    alert = _alert(meta) or meta.get('scene_relation') in ('new', 'changed')
    if source == '慢看' or alert:
        before, after = _samples(db, subject, reference['frame']), _samples(db, subject, frame)
        change = _view_change(before, after)
        if (change and not alert and source == '慢看' and slow and not meta.get('urgent')
                and meta.get('trigger') != '紧急切换' and not meta.get('visual_correction')
                and _linked_pan(db, subject, slow, at, frame, capture, stream, before, after)):
            return ''
        if change or (alert and change is None):
            return '视角中断'
    return ''


def observe(db, subject, session, ident, at, source, frame, text, meta):
    look = meta.get('look') or {}
    marker = look.get('place_start') or 0
    capture = str(meta.get('capture_id') or '')
    stream = str(meta.get('field_stream') or '')
    segment = active(db, subject, session, at)
    previous = segment and last_view(db, subject, segment['id'], at)
    cut = _boundary(db, subject, segment, at, source, frame, meta, capture, stream, marker)
    sid = start(db, subject, session, at, ident, cut) if cut else segment['id']
    if (not cut and previous and previous['frame'] == frame and segment['started'] == at
            and segment['reason'] == '视角中断' and meta.get('place_relation') == 'changed'):
        db.execute("update field_place_segments set reason='换场' where id=?", (sid,))
    # A correction that cites an older image is not an observation of that
    # image's contents at the time of the correction.
    original = (fixed_seen(text, meta) if source == '固定场景'
                else meta.get('原描述') or ('' if meta.get('visual_correction') else text))
    db.execute("insert into field_place_observations values(?,?,?,?,?,?,?,?,?,?,?)",
               (ident, subject, session, sid, at, frame, capture, marker, source, original, stream))
    from . import field_live
    field_live.note_space_observation(
        db, subject, session, sid, cut, at, source, frame, original, meta, input_id=ident
    )
    from .place_evidence import on_observation
    on_observation(db, subject, ident)
    if source == '慢看' and original and meta.get('independent_view'):
        from . import place_learning
        place_learning.queue_view(db, subject, ident)
    return cut


def views(db, subject, session, at):
    from .place_evidence import withdrawn
    from .place_read import independent_view
    result = {'current_view': [], 'earlier_views': []}
    segment = active(db, subject, session, at)
    if not segment:
        return result
    frames = {}
    held = set()
    for r in db.execute("""select o.input_id,o.frame,o.captured,o.original,o.source,i.meta
            from field_place_observations o join field_inputs i on i.id=o.input_id and i.subject=o.subject
            where o.subject=? and o.segment=? and o.captured<=? order by o.captured desc,
            case o.source when '慢看' then 0 when '快看' then 1 else 2 end,o.input_id desc limit 12""",
            (subject, segment['id'], at)):
        frame = r['frame']
        if frame not in frames and len(frames) >= 4:
            break
        assignment = _latest(db, subject, r['input_id'])
        if assignment and assignment['profile'] is None and not _released(assignment):
            held.add(frame)
        independent = independent_view(r['source'], frame, json.loads(r['meta']))
        candidate = dict(frame=frame, captured=r['captured'], text=r['original'], source=r['source'],
                         input_id=r['input_id'], independent=independent)
        prior = frames.get(frame)
        if not prior or (bool(candidate['text']), independent) > (bool(prior['text']), prior['independent']):
            frames[frame] = candidate
    # A blank/withdrawn latest image must never promote an older image to "now".
    for index, row in enumerate(frames.values()):
        if row['frame'] not in held and not withdrawn(db, subject, row['frame']):
            result['earlier_views' if index else 'current_view'].append(row)
    return result


def _latest(db, subject, ident):
    return db.execute("""select * from field_place_assignments where subject=? and input_id=?
        order by revision desc limit 1""", (subject, ident)).fetchone()


def _released(assignment):
    # A retracted model guess leaves the original open for a new judgement.
    # A deliberate suspension (revise to None) still blocks use of the image.
    return assignment['profile'] is None and assignment['reason'] == '暂认失效' and _tentative(assignment)


def _tentative(assignment):
    # Read-only audits can encounter a snapshot from before the migration.
    return bool(assignment['tentative'] if 'tentative' in assignment.keys() else assignment['reason'] == '原图复认')


def _supported(db, subject, assignment, *, check_links=True):
    """An automatically linked angle must not survive a correction of its sole anchor."""
    if assignment['reason'] != GROWTH:
        return True
    from .place_evidence import withdrawn
    basis = json.loads(assignment['basis'])
    origin = basis[0]
    ref = db.execute("""select o.frame,a.*
        from field_place_observations o join field_place_assignments a
          on a.input_id=o.input_id and a.subject=o.subject
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        join field_pixels p on p.hash=f.hash
        where o.subject=? and o.input_id=? order by a.revision desc limit 1""", (subject,origin)).fetchone()
    if (not ref or ref['revision'] >= assignment['revision'] or ref['profile'] != assignment['profile']
            or _tentative(ref) or ref['reason'] == GROWTH or withdrawn(db,subject,ref['frame'])):
        return False
    # A delayed slow pass or a later correction may establish that a visit
    # ended before this view was captured. Recheck by capture time on reads.
    from . import place_resolution
    first = place_resolution.observation(db, subject, origin)
    last = place_resolution.observation(db, subject, assignment['input_id'])
    if (not last or (first['session'] == last['session']
                     and not place_resolution._uninterrupted(db, subject, last, first))):
        return False
    # Returning to the starting angle does not make every picture in
    # between a permanent reference. Its supporting views must still exist.
    if len(basis) > 2:
        # Start with the complete proof. A missing observation must invalidate
        # the learned view instead of disappearing from an inner join.
        for support in db.execute("""select o.frame,p.hash,i.source,a.*
                from json_each(?) ref
                left join field_place_observations o on o.subject=? and o.input_id=ref.value
                left join field_inputs i on i.subject=? and i.id=ref.value
                left join field_frames f on f.subject=o.subject and f.frame=o.frame
                left join field_pixels p on p.hash=f.hash
                left join field_place_assignments a on a.revision=(select max(revision)
                    from field_place_assignments where subject=o.subject and input_id=o.input_id)""",
                (json.dumps(basis[2:]),subject,subject)):
            # The speaker's original exists before its visit receipt is
            # written. It has no pixels and must never stand in for a photo.
            if support['source'] == '交谈陈述' and not support['frame']:
                continue
            # A same-room guess neither adds nor removes geometric evidence.
            # A suspension or another room invalidates that original.
            if (not support['hash'] or withdrawn(db,subject,support['frame'])
                    or support['revision'] and support['profile'] != assignment['profile']):
                return False
            # The proof lists its original witnesses. Validate a cited angle's
            # own proof once, never follow a chain of mutual endorsements.
            if (check_links and support['reason'] == GROWTH
                    and not _supported(db, subject, support, check_links=False)):
                return False
    return True


def owner(db, subject, input_id):
    obs = db.execute("select segment,frame from field_place_observations where subject=? and input_id=?",
                     (subject, input_id)).fetchone()
    if not obs:
        return None
    assignment = _latest(db, subject, input_id)
    result = dict(segment=obs[0], room=None, room_anchor='', room_name='', home=None,
                  home_anchor='', home_name='', held=False, revision=0, tentative=False)
    if assignment:
        result['revision'] = assignment['revision']
    if assignment and not _released(assignment):
        result['tentative'] = _tentative(assignment)
        p = db.execute("""select * from field_profiles where id=? and subject=? and active=1 and kind='place'""",
                       (assignment['profile'], subject)).fetchone()
        if not p or not _supported(db, subject, assignment):
            result['held'] = True
        else:
            if p['category'] != '住宅':
                result.update(room=p['id'], room_name=p['name'], room_anchor=p['anchor'])
                p = db.execute("""select * from field_profiles where id=? and subject=? and active=1 and kind='place'""",
                               (p['parent'], subject)).fetchone()
            if p:
                result.update(home=p['id'], home_name=p['name'], home_anchor=p['anchor'])
    from .place_evidence import withdrawn
    if withdrawn(db, subject, obs['frame']):
        result.update(held=True, room=None, room_anchor='', room_name='', home=None, home_anchor='', home_name='')
    return result


def eligible(db, subject, input_id, profile_id):
    current = _latest(db, subject, input_id)
    return current is None or _released(current) or (current['profile'] == profile_id and not _tentative(current)
                               and _supported(db, subject, current))


def frame_status(db, subject, frame, profile_id):
    """An independent assignment outweighs a guess from another pass on the same image."""
    if not db.execute("select 1 from sqlite_master where type='table' and name='field_place_observations'").fetchone():
        return 'legacy'
    status = 'legacy'
    for row in db.execute("""select a.* from field_place_observations o join field_place_assignments a
            on a.revision=(select revision from field_place_assignments
                where subject=o.subject and input_id=o.input_id order by revision desc limit 1)
            where o.subject=? and o.frame=?""", (subject, frame)):
        if _released(row):
            continue
        if _tentative(row):
            if status == 'legacy':
                status = 'tentative'
        elif row['profile'] != profile_id or not _supported(db, subject, row):
            return 'conflict'
        else:
            status = 'confirmed'
    return status


def frame_eligible(db, subject, frame, profile_id):
    return frame_status(db, subject, frame, profile_id) in ('legacy', 'confirmed')


def _write(db, subject, ident, profile, previous, basis, reason, tentative=False):
    revision = db.execute("""insert into field_place_assignments
        (subject,input_id,profile,previous,basis,reason,created,tentative)
        values(?,?,?,?,?,?,?,?)""", (subject, ident, profile, previous, json.dumps(basis), reason, time(), tentative)).lastrowid
    if profile and not tentative:
        # A delayed answer can resolve a deferred archive item. Never advance
        # the cursor backwards or retry unrelated or already completed items.
        db.execute("""update field_review_items as j set status='待处理',detail='原件归属有新依据'
            where j.subject=? and j.lane='place' and j.status='待补证' and exists(
                select 1 from field_versions v, json_each(v.changes,'$['||j.change_idx||'].依据') e
                where v.subject=j.subject and v.version=j.version and e.value=?)""", (subject, ident))
    return revision


def revise(db, subject, expected, profile_id, basis, reason, *, tentative=False, learn=True):
    """Compare-and-swap the full selected set. None explicitly suspends use."""
    from .field_places import unit
    if profile_id is not None:
        unit(db, subject, profile_id)
    if not expected or not reason.strip() or not basis:
        raise ValueError('地点归属调整需要原件、版本和理由')
    for ref in basis:
        if not db.execute("select 1 from field_inputs where id=? and subject=?", (ref, subject)).fetchone():
            raise ValueError('归属依据无效')
    for ident, version in expected.items():
        current = owner(db, subject, ident)
        if not current or current['revision'] != version:
            raise ValueError('原件缺失或归属版本已变化')
    revisions = {ident: _write(db, subject, ident, profile_id, version, basis, reason, tentative)
                 for ident, version in expected.items()}
    if profile_id and not tentative and reason != GROWTH:
        from . import place_learning
        for ident in expected:
            place_learning.queue_anchor(db, subject, ident)
    if profile_id and not tentative and learn:
        from .place_admission import supplement
        supplement(db, subject, profile_id, revisions)
    elif profile_id is None:
        from .place_evidence import queue_investigation
        try:
            queue_investigation(db, subject, list(revisions)[:2])
        except ValueError:
            pass  # Withdrawal takes precedence over investigating the attribution.
    return revisions


def undo(db, subject, revisions, reason):
    """Undo only the specified latest revisions, preserving unrelated evidence."""
    from .field_places import unit
    if not revisions or not reason.strip():
        raise ValueError('撤销需要版本和理由')
    restore = {}
    for ident, version in revisions.items():
        latest = _latest(db, subject, ident)
        if not latest or latest['revision'] != version:
            raise ValueError('不能撤销已被后续判断取代的版本')
        previous = db.execute("""select * from field_place_assignments
            where subject=? and input_id=? and revision=?""", (subject, ident, latest['previous'])).fetchone()
        restore[ident] = previous
        if previous and previous['profile']:
            unit(db, subject, previous['profile'])
    restored = {}
    for ident, prior in restore.items():
        growth = prior and prior['reason'] == GROWTH
        # Recheck against the *original* revision. Using the new undo revision
        # would silently accept an anchor corrected since the first comparison.
        profile = prior and prior['profile']
        if growth and not _supported(db, subject, prior):
            profile = None
        revision = _write(db, subject, ident, profile, revisions[ident],
                          json.loads(prior['basis']) if prior else [ident],
                          GROWTH if growth else reason, bool(prior and _tentative(prior)))
        if growth:
            # GROWTH remains the source type used to exclude derived anchors.
            db.execute("insert into field_place_growth_restores values(?,?,?)",
                       (revision, prior['revision'], reason))
        restored[ident] = revision
    return restored


def attach(db, subject, input_ids, profile_id, *, basis=None, reason='原件确认'):
    """Idempotent first assignment or refinement. Corrections require revise()."""
    from .field_places import unit
    target = unit(db, subject, profile_id)
    stated = reason in ('现场回答', '现场自述')
    tentative = reason == '原图复认'
    if stated:
        from .field_journal import speaker_words
        if not any(speaker_words(row) for row in db.execute("""select meta,text from field_inputs
                where subject=? and source='交谈陈述' and id in (select value from json_each(?))""",
                (subject, json.dumps(basis or [])))):
            raise ValueError('现场确认缺少对方原话')
    expected = {}
    for ident in input_ids:
        prior = owner(db, subject, ident)
        if not prior:  # Pre-upgrade evidence has no reconstructed continuity.
            continue
        existing = prior['room'] or prior['home']
        replace_guess = stated and prior['tentative']
        if prior['held'] or (existing and existing not in (profile_id, target['parent']) and not replace_guess):
            raise ValueError('原件已暂停或归另一地点')
        if existing != profile_id or replace_guess:
            expected[ident] = prior['revision']
    if expected:
        return revise(db, subject, expected, profile_id, basis or input_ids, reason, tentative=tentative, learn=stated)
    if stated:
        from .place_admission import supplement
        supplement(db, subject, profile_id, input_ids)
    return {}


def retract_recall(db, subject, session, receipt):
    """Retract only the originating automatic revision, leaving corrections intact."""
    ident, revision = receipt
    assignment = _latest(db, subject, ident)
    if (not assignment or assignment['revision'] != revision or not _tentative(assignment)
            or assignment['reason'] != '原图复认'):
        return
    obs = db.execute("""select segment,captured from field_place_observations
                      where subject=? and session=? and input_id=?""", (subject, session, ident)).fetchone()
    if not obs:
        return
    if assignment['previous']:
        undo(db, subject, {ident: revision}, '暂认失效')
    else:
        _write(db, subject, ident, None, revision, [ident], '暂认失效', tentative=True)
    from .field_places import current_visit
    visit = current_visit(db, subject, session, obs['captured']) or {}
    db.execute("""update field_live_space set room_at=0,room_id=null,room_anchor='',room_name='',
                  room_category='',location_status='待确认',home_id=?,home_name=?,where_at=?,
                  confidence='待核',source='空间连续性',state_version=state_version+1,updated_at=?
                  where subject=? and session=? and segment_id=? and room_at=? and room_id=?
                    and source='原图复认' and confidence='暂认'""",
               (visit.get('home'), visit.get('home_name') or '', visit.get('home_name') or '',
                time(), subject, session, obs['segment'], obs['captured'], assignment['profile']))


def recognize(db, subject, ident, anchor, *, receipt=None):
    profile = db.execute("""select id, name, category, parent from field_profiles where subject=? and anchor=?
        and kind='place' and active=1""", (subject, anchor)).fetchone()
    if not profile:
        return
    try:
        attached = attach(db, subject, [ident], profile['id'], reason='原图复认')
        if attached:
            if receipt is not None:
                receipt['live_assignment'] = [ident, attached[ident]]
            from . import place_learning
            place_learning.queue_return(db, subject, ident)
        obs = db.execute(
            "select session, segment, captured, frame from field_place_observations where subject=? and input_id=?",
            (subject, ident),
        ).fetchone()
        if obs:
            home_row = (
                db.execute("select id, name from field_profiles where subject=? and id=? and active=1",
                           (subject, profile['parent'])).fetchone()
                if profile['parent'] else None
            )
            from . import field_live
            return field_live.note_space_recognition(
                db, subject, obs['session'],
                segment_id=obs['segment'], at=obs['captured'],
                room_id=profile['id'], room_anchor=anchor,
                room_name=profile['name'], room_category=profile['category'],
                home_id=home_row['id'] if home_row else None,
                home_name=home_row['name'] if home_row else '',
                source='原图复认', confidence='暂认', frame=obs['frame'], input_id=ident,
            )
    except ValueError:
        # Neither a late recognition nor an older queued action may override a correction.
        from . import place_evidence
        if not (owner(db, subject, ident) or {}).get('held'):
            place_evidence.queue(db, subject, [ident])
