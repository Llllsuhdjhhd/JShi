from __future__ import annotations

import atexit
import json
import logging
import queue
import sqlite3
import threading
import weakref
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .domain import (
    Activity,
    ActivityKind,
    ActivityStatus,
    CognitiveContent,
    CognitiveKind,
    EpistemicStatus,
    EvidenceKind,
    HistoryKind,
    HistoryRecord,
    PersonalItem,
    PersonalKind,
    PersonalStatus,
    StateTransition,
    utc_now,
)

logger = logging.getLogger(__name__)


class SubjectRepository:
    def __init__(self, path: str | Path) -> None:
        from jshi.core.data_space import context_for
        self.path = Path(path)
        self._space = context_for(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        if self._space:
            self._space.assert_writable(self.path)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS personal_items (
                    id TEXT PRIMARY KEY,
                    subject_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT '中',
                    entry_type TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS ix_personal_subject
                    ON personal_items(subject_id, kind, status);

                CREATE TABLE IF NOT EXISTS activities (
                    id TEXT PRIMARY KEY,
                    subject_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    intention_ids TEXT NOT NULL,
                    response_statuses TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_activity_subject
                    ON activities(subject_id, status);

                CREATE TABLE IF NOT EXISTS cognitive_contents (
                    id TEXT PRIMARY KEY,
                    subject_id TEXT NOT NULL,
                    activity_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    epistemic_status TEXT NOT NULL,
                    evidence_kind TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    model TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_cognitive_activity
                    ON cognitive_contents(activity_id, created_at);

                CREATE TABLE IF NOT EXISTS transitions (
                    id TEXT PRIMARY KEY,
                    subject_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS histories (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    subject_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_history_subject
                    ON histories(subject_id, kind, sequence);
                -- Recent history across all kinds must not scan and sort the
                -- subject's entire history at every post-activity hook.
                CREATE INDEX IF NOT EXISTS ix_history_subject_sequence
                    ON histories(subject_id, sequence);
                CREATE INDEX IF NOT EXISTS ix_memory_segment
                    ON histories(subject_id, json_extract(content, '$.segment_id'))
                    WHERE event_type IN ('memory_external', 'memory_internal', 'memory_dream')
                      AND json_valid(content);
                """
            )
            history_columns = {r["name"] for r in connection.execute("PRAGMA table_info(histories)")}
            for name in ("space_id", "run_id", "run_purpose"):
                if name not in history_columns:
                    connection.execute(f"ALTER TABLE histories ADD COLUMN {name} TEXT")
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(activities)"
                ).fetchall()
            }
            if "response_statuses" not in columns:
                connection.execute(
                    "ALTER TABLE activities ADD COLUMN response_statuses TEXT NOT NULL DEFAULT '[]'"
                )
            personal_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(personal_items)"
                ).fetchall()
            }
            if "level" not in personal_columns:
                connection.execute(
                    "ALTER TABLE personal_items ADD COLUMN level TEXT NOT NULL DEFAULT '中'"
                )
            if "entry_type" not in personal_columns:
                connection.execute(
                    "ALTER TABLE personal_items ADD COLUMN entry_type TEXT NOT NULL DEFAULT ''"
                )
        try:
            # Readers no longer wait behind the frequent diagnostic writes.
            with closing(sqlite3.connect(self.path, timeout=30)) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            logger.warning("WAL mode unavailable for %s", self.path)
        self._history = _history_writer(self.path, self._space)

    def flush_history(self) -> None:
        self._history.flush()

    def add_personal_item(self, item: PersonalItem) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO personal_items (
                    id, subject_id, kind, content, source_ids, status, metadata,
                    revision, created_at, updated_at, level, entry_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.subject_id,
                    item.kind.value,
                    item.content,
                    _dump_ids(item.source_ids),
                    item.status.value,
                    json.dumps(item.metadata, ensure_ascii=False),
                    item.revision,
                    item.created_at.isoformat(),
                    item.updated_at.isoformat(),
                    item.level,
                    item.entry_type,
                ),
            )

    def get_personal_item(self, item_id: str) -> PersonalItem:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM personal_items WHERE id = ?", (item_id,)
            ).fetchone()
        if row is None:
            raise KeyError(item_id)
        return _personal(row)

    def list_personal_items(
        self,
        subject_id: str,
        kind: PersonalKind | None = None,
        active_only: bool = True,
    ) -> Sequence[PersonalItem]:
        clauses = ["subject_id = ?"]
        arguments: list[object] = [subject_id]
        if kind:
            clauses.append("kind = ?")
            arguments.append(kind.value)
        if active_only:
            clauses.append("status = ?")
            arguments.append(PersonalStatus.ACTIVE.value)
        query = "SELECT * FROM personal_items WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at"
        with self._connect() as connection:
            rows = connection.execute(query, arguments).fetchall()
        items: list[PersonalItem] = []
        for row in rows:
            try:
                items.append(_personal(row))
            except ValueError as exc:
                # 已废除种类（如旧数据里的 concern）不进入个人世界装载。
                logger.warning("skip legacy personal item: %s", exc)
        return tuple(items)

    def update_personal_status(
        self, item_id: str, status: PersonalStatus
    ) -> PersonalItem:
        item = self.get_personal_item(item_id)
        updated = replace(
            item,
            status=status,
            revision=item.revision + 1,
            updated_at=utc_now(),
        )
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE personal_items
                SET status = ?, revision = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    updated.status.value,
                    updated.revision,
                    updated.updated_at.isoformat(),
                    item_id,
                ),
            )
        return updated

    def update_personal_metadata(
        self, item_id: str, metadata: Mapping[str, Any]
    ) -> PersonalItem:
        """合并更新个人条目 metadata；值为 None 的键表示删除。

        活跃区剔除/恢复使用该通道（zone_state / evicted_at），
        不改变事件本体内容与 status。
        """
        current = self.get_personal_item(item_id)
        merged = dict(current.metadata)
        merged.update(metadata)
        cleaned = {key: value for key, value in merged.items() if value is not None}
        updated = replace(
            current,
            metadata=cleaned,
            revision=current.revision + 1,
            updated_at=utc_now(),
        )
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE personal_items
                SET metadata = ?, revision = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(cleaned, ensure_ascii=False),
                    updated.revision,
                    updated.updated_at.isoformat(),
                    item_id,
                ),
            )
        return updated

    def add_activity(self, activity: Activity, *, connection=None) -> None:
        with nullcontext(connection) if connection is not None else self._connect() as connection:
            connection.execute(
                """
                INSERT INTO activities (
                    id, subject_id, kind, trigger, status,
                    intention_ids, response_statuses, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    activity.id,
                    activity.subject_id,
                    activity.kind.value,
                    activity.trigger,
                    activity.status.value,
                    _dump_ids(activity.intention_ids),
                    _dump_ids(activity.response_statuses),
                    activity.created_at.isoformat(),
                    activity.updated_at.isoformat(),
                ),
            )

    def get_activity(self, activity_id: str) -> Activity:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
        if row is None:
            raise KeyError(activity_id)
        return _activity(row)

    def update_activity(
        self,
        activity_id: str,
        *,
        status: ActivityStatus | None = None,
        intention_ids: tuple[str, ...] | None = None,
        response_statuses: tuple[str, ...] | None = None,
        reason: str = "",
    ) -> Activity:
        current = self.get_activity(activity_id)
        updated = replace(
            current,
            status=status or current.status,
            intention_ids=(
                intention_ids if intention_ids is not None else current.intention_ids
            ),
            response_statuses=(
                response_statuses
                if response_statuses is not None
                else current.response_statuses
            ),
            updated_at=utc_now(),
        )
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE activities
                SET status = ?, intention_ids = ?, response_statuses = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    updated.status.value,
                    _dump_ids(updated.intention_ids),
                    _dump_ids(updated.response_statuses),
                    updated.updated_at.isoformat(),
                    activity_id,
                ),
            )
        if updated.status != current.status:
            transition = StateTransition(
                subject_id=updated.subject_id,
                target_type="activity",
                target_id=activity_id,
                from_state=current.status.value,
                to_state=updated.status.value,
                reason=reason,
            )
            self.add_transition(transition)
        return updated

    def list_activities(
        self, subject_id: str, status: ActivityStatus | None = None
    ) -> Sequence[Activity]:
        query = "SELECT * FROM activities WHERE subject_id = ?"
        arguments: list[object] = [subject_id]
        if status:
            query += " AND status = ?"
            arguments.append(status.value)
        query += " ORDER BY created_at"
        with self._connect() as connection:
            rows = connection.execute(query, arguments).fetchall()
        return tuple(_activity(row) for row in rows)

    def add_cognitive_content(self, content: CognitiveContent, *, connection=None) -> None:
        with nullcontext(connection) if connection is not None else self._connect() as connection:
            connection.execute(
                """
                INSERT INTO cognitive_contents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    content.id,
                    content.subject_id,
                    content.activity_id,
                    content.kind.value,
                    content.content,
                    content.epistemic_status.value,
                    content.evidence_kind.value,
                    _dump_ids(content.source_ids),
                    content.model,
                    content.created_at.isoformat(),
                ),
            )

    def get_cognitive_content(self, content_id: str) -> CognitiveContent:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM cognitive_contents WHERE id = ?", (content_id,)
            ).fetchone()
        if row is None:
            raise KeyError(content_id)
        return _cognitive(row)

    def update_epistemic_status(
        self, content_id: str, status: EpistemicStatus
    ) -> CognitiveContent:
        current = self.get_cognitive_content(content_id)
        updated = replace(current, epistemic_status=status)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE cognitive_contents
                SET epistemic_status = ?
                WHERE id = ?
                """,
                (status.value, content_id),
            )
        return updated

    def list_cognitive_contents(self, activity_id: str) -> Sequence[CognitiveContent]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM cognitive_contents
                WHERE activity_id = ?
                ORDER BY created_at
                """,
                (activity_id,),
            ).fetchall()
        return tuple(_cognitive(row) for row in rows)

    def add_transition(self, transition: StateTransition, *, connection=None) -> None:
        with nullcontext(connection) if connection is not None else self._connect() as connection:
            connection.execute(
                "INSERT INTO transitions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    transition.id,
                    transition.subject_id,
                    transition.target_type,
                    transition.target_id,
                    transition.from_state,
                    transition.to_state,
                    transition.reason,
                    _dump_ids(transition.source_ids),
                    transition.created_at.isoformat(),
                ),
            )

    def list_transitions(self, target_id: str) -> Sequence[StateTransition]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM transitions
                WHERE target_id = ?
                ORDER BY created_at
                """,
                (target_id,),
            ).fetchall()
        return tuple(_transition(row) for row in rows)

    def add_history(self, record: HistoryRecord, *, connection=None) -> None:
        """Queued in order; list_history sees every record added before it."""
        from jshi.core.evidence import SPLIT_EVENTS, compact_input, origin, split_record
        if self._space:
            self._space.assert_writable(self.path)
        source = origin(self.path)
        content = (split_record(self.path.parent, record)
                   if record.event_type in SPLIT_EVENTS else compact_input(record.content))
        values = (
            record.id,
            record.subject_id,
            record.kind.value,
            record.event_type,
            json.dumps(content, ensure_ascii=False),
            _dump_ids(record.source_ids),
            record.created_at.isoformat(),
            source.get("space_id"), source.get("run_id"), source.get("run_purpose"),
        )
        if connection is None:
            self._history.put(values)
        else:
            connection.execute(_HISTORY_INSERT, values)

    def commit_memory_facts(self, records: list[HistoryRecord]) -> list[str]:
        """One receipt per subject and segment within this memory store, including legacy rows."""
        self.flush_history()
        receipts = []
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for record in records:
                segment = record.content.get("segment_id")
                existing = None
                if segment:
                    existing = db.execute(
                        """SELECT id FROM histories WHERE subject_id=?
                           AND event_type IN ('memory_external', 'memory_internal', 'memory_dream')
                           AND json_valid(content) AND json_extract(content, '$.segment_id')=?
                           ORDER BY sequence LIMIT 1""",
                        (record.subject_id, segment),
                    ).fetchone()
                if existing is not None:
                    receipts.append(existing["id"])
                    continue
                self.add_history(record, connection=db)
                receipts.append(record.id)
        return receipts

    def commit_internal_result(self, activity, cognition, histories, transition):
        """Publish one finished internal activity atomically; the stable activity id is its receipt."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT subject_id FROM activities WHERE id=?", (activity.id,)).fetchone()
            if existing is not None:
                if existing["subject_id"] != activity.subject_id:
                    raise ValueError("internal activity receipt belongs to another subject")
                return
            self.add_activity(activity, connection=db)
            self.add_cognitive_content(cognition, connection=db)
            self.add_transition(transition, connection=db)
            for record in histories:
                self.add_history(record, connection=db)

    def list_history(
        self, subject_id: str, kind: HistoryKind | None = None, limit: int = 100
    ) -> Sequence[HistoryRecord]:
        self._history.flush()
        query = "SELECT * FROM histories WHERE subject_id = ?"
        arguments: list[object] = [subject_id]
        if kind:
            query += " AND kind = ?"
            arguments.append(kind.value)
        query += " ORDER BY sequence DESC LIMIT ?"
        arguments.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, arguments).fetchall()
        return tuple(reversed([_history(row) for row in rows]))

    def input_sources(self, subject_id, person, fact_ids):
        """Original statements linked to an input fact, scoped to its confirmed speaker."""
        if not fact_ids:
            return {}
        self.flush_history()
        with closing(self._connect()) as db:
            rows = db.execute("""select id, json_extract(content,'$.envelope') as envelope from histories
                where subject_id=? and id in (select value from json_each(?)) and event_type='external_input'""",
                (subject_id,json.dumps(list(fact_ids))))
            result = {}
            for row in rows:
                envelope = json.loads(row['envelope'] or '{}')
                ids = [u['input_id'] for u in envelope.get('current_utterances', ()) if u.get('input_id')
                       and not u.get('overlap') and u.get('speaker', {}).get('object_id') == person
                       and u['speaker'].get('status') in ('recognized','confirmed')]
                if ids:
                    result[row['id']] = ids
            return result

    def completed_reflection_sources(self, subject_id: str) -> tuple[str, ...]:
        """Recover exact segment and transition anchors from completed pre-upgrade reviews."""
        self.flush_history()
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT json_extract(content,'$.entry_ref'),json_extract(content,'$.entry_at'),"
                "json_extract(content,'$.trigger') FROM histories WHERE subject_id=? "
                "AND event_type='introspection_done' AND json_extract(content,'$.request_id') IS NULL",
                (subject_id,),
            )
            keys = []
            transitions = {}
            for ref, stamp, trigger in rows:
                if trigger == 'idle' and ref and ref.startswith('segment:'):
                    keys.append(ref)
                if trigger == 'epistemic_revised' and ref and ref.startswith('cognition:') and stamp:
                    transitions[(ref.removeprefix('cognition:'), stamp)] = []
            if transitions:
                changes = connection.execute(
                    "SELECT id,created_at,json_extract(content,'$.cognitive_content_id') FROM histories "
                    "WHERE subject_id=? AND event_type='epistemic_transition'", (subject_id,))
                for ident, stamp, cognition in changes:
                    if (cognition, stamp) in transitions:
                        transitions[(cognition, stamp)].append(ident)
                keys.extend('transition:' + ids[0] for ids in transitions.values() if len(ids) == 1)
        return tuple(keys)


_HISTORY_INSERT = """
    INSERT INTO histories
    (id, subject_id, kind, event_type, content, source_ids, created_at, space_id, run_id, run_purpose)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class _HistoryWriter:
    """One bounded ordered queue per file. Required facts wait instead of dropping."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.queue: queue.Queue = queue.Queue(maxsize=1024)
        self._gate = threading.Lock()
        self._closed = False
        self._failed = False
        self._running = False
        self.thread: threading.Thread | None = None

    def put(self, row: tuple) -> None:
        with self._gate:
            if self._closed:
                raise RuntimeError("历史写入队列已关闭")
            # Start before enqueueing so a failed start cannot strand a queue item.
            if not self._running:
                self.thread = threading.Thread(target=self._run, name="jshi-history-writer", daemon=True)
                self.thread.start()
                self._running = True
            self.queue.put(row)

    def close(self):
        with self._gate:
            if self._closed:
                return
            self._closed = True
            if self._running:
                self.queue.put(None)
        if self.thread:
            self.thread.join()
        self.flush()

    def flush(self) -> None:
        if threading.current_thread() is not self.thread:
            self.queue.join()
            if self._failed:
                raise RuntimeError("必要历史写入失败，请核对本次运行的日志")

    def _run(self) -> None:
        while True:
            try:
                rows = [self.queue.get(timeout=1.0)]
            except queue.Empty:
                if self._gate.acquire(blocking=False):
                    try:
                        if self.queue.empty():
                            self._running = False
                            return
                    finally:
                        self._gate.release()
                continue
            while len(rows) < 256:
                try:
                    rows.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            try:
                closing_queue = rows[-1] is None
                batch = rows[:-1] if closing_queue else rows
                if batch:
                    self._write(batch)
                if closing_queue:
                    return
            except Exception:
                self._failed = True
                logger.exception("history batch failed")
                if rows[-1] is None:
                    return
            finally:
                for _ in rows:
                    self.queue.task_done()

    def _write(self, rows: list[tuple]) -> None:
        try:
            with closing(sqlite3.connect(self.path, timeout=30)) as connection, connection:
                connection.executemany(_HISTORY_INSERT, rows)
            return
        except sqlite3.Error:
            pass
        # One bad row must not drop the rest of the batch.
        for row in rows:
            try:
                with closing(sqlite3.connect(self.path, timeout=30)) as connection, connection:
                    connection.execute(_HISTORY_INSERT, row)
            except sqlite3.Error:
                self._failed = True
                logger.exception("history write failed: %s %s", row[3], row[0])


_HISTORY_WRITERS: weakref.WeakValueDictionary[str, _HistoryWriter] = weakref.WeakValueDictionary()
_HISTORY_WRITERS_LOCK = threading.Lock()


def _history_writer(path: Path, space=None) -> _HistoryWriter:
    key = str(Path(path).resolve())
    with _HISTORY_WRITERS_LOCK:
        writer = _HISTORY_WRITERS.get(key)
        if writer is None:
            writer = _HISTORY_WRITERS[key] = _HistoryWriter(Path(key))
        if space:
            def release():
                with _HISTORY_WRITERS_LOCK:
                    if _HISTORY_WRITERS.get(key) is writer:
                        del _HISTORY_WRITERS[key]
                        writer.close()
            space.on_close(release)
        return writer


@atexit.register
def _flush_history_writers() -> None:
    for writer in list(_HISTORY_WRITERS.values()):
        writer.close()


def _dump_ids(values: tuple[str, ...]) -> str:
    return json.dumps(values, ensure_ascii=False)


def _load_ids(value: str) -> tuple[str, ...]:
    return tuple(json.loads(value))


def _personal(row: sqlite3.Row) -> PersonalItem:
    keys = set(row.keys())
    return PersonalItem(
        id=row["id"],
        subject_id=row["subject_id"],
        kind=PersonalKind(row["kind"]),
        content=row["content"],
        source_ids=_load_ids(row["source_ids"]),
        status=PersonalStatus(row["status"]),
        metadata=json.loads(row["metadata"]),
        level=row["level"] if "level" in keys else "中",
        entry_type=row["entry_type"] if "entry_type" in keys else "",
        revision=row["revision"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _activity(row: sqlite3.Row) -> Activity:
    raw_status = row["status"]
    if raw_status == "waiting":
        raw_status = "completed"
    return Activity(
        id=row["id"],
        subject_id=row["subject_id"],
        kind=ActivityKind(row["kind"]),
        trigger=row["trigger"],
        status=ActivityStatus(raw_status),
        intention_ids=_load_ids(row["intention_ids"]),
        response_statuses=_load_ids(row["response_statuses"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _cognitive(row: sqlite3.Row) -> CognitiveContent:
    return CognitiveContent(
        id=row["id"],
        subject_id=row["subject_id"],
        activity_id=row["activity_id"],
        kind=CognitiveKind(row["kind"]),
        content=row["content"],
        epistemic_status=EpistemicStatus(row["epistemic_status"]),
        evidence_kind=EvidenceKind(row["evidence_kind"]),
        source_ids=_load_ids(row["source_ids"]),
        model=row["model"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def _transition(row: sqlite3.Row) -> StateTransition:
    return StateTransition(
        id=row["id"],
        subject_id=row["subject_id"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        from_state=row["from_state"],
        to_state=row["to_state"],
        reason=row["reason"],
        source_ids=_load_ids(row["source_ids"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def _history(row: sqlite3.Row) -> HistoryRecord:
    return HistoryRecord(
        id=row["id"],
        subject_id=row["subject_id"],
        kind=HistoryKind(row["kind"]),
        event_type=row["event_type"],
        content=json.loads(row["content"]),
        source_ids=_load_ids(row["source_ids"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )
