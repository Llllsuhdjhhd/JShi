"""自省的持久状态；压力样本、评价与实际可召回记忆分别存储。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from jshi.core.params import reflection_param as param
from jshi.core.data_space import MANIFEST, _read
from jshi.core.evidence import origin
from jshi.textutil import query_terms
from .question_store import QuestionStore
from . import backlog, experience_updates, retention


# A copied trial may contain live observations. Match the space and purpose,
# allowing prior sessions in that same space to resume after a restart.
_LOCAL = """(CASE WHEN NOT json_valid(details) THEN 0
             WHEN json_extract(details,'$.origin.space_id') IS NULL THEN ?
             ELSE json_extract(details,'$.origin.space_id')=?
              AND json_extract(details,'$.origin.run_purpose')=?
              AND length(json_extract(details,'$.origin.run_id'))>0 END)"""
_DELIVERED = ('sent', 'text_dispatched', 'played')
_HOST_MARKER = re.compile(
    r'OBJ-[A-Fa-f0-9]{24,}|对象\s*=\s*OBJ-[A-Za-z0-9_-]+|轨迹\s*=\s*\d+\s*[;；]\s*\d+[–-]\d+ms')
_CONTROL_HEADERS = ('【回应处理】', '【共享近期对话·原话与实际交付】', '【输入信封】', '【视觉观察条目】',
                    '【本批新发言】', '【发言接续记录】', '【快思考交回的未答事项】', '【环境观察 ',
                    '【匠石当时已有的现场认识】', '【匠石稍后对这份材料的理解】', '匠石内部记录')


def _structured_record(text):
    if text.startswith(('{', '[')):
        try:
            return isinstance(json.loads(text), (dict, list))
        except (ValueError, RecursionError):
            pass
    return False


def dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def similarity(a, b):
    left, right = set(query_terms(a)), set(query_terms(b))
    return len(left & right) / max(1, len(left | right))


def evaluation_enabled(row):
    """Legacy observations remain eligible; shadow/disabled runs never feed back."""
    return (not row['run_id'] or
            (row['status'] not in {'disabled', 'empty_query'}
             and json.loads(row['details']).get('mode') != 1))


class ReflectionMemoryStore:
    def __init__(self, path: Path):
        from jshi.core.withdrawal import WithdrawalPolicy
        self.path = Path(path)
        self.withdrawal_policy = WithdrawalPolicy(self.path.parent)
        source = origin(self.path)
        if not source and (self.path.parent / MANIFEST).is_file():
            source = _read(self.path.parent)
        scope = source.get('space_id'), source.get('run_purpose')
        # Legacy local work may finish on its original host, but unmarked
        # observations never become measured samples in a managed space.
        self._local = (not source or scope[1] == 'live', *scope)
        self._exportable = (not source, *scope)
        self.situation = None
        self.questions = QuestionStore(self)
        self.discovery_supported = True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY, subject TEXT, query TEXT, object_id TEXT,
                payload TEXT, created REAL, stage TEXT DEFAULT 'evaluate');
            CREATE INDEX IF NOT EXISTS observation_subject ON observations(subject,stage,id);
            CREATE TABLE IF NOT EXISTS inquiry_calls(subject TEXT, started REAL);
            CREATE TABLE IF NOT EXISTS inquiry_sampling(
                subject TEXT PRIMARY KEY, quiet INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS inquiry_window ON inquiry_calls(subject,started);
            CREATE TABLE IF NOT EXISTS inner_rating_exports (
                observation INTEGER PRIMARY KEY, subject TEXT NOT NULL, token TEXT, lease_until REAL);
            CREATE INDEX IF NOT EXISTS inner_rating_subject ON inner_rating_exports(subject, observation);
            CREATE TABLE IF NOT EXISTS feedback (
                subject TEXT, observation INTEGER, event_id TEXT, query TEXT,
                object_id TEXT, effect REAL, reason TEXT, created REAL,
                PRIMARY KEY(subject,observation,event_id));
            CREATE TABLE IF NOT EXISTS pressure (
                subject TEXT, id TEXT, bucket TEXT, payload TEXT, bytes INTEGER,
                rank INTEGER, created REAL, PRIMARY KEY(subject,id));
            CREATE TABLE IF NOT EXISTS standards (
                id INTEGER PRIMARY KEY, subject TEXT, text TEXT, evidence TEXT,
                snapshot TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS insights (
                subject TEXT, id TEXT, payload TEXT, bytes INTEGER, created REAL,
                PRIMARY KEY(subject,id));
            CREATE TABLE IF NOT EXISTS schedules (
                subject TEXT PRIMARY KEY, last_run REAL);
            CREATE TABLE IF NOT EXISTS inner_route (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL, mode INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS pressure_state (subject TEXT PRIMARY KEY, phase TEXT);
            CREATE TABLE IF NOT EXISTS comparison_cursors (subject TEXT PRIMARY KEY, position INTEGER);
            CREATE TABLE IF NOT EXISTS thought_jobs (
                id INTEGER PRIMARY KEY, subject TEXT, mode TEXT, payload TEXT,
                theme TEXT, created REAL, done INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS situation_reviews (
                subject TEXT, scope TEXT, scope_key TEXT, revision INTEGER,
                PRIMARY KEY(subject,scope,scope_key));
            CREATE TABLE IF NOT EXISTS situation_review_cursors (
                subject TEXT PRIMARY KEY, revision INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS situation_experiences (
                subject TEXT, scope TEXT, scope_key TEXT, content TEXT, revision INTEGER,
                source_refs TEXT, person_ids TEXT, place_ids TEXT,
                PRIMARY KEY(subject,scope,scope_key,content));
            """)
            db.executescript(experience_updates.SCHEMA)
            self.questions.initialize(db)
            db.execute('BEGIN IMMEDIATE')
            columns = {r['name'] for r in db.execute('PRAGMA table_info(observations)')}
            for name, default in (('candidate_ids', '[]'), ('outcome', '{}'), ('proposals', '[]')):
                if name not in columns:
                    db.execute(f"ALTER TABLE observations ADD COLUMN {name} TEXT DEFAULT '{default}'")
            for name, default in (('run_id', ''), ('activity_id', ''), ('status', 'legacy'),
                                  ('scope', '[]'), ('details', '{}'), ('inquiry', '{}'), ('evaluation', '{}'), ('deep_owner', 'legacy')):
                if name not in columns:
                    db.execute(f"ALTER TABLE observations ADD COLUMN {name} TEXT DEFAULT '{default}'")
            for name in ('retry_count', 'retry_after', 'recheck'):
                if name not in columns:
                    db.execute(f'ALTER TABLE observations ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
            if 'prefer_recent' not in {r['name'] for r in db.execute('PRAGMA table_info(schedules)')}:
                db.execute('ALTER TABLE schedules ADD COLUMN prefer_recent INTEGER NOT NULL DEFAULT 0')
            if 'failures' not in {r['name'] for r in db.execute('PRAGMA table_info(inner_rating_exports)')}:
                db.execute('ALTER TABLE inner_rating_exports ADD COLUMN failures INTEGER NOT NULL DEFAULT 0')
            view_columns = {r['name'] for r in db.execute('PRAGMA table_info(experience_views)')}
            for col in ('l3', 'l4'):
                if col not in view_columns:
                    db.execute(f"ALTER TABLE experience_views ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS recall_run_unique ON observations(run_id) WHERE run_id!=''")
            db.execute("CREATE INDEX IF NOT EXISTS recall_activity ON observations(activity_id) WHERE run_id!=''")
            db.execute('CREATE TABLE IF NOT EXISTS recall_schema (version INTEGER PRIMARY KEY)')
            db.execute('INSERT OR IGNORE INTO recall_schema VALUES(1)')
            feedback_columns = {r['name'] for r in db.execute('PRAGMA table_info(feedback)')}
            if 'scope' not in feedback_columns:
                db.execute("ALTER TABLE feedback ADD COLUMN scope TEXT DEFAULT ''")
            if 'observed_at' not in feedback_columns:
                db.execute('ALTER TABLE feedback ADD COLUMN observed_at REAL')
                # A missing original cannot be dated by its later assessment.
                db.execute('UPDATE feedback SET observed_at=(SELECT o.created FROM observations o '
                           'WHERE o.subject=feedback.subject AND o.id=feedback.observation AND o.created<=feedback.created)')
            insight_columns = {r['name'] for r in db.execute('PRAGMA table_info(insights)')}
            if 'last_used' not in insight_columns:
                db.execute('ALTER TABLE insights ADD COLUMN last_used REAL DEFAULT 0')
            if 'origin' not in insight_columns:
                db.execute("ALTER TABLE insights ADD COLUMN origin TEXT NOT NULL DEFAULT '{}'")
            if 'outlets' not in insight_columns:
                db.execute("""ALTER TABLE insights ADD COLUMN outlets TEXT NOT NULL DEFAULT '["memory"]'""")
            db.execute('CREATE INDEX IF NOT EXISTS insights_recent ON insights(subject,created DESC,id)')

            retention.initialize(db)

    def current_fragments(self, subject, items):
        return retention.current_fragments(self, subject, items)

    @contextmanager
    def connect(self, existing=None):
        if existing is not None:
            yield existing
            return
        db = sqlite3.connect(self.path, timeout=float(param('REFLECTION_DB_TIMEOUT_SECONDS')))
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def invalid_experience(self, subject, item, *, situation=None):
        if self.withdrawal_policy.intersects(subject, (item.get('entry_id'), item['source_refs'])):
            return True
        return experience_updates.invalid_situation(subject, item, situation or self.situation)

    def inherited_place_experiences(self, subject, key, *, situation=None, people=None, limit=100):
        situation = situation or self.situation
        if situation is None:
            return []
        rows = []
        with self.connect() as db:
            for visit, evidence, revision in situation.named_visits(subject,key):
                for item in self.situation_experiences(subject,'place',visit,limit=limit,
                        people=people,places=(visit,),_named_evidence=evidence):
                    if not item.get('entry_id'):
                        from uuid import NAMESPACE_URL, uuid5
                        item['entry_id'] = uuid5(NAMESPACE_URL,dump([subject,visit,item['content'],item['revision']])).hex
                    if db.execute("""SELECT 1 FROM experience_versions
                            WHERE subject=? AND scope='place' AND scope_key=? AND entry_id=? LIMIT 1""",
                            (subject,key,item['entry_id'])).fetchone():
                        continue
                    rows.append(dict(item,scope_key=key,place_ids=[key],visit_id=visit,name_revision=revision))
                    if len(rows) >= limit:
                        return rows
        return rows

    def situation_experiences(self, subject, scope, key, *, limit=3, people=None, places=None,
                              include_current_observation=True, _named_evidence=None):
        with self.connect() as db:
            result = []
            if limit <= 0:
                return result
            for row in db.execute("""SELECT e.*,v.entry_id,v.version,v.valid_from,
                    json_extract(v.record,'$.brief') as brief,json_extract(v.record,'$.essence') as essence,
                    json_extract(v.record,'$.cues') as cues
                    FROM situation_experiences e
                    LEFT JOIN experience_versions v ON (v.subject,v.scope,v.scope_key,v.content)=
                    (e.subject,e.scope,e.scope_key,e.content) AND v.disposition='active'
                    WHERE e.subject=? AND e.scope=? AND e.scope_key=? ORDER BY e.revision DESC,e.rowid DESC""",
                    (subject, scope, key)):
                item = dict(row)
                item['cues'] = json.loads(item.get('cues') or '[]')
                for name in ("source_refs", "person_ids", "place_ids"):
                    item[name] = json.loads(item[name])
                if item["source_refs"] and all(isinstance(ref, dict) and ref.get("kind") == "archived_observation"
                                               for ref in item["source_refs"]):
                    item["kind"] = "observation"
                if ((people is not None and not set(item["person_ids"]).issubset(people)) or
                        (places is not None and not set(item["place_ids"]).issubset(places))):
                    continue
                if _named_evidence is not None:
                    refs = item['source_refs']
                    if (item.get('kind')=='observation' or not refs or
                            any(not isinstance(ref,dict) or not ref.get('evidence') or
                                not set(ref['evidence']) <= _named_evidence for ref in refs)):
                        continue
                if self.invalid_experience(subject,item):
                    continue
                result.append(item)
                if len(result) >= limit:
                    break
            if (scope=='place' and self.situation is not None and _named_evidence is None
                    and (places is None or key in places)):
                observed = self.situation.witnessed_place(subject,key) if include_current_observation else None
                origin = observed['source_refs'][0] if observed else {}
                if origin.get('source') == 'place_statement':
                    already_reviewed = any(
                        isinstance(ref,dict) and ref.get('revision') == origin['revision']
                        and set(origin['fields']).issubset(ref.get('fields',()))
                        for item in result for ref in item['source_refs'])
                    if not already_reviewed and all(item['content'] != observed['content'] for item in result):
                        result.append(observed)
                        result.sort(key=lambda item:item['revision'],reverse=True)
                if people is None or people:
                    presence = self.situation.place_person_experiences(subject,key,people=people,limit=limit)
                    if presence:
                        result.extend(presence)
                        result.sort(key=lambda item:item['revision'],reverse=True)
                if len(result) >= limit:
                    return result[:limit]
                for item in self.inherited_place_experiences(subject,key,people=people,limit=limit):
                    if all(row['content'] != item['content'] for row in result):
                        result.append(item)
                        if len(result) == limit:
                            return result
                if observed and origin.get('source') != 'place_statement' and all(
                        row['content'] != observed['content'] for row in result):
                    result.append(observed)
            return result

    def situation_review_revision(self, subject, scope, key):
        with self.connect() as db:
            row = db.execute("SELECT revision FROM situation_reviews WHERE subject=? AND scope=? AND scope_key=?",
                             (subject, scope, key)).fetchone()
            return row[0] if row else 0

    def situation_cursor(self, subject, advance=0):
        with self.connect() as db:
            if advance:
                db.execute("""INSERT INTO experience_scan VALUES (?,?) ON CONFLICT(subject)
                    DO UPDATE SET revision=max(revision, excluded.revision)""", (subject, advance))
            row = db.execute("SELECT revision FROM experience_scan WHERE subject=?", (subject,)).fetchone()
            return row[0] if row else 0

    def save_situation_review(self, subject, scope, key, revision, items):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""INSERT INTO situation_reviews VALUES (?,?,?,?)
                    ON CONFLICT(subject,scope,scope_key) DO UPDATE SET revision=excluded.revision
                    WHERE revision < excluded.revision""", (subject, scope, key, revision)).rowcount:
                return
            for item in items:
                db.execute("""INSERT INTO situation_experiences VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(subject,scope,scope_key,content) DO UPDATE SET
                    revision=excluded.revision,source_refs=excluded.source_refs,
                    person_ids=excluded.person_ids,place_ids=excluded.place_ids
                    WHERE revision <= excluded.revision""", (
                    subject, item['scope'], item['key'], item['content'], revision,
                    dump(item['source_refs']), dump(item['person_ids']), dump(item['place_ids'])))

    def object_experience_view(self, subject, scope, scope_key, *, active_rows=None):
        """返回与当前活跃条目指纹完全一致的对象级三档视图；过期或含失效项返回 None。"""
        from . import experience_budget
        with self.connect() as db:
            row = db.execute(
                'SELECT * FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
                (subject, scope, scope_key),
            ).fetchone()
            if row is None or not (row['l0'] or '').strip():
                return None
            if active_rows is None:
                entries = experience_budget.active_entries(self, db, subject, scope, scope_key)
            else:
                entries = [
                    item for item in active_rows
                    if item.get('kind') != 'observation'
                    and not (item.get('source_refs') and all(
                        isinstance(ref, dict) and ref.get('kind') == 'archived_observation'
                        for ref in item['source_refs']
                    ))
                    and not self.invalid_experience(subject, item)
                ]
            if not entries or experience_budget.active_fingerprint(entries) != row['source_fingerprint']:
                return None
            return {
                'l0': row['l0'].strip(),
                'l1': (row['l1'] or '').strip(),
                'l2': (row['l2'] or '').strip(),
                'l3': (row['l3'] or '').strip(),
                'l4': (row['l4'] or '').strip(),
                'max_chars': int(row['max_chars'] or 0),
                'source_ids': json.loads(row['source_ids'] or '[]'),
                'entry_count': int(row['entry_count'] or len(entries)),
                'updated_at': float(row['updated_at'] or 0),
                'last_used_at': float(row['last_used_at'] or 0),
            }

    def touch_experience_view(self, subject, scope, scope_key, *, now=None):
        """最佳努力记录视图最近使用时间，锁忙时不阻塞前台。"""
        import time as _time
        stamp = _time.time() if now is None else now
        try:
            with self.connect() as db:
                db.execute(
                    'UPDATE experience_views SET last_used_at=? WHERE subject=? AND scope=? AND scope_key=?',
                    (stamp, subject, scope, scope_key),
                )
        except sqlite3.OperationalError:
            pass

    def experience_budget_status(self, subject):
        """汇总三类经验（人物 / 地点 / 匠石自身）的分账预算占用状态。"""
        from . import experience_budget
        return {scope: experience_budget.scope_usage(self, subject, scope) for scope in experience_budget.SCOPES}

    def discovery_mode(self, connection=None):
        """A newer on-disk overlay owns the routing watermark across process restarts."""
        from jshi.core.param_overlay import current_snapshot
        if not self.discovery_supported:
            return 0
        mode = int(param('INNER_ACTIVITY_MODE'))
        snapshot = current_snapshot()
        if snapshot is not None and snapshot.path is None:
            # Explicit test override has no persisted overlay epoch.
            return mode
        with self.connect(connection) as db:
            row = db.execute('SELECT version,mode FROM inner_route WHERE singleton=1').fetchone()
            if snapshot is None or (row and row['version'] >= snapshot.version):
                return row['mode'] if row else mode
            db.execute('INSERT INTO inner_route(singleton,version,mode) VALUES(1,?,?) '
                       'ON CONFLICT(singleton) DO UPDATE SET version=excluded.version,mode=excluded.mode '
                       'WHERE inner_route.version<excluded.version', (snapshot.version, mode))
            return db.execute('SELECT mode FROM inner_route WHERE singleton=1').fetchone()[0]

    def observe(self, subject, query, object_id, fragments):
        if not query.strip() or not fragments:
            return
        items = []
        for item in fragments[:int(param('REFLECTION_COMPARE_ITEMS')) * 4]:
            value = asdict(item)
            value['text'] = value['text'][:int(param('REFLECTION_ITEM_CHARS'))]
            value['content'] = value['content'][:int(param('REFLECTION_ITEM_CHARS'))]
            value['visual_observations'] = []
            items.append(value)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            full = self._open_slots(db, subject) == 0
            db.execute("INSERT INTO observations(subject,query,object_id,payload,created,stage,details,outcome) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (subject, query if not full else '', object_id or '', dump(items) if not full else '[]',
                        time.time(), 'done' if full else 'evaluate', dump({'origin': origin(self.path)}),
                        dump({'evaluation_skipped': 'queue_capacity'} if full else {})))
            self._prune(db, subject)

    def _open_slots(self, db, subject):
        active = db.execute("SELECT count(*) FROM observations WHERE subject=? "
                            f"AND stage IN ('evaluate','reprocess','compare') AND retry_count<? AND {_LOCAL}",
                            (subject, backlog.MAX_ATTEMPTS, *self._local)).fetchone()[0]
        return max(0, int(param('REFLECTION_OBSERVATIONS')) - active)

    def _prune(self, db, subject):
        # Even with a single evaluation slot, retain the adjacent pair and any
        # original correction still needed to verify a pending review.
        db.execute(f"DELETE FROM observations WHERE subject=? AND stage='done' AND recheck=0 AND {_LOCAL} "
                   "AND id NOT IN (SELECT observation FROM inner_rating_exports WHERE subject=?) "
                   "AND run_id NOT IN (SELECT json_extract(outcome,'$.recall_followup.run_id') FROM observations "
                   "WHERE subject=? AND (stage!='done' OR recheck=1) AND json_valid(outcome) "
                   "AND json_extract(outcome,'$.recall_followup.run_id') IS NOT NULL) AND id NOT IN "
                   f"(SELECT id FROM observations WHERE subject=? AND {_LOCAL} ORDER BY id DESC LIMIT ?)",
                   (subject, *self._local, subject, subject, subject, *self._local,
                    max(2, int(param('REFLECTION_OBSERVATIONS')))))

    def observe_run(self, batch, visible):
        """The single authoritative record for new recall runs, including empty runs."""
        request = batch.request
        items = []
        for item in batch.candidates:
            value = asdict(item)
            # Keep the actual selected representation; raw originals remain at source.
            value['text'] = value['content'] = item.content or item.text
            value['visual_observations'] = []
            items.append(value)
        outcome = {'activity_id': request.activity_id,
                   'model_visible_ids': [item.event_id for item in visible],
                   'response_status': 'not_generated'}
        original = getattr(batch, 'input_text', '') or getattr(request, 'original_input', '')
        input_limit = int(param('REFLECTION_CONTEXT_CHARS')) // 3
        details = {'query_runs': batch.query_runs, 'skipped': batch.skipped,
                   'assembly': getattr(batch, 'assembly', {}), 'lineage': getattr(batch, 'lineage', ()),
                   'input_text': original[:input_limit], 'input_truncated': len(original) > input_limit,
                   'invalidated_ids': batch.invalidated_ids,
                   'candidate_ids': [item.event_id for item in batch.candidates],
                   'reused_ids': batch.reused_ids, 'elapsed_ms': batch.elapsed_ms,
                   'truncated': batch.truncated, 'input_revision': request.input_revision,
                   'candidate_limit': getattr(request, 'candidate_limit', None),
                   'backend': next((q.get('backend') for q in getattr(batch, 'lineage', ()) if q.get('backend')), None),
                   'feedback_enabled': bool(param('RECALL_FEEDBACK_ENABLED')),
                   'policy_version': request.policy_version, 'session_id': request.session_id,
                   'single_speaker_input': getattr(request, 'single_speaker_input', False),
                   'mode': request.mode, 'origin': origin(self.path)}
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            quiet = db.execute('SELECT quiet FROM inquiry_sampling WHERE subject=?', (request.subject_id,)).fetchone()
            details['sample_percent'] = self.sample_rate(quiet[0] if quiet else 0)
            owner = 'discovery' if request.run_id and self.discovery_mode(db) == 2 else 'legacy'
            db.execute('INSERT OR IGNORE INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (request.subject_id, request.query_text, request.interlocutor_object_id or '',
                        dump(items), request.created_at or time.time(), 'waiting', request.run_id,
                        request.activity_id, batch.status, dump(request.object_ids), dump(details), dump(outcome), owner))
            self._prune(db, request.subject_id)

    def reserve_inquiry(self, subject, now):
        # Persist attempts across restarts. No query text or other personal material is needed here.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM inquiry_calls WHERE subject=? AND started<=?', (subject, now-3600))
            count, since = db.execute('SELECT COUNT(*),MIN(started) FROM inquiry_calls WHERE subject=?',
                                      (subject,)).fetchone()
            if count >= int(param('REFLECTION_INQUIRY_HOURLY_CALLS')):
                return since + 3600
            db.execute('INSERT INTO inquiry_calls VALUES(?,?)', (subject, now))
        return None

    @staticmethod
    def sample_rate(quiet):
        normal = int(param('REFLECTION_SAMPLE_PERCENT'))
        # Only ordinary sampling tapers. A small ongoing sample can reset the rate.
        return max(1, normal // (2 ** min(3, quiet // 8))) if normal else 0

    @staticmethod
    def _directed(outcome):
        ratings = outcome.get('main_ratings') or {}
        return bool(outcome.get('recall_followup') or outcome.get('delivery_conflict')
                    or ratings.get('coverage') in ('missing', 'thin')
                    or ratings.get('gap_query')
                    or any(i.get('misleading') is True for i in ratings.get('items', ()) if isinstance(i, dict)))

    @staticmethod
    def _sample(row, outcome):
        # Keep the decision stable across restarts and replays. Older jobs keep their owner.
        if not row['run_id'] or not json.loads(row['details']).get('assembly'):
            return True
        if ReflectionMemoryStore._directed(outcome):
            return True
        draw = hashlib.sha256(row['run_id'].encode()).digest()
        percent = json.loads(row['details']).get('sample_percent', int(param('REFLECTION_SAMPLE_PERCENT')))
        return int.from_bytes(draw[:4], 'big') % 100 < percent

    def _record_outcome(self, db, row, outcome, *, response=False):
        """Keep a late receipt on the original observation, even during a deeper review."""
        before = json.loads(row['outcome'])
        if json.loads(dump(outcome)) == before:
            return False
        stage, recheck = row['stage'], row['recheck']
        if outcome.get('recall_followup') and before.get('recall_followup') != outcome['recall_followup']:
            # Supersede unfinished synthesis only for this observation. A blind
            # result or an older reprocessing pass cannot commit over new evidence.
            db.execute("""UPDATE thought_jobs SET done=1 WHERE subject=? AND done=0
                          AND mode='review_behavior_result' AND theme=?""",
                       (row['subject'], 'recall-selection-' + row['run_id']))
            if stage in ('reprocess', 'compare'):
                stage, recheck = 'done', 1
                db.execute("UPDATE observations SET proposals='[]',candidate_ids='[]' WHERE id=?", (row['id'],))
        delivery = outcome.get('delivery_status')
        if delivery and delivery != before.get('delivery_status'):
            if delivery in _DELIVERED or delivery == 'unknown':
                outcome.pop('delivery_conflict', None)
            elif stage == 'done' and json.loads(row['inquiry']).get('feedback_skipped') == 'selection_agrees':
                outcome['delivery_conflict'] = True
                response = True
        if response and stage == 'done' and row['evaluation'] == '{}' and self._directed(outcome):
            # Expiry of the outcome wait or a previous sampling skip cannot hide a late correction.
            stage = 'waiting'
            outcome.pop('evaluation_skipped', None)
            inquiry = json.loads(row['inquiry'])
            if 'feedback_skipped' in inquiry:
                inquiry['previous_feedback_skip'] = inquiry.pop('feedback_skipped')
                db.execute('UPDATE observations SET inquiry=? WHERE id=?', (dump(inquiry), row['id']))
        if stage == 'waiting' and response:
            stage = 'evaluate' if evaluation_enabled(row) else 'done'
            if stage == 'evaluate' and json.loads(row['details']).get('assembly'):
                outcome['sampling'] = 'directed' if self._directed(outcome) else 'ordinary'
            if stage == 'evaluate' and not self._sample(row, outcome):
                stage = 'done'
                outcome['evaluation_skipped'] = 'not_sampled'
            if stage == 'evaluate' and not self._open_slots(db, row['subject']):
                if outcome.get('recall_followup') or outcome.get('delivery_conflict'):
                    stage = 'waiting'  # 有定向补证的原轮留在原队列，等有空位再开始。
                else:
                    stage = 'done'
                    outcome['evaluation_skipped'] = 'queue_capacity'
        elif stage in ('done', 'reprocess', 'compare') and row['evaluation'] != '{}':
            recheck = 1
        db.execute("UPDATE observations SET outcome=?,stage=?,recheck=?,"
                   "retry_after=CASE WHEN stage='evaluate' THEN 0 ELSE retry_after END,"
                   "retry_count=CASE WHEN stage='evaluate' THEN 0 ELSE retry_count END WHERE id=?",
                   (dump(outcome), stage, recheck, row['id']))
        return True

    def _reviewable(self, row, *, quote_source=False):
        from .inquiry_sources import local_origin
        details = json.loads(row['details'])
        source = details.get('origin')
        # 本轮不需要查记忆，仍可能有人明确纠正上一轮。只接受原话，禁用轮自身不能送评。
        eligible = evaluation_enabled(row) or (quote_source and row['status'] == 'disabled')
        return (row['activity_id'] and row['run_id'] and row['created'] > 0 and eligible
                and details.get('mode') == 2 and isinstance(source, dict)
                and local_origin(self.path.parent, row['subject'], source)
                and not self.withdrawal_policy.intersects(row['subject'], (
                    row['activity_id'], row['run_id'], details.get('input_revision'), details,
                    json.loads(row['outcome']), json.loads(row['payload']))))

    @staticmethod
    def _silent(row):
        """Empty-query observations with no speaker, input text or verbal reply are not spoken turns."""
        if row['status'] != 'empty_query' or row['object_id']:
            return False
        details = json.loads(row['details'])
        if details.get('input_text'):
            return False
        outcome = json.loads(row['outcome'])
        return not any(
            isinstance(i, dict) and i.get('channel') == 'verbal' and (i.get('text') or '').strip()
            for i in outcome.get('planned_response', ())
        )

    def _segment_quote(self, subject, actor, prior_created, current_created, origin_data, quote):
        """Locate one unambiguous, non-withdrawn same-speaker external utterance segment."""
        from jshi.core.withdrawal_records import checked_path, database, has
        root = self.path.parent
        if not checked_path(root, 'subject.sqlite3').is_file():
            return None
        host = origin_data.get('run_id') if isinstance(origin_data, dict) else ''
        matches = []
        with database(root, False, 'subject.sqlite3') as db:
            if not has(db, 'experience_segments'):
                return None
            rows = db.execute(
                """SELECT segment_id, payload FROM experience_segments
                   WHERE subject_id=?
                     AND json_extract(payload, '$.actor_kind')='external'
                     AND json_extract(payload, '$.output_kind')='external_input'
                     AND json_extract(payload, '$.actor_object_id')=?
                     AND instr(coalesce(json_extract(payload, '$.text_raw'), ''), ?) > 0""",
                (subject, actor, quote),
            ).fetchall()
        for seg_id, raw in rows:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if (payload.get('subject_id') != subject
                    or (payload.get('state_delta') or {}).get('withdrawn')
                    or self.withdrawal_policy.intersects(subject, (seg_id, payload.get('source_ids') or ()))):
                continue
            text_raw = payload.get('text_raw')
            occurred_raw = payload.get('occurred_at')
            if not isinstance(text_raw, str) or quote not in text_raw or not isinstance(occurred_raw, str):
                continue
            try:
                occurred_ts = datetime.fromisoformat(occurred_raw).timestamp()
            except ValueError:
                continue
            if not (prior_created < occurred_ts <= current_created):
                continue
            seg_run = (payload.get('provenance') or {}).get('run_id') or payload.get('run_id') or ''
            if host and seg_run and seg_run != host:
                continue
            matches.append((seg_id, text_raw))
        return matches[0] if len(matches) == 1 else None

    def _read_segment_text(self, subject, seg_id):
        from jshi.core.withdrawal_records import checked_path, database, has
        if not seg_id or not isinstance(seg_id, str):
            return ''
        root = self.path.parent
        if not checked_path(root, 'subject.sqlite3').is_file():
            return ''
        with database(root, False, 'subject.sqlite3') as db:
            if not has(db, 'experience_segments'):
                return ''
            row = db.execute(
                'SELECT payload FROM experience_segments WHERE subject_id=? AND segment_id=?',
                (subject, seg_id),
            ).fetchone()
        if not row:
            return ''
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            return ''
        if ((payload.get('state_delta') or {}).get('withdrawn')
                or self.withdrawal_policy.intersects(subject, (seg_id, payload.get('source_ids') or ()))):
            return ''
        text_raw = payload.get('text_raw')
        return text_raw if isinstance(text_raw, str) else ''

    def _followup(self, db, current, outcome):
        """仅用相邻两轮的可核对关联选题。纠正线索本身不能证明旧回忆有错。"""
        ratings = outcome.get('main_ratings') or {}
        quote = ratings.get('previous_correction')
        conflicts = {i['ref'] for i in ratings.get('items', ()) if isinstance(i, dict) and current['status'] != 'disabled'
                     and i.get('misleading') is True and i.get('ref') in outcome.get('model_visible_ids', ())}
        if not (quote or conflicts):
            return
        details = json.loads(current['details'])
        text = details.get('input_text') or ''
        quote_ok = isinstance(quote, str) and 2 <= len(quote) <= 100 and quote == quote.strip()
        direct_quote = quote if (quote_ok and quote in text) else ''
        seg_candidate = quote if (quote_ok and not direct_quote) else ''
        if (not (direct_quote or seg_candidate or conflicts) or not current['object_id'] or not details.get('session_id')
                or not details.get('single_speaker_input')
                or not self._reviewable(current, quote_source=bool(direct_quote or seg_candidate))):
            return
        # 先取紧邻非静默轮再核对人、会话和活动，绝不越过其他实际交互轮找更早的同一人。
        candidates = db.execute("""SELECT * FROM observations WHERE subject=? AND id<? AND run_id!=''
                                   ORDER BY id DESC LIMIT 8""", (current['subject'], current['id'])).fetchall()
        prior = next((r for r in candidates if not self._silent(r)), None)
        if (not prior or prior['object_id'] != current['object_id'] or not self._reviewable(prior)
                or prior['activity_id'] == current['activity_id']
                or not 0 < current['created'] - prior['created'] <= float(param('RECALL_EVALUATION_WINDOW_SECONDS'))
                or current['created'] > time.time()):
            return
        previous = json.loads(prior['details'])
        intervening = db.execute("""SELECT * FROM observations WHERE subject=? AND run_id!=''
            AND id NOT IN (?,?) AND (activity_id IN (?,?) OR created BETWEEN ? AND ?)""",
            (current['subject'], prior['id'], current['id'], prior['activity_id'], current['activity_id'],
             prior['created'], current['created'])).fetchall()
        if (not previous.get('single_speaker_input') or previous.get('session_id') != details['session_id']
                or previous['origin'] != details['origin']
                or any(not self._silent(r) or r['activity_id'] in (prior['activity_id'], current['activity_id'])
                       for r in intervening)):
            return
        original = json.loads(prior['outcome'])
        common = conflicts.intersection(original.get('model_visible_ids', ()))
        seg_match = None
        if direct_quote:
            quote = direct_quote
        elif seg_candidate:
            seg_match = self._segment_quote(
                current['subject'], current['object_id'], prior['created'], current['created'],
                details.get('origin'), seg_candidate,
            )
            quote = seg_candidate if seg_match else ''
        else:
            quote = ''
        if (not (quote or common) or original.get('delivery_status') not in _DELIVERED
                or not any(i.get('channel') == 'verbal' and (i.get('text') or '').strip()
                           for i in original.get('planned_response', ()) if isinstance(i, dict))):
            return
        ref = dict(kind='previous_correction' if quote else 'misleading', run_id=current['run_id'],
                   activity_id=current['activity_id'], input_id=seg_match[0] if seg_match else details.get('input_revision'))
        if quote:
            if seg_match:
                seg_id, seg_text = seg_match
                ref.update(source='segment', segment_id=seg_id, start=seg_text.index(quote),
                           length=len(quote), created=current['created'])
            else:
                ref.update(start=text.index(quote), length=len(quote), created=current['created'])
        else:
            ref['event_ids'] = sorted(common)
        return prior, ref

    def _link_followup(self, db, current, outcome):
        match = self._followup(db, current, outcome)
        if match:
            prior, ref = match
            original = json.loads(prior['outcome'])
            original.update(recall_followup=ref, sampling='directed')
            self._record_outcome(db, prior, original, response=True)

    def followup_quote(self, task):
        """后续核对才按原件截取引文。来源失效、歧义、撤回或换轮时不提供。"""
        ref = json.loads(task['outcome']).get('recall_followup') or {}
        if ref.get('kind') != 'previous_correction':
            return ''
        with self.connect() as db:
            db.execute('BEGIN')
            current = db.execute('SELECT * FROM observations WHERE subject=? AND run_id=?',
                                 (task['subject'], ref['run_id'])).fetchone()
            match = current and self._followup(db, current, json.loads(current['outcome']))
            if (not match or match[1] != ref or any(match[0][key] != task[key]
                    for key in ('id', 'run_id', 'activity_id', 'outcome'))):
                return ''
            if ref.get('source') == 'segment':
                seg_text = self._read_segment_text(task['subject'], ref.get('segment_id') or ref.get('input_id'))
                return seg_text[ref['start']:ref['start'] + ref['length']] if seg_text else ''
            text = json.loads(current['details'])['input_text']
            return text[ref['start']:ref['start'] + ref['length']]

    def followup_event(self, task):
        """Expose a verified later statement as a distinct original, never as a recalled hit."""
        ref = json.loads(task['outcome']).get('recall_followup') or {}
        ident = ref.get('input_id')
        if not isinstance(ident, str) or not ident or not ref.get('created'):
            return None
        quote = self.followup_quote(task)
        if quote:
            return dict(event_id=ident, content=quote, kind='later_user_statement',
                        object_id=task['object_id'], query_object_role='interlocutor',
                        occurred_at=datetime.fromtimestamp(ref['created']).astimezone().isoformat())

    def link_cognition_revision(self, record, cognition):
        """人工修订只指向该认知的唯一原活动，不按时间猜测受影响的其他轮。"""
        if (record.subject_id != cognition.subject_id or record.event_type != 'epistemic_transition'
                or record.content.get('cognitive_content_id') != cognition.id
                or record.content.get('to') not in ('revised', 'rejected')
                or not cognition.activity_id or not record.id
                or record.created_at.utcoffset() is None or cognition.created_at.utcoffset() is None
                or not cognition.created_at <= record.created_at or record.created_at.timestamp() > time.time()
                or self.withdrawal_policy.intersects(record.subject_id, (record.id, record.source_ids,
                    record.content.get('segment_id'), cognition.id, cognition.source_ids))):
            return
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            matches = db.execute("""SELECT * FROM observations WHERE subject=? AND activity_id=?
                AND run_id!='' LIMIT 2""", (record.subject_id, cognition.activity_id)).fetchall()
            if len(matches) != 1 or not self._reviewable(matches[0]):
                return
            prior = matches[0]
            if (prior['created'] > cognition.created_at.timestamp()
                    or record.created_at.timestamp() - prior['created'] > float(param('RECALL_EVALUATION_WINDOW_SECONDS'))):
                return
            original = json.loads(prior['outcome'])
            if original.get('recall_followup'):
                return
            original.update(sampling='directed', recall_followup=dict(
                kind='epistemic_revision', record_id=record.id, cognition_ref=cognition.id,
                segment_id=record.content.get('segment_id')))
            self._record_outcome(db, prior, original, response=True)

    def link_run_outcome(self, run_id, plan, ratings):
        if not run_id:
            return
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT * FROM observations WHERE run_id=? AND {_LOCAL}', (run_id, *self._local)).fetchone()
            if row is None:
                return
            outcome = json.loads(row['outcome'])
            outcome.update(planned_response=plan, main_ratings=ratings, response_status='planned',
                           note='回应计划不等于交付；模型使用声明不等于真实有效')
            if not self._record_outcome(db, row, outcome, response=True):
                return
            self._link_followup(db, row, outcome)
            for ident in outcome.get('model_visible_ids', ()):
                if ident.startswith('insight:'):
                    db.execute('UPDATE insights SET last_used=? WHERE subject=? AND id=?',
                               (time.time(), row['subject'], ident.removeprefix('insight:')))

    def fail_run(self, run_id, status):
        if not run_id:
            return
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT * FROM observations WHERE run_id=? AND {_LOCAL}', (run_id, *self._local)).fetchone()
            if row:
                outcome = json.loads(row['outcome'])
                if outcome.get('response_status') == 'planned':
                    return  # a late failure notification cannot erase a recorded plan
                outcome['response_status'] = status
                self._record_outcome(db, row, outcome, response=True)

    def link_delivery(self, activity_id, status):
        if not activity_id:
            return
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute(f"SELECT * FROM observations WHERE activity_id=? AND run_id!='' AND {_LOCAL}",
                                  (activity_id, *self._local)).fetchall():
                outcome = json.loads(row['outcome'])
                outcome['delivery_status'] = status
                if self._record_outcome(db, row, outcome) and status in _DELIVERED:
                    # 播放回执可能比下一轮认知更晚到达。
                    following = db.execute("""SELECT * FROM observations WHERE subject=? AND id>?
                        AND run_id!='' ORDER BY id LIMIT 1""", (row['subject'], row['id'])).fetchone()
                    if following:
                        self._link_followup(db, following, json.loads(following['outcome']))

    def note_working_result(self, run_id, committed):
        if not run_id:
            return
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT outcome FROM observations WHERE run_id=? AND {_LOCAL}',
                             (run_id, *self._local)).fetchone()
            if row:
                outcome = json.loads(row['outcome'])
                outcome['working_set_committed'] = bool(committed)
                db.execute('UPDATE observations SET outcome=? WHERE run_id=?', (dump(outcome), run_id))

    def save_evaluation(self, observation, evaluation, reviewed_ids, connection=None):
        value = dict(evaluation, reviewed_ids=sorted(reviewed_ids), evaluator_version='recall-evaluation-v2',
                     evaluated_at=time.time())
        # A projection may still be waiting when new delivery evidence arrives.
        # Keep just the inputs that affect scoring, never a second copy of the plan.
        outcome = json.loads(observation.get('outcome') or '{}')
        value['reviewed_outcome'] = {k: outcome[k] for k in ('response_status', 'delivery_status',
                                     'main_ratings', 'model_visible_ids', 'recall_followup') if k in outcome}
        with self.connect(connection) as db:
            if observation.get('recheck'):
                previous = json.loads(observation['evaluation'])
                value['revision'] = previous.get('revision', 1) + 1
                value['previous'] = {k: v for k, v in previous.items() if k != 'previous'}
            db.execute('UPDATE observations SET evaluation=? WHERE subject=? AND id=?',
                       (dump(value), observation['subject'], observation['id']))

    def finish_discovery_evaluation(self, task, answer, reviewed_ids, question):
        return self._finish_evaluation(task, answer, reviewed_ids, 'discovery', question=question)

    def finish_legacy_evaluation(self, task, answer, reviewed_ids, reprocess):
        return self._finish_evaluation(task, answer, reviewed_ids, 'legacy', reprocess=reprocess)

    def _finish_evaluation(self, task, answer, reviewed_ids, owner, *, question=None, reprocess=False):
        """Commit one version, its feedback and its existing downstream handoffs together."""
        subject, ident = task['subject'], task['id']
        if task.get('recheck'):
            previous = json.loads(task['evaluation'])
            followup = json.loads(task['outcome']).get('recall_followup')
            if previous.get('needs_reprocess') and followup == previous.get('reviewed_outcome', {}).get('recall_followup'):
                # A revised rating alone doesn't warrant a second synthesis.
                reprocess = False
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            # A receipt can arrive during inference. Never commit a verdict on a stale snapshot.
            updated = db.execute("UPDATE observations SET stage=?,retry_count=0,retry_after=0,recheck=0 "
                                 "WHERE id=? AND subject=? AND stage='evaluate' AND deep_owner=? "
                                 f"AND outcome=? AND evaluation=? AND run_id=? AND {_LOCAL}",
                                 ('reprocess' if reprocess else 'done', ident, subject, owner,
                                  task['outcome'], task['evaluation'], task['run_id'], *self._local)).rowcount
            if not updated:
                return False
            if task.get('recheck'):
                db.execute('DELETE FROM feedback WHERE subject=? AND observation=?', (subject, ident))
            self.save_feedback(task, [r for r in answer['feedback'] if isinstance(r, dict)], reviewed_ids, connection=db)
            self.save_evaluation(task, answer, reviewed_ids, connection=db)
            if question is not None:
                self.questions.submit_one(db, subject, question)
            if task['run_id'] or owner == 'discovery':
                db.execute('INSERT INTO inner_rating_exports(observation,subject) '
                           f'SELECT id,subject FROM observations WHERE id=? AND {_LOCAL}', (ident, *self._exportable))
            # Advance only on a committed evaluation. Polling or foreground interruption
            # must not consume either the oldest or the most recent observation's turn.
            db.execute('INSERT INTO schedules(subject,last_run,prefer_recent) VALUES(?,0,1) '
                       'ON CONFLICT(subject) DO UPDATE SET prefer_recent=1-prefer_recent', (subject,))
            return True

    def pending_projection(self, subject):
        with self.connect() as db:
            row = db.execute('SELECT observation AS id FROM inner_rating_exports e JOIN observations o '
                             'ON e.observation=o.id AND e.subject=o.subject WHERE e.subject=? AND '
                             f'(token IS NULL OR lease_until<=?) AND {_LOCAL} ORDER BY failures,observation LIMIT 1',
                             (subject, time.time(), *self._exportable)).fetchone()
        return dict(row) if row else None

    def claim_projection(self, subject, observation):
        token = uuid4().hex
        now = time.time()
        with self.connect() as db:
            taken = db.execute('UPDATE inner_rating_exports SET token=?,lease_until=? WHERE subject=? '
                               'AND observation=? AND (token IS NULL OR lease_until<=?) AND EXISTS '
                               f'(SELECT 1 FROM observations WHERE id=? AND subject=? AND {_LOCAL})',
                               (token, now+300, subject, observation, now, observation, subject, *self._exportable)).rowcount
            if not taken:
                return None
            row = db.execute('SELECT id,activity_id,outcome,evaluation FROM observations WHERE subject=? AND id=?',
                             (subject, observation)).fetchone()
            reviewed = json.loads(row['evaluation']).get('reviewed_outcome')
            return dict(row, projection_token=token, outcome=dump(reviewed) if reviewed is not None else row['outcome'])

    def finish_projection(self, subject, task, *, success):
        with self.connect() as db:
            sql = ('DELETE FROM inner_rating_exports' if success else
                   'UPDATE inner_rating_exports SET token=NULL, lease_until=NULL, failures=failures+1')
            db.execute(sql + ' WHERE subject=? AND observation=? AND token=?',
                       (subject, task['id'], task['projection_token']))

    def pending(self, subject):
        """Compatibility inspection, including jobs temporarily held for retry."""
        return self.next_recall(subject, force=True)

    def next_recall(self, subject, *, now=None, force=False, continuing=False, skip_inquiry=False):
        """Resume work in progress, then alternate oldest and newest evaluations."""
        now = time.time() if now is None else now
        cutoff = now - float(param('RECALL_OUTCOME_WAIT_SECONDS'))
        with self.connect() as db:
            # No payload scan or write lock on a normal idle poll.
            due = db.execute(f"""
                SELECT id,stage,run_id,status,details,outcome FROM observations o WHERE subject=? AND {_LOCAL} AND (
                   (stage!='done' AND run_id!='' AND (status IN ('disabled','empty_query')
                       OR json_extract(details,'$.mode')=1))
                   OR (stage='waiting' AND (created<=? OR json_extract(outcome,'$.sampling')='directed'))
                   OR (stage='done' AND recheck=1 AND NOT EXISTS (
                       SELECT 1 FROM inner_rating_exports e WHERE e.observation=o.id)))
                ORDER BY created,id
            """, (subject, *self._local, cutoff)).fetchall()
            if due:
                # Serialize admission with foreground outcomes, not with idle polling.
                db.execute('BEGIN IMMEDIATE')
            slots = self._open_slots(db, subject) if due else 0
            for item in due:
                if not evaluation_enabled(item) or (item['stage'] == 'waiting'
                        and not self._sample(item, json.loads(item['outcome']))):
                    outcome_data = json.loads(item['outcome'])
                    if not evaluation_enabled(item):
                        if item['run_id'] and item['status'] in ('disabled', 'empty_query'):
                            skip_reason = item['status']
                        elif item['run_id'] and json.loads(item['details']).get('mode') == 1:
                            skip_reason = 'shadow'
                        else:
                            skip_reason = 'disabled'
                    else:
                        skip_reason = 'not_sampled'
                    outcome_data['evaluation_skipped'] = skip_reason
                    db.execute("UPDATE observations SET stage='done',recheck=0,outcome=? WHERE id=? AND subject=? "
                               "AND stage=? AND outcome=?", (dump(outcome_data), item['id'], subject, item['stage'], item['outcome']))
                elif not slots:
                    continue  # retain overdue originals, including those awaiting a recheck
                elif item['stage'] == 'waiting':
                    # The outcome wait has ended, not the usefulness of the experience.
                    slots -= db.execute("UPDATE observations SET stage='evaluate',"
                                        "details=CASE WHEN created<=? AND json_extract(outcome,'$.sampling') IS NULL "
                                        "THEN json_set(details,'$.wait_expired',1) ELSE details END "
                                        "WHERE id=? AND subject=? AND stage='waiting' AND outcome=?",
                                        (cutoff, item['id'], subject, item['outcome'])).rowcount
                else:
                    slots -= db.execute("UPDATE observations SET stage='evaluate' WHERE id=? AND subject=? "
                                        "AND stage='done' AND recheck=1 AND NOT EXISTS "
                                        "(SELECT 1 FROM inner_rating_exports WHERE observation=?)",
                                        (item['id'], subject, item['id'])).rowcount
            recent = db.execute('SELECT prefer_recent FROM schedules WHERE subject=?', (subject,)).fetchone()
            order = 'DESC' if recent and recent[0] else 'ASC'
            row = db.execute("SELECT * FROM observations WHERE id=(SELECT id FROM observations "
                             "WHERE subject=? AND stage IN ('evaluate','reprocess','compare') "
                             f"AND {_LOCAL} AND (? OR deep_owner!='discovery') AND (? OR (retry_after<=? AND retry_count<?)) "
                             "AND (?=0 OR stage!='evaluate' OR recheck=1 OR inquiry!='{}') "
                             "AND (?=0 OR stage!='evaluate' OR recheck=1 OR run_id='' "
                             "OR coalesce(json_extract(details,'$.assembly'),'{}')='{}' OR json_extract(inquiry,'$.done')=1) "
                             "ORDER BY CASE WHEN retry_count>=? THEN 2 WHEN retry_after>? THEN 1 ELSE 0 END, "
                             "stage='evaluate', CASE WHEN stage!='evaluate' THEN id END, "
                             f"created {order}, id {order} LIMIT 1)",
                             (subject, *self._local, int(self.discovery_supported), int(force), now,
                              backlog.MAX_ATTEMPTS, int(continuing), int(skip_inquiry),
                              backlog.MAX_ATTEMPTS, now)).fetchone()
        return dict(row) if row else None

    @contextmanager
    def recall_attempt(self, task, *, now=None, ignore=()):
        """Defer this stage only. A pause or failure after its commit cannot penalize the next one."""
        try:
            yield
        except ignore:
            raise
        except Exception:
            now = time.time() if now is None else now
            with self.connect() as db:
                db.execute('UPDATE observations SET retry_count=retry_count+1,retry_after=? '
                           'WHERE subject=? AND id=? AND stage=? AND outcome=? AND retry_count=?',
                           (now + float(param('REFLECTION_INTERVAL_SECONDS')), task['subject'], task['id'],
                            task['stage'], task['outcome'], task['retry_count']))
            raise

    def link_outcome(self, subject, since, visible_ids, activity_id, plan):
        outcome = {'activity_id': activity_id, 'model_visible_ids': list(visible_ids),
                   'planned_response': plan, 'note': '回应计划不等于已经交付或解决问题'}
        with self.connect() as db:
            db.execute("UPDATE observations SET outcome=? WHERE subject=? AND created>=? AND stage=? AND run_id='' "
                       f"AND {_LOCAL}", (dump(outcome), subject, since, 'evaluate', *self._local))
            for ident in visible_ids:
                if ident.startswith('insight:'):
                    db.execute('UPDATE insights SET last_used=? WHERE subject=? AND id=?',
                               (time.time(), subject, ident.removeprefix('insight:')))

    def finish_stage(self, observation, stage, *, skip_reason='', outcome_updates=None):
        with self.connect() as db:
            if not skip_reason and not outcome_updates:
                db.execute('UPDATE observations SET stage=?,retry_count=0,retry_after=0 WHERE id=?', (stage, observation))
                return
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT outcome FROM observations WHERE id=?', (observation,)).fetchone()
            outcome = json.loads(row[0] or '{}') if row else {}
            if skip_reason:
                outcome['evaluation_skipped'] = skip_reason
            if isinstance(outcome_updates, dict):
                outcome.update(outcome_updates)
            db.execute('UPDATE observations SET stage=?,outcome=?,retry_count=0,retry_after=0 WHERE id=?',
                       (stage, dump(outcome), observation))

    def set_proposals(self, observation, items):
        with self.connect() as db:
            db.execute("UPDATE observations SET stage=?,proposals=?,candidate_ids=?,retry_count=0,retry_after=0 "
                       "WHERE id=? AND stage='reprocess'",
                       ('compare' if items else 'done', dump(items), dump([v['id'] for v in items]), observation))

    def save_feedback(self, observation, feedback, visible_ids, connection=None):
        now = time.time()
        with self.connect(connection) as db:
            for item in feedback:
                event_id = str(item.get('event_id', ''))
                effect = {'helpful': 1, 'irrelevant': -1, 'misleading': -1, 'neutral': 0}.get(item.get('judgment'))
                reason = str(item.get('reason', '')).strip()[:int(param('REFLECTION_ITEM_CHARS'))]
                if event_id not in visible_ids or effect is None or not reason:
                    continue
                db.execute('INSERT OR REPLACE INTO feedback(subject,observation,event_id,query,object_id,effect,'
                           'reason,created,scope,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (observation['subject'], observation['id'], event_id, observation['query'],
                            observation['object_id'], effect, reason, now,
                            observation.get('scope', '') if observation.get('run_id') else '', observation.get('created')))
            db.execute('DELETE FROM feedback WHERE created<?',
                       (now - float(param('REFLECTION_FEEDBACK_DAYS')) * 86400,))
            db.execute('DELETE FROM feedback WHERE subject=? AND rowid NOT IN '
                       '(SELECT rowid FROM feedback WHERE subject=? ORDER BY observed_at DESC,created DESC LIMIT ?)',
                       (observation['subject'], observation['subject'], int(param('REFLECTION_FEEDBACK_ROWS'))))

    def adjustments(self, subject, query, object_id, *, object_ids=()):
        now = time.time()
        lifetime = float(param('REFLECTION_FEEDBACK_DAYS')) * 86400
        with self.connect() as db:
            rows = db.execute('SELECT * FROM feedback WHERE subject=? AND observed_at>? AND observed_at<=created '
                              'AND created<=? ORDER BY observed_at DESC LIMIT ?',
                              (subject, now - lifetime, now, int(param('REFLECTION_FEEDBACK_ROWS')))).fetchall()
        signals = {}
        for row in rows:
            if not param('RECALL_FEEDBACK_ENABLED'):
                break
            if row['object_id'] != (object_id or ''):
                continue
            if row['scope']:
                scope = set(json.loads(row['scope']))
                expected = set(object_ids) | ({object_id} if object_id else set())
                if not scope or scope != expected:
                    continue
            match = similarity(query, row['query'])
            if match < float(param('REFLECTION_FEEDBACK_SIMILARITY')):
                continue
            age = (now - row['observed_at']) / lifetime
            value = row['effect'] * match * max(0, 1 - age)
            signals.setdefault(row['event_id'], []).append(value)
        # 平均而非累加：重复召回不能无限强化主观评价。
        return {key: float(param('REFLECTION_FEEDBACK_WEIGHT')) * sum(values) / len(values)
                for key, values in signals.items()}

    def latest_standard(self, subject, connection=None):
        with self.connect(connection) as db:
            row = db.execute('SELECT * FROM standards WHERE subject=? ORDER BY id DESC LIMIT 1', (subject,)).fetchone()
        return dict(row) if row and row['text'] else None

    def samples(self, subject, connection=None):
        with self.connect(connection) as db:
            rows = db.execute('SELECT * FROM pressure WHERE subject=? ORDER BY bucket,rank,created DESC', (subject,)).fetchall()
        return [dict(row, item=json.loads(row['payload'])) for row in rows]

    @staticmethod
    def readable_draft(candidate):
        """Validate generated prose only. Never edit original evidence or strip its source links."""
        from jshi.memory.prose import is_machine_line
        from jshi.memorycontrol.narrative import NO_ACTION, PENDING, PLAYED
        for value in (candidate.get('content'), candidate.get('relation', '')):
            if not isinstance(value, str) or _HOST_MARKER.search(value):
                return False
            if any(note in value for note in (NO_ACTION, PENDING, PLAYED)):
                return False
            lines = value.strip().splitlines()
            if len(lines) > 1 and _structured_record(value.strip()):
                return False
            for line in lines:
                line = line.strip()
                if line.startswith(_CONTROL_HEADERS) or is_machine_line(line) or _structured_record(line):
                    return False
        return bool(candidate['content'].strip())

    def prepare_candidates(self, candidates, sources, object_id, subject=None, *, evidence=None):
        items = {}
        max_chars = int(param('REFLECTION_ITEM_CHARS'))
        for candidate in candidates[:int(param('REFLECTION_COMPARE_ITEMS')) // 2]:
            text = candidate.get('content')
            all_refs = candidate.get('source_ids')
            if not self.readable_draft(candidate) or len(text) > max_chars or not isinstance(all_refs, list):
                continue
            if not all(isinstance(ref, str) and ref and ref.strip() == ref
                       and ref in sources and not ref.startswith('insight:')
                       for ref in all_refs) or not all_refs:
                continue
            text = text.strip()
            # 同一个人可以在两个地点说出同一句话。先核实范围再去重，未确认地点时沿用原主键。
            scope = candidate.get('person_scope')
            owner = object_id or scope or ''
            if not isinstance(owner, str) or scope and not isinstance(scope, str):
                continue
            ids = list(dict.fromkeys(all_refs))
            place = ''
            if subject and self.situation is not None:
                from .experience_intake import place_scope
                place = place_scope(self, subject, ids, person=scope or '')
            identity = [owner, text, place] if place else [owner, text]
            ident = hashlib.sha256(dump(identity).encode()).hexdigest()
            item = {'id': ident, 'content': text, 'source_ids': ids,
                    'object_id': owner, 'relation': candidate.get('relation', '')[:max_chars],
                    'kind': 'reflection_insight'}
            if place:
                item['place_id'] = place
            if scope and scope == owner:
                item['person_scope'] = scope
            if len(dump(item).encode()) <= int(param('REFLECTION_PRESSURE_BYTES')):
                if evidence:
                    remaining = max_chars
                    excerpts = {}
                    for ref in item['source_ids']:
                        snippet = str(evidence.get(ref) or '')[:remaining]
                        if snippet:
                            excerpts[ref] = snippet
                            remaining -= len(snippet)
                    item['evidence_excerpts'] = excerpts
                items[ident] = item
        if subject is not None and items:
            # 升级前主键只取正文哈希。同一人物的旧认识继续沿用原 ID。
            with self.connect() as db:
                for item in items.values():
                    old = hashlib.sha256(item['content'].encode()).hexdigest()
                    row = db.execute('SELECT payload FROM pressure WHERE subject=? AND id=? UNION ALL '
                                     'SELECT payload FROM insights WHERE subject=? AND id=? LIMIT 1',
                                     (subject, old, subject, old)).fetchone()
                    if row:
                        previous = json.loads(row[0])
                        if (previous.get('object_id','') == item['object_id']
                                and previous.get('place_id','') == item.get('place_id','')):
                            item['id'] = old
        return list(items.values())

    def add_candidates(self, subject, candidates, sources, object_id):
        items = self.prepare_candidates(candidates, sources, object_id, subject)
        with self.connect() as db:
            return self._insert_samples(subject, items, db)

    def _insert_samples(self, subject, items, db):
        added = []
        for item in items:
            # A pending review can predate the prose check at proposal creation.
            if not self.readable_draft(item):
                continue
            ident = item['id']
            if self.withdrawal_policy.intersects(subject, (ident, item.get('source_ids', []))):
                continue
            if db.execute('SELECT 1 FROM pressure WHERE subject=? AND id=?', (subject, ident)).fetchone():
                continue
            # 先填 A，再填 B；后续交替更新，两个容器永不封闭。
            totals = {r['bucket']: r['n'] for r in db.execute(
                'SELECT bucket,SUM(bytes) n FROM pressure WHERE subject=? GROUP BY bucket', (subject,))}
            state = db.execute('SELECT phase FROM pressure_state WHERE subject=?', (subject,)).fetchone()
            phase = state[0] if state else 'A'
            bucket = phase[-1]
            payload = dump({key: value for key, value in item.items() if key != 'evidence_excerpts'})
            size = len(payload.encode())
            if size > int(param('REFLECTION_PRESSURE_BYTES')):
                continue
            rank = db.execute('SELECT COALESCE(MAX(rank),0)+1 FROM pressure WHERE subject=? AND bucket=?',
                              (subject, bucket)).fetchone()[0]
            db.execute('INSERT INTO pressure VALUES(?,?,?,?,?,?,?)',
                       (subject, ident, bucket, payload, size, rank, time.time()))
            if phase.startswith('rolling'):
                phase = 'rollingB' if bucket == 'A' else 'rollingA'
            elif totals.get(bucket, 0) + size >= int(param('REFLECTION_PRESSURE_BYTES')):
                phase = 'B' if bucket == 'A' else 'rollingA'
            db.execute('INSERT OR REPLACE INTO pressure_state VALUES(?,?)', (subject, phase))
            added.append(ident)
        return added

    def order_and_trim(self, subject, ordered_ids, connection=None):
        """局部比较只改样本间的相对位置，未比较的样本不凭空打分。"""
        with self.connect(connection) as db:
            for bucket in ('A', 'B'):
                rows = db.execute('SELECT id,rank FROM pressure WHERE subject=? AND bucket=? ORDER BY rank,created',
                                  (subject, bucket)).fetchall()
                ranks = {r['id']: r['rank'] for r in rows}
                ids = [ident for ident in ordered_ids if ident in ranks]
                positions = sorted(ranks[ident] for ident in ids)
                for ident, rank in zip(ids, positions):
                    db.execute('UPDATE pressure SET rank=? WHERE subject=? AND id=?', (rank, subject, ident))
                total = db.execute('SELECT COALESCE(SUM(bytes),0) FROM pressure WHERE subject=? AND bucket=?',
                                   (subject, bucket)).fetchone()[0]
                # 尚待补入的纠错优先留在原桶，不能突破硬上限或改变模型给出的相对名次。
                for row in db.execute("""SELECT id,bytes FROM pressure WHERE subject=? AND bucket=?
                        ORDER BY EXISTS(SELECT 1 FROM memory_deferred d WHERE d.subject=pressure.subject
                            AND d.id=pressure.id AND json_extract(d.choice,'$.correction')=1), rank DESC,created""",
                                      (subject, bucket)).fetchall():
                    if total <= int(param('REFLECTION_PRESSURE_BYTES')):
                        break
                    db.execute('DELETE FROM pressure WHERE subject=? AND id=?', (subject, row['id']))
                    total -= row['bytes']

    def standard_due(self, subject, connection=None):
        with self.connect(connection) as db:
            rows = db.execute('SELECT id,bucket,bytes FROM pressure WHERE subject=?', (subject,)).fetchall()
        if not rows:
            return False
        previous = self.latest_standard(subject, connection)
        if previous is None:
            return len(rows) >= 4
        baseline = set(json.loads(previous['snapshot']))
        # 只算仍在容器中、与上一版相比新增的不同认识；分母为当前实际占用。
        for bucket in ('A', 'B'):
            members = [r for r in rows if r['bucket'] == bucket]
            total = sum(r['bytes'] for r in members)
            new = sum(r['bytes'] for r in members if r['id'] not in baseline)
            if total and new / total >= float(param('REFLECTION_RENEW_RATIO')):
                return True
        return False

    def comparison_position(self, subject):
        with self.connect() as db:
            row = db.execute('SELECT position FROM comparison_cursors WHERE subject=?', (subject,)).fetchone()
        return row[0] if row else 0

    def advance_comparison(self, subject, count, connection=None):
        with self.connect(connection) as db:
            db.execute('INSERT INTO comparison_cursors VALUES(?,?) ON CONFLICT(subject) '
                       'DO UPDATE SET position=position+excluded.position', (subject, count))

    def save_standard(self, subject, text, evidence, connection=None):
        with self.connect(connection) as db:
            snapshot = [r[0] for r in db.execute('SELECT id FROM pressure WHERE subject=?', (subject,))]
            db.execute('INSERT INTO standards(subject,text,evidence,snapshot,created) VALUES(?,?,?,?,?)',
                       (subject, text, dump(evidence), dump(snapshot), time.time()))

    def admit(self, subject, ids, base_bytes, *, outlets=None, connection=None, choices=None):
        # Pre-upgrade direct writers still respect their original, smaller allowance.
        cap = None
        if choices is None:
            ratio = float(param('REFLECTION_MEMORY_RATIO'))
            cap = max(int(param('REFLECTION_MEMORY_BOOTSTRAP_BYTES')), int(base_bytes * ratio / (1 - ratio)))
        with self.connect(connection) as db:
            if connection is None:
                db.execute('BEGIN IMMEDIATE')
            return retention.admit(self, db, subject, ids, outlets or {k: ['memory'] for k in ids},
                                   choices or {}, cap=cap)

    def commit_review(self, subject, task, proposals, decision, base_bytes, *, update_standard):
        """去留、试验区限额和任务进度一并提交。中断时从原任务重试。"""
        reviewed = set(decision.ordered)
        discarded = set(decision.discard)
        remaining = [item for item in proposals if item['id'] not in reviewed]
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            observation, job = task.get('id'), task.get('job_id')
            if observation:
                row = db.execute("SELECT proposals FROM observations WHERE subject=? AND id=? AND stage='compare'",
                                 (subject, observation)).fetchone()
                if not row or json.loads(row[0]) != proposals:
                    return None
            if job:
                row = db.execute('SELECT payload FROM thought_jobs WHERE subject=? AND id=? AND done=0',
                                 (subject, job)).fetchone()
                if not row or json.loads(row[0])['proposals'] != proposals:
                    return None
            db.executemany('DELETE FROM pressure WHERE subject=? AND id=?', [(subject, key) for key in discarded])
            kept = reviewed - discarded
            self._insert_samples(subject, [item for item in proposals if item['id'] in kept], db)
            admitted = self.admit(subject, decision.admit, base_bytes, outlets=decision.outlets, connection=db,
                                  choices=decision.choices)
            self.order_and_trim(subject, decision.ordered, db)
            self.advance_comparison(subject, max(1, len(reviewed) // 2), db)
            updated = update_standard and self.standard_due(subject, db)
            if updated:
                prev = self.latest_standard(subject, db)
                self.save_standard(subject, decision.standard, {
                    'ordered_ids': list(decision.ordered), 'reasons': decision.reasons,
                    'previous_version': prev['id'] if prev else None}, db)
            if observation:
                db.execute('UPDATE observations SET proposals=?,stage=?,retry_count=0,retry_after=0 WHERE subject=? AND id=?',
                           (dump(remaining), 'compare' if remaining else 'done', subject, observation))
            if job:
                db.execute('UPDATE thought_jobs SET payload=?,done=? WHERE subject=? AND id=?',
                           (dump({'proposals': remaining}), int(not remaining), subject, job))
            delivered = {}
            for key in decision.admit:
                row = db.execute('SELECT outlets FROM insights WHERE subject=? AND id=?', (subject, key)).fetchone()
                delivered[key] = [kind for kind in decision.outlets[key] if row and kind in json.loads(row[0])]
        return admitted, updated, delivered

    def experiences(self, subject, outlet, *, object_id=None, place_id=None, limit=4):
        """按出口查看已接纳的交接凭证。认知只读 situation_experiences 中已复核的版本。"""
        from .experience_intake import ROUTES, accepted_source
        if (outlet not in ROUTES or limit <= 0 or outlet == 'person_experience' and not object_id
                or outlet == 'place_experience' and not place_id):
            return []
        result = []
        with self.connect() as db:
            rows = db.execute("""SELECT i.id,i.created,i.payload,i.origin,o.value AS outlet
                FROM insights i, json_each(i.outlets) o WHERE i.subject=? AND o.value=?
                AND (? IS NULL OR json_extract(i.payload,'$.object_id')=?)
                AND (? IS NULL OR json_extract(i.payload,'$.place_id')=?)
                ORDER BY i.created DESC,i.id""", (subject, outlet, object_id, object_id, place_id, place_id))
            for row in rows:
                if accepted_source(self, subject, row):
                    result.append(dict(json.loads(row['payload']), created=row['created']))
                    if len(result) == limit:
                        break
        return result

    def person_review_state(self, subject, person):
        """Only the reconciled version is current after these source decisions have been consumed."""
        with self.connect() as db:
            receipts = {(row[0],row[1]) for row in db.execute(
                'SELECT origin,source_key FROM person_review_receipts WHERE subject=? AND person=?', (subject,person))}
            maintained = db.execute('''SELECT 1 FROM experience_versions
                WHERE subject=? AND scope='person' AND scope_key=? LIMIT 1''', (subject,person)).fetchone()
            return (self.withdrawal_policy.quarantine_backend(subject) or bool(maintained)
                    or any(origin == 'portrait' or origin.startswith('portrait:') for origin, _ in receipts)), receipts

    def recall_insights(self, subject, query, object_id, limit, allowed_objects=()):
        from jshi.memory.port import RecalledFragment
        with self.connect() as db:
            terms = list(query_terms(query))[:int(param('REFLECTION_COMPARE_ITEMS'))]
            if not terms or not limit:
                return []
            clauses = ' OR '.join("payload LIKE ? ESCAPE '\\'" for _ in terms)
            patterns = ['%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%' for term in terms]
            rows = db.execute("SELECT * FROM insights WHERE subject=? AND EXISTS "
                              "(SELECT 1 FROM json_each(outlets) WHERE value='memory') AND (" + clauses + ') '
                              'ORDER BY last_used DESC,created DESC LIMIT ?',
                              (subject, *patterns, int(param('REFLECTION_INSIGHT_CANDIDATES')))).fetchall()
        result = []
        for row in rows:
            item = retention.active(self, subject, row, time.time())
            if not item:
                continue
            if object_id and item['object_id'] != object_id:
                continue
            if not object_id and not allowed_objects and item.get('object_id'):
                continue
            if allowed_objects and item['object_id'] not in allowed_objects:
                continue
            score = similarity(query, item['content'])
            if score <= 0:
                continue
            age = max(0, time.time() - max(row['created'], row['last_used']))
            score *= 2 ** (-age / (float(param('REFLECTION_MEMORY_HALF_LIFE_DAYS')) * 86400))
            result.append(RecalledFragment(
                event_id='insight:' + row['id'], event_type='reflection_insight', kind='reflection_insight',
                text=item['content'], content='【自省形成的认识，可修订】' + item['content'],
                object_id=item['object_id'] or None, source_ids=tuple(item['source_ids']), score=score,
                supersedes=tuple(item.get('supersedes', ())),
                occurred_at=datetime.fromtimestamp(row['created']).astimezone()))
        return sorted(result, key=lambda r: r.score, reverse=True)[:limit]

    def legacy_work_turn(self, subject, *, record=None):
        with self.connect() as db:
            if record:
                db.execute('insert or replace into reflection_rotation values(?,?)', (subject, record))
            row = db.execute('select last_kind from reflection_rotation where subject=?', (subject,)).fetchone()
            return row[0] if row else None

    def last_run(self, subject):
        with self.connect() as db:
            row = db.execute('SELECT last_run FROM schedules WHERE subject=?', (subject,)).fetchone()
        return row[0] if row else 0

    def enqueue_thought(self, subject, mode, payload, theme, connection=None):
        with self.connect(connection) as db:
            if connection is None:
                db.execute('BEGIN IMMEDIATE')
            # Review themes are immutable originating activity IDs. A consumed review
            # is still a delivery receipt if a producer restarts before acknowledging it.
            existing = db.execute("SELECT id FROM thought_jobs WHERE subject=? AND mode=? AND theme=? "
                                  "AND (done=0 OR mode IN ('review_behavior_result','inquiry'))", (subject, mode, theme)).fetchone()
            if existing:
                return existing[0]
            count = db.execute("SELECT COUNT(*) FROM thought_jobs WHERE subject=? AND done=0 AND mode!='six_questions'",
                               (subject,)).fetchone()[0]
            from jshi.core.params import introspection_max_queue
            if count >= introspection_max_queue():
                return None
            return db.execute('INSERT INTO thought_jobs(subject,mode,payload,theme,created) VALUES(?,?,?,?,?)',
                              (subject, mode, dump(payload), theme, time.time())).lastrowid

    def pending_thought(self, subject, *, skip_inquiry=False, now=None, force=False):
        stamp = time.time() if now is None else now
        deferred = None
        with self.connect() as db:
            rows = db.execute("SELECT * FROM thought_jobs WHERE subject=? AND done=0 AND mode!='six_questions' "
                              "AND (?=0 OR mode!='inquiry') ORDER BY id", (subject, int(skip_inquiry))).fetchall()
        for row in rows:
            try:
                payload = json.loads(row['payload'] or '{}')
            except (TypeError, ValueError):
                payload = {}
            retries = int(payload.get('retries', 0) or 0) if isinstance(payload, dict) else 0
            if retries >= backlog.MAX_ATTEMPTS:
                continue
            retry_after = float(payload.get('retry_after', 0) or 0) if isinstance(payload, dict) else 0.0
            if retry_after <= stamp:
                return dict(row)
            if deferred is None:
                deferred = dict(row)
        return deferred if force else None

    def finish_thought(self, ident):
        with self.connect() as db:
            db.execute('UPDATE thought_jobs SET done=1 WHERE id=?', (ident,))

    def ran(self, subject, now):
        with self.connect() as db:
            db.execute('INSERT INTO schedules(subject,last_run) VALUES(?,?) ON CONFLICT(subject) '
                       'DO UPDATE SET last_run=excluded.last_run', (subject, now))
