"""现场打分存储：一行一轮，不进 MemoryBackendPort。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from functools import wraps
from threading import RLock

from jshi.core.data_space import context_for
from jshi.core.evidence import origin
from jshi.models import MemoryRatings

from .port import utc_now


def synchronized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse_dt(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@dataclass
class RatingRow:
    subject_id: str
    activity_id: str
    coverage: str = ""
    gap_query: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=utc_now)
    gap_consumed: bool = False
    analyzed: bool = False
    source: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "activity_id": self.activity_id,
            "coverage": self.coverage,
            "gap_query": self.gap_query,
            "items": list(self.items),
            "created_at": _iso(self.created_at),
            "gap_consumed": self.gap_consumed,
            "analyzed": self.analyzed,
            **({"source": self.source} if self.source else {}),
        }


def _items_from_ratings(ratings: MemoryRatings) -> list[dict[str, Any]]:
    return [
        {
            "ref": item.ref,
            "relevance": item.relevance,
            "helps_understanding": item.helps_understanding,
            "used_in_reply": item.used_in_reply,
            "misleading": item.misleading,
            "redundant": item.redundant,
            "object_fit": item.object_fit,
        }
        for item in ratings.items
    ]


def row_from_ratings(
    subject_id: str,
    activity_id: str,
    ratings: MemoryRatings,
    *,
    created_at: datetime | None = None,
) -> RatingRow:
    return RatingRow(
        subject_id=subject_id,
        activity_id=activity_id,
        coverage=ratings.coverage,
        gap_query=(ratings.gap_query or "").strip(),
        items=_items_from_ratings(ratings),
        created_at=created_at or utc_now(),
    )


def _decode(payload):
    return RatingRow(
        subject_id=str(payload.get("subject_id") or ""),
        activity_id=str(payload.get("activity_id") or ""),
        coverage=str(payload.get("coverage") or ""),
        gap_query=str(payload.get("gap_query") or ""),
        items=list(payload.get("items") or []),
        created_at=_parse_dt(str(payload.get("created_at") or "")),
        gap_consumed=bool(payload.get("gap_consumed", False)),
        analyzed=bool(payload.get("analyzed", False)),
        source=payload["source"] if isinstance(payload.get("source"), dict) else {},
    )


def _key(row):
    return row.subject_id, row.activity_id


def _pending(row):
    return bool(row.gap_query.strip()) and not row.gap_consumed


def _atomic_rows(path, rows):
    """The previous complete JSONL remains readable until the replacement is durable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            for row in rows:
                handle.write(json.dumps(row.to_json(), ensure_ascii=False, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        if hasattr(os, 'O_DIRECTORY'):
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class JsonlRatingStore:
    """保留全部待分析、待消费及近期评分。已结清的老评分按主体与活动唯一归档。"""

    def __init__(self, path: Path | str | None = None, *, recent: int = 512) -> None:
        self._lock = RLock()
        self._path = Path(path) if path is not None else None
        self._space = context_for(self._path) if self._path is not None else None
        self._archive = self._path.with_suffix(".archive.sqlite3") if self._path is not None else None
        self._recent = max(0, recent)
        self._rows: dict[tuple[str, str], RatingRow] = {}
        if self._path is not None and self._path.exists():
            # Opening an old file must never migrate or modify it.
            with self._path.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        row = _decode(json.loads(line))
                        self._rows[_key(row)] = row

    def _check(self, path):
        if self._space is not None:
            self._space.assert_writable(path)
        if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
            raise ValueError("拒绝共享的评分文件")

    def _archived(self, subject_id=None, *, activity_id=None, window=None):
        if self._archive is None or not self._archive.exists():
            return
        self._check(self._archive)
        query = "SELECT payload FROM ratings WHERE 1"
        args = []
        if subject_id is not None:
            query += " AND subject_id=?"
            args.append(subject_id)
        if activity_id is not None:
            query += " AND activity_id=?"
            args.append(activity_id)
        if window is not None:
            query += " AND created_at BETWEEN ? AND ?"
            args.extend([window.start.timestamp(), window.end.timestamp()])
        with closing(sqlite3.connect(self._archive.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for payload, in db.execute(query, args):
                yield _decode(json.loads(payload))

    def _save(self, updated):
        # Publish the complete business update first. On a crash at any later point
        # the hot copy shadows an older archive row with the same key.
        if self._path is None:
            self._rows = updated
            return
        self._check(self._path)
        _atomic_rows(self._path, updated.values())
        self._rows = updated
        settled = [row for row in updated.values() if row.analyzed and not _pending(row)]
        if len(settled) <= self._recent:
            return
        # Compact in batches to amortize the second rewrite. Never evict pending work.
        settled.sort(key=lambda r: r.created_at)
        remove = settled[:len(settled) - (self._recent * 3 // 4)]
        self._check(self._archive)
        with closing(sqlite3.connect(self._archive)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS ratings (
                subject_id TEXT, activity_id TEXT, created_at REAL, payload TEXT NOT NULL,
                PRIMARY KEY(subject_id,activity_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS ratings_window ON ratings(subject_id, created_at)")
            db.executemany("""INSERT INTO ratings VALUES (?,?,?,?)
                ON CONFLICT(subject_id,activity_id) DO UPDATE SET
                    created_at=excluded.created_at, payload=excluded.payload""",
                ((*_key(row), row.created_at.timestamp(), json.dumps(row.to_json(), ensure_ascii=False))
                 for row in remove))
        compact = updated.copy()
        for row in remove:
            del compact[_key(row)]
        self._check(self._path)
        _atomic_rows(self._path, compact.values())
        self._rows = compact

    @synchronized
    def append(self, row: RatingRow) -> RatingRow:
        existing = self._rows.get(_key(row))
        if existing is None:
            existing = next(self._archived(row.subject_id, activity_id=row.activity_id), None)
        if existing is not None:
            row = replace(row, created_at=existing.created_at, analyzed=existing.analyzed,
                          gap_consumed=existing.gap_consumed if row.gap_query == existing.gap_query else False)
        if self._path is not None:
            row = replace(row, source=origin(self._path) or row.source)
        self._save({**self._rows, _key(row): row})
        return row

    @synchronized
    def list(self, subject_id: str | None = None, *, window=None) -> tuple[RatingRow, ...]:
        # Keep historical counter windows equivalent after compaction. Warm rows win.
        archived = [r for r in self._archived(subject_id, window=window) if _key(r) not in self._rows]
        current = [r for r in self._rows.values() if (subject_id is None or r.subject_id == subject_id)
                   and (window is None or window.start <= r.created_at <= window.end)]
        return tuple(sorted(archived + current, key=lambda r: r.created_at)) if archived else tuple(current)

    @synchronized
    def unanalyzed(self, subject_id: str) -> list[RatingRow]:
        return [r for r in self._rows.values() if r.subject_id == subject_id and not r.analyzed]

    @synchronized
    def pending_gap(self, subject_id: str) -> RatingRow | None:
        pending = (r for r in self._rows.values() if r.subject_id == subject_id and _pending(r))
        return max(pending, key=lambda r: r.created_at, default=None)

    @synchronized
    def consume_gap(self, subject_id: str) -> None:
        row = self.pending_gap(subject_id)
        if row is not None:
            self._save({**self._rows, _key(row): replace(row, gap_consumed=True)})

    @synchronized
    def mark_analyzed(self, rows: list[RatingRow]) -> None:
        updated = self._rows.copy()
        for row in rows:
            current = updated.get(_key(row))
            if current is not None and current.created_at == row.created_at:
                updated[_key(row)] = replace(current, analyzed=True)
        self._save(updated)
