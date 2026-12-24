"""Pending memory queue for fast-thinking direct replies.

Tracks every fast-thinking Q&A with an explicit status machine
(``pending`` -> ``ingested`` | ``skipped``) so:
1. The next slow-thinking turn receives what fast thinking already answered.
2. Memory ingestion absorbs pending exchanges once (no loss, no duplication).
3. Sessions that end without triggering slow thinking can flush substantive
   exchanges on idle without waking the slow-thinking LLM.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from time import time


STATUS_PENDING = "pending"
STATUS_INGESTED = "ingested"
STATUS_SKIPPED = "skipped"


@dataclass(frozen=True)
class FastMemoryItem:
    input_id: str
    subject_id: str
    session_id: str
    reply_id: str
    speaker_object_id: str
    speaker_label: str
    user_text: str
    reply_text: str
    played_text: str
    occurred_at: float
    memory_status: str

    @property
    def effective_reply(self) -> str:
        return (self.played_text or self.reply_text or "").strip()


class FastMemoryQueue:
    """SQLite-backed state machine for fast-thinking replies awaiting memory ingest."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(
                """
                create table if not exists fast_memory_queue (
                    input_id text primary key,
                    subject_id text not null,
                    session_id text not null,
                    reply_id text not null default '',
                    speaker_object_id text not null default '',
                    speaker_label text not null default '',
                    user_text text not null default '',
                    reply_text text not null default '',
                    played_text text not null default '',
                    occurred_at real not null,
                    memory_status text not null default 'pending',
                    updated_at real not null
                );
                create index if not exists idx_fast_memory_pending
                    on fast_memory_queue(subject_id, memory_status, occurred_at);
                create index if not exists idx_fast_memory_reply
                    on fast_memory_queue(subject_id, reply_id);
                """
            )

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma busy_timeout=15000")
        return closing(conn)

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> FastMemoryItem:
        return FastMemoryItem(
            input_id=row["input_id"],
            subject_id=row["subject_id"],
            session_id=row["session_id"],
            reply_id=row["reply_id"],
            speaker_object_id=row["speaker_object_id"],
            speaker_label=row["speaker_label"],
            user_text=row["user_text"],
            reply_text=row["reply_text"],
            played_text=row["played_text"],
            occurred_at=float(row["occurred_at"]),
            memory_status=row["memory_status"],
        )

    def record_fast_reply(
        self,
        *,
        subject_id: str,
        session_id: str,
        input_id: str,
        reply_id: str = "",
        speaker_object_id: str = "",
        speaker_label: str = "",
        user_text: str = "",
        reply_text: str = "",
        occurred_at: float | None = None,
    ) -> FastMemoryItem:
        if not subject_id or not input_id:
            raise ValueError("subject_id and input_id are required")
        now = time()
        at = float(occurred_at) if occurred_at is not None else now
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                insert into fast_memory_queue (
                    input_id, subject_id, session_id, reply_id,
                    speaker_object_id, speaker_label, user_text, reply_text,
                    played_text, occurred_at, memory_status, updated_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, '', ?, 'pending', ?)
                on conflict(input_id) do update set
                    reply_id = case when excluded.reply_id != '' then excluded.reply_id else fast_memory_queue.reply_id end,
                    reply_text = case when excluded.reply_text != '' then excluded.reply_text else fast_memory_queue.reply_text end,
                    updated_at = excluded.updated_at
                """,
                (
                    input_id,
                    subject_id,
                    session_id or "",
                    reply_id or "",
                    speaker_object_id or "",
                    speaker_label or "",
                    (user_text or "").strip(),
                    (reply_text or "").strip(),
                    at,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "select * from fast_memory_queue where input_id = ?", (input_id,)
            ).fetchone()
            return self._row_to_item(row)

    def confirm_played(self, subject_id: str, reply_id: str, played_text: str) -> int:
        if not subject_id or not reply_id:
            return 0
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                update fast_memory_queue
                set played_text = ?, updated_at = ?
                where subject_id = ? and reply_id = ?
                """,
                ((played_text or "").strip(), time(), subject_id, reply_id),
            )
            conn.commit()
            return cur.rowcount

    def pending(
        self,
        subject_id: str,
        *,
        session_id: str | None = None,
        older_than_seconds: float | None = None,
        now: float | None = None,
    ) -> list[FastMemoryItem]:
        clauses = ["subject_id = ?", "memory_status = 'pending'"]
        params: list[object] = [subject_id]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if older_than_seconds is not None:
            cutoff = (time() if now is None else float(now)) - float(older_than_seconds)
            clauses.append("occurred_at <= ?")
            params.append(cutoff)
        sql = (
            "select * from fast_memory_queue where "
            + " and ".join(clauses)
            + " order by occurred_at asc, rowid asc"
        )
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_item(r) for r in rows]

    @staticmethod
    def render_for_slow_thinking(items: list[FastMemoryItem], subject_name: str = "匠石") -> str:
        """Render pending fast-thinking exchanges cleanly for slow-thinking context."""
        if not items:
            return ""
        lines = ["【刚才快思考已作答的对话（尚未落入长期记忆，供本轮接续参考）】"]
        for item in items:
            if item.user_text:
                who = item.speaker_label or "对方"
                text = item.user_text
                if not (text.startswith(f"{who}：") or text.startswith(f"{who}:")):
                    text = f"{who}：{text}"
                lines.append(text)
            if item.effective_reply:
                lines.append(f"{subject_name}：{item.effective_reply}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def mark_status(self, input_ids: list[str] | tuple[str, ...], status: str) -> int:
        if status not in (STATUS_PENDING, STATUS_INGESTED, STATUS_SKIPPED):
            raise ValueError(f"invalid status: {status}")
        ids = [i for i in dict.fromkeys(input_ids) if i]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"update fast_memory_queue set memory_status = ?, updated_at = ? where input_id in ({placeholders})",
                (status, time(), *ids),
            )
            conn.commit()
            return cur.rowcount

    def ingest_pending_to_ledger(
        self,
        subject_id: str,
        ledger,
        *,
        session_id: str | None = None,
        older_than_seconds: float | None = None,
        now: float | None = None,
        filter_trivial: bool = False,
    ) -> dict[str, list[str]]:
        """Atomically absorb pending fast replies into the unified activity_ledger."""
        from .filter import is_trivial_exchange

        with self._lock:
            items = self.pending(
                subject_id,
                session_id=session_id,
                older_than_seconds=older_than_seconds,
                now=now,
            )
            ingested_ids: list[str] = []
            skipped_ids: list[str] = []
            for item in items:
                reply = item.effective_reply
                if filter_trivial and is_trivial_exchange(item.user_text, reply):
                    skipped_ids.append(item.input_id)
                    continue
                objects = (
                    {item.speaker_label: item.speaker_object_id}
                    if item.speaker_label and item.speaker_object_id
                    else {}
                )
                mentioned = (item.speaker_object_id,) if item.speaker_object_id else ()
                if item.user_text:
                    ledger.append_external(
                        subject_id,
                        actor_object_id=item.speaker_object_id or None,
                        text_raw=item.user_text,
                        objects=objects,
                        source_ids=(f"fast:{item.input_id}",),
                        mentioned_object_ids=mentioned,
                    )
                if reply:
                    ledger.append_subject_reply(
                        subject_id,
                        text_raw=reply,
                        objects=objects,
                        mentioned_object_ids=mentioned,
                        source_ids=(f"fast-reply:{item.reply_id or item.input_id}",),
                    )
                ingested_ids.append(item.input_id)
            if ingested_ids:
                self.mark_status(ingested_ids, STATUS_INGESTED)
            if skipped_ids:
                self.mark_status(skipped_ids, STATUS_SKIPPED)
            return {"ingested": ingested_ids, "skipped": skipped_ids}
