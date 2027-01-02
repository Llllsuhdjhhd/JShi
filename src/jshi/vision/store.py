"""SQLite transactions keep snapshots and compressed media references atomic."""
from contextlib import contextmanager, closing, ExitStack
from collections import deque
from . import labels, observed_places
from .scene import retain_view, encoded_view, place_experience, layout_signature, feature_key, visual_details, view_pattern
from .scene import new_place_id
from .familiarity import match_previous_view, observation_note
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic, time
from uuid import uuid4
from weakref import finalize
from jshi.core.data_space import DataSpaceError, offline_lock
from jshi.core.media import VISUAL_CONTACT_SECONDS


# Allow for an in-flight camera sample, but never renew a selection from its arrival time.
QUICK_FACE_SECONDS = 6


def observation_current(snapshot, now, field):
    """Description freshness uses its source time, never a newer frame time."""
    import os
    stamp = snapshot.get(field)
    lifetime = float(os.getenv('JSHI_JEV_VISUAL_MAX_AGE_SECONDS', '60'))
    if not math.isfinite(lifetime) or lifetime <= 0:
        raise ValueError('JSHI_JEV_VISUAL_MAX_AGE_SECONDS 必须为正数')
    return type(stamp) in (int, float) and math.isfinite(stamp) and stamp > 0 and 0 <= now - stamp <= lifetime


def description_current(snapshot, now):
    return observation_current(snapshot, now, 'described_at')


def image_current(snapshot, now):
    return observation_current(snapshot, now, 'captured')


class VisionStore:
    def __init__(self, root, config):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "vision.sqlite3"
        self.config = config
        from .video_history import RecentVideo
        self.recent_video = RecentVideo(config)
        self._status_lock = Lock()
        self._holder_mutex = Lock()
        self._owner = None
        self._lease = ExitStack()
        finalize(self, self._lease.close)
        self._sweep_lock = Lock()
        self._sweep_at = self._reconcile_at = float("-inf")
        self._pending_bytes = 0
        self._observation_states = {}
        self._briefs = {}
        self.profiles = None
        with self.db() as c:
            c.execute('pragma auto_vacuum=full')
            c.executescript('''
                create table if not exists person_path_samples(subject text, frame text primary key,
                    run text, captured real, samples text);
                create index if not exists person_paths_time on person_path_samples(subject, captured);
                create table if not exists slow_quick_notes(subject text, stream text, frame text primary key,
                    captured real, since real, revision text, names text, observation text, frames text);
                create index if not exists slow_notes_time on slow_quick_notes(subject,stream,captured);
                create table if not exists slow_views(subject text,scope text,frame text,captured real,
                    description text,image blob,retiring integer,primary key(subject,frame));
                create table if not exists assets(id text primary key, data blob not null, size integer not null);
                create table if not exists visual_views(subject text not null,frame text not null,
                    target text not null,region text not null,asset text not null,
                    primary key(subject,frame,target,region));
                create table if not exists archive_captions(subject text,kind text,owner text,photo text,caption text,
                    primary key(subject,kind,owner,photo));
                create table if not exists archive_reviews(subject text,kind text,owner text,digest text,review text,
                    primary key(subject,kind,owner));
                create table if not exists archive_tiers(subject text, kind text, owner text, tier text,
                    primary key(subject,kind,owner));
                create table if not exists place_views(subject text, place text, signature text, frame text,
                    primary key(subject,place,signature));
                create index if not exists place_view_frame on place_views(frame);
                create table if not exists place_view_features(
                    fact integer not null, snapshot text not null, feature text not null, feature_key text not null,
                    layout text not null, pattern blob, last_seen real not null, primary key(fact,snapshot));
                create index if not exists place_view_feature_key on place_view_features(feature_key,fact);
                create table if not exists encounter_photos(subject text, person text, event text, snapshot text,
                    primary key(subject,person,event,snapshot));
                create table if not exists witnessed_place_views(subject text,visit text,capture text,snapshot text,
                    seen real,description text,layout text,pattern blob,primary key(subject,visit,snapshot));
                create index if not exists witnessed_view_snapshot on witnessed_place_views(subject,snapshot);
                create table if not exists witnessed_place_terms(subject text,term text,snapshot text,
                    primary key(subject,term,snapshot));
                create index if not exists witnessed_terms_snapshot on witnessed_place_terms(subject,snapshot);
                create trigger if not exists remove_witnessed_terms after delete on witnessed_place_views
                    begin delete from witnessed_place_terms where subject=old.subject and snapshot=old.snapshot; end;
                create table if not exists witnessed_place_names(subject text,visit text,at real,named text,
                    primary key(subject,visit,at));
                create table if not exists place_facts(subject text not null,place text not null,
                    feature text not null,observation text not null,frame text not null,capture text not null,
                    captured real not null,basis text not null,primary key(subject,place,feature,basis));
                create table if not exists place_labels(seq integer primary key,subject text not null,
                    frame text not null,place text not null,basis text not null,recorded real not null);
                create index if not exists place_label_frame on place_labels(subject,frame,seq);
                create index if not exists place_label_subject on place_labels(subject,seq);
                create table if not exists evidence(frame text not null, module text not null, data text not null,
                    primary key(frame,module));
                create table if not exists media_sources(subject text not null, source_id text not null,
                    snapshot text not null, primary key(subject,source_id,snapshot));
                create table if not exists cognition_images(
                    subject text not null,activity_id text not null,attempt integer not null,ordinal integer not null,
                    source_ids text not null,ref text not null,role text not null,frame text not null,captured real,
                    target text not null,region text not null,status text not null,retention text not null,
                    reason text not null,recorded real not null,sent_asset text not null,
                    primary key(subject,activity_id,attempt,ordinal));
                create index if not exists cognition_frame on cognition_images(subject,frame);
                create table if not exists cognition_withdrawals(
                    subject text not null,kind text not null,id text not null,primary key(subject,kind,id));
                create table if not exists frames(id text primary key, subject text not null, source text not null,
                    captured real not null, received real not null, asset text not null);
                create table if not exists snapshots(id text primary key, subject text not null, frame text not null,
                    captured real not null, completed real not null, description text not null,
                    detections text not null, reason text not null, model text not null, described_at real not null,
                    description_frame text not null);
                create table if not exists jev_field_preferences(subject text primary key, mode text not null);
                create table if not exists live_capture(subject text primary key, capture_id text not null);
                create table if not exists current(subject text primary key, snapshot text not null);
                create table if not exists completed_current(subject text primary key, snapshot text not null);
                create table if not exists sample_current(subject text primary key, frame text not null);
                create table if not exists field_selections(frame text primary key, stream text not null,
                    captured real not null, seq integer not null, start_seq integer not null, members text not null);
                create index if not exists selections_by_stream on field_selections(stream,captured,seq);
                create table if not exists archives(frame text primary key);
                create table if not exists bindings(subject text not null, source_id text not null,
                    snapshot text not null, retain_photo integer not null, primary key(subject,source_id));
                create table if not exists events(subject text not null, event_id text not null,
                    snapshot text not null, retain_photo integer not null, primary key(subject,event_id,snapshot));
                create table if not exists delivered(subject text not null, snapshot text not null,
                    primary key(subject,snapshot));
                create table if not exists errors(at real not null, subject text not null, message text not null);
                create table if not exists calls(at real not null, subject text not null);
                create table if not exists inflight(frame text, owner integer, users integer not null default 1,
                    primary key(frame,owner));
                create table if not exists envelopes(frame text primary key, metadata text not null);
                create index if not exists snapshot_by_frame on snapshots(subject,frame,completed desc);
                create index if not exists frames_subject_time on frames(subject,captured);
                create index if not exists frames_by_time on frames(captured);
                create index if not exists frames_by_asset on frames(asset);
                create index if not exists asset_sizes on assets(id,size);
                create index if not exists views_by_asset on visual_views(asset);
                create index if not exists views_by_frame on visual_views(frame);
                create index if not exists idx_evidence_module_frame on evidence(module,frame);
            ''')
            c.execute('begin immediate')
            selection_columns = {r[1] for r in c.execute('pragma table_info(field_selections)')}
            for boundary in ('place_start','witness_start'):
                if boundary not in selection_columns:
                    c.execute(f'alter table field_selections add column {boundary} integer')
            if 'field_record' not in {r[1] for r in c.execute('pragma table_info(snapshots)')}:
                c.execute("alter table snapshots add column field_record text")
            if 'witnessed_place' not in {r[1] for r in c.execute('pragma table_info(snapshots)')}:
                c.execute("alter table snapshots add column witnessed_place text not null default ''")
            if 'familiarity' not in {r[1] for r in c.execute('pragma table_info(snapshots)')}:
                c.execute('alter table snapshots add column familiarity text')
            c.execute("""create index if not exists prior_independent_view on snapshots(subject,captured desc)
                where frame=description_frame and described_at=captured and model not in ('','local')
                and reason not in ('observation_result','recall_image','main_image','sample','local_detection')""")
            if 'source' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column source text not null default ''")
            if 'layout' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column layout text not null default '[]'")
            if 'feature_snapshot' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column feature_snapshot text not null default ''")
            if 'feature_key' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column feature_key text not null default ''")
            if 'speaker_label' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column speaker_label text not null default ''")
            if 'spoken_at' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute('alter table place_facts add column spoken_at real')
            if 'feature_pattern' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column feature_pattern blob")
                for row in c.execute("""select p.rowid,p.feature,s.description,f.asset from place_facts p
                    join snapshots s on s.id=p.feature_snapshot left join frames f on f.id=s.frame where p.feature!=''"""):
                    key = feature_key(row['feature'], row['description'])
                    pattern = view_pattern(c, row['asset']) if key and row['asset'] else None
                    c.execute('update place_facts set feature_key=?,feature_pattern=? where rowid=?',
                              (key, pattern, row['rowid']))
            if 'place_id' not in {r[1] for r in c.execute('pragma table_info(place_facts)')}:
                c.execute("alter table place_facts add column place_id text not null default ''")
            for row in c.execute("select rowid,subject,place,frame from place_facts where place_id=''").fetchall():
                c.execute('update place_facts set place_id=? where rowid=?',
                          (new_place_id(row[1],row[2],row[3]), row[0]))
            c.execute('create index if not exists place_identity on place_facts(subject,place_id,captured)')
            c.execute('create index if not exists place_by_feature on place_facts(subject,source,feature_key,captured)')
            c.execute('create index if not exists place_by_visit on place_facts(subject,capture,source,captured)')
            c.execute('create index if not exists place_by_name on place_facts(subject,place,captured)')
            c.execute("""create view if not exists active_place_facts as
                select p.*, p.rowid as fact_order from place_facts p where p.place=coalesce(
                    (select l.place from place_labels l where l.subject=p.subject and l.frame=p.frame order by seq desc limit 1),
                    (select f.place from place_facts f where f.subject=p.subject and f.frame=p.frame order by f.rowid desc limit 1))""")
            c.execute('create index if not exists place_by_frame on place_facts(subject,frame)')
            columns = {r[1] for r in c.execute('pragma table_info(snapshots)')}
            if 'change_degree' not in columns:
                c.execute("alter table snapshots add column change_degree text not null default 'unknown'")
                c.execute("alter table snapshots add column change_reason text not null default ''")
            # Older databases sometimes display a newer detector frame alongside
            # the last interpretation. Recover the photo that actually supplied it.
            for row in c.execute('''select s.* from current u join snapshots s on s.id=u.snapshot
                    join frames f on f.id=s.description_frame where s.described_at>0 and
                    u.subject not in (select subject from completed_current)''').fetchall():
                match = c.execute('''select id from snapshots where subject=? and frame=description_frame
                    and frame=? and description=? and model!='local' and reason not in ('recall_image','observation_result')
                    order by completed desc limit 1''', (row['subject'], row['description_frame'], row['description'])).fetchone()
                sid = match[0] if match else uuid4().hex
                if not match:
                    c.execute('''insert into snapshots(id,subject,frame,captured,completed,description,detections,reason,model,described_at,description_frame)
                        values(?,?,?,?,?,?,?,?,?,?,?)''', (sid,row['subject'],row['description_frame'],row['described_at'],
                        row['completed'],row['description'],'[]','restored_observation','',row['described_at'],row['description_frame']))
                c.execute('insert into completed_current values(?,?)', (row['subject'], sid))

            if not c.execute("select 1 from sqlite_master where type='table' and name='focus_bindings'").fetchone():
                c.execute("""create table focus_bindings(
                    subject text, frame text, target text, region text, binding text,
                    primary key(subject,frame,target,region,binding))""")
                # Old focus assets did not record which exposure selected each region.
                # Preserve them for all previously linked focus exposures to the frame.
                c.execute("""insert or ignore into focus_bindings
                    select v.subject,v.frame,v.target,v.region,b.source_id
                    from visual_views v join snapshots s on s.subject=v.subject and s.frame=v.frame
                    join bindings b on b.subject=s.subject and b.snapshot=s.id
                    where v.target!='' and substr(b.source_id,-length(':focus:'||v.frame))=':focus:'||v.frame""")
            if 'source_asset' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute('alter table frames add column source_asset text')
                # A legacy frame that already points at its overview may have lost pixels.
                c.execute("""update frames set source_asset=asset where not exists
                    (select 1 from visual_views v where v.frame=frames.id and v.target='' and v.asset=frames.asset)""")
            if 'capture_id' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute("alter table frames add column capture_id text not null default ''")
            if 'field_stream' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute("alter table frames add column field_stream text not null default ''")
                # Restore uninterrupted source runs in older data. Standalone photos
                # each own a stream even when their source labels are identical.
                c.execute("""with previous as (
                    select id,subject,captured,rowid as seq,source,capture_id,
                      lag(source) over w as prev_source,lag(capture_id) over w as prev_capture
                    from frames window w as (partition by subject order by captured,rowid)),
                  runs as (select *,sum(case when source=prev_source and capture_id=prev_capture
                    and capture_id!='' and source!='photo' then 0 else 1 end)
                    over(partition by subject order by captured,seq) as run from previous),
                  streams as (select id,first_value(id) over(
                    partition by subject,run order by captured,seq) as stream from runs)
                  update frames set field_stream=(select stream from streams where streams.id=frames.id)""")
            c.execute('create index if not exists frames_field_time on frames(field_stream,captured)')
            c.execute('create index if not exists idx_frames_stream_captured on frames(field_stream,captured)')
            if 'sample_ready' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute('alter table frames add column sample_ready integer not null default 1')
            if 'owner' not in {r[1] for r in c.execute('pragma table_info(inflight)')}:
                # Older runs held process-local work only. The profile lease excludes
                # a running legacy app on upgrade. Never discard the frames themselves.
                c.execute('drop table inflight')
                c.execute('''create table inflight(frame text, owner integer, users integer not null default 1,
                             primary key(frame,owner))''')
            self._reap_holders(c)
            if 'environment_sample' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute('alter table frames add column environment_sample integer not null default 1')
            if 'person_sample' not in {r[1] for r in c.execute('pragma table_info(frames)')}:
                c.execute('alter table frames add column person_sample integer not null default 1')
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as c:
                c.execute('pragma journal_mode=wal')
                c.execute('pragma synchronous=normal')
        except sqlite3.Error:
            pass

    def set_capture(self, subject, capture_id):
        """Switch the live view atomically. Historical frames and bindings keep their IDs."""
        with self.db() as c:
            c.execute('begin immediate')
            if not capture_id or not self._capture_matches(c, subject, capture_id):
                c.execute('delete from slow_views where subject=?',(subject,))
                c.execute('delete from slow_quick_notes where subject=?',(subject,))
                c.execute('delete from person_path_samples where subject=?',(subject,))
            if capture_id:
                c.execute('insert or replace into live_capture values(?,?)', (subject, capture_id))
            else:
                c.execute('delete from live_capture where subject=?', (subject,))
            c.execute('delete from current where subject=?', (subject,))
            c.execute('delete from completed_current where subject=?', (subject,))
            c.execute('delete from sample_current where subject=?', (subject,))
        with self._status_lock:
            self._briefs.pop(subject,None)
        self.recent_video.clear(subject)

    def video_window(self, subject, anchor, *, slow=False):
        with self.db() as c:
            row = c.execute("""select f.capture_id,f.source,f.captured,json_extract(e.metadata,'$.video_run') as run
                from frames f join live_capture l on l.subject=f.subject and l.capture_id=f.capture_id
                join envelopes e on e.frame=f.id where f.subject=? and f.id=?""", (subject, anchor)).fetchone()
        if row and row['run']:
            return self.recent_video.freeze((subject,row['capture_id'],row['source'],row['run']), row['captured'], slow=slow)

    @staticmethod
    def _capture_matches(c, subject, capture_id):
        owner = c.execute('select capture_id from live_capture where subject=?', (subject,)).fetchone()
        if owner is None:
            return not capture_id  # Standalone/offline vision processing.
        return bool(capture_id) and owner[0] == capture_id

    def capture_matches(self, subject, capture_id):
        with self.db() as c:
            return self._capture_matches(c, subject, capture_id)

    @staticmethod
    def _contact_bounds(c, subject, snapshot, reviewed_frame, now):
        """One capture and one time-ordered interval from trigger through review to latest."""
        return c.execute("""select seen.field_stream,seen.captured,seen.rowid as seq,seen.asset,
            s.reason,s.field_record,f.id as origin,f.captured as first_at,f.rowid as first_seq,
            last.id as latest,last.captured as last_at,last.rowid as last_seq,
            (formed.snapshot=s.id or (s.reason='brief_contact' and
                (latest_formed.id is null or latest_formed.captured<=s.captured))) as current
            from snapshots s join frames f on f.id=s.frame and f.subject=s.subject
            left join completed_current formed on formed.subject=s.subject
            left join snapshots latest_formed on latest_formed.id=formed.snapshot
            join live_capture l on l.subject=s.subject and l.capture_id=f.capture_id
            join sample_current u on u.subject=s.subject join frames last on last.id=u.frame
            join frames seen on seen.id=coalesce(?,s.frame) and seen.field_stream=f.field_stream
            where s.subject=? and s.id=? and s.frame=s.description_frame and f.source!='photo'
            and last.capture_id=f.capture_id and last.source=f.source and last.field_stream=f.field_stream
            and seen.sample_ready=1 and seen.captured>=?
            and (seen.captured,seen.rowid) between (f.captured,f.rowid) and (last.captured,last.rowid)""",
            (reviewed_frame, subject, snapshot, now-VISUAL_CONTACT_SECONDS)).fetchone()

    def contact_is_live(self, subject, snapshot, *, reviewed_frame=None):
        """At admission use the trigger's age; after review use only evidence the reviewer saw."""
        with self.db() as c:
            c.execute('begin')
            row = self._contact_bounds(c, subject, snapshot, reviewed_frame, time())
            if not row or not row['current']:
                return False
            if not reviewed_frame or reviewed_frame == row['latest']:
                return True
            if self._samples_unchanged(c, row, row['last_at'], row['last_seq']):
                return True
            return reviewed_frame == row['origin'] and bool(self._continuous_contact(c, row))

    def greeting_scope(self, subject, snapshot, reviewed_frame, *, public):
        """Return the remaining evidence: the reviewed scene, just the listener, or neither.

        None means only the latest measurement is pending. A missing earlier
        sample or any conflict breaks continuity permanently for this review.
        """
        from .evidence import lone_face_track, measured_person_tracks

        now = time()
        with self.db() as c:
            c.execute('begin')
            row = self._contact_bounds(c, subject, snapshot, reviewed_frame, now)
            if not row or row['first_at'] < now - VISUAL_CONTACT_SECONDS or row['last_at'] > now:
                return ''
            stream, first, last = row['field_stream'], row['first_seq'], row['last_seq']
            if c.execute("""select 1 from field_selections where stream=? and start_seq>? and seq<=? limit 1""",
                         (stream, first, last)).fetchone():
                return ''
            if row['current'] and reviewed_frame == row['latest']:
                return 'scene'
            if not public or not self.config.face_enabled:
                return ''
            samples = c.execute("""select f.rowid, f.id, f.captured, f.sample_ready, d.data, face.data
                from frames f left join evidence d on d.frame=f.id and d.module='local_detection'
                left join evidence face on face.frame=f.id and face.module='face'
                where f.field_stream=? and (f.captured,f.rowid) between (?,?) and (?,?)
                order by f.captured,f.rowid""", (stream, row['first_at'], first, row['last_at'], last))
            body = listener = None
            for seq, frame, captured, ready, detection, face in samples:
                if not ready or not detection:
                    return None if seq == last else ''
                sample = dict(field_stream=stream, field_start=first, frame=frame,
                              captured=captured, analysis=(json.loads(detection), json.loads(face or '{}')))
                people = measured_person_tracks(sample)
                if not people or len(people) != 1 or (body and body != people):
                    return ''
                body = people
                if (captured, seq) >= (row['captured'], row['seq']):
                    if not face and seq == last:
                        return None
                    person = lone_face_track(sample)
                    if not person or (listener and listener != person):
                        return ''
                    listener = person
            return 'listener' if listener else ''

    def delayed_review_sample(self, subject, snapshot, frame=None):
        """Bind a late completion to an independently sampled, still live view."""
        now = time()
        with self.db() as c:
            c.execute('begin')
            row = c.execute("""select origin.field_stream,origin.captured,origin.rowid as seq,origin.asset,s.field_record,s.reason,
                seen.id as frame,seen.captured as at,seen.rowid as seen_seq,seen.asset as seen_asset,
                last.captured as last_at,last.rowid as last_seq
                from completed_current formed join snapshots s on s.id=formed.snapshot
                join frames origin on origin.id=s.description_frame and origin.id=s.frame
                join live_capture live on live.subject=formed.subject and live.capture_id=origin.capture_id
                join sample_current latest on latest.subject=formed.subject join frames last on last.id=latest.frame
                join frames seen on seen.id=coalesce(?,latest.frame)
                where formed.subject=? and s.id=? and origin.source!='photo' and origin.capture_id!=''
                and last.field_stream=origin.field_stream and seen.field_stream=origin.field_stream
                and seen.sample_ready=1 and last.sample_ready=1 and origin.captured<seen.captured
                and seen.captured-origin.captured<=? and seen.captured between ? and ?
                and (seen.captured,seen.rowid)<=(last.captured,last.rowid) and last.captured<=?""",
                (frame,subject,snapshot,self.config.main_scene_seconds,now-VISUAL_CONTACT_SECONDS,now,now)).fetchone()
            if not row:
                return None
            prior_contact = self._continuous_contact(c, row)
            if not self._samples_unchanged(c,row,row['last_at'],row['last_seq'],max_gap=12):
                if not prior_contact:
                    return None
                # A newer change after the review may require a different response.
                reviewed = dict(field_stream=row['field_stream'],captured=row['at'],seq=row['seen_seq'],asset=row['seen_asset'])
                if not self._samples_unchanged(c,reviewed,row['last_at'],row['last_seq'],max_gap=12):
                    return None
            sample = {'id':row['frame'],'frame':row['frame'],'captured':row['at'],
                      'analysis':labels.frame_evidence(c,subject,row['frame'])}
            if prior_contact:
                sample['prior_contact'] = {'距这次采样秒数':round(row['at']-row['captured'],1),
                    '当时观察':prior_contact, '随后观察':'连续采样中同一人一直在场。'}
        # The camera may already have sampled another frame while the fast visual
        # background was being completed. Prefer the actual recent interpretation.
        if frame is None:
            brief = self.jev_background(subject,sample['frame'])
            if (brief and brief['frame'] != sample['frame'] and brief['kind'] in ('scene','change')
                    and now-VISUAL_CONTACT_SECONDS < brief['captured'] and brief['captured'] > row['captured']):
                earlier = self.delayed_review_sample(subject,snapshot,brief['frame'])
                if earlier:
                    return earlier
        return sample

    @staticmethod
    def _continuous_contact(c, row):
        field = json.loads(row['field_record'] or '{}')
        cue = field.get('initiative', '')
        contact = field.get('contact')
        if not cue or not contact or cue.startswith('待观察核对：'):
            return ''
        if c.execute("""select 1 from field_selections where stream=? and start_seq>? and seq<=? limit 1""",
                     (row['field_stream'],row['seq'],row['last_seq'])).fetchone():
            return ''
        # The cue belongs to the earlier sample. Movement is expected after a
        # greeting; retain the encounter only while one unambiguous face remains.
        samples = c.execute("""select f.captured, json_extract(e.data,'$.result.faces')
            from frames f left join evidence e on e.frame=f.id and e.module='face'
                and json_extract(e.data,'$.status')='completed'
            where f.field_stream=? and (f.captured,f.rowid) between (?,?) and (?,?)
            order by f.captured,f.rowid""", (row['field_stream'],row['captured'],row['seq'],
                                            row['last_at'],row['last_seq']))
        previous, face = row['captured'], None
        for at, faces_json in samples:
            faces = json.loads(faces_json or '[]')
            if at - previous > 12 or len(faces) != 1 or faces[0].get('ambiguous') or not faces[0].get('face'):
                return ''
            if face and face != faces[0]['face']:
                return ''
            face, previous = faces[0]['face'], at
        return contact if face else ''

    @staticmethod
    def _samples_unchanged(c, original, through, through_seq, *, max_gap=None):
        """Every intervening sample must be identical or locally measured unchanged."""
        changed = c.execute("""with samples as (
            select f.*,lag(f.captured,1,?) over(order by f.captured,f.rowid) as prior from frames f
            where f.field_stream=? and (f.captured,f.rowid)>(?,?) and (f.captured,f.rowid)<=(?,?))
            select 1 from samples f
            left join evidence e on e.frame=f.id and e.module='local_detection'
            where f.captured-f.prior>? or (f.asset!=? and (json_extract(e.data,'$.status') is not 'completed'
                or json_extract(e.data,'$.result.comparable') is not 1
                or json_extract(e.data,'$.result.changed') is not 0)) limit 1""",
            (original['captured'], original['field_stream'], original['captured'], original['seq'], through, through_seq,
             max_gap,original['asset'])).fetchone()
        return changed is None

    def live_people_samples(self, subject, snapshot_id, anchor):
        return [(at, people) for at, people, _ in self.speech_face_samples(subject, snapshot_id, anchor)]

    def speech_face_samples(self, subject, snapshot_id, anchor, *, include_observation=False, include_frame=False):
        """Contemporaneous faces, including unnamed ones that can connect adjacent turns."""
        from .evidence import visible_people, lone_face_track
        with self.db() as c:
            c.execute('begin')
            # The camera can be several frames ahead by the end of speech recognition.
            # Include intermediate samples, bounded by this input's frozen capture.
            now = time()
            rows = c.execute("""select f.id as frame,f.captured,f.field_stream,
                (select s.description from snapshots s where ? and s.subject=f.subject and s.frame=f.id
                    and s.description_frame=f.id and s.described_at=f.captured and s.model not in ('','local')
                    and s.description!='' order by s.completed desc limit 1) as observation,
                coalesce((select s.start_seq from field_selections s where s.stream=f.field_stream
                    and (s.captured,s.seq)<=(f.captured,f.rowid) order by s.captured desc,s.seq desc limit 1),0) as field_start
                from frames f join live_capture l on l.subject=f.subject and l.capture_id=f.capture_id
                join sample_current u on u.subject=f.subject join frames latest on latest.id=u.frame
                join frames bound on bound.id=coalesce(nullif(?,''),(select frame from snapshots
                    where subject=? and id=? and frame=description_frame))
                where f.subject=? and bound.subject=f.subject and f.source!='photo' and f.sample_ready=1
                and f.field_stream=bound.field_stream and latest.field_stream=bound.field_stream
                and f.captured between ? and ? and (f.captured,f.rowid)<=(bound.captured,bound.rowid)
                order by f.captured desc,f.rowid desc""",
                (include_observation,anchor,subject,snapshot_id,subject,now-12,now)).fetchall()
            result = []
            for row in rows:
                sample = dict(row)
                sample['analysis'] = labels.frame_evidence(c, subject, sample['frame'])
                facts = (sample['captured'], visible_people(sample), lone_face_track(sample))
                if include_observation:
                    facts = (*facts, sample['observation'])
                result.append((*facts, sample['frame']) if include_frame else facts)
            return result

    def frame_is_live(self, subject, frame, capture_id):
        with self.db() as c:
            return bool(c.execute("""select 1 from frames f
                join sample_current u on u.subject=f.subject join frames latest on latest.id=u.frame
                where f.subject=? and f.id=? and f.capture_id=? and latest.capture_id=f.capture_id
                and latest.source=f.source and (f.source!='photo' or latest.id=f.id)
                and (f.capture_id='' or latest.field_stream=f.field_stream)""",
                (subject, frame, capture_id)).fetchone())

    def live_spatial_scope(self, subject, frame, capture_id):
        """A completed camera view can contribute only within its still-current field."""
        with self.db() as c:
            c.execute('begin')
            row = c.execute("""select latest.id from frames f
                join live_capture cap on cap.subject=f.subject and cap.capture_id=f.capture_id
                join sample_current u on u.subject=f.subject join frames latest on latest.id=u.frame
                where f.subject=? and f.id=? and f.capture_id=? and f.source!='photo' and f.sample_ready=1
                and (f.captured,f.rowid)<=(latest.captured,latest.rowid)
                and latest.field_stream=f.field_stream""",(subject,frame,capture_id)).fetchone()
            if row:
                scene = observed_places.scene_at(c,subject,frame)
                if scene and scene == observed_places.scene_at(c,subject,row[0]):
                    return scene

    def preceding_place_frame(self, subject, frame, capture, place, candidates):
        """Find a recent spatial observation in the exact witnessed visit named on this frame."""
        if not candidates:
            return ''
        with self.db() as c:
            scene = observed_places.scene_at(c, subject, frame, witness=True)
            anchor = c.execute('select captured from frames where subject=? and id=? and capture_id=?',
                               (subject, frame, capture)).fetchone()
            if not scene or not anchor:
                return ''
            visit = observed_places.visit_key(subject, scene)
            if not c.execute('select 1 from witnessed_place_names where subject=? and visit=? and at=? and named=?',
                             (subject, visit, anchor['captured'], place)).fetchone():
                return ''
            for candidate in candidates:
                seen = c.execute('select captured from frames where subject=? and id=? and capture_id=?',
                                 (subject, candidate, capture)).fetchone()
                if (seen and 0 <= anchor['captured'] - seen['captured'] <= self.config.recent_scene_seconds
                        and observed_places.scene_at(c, subject, candidate, witness=True) == scene):
                    return candidate
        return ''

    def active_place_sources(self, subject, place):
        """Ground a stored sighting only in place reports that are still active."""
        with self.db() as c:
            return {r[0] for r in c.execute('select distinct basis from active_place_facts where subject=? and place_id=?',
                                         (subject, place))}

    def spoken_place_fact(self, subject, frame, input_id):
        """Return the current name grounded on this exact frame and speech input."""
        with self.db() as c:
            row = c.execute("""select place,place_id,capture,observation,spoken_at,feature_snapshot
                from active_place_facts where subject=? and frame=? and basis=?
                order by fact_order desc limit 1""",(subject,frame,input_id)).fetchone()
            return dict(row) if row else None

    def place_report(self, subject, input_id):
        """Find the camera frame actually associated with this utterance, including a raw sample."""
        with self.db() as c:
            row = c.execute("""select frame,place,place_id,capture,observation,spoken_at,feature_snapshot
                from active_place_facts where subject=? and basis=? order by fact_order desc limit 1""",
                (subject,input_id)).fetchone()
            return dict(row) if row else None

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as c, c:
            c.row_factory = sqlite3.Row
            c.execute('pragma busy_timeout=10000')
            c.execute('pragma synchronous=normal')
            yield c

    def prepare_image(self, data, *, with_preview=False):
        from PIL import Image, ImageOps
        if not data or len(data) > self.config.max_image_bytes:
            raise ValueError("image exceeds upload limit")
        try:
            with Image.open(BytesIO(data)) as original:
                if original.width * original.height > 24_000_000:
                    raise ValueError("image dimensions exceed limit")
                image = ImageOps.exif_transpose(original).convert("RGB")
                image.thumbnail((1600, 1600))
                out = BytesIO()
                image.save(out, "JPEG", quality=82)
                if with_preview:
                    preview = image.resize((64, 64))
                    # Compare color and luminance together without a second decode.
                    preview.putalpha(preview.convert('L'))
                    return out.getvalue(), preview
        except OSError as exc:
            raise ValueError("invalid image data") from exc
        return out.getvalue()

    def add_frame(self, subject, data, captured, source="visual", *, capture_id="", source_time=None, clock_offset=0, clock_uncertainty=0):
        return self.add_prepared_frame(subject, self.prepare_image(data), captured, source, capture_id=capture_id,
                                       source_time=source_time, clock_offset=clock_offset, clock_uncertainty=clock_uncertainty)

    def add_prepared_frame(self, subject, encoded, captured, source, *, capture_id="", source_time=None,
                           clock_offset=0, clock_uncertainty=0, live_sample=False, defer_current=False, video_run='',
                           environment_sample=True, person_sample=True):
        if not subject or not source or not isinstance(captured, (int, float)):
            raise ValueError("invalid visual envelope")
        import math
        if not math.isfinite(captured) or captured <= 0 or captured > time() + 60:
            raise ValueError("invalid capture time")
        asset = sha256(encoded).hexdigest()
        frame = uuid4().hex
        from dataclasses import asdict
        from jshi.core.media import MediaEnvelope
        envelope = MediaEnvelope(source, 'image', captured, time(), frame,
                                 captured if source_time is None else source_time, clock_offset, clock_uncertainty)
        with self._reference_write() as c:
            if not self._capture_matches(c, subject, capture_id):
                return None
            previous = c.execute("""select f.source,f.capture_id,f.captured,f.field_stream from sample_current u
                    join frames f on f.id=u.frame where u.subject=?""",(subject,)).fetchone()
            if live_sample and previous and previous['capture_id'] == capture_id and previous['captured'] >= captured:
                return None
            same_view = (previous and capture_id and source!='photo' and previous['capture_id']==capture_id
                         and previous['source']==source and previous['captured']<=captured)
            stream = previous['field_stream'] if same_view else frame
            c.execute("insert or ignore into assets values(?,?,?)", (asset, encoded, len(encoded)))
            c.execute("""insert into frames(id,subject,source,captured,received,asset,capture_id,source_asset,
                      field_stream,sample_ready,environment_sample,person_sample) values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (frame,subject,source,captured,time(),asset,capture_id,asset,stream,int(not defer_current),
                       int(environment_sample),int(person_sample)))
            if live_sample or defer_current:
                self._hold(c, frame)
            metadata = asdict(envelope)
            if video_run:
                metadata['video_run'] = video_run
            c.execute('insert into envelopes values(?,?)', (frame,json.dumps(metadata)))
            if not defer_current:
                self._select_sample(c,subject,frame)
        with self._status_lock:
            self._pending_bytes += len(encoded)
        return frame

    @staticmethod
    def _select_sample(c, subject, frame):
        c.execute('''insert into sample_current values(?,?) on conflict(subject) do update set frame=excluded.frame
            where (select captured from frames where id=excluded.frame) >=
                  (select captured from frames where id=sample_current.frame)''', (subject, frame))
        # A newly selected lens or attachment starts with its own observation.
        for table in ('current', 'completed_current'):
            c.execute(f"""delete from {table} where subject=? and snapshot in (
                select s.id from snapshots s join frames f on f.id=s.frame
                join sample_current u on u.subject=s.subject join frames newest on newest.id=u.frame
                where s.subject=? and (f.source != newest.source or
                    (f.capture_id!='' and f.field_stream!=newest.field_stream)))""", (subject, subject))

    def field_original(self, subject, frame):
        with self.db() as db:
            row = db.execute('select a.data from frames f join assets a on a.id=f.source_asset where f.subject=? and f.id=?',
                             (subject,frame)).fetchone()
            if row is None:
                row = db.execute('select image from slow_views where subject=? and frame=?', (subject,frame)).fetchone()
        return bytes(row[0]) if row else None

    def image(self, frame, subject):
        with self.db() as c:
            row = c.execute("select a.data from frames f join assets a on a.id=f.asset where f.id=? and f.subject=?",
                            (frame, subject)).fetchone()
        if row is None:
            raise KeyError("photo unavailable")
        return bytes(row[0])

    def focus_detail(self, subject, frame, box):
        with self.db() as c:
            row = c.execute("""select a.data,f.captured from frames f join assets a on a.id=f.source_asset
                where f.id=? and f.subject=? and f.asset=f.source_asset""", (frame, subject)).fetchone()
        if not row:
            raise KeyError('该帧的清晰像素已释放')
        return encoded_view(row['data'], box), row['captured']

    def memory_view(self, subject, frame, target='', region=None):
        with self.db() as c:
            row = c.execute("""select a.data from visual_views v join assets a on a.id=v.asset
                where v.subject=? and v.frame=? and target=? and region=?""",
                (subject, frame, target, json.dumps(region, separators=(',', ':')))).fetchone()
        if row:
            return bytes(row[0])
        if target:
            raise KeyError('焦点图不可用')
        return encoded_view(self.image(frame, subject), side=self.config.overview_side)  # pre-migration retained photo

    def focus_targets(self, subject, frame):
        return self.focus_targets_many(subject, (frame,)).get(frame, [])

    def focus_targets_many(self, subject, frames):
        frames = tuple(dict.fromkeys(frames))
        result = {}
        if frames:
            with self.db() as c:
                for start in range(0, len(frames), 400):
                    batch = frames[start:start + 400]
                    slots = ','.join('?' for _ in batch)
                    rows = c.execute(f"""select frame,target,region from visual_views
                        where subject=? and target!='' and frame in ({slots})
                        order by frame,target,region""", (subject, *batch))
                    for frame, target, region in rows:
                        result.setdefault(frame, []).append((target, json.loads(region)))
        return result

    def prior_observation(self, subject, frame, *, independent=False):
        with self.db() as c:
            row = c.execute("""select * from snapshots where subject=? and frame=? and description_frame=frame
                and described_at>0 and reason not in ('recall_image','observation_result')
                and (?=0 or model not in ('','local'))
                order by completed desc limit 1""", (subject,frame,independent)).fetchone()
            return self._snapshot_row(c,row) if row else None

    def was_presented(self, subject, sources, frame):
        with self.db() as c:
            return any(c.execute("""select 1 from media_sources m join snapshots s on s.id=m.snapshot
                where m.subject=?1 and m.source_id=?2 and s.frame=?3 and s.reason='main_image'
                union all select 1 from cognition_images i where i.subject=?1 and i.frame=?3
                and i.role in ('current','recent','video_frame') and i.status='accepted'
                and i.reason='capacity' and exists(select 1 from json_each(i.source_ids) where value=?2)""",
                (subject,source,frame)).fetchone() for source in sources)

    def save_focus(self, subject, snapshot, target, box, source_id):
        if not target.strip() or len(target)>80 or not source_id:
            return False
        with self.db() as c:
            c.execute('begin immediate')
            row = c.execute('select frame,description_frame from snapshots where subject=? and id=?',
                            (subject,snapshot)).fetchone()
            if not row or row[0]!=row[1]:
                return False
            binding = source_id + ':focus:' + row[0]
            existing = c.execute('select retain_photo,snapshot from bindings where subject=? and source_id=?',
                                 (subject, binding)).fetchone()
            if existing and (not existing[0] or existing[1] != snapshot):
                return False
            if not retain_view(c, subject, row[0], '', None, self.config):
                return False
            saved = retain_view(c, subject, row[0], target, box, self.config)
            c.execute("insert or ignore into bindings values(?,?,?,1)",
                      (subject,binding,snapshot))
            if saved:
                c.execute('insert or ignore into focus_bindings values(?,?,?,?,?)',
                          (subject, row[0], target, json.dumps(box, separators=(',', ':')), binding))
            c.execute('insert or ignore into media_sources values(?,?,?)',(subject,source_id,snapshot))
            return saved

    def archive_catalog(self, subject):
        with self.db() as c:
            tiers = {(r[0],r[1]): r[2] for r in c.execute(
                'select kind,owner,tier from archive_tiers where subject=?', (subject,))}
            places = [r[0] for r in c.execute('select distinct place from active_place_facts where subject=? order by place', (subject,))]
        return tiers, places

    def important_person(self, subject, person):
        # Optional collection must never wait behind a camera writer.
        from jshi.recognition import portrait_budget
        try:
            return portrait_budget.important(self.path, subject, person)
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return False
            raise

    def set_archive_tier(self, subject, kind, owner, tier):
        if kind not in ('person','place') or not owner or tier not in ('ordinary','important'):
            raise ValueError('档案或档位无效')
        with self.db() as c:
            c.execute('insert or replace into archive_tiers values(?,?,?,?)',(subject,kind,owner,tier))

    def archive_frames(self, subject, kind, owner):
        with self.db() as c:
            if kind == 'place':
                # Recover a representative from older place facts while its pixels still exist.
                if not c.execute('select 1 from place_views where subject=? and place=?',(subject,owner)).fetchone():
                    c.execute('begin immediate')
                    fact = c.execute("""select p.frame,p.feature,p.layout from active_place_facts p join frames f
                        on f.id=p.frame and f.subject=p.subject where p.subject=? and p.place=?
                        order by p.captured limit 1""",(subject,owner)).fetchone()
                    if fact:
                        self._retain_place(c,subject,owner,fact['frame'],fact['layout'] if fact['layout']!='[]' else fact['feature'])
                return [r[0] for r in c.execute("""select distinct p.frame from place_views p join frames f
                    on f.id=p.frame where p.subject=? and p.place=? order by f.captured""",(subject,owner))]
            return [r[0] for r in c.execute("""select distinct s.description_frame from encounter_photos p
                join events e on e.subject=p.subject and e.event_id=p.event and e.snapshot=p.snapshot
                join snapshots s on s.id=e.snapshot where p.subject=? and p.person=? and e.retain_photo=1
                order by s.captured desc""",(subject,owner))]

    def _retain_place(self, c, subject, place, frame, signature):
        old = c.execute("""select v.signature, f.captured from place_views v join frames f on f.id=v.frame
            where v.subject=? and v.place=? order by f.captured""",(subject,place)).fetchall()
        at = c.execute('select captured from frames where subject=? and id=?',(subject,frame)).fetchone()
        if not at:
            return
        if old:
            important = c.execute("select 1 from archive_tiers where subject=? and kind='place' and owner=? and tier='important'",
                                  (subject,place)).fetchone()
            if not important or any(row['signature']==signature for row in old):
                # Preserve the first photo and a later visit even if the layout remains similar.
                if at[0]-old[-1]['captured'] < 86400:
                    return
                signature = '@recent-visit'
        if retain_view(c, subject, frame, '', None, self.config):
            c.execute("""insert into place_views values(?,?,?,?) on conflict(subject,place,signature)
                do update set frame=excluded.frame""", (subject,place,signature,frame))

    def record_place(self, subject, frame, place, feature, observation, basis, detections=(), *,
                     feature_snapshot='', anchor='', speech_window=(), speaker_label='', spoken_at=None,
                     selected_place='', current_capture=''):
        with self.db() as c:
            c.execute('begin immediate')
            if current_capture:
                # Reject a stale camera or a changed visit before attaching an operator's choice.
                latest = c.execute("""select f.id,f.captured,f.field_stream from sample_current u
                    join frames f on f.id=u.frame join live_capture l on l.subject=u.subject
                    where u.subject=? and f.capture_id=l.capture_id and l.capture_id=? and f.source!='photo'""",
                    (subject, current_capture)).fetchone()
                if not latest or not image_current(dict(latest), time()) or (latest['id'] != frame and
                        (not (scene := observed_places.scene_at(c, subject, frame, witness=True))
                         or scene != observed_places.scene_at(c, subject, latest['id'], witness=True))):
                    raise ValueError('当前画面已切换，请刷新后重新选择')
            if speech_window and not feature_snapshot:
                # The speaker can identify the place before a vision model describes it.
                # Bind only a contemporaneous camera exposure from this input's frozen stream.
                start, end = speech_window
                if not (0 < start <= end and math.isfinite(end)) or feature or not anchor:
                    return None
                sample = c.execute("""select f.id from frames bound join frames f
                    on f.subject=bound.subject and f.field_stream=bound.field_stream
                    join live_capture live on live.subject=f.subject and live.capture_id=f.capture_id
                    where bound.subject=? and bound.id=? and f.source!='photo' and f.capture_id!=''
                    and f.sample_ready=1 and f.captured between ? and ?
                    and (f.captured,f.rowid)<=(bound.captured,bound.rowid)
                    order by abs(f.captured-?), f.captured desc limit 1""",
                    (subject,anchor,start-2,end+2,(start+end)/2)).fetchone()
                if not sample:
                    return None
                frame, spoken_at = sample['id'], start
                replay = c.execute("""select l.seq from active_place_facts p join place_labels l
                    on l.subject=p.subject and l.frame=p.frame and l.place=p.place
                    where p.subject=? and p.basis=? and p.observation=? order by l.seq desc limit 1""",
                    (subject,basis,observation)).fetchone()
                if replay:
                    return replay[0]
            if not c.execute('select 1 from frames where id=? and subject=?', (frame,subject)).fetchone():
                raise KeyError('照片不可用')
            key = ''
            pattern = None
            if feature_snapshot:
                if len(speech_window) != 2 or not all(type(t) in (float,int) and math.isfinite(t) for t in speech_window):
                    return None
                start, end = speech_window
                if not 0 < start <= end:
                    return None
                spoken_at = start
                # Name and appearance must belong to the same live visit, both at
                # the frozen speech boundary and when committing the association.
                verified = c.execute("""select f.field_stream,f.captured,f.rowid as seq,f.asset,s.description,
                    bound.captured as bound_at,bound.rowid as bound_seq from snapshots s join frames f on f.id=s.frame
                    join frames bound on bound.id=? and bound.field_stream=f.field_stream
                    join live_capture cap on cap.subject=s.subject and cap.capture_id=f.capture_id
                    join sample_current u on u.subject=s.subject join frames live on live.id=u.frame
                    where s.id=? and s.subject=? and s.frame=? and s.description_frame=s.frame
                    and s.described_at=f.captured and s.model not in ('','local') and s.reason not in ('recall_image','observation_result','main_image')
                    and instr(s.description,?)>0 and f.source!='photo' and f.field_stream=live.field_stream
                    and f.captured between ? and ? and (f.captured,f.rowid)<=(bound.captured,bound.rowid)
                    and (bound.captured,bound.rowid)<=(live.captured,live.rowid)
                    and not exists(select 1 from field_selections fs where fs.stream=f.field_stream
                        and coalesce(fs.witness_start,fs.start_seq)>f.rowid and (fs.captured,fs.seq)<=(live.captured,live.rowid))
                    and not exists(select 1 from snapshots x join frames xf on xf.id=x.frame
                        where xf.field_stream=f.field_stream and (xf.captured,xf.rowid)>(f.captured,f.rowid)
                        and (xf.captured,xf.rowid)<=(live.captured,live.rowid)
                        and coalesce(json_extract(x.field_record,'$.place_relation'),
                            json_extract(x.field_record,'$.scene_relation')) in ('unknown','uncertain','changed'))""",
                    (anchor, feature_snapshot, subject, frame, feature, start - 12, end + 2)).fetchone()
                if not verified:
                    return None
                if feature:
                    key = feature_key(feature, verified['description'])
                    if key:
                        pattern = view_pattern(c, verified['asset'])
                if verified['captured'] < start - 2:
                    nearby = c.execute("""select captured,rowid from frames where field_stream=? and sample_ready=1
                        and captured between ? and ? and (captured,rowid)<=(?,?)
                        order by captured desc,rowid desc limit 1""", (verified['field_stream'], start-2, end+2,
                        verified['bound_at'], verified['bound_seq'])).fetchone()
                    if not nearby or not self._samples_unchanged(c, verified, *nearby):
                        return None
                replay = c.execute("""select frame from place_facts where subject=? and place=? and basis=? and (feature=? or ?='')""",
                                   (subject, place, basis, feature, feature)).fetchone()
                if replay:
                    return c.execute('select max(seq) from place_labels where subject=? and frame=?',
                                     (subject, replay['frame'])).fetchone()[0]
            prior = place_experience(c, subject, frame, detections)
            scope_id = new_place_id(subject, place, frame)
            # A name can ground this visit. A matching name on an independently
            # similar storefront cannot establish that two visits share an address.
            if prior.get('place') == place and prior['status'] in ('reported','consistent'):
                scope_id = prior.get('place_id') or scope_id
            if selected_place:
                scope_id = selected_place
            previous = c.execute('select place from active_place_facts where subject=? and frame=? limit 1',
                                 (subject,frame)).fetchone()
            if previous is None or previous[0] != place:
                c.execute('insert into place_labels(subject,frame,place,basis,recorded) values(?,?,?,?,?)',
                          (subject,frame,place,basis,time()))
                c.execute('delete from place_views where subject=? and frame=? and place!=?',(subject,frame,place))
            c.execute("""insert or ignore into place_facts
                (subject,place,feature,observation,frame,capture,captured,basis,source,layout,feature_snapshot,feature_key,speaker_label,feature_pattern,spoken_at,place_id)
                select subject,?,?,?,id,capture_id,captured,?,source,?,?,?,?,?,?,? from frames where subject=? and id=?""",
                (place,feature,observation,basis,json.dumps(layout_signature(detections)),feature_snapshot,key,speaker_label,pattern,spoken_at,scope_id,subject,frame))
            layout = layout_signature(detections)
            self._retain_place(c, subject, place, frame, json.dumps(layout) if layout else feature)
            from .place_views import _retain_original, learn_preceding_views
            if selected_place or feature_snapshot:
                original = c.execute('select id as frame,asset from frames where id=? and subject=?',
                                     (frame,subject)).fetchone()
                fact = c.execute('select fact_order from active_place_facts where subject=? and frame=? and place_id=? '
                                 'order by fact_order desc limit 1',(subject,frame,scope_id)).fetchone()
                if original and fact:
                    _retain_original(c,subject,fact[0],original,self.config)
            learn_preceding_views(c, subject, frame, self.config)
            observed_places.link_name(c, subject, frame, scope_id)

            if (speech_window or current_capture) and not feature:
                # Processing speech and describing a frame can finish in either order.
                snapshots = c.execute("""select s.id from frames origin join frames f
                    on f.subject=origin.subject and f.field_stream=origin.field_stream
                    join snapshots s on s.frame=f.id and s.subject=f.subject
                    where origin.id=? and f.captured between origin.captured and origin.captured+?
                    and s.frame=s.description_frame and s.described_at=s.captured and s.model not in ('','local')
                    order by f.captured,s.completed""", (frame,self.config.recent_scene_seconds)).fetchall()
                for seen in snapshots:
                    self._complete_pending_place(c, subject, seen['id'])

            return c.execute('select max(seq) from place_labels where subject=? and frame=?',
                             (subject,frame)).fetchone()[0]

    def _complete_pending_place(self, c, subject, snapshot):
        """Attach one later independent feature to the last named place in this uninterrupted visit."""
        row = c.execute("""select p.fact_order,p.feature,p.feature_snapshot,p.spoken_at,p.basis,p.place,s.description,s.detections,
            s.frame,f.asset,exists(select 1 from field_selections fs where fs.stream=f.field_stream and coalesce(fs.witness_start,fs.start_seq)>old.rowid
                and (fs.captured,fs.seq)<=(f.captured,f.rowid)) as scene_break
            from snapshots s join frames f on f.id=s.frame join active_place_facts p
            on p.subject=s.subject and p.capture=f.capture_id and p.source=f.source
            join frames old on old.id=p.frame and old.field_stream=f.field_stream
            where s.id=? and s.subject=? and s.frame=s.description_frame and s.described_at=f.captured and s.model not in ('','local')
            and s.reason not in ('recall_image','observation_result','main_image','sample','local_detection')
            and p.captured between f.captured-? and f.captured
            and (old.id=f.id or coalesce(json_extract(s.field_record,'$.place_relation'),json_extract(s.field_record,'$.scene_relation'))='same' or
                (json_extract(s.field_record,'$.scene_relation') is null and (f.asset=old.asset or s.change_degree in ('low','none'))))
            and not exists(select 1 from snapshots x join frames xf on xf.id=x.frame
                where xf.field_stream=f.field_stream and (xf.captured,xf.rowid)>(old.captured,old.rowid)
                and (xf.captured,xf.rowid)<=(f.captured,f.rowid)
                and coalesce(json_extract(x.field_record,'$.place_relation')!='same',
                    x.change_degree='high' or json_extract(x.field_record,'$.scene_relation') in ('new','uncertain')))
            order by p.captured desc,p.fact_order desc limit 1""", (snapshot, subject, self.config.recent_scene_seconds)).fetchone()
        if not row or row['feature'] or row['scene_break'] or not (
                row['feature_snapshot'] or row['spoken_at'] or row['basis'].startswith('sidebar-place:')):
            return
        layout = layout_signature(json.loads(row['detections']))
        details = visual_details(row['description'])
        if details:
            feature = details[0]
            key = feature_key(feature, row['description'])
            c.execute("""update or ignore place_facts set feature=?,feature_key=?,feature_snapshot=?,layout=?,feature_pattern=?
                where rowid=?""", (feature, key, snapshot, json.dumps(layout), view_pattern(c, row['asset']), row['fact_order']))
            self._retain_place(c, subject, row['place'], row['frame'], json.dumps(layout))

    def add_evidence(self, subject, frame, rows, *, publish_sample=False):
        with self.db() as c:
            c.execute('begin immediate')
            sample = c.execute('select capture_id from frames where id=? and subject=?',(frame,subject)).fetchone()
            if not sample:
                raise KeyError('photo unavailable')
            if publish_sample and not self._capture_matches(c,subject,sample['capture_id']):
                return False
            for row in rows:
                if row['frame'] != frame:
                    raise ValueError('evidence belongs to another frame')
                c.execute('insert or replace into evidence values(?,?,?)',
                          (frame, row['module'], json.dumps(row, ensure_ascii=False)))
            if publish_sample:
                c.execute('update frames set sample_ready=1 where id=?',(frame,))
                self._select_sample(c,subject,frame)
            return True

    def annotation_revision(self, subject):
        with self.db() as c:
            return labels.annotation_revision(c, subject)

    def evidence(self, frame, subject):
        self.frame(frame, subject)
        with self.db() as c:
            return labels.frame_evidence(c, subject, frame)

    def current_association(self, subject, *, frame=None, face=None):
        """Offer only a recent live measurement. Recheck continuity up to a submitted frame."""
        from jshi.recognition.face_register import read_face_register
        empty = dict(faces=[], valid_for_ms=0, stream='')
        if (frame is None) != (face is None):
            return empty
        now = time()
        with self.db() as c:
            rows = c.execute("""select f.id,f.captured,f.field_stream,e.data,a.id as asset
                from sample_current u join frames latest on latest.id=u.frame and latest.subject=u.subject
                join live_capture l on l.subject=u.subject and l.capture_id=latest.capture_id
                join frames f on f.subject=u.subject and f.capture_id=l.capture_id
                    and f.source=latest.source and f.field_stream=latest.field_stream
                join evidence e on e.frame=f.id and e.module='face'
                left join assets a on a.id=f.asset
                where u.subject=? and latest.source!='photo' and latest.captured<=?
                    and f.captured>? and f.captured<=latest.captured
                order by f.captured desc,f.rowid desc""", (subject, now, now - QUICK_FACE_SECONDS))
            for row in rows:
                evidence = json.loads(row['data'])
                measured = (evidence.get('result') or {}).get('faces', ())
                if evidence.get('status') != 'completed' or len(measured) != 1:
                    return empty
                eligible = labels.associable_faces(measured)
                if not eligible or (face is not None and face not in eligible):
                    return empty
                key, candidate = next(iter(eligible.items()))
                if candidate.get('object_id') or candidate.get('candidate_object_id'):
                    return empty
                if frame is None or row['id'] == frame:
                    break
            else:
                return empty
        box = candidate.get('box') or ()
        if not row['asset'] or len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
            return empty
        if read_face_register(self.root.parent, subject, references=[key]).get(key) != '':
            return empty
        remaining = int((row['captured'] + QUICK_FACE_SECONDS - time()) * 1000)
        if remaining <= 0:
            return empty
        choice = dict(face=key, frame=row['id'], captured=row['captured'], object_id='', box=box)
        return dict(faces=[choice], valid_for_ms=remaining, stream=row['field_stream'])

    def association_frames(self, subject):
        """Latest retained, directly measured crop for each selectable face."""
        from jshi.recognition.face_register import read_face_register
        photos = {}
        with self.db() as c:
            rows = c.execute("""select f.id,f.captured,e.data from frames f
                join evidence e on e.frame=f.id and e.module='face'
                join assets a on a.id=f.asset where f.subject=? order by f.captured desc,f.rowid desc""", (subject,))
            for frame, captured, data in rows:
                evidence = json.loads(data)
                if evidence.get('status') != 'completed':
                    continue
                measured = (evidence.get('result') or {}).get('faces', ())
                for key, face in labels.associable_faces(measured).items():
                    box = face.get('box') or ()
                    if key not in photos and len(box) == 4 and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1:
                        photos[key] = dict(face=key, frame=frame, captured=captured, box=box)
        owners = read_face_register(self.root.parent, subject, references=list(photos))
        return [dict(row, object_id=owners[key]) for key, row in photos.items() if key in owners]

    def frame(self, frame, subject):
        with self.db() as c:
            row = c.execute("select id,source,captured,received,asset,capture_id,field_stream from frames where id=? and subject=?", (frame, subject)).fetchone()
        if row is None:
            raise KeyError("photo unavailable")
        return dict(row)

    def publish(self, subject, frame, description, detections=(), reason="", model="", *, described_at=None, make_current=True, change_degree='unknown', change_reason='', field=None, reviewed_views=None, slow_group=None):
        if not description.strip():
            raise ValueError("empty environment description")
        if change_degree not in ('unknown', 'none', 'low', 'medium', 'high'):
            raise ValueError('invalid environment change degree')
        sid = uuid4().hex
        familiarity = None
        if make_current and model and model != 'local' and reason not in (
                'observation_result','recall_image','main_image','sample','local_detection'):
            with self.db() as reader:
                familiarity = match_previous_view(reader, subject, frame, description, detections, described_at, field)
        with self.db() as c:
            c.execute('begin immediate')
            f = c.execute("select captured,source,capture_id,field_stream from frames where id=? and subject=?", (frame, subject)).fetchone()
            if f is None:
                raise KeyError("photo unavailable")
            if make_current:
                if not self._capture_matches(c, subject, f['capture_id']):
                    return None
                selected = c.execute("""select f.source,f.field_stream from sample_current u join frames f on f.id=u.frame
                    where u.subject=?""", (subject,)).fetchone()
                if selected and (selected[0] != f['source'] or
                                 ((f['capture_id'] or f['source'] == 'photo') and selected[1] != f['field_stream'])):
                    return None
            description_frame = frame
            described_at = f[0] if described_at is None else described_at
            latest = c.execute("select s.* from current u join snapshots s on s.id=u.snapshot where u.subject=?", (subject,)).fetchone()
            completed_sid = sid
            if make_current and latest and latest['captured'] > f[0]:
                if model and model != 'local' and latest['described_at'] <= described_at:
                    completed_sid = uuid4().hex
                    c.execute('''insert into snapshots(id,subject,frame,captured,completed,description,detections,reason,model,
                        described_at,description_frame,change_degree,change_reason) values(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (completed_sid,subject,frame,f[0],time(),description.strip(),json.dumps(detections, ensure_ascii=False),
                         reason,model,described_at,description_frame,change_degree,change_reason))
                    # A fresh cloud description can accompany a newer local sample;
                    # retain both photo references and their separate observation times.
                    frame = latest['frame']
                    f = (latest['captured'],)
                    detections = json.loads(latest['detections'])
                else:
                    return None
            if model == 'local' and latest and reason != 'brief_contact':
                description_frame = latest['description_frame']
            if slow_group is not None and not slow_group.save(c, subject, description.strip()):
                raise ValueError('慢看图组已由另一轮更新')
            c.execute("insert into snapshots(id,subject,frame,captured,completed,description,detections,reason,model,described_at,description_frame) values(?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, subject, frame, f[0], time(), description.strip(), json.dumps(detections, ensure_ascii=False), reason, model,
                       described_at, description_frame))
            c.execute('update snapshots set change_degree=?,change_reason=? where id=?', (change_degree, change_reason, sid))
            if field is not None:
                c.execute('update snapshots set field_record=? where id=?',
                          (json.dumps(field, ensure_ascii=False), completed_sid))
            if familiarity:
                c.execute('update snapshots set familiarity=? where id=?',
                          (json.dumps(familiarity, ensure_ascii=False), completed_sid))
            if make_current:
                experience = place_experience(c, subject, frame, detections)
                if experience.get('status') == 'consistent' and experience.get('layout'):
                    self._retain_place(c, subject, experience['place'], frame, json.dumps(experience['layout']))
                c.execute("insert or replace into current values(?,?)", (subject, sid))
                if model != 'local':
                    c.execute('insert or replace into completed_current values(?,?)', (subject, completed_sid))
                    if reason not in ('observation_result','recall_image','main_image','sample','local_detection'):
                        from .field import update_selection
                        update_selection(c, subject, description_frame, self.config, reviewed_views)
                        observed_places.remember(c, subject, completed_sid, self.config)
                        if change_degree != 'high' or (field or {}).get('place_relation') == 'same':
                            self._complete_pending_place(c, subject, completed_sid)
                            from .place_views import learn_current_view
                            learn_current_view(c, subject, completed_sid, self.config)
        return self.snapshot(sid, subject)

    def snapshot(self, sid, subject):
        with self.db() as c:
            row = c.execute("select * from snapshots where id=? and subject=?", (sid, subject)).fetchone()
            if row is None:
                return None
            return self._snapshot_row(c, row)

    @staticmethod
    def _snapshot_row(c, row):
        result = dict(row)
        field = result.pop('field_record', None)
        if field:
            result['field'] = json.loads(field)
        result['image_available'] = bool(c.execute("select 1 from frames where id=? and subject=?", (row['frame'], row['subject'])).fetchone())
        result['detections'] = json.loads(result['detections'])
        result['analysis'] = labels.frame_evidence(c, row['subject'], row['frame'])
        result['environment_experience'] = place_experience(c,row['subject'],row['frame'],result['detections'])
        familiarity = result.pop('familiarity', None)
        if familiarity and result['environment_experience']['status'] in ('unknown','previously_reported'):
            result['environment_experience']['familiarity'] = observation_note(familiarity)
            prior_key = json.loads(familiarity).get('place_key')
            if prior_key:
                result['previous_place_candidate'] = prior_key
        scope = result['environment_experience'].pop('place_id', '')
        if scope:
            result['place_scope_id'] = scope
        envelope = c.execute('select metadata from envelopes where frame=?', (result['frame'],)).fetchone()
        result['envelope'] = json.loads(envelope[0]) if envelope else None
        if result['envelope']:
            result['envelope'].pop('video_run', None)
        return result

    def recent_field(self, subject, *, anchor_frame=None, label=None, include_anchor=True):
        from .field import recent_field
        if label is None and self.profiles is not None:
            label = self.known_visual_names().get
        return recent_field(self, subject, anchor_frame=anchor_frame, label=label, include_anchor=include_anchor)

    def known_visual_names(self):
        from jshi.core.person_names import visual_labels
        return visual_labels(self.profiles,{}) if self.config.face_enabled else {}

    def brief_place(self, subject, frame):
        from .field import _member_rows
        with self.db() as conn:
            conn.execute('begin')
            rows = _member_rows(conn, subject, [frame])
            if rows:
                place = place_experience(conn, subject, frame, json.loads(rows[0]['detections'] or '[]'))
                if place['status'] in ('reported', 'consistent'):
                    return {'地点':place['place'], '来源':'本帧地点陈述' if place['status']=='reported' else '现场布局支持',
                            **({'依据':place['basis'][:100]} if place.get('basis') else {})}
        return None

    def _brief_scope(self, subject, frame):
        # A confirmed scene break can arrive after the brief started. Its field
        # boundary is checked both before publication and on every JEV read.
        with self.db() as c:
            # A short SQLite commit can overlap sample publication; JEV should
            # still have a bounded fallback when a different writer holds it.
            c.execute('pragma busy_timeout=25')
            c.execute('begin')
            try:
                row = c.execute("""select f.rowid as seq,f.field_stream,f.captured,f.capture_id,
                    coalesce(fs.start_seq,0) as start_seq, coalesce(fs.place_start,fs.start_seq,0) as place_start
                    from frames f left join field_selections fs on fs.frame=(select s.frame from field_selections s
                        where s.stream=f.field_stream and (s.captured,s.seq)<=(f.captured,f.rowid)
                        order by s.captured desc,s.seq desc limit 1)
                    join sample_current u on u.subject=f.subject
                    join frames live on live.id=u.frame and live.field_stream=f.field_stream
                    where f.id=? and f.subject=? and f.sample_ready=1""",(frame,subject)).fetchone()
                return {**dict(row),'revision':labels.annotation_revision(c,subject,timeout=.025)} if row else None
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    return None
                raise

    def save_jev_background(self, subject, frame, text, frames, since, scene_start_seq, deadline, *,
                            revision=None, names=(), kind='', history_frame=None, timing=None, witnesses=None):
        """Keep a live result. An unspecified kind preserves older callers' unclassified text."""
        from time import monotonic
        scope = self._brief_scope(subject,frame)
        if not scope or scope['start_seq']!=scene_start_seq or not frames or frames[-1]!=frame:
            return False
        if revision is not None and scope['revision']!=revision:
            return False
        current_names = self.known_visual_names() if names else {}
        if any(current_names.get(owner)!=name for owner,name in names):
            return False
        with self._status_lock:
            if monotonic() >= deadline:
                return False
            from .slow_views import WINDOW
            with self.db() as db:
                proof = frames if witnesses is None else witnesses
                if proof:
                    db.execute('insert or replace into slow_quick_notes values(?,?,?,?,?,?,?,?,?)',
                           (subject, scope['field_stream'], frame, scope['captured'], since, json.dumps(scope['revision']),
                            json.dumps(names), text, json.dumps(proof)))
                db.execute('delete from slow_quick_notes where subject=? and captured < '
                           '(select max(captured) from slow_quick_notes where subject=?) - ?',
                           (subject,subject,WINDOW))
            results = self._briefs.setdefault(subject,deque(maxlen=self.config.field_capacity))
            prior = None
            for r in reversed(results):
                if (r['stream'], r['start_seq'], r['revision']) != (
                        scope['field_stream'], scene_start_seq, scope['revision']):
                    continue
                if r['seq'] >= scope['seq']:
                    return False
                if kind in ('change', 'same'):
                    # A long run of identical samples retains one dated observation,
                    # never a chain of records or a new timestamp for old words.
                    prior = (r['prior'] if r['kind'] == 'same' else
                             {k:r[k] for k in ('captured', 'text', 'names')})
                break
            results.append({'frame':frame,'captured':scope['captured'],'seq':scope['seq'],
                            'stream':scope['field_stream'],'start_seq':scene_start_seq,'since':since,
                            'revision':scope['revision'],'names':tuple(names),'prior':prior,
                            'kind':kind,'history_frame':history_frame,'timing':dict(timing or {}),'text':text,'frames':tuple(frames),'completed_at':time()})
            return True

    def jev_background(self, subject, anchor_frame):
        """Return the newest completed brief eligible for this frozen camera input."""
        if not anchor_frame:
            return None
        with self._status_lock:
            cached = tuple(self._briefs.get(subject,()))
        if not cached:
            return None
        scope = self._brief_scope(subject,anchor_frame)
        if scope:
            named = any(r['names'] or (r['prior'] and r['prior']['names']) for r in cached)
            current_names = self.known_visual_names() if named else {}

            def valid_names(row):
                return all(current_names.get(owner) == name for owner, name in row['names'])

            for r in reversed(cached):
                age = scope['captured'] - r['captured']
                if (r['stream'] != scope['field_stream'] or r['start_seq'] != scope['start_seq']
                        or r['revision'] != scope['revision'] or r['seq'] > scope['seq']
                        or not 0 <= age <= self.config.recent_scene_seconds or not valid_names(r)):
                    continue
                result = {k:r[k] for k in ('frame','captured','since','kind','text','completed_at','history_frame')}
                result['frames'] = list(r['frames'])
                result['timing'] = dict(r['timing'])
                prior = r['prior']
                if (prior and 0 <= scope['captured'] - prior['captured'] <= self.config.recent_scene_seconds
                        and valid_names(prior)):
                    result['prior'] = {k:prior[k] for k in ('captured','text')}
                return result
        return None

    def field_history(self, subject, limit=12):
        with self.db() as c:
            rows = c.execute("""select captured,description,change_degree,change_reason,field_record
                from snapshots where subject=? and field_record is not null and frame=description_frame
                order by captured desc limit ?""",(subject,limit))
            return [{**{k:row[k] for k in ('captured','description','change_degree','change_reason')},
                     **{('within_scene_change' if k == 'change_degree' else k):v
                        for k,v in json.loads(row['field_record']).items()
                        if k not in ('previous_frame', 'comparison_anchor')}}
                    for row in rows]

    def latest(self, subject):
        with self.db() as c:
            row = c.execute("select snapshot from current where subject=?", (subject,)).fetchone()
        return self.snapshot(row[0], subject) if row else None

    def latest_sample(self, subject, *, read_only=False, frame=None):
        """Latest photo and separately dated understanding; previews need no saved snapshot."""
        with self.db() as c:
            # Selection and snapshot creation must share a transaction. Otherwise
            # the sampler can replace/delete this frame before publish reads it.
            c.execute('begin' if read_only else 'begin immediate')
            if frame is None:
                current = c.execute('select s.* from current u join snapshots s on s.id=u.snapshot where u.subject=?', (subject,)).fetchone()
                sample = c.execute('select f.id,f.captured from sample_current u join frames f on f.id=u.frame where u.subject=?', (subject,)).fetchone()
            else:
                # Main cognition must receive the frame that was actually reviewed, even
                # when another frame arrived during the quick model call.
                sample = c.execute("""select f.id,f.captured from frames f join live_capture l
                    on l.subject=f.subject and l.capture_id=f.capture_id
                    where f.subject=? and f.id=? and f.sample_ready=1""",(subject,frame)).fetchone()
                if not sample:
                    return None
                current = c.execute("""select * from snapshots where subject=? and frame=? and description_frame=frame
                    and reason not in ('observation_result','recall_image') order by described_at desc,completed desc limit 1""",
                    (subject,frame)).fetchone()
            if not sample or (current and current['frame'] == sample['id']):
                return self._sample_row(c, current) if current else None
            frame = sample['id']
            description = current['description'] if current else '尚未完成线上环境描述。'
            existing = c.execute('select * from snapshots where subject=? and frame=? and description=? and reason=? order by completed desc limit 1',
                                 (subject, frame, description, 'sample')).fetchone()
            if existing:
                return self._sample_row(c, existing)
            row = dict(id=None, subject=subject, frame=frame, captured=sample['captured'], completed=None,
                       description=description, detections='[]', reason='sample', model='local',
                       described_at=current['described_at'] if current else 0,
                       description_frame=current['description_frame'] if current else frame,
                       change_degree=current['change_degree'] if current else 'unknown',
                       change_reason=current['change_reason'] if current else '')
            if not read_only:
                row.update(id=uuid4().hex, completed=time())
                c.execute('''insert into snapshots(id,subject,frame,captured,completed,description,detections,reason,model,
                    described_at,description_frame,change_degree,change_reason) values(:id,:subject,:frame,:captured,:completed,
                    :description,:detections,:reason,:model,:described_at,:description_frame,:change_degree,:change_reason)''', row)
            return self._sample_row(c, row)

    def _sample_row(self, c, row):
        result = self._snapshot_row(c, row)
        model = row['model'] if row['described_at'] else ''
        if model == 'local':  # Local sampling can carry an earlier model's description.
            basis = c.execute('''select s.model from completed_current u join snapshots s on s.id=u.snapshot
                where u.subject=? and s.frame=? and s.described_at=? and s.description=?''',
                (row['subject'], row['description_frame'], row['described_at'], row['description'])).fetchone()
            model = basis['model'] if basis else ''
        result['description_model'] = model
        return result

    def field_preference(self, subject):
        with self.db() as c:
            row = c.execute('select mode from jev_field_preferences where subject=?', (subject,)).fetchone()
            return row['mode'] if row else 'default'

    def set_field_preference(self, subject, mode):
        if mode not in ('text', 'images', 'both', 'default'):
            raise ValueError('未知的视觉观察输入方式')
        with self.db() as c:
            c.execute('insert or replace into jev_field_preferences values(?,?)', (subject, mode))

    def input_observation(self, subject):
        """Freeze the completed observation and the newest sampled frame in one read."""
        with self.db() as c:
            c.execute('begin')
            row = c.execute('select s.* from completed_current u join snapshots s on s.id=u.snapshot where u.subject=?',
                            (subject,)).fetchone()
            sample = c.execute('select frame from sample_current where subject=?', (subject,)).fetchone()
            return self._snapshot_row(c, row) if row else None, sample['frame'] if sample else ''

    def speech_observation(self, subject, triggers=(), speech_start=None):
        """Freeze the trigger and latest available sample on one live camera stream."""
        with self.db() as c:
            c.execute('begin')
            latest = c.execute("""select f.*,l.capture_id as live from sample_current u
                join frames f on f.id=u.frame left join live_capture l on l.subject=u.subject
                where u.subject=?""", (subject,)).fetchone()
            row = None
            if triggers and latest and latest['live'] and latest['capture_id'] == latest['live']:
                row = c.execute("""select s.* from snapshots s join frames f on f.id=s.frame
                    where s.subject=? and s.id in (select value from json_each(?))
                    and s.frame=s.description_frame and f.field_stream=?
                    and f.source!='photo' and s.captured between ? and ?
                    order by s.captured,s.rowid limit 1""",
                    (subject, json.dumps(triggers), latest['field_stream'], time()-12, latest['captured'])).fetchone()
            if row is None:
                row = c.execute("""select s.* from completed_current u join snapshots s on s.id=u.snapshot
                    where u.subject=?""", (subject,)).fetchone()
            observation = self._snapshot_row(c, row) if row else None
            anchor = latest['id'] if latest else ''
            frames = []
            if (latest and latest['live'] and latest['capture_id'] == latest['live']
                    and latest['source'] != 'photo' and image_current({'captured': latest['captured']}, time())):
                if row and row['frame'] != anchor and image_current(observation, time()):
                    first = c.execute('select field_stream from frames where subject=? and id=?',
                                      (subject, row['frame'])).fetchone()
                    if first and first['field_stream'] == latest['field_stream'] and row['captured'] <= latest['captured']:
                        frames.append((row['frame'], row['captured']))
                if row is None:
                    # A camera can still be interpreting the first picture when ASR finishes.
                    pending = list(self.observation_states())
                    first = c.execute("""select id,captured from frames where subject=? and field_stream=?
                        and sample_ready=1 and captured<=? and (captured>=? or id in (select value from json_each(?)))
                        order by captured,rowid limit 1""",
                        (subject, latest['field_stream'], latest['captured'], speech_start, json.dumps(pending))).fetchone()
                    if first and first['id'] != anchor and image_current(dict(first), time()):
                        frames.append((first['id'], first['captured']))
                frames.append((anchor, latest['captured']))
            return observation, anchor, tuple(frames)

    def latest_completed(self, subject):
        """Read the last interpreted photo and its own evidence in one read transaction."""
        with self.db() as c:
            c.execute('begin')
            row = c.execute('select s.* from completed_current u join snapshots s on s.id=u.snapshot where u.subject=?',
                            (subject,)).fetchone()
            return self._snapshot_row(c, row) if row else None

    def memories(self, subject, limit=30):
        with self.db() as c:
            ids = [r[0] for r in c.execute('''select distinct s.id from snapshots s
                where s.subject=? and s.id in (select snapshot from bindings where subject=?
                union select snapshot from events where subject=?) order by s.captured desc limit ?''', (subject, subject, subject, limit))]
        return [self.snapshot(sid, subject) for sid in ids]

    def bind(self, subject, source_id, sid, *, photo_candidate=False, scene_candidate=False):
        with self.db() as c:
            c.execute('begin immediate')
            existing = c.execute('select snapshot,retain_photo from bindings where subject=? and source_id=?',
                                 (subject, source_id)).fetchone()
            if existing:
                return existing['snapshot'] == sid and bool(existing['retain_photo'])
            s = c.execute("select frame,description_frame,change_degree from snapshots where id=? and subject=?", (sid, subject)).fetchone()
            if s is None:
                return False
            if scene_candidate and not photo_candidate:
                # Limit automatic scene candidates to representative observations of this capture.
                frames = c.execute("""select f.captured,f.source,f.capture_id,f.asset from frames f
                    join frames observed on observed.id=? and observed.subject=f.subject
                    where f.id=? and f.subject=? and f.source=observed.source
                    and f.capture_id=observed.capture_id""",(s[0],s[1],subject)).fetchone()
                if frames and (frames['capture_id'] or frames['source']=='photo'):
                    recent = c.execute("""select 1 from bindings b join snapshots p on p.id=b.snapshot
                        join frames f on f.id=p.description_frame where b.subject=? and b.retain_photo=1
                        and f.capture_id=? and f.source=? and f.asset!=? and f.captured between ? and ? limit 1""",
                        (subject,frames['capture_id'],frames['source'],frames['asset'],
                         frames['captured']-self.config.main_scene_seconds,frames['captured'])).fetchone()
                    photo_candidate = recent is None or frames['source']=='photo'
            retained = (photo_candidate or s[2] in ('medium', 'high')) and retain_view(
                c, subject, s[1], '', None, self.config)
            c.execute("insert or ignore into bindings values(?,?,?,?)", (subject, source_id, sid, int(retained)))
        return retained

    def record_cognition_images(self, subject, source_ids, activity_id, attempt, pictures, *, status='accepted'):
        """Record one invocation, including images rejected or of uncertain delivery."""
        from .cognition_images import record
        return record(self, subject, source_ids, activity_id, attempt, pictures, status)

    def cognition_images(self, subject, activity_id):
        """Per-attempt receipts with current readability, never pixel data."""
        from .cognition_images import receipts
        with self.db() as db:
            return receipts(db, subject, activity_id)

    def record_main_images(self, subject, source_ids, frames):
        for frame in dict.fromkeys(frames):
            with self.db() as c:
                existing = c.execute("select id from snapshots where subject=? and frame=? and reason='main_image' order by completed desc limit 1", (subject,frame)).fetchone()
            snapshot = self.snapshot(existing[0],subject) if existing else self.publish(
                subject, frame, '主认知实际接收的图片；未由此记录补造视觉描述。',
                reason='main_image', described_at=0, make_current=False)
            if not snapshot:
                continue
            for source_id in source_ids:
                # One input may reference several photos; distinct keys keep them all.
                self.bind(subject, source_id + ':photo:' + frame, snapshot['id'], photo_candidate=True)
            with self.db() as c:
                for source_id in source_ids:
                    c.execute('insert or ignore into media_sources values(?,?,?)', (subject, source_id, snapshot['id']))

    def associated(self, subject, source_ids=(), event_id=""):
        return self.associated_many(subject, [(source_ids, event_id)])[0]

    def associated_many(self, subject, requests, *, images_only=False):
        """Resolve only explicit associations, using one connection for the batch."""
        results = []
        with self.db() as c:
            cache = {}
            for source_ids, event_id in requests:
                photo_filter = ' and retain_photo=1' if images_only else ''
                ids = {r[0] for r in c.execute("select snapshot from events where subject=? and event_id=?"+photo_filter, (subject, event_id))} if event_id else set()
                for source in source_ids:
                    ids.update(r[0] for r in c.execute("select snapshot from bindings where subject=? and source_id=?"+photo_filter, (subject, source)))
                    ids.update(r[0] for r in c.execute('select m.snapshot from media_sources m where m.subject=? and m.source_id=?' + (
                        """ and exists(select 1 from bindings b join snapshots s on s.id=b.snapshot
                            where b.subject=m.subject and b.snapshot=m.snapshot and b.retain_photo=1
                            and b.source_id in (m.source_id, m.source_id||':photo:'||s.frame,
                                                 m.source_id||':focus:'||s.frame))""" if images_only else ''), (subject,source)))
                snapshots = []
                for sid in ids:
                    if sid not in cache:
                        row = c.execute('select * from snapshots where id=? and subject=?', (sid, subject)).fetchone()
                        cache[sid] = self._snapshot_row(c, row) if row else None
                    s = cache[sid]
                    if s and images_only:
                        photo = c.execute('select captured from frames where id=? and subject=?', (s['description_frame'], subject)).fetchone()
                        s = {**s, 'frame':s['description_frame'], 'captured':photo[0], 'image_available':True} if photo else None
                    if s:
                        snapshots.append(s)
                # Repeated samples sharing one completed scene description need
                # one representative photo, rather than repeated scene paragraphs.
                unique = {}
                for s in sorted(snapshots, key=lambda s: (s['captured'], s['completed'])):
                    unique[(s['description_frame'], s['description'])] = s
                results.append(list(unique.values()))
        return results

    def record_delivery(self, subject, snapshots, stored_marks, media_marks=None, *, finished=True, segment_sources=None, interlocutors=None):
        with self.db() as c:
            c.execute('begin immediate')
            for segment, ss in snapshots.items():
                for s in ss:
                    keys = None if segment_sources is None else [
                        key for source in segment_sources.get(segment, ())
                        for key in (source, source+':photo:'+s['frame'], source+':focus:'+s['frame'])]
                    sql = 'select source_id from bindings where subject=? and snapshot=? and retain_photo=1'
                    retained_sources = {r[0] for r in c.execute(sql, (subject, s['id']))}
                    retained = bool(retained_sources if keys is None else retained_sources.intersection(keys))
                    if media_marks is not None:
                        retained = retained and s['description_frame'] in media_marks.get(segment, ())
                    for event in stored_marks.get(segment, ()):
                        c.execute("insert into events values(?,?,?,?) on conflict(subject,event_id,snapshot) do update set retain_photo=excluded.retain_photo",
                                  (subject, event, s['id'], retained))
                        person = (interlocutors or {}).get(segment)
                        if retained and person:
                            c.execute('insert or ignore into encounter_photos values(?,?,?,?)',(subject,person,event,s['id']))
                        c.execute("insert or ignore into delivered values(?,?)", (subject, s['id']))
                    # An incomplete/failed batch may still select this photo on a retry.
                    if not finished and not stored_marks.get(segment):
                        continue
                    accepted = bool(stored_marks.get(segment)) and (
                        media_marks is None or s['description_frame'] in media_marks.get(segment, ()))
                    if accepted:
                        continue
                    release = retained_sources if keys is None else retained_sources.intersection(keys)
                    # An accepted cognition request is an independent owner. A text-only
                    # memory backend may omit this segment from its sealed events.
                    if s.get('reason') == 'main_image' and release:
                        release -= {src + ':photo:' + s['frame'] for (src,) in c.execute("""
                            select j.value from cognition_images i, json_each(i.source_ids) j
                            where i.subject=? and i.frame=? and i.status='accepted'
                            and i.role not in ('memory_overview','memory_crop')
                            and i.retention in ('saved','reused')""", (subject, s['frame']))}
                    c.executemany('update bindings set retain_photo=0 where subject=? and source_id=? and snapshot=?',
                                  ((subject, key, s['id']) for key in release))
                    candidate_assets = c.execute('select asset from visual_views where subject=? and frame=?',
                                                 (subject, s['description_frame'])).fetchall()
                    # Other exposures may own different crops of this same photograph.
                    c.execute("""delete from visual_views as v where v.subject=? and v.frame=? and v.target!=''
                        and exists(select 1 from focus_bindings f where
                            (f.subject,f.frame,f.target,f.region)=(v.subject,v.frame,v.target,v.region))
                        and not exists(select 1 from focus_bindings f join bindings b
                            on b.subject=f.subject and b.source_id=f.binding and b.retain_photo=1
                            where (f.subject,f.frame,f.target,f.region)=(v.subject,v.frame,v.target,v.region))""",
                              (subject, s['description_frame']))
                    # Release derivatives immediately even if the sampled frame still lives
                    # in rolling storage. Another retained exposure to this frame owns its views.
                    c.execute("""delete from visual_views where subject=? and frame=?
                        and not exists(select 1 from place_views p where p.frame=visual_views.frame and visual_views.target='')
                        and not exists(select 1 from snapshots s where s.subject=? and s.description_frame=?
                            and (exists(select 1 from bindings b where b.snapshot=s.id and b.retain_photo=1)
                              or exists(select 1 from events e where e.snapshot=s.id and e.retain_photo=1)))""",
                              (subject, s['description_frame'], subject, s['description_frame']))

                    c.execute("""delete from focus_bindings as f where f.subject=? and f.frame=? and not exists(
                        select 1 from visual_views v where (v.subject,v.frame,v.target,v.region)=(f.subject,f.frame,f.target,f.region))""",
                              (subject, s['description_frame']))

                    c.executemany("""delete from assets where id=? and not exists(
                        select 1 from visual_views where asset=assets.id) and not exists(
                        select 1 from frames where asset=assets.id)""", candidate_assets)

    def errors(self, subject):
        with self.db() as c:
            return [dict(r) for r in c.execute('select * from errors where subject=? order by at desc limit 10', (subject,))]

    def claim_call(self, subject):
        with self.db() as c:
            c.execute('begin immediate')
            c.execute('delete from calls where at<?', (time()-3600,))
            count = c.execute('select count(*) from calls where subject=?', (subject,)).fetchone()[0]
            if count >= self.config.max_calls_per_hour:
                return False
            c.execute('insert into calls values(?,?)', (time(), subject))
        return True

    def delivered(self, subject, sid):
        with self.db() as c:
            return bool(c.execute("select 1 from delivered where subject=? and snapshot=?", (subject, sid)).fetchone())

    def description_delivered(self, subject, description, described_at):
        with self.db() as c:
            return bool(c.execute('''select 1 from snapshots s join delivered d on d.snapshot=s.id
                where d.subject=? and s.description=?''', (subject, description)).fetchone())

    def discard_frame(self, subject, frame):
        with self.db() as c:
            c.execute("delete from frames where subject=? and id=? and id not in (select frame from snapshots union select frame from sample_current union select frame from archives union select frame from inflight union select frame from place_views)", (subject, frame))
            c.execute("delete from assets where id not in (select asset from frames union select asset from visual_views)")
            c.execute('delete from envelopes where frame not in (select id from frames)')
            c.execute('delete from evidence where frame not in (select id from frames)')

    def archive(self, frame):
        with self.db() as c:
            c.execute('insert or ignore into archives values(?)', (frame,))

    def error(self, subject, message):
        with self.db() as c:
            c.execute("insert into errors values(?,?,?)", (time(), subject, str(message)[:500]))
            c.execute("delete from errors where rowid not in (select rowid from errors order by rowid desc limit 100)")

    def cleanup(self, *, scheduled=False):
        """Explicit maintenance drains the backlog. Live capture does at most one batch."""
        if not self._sweep_lock.acquire(blocking=not scheduled):
            return
        try:
            with self._status_lock:
                if (scheduled and monotonic() - self._sweep_at < min(2, self.config.retention_seconds)
                        and self._pending_bytes < min(8 << 20, self.config.rolling_bytes / 16)):
                    return
                self._pending_bytes = 0
                self._sweep_at = float("-inf")
            while True:
                try:
                    more = self._sweep()
                except sqlite3.OperationalError as exc:
                    if (getattr(exc, 'sqlite_errorcode', 0) & 255) != sqlite3.SQLITE_BUSY:
                        raise
                    # Another writer took a reference or changed the frame set
                    # during planning. Never apply decisions from that snapshot.
                    if scheduled:
                        return
                    more = self._sweep(immediate=True)
                if not more:
                    self._sweep_at = monotonic()
                    return
                if scheduled:
                    return
        finally:
            self._sweep_lock.release()

    def _sweep(self, *, immediate=False):
        cutoff = time() - self.config.retention_seconds
        with self.db() as c:
            # In WAL mode an optimistic read upgrades only if its snapshot is
            # still current. Keep the scan and sort outside the writer lease.
            c.execute('begin immediate' if immediate else 'begin')
            self._reap_holders(c)
            remove, replace, assets, migrations = self._plan_evictions(c, cutoff)
            more = len(remove) + len(replace) >= 64
            # Offline withdrawals, detached derivatives and older databases
            # can leave rows behind even when no rolling frame is expiring.
            tables = ('visual_views', 'envelopes', 'archives', 'evidence', 'field_selections')
            reconcile = monotonic() >= self._reconcile_at
            if reconcile and not more:
                sql = ' union all '.join(
                    f'select frame from {table} where frame not in (select id from frames)' for table in tables)
                remove.extend(r[0] for r in c.execute(sql + ' limit ?', (64 - len(remove),)))
                orphan_assets = c.execute("""select id from assets
                    where not exists(select 1 from frames where asset=assets.id)
                    and not exists(select 1 from visual_views where asset=assets.id) limit 64""").fetchall()
                assets.update(r[0] for r in orphan_assets)
                more = len(remove) >= 64 or len(orphan_assets) >= 64
            frames = json.dumps(remove)
            snapshots = []
            if remove or reconcile:
                snapshots = c.execute("""select id from snapshots where
                    (frame in (select value from json_each(?)) or frame not in (select id from frames))
                    and id not in (select snapshot from current union select snapshot from bindings union select snapshot from events)
                    and id not in (select feature_snapshot from place_facts where feature_snapshot!='' union select snapshot from place_view_features)
                    and id not in (select id from (select id, row_number() over
                        (partition by subject order by captured desc) as position
                        from snapshots where field_record is not null) where position<=12) limit 64""", (frames,)).fetchall()
                more |= len(snapshots) >= 64
            for subject, frame in migrations:
                if retain_view(c, subject, frame, '', None, self.config):
                    asset, summary = c.execute("""select f.asset,v.asset from frames f join visual_views v
                        on v.frame=f.id and v.target='' where f.id=?""", (frame,)).fetchone()
                    replace.append((summary, frame))
                    assets.add(asset)
            c.executemany('update frames set asset=? where id=?', replace)
            if remove:
                assets.update(r[0] for r in c.execute(
                    'select asset from visual_views where frame in (select value from json_each(?))', (frames,)))
                for table in tables:
                    c.execute(f'delete from {table} where frame in (select value from json_each(?))', (frames,))
                c.execute('delete from frames where id in (select value from json_each(?))', (frames,))
            c.executemany('delete from snapshots where id=?', snapshots)
            c.executemany("""delete from assets where id=? and not exists(select 1 from frames where asset=assets.id)
                and not exists(select 1 from visual_views where asset=assets.id)""", ((a,) for a in assets))
        if more:
            self._reconcile_at = float("-inf")
        elif reconcile:
            self._reconcile_at = monotonic() + 60
        return more

    def _plan_evictions(self, c, cutoff):
        stats = c.execute("""select min(f.captured), min(f.sample_ready), sum(a.size)
                             from frames f join assets a on a.id=f.asset""").fetchone()
        if stats[0] is None or (stats[0] >= cutoff and stats[1] and stats[2] <= self.config.rolling_bytes):
            return [], [], set(), []
        protected = {r[0] for r in c.execute('''select frame from snapshots where id in
            (select snapshot from current)''')}
        protected.update(r[0] for r in c.execute('''select description_frame from snapshots where id in
            (select snapshot from current union select snapshot from bindings where retain_photo=1 union select snapshot from events where retain_photo=1)'''))
        protected.update(r[0] for r in c.execute('select frame from place_views union select frame from inflight'))
        protected.update(r[0] for r in c.execute('select frame from sample_current'))
        for row in c.execute("""select fs.members,
                (select json_extract(s.field_record,'$.comparison_anchor') from snapshots s
                 where s.frame=fs.frame and s.frame=s.description_frame and s.field_record is not null
                 order by s.completed desc,s.rowid desc limit 1) as comparison_anchor
            from sample_current u join frames f on f.id=u.frame join field_selections fs on fs.frame=(
                select latest.frame from field_selections latest where latest.stream=f.field_stream
                order by latest.captured desc,latest.seq desc limit 1)"""):
            protected.update(json.loads(row['members']))
            if row['comparison_anchor']:
                protected.add(row['comparison_anchor'])
        # Migrate only a few old retained photographs per pass.
        migrations = c.execute("""select distinct f.subject,f.id from frames f join snapshots s
                on s.description_frame=f.id where f.captured<? and s.id in
                (select snapshot from bindings where retain_photo=1 union select snapshot from events where retain_photo=1)
                and not exists(select 1 from visual_views v where v.frame=f.id and v.target='')
                and f.id not in (select frame from inflight union select frame from sample_current) limit 4""",
                (cutoff,)).fetchall()
        live = {r[0] for r in c.execute("select frame from inflight union select frame from sample_current")}
        summaries = dict(c.execute("select frame,asset from visual_views where target=''"))
        used, remove, replace, assets = 0, [], [], set()
        rows = c.execute("""select f.id,f.captured,f.sample_ready,f.asset,a.size
            from frames f join assets a on a.id=f.asset order by f.captured desc""")
        for frame, captured, ready, asset, size in rows:
            if frame in protected:
                if frame in live or frame not in summaries:
                    continue
                if captured < cutoff or used + size > self.config.rolling_bytes:
                    if asset != summaries[frame]:
                        replace.append((summaries[frame], frame))
                        assets.add(asset)
                else:
                    used += size
            elif ready and captured >= cutoff and used + size <= self.config.rolling_bytes:
                used += size
            else:
                remove.append(frame)
                assets.add(asset)
            if len(remove) + len(replace) >= 64:
                break
        rows.close()
        return remove, replace, assets, migrations

    def _holder_lock(self, owner):
        # The OS releases this lease on exit, including a crash. Reuse slots so
        # lock files are bounded by concurrent holders, never by frame count.
        return offline_lock(self.root / '.holders' / str(int(owner)))

    def _reap_holders(self, c):
        for (owner,) in c.execute('select distinct owner from inflight').fetchall():
            if owner == self._owner:
                continue
            try:
                with self._holder_lock(owner):
                    c.execute('delete from inflight where owner=?', (owner,))
            except (DataSpaceError, OSError):
                # An unavailable lease does not establish that a holder died.
                continue

    @contextmanager
    def _reference_write(self, *, releasing=False):
        # Keep a new lease only after its first reference commits. Conversely,
        # release the last lease only after its deletion commits.
        with self._holder_mutex:
            previous = self._owner
            try:
                with self.db() as c:
                    c.execute('begin immediate')
                    yield c
                    empty = releasing and self._owner is not None and not c.execute(
                        'select 1 from inflight where owner=? limit 1', (self._owner,)).fetchone()
            except BaseException:
                if previous is None:
                    self._drop_lease()
                raise
            if empty:
                self._drop_lease()

    def _drop_lease(self):
        self._owner = None
        self._lease.close()

    def _hold(self, c, frame):
        if self._owner is None:
            busy = {row[0] for row in c.execute('select distinct owner from inflight')}
            # A different writer may have committed/rolled back but not yet
            # unlocked its slot. Skip those leases too, plus one fresh slot.
            slots = self.root / '.holders'
            count = sum(1 for _ in slots.iterdir()) if slots.is_dir() else 0
            for owner in range(count + len(busy) + 1):
                if owner in busy:
                    continue
                try:
                    self._lease.enter_context(self._holder_lock(owner))
                except DataSpaceError as exc:
                    if not isinstance(exc.__cause__, (BlockingIOError, PermissionError)):
                        raise
                    continue
                self._owner = owner
                break
            if self._owner is None:
                raise DataSpaceError('视觉帧引用无法取得独占锁')
        c.execute("""insert into inflight(frame,owner) values(?,?)
                     on conflict(frame,owner) do update set users=users+1""", (frame, self._owner))

    def protect(self, frame, active=True):
        with self._reference_write(releasing=not active) as c:
            if active:
                self._hold(c, frame)
            elif self._owner is not None:
                key = (frame, self._owner)
                c.execute('update inflight set users=users-1 where frame=? and owner=?', key)
                c.execute('delete from inflight where frame=? and owner=? and users<=0', key)

    def release_references(self):
        """Called only after the workers using this store have joined."""
        with self._reference_write(releasing=True) as c:
            if self._owner is not None:
                c.execute('delete from inflight where owner=?', (self._owner,))

    def set_observation_status(self, frame, status):
        """Only a live worker may call a sampled image queued or observing."""
        with self._status_lock:
            if status == 'sampled':
                self._observation_states.pop(frame, None)
            else:
                self._observation_states[frame] = status

    def observation_states(self):
        with self._status_lock:
            return self._observation_states.copy()

    @staticmethod
    def render(s, object_codes=()):
        from datetime import datetime, timezone
        at = datetime.fromtimestamp(s['captured'], timezone.utc).isoformat(timespec='seconds')
        described = datetime.fromtimestamp(s['described_at'], timezone.utc).isoformat(timespec='seconds') if s['described_at'] else '尚未完成'
        codes = {oid:code for code,oid in object_codes}
        analysis = []
        for row in s.get('analysis', ()):
            if row.get('module') == 'local_detection' and s.get('detections'):
                continue
            value = {k:row[k] for k in ('module', 'observed_at', 'status', 'result') if k in row}
            if isinstance(value.get('observed_at'), (int,float)):
                value['observed_at'] = round(value['observed_at']) if value['observed_at'] > 0 else None
            if isinstance(value.get('result'), dict) and 'faces' in value['result']:
                value['result'] = {**value['result'], 'faces':[
                    {**{k:v for k,v in face.items() if k != 'object_id'},
                     **({'person':codes[face['object_id']]} if face.get('object_id') in codes else {})}
                    for face in value['result']['faces']]}
            if value.get('module') == 'fixed_room' and isinstance(value.get('result'), dict) and 'views' in value['result']:
                value['result'] = {k: v for k, v in value['result'].items() if k != 'views'}
            analysis.append(value)
        field = s.get('field') or {}
        record = ''
        if field:
            record = '\n变化依据：' + s.get('change_reason','')
            if field.get('contact'):
                record += '\n交往线索：' + field['contact']
            if field.get('next_check'):
                record += '\n下一步观察：' + field['next_check']
            motion = field.get('observer_motion')
            if motion:
                record += '\n观察点相对环境：' + motion + '。' + field.get('observer_basis', '')
            since = field.get('scene_since')
            if field.get('scene_account') and isinstance(since,(int,float)) and 0 < since <= s['captured']:
                record += f"\n截至本帧约{s['captured']-since:.1f}秒内的场：{field['scene_account']}"
        return f"【环境观察 {at}；描述依据 {described}；环境变化 {s.get('change_degree', 'unknown')}】\n{s['description']}{record}\n" + (
            "【本地检测】" + json.dumps(s['detections'], ensure_ascii=False) if s['detections'] else "") + (
            '\n【视觉模块证据】' + json.dumps(analysis, ensure_ascii=False) if analysis else '')
