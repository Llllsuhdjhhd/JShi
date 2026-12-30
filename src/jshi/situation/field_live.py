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
_HARD_SPACE_CUTS = frozenset({'换场', '视角中断', '采集重启', '明确换房', '否认原地点'})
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

def note_tracks(db, subject: str, session: str, at: float, meta: dict, input_id=None) -> bool:
    """Update live person projection immediately upon track / face arrival."""
    if not subject or not session or not _has_tables(db):
        return False
    tracks = meta.get('tracks') or ()
    if not tracks:
        return False
    from .field_journal import speaker_label

    owners = meta.get('owners') or {}
    capture = str(meta.get('capture_id') or 'cam')
    now = time()
    changed = False
    for track in tracks:
        if not isinstance(track, dict):
            continue
        track_num = track.get('track')
        raw_oid = str(track.get('object_id') or '').strip()
        status = str(track.get('identity_status') or 'unknown')
        pending = bool(track.get('identity_pending'))
        conflicted = bool(track.get('conflicted_at') or track.get('withheld_object_id'))
        confirmed = bool(raw_oid and status == 'confirmed' and not pending and not conflicted)
        candidate = raw_oid if (raw_oid and status == 'candidate' and not conflicted) else ''
        object_id = raw_oid if confirmed else ''
        track_key = f'track:{capture}:{track_num}'
        person_key = object_id or track_key
        presence = '可见' if track.get('presence') == 'present' else '暂不可见'
        confidence = '已确认' if confirmed else ('候选' if candidate else '待核')
        if confirmed:
            label = speaker_label(owners.get(object_id), object_id) or object_id
        elif candidate and owners.get(candidate):
            cname = speaker_label(owners.get(candidate), candidate)
            label = f'待核（候选{cname}）' if cname else '画面人物（身份待核）'
        else:
            label = '画面人物（身份待核）'

        existing = db.execute(
            'select * from field_live_people where subject=? and session=? and person_key=?',
            (subject, session, person_key),
        ).fetchone()
        if existing and at < existing['observed_at']:
            continue

        if confirmed:
            # Remove anonymous placeholder for this same camera track to avoid double counting.
            db.execute(
                'delete from field_live_people where subject=? and session=? and person_key=?',
                (subject, session, track_key),
            )

        holding_phone = ''
        companion = ''
        talking_to = ''
        speaking = 0
        version = 1
        evidence = _pack([input_id] if input_id is not None else [])
        if existing:
            version = int(existing['state_version']) + 1
            evidence = _merge_evidence(existing['evidence'], input_id)
            if presence == '暂不可见' and at - existing['observed_at'] <= _OFFSCREEN_ROLE_SECONDS:
                holding_phone = existing['holding_phone']
                companion = existing['companion']
            elif presence == '可见':
                holding_phone = existing['holding_phone']
                companion = existing['companion']
                talking_to = existing['talking_to']
            speaking = int(existing['speaking']) if (at - existing['observed_at'] <= 15.0) else 0
            if not confirmed and existing['confidence'] == '已确认' and not pending and not conflicted:
                object_id = existing['object_id']
                label = existing['label']
                confidence = existing['confidence']

        db.execute(
            """insert or replace into field_live_people(
                subject, session, person_key, object_id, label, presence,
                holding_phone, companion, talking_to, speaking, source, confidence,
                observed_at, updated_at, state_version, evidence
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                subject, session, person_key, object_id, label, presence,
                holding_phone, companion, talking_to, speaking, '人物轨迹', confidence,
                at, now, version, evidence,
            ),
        )
        changed = True
    return changed


def note_speaker(
    db, subject: str, session: str, at: float, speaker_id: str, label: str = '', input_id=None
) -> bool:
    """Update live person state immediately when a confirmed speaker speaks."""
    if not subject or not session or not speaker_id or not _has_tables(db):
        return False
    from .field_journal import speaker_label

    clean_label = speaker_label(label, speaker_id) or speaker_id
    now = time()
    existing = db.execute(
        'select * from field_live_people where subject=? and session=? and person_key=?',
        (subject, session, speaker_id),
    ).fetchone()
    if existing:
        if at < existing['observed_at']:
            return False
        presence = existing['presence'] if existing['presence'] != '确认离场' else '暂不可见'
        holding_phone = existing['holding_phone']
        companion = existing['companion'] or '在场交谈'
        version = int(existing['state_version']) + 1
        evidence = _merge_evidence(existing['evidence'], input_id)
        label_out = clean_label or existing['label']
        observed_at = max(at, existing['observed_at'])
    else:
        presence = '暂不可见'
        holding_phone = ''
        companion = '在场交谈'
        version = 1
        evidence = _pack([input_id] if input_id is not None else [])
        label_out = clean_label
        observed_at = at

    db.execute(
        """insert or replace into field_live_people(
            subject, session, person_key, object_id, label, presence,
            holding_phone, companion, talking_to, speaking, source, confidence,
            observed_at, updated_at, state_version, evidence
        ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            subject, session, speaker_id, speaker_id, label_out, presence,
            holding_phone, companion, '匠石', 1, '交谈陈述', '已确认',
            observed_at, now, version, evidence,
        ),
    )
    return True


def sync_person_from_organizer(db, subject: str, session: str, fact: dict, stamp: float) -> bool:
    """Merge async organizer person output without overwriting newer live recognition."""
    if not subject or not session or not _has_tables(db) or fact.get('kind') != '人物现况':
        return False
    details = json.loads(fact.get('details') or '{}')
    binding = json.loads(fact.get('track_binding') or 'null') or {}
    visual_owner = str(
        binding.get('visual_owner')
        or (binding.get('segment') or {}).get('confirmed_owner')
        or ''
    ).strip()
    owner_name = str(fact.get('owner') or '').strip()
    person_key = visual_owner or (f'name:{owner_name}' if owner_name else '')
    if not person_key:
        return False

    now = time()
    existing = db.execute(
        'select * from field_live_people where subject=? and session=? and person_key=?',
        (subject, session, person_key),
    ).fetchone()
    if existing is None and owner_name:
        existing = db.execute(
            'select * from field_live_people where subject=? and session=? and label=? order by observed_at desc limit 1',
            (subject, session, owner_name),
        ).fetchone()
        if existing is not None:
            person_key = existing['person_key']

    if existing and existing['observed_at'] > stamp:
        # Stale organizer result: never overwrite newer presence/identity; only fill missing narrative roles.
        if existing['presence'] == '确认离场':
            return False
        new_holding = existing['holding_phone'] or str(details.get('持机') or '').strip()
        new_companion = existing['companion'] or str(details.get('同行') or '').strip()
        new_talking = existing['talking_to'] or str(details.get('交谈对象') or '').strip()
        if (new_holding, new_companion, new_talking) == (
            existing['holding_phone'], existing['companion'], existing['talking_to']
        ):
            return False
        db.execute(
            """update field_live_people set holding_phone=?, companion=?, talking_to=?,
               updated_at=?, state_version=state_version+1
               where subject=? and session=? and person_key=?""",
            (new_holding, new_companion, new_talking, now, subject, session, person_key),
        )
        return True

    if not fact.get('active', 1):
        if existing:
            db.execute(
                'delete from field_live_people where subject=? and session=? and person_key=?',
                (subject, session, person_key),
            )
            return True
        return False

    presence = str(details.get('在场') or '可见')
    holding_phone = str(details.get('持机') or '').strip()
    companion = str(details.get('同行') or '').strip()
    talking_to = str(details.get('交谈对象') or '').strip()
    if presence == '确认离场':
        holding_phone = companion = talking_to = ''
    visual_id = details.get('视觉身份')
    confirmed = bool(visual_owner or (isinstance(visual_id, dict) and visual_id.get('状态') == '已确认'))
    confidence = '已确认' if confirmed else ('待核' if '待核' in str(details.get('身份') or '') else '候选')
    label = (
        str(visual_id.get('称呼') or '').strip()
        if isinstance(visual_id, dict) and visual_id.get('状态') == '已确认'
        else owner_name or str(details.get('身份') or '')
    )
    version = int(existing['state_version']) + 1 if existing else 1
    speaking = int(existing['speaking']) if existing and stamp - existing['observed_at'] <= 15.0 else 0
    db.execute(
        """insert or replace into field_live_people(
            subject, session, person_key, object_id, label, presence,
            holding_phone, companion, talking_to, speaking, source, confidence,
            observed_at, updated_at, state_version, evidence
        ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            subject, session, person_key, visual_owner or (existing['object_id'] if existing else ''),
            label, presence, holding_phone, companion, talking_to, speaking,
            '综合整理', confidence, stamp, now, version,
            existing['evidence'] if existing else '[]',
        ),
    )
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
    if existing and at < existing['observed_at'] and segment_id <= existing['segment_id']:
        return False

    hard_cut = bool(cut and cut in _HARD_SPACE_CUTS)
    new_segment = bool(existing is None or segment_id > existing['segment_id'])
    seen_now = (original or '').strip()[:140]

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
        keep_home = cut not in ('采集重启', '否认原地点')
        db.execute(
            """update field_live_space set
                segment_id=?, segment_reason=?, location_status='待确认',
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
            segment_id=max(segment_id, ?),
            segment_reason=case when ?!='' then ? else segment_reason end,
            seen_now=case when ?!='' then ? else seen_now end,
            frame=case when ?!='' then ? else frame end,
            observed_at=max(observed_at, ?),
            updated_at=?,
            state_version=state_version+1,
            evidence=?
           where subject=? and session=?""",
        (
            segment_id, cut, cut, seen_now, seen_now, frame or '', frame or '',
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
    if existing:
        if segment_id and existing['segment_id'] and existing['segment_id'] > segment_id and existing['observed_at'] > at:
            return False
        if not leave and confidence == '暂认' and existing['confidence'] == '已确认':
            if not segment_id or existing['segment_id'] == segment_id:
                return False

    if leave:
        prev_desc = (existing['room_name'] or existing['where_at']) if existing else ''
        if existing:
            db.execute(
                """update field_live_space set
                    segment_id=max(segment_id, ?), segment_reason='否认原地点',
                    location_status='待确认', home_id=null, home_name='',
                    room_id=null, room_anchor='', room_name='', room_category='',
                    where_at='', glimpsed='', seen_before=?, source=?, confidence='待核',
                    observed_at=max(observed_at, ?), updated_at=?, state_version=state_version+1,
                    evidence=?
                   where subject=? and session=?""",
                (
                    segment_id or existing['segment_id'], (prev_desc or existing['seen_before'])[:120],
                    source, at, now, _merge_evidence(existing['evidence'], input_id), subject, session,
                ),
            )
        return True

    location_status = '已确认' if confidence == '已确认' else ('视觉暂认' if room_id else '待确认')
    display_where = room_name or room_category or home_name or ''
    if existing is None:
        db.execute(
            """insert into field_live_space(
                subject, session, segment_id, segment_reason, location_status,
                home_id, home_name, room_id, room_anchor, room_name, room_category,
                where_at, seen_now, glimpsed, seen_before, source, confidence,
                frame, observed_at, updated_at, state_version, evidence
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                subject, session, segment_id or 0, '', location_status,
                home_id, home_name or '', room_id, room_anchor or '', room_name or '', room_category or '',
                display_where, '', '', '', source, confidence,
                frame or '', at, now, 1, _pack([input_id] if input_id is not None else []),
            ),
        )
        return True

    eff_home_id = home_id if home_id is not None else existing['home_id']
    eff_home_name = home_name or existing['home_name']
    eff_room_id = room_id if room_id is not None else existing['room_id']
    eff_room_anchor = room_anchor or existing['room_anchor']
    eff_room_name = room_name or existing['room_name']
    eff_room_cat = room_category or existing['room_category']
    eff_where = display_where or existing['where_at']
    db.execute(
        """update field_live_space set
            segment_id=max(segment_id, ?),
            location_status=?,
            home_id=?, home_name=?,
            room_id=?, room_anchor=?, room_name=?, room_category=?,
            where_at=?,
            source=?, confidence=?,
            frame=case when ?!='' then ? else frame end,
            observed_at=max(observed_at, ?),
            updated_at=?,
            state_version=state_version+1,
            evidence=?
           where subject=? and session=?""",
        (
            segment_id or existing['segment_id'], location_status,
            eff_home_id, eff_home_name,
            eff_room_id, eff_room_anchor, eff_room_name, eff_room_cat,
            eff_where, source, confidence,
            frame or '', frame or '',
            at, now, _merge_evidence(existing['evidence'], input_id), subject, session,
        ),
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
        # Newer visual observation already arrived; only fill empty narrative slots.
        where_at = existing['where_at'] or where_at
        seen_now = existing['seen_now'] or seen_now
        glimpsed = existing['glimpsed'] or glimpsed
        seen_before = existing['seen_before'] or seen_before
    else:
        where_at = where_at or existing['where_at']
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

def next_space_recall(db, now: float):
    """Select one pending slow/fixed observation eligible for immediate visual place recall.

    Event-driven gating:
    - Only runs if the subject actually has saved place references (`field_place_views`).
    - Never runs twice on the same input (`live_recalled` / `place_recall` already recorded).
    - Fires immediately on segment transitions/change alerts, or when current live space is
      still unknown/unconfirmed (with a short cooldown between unknown retries).
    """
    if not _has_tables(db):
        return None
    candidates = db.execute(
        """select i.* from field_inputs i
           where i.lane='field' and i.done=0 and i.retry<=?
             and i.source in ('慢看','固定场景')
             and exists(select 1 from field_place_views v where v.subject=i.subject limit 1)
           order by i.urgent desc, i.captured desc, i.id desc limit 12""",
        (now,),
    ).fetchall()
    if not candidates:
        return None
    seen_subjects = set()
    for record in candidates:
        row = dict(record)
        subject, session = row['subject'], row['session']
        if subject in seen_subjects:
            continue
        meta = json.loads(row['meta'] or '{}')
        if meta.get('live_recalled') or 'place_recall' in meta:
            continue
        if not meta.get('evidence'):
            continue
        frame = meta.get('sample_frame') or meta['evidence'][0]
        if not frame:
            continue
        # Ensure we only target the subject's latest session.
        latest_sess = db.execute(
            'select session from field_inputs where subject=? order by received desc, id desc limit 1',
            (subject,),
        ).fetchone()
        if latest_sess and latest_sess[0] != session:
            continue
        seen_subjects.add(subject)

        look = meta.get('look') or {}
        transition = bool(
            row['urgent']
            or meta.get('trigger') in ('突然换场', '紧急切换')
            or look.get('judgment') == '突然换场'
            or meta.get('place_relation') == 'changed'
            or meta.get('scene_relation') in ('new', 'changed')
        )
        live = space_watermark(db, subject, session)
        unknown_space = live is None or live['location_status'] in ('未知', '待确认')
        if not transition and not unknown_space:
            # Already confirmed/matched in the same stable segment -> reuse spatial continuity.
            continue
        if not transition and unknown_space:
            # Avoid hammering 4B on consecutive static unknown frames.
            recent_try = db.execute(
                """select max(captured) from field_inputs
                   where subject=? and session=? and source in ('慢看','固定场景')
                     and json_extract(meta,'$.live_recalled')=1""",
                (subject, session),
            ).fetchone()[0]
            if recent_try is not None and 0 <= row['captured'] - recent_try < _UNKNOWN_RETRY_COOLDOWN_S:
                continue
        return ('space_recall', subject, [row])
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
    latest_obs = max(
        [float(space['observed_at'])] if space else [0.0],
        default=0.0,
    )
    if people_rows:
        latest_obs = max(latest_obs, max(float(r['observed_at']) for r in people_rows))
    # Support both wall-clock epoch timestamps and small synthetic timestamps in unit tests.
    ref_now = (
        max(now, latest_obs)
        if latest_obs >= 1_000_000_000 and 0 <= now - latest_obs < 86400 * 30
        else latest_obs
    )
    people = []
    for r in people_rows:
        item = dict(r)
        if item['presence'] in ('暂不可见', '确认离场') and ref_now - float(item['observed_at']) > _OFFSCREEN_ROLE_SECONDS:
            continue
        people.append(item)
    return {'space': space, 'people': people}
