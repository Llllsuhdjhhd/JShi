"""Real-time person & space state projections with field-ownership watermarks.

Fast observation/recognition updates (tracks, confirmed speakers, segment cuts,
on-demand visual place recall, spoken place confirmations) update these live
projections immediately without waiting for the 2.5s-10s P10-29.0 organizer
batch. Slower async organizer commits check observed_at / segment_id watermarks
so stale narrative results can never overwrite newer person or room state.
"""
from __future__ import annotations

import json
from time import time

_OFFSCREEN_ROLE_SECONDS = 60.0
_UNKNOWN_RETRY_COOLDOWN_S = 3.0
_REPEATED_UNKNOWN_COOLDOWN_S = 2 * _UNKNOWN_RETRY_COOLDOWN_S
_HARD_SPACE_CUTS = frozenset({'换场', '视角中断', '观察中断', '采集重启', '明确换房', '否认原地点'})
_PLACE_FACT_KINDS = frozenset({'所在与所见', '地点识别', '布局与地标', '物品与状况'})


def _pack(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def initialize(db) -> None:
    db.executescript("""
        create table if not exists field_live_people(
          subject text not null,
          session text not null,
          person_key text not null,
          object_id text not null default '',
          label text not null default '',
          presence text not null default '未知',
          holding_phone text not null default '',
          companion text not null default '',
          talking_to text not null default '',
          speaking integer not null default 0,
          source text not null default '',
          confidence text not null default '待核',
          observed_at real not null,
          updated_at real not null,
          state_version integer not null default 1,
          evidence text not null default '[]',
          primary key(subject, session, person_key)
        );
        create index if not exists field_live_people_visit
          on field_live_people(subject, session, observed_at);
        create table if not exists field_live_space(
          subject text not null,
          session text not null,
          segment_id integer not null default 0,
          segment_reason text not null default '',
          location_status text not null default '未知',
          home_id integer,
          home_name text not null default '',
          room_id integer,
          room_anchor text not null default '',
          room_name text not null default '',
          room_category text not null default '',
          where_at text not null default '',
          seen_now text not null default '',
          glimpsed text not null default '',
          seen_before text not null default '',
          source text not null default '',
          confidence text not null default '待核',
          frame text not null default '',
          observed_at real not null,
          updated_at real not null,
          state_version integer not null default 1,
          evidence text not null default '[]',
          primary key(subject, session)
        );
    """)
    _initialize_people(db)
    if 'room_at' not in {r[1] for r in db.execute('pragma table_info(field_live_space)')}:
        db.execute('alter table field_live_space add column room_at real not null default 0')
        db.execute('update field_live_space set room_at=observed_at where room_id is not null or home_id is not null')



def _has_tables(db) -> bool:
    row = db.execute(
        "select count(*) from sqlite_master where type='table' and name in ('field_live_people','field_live_space')"
    ).fetchone()
    return bool(row and row[0] == 2)


def _merge_evidence(old_json: str, input_id) -> str:
    try:
        items = list(json.loads(old_json or '[]'))
    except (TypeError, ValueError):
        items = []
    if input_id is not None and input_id not in items:
        items.append(input_id)
    return _pack(items[-12:])


# ---------------------------------------------------------------------------
# Real-time Person State
# ---------------------------------------------------------------------------

# The tracker deliberately delivers stationary people every 30s. Give the next
# measurement a little scheduling slack without treating a stopped feed as live.
VISIBLE_SECONDS = 35.0
_SPEAKING_SECONDS = 15.0
_UNKNOWN_PERSON = '画面人物（身份待核）'


def _initialize_people(db):
    # Additive so an older client can still use the original named columns.
    columns = {r[1] for r in db.execute('pragma table_info(field_live_people)')}
    for col, kind in (('track_key', 'text'), ('segment_key', 'text'), ('fact_id', 'integer'),
                      ('presence_at', 'real'), ('spoken_at', 'real'), ('roles_at', 'real'),
                      ('identity_at', 'real')):
        if col not in columns:
            db.execute(f'alter table field_live_people add column {col} {kind}')
    if 'presence_at' not in columns:
        # Only the *last* source is known for legacy rows. A tracker sample
        # carrying a stale speaking flag is not evidence of a new utterance.
        db.execute("""update field_live_people set
                      presence_at=case when source!='交谈陈述' then observed_at end,
                      spoken_at=case when source='交谈陈述' then observed_at end,
                      roles_at=case when source='综合整理' then observed_at end,
                      identity_at=case when confidence='已确认' then observed_at end,
                      track_key=case when person_key like 'track:%' then person_key end""")
    db.execute("""create index if not exists field_live_track on
                  field_live_people(subject,session,track_key)""")


def _person(db, subject, session, key):
    row = db.execute("""select * from field_live_people where subject=? and session=? and person_key=?""",
                     (subject, session, key)).fetchone()
    return dict(row) if row else dict(subject=subject, session=session, person_key=key)


def _write_person(db, row, at, source, input_id=None):
    """Only columns owned by a particular observation change their clocks."""
    if at >= row.get('observed_at', 0):
        row.update(observed_at=at, source=source)
    row.update(updated_at=time(), state_version=row.get('state_version', 0) + 1,
               evidence=_merge_evidence(row.get('evidence'), input_id))
    # Never carry 'speaking' forward on a vision tick. read() also ages it
    # when no measurements arrive at all.
    row['speaking'] = int(bool(row.get('spoken_at')) and row['observed_at'] - row['spoken_at'] <= _SPEAKING_SECONDS)
    columns = ','.join(row)
    db.execute(f"insert or replace into field_live_people({columns}) values({','.join('?' for _ in row)})",
               tuple(row.values()))


def _label(value, object_id):
    from .field_journal import speaker_label
    return speaker_label(value, object_id) if value and value != object_id else ''


def segment_key(segment):
    if segment.get('run') and segment.get('track') is not None and segment.get('start') is not None:
        return _pack([segment['run'], segment['track'], segment['start']])


def _adopt_segment_fact(db, person, sid, at):
    """A visual description can arrive before the tracker for this exact interval."""
    if not sid:
        return
    args = person['subject'], person['session'], sid
    # Only fold an anonymous organizer projection. Keep independent speaker
    # rows and real track measurements, even when their display labels match.
    older = db.execute('''select * from field_live_people where subject=? and session=?
        and segment_key=? and person_key like 'fact:%' and object_id='' and track_key is null
        and spoken_at is null and fact_id is not null
        and not exists (select 1 from field_facts f where f.id=fact_id
            and (json_extract(f.track_binding,'$.segment.conflict')=1
                 or json_extract(f.track_binding,'$.segment.identity_pending')=1))
        order by roles_at desc''', args).fetchall()
    for row in older:
        if (row['presence_at'] or 0) > at or row['person_key'] == person['person_key']:
            continue
        if (row['roles_at'] or 0) >= (person.get('roles_at') or 0):
            person.update({k: row[k] for k in ('fact_id','holding_phone','companion','talking_to','roles_at')})
        db.execute('delete from field_live_people where subject=? and session=? and person_key=?',
                   (*args[:2], row['person_key']))


def _unsee(db, row, at, input_id):
    # A disputed camera binding does not invalidate independent voice evidence.
    row.update(presence='暂不可见', presence_at=at, track_key=None, segment_key=None)
    _write_person(db, row, at, '人物轨迹', input_id)


def note_tracks(db, subject: str, session: str, at: float, meta: dict, input_id=None) -> bool:
    """A camera track has one current binding. Never rename a disputed track."""
    if not subject or not session or not _has_tables(db):
        return False
    owners = meta.get('owners') or {}
    capture = str(meta.get('capture_id') or 'cam')
    tracks = [t for t in meta.get('tracks') or () if isinstance(t, dict) and t.get('track') is not None]
    segments = {(s.get('track'), s.get('start')): segment_key(s) for s in meta.get('segments') or ()}
    current = {f"track:{capture}:{t['track']}" for t in tracks}
    changed = False
    if meta.get('trajectory'):
        # The service sends a complete tracker snapshot. Tracks can disappear
        # without a final not_seen event, including on the last empty frame.
        for old in db.execute("""select * from field_live_people where subject=? and session=?
                                  and track_key is not null and presence='可见' and presence_at<=?""",
                              (subject, session, at)).fetchall():
            if old['track_key'] not in current:
                _unsee(db, dict(old), at, input_id)
                changed = True
    for track in tracks:
        key = f"track:{capture}:{track['track']}"
        raw_oid = str(track.get('object_id') or '').strip()
        status = track.get('identity_status')
        disputed = bool(status == 'conflict' or track.get('conflicted_at') or track.get('withheld_object_id'))
        oid = raw_oid if status == 'confirmed' and not (track.get('identity_pending') or disputed) else ''
        visible = track.get('presence') == 'present'
        person = _person(db, subject, session, oid or key)
        prior = db.execute("""select * from field_live_people where subject=? and session=? and track_key=?""",
                           (subject, session, key)).fetchone()
        if (person.get('presence_at') or 0) > at or (prior and (prior['presence_at'] or 0) > at):
            continue
        if (not visible and oid and person.get('track_key') not in (None, key)
                and person.get('presence_at') == at and person.get('presence') == '可见'):
            continue  # an older track of this person ended while the new one is visible
        if prior and prior['person_key'] != person['person_key']:
            if prior['object_id']:
                _unsee(db, dict(prior), at, input_id)
            else:
                db.execute("delete from field_live_people where subject=? and session=? and person_key=?",
                           (subject, session, prior['person_key']))
        segment = segments.get((track['track'], track.get('segment_start')))
        if not disputed and not track.get('identity_pending'):
            _adopt_segment_fact(db, person, segment, at)
        if oid:
            identity_at = track.get('identity_at') or at
            if identity_at >= (person.get('identity_at') or 0) or not _label(person.get('label'), oid):
                person['label'] = _label(owners.get(oid), oid) or _label(person.get('label'), oid) or '已确认人物'
                person['identity_at'] = max(identity_at, person.get('identity_at') or 0)
            confidence = '已确认'
        else:
            candidate = status == 'candidate' and raw_oid and not disputed
            name = _label(owners.get(raw_oid), raw_oid) if candidate else ''
            person['label'] = f'待核（候选{name}）' if name else _UNKNOWN_PERSON
            confidence = '候选' if candidate else '待核'
            person['identity_at'] = at
        person.update(object_id=oid, confidence=confidence, track_key=key, segment_key=segment,
                      presence='可见' if visible else '暂不可见', presence_at=at)
        _write_person(db, person, at, '人物轨迹', input_id)
        changed = True
    return changed


def note_speaker(db, subject: str, session: str, at: float, speaker_id: str, label: str = '', input_id=None) -> bool:
    """Late voice results can still update speech but can never refresh visibility."""
    if not subject or not session or not speaker_id or not _has_tables(db):
        return False
    person = _person(db, subject, session, speaker_id)
    if at < (person.get('spoken_at') or 0):
        return False
    if person.get('presence') == '确认离场' and (person.get('presence_at') or 0) >= at:
        return False
    if person.get('presence') in (None, '确认离场'):
        person['presence'] = '暂不可见'
    if at >= (person.get('identity_at') or 0) or not _label(person.get('label'), speaker_id):
        person['label'] = _label(label, speaker_id) or _label(person.get('label'), speaker_id) or '已确认发言人'
    person.update(object_id=speaker_id, confidence='已确认', spoken_at=at,
                  identity_at=max(at, person.get('identity_at') or 0))
    _write_person(db, person, at, '交谈陈述', input_id)
    return True


def sync_person_from_organizer(db, subject: str, session: str, fact: dict, stamp: float) -> bool:
    """Merge narrative roles without restoring a stale or disputed visual identity."""
    if not subject or not session or not _has_tables(db) or fact.get('kind') != '人物现况':
        return False
    from .field_journal import _binding_owner, _saved_visual_identity
    details = json.loads(fact.get('details') or '{}')
    binding = json.loads(fact.get('track_binding') or 'null') or {}
    segment = binding.get('segment') or {}
    sid = segment_key(segment)
    disputed = bool(segment.get('identity_pending') or segment.get('conflict') or binding.get('alternatives'))
    # A speaker disagreement does not withdraw an independently verified face.
    oid = '' if segment.get('identity_pending') else _binding_owner(binding)
    name = _saved_visual_identity(fact) or (fact.get('owner') or '').strip()
    # Prefer the verified ID, otherwise match the very same observed interval.
    # Two people with the same display name must never acquire each other's ID.
    person = _person(db, subject, session, oid) if oid else {}
    if oid and fact.get('active', 1) and not (segment.get('conflict') or segment.get('identity_pending')):
        _adopt_segment_fact(db, person, sid, stamp)
    if not oid:
        match = db.execute("""select * from field_live_people where subject=? and session=?
                              and (segment_key=? or (fact_id=? and ? is null))
                              and (object_id='' or not ?)
                              order by track_key is not null desc, roles_at desc limit 1""",
                           (subject, session, sid, fact.get('id'), sid, disputed)).fetchone()
        if not match and name and not binding:
            # A legacy role-only update can describe the one visible named
            # track, never turn an off-screen namesake into that face.
            named = db.execute("""select * from field_live_people where subject=? and session=?
                                  and label=? and object_id!='' limit 2""", (subject, session, name)).fetchall()
            if (len(named) == 1 and named[0]['track_key'] and named[0]['presence'] == '可见'
                    and named[0]['presence_at'] and 0 <= named[0]['presence_at'] - stamp <= VISIBLE_SECONDS):
                match = named[0]
        key = f"fact:{fact['id']}" if fact.get('id') else f'name:{name}'
        person = dict(match) if match else _person(db, subject, session, key)
    if not fact.get('active', 1):
        if person.get('fact_id') != fact.get('id') or not person.get('observed_at'):
            return False
        if person.get('track_key') or person.get('spoken_at') or person.get('observed_at') > stamp:
            person['fact_id'] = None
            if stamp >= (person.get('roles_at') or 0):
                person.update(roles_at=stamp, holding_phone='', companion='', talking_to='')
            _write_person(db, person, stamp, '综合整理')
        else:
            db.execute("delete from field_live_people where subject=? and session=? and person_key=?",
                       (subject, session, person['person_key']))
        return True
    if fact.get('id') and (oid or person.get('track_key')):
        # A previous organizer pass may have projected this very fact
        # without a segment. Retire only its placeholder, never another
        # measurement or a speaker whose display label happens to agree.
        db.execute('''delete from field_live_people where subject=? and session=?
                      and person_key=? and fact_id=? and object_id='' and track_key is null
                      and spoken_at is null and observed_at<=?''',
                   (subject, session, f"fact:{fact['id']}", fact['id'], stamp))
    presence = details.get('在场') or '可见'
    source_at = segment.get('to') if presence == '可见' else None
    measured_at = min(source_at, stamp) if source_at is not None else stamp
    if measured_at > (person.get('presence_at') or 0) or (
            measured_at == person.get('presence_at') and not person.get('track_key')):
        if presence == '确认离场':
            if (person.get('spoken_at') or 0) > stamp:
                presence = '暂不可见'  # the speaker was heard after this historical departure
            else:
                person['spoken_at'] = None
        person.update(presence=presence, presence_at=measured_at, segment_key=sid)
    if not person.get('object_id') and measured_at >= (person.get('identity_at') or 0):
        confirmed = bool(oid or (not disputed and binding.get('state') != '待核' and _saved_visual_identity(fact)))
        if confirmed or not person.get('track_key'):
            person.update(object_id=oid, label=_label(name, oid) or _UNKNOWN_PERSON, identity_at=measured_at,
                          confidence='已确认' if confirmed else '待核')
    if stamp >= (person.get('roles_at') or 0) and not (
            person['presence'] == '确认离场' and (person.get('presence_at') or 0) > stamp):
        clear = presence == '确认离场'
        person.update(roles_at=stamp, holding_phone='' if clear else details.get('持机', ''),
                      companion='' if clear else details.get('同行', ''),
                      talking_to='' if clear else details.get('交谈对象', ''), fact_id=fact.get('id'))
    _write_person(db, person, stamp, '综合整理')
    return True


# ---------------------------------------------------------------------------
# Real-time Space State & Watermarks
# ---------------------------------------------------------------------------

def space_watermark(db, subject: str, session: str):
    if not subject or not session or not _has_tables(db):
        return None
    row = db.execute(
        'select * from field_live_space where subject=? and session=?',
        (subject, session),
    ).fetchone()
    return dict(row) if row else None


def space_is_stale(db, subject: str, session: str, stamp: float) -> bool:
    """Return True if a hard space transition occurred strictly after `stamp`."""
    if not subject or not session:
        return False
    row = db.execute(
        """select 1 from field_place_segments where subject=? and session=?
           and started>? and reason not in ('首次观察','现场自述') limit 1""",
        (subject, session, stamp),
    ).fetchone()
    if row:
        return True
    if _has_tables(db):
        live = space_watermark(db, subject, session)
        if live and live['observed_at'] > stamp and live['segment_reason'] in _HARD_SPACE_CUTS:
            seg = db.execute(
                'select started from field_place_segments where id=? and subject=?',
                (live['segment_id'], subject),
            ).fetchone()
            if seg and seg[0] > stamp:
                return True
    return False


def note_space_observation(
    db,
    subject: str,
    session: str,
    segment_id: int,
    cut: str,
    at: float,
    source: str,
    frame: str,
    original: str,
    meta: dict,
    input_id=None,
) -> bool:
    """Update live space projection immediately on visual observation / segment boundary."""
    if not subject or not session or not _has_tables(db):
        return False
    now = time()
    existing = space_watermark(db, subject, session)
    # Segment IDs are allocated in *arrival* order. A late boundary may
    # split an old visit, or re-index the current visit without changing
    # its latest frame. Use the timeline from place_segments.start.
    from . import place_segments
    active = place_segments.active(db, subject, session, max(at, existing['observed_at'] if existing else at))
    if active and active['id'] != segment_id:
        return False
    new_segment = existing is None or segment_id != existing['segment_id']
    if new_segment and active:
        cut = active['reason']
    hard_cut = cut in _HARD_SPACE_CUTS
    seen_now = (original or '').strip()[:140]
    if existing and at < existing['observed_at']:
        if not new_segment:
            return False
        if active and existing['room_at'] >= active['started']:
            # The current room was confirmed *after* the delayed cut.
            db.execute("""update field_live_space set segment_id=?,segment_reason=?,
                          updated_at=?,state_version=state_version+1 where subject=? and session=?""",
                       (segment_id, cut, now, subject, session))
            return True
        seen_now, frame = existing['seen_now'], existing['frame']

    if existing is None:
        db.execute(
            """insert into field_live_space(
                subject, session, segment_id, segment_reason, location_status,
                home_id, home_name, room_id, room_anchor, room_name, room_category,
                where_at, seen_now, glimpsed, seen_before, source, confidence,
                frame, observed_at, updated_at, state_version, evidence
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                subject, session, segment_id, cut or '首次观察', '待确认' if seen_now else '未知',
                None, '', None, '', '', '',
                '', seen_now, '', '', '空间连续性', '待核',
                frame or '', at, now, 1, _pack([input_id] if input_id is not None else []),
            ),
        )
        return True

    if new_segment and hard_cut:
        prev_desc = existing['room_name'] or existing['where_at'] or existing['seen_now']
        keep_home = existing['confidence'] == '已确认' and cut not in ('采集重启', '否认原地点')
        db.execute(
            """update field_live_space set
                segment_id=?, segment_reason=?, location_status='待确认',room_at=0,
                home_id=?, home_name=?, room_id=null, room_anchor='', room_name='', room_category='',
                where_at='', seen_now=?, glimpsed='', seen_before=?,
                source='空间连续性', confidence='待核', frame=?,
                observed_at=?, updated_at=?, state_version=state_version+1, evidence=?
               where subject=? and session=?""",
            (
                segment_id, cut,
                existing['home_id'] if keep_home else None,
                existing['home_name'] if keep_home else '',
                seen_now, (prev_desc or existing['seen_before'])[:120],
                frame or existing['frame'],
                max(at, existing['observed_at']), now,
                _merge_evidence(existing['evidence'], input_id),
                subject, session,
            ),
        )
        return True

    db.execute(
        """update field_live_space set
            segment_id=?,
            segment_reason=case when ?!='' then ? else segment_reason end,
            glimpsed=case when frame<>? then '' else glimpsed end,
            seen_now=case when ?!='' or frame<>? then ? else seen_now end,
            frame=case when ?!='' then ? else frame end,
            observed_at=max(observed_at, ?),
            updated_at=?,
            state_version=state_version+1,
            evidence=?
           where subject=? and session=?""",
        (
            segment_id, cut, cut, frame or '', seen_now, frame or '', seen_now, frame or '', frame or '',
            at, now, _merge_evidence(existing['evidence'], input_id), subject, session,
        ),
    )
    return True


def note_space_recognition(
    db,
    subject: str,
    session: str,
    *,
    segment_id: int,
    at: float,
    room_id=None,
    room_anchor: str = '',
    room_name: str = '',
    room_category: str = '',
    home_id=None,
    home_name: str = '',
    source: str = '原图复认',
    confidence: str = '暂认',
    frame: str = '',
    input_id=None,
    leave: bool = False,
) -> bool:
    """Apply a fast visual recall or spoken confirmation if still current."""
    if not subject or not session or not _has_tables(db):
        return False
    now = time()
    existing = space_watermark(db, subject, session)
    from . import place_segments
    active = place_segments.active(db, subject, session, max(at, existing['observed_at'] if existing else at))
    if active and segment_id and active['id'] != segment_id:
        return False
    if existing:
        same = not segment_id or existing['segment_id'] == segment_id
        if same and at < existing['room_at']:
            return False
        if same and not leave and confidence == '暂认' and existing['confidence'] == '已确认':
            if existing['room_id'] or (existing['home_id'] and home_id != existing['home_id']):
                return False
        # A better, earlier view in this visit may identify the room, but
        # never replace the latest camera frame or its description.
        if at < existing['observed_at']:
            frame = ''

    boundary = existing and (leave or (not same and active and active['reason'] in _HARD_SPACE_CUTS))
    if boundary:
        # A spoken boundary can arrive before the next image, or after it.
        # Only a picture re-indexed into the new segment is still current.
        latest = place_segments.last_view(db, subject, segment_id, max(at, existing['observed_at']))
        if not latest or latest['frame'] != existing['frame']:
            db.execute("""update field_live_space set frame=?,seen_now=?,glimpsed='',
                          seen_before=coalesce(nullif(room_name,''),nullif(where_at,''),nullif(seen_now,''),seen_before)
                          where subject=? and session=?""",
                       (latest['frame'] if latest else '', (latest['original'] or '')[:140] if latest else '',
                        subject, session))
        frame = latest['frame'] if latest else ''

    if leave:
        if existing:
            db.execute(
                """update field_live_space set
                    segment_id=?, room_at=?, segment_reason='否认原地点',
                    location_status='待确认', home_id=null, home_name='',
                    room_id=null, room_anchor='', room_name='', room_category='',
                    seen_before=coalesce(nullif(room_name,''),nullif(where_at,''),seen_before),
                    where_at='', source=?, confidence='待核',
                    observed_at=max(observed_at, ?), updated_at=?, state_version=state_version+1,
                    evidence=?
                   where subject=? and session=?""",
                (
                    segment_id or existing['segment_id'], at,
                    source, at, now, _merge_evidence(existing['evidence'], input_id), subject, session,
                ),
            )
        return True

    status = '已确认' if confidence == '已确认' else ('视觉暂认' if room_id else '待确认')
    segment_id = segment_id or (active['id'] if active else 0)
    reason = active['reason'] if active else ''
    # Room and home form one assignment. Never fill an empty field of a
    # new room with the previous room's name, ID or tentative parent.
    where = room_name or room_category or home_name or ''
    evidence = _merge_evidence(existing['evidence'] if existing else '[]', input_id)
    db.execute(
        """insert into field_live_space(
              subject,session,segment_id,segment_reason,location_status,
              home_id,home_name,room_id,room_anchor,room_name,room_category,
              where_at,source,confidence,frame,observed_at,room_at,updated_at,evidence
           ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           on conflict(subject,session) do update set
              segment_id=excluded.segment_id,segment_reason=excluded.segment_reason,
              location_status=excluded.location_status,home_id=excluded.home_id,home_name=excluded.home_name,
              room_id=excluded.room_id,room_anchor=excluded.room_anchor,room_name=excluded.room_name,
              room_category=excluded.room_category,where_at=excluded.where_at,
              source=excluded.source,confidence=excluded.confidence,
              frame=coalesce(nullif(excluded.frame,''),frame),
              observed_at=max(observed_at,excluded.observed_at),room_at=excluded.room_at,
              updated_at=excluded.updated_at,state_version=state_version+1,evidence=excluded.evidence""",
        (subject, session, segment_id, reason, status, home_id, home_name or '',
         room_id, room_anchor or '', room_name or '', room_category or '', where,
         source, confidence, frame or '', at, at, now, evidence),
    )
    return True


def sync_space_from_organizer(db, subject: str, session: str, fact: dict, stamp: float) -> bool:
    """Merge narrative sightline fields from async organizer without clobbering newer space state."""
    if not subject or not session or not _has_tables(db) or fact.get('kind') not in _PLACE_FACT_KINDS:
        return False
    if space_is_stale(db, subject, session, stamp):
        return False
    details = json.loads(fact.get('details') or '{}')
    where_at = str(details.get('所在') or '').strip()
    seen_now = str(details.get('所见') or '').strip()
    glimpsed = str(details.get('望见') or '').strip()
    seen_before = str(details.get('曾见') or '').strip()
    if not any((where_at, seen_now, glimpsed, seen_before)):
        return False
    now = time()
    existing = space_watermark(db, subject, session)
    if existing is None:
        db.execute(
            """insert into field_live_space(
                subject, session, segment_id, segment_reason, location_status,
                home_id, home_name, room_id, room_anchor, room_name, room_category,
                where_at, seen_now, glimpsed, seen_before, source, confidence,
                frame, observed_at, updated_at, state_version, evidence
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                subject, session, 0, '', '待确认',
                None, '', None, '', '', '',
                where_at, seen_now, glimpsed, seen_before, '综合整理', '待核',
                '', stamp, now, 1, '[]',
            ),
        )
        return True
    if existing['observed_at'] > stamp:
        # A cleared sightline on a newer frame must stay cleared.
        return False
    where_at = existing['where_at'] if existing['room_id'] else (where_at or existing['where_at'])
    seen_now = seen_now or existing['seen_now']
    seen_before = seen_before or existing['seen_before']
    db.execute(
        """update field_live_space set
            where_at=?, seen_now=?, glimpsed=?, seen_before=?,
            updated_at=?, state_version=state_version+1
           where subject=? and session=?""",
        (where_at, seen_now, glimpsed, seen_before, now, subject, session),
    )
    return True


# ---------------------------------------------------------------------------
# Event-driven Space Recall Selection (decoupled from 10s field_batch)
# ---------------------------------------------------------------------------

def frame_key(row, meta=None):
    """All columns of the same camera sample share a lookup, including a fixed-scene review."""
    if meta is None:
        meta = json.loads(row['meta'])
    frame = meta.get('sample_frame') or row['event']
    return row['subject'], row['session'], meta.get('capture_id') or '', frame


def frame_inputs(db, key):
    subject, session, capture, frame = key
    return db.execute(
        """select id,meta from field_inputs
           where subject=? and session=? and done=0 and lane='field' and source in ('慢看','固定场景')
             and coalesce(json_extract(meta,'$.capture_id'),'')=?
             and coalesce(nullif(json_extract(meta,'$.sample_frame'),''),event)=?""",
        (subject, session, capture, frame),
    ).fetchall()


def _requires_space_refresh(row, meta):
    return (row['urgent'] or meta.get('trigger') in ('突然换场', '紧急切换')
            or (meta.get('look') or {}).get('judgment') == '突然换场'
            or meta.get('place_relation') == 'changed'
            or meta.get('scene_relation') in ('new', 'changed'))


def current_room_match(latest, space, now):
    from . import field_batch
    if (not latest or not space or space['location_status'] != '视觉暂认' or not space['room_id']
            or space['segment_id'] != latest['segment']):
        return False
    at = space['room_at']
    # Use the capture clock for recordings and wall time for live visits.
    end = max(latest['captured'], now) if at >= 1_000_000_000 else latest['captured']
    return 0 < at <= latest['captured'] and end - at <= field_batch.WINDOW


def recent_room_match(db, subject, latest, space):
    """Bridge unassigned observations for history only, never assign their frames."""
    from . import place_segments
    from .place_evidence import withdrawn
    at = space['room_at']
    # Look back at most one organizer window. Stop at the first assignment,
    # rejected comparison or pending transition, including late corrections.
    rows = db.execute("""select o.input_id,o.frame,o.captured,i.urgent,i.meta,
               exists(select 1 from field_place_assignments a
                      where a.subject=o.subject and a.input_id=o.input_id) as assigned
           from field_place_observations o join field_inputs i on i.id=o.input_id and i.subject=o.subject
           where o.subject=? and o.segment=? and o.captured between ? and ?
           order by o.captured desc,o.input_id desc limit 12""",
          (subject, latest['segment'], at, latest['captured']))
    for row in rows:
        if row['assigned']:
            if row['captured'] != at:
                break
            match = place_segments.owner(db, subject, row['input_id'])
            if (match['tentative'] and not match['held'] and match['room'] == space['room_id']
                    and match['home'] == space['home_id']
                    and match['room_anchor'] == space['room_anchor']):
                return row['frame'], match
            break
        meta = json.loads(row['meta'])
        if (withdrawn(db, subject, row['frame']) or meta.get('place_recall') == 'unknown'
                or _requires_space_refresh(row, meta)):
            break
    return None


def _defer_room_retry(db, row, meta, recent):
    """Defer only the immediate comparison. Settlement can still inspect the original."""
    from . import place_segments, place_view_audit as views
    age = row['captured'] - recent['captured']
    ordinary = age < _UNKNOWN_RETRY_COOLDOWN_S
    prior = json.loads(recent['meta'])
    if (prior.get('place_recall') != 'unknown' or row['source'] != '慢看' or recent['source'] != '慢看'
            or not meta.get('capture_id') or prior.get('capture_id') != meta['capture_id']
            or prior.get('field_stream') != meta.get('field_stream') or meta.get('visual_correction')):
        return ordinary
    subject = row['subject']
    earlier, current = recent['frame'], frame_key(row, meta)[-1]
    masks = views.frame_boxes(db, subject, [earlier, current])
    before = masks[earlier] | views.track_boxes(prior)
    after = masks[current] | views.track_boxes(meta)

    def obscured(boxes):
        return any((r-l)*(b-t) >= .9 for l,t,r,b in boxes)

    if obscured(before):
        # A newly clear background is worth comparing immediately.
        return obscured(after)
    if ordinary or before != after:
        return ordinary
    # Reuse the segmenter's tiny luminance samples. Small JPEG flicker is
    # allowed, but a change in even one well-defined region ends the deferral.
    old = place_segments._samples(db, subject, earlier)
    new = place_segments._samples(db, subject, current)
    if not old or not new:
        return False
    delta = [abs(a-b) for a,b in zip(old, new)]
    return max(delta) <= 12 and sum(delta) <= 2 * len(delta)


def next_space_recall(db, now: float, *, excluded=()):
    """Use the observation row, never an arbitrary sibling from the same picture."""
    if not _has_tables(db):
        return None
    candidates = db.execute(
        """select i.*,o.segment as observed_segment from field_inputs i
           join field_place_observations o on o.input_id=i.id
           where i.lane='field' and i.done=0 and i.retry<=?
             and i.source in ('慢看','固定场景')
             and json_extract(i.meta,'$.place_recall') is null
             and exists(select 1 from field_place_views v where v.subject=i.subject)
             and o.segment=(select s.id from field_place_segments s
                     where s.subject=i.subject and s.session=i.session
                     order by s.started desc,s.id desc limit 1)
           order by i.captured desc,i.urgent desc,i.id desc""", (now,))
    seen = set()
    for record in candidates:
        row = dict(record)
        subject, session = row['subject'], row['session']
        meta = json.loads(row['meta'])
        if (subject in seen or not meta.get('evidence') or meta.get('live_recalled')
                or frame_key(row, meta) in excluded):
            continue
        latest = db.execute(
            'select session from field_inputs where subject=? order by received desc,id desc limit 1',
            (subject,),
        ).fetchone()
        if latest[0] != session:
            continue
        seen.add(subject)
        live = space_watermark(db, subject, session)
        transition = _requires_space_refresh(row, meta)
        if live and live['location_status'] not in ('未知','待确认') and not transition:
            # A confirmed home still needs a room. Older frames cannot refine
            # that statement and would be rejected by note_space_recognition.
            if (live['location_status'] != '已确认' or not live['home_id'] or live['room_id']
                    or row['captured'] < live['room_at']):
                continue
        # Do not drain the old backlog in reverse after a clearer recent
        # picture. A cut starts its own cooldown even inside the same session.
        recent = db.execute(
            """select o.captured,o.frame,o.source,i.meta
               from field_place_observations o join field_inputs i on i.id=o.input_id
               where o.subject=? and o.segment=? and o.captured>?
                 and json_extract(i.meta,'$.live_recalled')=1
               order by o.captured desc,o.input_id desc limit 1""",
            (subject, row['observed_segment'], row['captured'] - _REPEATED_UNKNOWN_COOLDOWN_S),
        ).fetchone()
        if recent:
            new_home = (live and live['confidence'] == '已确认' and live['home_id']
                        and live['room_at'] > recent['captured'])
            if (recent['captured'] >= row['captured']
                    or not transition and not new_home and _defer_room_retry(db, row, meta, recent)):
                continue
        return 'space_recall', subject, [row]
    return None


# ---------------------------------------------------------------------------
# Unified Snapshot Read Projection
# ---------------------------------------------------------------------------

def read(db, subject: str, session: str, now: float) -> dict:
    """Return current live space and live people projections for snapshot()."""
    if not subject or not session or not _has_tables(db):
        return {'space': None, 'people': []}
    space = space_watermark(db, subject, session)
    people_rows = db.execute(
        """select * from field_live_people
           where subject=? and session=?
           order by observed_at desc, state_version desc limit 8""",
        (subject, session),
    ).fetchall()
    # Recorded, relative sessions use their own observation clock. Epoch
    # observations continue to age even if all cameras have been stopped.
    ref_now = max((r['observed_at'] for r in people_rows), default=0.)
    if space:
        ref_now = max(space['observed_at'], ref_now)
    if ref_now >= 1_000_000_000 or now < 1_000_000_000:
        ref_now = max(now, ref_now)
    people = []
    for r in people_rows:
        item = dict(r)
        if ref_now - item['observed_at'] > _OFFSCREEN_ROLE_SECONDS:
            continue
        if item['presence'] == '可见' and (item['presence_at'] is None or ref_now - item['presence_at'] > VISIBLE_SECONDS):
            item['presence'] = '未知'
        item['speaking'] = int(item['spoken_at'] is not None and ref_now - item['spoken_at'] <= _SPEAKING_SECONDS)
        if not item['roles_at'] or ref_now - item['roles_at'] > _OFFSCREEN_ROLE_SECONDS:
            item['holding_phone'] = item['companion'] = item['talking_to'] = ''
        if item['speaking'] and item['spoken_at'] >= (item['roles_at'] or 0):
            item['companion'] = item['companion'] or '在场交谈'
            item['talking_to'] = '匠石'
        # A raw object key or camera-local reference must stay out of the prompt.
        item['label'] = _label(item['label'], item['object_id']) or (
            '已确认人物' if item['confidence'] == '已确认' else _UNKNOWN_PERSON)
        people.append(item)
    return {'space': space, 'people': people}
