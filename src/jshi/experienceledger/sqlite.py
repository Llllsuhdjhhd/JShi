from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from contextlib import closing
from itertools import islice

from jshi.core.params import active_zone_chars
from jshi.experienceledger.inprocess import InProcessExperienceLedger, _SubjectLedgerState
from jshi.experienceledger.port import (
    ActorKind,
    ConsumerKind,
    ContextViewState,
    ExperienceSegment,
    MemoryIngestLedgerEntry,
    OutputKind,
    SegmentStatus,
    empty_context_view,
)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw)


def _segment_to_dict(segment: ExperienceSegment) -> dict[str, Any]:
    return {
        "segment_id": segment.segment_id,
        "sequence": segment.sequence,
        "subject_id": segment.subject_id,
        "actor_kind": segment.actor_kind.value,
        "output_kind": segment.output_kind.value,
        "actor_object_id": segment.actor_object_id,
        "mentioned_object_ids": list(segment.mentioned_object_ids),
        "text_raw": segment.text_raw,
        "state_delta": dict(segment.state_delta) if segment.state_delta else None,
        "objects": dict(segment.objects) if segment.objects else None,
        "response_plan": dict(segment.response_plan) if segment.response_plan else None,
        "response_statuses": list(segment.response_statuses),
        "source_ids": list(segment.source_ids),
        "occurred_at": segment.occurred_at.isoformat(),
        "status": segment.status.value,
        **dict(segment.provenance),
    }


def _segment_from_dict(data: dict[str, Any]) -> ExperienceSegment:
    occurred = _parse_time(data.get("occurred_at"))
    if occurred is None:
        raise ValueError("segment missing occurred_at")
    return ExperienceSegment(
        segment_id=str(data["segment_id"]),
        sequence=int(data["sequence"]),
        subject_id=str(data["subject_id"]),
        actor_kind=ActorKind(data["actor_kind"]),
        output_kind=OutputKind(data["output_kind"]),
        actor_object_id=data.get("actor_object_id"),
        mentioned_object_ids=tuple(data.get("mentioned_object_ids") or ()),
        text_raw=data.get("text_raw"),
        state_delta=data.get("state_delta"),
        objects=data.get("objects"),
        response_plan=data.get("response_plan"),
        response_statuses=tuple(data.get("response_statuses") or ()),
        source_ids=tuple(data.get("source_ids") or ()),
        occurred_at=occurred,
        status=SegmentStatus(data.get("status") or SegmentStatus.ACCEPTED.value),
        provenance={key: data[key] for key in ("space_id", "run_id", "run_purpose", "observed_at") if key in data},
    )


def _context_to_dict(view: ContextViewState) -> dict[str, Any]:
    return {
        "version": view.version,
        "context_text": view.context_text,
        "segment_refs": list(view.segment_refs),
        "segment_texts": [list(pair) for pair in view.segment_texts],
        "recall_excerpts": [list(pair) for pair in view.recall_excerpts],
        "speaker_object_id": view.speaker_object_id,
        "focused_refs": list(view.focused_refs),
        "last_applied_sequence": view.last_applied_sequence,
        "style_pack_id": view.style_pack_id,
        "covered_event_ids": list(view.covered_event_ids),
    }


def _context_from_dict(data: dict[str, Any] | None) -> ContextViewState:
    if not data:
        return empty_context_view()
    return ContextViewState(
        version=int(data.get("version") or 0),
        context_text=str(data.get("context_text") or ""),
        segment_refs=tuple(data.get("segment_refs") or ()),
        segment_texts=tuple(
            (str(ref), str(text)) for ref, text in (data.get("segment_texts") or ())
        ),
        recall_excerpts=tuple(
            (str(ref), str(text)) for ref, text in (data.get("recall_excerpts") or ())
        ),
        speaker_object_id=data.get("speaker_object_id"),
        focused_refs=tuple(data.get("focused_refs") or ()),
        last_applied_sequence=int(data.get("last_applied_sequence") or 0),
        style_pack_id=str(data.get("style_pack_id") or ""),
        covered_event_ids=tuple(data.get("covered_event_ids") or ()),
    )


def _ingest_to_dict(entry: MemoryIngestLedgerEntry) -> dict[str, Any]:
    return {
        "ingest_id": entry.ingest_id,
        "namespace": entry.namespace, "segments": list(entry.segments),
        "batch_id": entry.batch_id,
        "status": entry.status,
        "attempts": entry.attempts,
        "memory_event_ids": list(entry.memory_event_ids),
        "stored_marks": dict(entry.stored_marks),
        "reason": entry.reason,
        "ingested_at": entry.ingested_at.isoformat() if entry.ingested_at else None,
        "archived_at": entry.archived_at.isoformat() if entry.archived_at else None,
    }


def _ingest_from_dict(data: dict[str, Any]) -> MemoryIngestLedgerEntry:
    return MemoryIngestLedgerEntry(
        ingest_id=str(data["ingest_id"]),
        namespace=data.get("namespace") or "", segments=tuple(data.get("segments") or ()),
        batch_id=str(data["batch_id"]),
        status=str(data.get("status") or "pending"),
        attempts=int(data.get("attempts") or 0),
        memory_event_ids=tuple(data.get("memory_event_ids") or ()),
        stored_marks=dict(data.get("stored_marks") or {}),
        reason=str(data.get("reason") or ""),
        ingested_at=_parse_time(data.get("ingested_at")),
        archived_at=_parse_time(data.get("archived_at")),
    )


def _meta_to_dict(state: _SubjectLedgerState) -> dict[str, Any]:
    return {
        "cursors": {kind.value: sequence for kind, sequence in state.cursors.items()},
        "memory_cursors": dict(state.memory_cursors),
        "context": _context_to_dict(state.context),
        "pending_sequences": list(state.pending_sequences),
    }


def _state_from_rows(
    data: dict[str, Any],
    segments: list[dict[str, Any]],
    ingest_entries: list[dict[str, Any]],
) -> _SubjectLedgerState:
    cursors = {
        ConsumerKind.ACTIVE_ZONE: 0,
        ConsumerKind.MEMORY: 0,
        ConsumerKind.AUDIT: 0,
    }
    for raw_kind, sequence in (data.get("cursors") or {}).items():
        cursors[ConsumerKind(raw_kind)] = int(sequence)
    return _SubjectLedgerState(
        segments=[_segment_from_dict(item) for item in segments],
        cursors=cursors,
        memory_cursors={str(k):int(v) for k,v in data.get('memory_cursors',{}).items()},
        ingest_entries=[_ingest_from_dict(item) for item in ingest_entries],
        context=_context_from_dict(data.get("context")),
        pending_sequences=[int(item) for item in data.get("pending_sequences") or ()],
    )


def unsettled_ingests(db):
    """A failed attempt is resolved only by a later, verifiable handover of every segment."""
    unresolved = 0
    for subject, position, raw in db.execute("""SELECT subject_id,position,payload FROM experience_ingest
            WHERE json_extract(payload,'$.status') IS NOT 'ingested'"""):
        failed = json.loads(raw)
        namespace = failed.get('namespace')
        missing = set(failed.get('segments') or ())
        if failed.get('status') != 'failed' or not missing or not namespace:
            unresolved += 1
            continue
        state = db.execute('SELECT payload FROM experience_ledger WHERE subject_id=?', (subject,)).fetchone()
        cursor = (json.loads(state[0]).get('memory_cursors') or {}).get(namespace) if state else None
        if type(cursor) is not int or db.execute("""SELECT count(*) FROM experience_segments
                WHERE subject_id=? AND sequence<=? AND segment_id IN (SELECT value FROM json_each(?))""",
                (subject, cursor, json.dumps(list(missing)))).fetchone()[0] != len(missing):
            unresolved += 1
            continue
        later = db.execute("""SELECT json_extract(payload,'$.segments') FROM experience_ingest
            WHERE subject_id=? AND position>? AND json_extract(payload,'$.namespace')=?
            AND json_extract(payload,'$.status')='ingested' ORDER BY position""", (subject,position,namespace))
        for (ids,) in later:
            missing.difference_update(json.loads(ids) if ids else ())
            if not missing:
                break
        unresolved += bool(missing)
    return unresolved


class SqliteExperienceLedger(InProcessExperienceLedger):
    """与 subject.sqlite3 同库的经历账本。一段一行，写入只落改动的行；新实例读回上一份活跃区。

    experience_ledger 只存游标、现场和待处理序号；旧版整份 payload 在首次读取时迁移。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        active_window_chars: int | None = None,
        memory_namespace: str | None = None,
        memory_initial_cursors: dict | None = None,
    ) -> None:
        super().__init__(
            active_window_chars=(
                active_zone_chars()
                if active_window_chars is None
                else active_window_chars
            ),
            memory_namespace=memory_namespace,
            memory_initial_cursors=memory_initial_cursors,
        )
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from jshi.core.data_space import context_for
        self._space = context_for(self.path)
        self._hydrated: set[str] = set()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        if self._space:
            self._space.assert_writable(self.path)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            with connection:
                self._create_tables(connection)
        finally:
            connection.close()

    @staticmethod
    def _create_tables(connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS experience_ledger (
                subject_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS experience_segments (
                subject_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                segment_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (subject_id, sequence)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS experience_ingest (
                subject_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                ingest_id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                PRIMARY KEY (subject_id, position)
            )
            """
        )

        connection.execute("CREATE INDEX IF NOT EXISTS experience_ref_idx ON experience_segments(subject_id,segment_id)")
        connection.execute("""
            CREATE INDEX IF NOT EXISTS experience_day_idx ON experience_segments
            (subject_id,julianday(json_extract(payload,'$.occurred_at')))
        """)

    def _migrate_legacy_payload(self, db, subject_id):
        old = db.execute("""SELECT 1 FROM experience_ledger WHERE subject_id=? AND
            (json_type(payload,'$.segments') IS NOT NULL OR json_type(payload,'$.ingest_entries') IS NOT NULL)""",
                         (subject_id,)).fetchone()
        if old:
            self._load_rows(db, subject_id)

    def read_experience_page(
        self, subject_id: str, *, after_sequence: int = 0, limit: int = 8,
        start: datetime | None = None, end: datetime | None = None,
        newest_first: bool = False, object_id: str | None = None,
    ) -> tuple[ExperienceSegment, ...]:
        where = ["subject_id=?", "sequence>?", "coalesce(json_extract(payload,'$.status'),'accepted')!='archived'",
                 "coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0"]
        args = [subject_id, after_sequence]
        if object_id is not None:
            where.append("json_extract(payload,'$.actor_object_id')=?")
            args.append(object_id)
        # SQLite's Julian conversion rounds to milliseconds. Use the indexed
        # interval to locate rows, then compare the original instants exactly.
        for value, operator, margin in ((start, '>=', '-'), (end, '<=', '+')):
            if value is not None:
                where.append(f"julianday(json_extract(payload,'$.occurred_at')) {operator} julianday(?) {margin} 0.00000002")
                args.append(value.isoformat())
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT payload FROM experience_segments WHERE {' AND '.join(where)} ORDER BY sequence {order}"
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            records = (_segment_from_dict(json.loads(row[0])) for row in db.execute(sql, args))
            bounded = (row for row in records if (start is None or row.occurred_at >= start)
                       and (end is None or row.occurred_at < end))
            return tuple(islice(bounded, max(0, limit)))

    def experiences_by_ids(
        self, subject_id: str, segment_ids: Sequence[str],
    ) -> tuple[ExperienceSegment, ...]:
        keys = tuple(dict.fromkeys(segment_ids))
        found = {}
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            for offset in range(0, len(keys), 200):
                batch = keys[offset:offset + 200]
                marks = ','.join('?' for _ in batch)
                rows = db.execute(f"SELECT payload FROM experience_segments WHERE subject_id=? AND segment_id IN ({marks})",
                                  (subject_id, *batch))
                for row in rows:
                    segment = _segment_from_dict(json.loads(row[0]))
                    if segment.status != SegmentStatus.ARCHIVED and not (segment.state_delta or {}).get('withdrawn'):
                        found[segment.segment_id] = segment
        return tuple(found[key] for key in keys if key in found)

    def _load(self, subject_id: str) -> _SubjectLedgerState | None:
        connection = self._connect()
        try:
            with connection:
                return self._load_rows(connection, subject_id)
        finally:
            connection.close()

    def _load_rows(self, connection, subject_id: str) -> _SubjectLedgerState | None:
        row = connection.execute(
            "SELECT payload FROM experience_ledger WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload"])
        if "segments" in data or "ingest_entries" in data:
            state = _state_from_rows(
                data, data.get("segments") or [], data.get("ingest_entries") or []
            )
            # One transaction: the old payload is replaced only after every row is written.
            self._write(connection, subject_id, state,
                        segments=state.segments, ingest=state.ingest_entries)
            return state
        # Bounded working set, plus anything the exact current context still references.
        # Historical ranges stay in SQLite, including completed memory receipts.
        hot = {}
        for query, arg in (
            ("SELECT payload FROM experience_segments WHERE subject_id=? ORDER BY sequence DESC LIMIT ?", 128),
            ("SELECT payload FROM experience_segments WHERE subject_id=? AND sequence IN (SELECT value FROM json_each(?))",
             _dump(data.get('pending_sequences') or [])),
            ("SELECT payload FROM experience_segments WHERE subject_id=? AND segment_id IN (SELECT value FROM json_each(?))",
             _dump((data.get('context') or {}).get('segment_refs') or [])),
        ):
            for item in connection.execute(query, (subject_id, arg)):
                value = json.loads(item[0])
                hot[value['sequence']] = value
        return _state_from_rows(data, [hot[key] for key in sorted(hot)], [])

    def list_experiences(self, subject_id, *, after_sequence=0):
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            rows = db.execute("""SELECT payload FROM experience_segments WHERE subject_id=? AND sequence>?
                AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0 ORDER BY sequence""",
                (subject_id, after_sequence))
            return tuple(_segment_from_dict(json.loads(row[0])) for row in rows)

    def recent_experiences(self, subject_id, limit, *, with_text=False):
        """Equivalent to a suffix of list_experiences, including archived (not withdrawn) rows."""
        from .port import segment_view_text
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            rows = db.execute("""SELECT payload FROM experience_segments WHERE subject_id=?
                AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0 ORDER BY sequence DESC""",
                (subject_id,))
            records = (_segment_from_dict(json.loads(row[0])) for row in rows)
            if with_text:
                records = filter(lambda item: segment_view_text(item).strip(), records)
            return tuple(reversed(list(islice(records, limit))))

    def source_segments(self, subject_id, refs):
        """A keyed subset of list_experiences, preserving original order and archive semantics."""
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            rows = db.execute("""SELECT payload FROM experience_segments WHERE subject_id=?
                AND segment_id IN (SELECT value FROM json_each(?))
                AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0 ORDER BY sequence""",
                (subject_id, json.dumps(list(refs))))
            return tuple(_segment_from_dict(json.loads(row[0])) for row in rows)

    def material_chars(self, subject_id):
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            return db.execute("""SELECT coalesce(sum(length(json_extract(payload,'$.text_raw'))), 0)
                FROM experience_segments WHERE subject_id=?
                AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0""", (subject_id,)).fetchone()[0]

    def list_ingest_entries(self, subject_id):
        with closing(self._connect()) as db, db:
            self._migrate_legacy_payload(db, subject_id)
            return tuple(_ingest_from_dict(json.loads(row[0])) for row in db.execute(
                'SELECT payload FROM experience_ingest WHERE subject_id=? ORDER BY position', (subject_id,)))

    def _ledger_entry(self, ingest_id):
        try:
            return super()._ledger_entry(ingest_id)
        except KeyError:
            with closing(self._connect()) as db:
                row = db.execute("SELECT subject_id,payload FROM experience_ingest WHERE ingest_id=?",
                                 (ingest_id,)).fetchone()
            if not row:
                raise
            entry = _ingest_from_dict(json.loads(row[1]))
            self._state(row[0]).ingest_entries.append(entry)
            return entry

    def archive_before(self, subject_id, sequence):
        # Archiving is distinct from withdrawing: the memory consumer can still need old rows.
        state = self._state(subject_id)
        with closing(self._connect()) as db, db:
            count = db.execute("""UPDATE experience_segments SET payload=json_set(payload,'$.status','archived')
                WHERE subject_id=? AND sequence<? AND json_extract(payload,'$.status') IS NOT 'archived'""",
                (subject_id, sequence)).rowcount
        state.segments[:] = [replace(s, status=SegmentStatus.ARCHIVED) if s.sequence < sequence else s
                             for s in state.segments]
        return count

    def active_window(self, subject_id, *, limit_chars=None):
        start = self.consumer_cursor(subject_id, ConsumerKind.ACTIVE_ZONE)
        cap = limit_chars if limit_chars is not None else self.active_window_chars
        result, used = [], 0
        with closing(self._connect()) as db:
            for row in db.execute("""SELECT payload FROM experience_segments WHERE subject_id=? AND sequence>?
                AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0 ORDER BY sequence""",
                (subject_id, start)):
                segment = _segment_from_dict(json.loads(row[0]))
                used += len(segment.text_raw or '')
                if result and used > cap:
                    break
                result.append(segment)
        return tuple(result)

    @staticmethod
    def _write(connection, subject_id, state, *, segments, ingest) -> None:
        connection.executemany(
            """
            INSERT INTO experience_segments(subject_id, sequence, segment_id, payload)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(subject_id, sequence) DO UPDATE SET
                segment_id = excluded.segment_id, payload = excluded.payload
            """,
            [
                (subject_id, segment.sequence, segment.segment_id, _dump(_segment_to_dict(segment)))
                for segment in segments
            ],
        )
        connection.executemany(
            """
            INSERT INTO experience_ingest(subject_id, position, ingest_id, payload)
            VALUES (?, (SELECT coalesce(max(position)+1,0) FROM experience_ingest WHERE subject_id=?), ?, ?)
            ON CONFLICT(ingest_id) DO UPDATE SET payload = excluded.payload
            """,
            [
                (subject_id, subject_id, entry.ingest_id, _dump(_ingest_to_dict(entry)))
                for entry in ingest
            ],
        )
        connection.execute(
            """
            INSERT INTO experience_ledger(subject_id, payload)
            VALUES (?, ?)
            ON CONFLICT(subject_id) DO UPDATE SET payload = excluded.payload
            """,
            (subject_id, _dump(_meta_to_dict(state))),
        )

    def _state(self, subject_id: str) -> _SubjectLedgerState:
        if subject_id not in self._hydrated:
            loaded = self._load(subject_id)
            if loaded is not None:
                self._states[subject_id] = loaded
            self._hydrated.add(subject_id)
        return super()._state(subject_id)

    def _after_write(self, subject_id: str) -> None:
        state = self._states[subject_id]
        segments = [s for s in state.segments if s.sequence in state.dirty_segments] \
            if state.dirty_segments else []
        ingest = [entry for entry in state.ingest_entries if entry.ingest_id in state.dirty_ingest] \
            if state.dirty_ingest else []
        connection = self._connect()
        try:
            with connection:
                self._write(connection, subject_id, state, segments=segments, ingest=ingest)
        finally:
            connection.close()
        state.dirty_segments.clear()
        state.dirty_ingest.clear()
        if len(state.segments) > 128:
            pending = set(state.pending_sequences)
            refs = set(state.context.segment_refs)
            state.segments[:-128] = [s for s in state.segments[:-128]
                                     if s.sequence in pending or s.segment_id in refs]
        del state.ingest_entries[:-128]
