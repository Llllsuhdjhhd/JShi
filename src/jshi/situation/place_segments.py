"""Capture-time continuity, immutable observations and revisable place attribution.

A segment is an index into evidence, never a room key. Only explicitly selected
observations change owners. All writes share the caller's journal transaction.
"""
import json
from time import time


def initialize(db):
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
    db.execute("""create index if not exists place_segment_observations on
        field_place_observations(subject,segment,captured,input_id)""")
    db.execute("""create index if not exists place_frame_observations on
        field_place_observations(subject,frame)""")
    db.execute("""create table if not exists field_place_assignments(
        revision integer primary key, subject text not null, input_id integer not null,
        profile integer, previous integer, basis text not null, reason text not null, created real not null)""")
    db.execute("""create index if not exists place_assignment_versions on
        field_place_assignments(subject,input_id,revision)""")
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


def start(db, subject, session, at, ident, reason):
    return db.execute("""insert into field_place_segments(subject,session,started,first_input,reason)
        values(?,?,?,?,?)""", (subject, session, at, ident, reason)).lastrowid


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


def observe(db, subject, session, ident, at, source, frame, text, meta):
    look = meta.get('look') or {}
    marker = look.get('place_start') or 0
    capture = str(meta.get('capture_id') or '')
    stream = str(meta.get('field_stream') or '')
    segment = active(db, subject, session, at)
    previous = segment and last_view(db, subject, segment['id'], at)
    # A fast pass and a slow pass on the same frame are not two transitions.
    cut = ''
    if not segment:
        cut = '首次观察'
    elif previous and previous['frame'] != frame:
        if ((capture and previous['capture'] and capture != previous['capture']) or
                (stream and previous['stream'] and stream != previous['stream'])):
            cut = '采集重启'
        elif (meta.get('place_relation') == 'changed' or meta.get('trigger') == '突然换场'
              or look.get('judgment') == '突然换场'):
            cut = '换场'
        elif marker and previous['marker'] and marker != previous['marker']:
            cut = '观察中断'
        elif meta.get('scene_relation') in ('new', 'uncertain') and meta.get('place_relation') != 'same':
            cut = '衔接待核'
    sid = start(db, subject, session, at, ident, cut) if cut else segment['id']
    if cut and cut != '首次观察':
        db.execute("""update field_facts set active=0 where subject=? and session=? and active=1
            and (kind in ('所在与所见','布局与地标','物品与状况','地点识别')
                 or kind='疑问' and json_extract(details,'$.空间核对') is not null) and captured<?""",
                   (subject, session, at))
    # A correction that cites an older image is not an observation of that
    # image's contents at the time of the correction.
    original = (fixed_seen(text, meta) if source == '固定场景'
                else meta.get('原描述') or ('' if meta.get('visual_correction') else text))
    db.execute("insert into field_place_observations values(?,?,?,?,?,?,?,?,?,?,?)",
               (ident, subject, session, sid, at, frame, capture, marker, source, original, stream))


def views(db, subject, session, at):
    from .place_evidence import withdrawn
    result = {'current_view': [], 'earlier_views': []}
    segment = active(db, subject, session, at)
    if not segment:
        return result
    seen = set()
    for r in db.execute("""select frame,captured,original,source from field_place_observations
            where subject=? and segment=? and captured<=? order by captured desc,
            case source when '慢看' then 0 when '快看' then 1 else 2 end,input_id desc limit 12""",
            (subject, segment['id'], at)):
        if r['frame'] in seen:
            continue
        seen.add(r['frame'])
        if r['original'] and not withdrawn(db, subject, r['frame']):
            result['current_view' if len(seen) == 1 else 'earlier_views'].append(
                dict(frame=r['frame'], captured=r['captured'], text=r['original'], source=r['source']))
        if len(seen) >= 4:
            break
    return result


def _latest(db, subject, ident):
    return db.execute("""select * from field_place_assignments where subject=? and input_id=?
        order by revision desc limit 1""", (subject, ident)).fetchone()


def owner(db, subject, input_id):
    obs = db.execute("select segment,frame from field_place_observations where subject=? and input_id=?",
                     (subject, input_id)).fetchone()
    if not obs:
        return None
    assignment = _latest(db, subject, input_id)
    result = dict(segment=obs[0], room=None, room_anchor='', room_name='', home=None,
                  home_anchor='', home_name='', held=False, revision=0)
    if assignment:
        result['revision'] = assignment['revision']
        p = db.execute("""select * from field_profiles where id=? and subject=? and active=1 and kind='place'""",
                       (assignment['profile'], subject)).fetchone()
        if not p:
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
    return current is None or current['profile'] == profile_id


def frame_eligible(db, subject, frame, profile_id):
    if not db.execute("select 1 from sqlite_master where type='table' and name='field_place_observations'").fetchone():
        return True
    return all(eligible(db, subject, r[0], profile_id) for r in db.execute(
        "select input_id from field_place_observations where subject=? and frame=?", (subject, frame)))


def _write(db, subject, ident, profile, previous, basis, reason):
    revision = db.execute("""insert into field_place_assignments(subject,input_id,profile,previous,basis,reason,created)
        values(?,?,?,?,?,?,?)""", (subject, ident, profile, previous, json.dumps(basis), reason, time())).lastrowid
    if profile:
        # A delayed answer can resolve a deferred archive item. Never advance
        # the cursor backwards or retry unrelated or already completed items.
        db.execute("""update field_review_items as j set status='待处理',detail='原件归属有新依据'
            where j.subject=? and j.lane='place' and j.status='待补证' and exists(
                select 1 from field_versions v, json_each(v.changes,'$['||j.change_idx||'].依据') e
                where v.subject=j.subject and v.version=j.version and e.value=?)""", (subject, ident))
    return revision


def revise(db, subject, expected, profile_id, basis, reason):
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
    return {ident: _write(db, subject, ident, profile_id, version, basis, reason)
            for ident, version in expected.items()}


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
        previous = db.execute("""select profile from field_place_assignments
            where subject=? and input_id=? and revision=?""", (subject, ident, latest['previous'])).fetchone()
        restore[ident] = previous and previous[0]
        if restore[ident]:
            unit(db, subject, restore[ident])
    return {ident: _write(db, subject, ident, profile, revisions[ident], [ident], reason)
            for ident, profile in restore.items()}


def attach(db, subject, input_ids, profile_id, *, basis=None, reason='原件确认'):
    """Idempotent first assignment or refinement. Corrections require revise()."""
    from .field_places import unit
    target = unit(db, subject, profile_id)
    expected = {}
    for ident in input_ids:
        prior = owner(db, subject, ident)
        if not prior:  # Pre-upgrade evidence has no reconstructed continuity.
            continue
        existing = prior['room'] or prior['home']
        if prior['held'] or existing and existing not in (profile_id, target['parent']):
            raise ValueError('原件已暂停或归另一地点')
        if existing != profile_id:
            expected[ident] = prior['revision']
    return revise(db, subject, expected, profile_id, basis or input_ids, reason) if expected else {}


def recognize(db, subject, ident, anchor):
    profile = db.execute("""select id from field_profiles where subject=? and anchor=?
        and kind='place' and active=1""", (subject, anchor)).fetchone()
    if not profile:
        return
    try:
        attach(db, subject, [ident], profile[0], reason='原图复认')
    except ValueError:
        # Neither a late recognition nor an older queued action may override a correction.
        from . import place_evidence
        if not (owner(db, subject, ident) or {}).get('held'):
            place_evidence.queue(db, subject, [ident])
