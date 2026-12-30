"""Durable evidence, versioned facts, and request-local views. All writes use the subject DB."""

import json
import logging
import re
from hashlib import sha256
from time import time

from .field_protocol import COLUMN, COLUMNS, ROLE_KEYS, SPACE_KEYS, TRACK_KIND, frame_refs
from .budget import cost
from . import field_continuity as continuity

_OFFSCREEN_ROLE_SECONDS = 60


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def initialize(db):
    db.executescript("""
        create table if not exists field_inputs(
          id integer primary key, subject text not null, session text not null, source text not null,
          event text not null, part text not null, captured real not null, received real not null,
          text text not null, meta text not null, lane text not null, urgent integer not null,
          done integer not null default 0, retry real not null default 0, attempts integer not null default 0,
          receipt text, unique(subject,session,source,event,part));
        create index if not exists field_work on field_inputs(done,retry,urgent,id);
        create index if not exists field_visit on field_inputs(subject,session,done,id);
        create index if not exists field_confirmed_statement on field_inputs(
            subject,json_extract(meta,'$.speaker_object'),captured)
            where source='交谈陈述' and done=1 and json_valid(meta)
              and json_extract(meta,'$.speaker_status')='confirmed';
        create index if not exists field_correction_time on field_inputs(subject,captured)
            where source='交谈陈述' and done=1 and instr(receipt,'修正')>0;
        create index if not exists field_look_time on field_inputs(subject,session,captured)
            where source='慢看' and done=1;
        create table if not exists field_dispatches(id integer primary key, subject text not null,
          session text not null, started real not null, reason text not null, trigger_input integer not null,
          inputs text not null, finished real, error text);
        create table if not exists field_pixels(hash text primary key, data blob not null);
        create table if not exists field_frames(subject text, frame text, hash text not null, primary key(subject,frame));
        create table if not exists field_facts(
          id integer primary key, subject text not null, session text not null, version integer not null,
          kind text not null, owner text not null, text text not null, gap text not null, captured real not null,
          first_seen real, last_seen real, sources text not null, active integer not null);
        create index if not exists field_fact_visit on field_facts(subject,session,active);
        create table if not exists field_versions(
          subject text, version integer, session text not null, created real not null, changes text not null,
          inputs text not null, primary key(subject,version));
        create table if not exists field_review_cursor(subject text primary key,version integer not null);
        create table if not exists field_profiles(
          id integer primary key,subject text not null,kind text not null,anchor text not null,name text not null,
          category text not null default '',parent integer,relation text not null default '',active integer not null default 1);
        create unique index if not exists field_owner_anchor on field_profiles(subject,kind,anchor) where anchor!='' and active=1;
        create table if not exists field_experiences(
          id integer primary key, profile integer not null,category text not null,content text not null,
          basis text not null, active integer not null default 1);
        create index if not exists field_experience_owner on field_experiences(profile,active);
        create table if not exists field_review_receipts(subject text,through_version integer,
          result text not null,primary key(subject,through_version));
    """)

    from .place_recall import initialize as initialize_places

    initialize_places(db)
    from . import field_places
    field_places.initialize(db)
    from . import field_archive
    field_archive.initialize(db)
    if 'last_error' not in {r[1] for r in db.execute('pragma table_info(field_inputs)')}:
        db.execute("alter table field_inputs add column last_error text not null default ''")
    if 'isolated_retry' not in {r[1] for r in db.execute('pragma table_info(field_inputs)')}:
        db.execute('alter table field_inputs add column isolated_retry integer not null default 0')
    columns = {r[1] for r in db.execute('pragma table_info(field_facts)')}
    continuity.initialize(db)
    from . import field_watches
    field_watches.initialize(db)
    from . import field_live
    field_live.initialize(db)
    if 'track_binding' not in columns:
        db.execute("alter table field_facts add column track_binding text not null default 'null'")
    if 'details' not in columns:
        db.execute("alter table field_facts add column details text not null default '{}'")
    if 'question_state' not in columns:
        db.execute("alter table field_facts add column question_state text not null default '待弄清'")
    if 'selected_quotes' not in columns:
        db.execute("alter table field_facts add column selected_quotes text not null default '[]'")
    if 'basis_type' not in columns:
        db.execute("alter table field_facts add column basis_type text not null default ''")
    profile_columns = {r[1] for r in db.execute('pragma table_info(field_profiles)')}
    if 'aliases' not in profile_columns:
        db.execute("alter table field_profiles add column aliases text not null default '[]'")
    db.execute('''create table if not exists field_identity_claims(
        id integer primary key, subject text not null, session text not null, kind text not null,
        fact integer, name text not null, name_kind text not null default '', source text not null,
        introducer text not null default '', speaker text not null default '', speaker_status text not null default '',
        faces text not null default '[]', place_units text not null default '[]', evidence text not null default '{}',
        status text not null default 'pending', decision text not null default '', result text not null default '',
        last_error text not null default '', attempts integer not null default 0,
        created real not null, updated real not null)''')
    db.execute('create index if not exists field_identity_pending on field_identity_claims(subject,status)')
    # A deferred claim sleeps on its current evidence across process restarts.
    # Only new grounded inputs, not a clock tick or prior verdict, re-arm it.
    db.execute("""create trigger if not exists field_identity_more_evidence
        after update of evidence,faces,place_units on field_identity_claims
        when new.status='pending' and (old.evidence<>new.evidence or old.faces<>new.faces
                                      or old.place_units<>new.place_units)
        begin update field_identity_claims set attempts=0 where id=new.id; end""")
    db.execute('''create table if not exists field_portrait_jobs(subject text,person text,frame text,
        captured real,box text,traits text,description text,done integer default 0,primary key(subject,person,frame))''')
    db.execute(
        'create table if not exists field_fact_evidence(fact integer,input integer,primary key(fact,input))'
    )
    db.execute('''create table if not exists field_fact_history(subject text,session text,fact integer,version integer,
        captured real not null,snapshot text not null,primary key(fact,version))''')
    db.execute(
        'create index if not exists field_history_at on field_fact_history(subject,session,captured,fact)'
    )
    db.execute(
        'create table if not exists field_event_links(fact integer,event integer,primary key(fact,event))'
    )
    # Deactivate legacy polluted place profiles (generic room wording or person descriptions saved as place).
    polluted = [
        r['id']
        for r in db.execute("select id, name, category from field_profiles where active=1 and kind='place'")
        if (r['category'] or '').strip() in ('人物', '人', '人物档案') or (r['name'] and _is_generic_place(r['name']))
    ]
    if polluted:
        db.executemany("update field_profiles set active=0 where id=?", [(pid,) for pid in polluted])


def _has_table(db, name):
    return bool(db.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone())


def _protected_frames(db):
    """Collect frame references that must never be evicted from the field pixel pool."""
    protected = set()
    if _has_table(db, 'field_place_views'):
        for subj, frame in db.execute('select subject, frame from field_place_views'):
            if frame:
                protected.add((subj, frame))
    if _has_table(db, 'field_portrait_jobs'):
        for subj, frame in db.execute('select subject, frame from field_portrait_jobs'):
            if frame:
                protected.add((subj, frame))
    if _has_table(db, 'field_place_evidence'):
        for subj, raw in db.execute('select subject, originals from field_place_evidence'):
            try:
                items = json.loads(raw or '[]')
            except (TypeError, ValueError):
                continue
            for item in items:
                if isinstance(item, dict) and item.get('frame'):
                    protected.add((subj, item['frame']))
    protected_inputs = set()
    if _has_table(db, 'field_place_assignments'):
        for subj, ident in db.execute('select subject, input_id from field_place_assignments'):
            protected_inputs.add((subj, ident))
        # A guided angle may have a second, corroborating original that is
        # deliberately absent from the gallery. Keep its pixels for audit.
        from .place_segments import GROWTH
        for subj, ident in db.execute("""select a.subject,b.value from field_place_assignments a
                join json_each(a.basis) b where a.reason=? and b.type='integer'
                  and a.revision=(select max(revision) from field_place_assignments
                        where subject=a.subject and input_id=a.input_id)""", (GROWTH,)):
            protected_inputs.add((subj,ident))
    if _has_table(db, 'field_place_statements'):
        for subj, ident in db.execute(
            'select subject, target from field_place_statements where target is not null'
        ):
            protected_inputs.add((subj, ident))
    if _has_table(db, 'field_place_offers'):
        for subj, ident in db.execute(
            'select subject, target from field_place_offers where target is not null'
        ):
            protected_inputs.add((subj, ident))
    if _has_table(db, 'field_experiences') and _has_table(db, 'field_profiles'):
        for subj, raw in db.execute(
            """select p.subject, e.basis from field_experiences e
               join field_profiles p on p.id=e.profile where e.active=1"""
        ):
            try:
                for ident in json.loads(raw or '[]'):
                    if type(ident) is int:
                        protected_inputs.add((subj, ident))
            except (TypeError, ValueError):
                continue
    if _has_table(db, 'field_facts'):
        for subj, raw in db.execute('select subject, sources from field_facts where active=1'):
            try:
                for ident in json.loads(raw or '[]'):
                    if type(ident) is int:
                        protected_inputs.add((subj, ident))
            except (TypeError, ValueError):
                continue
    if _has_table(db, 'field_inputs'):
        latest_sessions = {
            subj: sess
            for subj, sess in db.execute(
                """select subject, session from field_inputs fi
                   where not exists(
                       select 1 from field_inputs newer
                       where newer.subject=fi.subject and (newer.received, newer.id)>(fi.received, fi.id)
                   )"""
            )
        }
        review_inputs = set()
        if _has_table(db, 'field_review_items') and _has_table(db, 'field_versions'):
            for subj, version, idx in db.execute(
                """select subject, version, change_idx from field_review_items
                   where status in ('待处理','失败待复核','待补证')"""
            ):
                row = db.execute(
                    'select changes from field_versions where subject=? and version=?',
                    (subj, version),
                ).fetchone()
                if not row:
                    continue
                try:
                    changes = json.loads(row[0] or '[]')
                    if 0 <= idx < len(changes):
                        for ident in changes[idx].get('依据', ()):
                            if type(ident) is int:
                                review_inputs.add((subj, ident))
                except (TypeError, ValueError):
                    continue
        protected_inputs.update(review_inputs)
        max_captured = {}
        for subj, cap in db.execute('select subject, max(captured) from field_inputs group by subject'):
            if cap is not None:
                max_captured[subj] = float(cap)
        for ident, subj, sess, cap, done, meta_raw in db.execute(
            'select id, subject, session, captured, done, meta from field_inputs'
        ):
            is_protected = (
                not done
                or (subj, ident) in protected_inputs
                or sess == latest_sessions.get(subj)
                or (subj in max_captured and cap >= max_captured[subj] - 7200.0)
            )
            if not is_protected:
                continue
            try:
                meta = json.loads(meta_raw or '{}')
            except (TypeError, ValueError):
                continue
            for ref in (meta.get('sample_frame'), *(meta.get('evidence') or ())):
                if isinstance(ref, str) and ref:
                    protected.add((subj, ref))
    if _has_table(db, 'field_place_observations'):
        latest_obs_sessions = {
            subj: sess
            for subj, sess in db.execute(
                """select subject, session from field_place_observations o
                   where not exists(
                       select 1 from field_place_observations newer
                       where newer.subject=o.subject and (newer.captured, newer.input_id)>(o.captured, o.input_id)
                   )"""
            )
        }
        max_obs = {
            subj: float(cap)
            for subj, cap in db.execute('select subject, max(captured) from field_place_observations group by subject')
            if cap is not None
        }
        for subj, sess, ident, frame, cap in db.execute(
            'select subject, session, input_id, frame, captured from field_place_observations'
        ):
            if not frame:
                continue
            if (
                sess == latest_obs_sessions.get(subj)
                or (subj in max_obs and cap >= max_obs[subj] - 7200.0)
                or (subj, ident) in protected_inputs
            ):
                protected.add((subj, frame))
    return protected


def _reclaim_unreferenced_pixels(db, needed, limit, *, reserved=(), reserved_hashes=()):
    """Evict oldest unreferenced pixels from finished sessions when the cap is reached."""
    used = db.execute('SELECT bytes FROM field_pixel_usage').fetchone()[0]
    if needed > limit or used + needed <= limit:
        return 0
    cushion = min(limit // 8, 8 * 1024 * 1024)
    target = max(0, limit - needed - cushion)
    protected = _protected_frames(db)
    protected.update(reserved)
    protected_hashes = set(reserved_hashes)
    candidates = {}
    obs_time = {}
    if _has_table(db, 'field_place_observations'):
        for subj, frame, cap in db.execute(
            'select subject, frame, max(captured) from field_place_observations group by subject, frame'
        ):
            obs_time[(subj, frame)] = float(cap or 0.0)
    if _has_table(db, 'field_inputs'):
        for subj, cap, meta_raw in db.execute('select subject, captured, meta from field_inputs'):
            try:
                frame = json.loads(meta_raw or '{}').get('sample_frame')
            except (TypeError, ValueError):
                frame = None
            if frame:
                key = (subj, frame)
                prev = obs_time.get(key)
                if prev is None or float(cap or 0.0) > prev:
                    obs_time[key] = float(cap or 0.0)
    # Blobs, not frame names, consume the budget. Treat all aliases of a
    # digest as a unit, including aliases belonging to another subject.
    for rowid, subj, frame, digest in db.execute(
        'select rowid, subject, frame, hash from field_frames'
    ):
        stamp = obs_time.get((subj, frame))
        if not stamp or (subj, frame) in protected:
            # A frame with no capture history is not a known finished visit.
            protected_hashes.add(digest)
        else:
            candidates[digest] = max(candidates.get(digest, (stamp, rowid)), (stamp, rowid))
    sizes = {
        digest: size
        for digest, size in db.execute('select hash, length(data) from field_pixels')
    }
    evict_hashes = []
    freed = 0
    for digest in sorted(candidates, key=candidates.get):
        if digest in protected_hashes or not sizes.get(digest):
            continue
        evict_hashes.append(digest)
        freed += sizes[digest]
        if used - freed <= target:
            break
    if used - freed + needed > limit:
        # A failed admission must not discard any part of the previous evidence.
        return 0
    selected = (pack(evict_hashes),)
    db.execute('delete from field_frames where hash in (select value from json_each(?))', selected)
    db.execute('delete from field_pixels where hash in (select value from json_each(?))', selected)
    return freed


def _pixel_state(db, subject, frames):
    """Separate absent frames from withdrawn ones before consulting the image store."""
    unique = [f for f in dict.fromkeys(frames) if isinstance(f, str) and f]
    if not unique:
        return [], set(), set()
    withdrawn = set()
    if _has_table(db, 'withdrawn_frames'):
        withdrawn = {
            r[0]
            for r in db.execute(
                'select frame from withdrawn_frames where subject=? and frame in (select value from json_each(?))',
                (subject, pack(unique)),
            )
        }
    present = {
        r[0]
        for r in db.execute(
            """select f.frame from field_frames f join field_pixels p on p.hash=f.hash
               where f.subject=? and f.frame in (select value from json_each(?))""",
            (subject, pack(unique)),
        )
    }
    return unique, present, withdrawn


def fetch_missing(db, subject, frames, original_reader):
    unique, present, withdrawn = _pixel_state(db, subject, frames)
    missing = [f for f in unique if f not in present and f not in withdrawn]
    if not missing or not original_reader:
        return {}
    recovered = {}
    for frame in missing:
        try:
            data = original_reader(subject, frame)
        except Exception:
            data = None
        if data:
            recovered[frame] = data
    return recovered


def backfill_pixels(db, subject, frames, original_reader):
    """Read missing, non-withdrawn originals back from the vision store into field_pixels."""
    recovered = fetch_missing(db, subject, frames, original_reader)
    if recovered:
        save_pixels(db, subject, recovered)
    unique, present, _ = _pixel_state(db, subject, frames)
    return [f for f in unique if f not in present]


def save_pixels(db, subject, frames):
    """Cap new evidence, reclaiming unreferenced history before refusing a new image."""
    import os
    if not frames:
        return
    limit = max(0, int(os.environ.get('JSHI_FIELD_PIXEL_BYTES', 256 * 1024 * 1024)))
    db.execute("""CREATE TABLE IF NOT EXISTS field_pixel_usage(
               id INTEGER PRIMARY KEY CHECK(id=1), bytes INTEGER, rejected INTEGER)""")
    if not db.execute("SELECT 1 FROM field_pixel_usage").fetchone():
        db.execute("INSERT INTO field_pixel_usage SELECT 1,coalesce(sum(length(data)),0),0 FROM field_pixels")
    db.execute("""CREATE TRIGGER IF NOT EXISTS field_pixel_added AFTER INSERT ON field_pixels
                  BEGIN UPDATE field_pixel_usage SET bytes=bytes+length(new.data); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS field_pixel_removed AFTER DELETE ON field_pixels
                  BEGIN UPDATE field_pixel_usage SET bytes=bytes-length(old.data); END""")
    withdrawn = db.execute("select 1 from sqlite_master where name='withdrawn_frames'").fetchone()
    pending = {}
    for frame, image in frames.items():
        if withdrawn and db.execute("SELECT 1 FROM withdrawn_frames WHERE subject=? AND frame=?",
                                    (subject, frame)).fetchone():
            continue
        if db.execute("SELECT 1 FROM field_frames WHERE subject=? AND frame=?", (subject, frame)).fetchone():
            continue
        pending[frame] = sha256(image).hexdigest()
    # A later frame may be a new alias of stored bytes. Reserve those bytes
    # before admitting the first new frame, independent of input ordering.
    for frame, digest in pending.items():
        image = frames[frame]
        if not db.execute("SELECT 1 FROM field_pixels WHERE hash=?", (digest,)).fetchone():
            used = db.execute("SELECT bytes FROM field_pixel_usage").fetchone()[0]
            if used + len(image) > limit:
                _reclaim_unreferenced_pixels(db, len(image), limit,
                                             reserved=((subject, key) for key in frames),
                                             reserved_hashes=pending.values())
                used = db.execute("SELECT bytes FROM field_pixel_usage").fetchone()[0]
            if used + len(image) > limit:
                db.execute("UPDATE field_pixel_usage SET rejected=rejected+1")
                logging.getLogger(__name__).warning(
                    'field_pixels 已达上限（%s/%s 字节），回收后仍无法写入新原图 %s（%s 字节）',
                    used, limit, frame, len(image),
                )
                continue
            db.execute('INSERT OR IGNORE INTO field_pixels VALUES(?,?)', (digest, image))
        db.execute('INSERT OR IGNORE INTO field_frames VALUES(?,?,?)', (subject, frame, digest))


def version(db, subject):
    return db.execute(
        'select coalesce(max(version),0) from field_versions where subject=?', (subject,)
    ).fetchone()[0]


def facts(db, subject, session):
    return [
        dict(r)
        for r in db.execute(
            'select * from field_facts where subject=? and session=? and active=1 order by captured desc,id',
            (subject, session),
        )
    ]


def aliases(rows):
    result = {}
    counts = {'Q': 0, 'F': 0}
    for r in rows:
        prefix = 'Q' if r['kind'] == '疑问' else 'F'
        counts[prefix] += 1
        result[prefix + str(counts[prefix])] = r
    return result


def attach_events(db, subject, session, rows):
    by_id = {r['id']: code for code, r in rows.items()}
    for fact, event in db.execute(
        'select l.fact,l.event from field_event_links l join field_facts f on l.fact=f.id where f.subject=? and f.session=? and f.active=1',
        (subject, session),
    ):
        if fact in by_id and event in by_id:
            rows[by_id[fact]].setdefault('events', []).append(by_id[event])
            person = rows[by_id[fact]]
            if person['kind']=='人物现况':
                binding = json.loads(person.get('track_binding') or 'null') or {}
                rows[by_id[event]].setdefault('participants', {})[by_id[fact]] = binding.get('state','未知')


def snapshot(db, subject, session):
    from datetime import datetime
    from .field import PEOPLE
    from .field_places import current_visit, last_boundary
    now = time()
    boundary = last_boundary(db, subject, session, now)
    rows = aliases(facts(db, subject, session))
    proof_ids = {json.loads(r['sources'])[-1] for r in rows.values() if json.loads(r['sources'])}
    proof = {
        r['id']: r
        for r in db.execute(
            'select id,source,captured,text from field_inputs where subject=? and id in (select value from json_each(?))',
            (subject, pack(sorted(proof_ids))),
        )
    }
    for r in rows.values():
        refs = json.loads(r['sources'])
        quotes = json.loads(r['selected_quotes'])
        if quotes:
            deduped = []
            seen_q = set()
            for q in sorted(quotes, key=lambda value: value['采集'], reverse=True):
                raw_q = (q.get('原句') or '').strip()
                norm_q = raw_q.rstrip('。')
                if not norm_q or norm_q in seen_q:
                    continue
                seen_q.add(norm_q)
                deduped.append({'来源': q['来源'], '采集': datetime.fromtimestamp(q['采集']).strftime('%m-%d %H:%M:%S'),
                                '原句': raw_q})
                if len(deduped) >= 2:
                    break
            if deduped:
                r['proof'] = deduped
        elif refs and (source := proof.get(refs[-1])):
            r['proof'] = {'来源':source['source'],'采集':datetime.fromtimestamp(source['captured']).strftime('%m-%d %H:%M:%S')}
            if len(source['text']) <= 72 and source['text'].strip() != (r.get('text') or '').strip():
                r['proof']['材料原文'] = source['text']
    attach_events(db, subject, session, rows)
    pending = db.execute(
        """select id,event,source,part,captured,text,lane,meta from field_inputs
                    where subject=? and session=? and done=0 order by urgent desc,id""",
        (subject, session),
    )
    unprocessed = []
    bindings = {}
    last_signature = None
    from . import field_tracks

    for row in pending:
        evidence = json.loads(row['meta'])
        # Keep the queue intact for the organizer, but never present pending
        # observations from a previous scene as the current surroundings.
        if (row['source'] in ('快看', '慢看', '固定场景') and row['part'] != PEOPLE
                and (boundary and row['captured'] < boundary
                     or _foreign_view(db, subject, session, evidence, boundary))):
            continue
        text = row['text']
        if row['source'] == '人物' and not evidence.get('trajectory') and field_tracks.anonymous(evidence):
            text = field_tracks.observation(evidence['tracks'])
        item = {
            '来源': row['source'],
            '涉及': row['part'],
            '采集': row['captured'],
            '线索': text,
            '状态': '待慢思考复核' if row['lane'] == 'slow' else '待整理',
        }
        if evidence.get('conflicts') and not (row['source']=='人物' and field_tracks.anonymous(evidence)):
            item['待核身份'] = evidence['conflicts']
        frames = evidence.get('evidence') or [evidence.get('sample_frame') or row['event']]
        if row['source'] in ('人物', '快看', '慢看', '固定场景') and row['captured'] > 0:
            signature = {k:v for k,v in item.items() if k != '采集'}
            if signature != last_signature:
                code = f'D{len(bindings)+1}'
                bindings[code] = {'event':row['event'], 'at':row['captured'], 'frames':[], 'text':text}
            bound = bindings[code]
            bound['at'] = max(bound['at'],row['captured'])
            bound['frames'] = list(dict.fromkeys([*bound['frames'], *frames]))
            item['引用'] = code
            last_signature = signature
        else:
            last_signature = None
        unprocessed.append(item)
    from . import field_watches
    active_watches = field_watches.list_active(db, subject, session, now=now)
    watches_view = field_watches.format_for_prompt(active_watches, now=now)
    if len(bindings) > 8:
        # Bound pending_refs so downstream feedback/decision schemas never explode on backlog.
        slow_codes = {item['引用'] for item in unprocessed if item.get('状态') == '待慢思考复核' and item.get('引用')}
        latest_at = max((b['at'] for b in bindings.values()), default=0.0)
        ref_now = max(now, latest_at) if latest_at >= 1_000_000_000 and 0 <= now - latest_at < 86400 * 30 else latest_at
        ordered_codes = sorted(
            bindings,
            key=lambda c: (1 if c in slow_codes else 0, bindings[c]['at']),
            reverse=True,
        )
        kept = set()
        for code in ordered_codes:
            if len(kept) >= 8:
                break
            if code in slow_codes or (ref_now - bindings[code]['at']) <= 180.0:
                kept.add(code)
        if not kept:
            kept.update(ordered_codes[:8])
        bindings = {code: bindings[code] for code in bindings if code in kept}
        unprocessed = [item for item in unprocessed if not item.get('引用') or item['引用'] in kept]
    period, _ = continuity.recent(db, subject, session, now, rows)
    as_of = max((float(r.get('captured') or 0.0) for r in rows.values()), default=0.0)
    visit = current_visit(db, subject, session, now)
    from . import place_segments, field_live
    live_state = field_live.read(db, subject, session, now)
    return {**place_segments.views(db, subject, session, now),
            'period':period, 'version': version(db, subject), 'facts': rows,
            **({'stated_place': visit['home_name'], 'stated_room':visit['room_name']} if visit else {}),
            'live_space': live_state['space'], 'live_people': live_state['people'],
            'pending': unprocessed, 'pending_refs':bindings, 'captured_at': now, 'as_of': as_of,
            'watches': watches_view,
            'watch_receipts': field_watches.recent_speech(db, subject, session, now),
            'watch_revisions': {w['id']: w['revision'] for w in active_watches if f"W{w['id']}" in watches_view}}


def coverage(db, subject, session, refs):
    if not refs:
        return {}
    rows = db.execute(
        """select distinct src.value as origin,i.part,i.done,i.receipt,i.lane
        from field_inputs i join json_each(i.meta,'$.evidence') src
        where i.subject=? and i.session=? and src.value in (select value from json_each(?)) order by i.id""",
        (subject, session, pack(list(refs))),
    )
    result = {}
    for row in rows:
        status = '待慢思考复核' if row['lane'] == 'slow' else '待整理'
        if row['done']:
            receipt = json.loads(row['receipt'] or '[]')
            status = (
                '、'.join(dict.fromkeys(r.get('处置',r.get('操作', '已处理')) for r in receipt))
                if isinstance(receipt, list)
                else '已处理'
            )
        label = row['part'] + ' · ' + status
        values = result.setdefault(row['origin'], [])
        if label not in values:
            values.append(label)
    return result


def describe_fact(row, *, speakers=None):
    out = {'类别': row['kind'], '对象': row['owner'], '内容': row['text']}
    if row.get('basis_type'):
        out['依据性质'] = row['basis_type']
    if row.get('proof'):
        proof_val = row['proof']
        if isinstance(proof_val, list):
            fact_text = (row.get('text') or '').strip().rstrip('。')
            compact_proof = []
            for item in proof_val:
                if isinstance(item, dict) and (item.get('原句') or '').strip().rstrip('。') == fact_text:
                    compact_proof.append({k: v for k, v in item.items() if k != '原句'})
                else:
                    compact_proof.append(item)
            out['最近依据'] = compact_proof
        else:
            out['最近依据'] = proof_val
    detail = json.loads(row.get('details') or '{}')
    if detail and '空间核对' in detail:
        # Keep the durable speaker id only in the journal for matching replies.
        speaker = detail.pop('空间核对')
        if speakers and speaker in speakers:
            detail['空间核对'] = speakers[speaker]
    if detail:
        out['细项'] = detail
    if binding := json.loads(row.get('track_binding') or 'null'):
        out['轨迹对应'] = continuity.describe_binding(binding)
    if row.get('participants'):
        out['参与人物'] = row['participants']
        if '待核' in row['participants'].values():
            out['归属缺口'] = continuity.PERSON_GAP
    if row.get('events'):
        out['关联经过'] = row['events']
    if row['kind'] == '疑问':
        out['疑问'] = out.pop('内容')
        out['状态'] = row.get('question_state', '待弄清')
    if row['gap']:
        out['缺口'] = row['gap']
    from datetime import datetime

    for key, label in (('captured', '依据时刻'), ('first_seen', '首次实见'), ('last_seen', '末次实见')):
        if row.get(key):
            out[label] = datetime.fromtimestamp(row[key]).strftime('%Y-%m-%d %H:%M:%S')
    if row['kind'] == '疑问':
        q_out = {'疑问': out.pop('疑问'), '对象': out.pop('对象'), '状态': out.pop('状态')}
        for k in ('缺口', '依据性质', '依据时刻'):
            if k in out:
                q_out[k] = out.pop(k)
        q_out.update(out)
        return q_out
    return out


def _saved_visual_identity(row):
    """Program-owned visual identity stored on a person fact, if confirmed."""
    raw = row.get('details') if isinstance(row, dict) else None
    if isinstance(raw, str):
        try:
            details = json.loads(raw or '{}')
        except (TypeError, ValueError):
            details = {}
    else:
        details = raw if isinstance(raw, dict) else {}
    visual = details.get('视觉身份')
    if not isinstance(visual, dict) or visual.get('状态') != '已确认':
        return ''
    return str(visual.get('称呼') or '').strip()


def _visual_identity(binding, labels=None, previous=None, previous_owner=None):
    """Derive the current visible identity from the program-owned track segment.

    Speaker attribution and cross-segment continuity are deliberately separate
    from this verdict: a voiceprint candidate for another person (or a gap about
    which utterance belongs to whom) must not turn a confirmed visible person
    into an unknown one.
    """
    if isinstance(binding, dict) and (binding.get('segment') or {}).get('identity_pending'):
        # The track itself withdrew its positive ID. This differs from
        # uncertainty over whose voice was heard near a still-identified face.
        return None
    if not isinstance(binding, dict) or binding.get('alternatives'):
        return previous if isinstance(previous, dict) and previous.get('称呼') else None
    segment = binding.get('segment') or {}
    owner = binding.get('visual_owner')
    if not owner and binding.get('state') == '本段对应' and not binding.get('alternatives'):
        owner = segment.get('confirmed_owner')
    if not owner:
        # A batch that only says the track is unverified does not revoke a name already confirmed.
        return previous if isinstance(previous, dict) and previous.get('称呼') else None
    label = str((labels or {}).get(owner) or '').strip()
    if not label and isinstance(previous, dict) and (not previous_owner or previous_owner == owner):
        label = str(previous.get('称呼') or '').strip()
    if not label:
        return None
    return {'称呼': label, '状态': '已确认'}


def _withdrawn_identity(binding, cited):
    """The general organizer cannot author a binding. Honor a track's own downgrade."""
    previous = binding.get('segment') or {}
    if not previous.get('run') or binding.get('state') != '本段对应' or binding.get('alternatives'):
        return None
    for row in sorted(cited, key=lambda r: (r['captured'], r['id']), reverse=True):
        if row['source'] != '人物':
            continue
        for segment in json.loads(row['meta']).get('segments', ()):
            if (segment.get('to') == row['captured']
                    and all(previous.get(k) == segment.get(k) for k in ('run', 'track', 'start'))):
                if segment.get('identity_pending') and not segment.get('conflict'):
                    return {'state': '本段对应', 'segment': segment, 'reason': '同段人体仍可见，当前身份待核。',
                            'withdrawn_owner': _binding_owner(binding) or binding.get('withdrawn_owner')}
                return None
    return None


def _older_measurement(prior, incoming):
    """A visual batch can end much later than the track it actually cited."""
    old = prior.get('segment') or {}
    new = incoming.get('segment') or {}
    if old.get('to') is None or new.get('to') is None:
        return False
    if new['to'] != old['to']:
        return new['to'] < old['to']
    # Track delivery and the subsequent face match can share the frame
    # timestamp. A batch reusing that frame isn't a second face comparison.
    if any(old.get(k) != new.get(k) for k in ('run', 'start', 'track')):
        return False
    if old.get('identity_pending') and _binding_owner(incoming):
        return incoming.get('direct_at') != new['to']
    return bool(prior.get('direct_at') == old['to'] and new.get('identity_pending'))


def visible_person(row):
    return (row.get('kind') == '人物现况'
            and json.loads(row.get('details') or '{}').get('在场', '可见') == '可见')


def internal_question(row):
    """Only the organizer can reconcile citations, tracks or camera continuity."""
    details = json.loads(row.get('details') or '{}')
    if details.get('仅内部核对') or details.get('候选轨迹段'):
        return True
    text = row.get('text', '')
    # Legacy entries and camera-only questions rewritten by a later settlement.
    return (any(word in text for word in ('所引原句', '对应哪段轨迹', '单独指向一人及其轨迹'))
            or (any(word in text for word in ('画面', '镜头', '可见人体', '背对', '门框', '门内', '人影'))
                and any(word in text for word in ('仍在附近', '是否已离开画面', '是否即', '是否为同一人', '是否就是此前', '是否仍在镜头外', '是否进入门后', '已进入门后'))))


def _conversation_rows(facts):
    """Keep source records intact. Do not count past or unresolved tracks as extra people."""
    confirmed = {_saved_visual_identity(r) for r in facts.values() if r.get('kind') == '人物现况'}
    confirmed.discard('')
    for ref, row in facts.items():
        if row.get('kind') == '疑问' and internal_question(row):
            continue
        if row.get('kind') == '人物现况':
            binding = json.loads(row.get('track_binding') or 'null') or {}
            if (binding.get('segment') or {}).get('identity_pending'):
                # Keep the historical card, but the old label is no longer a
                # positive measurement of the currently visible person.
                row = {**row, 'owner': '画面人物（身份待核）', 'basis': '待核', 'basis_type': '待核'}
            if not _saved_visual_identity(row) and binding.get('state') == '待核':
                if not visible_person(row) and row['owner'] in confirmed:
                    continue
                details = json.loads(row.get('details') or '{}')
                if (row['owner'] in confirmed or
                        details.get('身份') == row['owner'] and not _is_unknown_identity(row['owner'])):
                    # A label guessed in free text is not a newly verified face.
                    row = {**row, 'owner': '画面人物（身份待核）',
                           'details': pack({**details, '身份': '待核'})}
        yield ref, row


def _current_projection(state):
    """Reconcile each visible subject once for the header and the detail view.

    Never compare a person's observation with another person or a newer room.
    Raw versioned cards remain available for citations and historical lookup.
    """
    from .field_live import VISIBLE_SECONDS, segment_key
    live = state.get('live_people') or ()
    by_fact = {p['fact_id']: p for p in live if p.get('fact_id')}
    by_segment = {p['segment_key']: p for p in live if p.get('segment_key')}
    by_owner = {p['object_id']: p for p in live if p.get('object_id')}
    shown, rows = set(), []
    now = state.get('captured_at') or 0
    for ref, row in _conversation_rows(state.get('facts') or {}):
        if row.get('kind') == '人物现况':
            binding = json.loads(row.get('track_binding') or 'null') or {}
            segment = binding.get('segment') or {}
            stamp = max(row.get('last_seen') or 0, row.get('captured') or 0)
            p = (by_owner.get(_binding_owner(binding)) or by_segment.get(segment_key(segment))
                 or by_fact.get(row.get('id')))
            if p and p.get('observed_at', 0) >= stamp:
                # A new measurement supersedes the old card's present-tense
                # description. Don't present both as two different people.
                if (p.get('presence') != json.loads(row.get('details') or '{}').get('在场', '可见')
                        or (p.get('confidence') != '已确认' and _saved_visual_identity(row))
                        or (p.get('speaking') and not visible_person(row))
                        or (p.get('observed_at', 0) > stamp and p.get('source') != '综合整理')):
                    continue
                shown.add(id(p))
            elif stamp >= 1_000_000_000:
                # An expired live measurement must not expose a superseded
                # snapshot as visible or accompanying the user again.
                lifetime = VISIBLE_SECONDS if visible_person(row) else _OFFSCREEN_ROLE_SECONDS
                if now - stamp > lifetime:
                    continue
        rows.append((ref, row))
    extra = [p for p in live if id(p) not in shown and (
        p.get('presence') == '可见' or
        (p.get('confidence') == '已确认' and any(p.get(k) for k in ('speaking', 'companion', 'holding_phone'))))]
    return rows, extra


def has_visible_person(db, subject, session, rows, now):
    """Use the same fresh audience as the reader, without loading images or pending inputs."""
    from . import field_live
    current, extra = _current_projection({
        'facts': {r['id']: r for r in rows if r.get('kind') == '人物现况'},
        'live_people': field_live.read(db, subject, session, now)['people'],
        'captured_at': now,
    })
    return any(visible_person(r) for _, r in current) or any(p.get('presence') == '可见' for p in extra)


def clarity_header(state):
    return _clarity_header(state, *_current_projection(state))


def _place_projection(state, rows):
    """Use the same authority for the headline and the live card, independently of sightlines."""
    confirmed = next((r['owner'] for _, r in rows if r.get('kind') == '地点识别'
                      and not r.get('gap') and not _is_generic_place(r.get('owner'))
                      and (r.get('basis_type') or r.get('basis')) in ('自述', '目击', '识别结果')), '')
    live = state.get('live_space') or {}
    if live.get('location_status') == '视觉暂认':
        home = state.get('stated_place')
        if (confirmed or state.get('stated_room') or live.get('match_invalid')
                or home and home != live.get('home_name')):
            # The camera may still have a newer sighting, even if its place
            # hypothesis conflicts with an explicit identification.
            live = {k:live[k] for k in ('observed_at', 'seen_now', 'seen_before') if k in live}
    return confirmed, live


def _clarity_header(state, rows, live_people):
    facts_rows = [row for _, row in rows]
    watches = state.get('watches') or {}
    confirmed, live_space = _place_projection(state, rows)
    hint = live_space.get('room_category_hint')
    has_live_place = bool(live_space.get('room_name') or hint or live_space.get('home_name')
                          or live_space.get('recorded_home') or live_space.get('seen_now'))
    if not facts_rows and not (state.get('stated_place') or state.get('stated_room')) and not has_live_place and not live_people:
        if watches:
            return f'地点：未知；人物：暂无在场记录；未解疑问：无；留心：{len(watches)}项'
        return ''
    places = [r for r in facts_rows if r.get('kind') == '地点识别']
    if (live_space.get('location_status') == '已确认' and live_space.get('recorded_home')
            and not state.get('stated_place')):
        detail = live_space.get('room_name') or '未命名房间'
        place_text = f"已确认（{detail}，档案归属{live_space['recorded_home']}）"
    elif state.get('stated_room'):
        place_text = '自述确认（' + '，'.join(filter(None, (state.get('stated_place'), state['stated_room']))) + '）'
    elif live_space.get('location_status') == '视觉暂认' and (
            live_space.get('room_name') or hint or (live_space.get('home_name') and not state.get('stated_place'))):
        detail = live_space.get('room_name') or (f'类别可能是{hint}，房名未定' if hint else '未命名房间')
        if live_space.get('home_name') and not state.get('stated_place'):
            detail = f"{live_space['home_name']}·{detail}"
        room = f'视觉暂认（{detail}）'
        place_text = f"自述确认（{state['stated_place']}），{room}" if state.get('stated_place') else room
    elif state.get('stated_place'):
        place_text = f"自述确认（{state['stated_place']}，具体房间未命名）"
    elif live_space.get('location_status') == '已确认' and (live_space.get('home_name') or live_space.get('room_name')):
        parts_p = [p for p in (live_space.get('home_name'), live_space.get('room_name')) if p]
        place_text = f"已确认（{'，'.join(parts_p)}）"
    elif confirmed:
        place_text = '已确认（' + confirmed + '）'
    elif places or any(r.get('kind') in ('所在与所见', '布局与地标') for r in facts_rows) or live_space.get('seen_now'):
        place_text = '待确认'
    else:
        place_text = '未知'
    known, unknown_count, confirmed_owners = [], 0, set()
    for p in live_people:
        if p.get('confidence') == '已确认' and p.get('label'):
            suffix = '' if p.get('presence') == '可见' else '（暂不可见）'
            known.append(p['label'] + suffix)
            if p.get('object_id'):
                confirmed_owners.add(p['object_id'])
        elif p.get('presence') == '可见':
            unknown_count += 1
    for row in facts_rows:
        if not visible_person(row):
            continue
        label = _saved_visual_identity(row)
        binding = json.loads(row.get('track_binding') or 'null') or {}
        if label:
            owner = _binding_owner(binding)
            if owner and owner in confirmed_owners:
                continue
            confirmed_owners.add(owner)
            known.append(label)
        elif (row.get('basis_type', row.get('basis')) != '待核' and not row.get('gap')
              and binding.get('state') != '待核'):
            known.append(row['owner'])
        else:
            unknown_count += 1
    parts = ['、'.join(known[:3])] if known else []
    if unknown_count:
        parts.append(f'{unknown_count}人待核')
    people_text = '，'.join(parts) if parts else '暂无在场记录'
    questions = [r for r in facts_rows if r.get('kind') == '疑问']
    q_text = f'{len(questions)}条' if questions else '无'
    watch_suffix = f'；留心：{len(watches)}项' if watches else ''
    return f'地点：{place_text}；人物：{people_text}；未解疑问：{q_text}{watch_suffix}'


def view(state, limit, *, max_events=None):
    rows, fresher_people = _current_projection(state)
    header = _clarity_header(state, rows, fresher_people)
    watches = state.get('watches') or {}
    grouped = {k: [] for k in COLUMNS}
    for ref, row in rows:
        grouped[COLUMN[row['kind']]].append((ref, row))
    if max_events is not None and len(grouped['近期经过']) > max_events:
        keep_ids = {
            row['id']
            for _, row in sorted(
                grouped['近期经过'],
                key=lambda item: (item[1].get('captured') or 0, item[1].get('id') or 0),
                reverse=True,
            )[:max_events]
        }
        grouped['近期经过'] = [(ref, row) for ref, row in grouped['近期经过'] if row['id'] in keep_ids]
    column_order = (
        ('未解疑问', '所处环境', '现场人物', '关系', '近期经过')
        if grouped['未解疑问']
        else COLUMNS
    )
    live_overlay = {}
    max_space_at = max((r.get('captured') or 0.0 for _, r in rows
                        if r.get('kind') in ('所在与所见', '地点识别')), default=0.0)
    _, live_space = _place_projection(state, rows)
    fresh = (live_space.get('observed_at') or 0.0) > max_space_at
    identified = live_space.get('room_name') or live_space.get('home_name')
    if (live_space.get('recorded_home') or (identified and (fresh or live_space.get('location_status') == '视觉暂认'))
            or fresh and (live_space.get('seen_now') or live_space.get('segment_reason')
                          in ('换场', '观察中断', '视角中断', '明确换房', '否认原地点', '采集重启'))):
        space_card = {'状态': live_space['location_status']} if live_space.get('location_status') else {}
        if live_space.get('home_name'):
            space_card['住宅'] = live_space['home_name']
        elif live_space.get('recorded_home'):
            space_card['档案归属'] = live_space['recorded_home']
        if live_space.get('room_name'):
            space_card['房间'] = live_space['room_name']
        if fresh and live_space.get('seen_now'):
            space_card['眼前所见'] = live_space['seen_now'][:80]
        if fresh and live_space.get('seen_before'):
            space_card['刚才曾见'] = live_space['seen_before'][:60]
        live_overlay['空间'] = space_card
    if fresher_people:
        live_overlay['人物'] = [
            {
                '人物': p.get('label') or '画面人物（身份待核）',
                '在场': p.get('presence', '未知'),
                '确认': p.get('confidence', '待核'),
                **({'持机': p['holding_phone']} if p.get('holding_phone') else {}),
                **({'同行': p['companion']} if p.get('companion') else {}),
                **({'交谈': p['talking_to']} if p.get('talking_to') else {}),
            }
            for p in fresher_people[:4]
        ]
    result = (
        ({'现场清晰度': header} if header else {})
        | ({'实时现场': live_overlay} if live_overlay else {})
        | ({'当前留心事项': watches} if watches else {})
        | {k: {} for k in column_order}
    )
    ordered = [
        (section, ref, describe_fact(row))
        for index in range(max(map(len, grouped.values()), default=0))
        for section in column_order
        for rows in (grouped[section],) if index < len(rows)
        for ref, row in (rows[index],)
    ]
    # Make the facts and their uncertainty visible before spending the same
    # character budget on repeated excerpts of a shared source observation.
    extras = ('最近依据', '细项', '首次实见', '末次实见')
    # Give each nonempty column its first fact. Reserve room for the selected
    # clause on one event and one person before filling the rest of a dense view.
    first_count = sum(bool(rows) for rows in grouped.values())
    for index, (section, ref, fact) in enumerate(ordered):
        result[section][ref] = {k:v for k,v in fact.items() if k not in extras}
        if cost(result) > limit:
            del result[section][ref]
        if index + 1 == first_count:
            for category in ('近期经过', '现场人物'):
                candidate = next(((code, record) for column, code, record in ordered
                                  if column == category and code in result[column]
                                  and isinstance(record.get('最近依据'), list) and record['最近依据']), None)
                if candidate:
                    code, record = candidate
                    result[category][code]['最近依据'] = record['最近依据'][:1]
                    if cost(result) > limit:
                        del result[category][code]['最近依据']
    # A movement or disputed identity needs its own selected clause even when many
    # scene facts share one image. Give each visible fact one quote before adding more.
    proof_order = sorted(ordered, key=lambda entry: (not bool(entry[2].get('缺口')), entry[0] != '近期经过'))
    for section, ref, fact in proof_order:
        proof = fact.get('最近依据')
        if ref not in result[section] or not proof:
            continue
        if '最近依据' in result[section][ref]:
            continue
        value = proof[:1] if isinstance(proof, list) else proof
        result[section][ref]['最近依据'] = value
        if cost(result) > limit:
            del result[section][ref]['最近依据']
    for key in extras:
        for section, ref, fact in ordered:
            if ref in result[section] and key in fact:
                current = result[section][ref]
                previous = current.get(key)
                if previous == fact[key]:
                    continue
                current[key] = fact[key]
                if cost(result) > limit:
                    if previous is None:
                        del current[key]
                    else:
                        current[key] = previous
    return result


def pending_evidence(state):
    from jshi.voice.situation import Evidence
    return {code:Evidence(row['event'], row['at'], related=tuple(row['frames']), visual=True, text=row['text'])
            for code,row in state.get('pending_refs', {}).items()}


def uncovered(state, current_frames=(), *, max_items=8, max_chars=1200, max_age_s=180.0, now=None):
    from datetime import datetime

    result = []
    item_times = []
    latest = None
    for row in state['pending']:
        signature = {k: v for k, v in row.items() if k != '采集'}
        raw_ts = float(row.get('采集') or 0)
        stamp = datetime.fromtimestamp(raw_ts).strftime('%m-%d %H:%M:%S')
        if signature == latest:
            result[-1]['重复采样数'] = result[-1].get('重复采样数', 1) + 1
            result[-1]['末次采集'] = stamp
            item_times[-1] = max(item_times[-1], raw_ts)
        else:
            result.append({**signature, '采集': stamp})
            item_times.append(raw_ts)
            latest = signature
    # Frame numbers share one namespace for this reading, including overlapping track windows.
    numbers = {}
    for item in result:
        bound = state.get('pending_refs', {}).get(item.get('引用'))
        if bound:
            ids = bound['frames']
            item['出处图号'] = [numbers.setdefault(frame,len(numbers)+1) for frame in ids]
            if current_frames and not set(current_frames).isdisjoint(ids):
                item['与本轮视觉依据共用原图'] = True
    if not result:
        return result
    # 1) Freshness constraint (TTL): drop stale pending visual observations older than max_age_s,
    #    while always preserving items sharing current_frames or pending slow-review disputes.
    if max_age_s is not None:
        latest_ts = max(item_times, default=0.0)
        if now is not None:
            ref_ts = float(now)
        elif (state.get('captured_at') is not None and latest_ts >= 1_000_000_000
              and 0 <= float(state['captured_at']) - latest_ts < 86400 * 30):
            ref_ts = max(float(state['captured_at']), latest_ts)
        else:
            ref_ts = latest_ts
        fresh_pairs = [
            (item, ts) for item, ts in zip(result, item_times)
            if (ref_ts - ts) <= max_age_s
            or item.get('与本轮视觉依据共用原图')
            or item.get('状态') == '待慢思考复核'
        ]
        result = [item for item, _ in fresh_pairs]
        item_times = [ts for _, ts in fresh_pairs]
        if not result:
            return []
    # 1.5) Visual recency collapse: fast/slow thinking only reads visuals NEWER than T_field (as_of):
    #      latest 1 slow look + latest 1 quick look AFTER that slow look + latest 1 person track.
    #      Always preserve slow-review disputes and items sharing current_frames.
    field_as_of = float(state.get('as_of') or 0.0)
    visual_sources = ('快看', '慢看', '人物', '固定场景')
    eligible_indices = []
    for i, (item, ts) in enumerate(zip(result, item_times)):
        protected = item.get('状态') == '待慢思考复核' or item.get('与本轮视觉依据共用原图')
        src = item.get('来源')
        if not protected and src in visual_sources and field_as_of > 0 and ts <= field_as_of:
            continue
        eligible_indices.append(i)
    latest_slow_ts = max(
        (item_times[i] for i in eligible_indices if result[i].get('来源') == '慢看'),
        default=None,
    )
    latest_track_idx = max(
        (i for i in eligible_indices if result[i].get('来源') == '人物'),
        default=None,
    )
    post_slow_quick = [
        i for i in eligible_indices
        if result[i].get('来源') == '快看'
        and (latest_slow_ts is None or item_times[i] >= latest_slow_ts)
    ]
    keep_quick_idx = set(post_slow_quick[-1:])
    collapsed = []
    for i in eligible_indices:
        item = result[i]
        ts = item_times[i]
        protected = item.get('状态') == '待慢思考复核' or item.get('与本轮视觉依据共用原图')
        if not protected:
            src = item.get('来源')
            if src == '慢看' and latest_slow_ts is not None and ts < latest_slow_ts:
                continue
            if src == '快看' and i not in keep_quick_idx:
                continue
            if src == '人物' and latest_track_idx is not None and i != latest_track_idx:
                continue
        collapsed.append(item)
    result = collapsed
    if not result:
        return []
    # 2) Character & item count budget: keep high-priority and newest entries within max_chars.
    if len(result) > max_items or len(pack(result)) > max_chars:
        chosen_idx = []
        used = 0
        order = sorted(
            range(len(result)),
            key=lambda i: (
                2 if result[i].get('状态') == '待慢思考复核' else 1 if result[i].get('与本轮视觉依据共用原图') else 0,
                i,
            ),
            reverse=True,
        )
        for idx in order:
            if len(chosen_idx) >= max_items:
                break
            entry = result[idx]
            size = len(pack(entry))
            if size > max_chars and isinstance(entry.get('线索'), str) and len(entry['线索']) > 120:
                entry = {**entry, '线索': entry['线索'][:120] + '…'}
                result[idx] = entry
                size = len(pack(entry))
            if chosen_idx and used + size > max_chars:
                continue
            chosen_idx.append(idx)
            used += size
        result = [result[i] for i in sorted(chosen_idx)]
    return result


def questions(state, previous, limit):
    shown = view(state, limit)['未解疑问']
    rows = {key: state['facts'][key] for key in shown}
    return {
        **previous,
        'refs': {key: r['id'] for key, r in rows.items()},
        'versions': {r['id']: r['version'] for r in rows.values()},
        'targets_by_ref': {},
        'ask_guard': (),
        'context': {
            key: {
                '疑问': r['text'],
                '对象': r['owner'],
                '缺口': r['gap'],
                '状态': r.get('question_state', '待弄清'),
            }
            for key, r in rows.items()
        },
    }


_GENERIC_PLACE_RE = re.compile(
    r'^(?:.*(?:男性|女性|男子|女子|人物|近景|的室内|白墙室内(?:空间)?|室内空间|室内房间|室内场所|未知房间|未命名地点|所在位置待确认)|(?:带|有).{1,16}室内)$'
)
_GENERIC_PLACES = frozenset({
    '白墙室内空间', '白墙室内', '室内空间', '室内房间', '室内近景', '室内场所',
    '深色短发成年男性', '匿名熟悉男性', '短发男性', '男性', '女性', '人物',
})


def _is_generic_place(name):
    cleaned = (name or '').strip()
    return not cleaned or cleaned in _GENERIC_PLACES or bool(_GENERIC_PLACE_RE.match(cleaned))


_UNKNOWN_ID_TOKENS = (
    '未知', '待核', '待确认', '陌生', '未认准', '存疑', '冲突',
    '不确定', '未定', '访客', '成年', '男性', '女性', '男子',
    '女子', '人物', '男士', '女士', '熟悉',
)
_SPEAKER_ATTRIBUTION_TOKENS = ('说话人', '同一性', '谁说的', '声音归属', '声纹')
_CHILD_TOKENS = ('男孩', '女孩', '男童', '女童', '小孩', '儿童', '幼童', '少年', '少女', '宝宝', '孩子')
_FEMALE_ADULT_TOKENS = ('女性', '女子', '女士', '女人', '妈妈', '母亲', '阿姨', '大姐', '姑娘')
_MALE_ADULT_TOKENS = ('男性', '男子', '男士', '男人', '胡茬', '小胡', '胡须', '爸爸', '父亲', '大叔', '小伙')
_IDENTITY_QUESTION_TOKENS = ('称呼', '姓名', '怎么叫', '同一人', '是谁', '名字', '认准')
_ASCII_NAME_RE = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_-]{1,23}(?![A-Za-z0-9_])')
_ZH_NAME_RE = re.compile(r'(?:倾向|疑似|自报(?:名为)?|名为|确认(?:为|是)?|即)([\u4e00-\u9fff]{2,4})')
_JARGON_NOISE_RE = re.compile(
    r'(?:(?:画面)?[^\s，。；、]*位置框\s*\[[^\]]*\](?:的)?|距末见\s*[0-9.]+\s*秒(?:左右)?(?:，|。|；)?|(?:轨迹\s*)?T\d+(?:、T\d+)*(?:\s*与|\s*和|\s*人物)?)'
)


def _is_unknown_identity(text):
    cleaned = (text or '').strip()
    return not cleaned or any(tok in cleaned for tok in _UNKNOWN_ID_TOKENS)


def _coarse_person_group(owner='', text='', details=None):
    merged = ' '.join((owner or '', text or '', (details or {}).get('身份', '') if isinstance(details, dict) else ''))
    if any(tok in merged for tok in _CHILD_TOKENS):
        return 'child'
    female = any(tok in merged for tok in _FEMALE_ADULT_TOKENS) or bool(re.search(r'(?<!男)女(?![男])', merged))
    male = any(tok in merged for tok in _MALE_ADULT_TOKENS) or bool(re.search(r'(?<!女)男(?![女])', merged))
    if female and not male:
        return 'female_adult'
    if male and not female:
        return 'male_adult'
    return ''


def _identity_cues(details=None, track_binding=None, text='', owner=''):
    cues = set()
    seg = (track_binding or {}).get('segment') or {}
    if isinstance(seg, dict) and seg.get('confirmed_owner'):
        cues.add(str(seg['confirmed_owner']).strip().lower())
    id_text = (details or {}).get('身份', '') if isinstance(details, dict) else ''
    visual = (details or {}).get('视觉身份') if isinstance(details, dict) else None
    visual_name = visual.get('称呼', '') if isinstance(visual, dict) else ''
    scan = ' '.join((id_text, str(visual_name or ''), owner or '', text or ''))
    for tok in _ASCII_NAME_RE.findall(scan):
        low = tok.lower()
        if low not in {'unknown', 'none', 'null'} and not re.fullmatch(r'[tfmqes]\d+', low):
            cues.add(low)
    for m in _ZH_NAME_RE.finditer(id_text):
        cand = m.group(1)
        if cand and not _is_unknown_identity(cand) and not any(tok in cand for tok in ('不知', '尚未', '未确认', '怎样', '怎么', '熟悉')):
            cues.add(cand)
    return cues


def _sanitize_question_text(text):
    cleaned = (text or '').strip()
    if not cleaned or ('位置框' not in cleaned and '距末见' not in cleaned and not re.search(r'T\d+', cleaned)):
        return cleaned
    stripped = _JARGON_NOISE_RE.sub('', cleaned)
    stripped = re.sub(r'[，,]{2,}', '，', stripped)
    stripped = re.sub(r'[、]{2,}', '、', stripped)
    stripped = re.sub(r'^[，,、；;。\s]+', '', stripped)
    stripped = re.sub(r'^(?:人物(?:与)?|该)\s*[，,]*\s*', '', stripped).strip()
    return stripped or cleaned


def _appearance_conflict(current, item):
    old = _coarse_person_group(current['owner'], current['text'], json.loads(current['details'] or '{}'))
    new = _coarse_person_group(item['对象'], item['内容'], item.get('细项') or {})
    return bool(old and new and old != new)


def _visual_segments(rows):
    for row in rows:
        meta = json.loads(row['meta'])
        yield from meta.get('segments') or (meta.get('aligned_path') or {}).get('segments', ())


def _camera_check(db, subject, session, item, cited, labels, stamp):
    """Fold a camera-only comparison on the same body, never a speaker question."""
    if not all(r['source'] in ('快看', '慢看', '人物') for r in cited):
        return ''
    segments = list(_visual_segments(cited))
    detail = item['细项']
    if detail.get('仅内部核对') and not detail.get('候选轨迹段') and not segments:
        # A failed grounding of an old person on an empty view is kept in
        # the input receipt. It offers no new target to investigate.
        if item.get('选中原句') and not any(item['对象'] in q['原句'] for q in item['选中原句']):
            return '原观察未对应当前人物或轨迹，保留引文待核'
    def camera_only(text, gap):
        return (any(t in text for t in ('同一人', '是否就是此前', '是否为先前'))
                and not any(t in text + gap for t in (*_SPEAKER_ATTRIBUTION_TOKENS,
                                                      '发言人', '说话的人', '照片', '视频里')))

    text = item['内容']
    if not segments or not camera_only(text, item.get('缺口', '')):
        return ''
    names = [oid for oid, name in labels.items() if name and name in text]
    if len(names) != 1:
        return ''
    owner, = names
    identity = {k: segments[0].get(k) for k in ('run', 'track', 'start')}
    def compatible(seg):
        return (not seg.get('conflict') and all(seg.get(k) == v for k, v in identity.items())
                and all(not seg.get(k) or seg[k] == owner for k in ('confirmed_owner', 'candidate_owner')))

    if not identity['run'] or None in identity.values() or not all(map(compatible, segments)):
        return ''
    if all(seg.get('confirmed_owner') == owner and not seg.get('identity_pending') for seg in segments):
        return '引用的同一段轨迹已有对应人脸确认'
    # A closed question can be re-raised by a different observer just a few
    # seconds later. Only suppress it while the *same* unresolved track lasts.
    for row in db.execute(
        """select text, gap, sources from field_facts where subject=? and session=? and kind='疑问'
           and active=0 and captured between ? and ? order by captured desc limit 12""",
        (subject, session, stamp - 60, stamp),
    ):
        if labels[owner] not in row['text'] or not camera_only(row['text'], row['gap']):
            continue
        previous = list(db.execute(
            'select source,meta from field_inputs where subject=? and session=? and id in '
            '(select value from json_each(?))', (subject, session, row['sources'])))
        if not all(r['source'] in ('快看', '慢看', '人物') for r in previous):
            continue
        prior = list(_visual_segments(previous))
        if (any(seg.get('candidate_owner') for seg in segments)
                and not any(seg.get('candidate_owner') or seg.get('confirmed_owner') for seg in prior)):
            continue
        if prior and all(map(compatible, prior)):
            return '同段同一人物的归属疑问已处理，未出现新的身份依据'
    return ''


def _find_matching_person(db, subject, session, item, cited):
    track_binding = item.get('轨迹对应') or {}
    if track_binding.get('candidate_only'):
        # The sole subject in a new interval may resemble the earlier one.
        # It is a fresh provisional observation, not evidence tying their events.
        return None
    track_conflict = bool((track_binding.get('segment') or {}).get('conflict'))
    multi_cue = any(
        tok in (item.get('内容') or '') or tok in (item.get('对象') or '')
        or any(tok in (r.get('text') or '') for r in cited)
        for tok in ('两人', '二人', '多人', '另一人', '第二人', '两位', '几人', '几个人', '另一个')
    )
    track_counts = [
        len([t for t in json.loads(r.get('meta') or '{}').get('tracks', []) if t.get('presence') == 'present'])
        for r in cited
        if json.loads(r.get('meta') or '{}').get('tracks')
    ]
    owner = item['对象'].strip()
    new_details = item.get('细项') or {}
    new_id = (new_details.get('身份') or '').strip()
    new_group = _coarse_person_group(owner, item.get('内容', ''), new_details)
    active_people = db.execute(
        "select * from field_facts where subject=? and session=? and kind='人物现况' and active=1 "
        "order by captured desc, id desc",
        (subject, session),
    ).fetchall()
    bound = _binding_owner(track_binding)
    if bound and not track_conflict:
        for old_person in active_people:
            try:
                old_binding = json.loads(old_person['track_binding'] or 'null') or {}
            except (TypeError, ValueError):
                old_binding = {}
            if _binding_owner(old_binding) != bound:
                continue
            # A coarse appearance estimate cannot split the same confirmed object.
            return old_person
    # A frame can contain several people without making a specific, stable
    # tracker interval ambiguous. Never use a bare track number across cuts.
    segment = track_binding.get('segment') or {}
    if (segment.get('run') and segment.get('track') is not None and segment.get('start') is not None
            and not (track_conflict or segment.get('identity_pending') or track_binding.get('local_hidden'))):
        for old_person in active_people:
            prior = json.loads(old_person['track_binding'] or 'null') or {}
            other = prior.get('segment') or {}
            if (not any(prior.get(k) for k in ('local_hidden', 'withdrawn_owner', 'candidate_only'))
                    and not (other.get('conflict') or other.get('identity_pending'))
                    and all(other.get(k) == segment[k] for k in ('run', 'track', 'start'))
                    and not _binding_owner(prior) and not _saved_visual_identity(dict(old_person))):
                return old_person
    if multi_cue or (track_counts and max(track_counts) >= 2):
        return None
    # A speaker or an introduced person need not be the only visible person.
    # The organizer can still select a specific old card by its reference.
    if any(r['source'] == '交谈陈述' for r in cited):
        return None
    new_cues = _identity_cues(new_details, track_binding, item.get('内容', ''), owner)
    compatible = []
    for old_person in active_people:
        old_details = json.loads(old_person['details'] or '{}')
        old_id = (old_details.get('身份') or '').strip()
        if not _is_unknown_identity(old_id) and not _is_unknown_identity(new_id) and old_id != new_id:
            continue
        old_group = _coarse_person_group(old_person['owner'], old_person['text'], old_details)
        if old_group and new_group and old_group != new_group:
            continue
        old_tb = json.loads(old_person['track_binding'] or 'null') or {}
        if old_tb.get('local_hidden'):
            continue
        if old_tb.get('candidate_only'):
            # A later visual description can enrich this interval, but
            # cannot join a different one by matching its provisional name.
            segment = track_binding.get('segment') or {}
            previous = old_tb.get('segment') or {}
            if any(segment.get(k) != previous.get(k) for k in ('run', 'track', 'start')):
                continue
        if bound and _binding_owner(old_tb) and _binding_owner(old_tb) != bound:
            continue
        # field_visual intentionally detaches an unverified new segment. Do not
        # reattach it just because only one named card happens to be visible.
        if not bound and (_binding_owner(old_tb) or old_tb.get('withdrawn_owner')
                          or _saved_visual_identity(dict(old_person))):
            segment = track_binding.get('segment')
            previous = old_tb.get('segment') or {}
            if (segment and (previous or track_binding.get('state') == '待核')
                    and any(segment.get(k) != previous.get(k) for k in ('run', 'track', 'start'))):
                continue
        old_cues = _identity_cues(old_details, old_tb, old_person['text'], old_person['owner'])
        compatible.append((old_person, old_details, old_group, old_cues & new_cues))
    if not compatible:
        return None
    # Preserve anonymous crossing split when track_conflict=True (e.g. unknown tracks across windows).
    # Allow merging when a concrete candidate/confirmed identity cue bridges the cards.
    if track_conflict:
        cue_matches = [row for row, _, _, shared in compatible if shared]
        for row in cue_matches:
            if row['owner'] == owner:
                return row
        visible_cue = [row for row, det, _, shared in compatible if shared and det.get('在场', '可见') == '可见']
        return visible_cue[0] if len(visible_cue) == 1 else (cue_matches[0] if len(cue_matches) == 1 else None)
    for row, _, _, _ in compatible:
        if row['owner'] == owner:
            return row
    cue_matches = [row for row, det, _, shared in compatible if shared and det.get('在场', '可见') == '可见']
    if len(cue_matches) == 1:
        return cue_matches[0]
    if (len(active_people) == 1 and len(compatible) == 1
            and compatible[0][1].get('在场', '可见') == '可见'
            and new_details.get('在场', '可见') == '可见'):
        return compatible[0][0]
    if new_group and new_details.get('在场', '可见') == '可见':
        group_matches = [
            row for row, det, grp, _ in compatible
            if grp == new_group and det.get('在场', '可见') == '可见'
        ]
        if len(group_matches) == 1:
            return group_matches[0]
    return None


def _find_matching_question(db, subject, session, item):
    owner = item['对象'].strip()
    q_text = item['内容'].strip()
    active_questions = db.execute(
        "select * from field_facts where subject=? and session=? and kind='疑问' and active=1 "
        "order by captured desc, id desc",
        (subject, session),
    ).fetchall()
    internal = internal_question({'text': q_text, 'details': pack(item.get('细项') or {})})
    active_questions = [row for row in active_questions if internal_question(dict(row)) == internal]
    for row in active_questions:
        if owner and row['owner'] == owner:
            return row
    is_id_q = any(tok in q_text for tok in _IDENTITY_QUESTION_TOKENS)
    if not is_id_q:
        return None
    new_cues = _identity_cues({}, None, q_text, owner)
    new_group = _coarse_person_group(owner, q_text)
    for row in active_questions:
        old_text = row['text'] or ''
        if not any(tok in old_text for tok in _IDENTITY_QUESTION_TOKENS):
            continue
        old_group = _coarse_person_group(row['owner'], old_text)
        if old_group and new_group and old_group != new_group:
            continue
        old_cues = _identity_cues({}, None, old_text, row['owner'])
        if (old_cues & new_cues) or (old_group and old_group == new_group):
            return row
    return None


def only_track_number(owner):
    return re.fullmatch(r'(?:T\d+|轨迹\s*T?\d+)', owner.strip(), re.IGNORECASE) is not None


_AGENT_TURN = re.compile(r'^匠石(?:回复|说|对)')
_DIALOGUE_SOURCES = frozenset({'交谈陈述', '交谈', '快思考', '慢思考', '慢思考复核'})
_SKIP_OWNER_LABELS = frozenset({'本句已确认发言人', '已确认发言人', '已确认人物', '未命名的说话人'})


def speaker_label(label, owner):
    name = ' '.join((label or '').split())
    if (not name or name in _SKIP_OWNER_LABELS or name.startswith(('input:', 'OBJ-'))
            or name == owner and len(owner) >= 24):
        return ''
    return name[:64]


def statement_speaker(meta):
    """Read this statement's speaker, never a person observed in a frame."""
    owner = meta.get('speaker_object') or ''
    if not owner and 'speaker_status' not in meta:
        # Older 现场陈述 rows explicitly marked the speaker in owners.
        owners = meta.get('owners') or {}
        if len(owners) == 1 and next(iter(owners.values())) == '本句已确认发言人':
            owner = next(iter(owners))
    elif meta.get('speaker_status') not in ('recognized', 'confirmed', 'introduced'):
        return ''
    return '' if owner.startswith('input:') else owner


def speaker_words(row):
    """Read the human side of a turn. Legacy rows combined both sides in one string."""
    text = (row['text'] or '').strip()
    if _AGENT_TURN.match(text):
        return ''
    meta = json.loads(row['meta'] or '{}')
    if 'speaker_words' in meta:
        words = meta['speaker_words']
        return words if words and text.partition('说：')[2].startswith(words) else ''
    text = re.split(r'[；;\n]\s*匠石回复：', text, maxsplit=1)[0].strip()
    if text.startswith('自述：'):
        return text[3:].strip()
    who, separator, words = text.partition('说：')
    return words.removeprefix(who + '：').strip() if separator else text


def source_description(row):
    return speaker_words(row) if row['source'] == '交谈陈述' else row['text']


def _ground_dialogue_change(item, cited, origin):
    """Bind an asserted change to words spoken by the cited person, before any write."""
    statements = [row for row in cited if row['source'] == '交谈陈述']
    if not statements:
        return item
    observed = any(row['source'] not in _DIALOGUE_SOURCES for row in cited)
    if not observed and not any(speaker_words(row) for row in statements):
        return None
    if item['类别'] in ('人物现况', '关系'):
        # A question or an assistant answer alone cannot rewrite a visual identity.
        if not observed and item.get('原话作用') == '提问或其他':
            return None
        return item
    quote = (item.get('对方原话') or '').strip()
    role = item.get('原话作用')
    if not quote and not role:
        if ('原话作用' not in item and all('匠石回复：' not in row['text'] for row in statements)):
            return item  # Older internal actions, with no assistant words in the evidence.
        if observed and item['依据性质'] != '自述':
            return item  # An independent observation can still carry a change.
        # Internal handoffs and legacy callers may already supply an exact source quote.
        if '原话作用' not in item and any(
                q.get('input') == row['id'] and q.get('原句') and q['原句'] in speaker_words(row)
                for q in item.get('选中原句', ()) for row in statements):
            return item
    if not quote or role not in ('说明或确认', '纠正或否认'):
        return None
    matches = [row for row in statements if quote in speaker_words(row)]
    if origin['source'] == '交谈陈述':
        matches = [row for row in matches if row['id'] == origin['id']]
    if len(matches) != 1:
        return None
    row = matches[0]
    if not observed and item['类别'] == '经过' and item.get('操作') not in ('撤回', '已解决'):
        # Do not let an unresolved statement re-enter through an event and
        # turn into a permanent personal memory. Another, independently
        # quoted clause from the same utterance can still stand on its own.
        decision = json.loads(row['meta']).get('place_decision') or {}
        if decision.get('pending') and quote in decision.get('quote', ''):
            return None
    proof = {'input': row['id'], '来源': row['source'], '采集': row['captured'], '原句': quote}
    return {**item, '选中原句': [proof]}


def _check_statement_owner(item, target, cited, labels):
    """Only enforce self-reports. A person merely mentioned need not be speaking."""
    if (item['类别'] not in ('人物现况', '经过') or item.get('称呼来源') == '他人介绍'
            or item['操作'] in ('撤回', '已解决')
            or item['依据性质'] != '自述' and item.get('称呼来源') != '自述'):
        return
    spoken = [r for r in cited if r['source'] == '交谈陈述' and speaker_words(r)]
    owners = {statement_speaker(json.loads(r['meta'])) for r in spoken}
    if len(owners) != 1 or not (speaker := next(iter(owners))):
        return
    bound = _binding_owner(json.loads(target.get('track_binding') or 'null')) if target else ''
    if bound:
        if bound != speaker:
            raise ValueError('发言人与该人物已确认的视觉身份不同，不能写作该人物的自述。')
        return
    # Exact, unambiguous structured identities only. Names in free text may
    # belong to someone being discussed or quoted.
    names = [item.get('对象'), (item.get('细项') or {}).get('身份')]
    if target and item['类别'] == '人物现况':
        names.append(_saved_visual_identity(dict(target)))
    for name in names:
        matches = {oid for oid, label in labels.items() if label == name}
        if len(matches) == 1 and speaker not in matches:
            raise ValueError('自述的对象与本句已确认发言人不一致。提到别人不等于别人发言。')


def _session_visual_labels(db, subject, session, labels):
    """Recover object-id to name mappings already seen in this session."""
    recovered = {
        owner: name.strip()
        for owner, name in (labels or {}).items()
        if owner and isinstance(name, str) and name.strip() and name.strip() not in _SKIP_OWNER_LABELS
    }
    rows = db.execute(
        """select json_extract(meta,'$.owners') as owners from field_inputs
           where subject=? and session=? and json_valid(meta)
           and json_type(meta,'$.owners')='object' order by captured desc,id desc""",
        (subject, session),
    )
    for row in rows:
        owners = json.loads(row['owners'])
        for owner, name in owners.items():
            if not owner or not isinstance(name, str) or owner in recovered:
                continue
            name = name.strip()
            if name and name not in _SKIP_OWNER_LABELS:
                recovered[owner] = name
    people = db.execute(
        "select details, track_binding from field_facts where subject=? and session=? and kind='人物现况'",
        (subject, session),
    ).fetchall()
    for row in people:
        try:
            details = json.loads(row['details'] or '{}')
            binding = json.loads(row['track_binding'] or 'null') or {}
        except (TypeError, ValueError):
            continue
        visual = details.get('视觉身份') if isinstance(details, dict) else None
        name = visual.get('称呼', '').strip() if isinstance(visual, dict) and visual.get('状态') == '已确认' else ''
        owner = ''
        if isinstance(binding, dict):
            owner = binding.get('visual_owner') or ''
            if not owner and binding.get('state') == '本段对应':
                owner = (binding.get('segment') or {}).get('confirmed_owner') or ''
        if owner and name and owner not in recovered:
            recovered[owner] = name
    return recovered


def _turn_sides(text):
    text = (text or '').strip()
    if _AGENT_TURN.match(text):
        return [], [text]
    parts = re.split(r'[；;\n]\s*(?=匠石(?:回复|说|对))', text, maxsplit=1)
    return [parts[0]] if parts[0] else [], parts[1:]


def _quoted_in(snippet, parts):
    snippet = (snippet or '').strip()
    return bool(snippet) and any(snippet in part or part in snippet for part in parts)


def _agent_speech_only(cited, quotes):
    """The cited speech is only what 匠石 already said, not the other person's words."""
    dialogue = [row for row in cited if row.get('source') in _DIALOGUE_SOURCES]
    if not dialogue or any(row.get('source') not in _DIALOGUE_SOURCES | {'人物'} for row in cited):
        return False
    others, agent = [], []
    for row in dialogue:
        left, right = _turn_sides(row.get('text') or '')
        if row.get('source') == '交谈陈述':
            words = speaker_words(row)
            left = [words] if words else []
        others.extend(left)
        agent.extend(right)
    if not agent:
        return False
    snippets = [q.get('原句', '') for q in quotes if isinstance(q, dict) and q.get('原句')]
    if not snippets:
        return not others
    return all(_quoted_in(snippet, agent) and not _quoted_in(snippet, others) for snippet in snippets)


_BOILERPLATE = re.compile(
    r'(?:此事|此为)交谈陈述[，,][^。]*。?|不改变(?:此前)?(?:可见动作与)?在场状态。?|画外仅闻声。?'
)
_PLACE_NOUN = re.compile(r'我家|我们家|的家|客厅|书房|卧室|厨房|办公室|洗手间|卫生间|商场|商店|超市')
_NOT_THIS_PLACE = ('我家那边', '跟我家', '像我家', '不指当前')


_PERSON_DESCRIPTION = re.compile(
    r'(?:身穿|身着|穿着|黑色短发|短黑发|留有胡|身披|微张|嘴唇|胡茬|穿[^，。；]{1,14}的(?:人|男|女)|'
    r'(?:男子|女子|男性|女性|人物|男孩|女孩|黑衣人).{0,16}(?:镜头|头发|脸|外套|衣服)|'
    r'(?:有人|一人).{0,12}(?:镜头|站立|坐着))'
)


def _place_description(text):
    """Keep the quoted source intact, split off human observations in the place summary."""
    sentences = []
    for clause in re.split(r'(?<=[。；])', text):
        clause = clause.strip()
        if not clause:
            continue
        if _PERSON_DESCRIPTION.search(clause):
            parts = re.split(r'[，,]', clause)
            clause = '，'.join(p for p in parts if not _PERSON_DESCRIPTION.search(p))
        if clause.rstrip('。；') and clause.rstrip('。；') not in {s.rstrip('。；') for s in sentences}:
            sentences.append(clause)
    return ''.join(sentences).rstrip('；')


def _ground_scene_text(item, cited):
    """No unsupported elaboration from a comparison photo in an eyewitness update."""
    text = _place_description(item['内容'])
    if item.get('依据性质') != '目击':
        return text
    from .place_segments import fixed_seen
    sources = {r['id']: (fixed_seen(r['text'], json.loads(r['meta'])) if r['source'] == '固定场景' and 'meta' in r.keys()
                         else r['text']) for r in cited if r['source'] in ('快看','慢看','固定场景')}
    excerpts = [q['原句'] for q in item.get('选中原句', ())
                if q.get('原句') and q['原句'] in sources.get(q.get('input'), '')]
    if not excerpts:
        if not sources:
            return text
        # An omitted or unverified quote cannot authorize a room-sized expansion.
        excerpts = [s for s in sources.values() if s]
        if not excerpts:
            return ''
    # Keep paraphrases, but fall back to the cited observation when extra clauses
    # have no lexical grounding. Do not copy the room from an old full snapshot.
    evidence = ''.join(excerpts)
    for part in re.split(r'[，。；、,]', text):
        # One shared prefix cannot support additional objects in the same clause.
        if (len(part) >= 4 and not any(part[i:i+2] in evidence for i in range(len(part)-1))
                or item.get('类别', '所在与所见') == '所在与所见'
                and any(x not in evidence and y not in evidence for x, y in zip(part, part[1:]))):
            return _place_description(evidence)[:260]
    if len(text) > len(evidence) * 1.5 + 8:
        return _place_description(evidence)[:260]
    return text


def _append_place(original, addition):
    # A model sometimes repeats the existing description before the actual
    # addition. Only collapse a restatement if all the original detail survives.
    def core(s):
        return re.sub(r'[，。；、, ]|室内为?', '', s.replace('可复见','有').replace('可见','有').replace('与','和'))
    previous = _place_description(original)
    parts = [s for s in re.split(r'[。；]', _place_description(addition)) if s]
    for part in parts:
        if core(part) and core(part) in core(previous):
            continue
        previous = previous.rstrip('。') + ('。' if previous else '') + part + '。'
    return previous


def _clean_fact_text(text):
    cleaned = _sanitize_question_text(text)
    cleaned = _BOILERPLATE.sub('', cleaned)
    return re.sub(r'[，,]{2,}', '，', cleaned).strip('，, ') or (text or '').strip()


def _quote_already_used(db, subject, session, quotes):
    snippets = [(q.get('原句') or '').strip() for q in quotes if isinstance(q, dict)]
    snippets = [s for s in snippets if len(s) >= 4]
    if not snippets:
        return None
    for row in db.execute(
        "select id, owner, selected_quotes from field_facts where subject=? and session=? and active=1",
        (subject, session),
    ):
        try:
            previous = json.loads(row['selected_quotes'] or '[]')
        except (TypeError, ValueError):
            continue
        for snippet in snippets:
            for quote in previous:
                old = (quote.get('原句') or '').strip() if isinstance(quote, dict) else ''
                if old and (snippet in old or old in snippet):
                    return row['id'], row['owner']
    return None


def _place_gap_conflicts(db, subject, session, item):
    if item.get('类别') != '地点识别':
        return False
    gap = item.get('缺口') or ''
    if not any(tok in gap for tok in ('未提供', '未明确', '无具体地名', '仍未', '未给出')):
        return False
    text = (item.get('内容') or '') + gap
    if any(tok in text for tok in _NOT_THIS_PLACE):
        return False
    for row in db.execute(
        "select text,meta from field_inputs where subject=? and session=? and source='交谈陈述'",
        (subject, session),
    ):
        spoken = speaker_words(row)
        if any(tok in spoken for tok in _NOT_THIS_PLACE):
            continue
        if _PLACE_NOUN.search(spoken):
            return True
    return False


def _remember_identity_claim(db, subject, session, fact_id, item, cited=()):
    source = (item.get('称呼来源') or '').strip()
    name = (item.get('称呼') or '').strip()
    if source not in ('自述', '他人介绍') or not name:
        return
    if item.get('类别') not in ('人物现况', '地点识别'):
        return
    # Keep the observed fact, but neither a visual identity nor our own reply
    # can supply a self-report or introduction. The speaker may still be unknown.
    speech = []
    for row in cited:
        if row['source'] != '交谈陈述':
            continue
        if speaker_words(row):
            speech.append(row)
    if not speech:
        return
    if item.get('类别') == '人物现况':
        # Never synthesize a self-report or third-party name claim from a
        # greeting or unrelated sentence (e.g. "哈喽，匠石") when the claimed
        # name does not actually appear in the cited spoken words.
        needle = name.casefold()
        named = [r for r in speech if needle in speaker_words(r).casefold()]
        if not named:
            return
        if source == '他人介绍':
            # A later comment about the child does not supply a second name
            # or replace the identity of the actual introducer.
            speech = named
    speech.sort(key=lambda row: (dict(row).get('captured', 0), row['id']))
    now = time()
    if len(speech) == 1:
        meta = json.loads(speech[0]['meta'])
        evidence = {'input': speech[0]['id']}
        if speaker := statement_speaker(meta):
            evidence.update(speaker_status=meta.get('speaker_status') or 'confirmed', speaker_object=speaker)
    else:
        evidence = {'inputs': [row['id'] for row in speech]}
        if source == '他人介绍' and item['类别'] == '人物现况':
            speakers = {statement_speaker(json.loads(row['meta'])) for row in speech}
            if len(speakers) != 1:
                return
            if speaker := next(iter(speakers)):
                evidence.update(speaker_object=speaker, speaker_status=json.loads(speech[-1]['meta']).get('speaker_status') or 'confirmed')
    units = []
    if item['类别'] == '地点识别':
        if any(json.loads(r['meta']).get('place_decision') for r in speech):
            return  # Same words already handled or explicitly deferred by grounded place processing.
        from .field_places import current_visit, home_statement
        visit = current_visit(db, subject, session, max(dict(r).get('captured', 0) for r in speech))
        if visit and any(home_statement(speaker_words(r)) for r in speech) and name in ('我家','家',visit['home_name']):
            return  # Already recorded against the speaker; do not create a second home.
        if visit and (visit['conflict'] or name == visit['room_name']):
            return
        if visit and visit['room']:
            units.append({'id': visit['room'], 'name': visit['room_name'] or '本场未命名房间'})
    kind = 'person' if item['类别'] == '人物现况' else 'place'
    # One introduction can be cited by several facts or replayed after a
    # verdict. Neither creates another independent source of confirmation.
    if db.execute("""select 1 from field_identity_claims where subject=? and session=?
        and kind=? and name=? and evidence=? and place_units=? limit 1""",
        (subject, session, kind, name, pack(evidence), pack(units))).fetchone():
        return
    existing = db.execute(
        """select id,evidence,place_units from field_identity_claims
           where subject=? and session=? and fact=? and name=? and status='pending'""",
        (subject, session, fact_id, name),
    ).fetchone()
    if existing:
        prior = json.loads(existing['evidence'])
        refs = prior.get('inputs') or [prior.get('input')]
        latest = db.execute("""select captured,id from field_inputs where subject=? and session=?
            and id in (select value from json_each(?)) order by captured desc,id desc limit 1""",
            (subject, session, pack(refs))).fetchone()
        if latest:
            tip = (dict(speech[-1]).get('captured', 0), speech[-1]['id'])
            if tuple(latest) > tip or (tuple(latest) == tip and existing['place_units'] == pack(units)
                                       and ('inputs' in prior or 'inputs' in evidence)):
                return  # Reordering or regrouping prior words adds no evidence.
        db.execute("""update field_identity_claims set source=?,name_kind=?,introducer=?,evidence=?,
                      place_units=?,updated=? where id=?""",
                   (source, (item.get('称呼性质') or '').strip(), (item.get('介绍人') or '').strip(),
                    pack(evidence), pack(units), now, existing['id']))
        return
    db.execute(
        '''insert into field_identity_claims(subject,session,kind,fact,name,name_kind,source,introducer,evidence,created,updated,place_units)
           values(?,?,?,?,?,?,?,?,?,?,?,?)''',
        (subject, session, kind, fact_id, name,
         (item.get('称呼性质') or '').strip(), source, (item.get('介绍人') or '').strip(), pack(evidence), now, now, pack(units)),
    )


def _remember_late_introduction(db, subject, session, fact, item, cited):
    """Keep a self-report or introduction from a delayed batch without updating today's pose or linking a face."""
    source = (item.get('称呼来源') or '').strip()
    name = (item.get('称呼') or '').strip()
    if not name or (source != '自述' and name == (item.get('介绍人') or '').strip()):
        return
    statements = []
    for row in cited:
        if row['source'] != '交谈陈述':
            continue
        # Only the original human statement counts. The speaker label and the
        # rest of the assistant's answer can also contain the proposed name.
        if name in speaker_words(row):
            statements.append(row)
    if len(statements) != 1:
        return
    statement = statements[0]
    # Recheck after the whole batch. A later dialogue about that person, a
    # withdrawal or an existing identical name claim takes precedence over this old turn.
    if not db.execute(
        """select 1 from field_facts f
           where f.id=? and f.subject=? and f.session=? and active=1 and kind='人物现况'
           and not exists (select 1 from field_identity_claims c
               where c.subject=f.subject and c.session=f.session and c.kind='person' and c.name=?)""",
        (fact, subject, session, name),
    ).fetchone():
        return
    # A late correction also has a receipt, even when it did not overwrite
    # the latest visual state (and so has no field_fact_evidence link).
    for row in db.execute(
        """select source, receipt from field_inputs where subject=? and session=?
           and captured>? and done=1 and receipt is not null""",
        (subject, session, statement['captured']),
    ):
        if row['source'] not in _DIALOGUE_SOURCES:
            continue
        for action in json.loads(row['receipt']):
            if (isinstance(action, dict) and action.get('目标') == fact
                    and action.get('操作') in ('撤回', '修正', '补充')):
                return
    _remember_identity_claim(db, subject, session, fact, item, [statement])


def _binding_owner(binding):
    if not isinstance(binding, dict):
        return ''
    owner = binding.get('visual_owner') or ''
    if not owner and binding.get('state') == '本段对应':
        owner = (binding.get('segment') or {}).get('confirmed_owner') or ''
    return str(owner or '').strip()


# An empty view is a state of the camera, not an event. Do not discard
# transitions ("人走后画面中无人") or unrelated negatives ("无人应答").
_EMPTY_VIEW = re.compile(
    r'(?:(?:当前|此时|本次|本帧)?(?:画面|镜头|视野|场景)(?:中|内|里)?)?'
    r'(?:无人|(?:未见|未检测到|没有|未发现)(?:可见的?|任何)?(?:人|人物|人员|人体|人影))'
    r'(?:[，,。； ]*(?:画面|场景|环境)?(?:保持静止|无变化|仅有环境陈设|没有变化|静止|或仅含环境陈设))*[。！.! ]*'
)


_ROOM_KINDS = ('所在与所见', '布局与地标', '物品与状况', '地点识别')


def _foreign_view(db, subject, session, meta, boundary):
    """A new receipt may still cite only a past frame, or span two segments."""
    frame = meta.get('sample_frame')
    refs = meta.get('evidence') or []
    if not refs:
        return False
    if frame and frame not in refs:
        return True
    # PLACE citations commonly contain only the final image even when the
    # observer saw a sequence. Check the actual window before the single-frame
    # shortcut. observed_since in legacy receipts can predate the visible cut.
    window = meta.get('observation_frames') or ()
    since = meta.get('observation_since', meta.get('observed_since'))
    if (boundary and isinstance(since, (int, float)) and 0 < since < boundary
            and ('observation_since' in meta or len(window) != 1 or len(refs) > 1)):
        return True
    others = [ref for ref in (*refs, *window) if ref != frame]
    if not others:
        return False
    return bool(db.execute("""select 1 from field_place_observations
            where subject=? and frame in (select value from json_each(?))
            and (session<>? or captured<?) limit 1""",
            (subject, pack(others), session, boundary or 0)).fetchone())


def _place_guard(db, subject, session, item, target, cited, stamp):
    from .place_segments import anonymous_scene_item, is_place_question
    from .field import PLACE
    kind = item['类别']
    text = (target or {}).get('text', '') + item.get('内容', '') + item.get('对象', '')
    only_place = all(
        r['source'] in ('快看', '慢看', '固定场景') and 'part' in r.keys() and r['part'] == PLACE
        for r in cited)
    local = only_place and anonymous_scene_item(kind, (target or {}).get('owner') or item.get('对象'))
    place_question = kind == '疑问' and (local or
        is_place_question(item.get('对象'), item.get('内容'), item.get('细项'))
        or target and is_place_question(target.get('owner'), target.get('text'), target.get('details')))
    # A model may add a person's label to an event it inferred solely from
    # a cross-boundary place caption. A label adds no independent evidence.
    if kind not in _ROOM_KINDS and not place_question and not (only_place and kind in ('经过', '疑问')):
        return ''
    if kind in _ROOM_KINDS and any(
            r['source'] == '交谈陈述' and 'meta' in r.keys() and
            (decision := json.loads(r['meta']).get('place_decision'))
            and (decision.get('pending') or decision['scope'] in ('回指', '仅提及', '待核')
                 or kind == '地点识别' and decision['scope'] == '无指认') for r in cited):
        return '回指、提及或所指待核不能重写当前现场'
    if all(r['source'] == '人物' for r in cited):
        return '人物轨迹不证明房间布局或地点'
    from .field_places import current_visit, last_boundary
    boundary = last_boundary(db, subject, session, time())
    if boundary and (stamp < boundary or any(r['captured'] < boundary for r in cited if 'captured' in r.keys())
                     or target and target['captured'] < boundary and kind != '地点识别'):
        return '先前观察段的材料不得重写当前现场'
    if item.get('操作') not in ('撤回', '已解决') and any(
            r['source'] in ('快看', '慢看', '固定场景') and 'meta' in r.keys()
            and _foreign_view(db, subject, session, json.loads(r['meta']), boundary) for r in cited):
        return '跨段或未引用本帧的视觉材料不能证明当前现场'
    visit = current_visit(db, subject, session, stamp)
    visual = all(r['source'] in ('人物', '快看', '慢看', '固定场景') for r in cited)
    if visual:
        if kind == '地点识别' and (visit or (target and target.get('basis_type') == '自述')):
            return '视觉片段不能撤销本场地点自述'
        if (visit and place_question and item['操作'] not in ('已解决','撤回')
                and re.search(r'仍.{0,10}家|是否.{0,10}家|谁家|这里是哪里', text)):
            return '本场已有地点自述'
    return ''


def commit_field(db, subject, session, batch, targets, actions, base_version, *, labels=None):
    if version(db, subject) != base_version:
        return False
    labels = _session_visual_labels(db, subject, session, labels)
    number = base_version + 1
    changes = []
    event_ids = {}
    links = []
    late_introductions = []
    from . import person_introduction
    introductions = {row['id']: hint for row in batch.values()
                     if (hint := person_introduction.prepare(db, subject, session, row, labels))}
    for key, items in actions.items():
        origin = batch[key]
        receipt = []
        # Two readers may answer one question in the same batch. Commit the
        # location and question together only while that question is still open.
        question_code = next((item['目标'] for item in items if item.get('答复进度')), None)
        if question_code:
            original = targets[question_code]
            live = db.execute('select active,version from field_facts where id=?',(original['id'],)).fetchone()
            if not live['active'] or live['version'] != original['version'] or origin['captured'] < original['captured']:
                receipt.append({'操作':'补记当时','目标':original['id'],'依据':[origin['id']]})
                items = []
        for item in items:
            op = item['操作']
            target = targets.get(item.get('目标'))
            cited = [batch[c] for c in dict.fromkeys(item['依据'])]
            if key not in item['依据']:
                raise ValueError('处置须引用本条材料')
            if item.get('类别') in _ROOM_KINDS:
                # field_batch.members also contains earlier quick passes that
                # were merely consumed. They receive receipts, not attribution.
                basis = list(dict.fromkeys(r['id'] for r in cited))
            else:
                basis = list(dict.fromkeys(i for r in cited for i in r.get('members', [r['id']])))
            stamp = max(r['captured'] for r in cited)
            receipt.append({'操作': op, '目标': target['id'] if target else None, '依据': basis})
            if op == '不写':
                continue
            if reason := _place_guard(db, subject, session, item, target, cited, stamp):
                receipt[-1].update(操作='不写', 原因=reason)
                continue
            item = _ground_dialogue_change(item, cited, origin)
            if item is None:
                receipt[-1].update(操作='不写', 原因='缺少与本项对应的对方陈述原话')
                continue
            if (item['类别'] in ('人物现况', '经过', '地点识别')
                    and (item['依据性质'] == '自述' or item.get('称呼来源') in ('自述', '他人介绍'))):
                quotes = {q.get('input') for q in item.get('选中原句', ()) if q.get('input')}
                if any(r['source'] == '交谈陈述' and (not quotes or r['id'] in quotes)
                       and json.loads(r['meta']).get('speaker_candidate') for r in cited):
                    receipt[-1].update(操作='不写', 原因='发言人仍是候选，不能据此认定自述或介绍')
                    continue
            if (item['类别'] == '经过' and op in ('新增', '待核', '刷新', '修正', '补充')
                    and all(r['source'] in ('人物', '快看', '慢看', '固定场景') for r in cited)):
                text = target['text'] if target and op == '刷新' else item.get('内容', '')
                if _EMPTY_VIEW.fullmatch(text.strip()):
                    receipt[-1].update(操作='不写', 原因='静态空镜不作为人员变化经过')
                    continue
            if item['依据性质'] == '自述' and all(
                r['source'] in ('人物', '快看', '慢看', '固定场景') for r in cited
            ):
                raise ValueError('自述须引用人物原话。画面和人体框只能提供观察、识别或推测依据。')
            if _agent_speech_only(cited, item.get('选中原句') or []):
                if item['依据性质'] == '自述' or item['类别'] == '人物现况':
                    raise ValueError('匠石自己说过的话不能当成当事人自述，也不能单独作为看见了人物外观的依据。')
            item = {**item, '内容': _clean_fact_text(item.get('内容', ''))}
            if (item['类别'] in ('所在与所见', '布局与地标', '物品与状况')
                    and op in ('新增', '补充', '修正', '待核') and item['内容']):
                item['内容'] = _ground_scene_text(item, cited)
                if not item['内容']:
                    receipt[-1].update(操作='不写', 原因='人物观察不能单独作为房间描述')
                    continue
            if item['类别'] == '所在与所见' and '人形' in (item.get('内容') or ''):
                raise ValueError('所在与所见不写人物。人物写到人物现况。')
            if person_introduction.conflicts(item, target, cited, introductions, labels):
                receipt[-1].update(操作='不写', 原因='区分介绍人和被介绍人，不能将介绍写入发言人或冲突的人物卡')
                continue
            if item.get('称呼来源') == '他人介绍' and item.get('介绍人') and item.get('介绍人') == item.get('对象'):
                raise ValueError('他人介绍的介绍人不能是被介绍的这张卡本身。')
            if (not target and op in ('新增', '待核') and any(r['source'] in _DIALOGUE_SOURCES for r in cited)
                    and (used := _quote_already_used(db, subject, session, item.get('选中原句') or []))):
                if item.get('原话作用'):
                    receipt[-1].update(操作='不写', 原因='对方原话已有对应事实', 已有事实=used[0])
                    continue
                raise ValueError(f'这句原话已经记在“{used[1]}”（事实{used[0]}），请修改原条，不要新增。')
            if _place_gap_conflicts(db, subject, session, item):
                raise ValueError('同一次会话里用户原话含有场所名词，不能把缺口写成未提供。请写成地名，或说明这句话不指当前场所。')
            if item['细项'].get('在场') == '确认离场' and all(
                r['source'] == '人物' and json.loads(r['meta']).get('tracks') for r in cited
            ):
                raise ValueError('人体检测只提供识别结果和可见性；确认离场须另引对应证据')
            if item['类别'] == '人物现况' and op in ('新增', '补充', '修正', '待核') and only_track_number(item['对象']):
                raise ValueError('人物对象须有外观、位置或有据的称呼。只有轨迹代号时可不写。')
            if not target and item['类别'] == '人物现况' and all(r['source'] in ('快看', '慢看') for r in cited):
                # A detached, no-longer-visible segment is not evidence of a
                # second namesake. Retain its raw observation, not another card.
                if (op == '待核' and not item['实见人体']
                        and item['细项'].get('在场') in ('暂不可见', '未知')
                        and not _binding_owner(item.get('轨迹对应'))
                        and any(_saved_visual_identity(r) == item['对象'] for r in targets.values()
                                if r['kind'] == '人物现况' and item['对象'])):
                    receipt[-1].update(操作='不写', 原因='旧人物已确认，断轨未实见，不新增同名人物')
                    continue
                if item['细项'].get('在场') == '确认离场' and len(frame_refs(cited)) < 2:
                    raise ValueError('新出现的人物只有一帧视觉依据，无法确认其已经离场。')
                phrase = item['对象'].strip()
                if (not item.get('视觉人物依据') and
                        (not phrase or not any(phrase in r['text'] for r in cited))):
                    raise ValueError('新人物的对象请摘录原描述中指向此人的连续短语，已有对应人物请指向旧项。')
            if op in ('修正', '补充', '刷新', '撤回', '已解决') and not target:
                raise ValueError('变更缺少原条目')
            if op == '新增' and target or target and target['kind'] != item['类别']:
                raise ValueError('事实类别或新增目标无效')
            question_sources = [json.loads(r['meta']).get('feedback', {}) for r in cited]
            answers = {f['target'] for f in question_sources if f.get('kind') in ('部分解决', '已解决')}
            if item['类别'] == '疑问' and answers and target and target['id'] not in answers:
                raise ValueError('答复只能处置对应疑问')
            if op == '已解决' and item['类别'] != '疑问':
                raise ValueError('已解决须引用原疑问')
            # Program-level single-sheet dedup:
            # 1) Keep ONE active current environment card (所在与所见) per session.
            # 2) Keep ONE card per visible person when single-person continuity applies.
            # 3) Sanitize internal jargon from 疑问 and fold duplicate identity questions.
            if item['类别'] == '疑问':
                sanitized_q = _sanitize_question_text(item.get('内容', ''))
                if sanitized_q != item.get('内容', ''):
                    item = {**item, '内容': sanitized_q}
                if not target and not answers and op in ('新增', '待核'):
                    if reason := _camera_check(db, subject, session, item, cited, labels, stamp):
                        receipt[-1].update(操作='不写', 原因=reason)
                        continue
            delta = item['内容']
            if target is None and op in ('新增', '待核'):
                existing = None
                kind = item['类别']
                unnamed_place = (
                    kind == '地点识别'
                    and (
                        _is_generic_place(item.get('对象', ''))
                        or (
                            item.get('依据性质') != '自述'
                            and any(tok in (item.get('缺口') or '') for tok in ('未提供', '待确认', '无法确认', '未知', '无具体地名'))
                        )
                    )
                )
                if kind in ('所在与所见', '布局与地标', '物品与状况') or unnamed_place:
                    existing = db.execute(
                        "select * from field_facts where subject=? and session=? and kind='所在与所见' and active=1 "
                        "order by captured desc, id desc limit 1",
                        (subject, session),
                    ).fetchone()
                elif kind == '人物现况' and item['对象'].strip():
                    existing = _find_matching_person(db, subject, session, item, cited)
                elif kind == '疑问' and not answers:
                    existing = _find_matching_question(db, subject, session, item)
                if existing is not None:
                    target = dict(existing)
                    new_text = item['内容'].strip()
                    old_text = (existing['text'] or '').strip()
                    if kind in ('布局与地标', '物品与状况') or unnamed_place:
                        # Fold extra room detail into the single 所在与所见 card without overwriting the main room text.
                        if unnamed_place and len(old_text) >= 40:
                            item = {**item, '类别': existing['kind'], '对象': existing['owner'], '内容': old_text}
                            op = '刷新'
                        elif new_text and new_text not in old_text:
                            combined = _append_place(old_text, new_text)
                            item = {**item, '类别': existing['kind'], '对象': existing['owner'],
                                    '内容': combined[:260], '细项': json.loads(existing['details'] or '{}')}
                            op = '修正'
                        else:
                            item = {**item, '类别': existing['kind'], '对象': existing['owner'], '内容': old_text}
                            op = '刷新'
                    else:
                        # A correction can move a sighting across a doorway or
                        # change who is holding the phone without changing the summary.
                        prior_detail = json.loads(existing['details'] or '{}')
                        fields = (SPACE_KEYS if kind == '所在与所见' else
                                  ('在场', *ROLE_KEYS) if kind == '人物现况' else ())
                        changed = any(item['细项'].get(k) and item['细项'][k] != prior_detail.get(k)
                                      for k in fields)
                        op = '修正' if new_text and (new_text != old_text or changed) else '刷新'
                    receipt[-1]['操作'] = op
                    receipt[-1]['目标'] = target['id']
            _check_statement_owner(item, target, cited, labels)
            if (item['类别'] in ('所在与所见', '地点识别', '布局与地标', '物品与状况')
                    and op not in ('撤回', '已解决')):
                from . import field_live
                if field_live.space_is_stale(db, subject, session, stamp):
                    receipt[-1]['处置'] = '补记当时'
                    changes.append(
                        {
                            '处置': '补记当时',
                            '类别': item['类别'],
                            '对象': item['对象'],
                            '事实': target['id'] if target else None,
                            '内容': item['内容'],
                            '依据': basis,
                            '时刻': stamp,
                            '前段': item.get('前段'),
                            '轨迹对应': item.get('轨迹对应'),
                        }
                    )
                    continue
            if target:
                current = db.execute('select * from field_facts where id=?', (target['id'],)).fetchone()
                if op in ('刷新', '补充', '修正', '待核') and all(r['source'] == '快看' for r in cited):
                    # One quick observation cannot reinstate a rejected attribution
                    # on this same card inside the slow observer's comparison window.
                    disputed = db.execute(
                        '''select retracted from field_changes where fact=? and at between ? and ?
                           and retracted<>'' order by at desc,id desc limit 1''',
                        (target['id'], stamp - 90, stamp),
                    ).fetchone()
                    if disputed and disputed[0] not in current['text'] and any(
                            disputed[0] in s for s in (item['内容'], item['对象'], *(r['text'] for r in cited))):
                        receipt[-1].update(操作='不写', 原因='单次快看重复已纠正归属，留原观察待复核')
                        continue
                later_sighting = current['kind'] == '人物现况' and stamp < (current['last_seen'] or 0)
                stale_binding = False
                can_fill = False
                if current['kind'] == item['类别'] == '人物现况' and op not in ('撤回', '已解决'):
                    current_binding = json.loads(current['track_binding'] or 'null') or {}
                    next_binding = item.get('轨迹对应') or {}
                    if not next_binding and (downgrade := _withdrawn_identity(current_binding, cited)):
                        item = {**item, '轨迹对应': downgrade}
                        next_binding = downgrade
                    prior = _binding_owner(current_binding)
                    incoming = _binding_owner(next_binding)
                    stale_binding = _older_measurement(current_binding, next_binding)
                    old_segment = current_binding.get('segment') or {}
                    segment = next_binding.get('segment') or {}
                    if (segment.get('identity_pending') and not segment.get('conflict')
                            and segment.get('run') and all(segment.get(k) == old_segment.get(k)
                                                          for k in ('run', 'track', 'start'))):
                        # A second visual description of the same weak sample
                        # must not erase the constraint used for re-confirmation.
                        withdrawn = prior or current_binding.get('withdrawn_owner')
                        if withdrawn:
                            item = {**item, '轨迹对应': {**next_binding, 'withdrawn_owner': withdrawn}}
                        elif cue := current_binding.get('candidate_only'):
                            item = {**item, '轨迹对应': {**next_binding, 'candidate_only': cue}}
                    if (later_sighting and incoming and incoming == prior and item['实见人体']
                            and all(r['source'] in ('快看', '慢看') for r in cited)):
                        can_fill = (current_binding.get('state') == next_binding.get('state') == '本段对应'
                                    and not old_segment.get('conflict') and not segment.get('conflict')
                                    and all(k in segment and segment[k] == old_segment.get(k)
                                            for k in ('run', 'track', 'start')))
                    if prior and incoming and prior != incoming and not stale_binding:
                        raise ValueError('人物归属冲突，不能把另一已确认人物写入原卡')
                    if (prior and len(cited) == 1 and cited[0]['source'] in ('快看', '慢看')
                            and _appearance_conflict(current, item)):
                        receipt[-1].update(操作='不写', 原因='单次外观与已有归属冲突，保留观察待核')
                        continue
                if (not current['active'] or stamp < current['captured']
                        or (later_sighting or stale_binding) and not can_fill):
                    if (current['active'] and current['kind'] == '人物现况' and op in ('刷新', '修正', '补充')
                            and item.get('称呼来源') in ('他人介绍', '自述')):
                        late_introductions.append((target['id'], item, cited))
                    receipt[-1]['处置'] = '补记当时'
                    changes.append(
                        {
                            '处置': '补记当时',
                            '类别': current['kind'],
                            '对象': current['owner'],
                            '事实': target['id'],
                            '内容': item['内容'],
                            '依据': basis,
                            '时刻': segment['to'] if stale_binding else stamp,
                            '前段': item.get('前段'), '轨迹对应': item.get('轨迹对应'),
                        }
                    )
                    continue
            prior_visual = None
            prior_owner = ''
            if target:
                try:
                    prior_visual = json.loads(current['details'] or '{}').get('视觉身份')
                except (TypeError, ValueError):
                    prior_visual = None
                try:
                    prior_binding = json.loads(current['track_binding'] or 'null')
                except (TypeError, ValueError):
                    prior_binding = None
                if isinstance(prior_binding, dict):
                    prior_owner = prior_binding.get('visual_owner') or ''
                    if not prior_owner and prior_binding.get('state') == '本段对应':
                        prior_owner = (prior_binding.get('segment') or {}).get('confirmed_owner') or ''
            seen = stamp if item['实见人体'] and item['类别'] == '人物现况' else None
            first_seen = min(r.get('start', r['captured']) for r in cited) if seen else None
            if target:
                # A body still in view updates last_seen, not the time of an
                # earlier gesture. A delayed description may still fill that gap.
                presence_only = op == '刷新' and item.get('仅更新在场')
                if seen and current['last_seen']:
                    seen = max(seen, current['last_seen'])
                updated = op not in ('刷新', '撤回', '已解决')
                measurement = op == '刷新' and current['kind'] == TRACK_KIND
                text = item['内容'] if updated or measurement else current['text']
                if op == '补充' and item.get('追加'):
                    addition = text.strip()
                    text = current['text']
                    if addition and addition not in text:
                        text = (_append_place(text, addition) if current['kind'] == '所在与所见'
                                else text.rstrip('。') + '。' + addition)
                        if len(text) > 260:
                            raise ValueError('追加后的事实超过260字，请用修正提交保留已有要点的完整短句')
                owner = item['对象'] if updated else current['owner']
                gap = item['缺口'] if updated else current['gap']
                merged = list(dict.fromkeys([*json.loads(current['sources']), *basis]))
                db.execute(
                    """update field_facts set version=?,owner=?,text=?,gap=?,captured=?,
                      first_seen=coalesce(first_seen,?),last_seen=coalesce(?,last_seen),sources=?,active=? where id=?""",
                    (
                        number,
                        owner,
                        text,
                        gap,
                        current['captured'] if presence_only else stamp,
                        first_seen,
                        seen,
                        pack(merged[-32:]),
                        int(op not in ('撤回', '已解决')),
                        target['id'],
                    ),
                )
                ident = target['id']
            else:
                if not item['内容'].strip():
                    raise ValueError('新增认识为空')
                ident = db.execute(
                    'insert into field_facts(subject,session,version,kind,owner,text,gap,captured,first_seen,last_seen,sources,active) values(?,?,?,?,?,?,?,?,?,?,?,1)',
                    (
                        subject,
                        session,
                        number,
                        item['类别'],
                        item['对象'],
                        item['内容'],
                        item['缺口'],
                        stamp,
                        first_seen,
                        seen,
                        pack(basis),
                    ),
                ).lastrowid
            if not target or updated:
                if item['类别'] in ('所在与所见', '人物现况'):
                    detail = dict(item['细项'])
                    for field_name in (*SPACE_KEYS, *ROLE_KEYS):
                        if not detail.get(field_name, '').strip():
                            detail.pop(field_name, None)
                    if target and op == '补充':
                        old = json.loads(current['details'] or '{}')
                        preserve = ('所在',)
                        if item['类别'] == '人物现况':
                            last_seen = current['last_seen'] if current['last_seen'] is not None else current['captured']
                            offscreen = detail.get('在场', old.get('在场', '')) in ('暂不可见', '未知')
                            preserve = ('持机', '同行') if offscreen and stamp - last_seen <= _OFFSCREEN_ROLE_SECONDS else ()
                        for field_name in preserve:
                            if old.get(field_name) and field_name not in detail:
                                detail[field_name] = old[field_name]
                    if detail.get('在场') == '确认离场':
                        for field_name in ROLE_KEYS:
                            detail.pop(field_name, None)
                    item = {**item, '细项': detail}
                db.execute(
                    'update field_facts set details=?,basis_type=? where id=?',
                    (pack(item['细项']), item['依据性质'], ident),
                )
            if item.get('选中原句') or not target or updated:
                selected = item.get('选中原句', [])
                if target and op in ('刷新','补充'):
                    previous_quotes = json.loads(current['selected_quotes'])
                    by_clause = {}
                    for q in [*previous_quotes, *selected]:
                        clause_key = (q.get('原句') or '').strip().rstrip('。')
                        if clause_key:
                            by_clause[clause_key] = q
                    selected = list(by_clause.values())
                db.execute('update field_facts set selected_quotes=? where id=?',(pack(selected[-4:]),ident))
            if op not in ('撤回', '已解决', '不写'):
                _remember_identity_claim(db, subject, session, ident, item, cited)
            if (binding := item.get('轨迹对应')) and not (target and later_sighting):
                db.execute('update field_facts set track_binding=? where id=?', (pack(binding),ident))
            if item['类别'] == '人物现况':
                stored = db.execute(
                    'select details,track_binding from field_facts where id=?', (ident,)
                ).fetchone()
                try:
                    visual_details = json.loads(stored['details'] or '{}')
                except (TypeError, ValueError):
                    visual_details = {}
                try:
                    effective_binding = json.loads(stored['track_binding'] or 'null')
                except (TypeError, ValueError):
                    effective_binding = None
                visual = _visual_identity(
                    effective_binding, labels,
                    visual_details.get('视觉身份') or prior_visual, prior_owner,
                )
                if visual and not target:
                    new_group = _coarse_person_group(
                        item.get('对象', ''), item.get('内容', ''), item.get('细项') or {},
                    )
                    bound_now = _binding_owner(effective_binding)
                    if bound_now and new_group:
                        for old_person in db.execute(
                            "select owner,text,details,track_binding from field_facts "
                            "where subject=? and session=? and kind='人物现况' and active=1 and id!=?",
                            (subject, session, ident),
                        ):
                            try:
                                old_binding = json.loads(old_person['track_binding'] or 'null') or {}
                                old_details = json.loads(old_person['details'] or '{}')
                            except (TypeError, ValueError):
                                continue
                            if _binding_owner(old_binding) != bound_now:
                                continue
                            old_group = _coarse_person_group(old_person['owner'], old_person['text'], old_details)
                            if old_group and old_group != new_group:
                                visual = None
                                break
                visual_changed = False
                if ((effective_binding or {}).get('segment') or {}).get('identity_pending'):
                    visual_details.pop('视觉身份', None)
                    candidate = effective_binding['segment'].get('candidate_owner')
                    name = speaker_label(labels.get(candidate), candidate) if candidate else ''
                    visual_details['身份'] = f'待核（候选{name}）' if name else '待核'
                    visual_changed = True
                elif visual:
                    if visual_details.get('视觉身份') != visual:
                        visual_details['视觉身份'] = visual
                        visual_changed = True
                    if visual_details.get('身份') != visual['称呼']:
                        visual_details['身份'] = visual['称呼']
                        visual_changed = True
                elif item.get('轨迹对应') is not None and '视觉身份' in visual_details and not (
                    isinstance(prior_visual, dict) and prior_visual.get('称呼')
                ):
                    visual_details.pop('视觉身份', None)
                    visual_changed = True
                if visual and visual.get('状态') == '已确认' and target and (
                    current['owner'] == visual['称呼']
                    or _saved_visual_identity(dict(current)) == visual['称呼']
                ):
                    new_group = _coarse_person_group(
                        item.get('对象', ''), item.get('内容', ''), item.get('细项') or {},
                    )
                    old_group = _coarse_person_group(current['owner'], current['text'], {})
                    if visual['称呼'] and not (new_group and old_group and new_group != old_group):
                        db.execute(
                            'update field_facts set owner=? where id=?',
                            (visual['称呼'], ident),
                        )
                if visual_changed:
                    db.execute(
                        'update field_facts set details=? where id=?',
                        (pack(visual_details), ident),
                    )
            if slot := item.get('本批经过'):
                event_ids.setdefault(slot, []).append(ident)
            if item['类别'] == '经过':
                event_ids.setdefault(key, []).append(ident)
            links.extend((ident, ref) for ref in item['关联经过'])
            if item['类别'] == '疑问' and target:
                progress = next(
                    (
                        f.get('kind')
                        for f in question_sources
                        if f.get('target') == ident and f.get('kind') == '部分解决'
                    ),
                    None,
                )
                progress = item.get('答复进度', progress)
                if op == '已解决' or progress and updated:
                    db.execute(
                        'update field_facts set question_state=? where id=?',
                        ('已解决' if op == '已解决' else progress, ident),
                    )
            receipt[-1]['目标'] = ident
            db.executemany(
                'insert or ignore into field_fact_evidence values(?,?)', [(ident, i) for i in basis]
            )
            saved = dict(db.execute('select * from field_facts where id=?', (ident,)).fetchone())
            from . import field_live
            if saved['kind'] == '人物现况':
                field_live.sync_person_from_organizer(db, subject, session, saved, stamp)
            elif saved['kind'] in ('所在与所见', '地点识别', '布局与地标', '物品与状况'):
                field_live.sync_space_from_organizer(db, subject, session, saved, stamp)
            db.execute(
                'insert or replace into field_fact_history values(?,?,?,?,?,?)',
                (subject, session, ident, number, max(stamp, seen or stamp), pack(saved)),
            )
            changes.append(
                {
                    '处置': op,
                    '事实': ident,
                    '类别': saved['kind'],
                    '对象': saved['owner'],
                    '内容': saved['text'],
                    '本次增量': delta if op != '刷新' else '',
                    '缺口': saved['gap'],
                    '依据': basis,
                    '时刻': stamp,
                    '快照': saved,
                    **({'纠正旧词': item['纠正旧词']} if op in ('修正', '撤回') and item.get('纠正旧词') else {}),
                    '前段': item.get('前段'), '轨迹对应': item.get('轨迹对应'),
                }
            )
        if proposal := introductions.get(origin['id']):
            person_introduction.submit(db, subject, session, origin, proposal, receipt)
        db.executemany(
            "update field_inputs set done=1,receipt=?,last_error='',retry=0 where id=?",
            [(pack(receipt), i) for i in origin.get('members', [origin['id']])],
        )
    # Ordinary field questions already participate in SayHello deduplication and delivery.
    for origin in batch.values():
        if origin['source'] != '交谈陈述':
            continue
        visit = db.execute("""select * from field_place_visits where subject=? and session=? and last_input=?""",
                           (subject, session, origin['id'])).fetchone()
        meta = json.loads(origin['meta'])
        decision = meta.get('place_decision', {})
        past_question = decision.get('scope') == '回指'
        if not visit:
            if not (decision.get('question') or past_question and decision.get('target')) or not statement_speaker(meta):
                continue
            visit = dict(confirmed_at=origin['captured'], speaker=statement_speaker(meta),
                         conflict=decision.get('question', ''), boundary=False)
        stamp, question = visit['confirmed_at'], visit['conflict']
        from .field_places import ROOM_NAME_UNCLEAR, last_boundary
        if stamp < (last_boundary(db, subject, session, time()) or 0):
            continue
        if not question and not past_question and decision.get('target') and visit['room']:
            # A fresh, grounded answer can arrive before the queued question is spoken.
            db.execute("""update field_facts set active=0,version=? where subject=? and session=?
                       and active=1 and kind='疑问' and gap=? and json_extract(details,'$.空间核对')=?
                       and captured<=?""", (number, subject, session, ROOM_NAME_UNCLEAR, visit['speaker'], stamp))
        opened = db.execute("""select id,text from field_facts where subject=? and session=? and active=1
                            and kind='疑问' and json_extract(details,'$.空间核对')=?
                            and coalesce(json_extract(details,'$.核对旧图'),0)=?""",
                            (subject, session, visit['speaker'], int(past_question))).fetchall()
        if question and any(row['text'] == question for row in opened):
            continue
        if opened and (question or past_question or visit['boundary'] or decision.get('naming') in ('别名', '更正')
                       or not decision and re.search('也叫|又叫|改称|说错|纠正', speaker_words(origin))
                       or db.execute("select 1 from field_place_answers where reply=? and subject=?",
                                     (origin['id'], subject)).fetchone()):
            db.executemany('update field_facts set active=0,version=? where id=?', [(number,r['id']) for r in opened])
        if not question:
            continue
        details = {'空间核对': visit['speaker']}
        if past_question:
            details['核对旧图'] = True
        owner = '先前地点' if past_question else '当前房间'
        ident = db.execute("""insert into field_facts(subject,session,version,kind,owner,text,gap,captured,sources,active,details)
            values(?,?,?,'疑问',?,?,?,?,?,1,?)""",
            (subject, session, number, owner, question, decision.get('pending', '本场出现两个不同称呼'),
             stamp, pack([origin['id']]), pack(details))).lastrowid
        db.execute('insert into field_fact_evidence values(?,?)',(ident,origin['id']))
        changes.append({'事实':ident,'处置':'待核','类别':'疑问','对象':owner,'内容':question,
                        '时刻':stamp,'依据':[origin['id']]})
    for ident, ref in links:
        related = [targets[ref]['id']] if ref in targets else event_ids.get(ref, [])
        for event in related:
            if event != ident:
                db.execute('insert or ignore into field_event_links values(?,?)', (ident, event))
    if changes:
        # Once any structured 人物现况 exists in this session, auto-retire standalone raw tracker placeholder cards.
        active_person_rows = db.execute(
            "select id,details,last_seen,captured from field_facts where subject=? and session=? and kind='人物现况' and active=1",
            (subject, session),
        ).fetchall()
        if active_person_rows:
            db.execute(
                "update field_facts set active=0, version=? where subject=? and session=? and kind=? and active=1",
                (number, subject, session, TRACK_KIND),
            )
            latest_stamp = max(c['时刻'] for c in changes)
            states = {r['id']: json.loads(r['details'] or '{}') for r in active_person_rows}
            visible = any(state.get('在场') == '可见' for state in states.values())
            stale_ids = set()
            for row in active_person_rows:
                state = states[row['id']]
                if state.get('在场') not in ('暂不可见', '确认离场'):
                    continue
                last_seen = row['last_seen'] if row['last_seen'] is not None else row['captured']
                # Retire stale companions even if the camera stays on an empty room.
                # Retiring the card does not assert that the person walked away.
                if state.get('同行') or state.get('持机'):
                    if latest_stamp - last_seen > _OFFSCREEN_ROLE_SECONDS:
                        stale_ids.add(row['id'])
                elif visible and latest_stamp - last_seen > 30:
                    stale_ids.add(row['id'])
            if stale_ids:
                db.executemany('update field_facts set active=0, version=? where id=?',
                               [(number, ident) for ident in stale_ids])
                active_person_rows = [r for r in active_person_rows if r['id'] not in stale_ids]
            confirmed_names = [
                ident_name
                for r in active_person_rows
                if (ident_name := str(json.loads(r['details'] or '{}').get('身份') or '').strip())
                and ident_name not in {'未知', '待核', '待确认', '陌生人', '未确认'}
                and not _is_unknown_identity(ident_name)
            ]
            has_unconfirmed_person = any(
                not str(json.loads(r['details'] or '{}').get('身份') or '').strip()
                or _is_unknown_identity(str(json.loads(r['details'] or '{}').get('身份') or '').strip())
                for r in active_person_rows
            )
            if confirmed_names and not has_unconfirmed_person:
                identity_q_markers = ('还没认准', '怎么称呼', '未认准', '未确认身份', '他是谁', '她是谁', '叫什么')
                open_qs = db.execute(
                    "select id,owner,text,gap from field_facts where subject=? and session=? and kind='疑问' and active=1",
                    (subject, session),
                ).fetchall()
                resolved_qs = [
                    (number, q['id'])
                    for q in open_qs
                    if any(marker in (q['text'] or '') for marker in identity_q_markers)
                    and not any(place_word in (q['owner'] or '') for place_word in ('地点', '所在场所', '房间', '场所'))
                    and not any(
                        token in (q['text'] or '') or token in (q['gap'] or '')
                        for token in _SPEAKER_ATTRIBUTION_TOKENS
                    )
                ]
                if resolved_qs:
                    db.executemany(
                        "update field_facts set active=0, question_state='已解决', version=? where id=?",
                        resolved_qs,
                    )
        for fact, item, cited in late_introductions:
            _remember_late_introduction(db, subject, session, fact, item, cited)
        for change in changes:
            if change['类别']=='经过' and db.execute(
                "select 1 from field_event_links l join field_facts p on p.id=l.fact where l.event=? "
                "and p.kind='人物现况' and json_extract(p.track_binding,'$.state')='待核' limit 1", (change['事实'],)
            ).fetchone():
                change['参与者待核'] = True
        continuity.save(db, subject, session, number, changes)
        db.execute(
            'insert into field_versions values(?,?,?,?,?,?)',
            (
                subject,
                number,
                session,
                time(),
                pack(changes),
                pack([i for r in batch.values() for i in r.get('members', [r['id']])]),
            ),
        )
    return True
