"""Pending memory queue for fast-thinking direct replies.

Separates three orthogonal concerns for every fast-thinking Q&A:
1. Playback truth (`playback_state`, `played_text`, `playback_version`):
   never treats unconfirmed (`pending`) or confirmed-zero (`aborted_empty`)
   replies as already spoken.
2. Reliable ledger ingestion (`memory_status`, `user_ingested`,
   `ingested_played_text`): idempotently appends user speech and confirmed
   played deltas to `activity_ledger` without duplicating on partial failure
   or dropping later played segments.
3. Slow-thinking handoff (`handoff_status`, guarded by `playback_version`):
   tracks whether the latest version of an exchange was consumed by a valid
   slow-thinking turn, without losing context on cancelled turns or missing
   playback updates that arrive mid-turn.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
from time import time
from typing import Sequence


STATUS_PENDING = "pending"
STATUS_INGESTED = "ingested"
STATUS_SKIPPED = "skipped"

HANDOFF_PENDING = "pending"
HANDOFF_DONE = "handed_off"

PLAYBACK_PENDING = "pending"
PLAYBACK_PLAYING = "playing"
PLAYBACK_COMPLETED = "completed"
PLAYBACK_PARTIAL = "partial"
PLAYBACK_ABORTED_EMPTY = "aborted_empty"
PLAYBACK_LEGACY = "legacy"

VALID_PLAYBACK_STATES = frozenset(
    {
        PLAYBACK_PENDING,
        PLAYBACK_PLAYING,
        PLAYBACK_COMPLETED,
        PLAYBACK_PARTIAL,
        PLAYBACK_ABORTED_EMPTY,
        PLAYBACK_LEGACY,
    }
)
SETTLED_PLAYBACK_STATES = frozenset(
    {
        PLAYBACK_COMPLETED,
        PLAYBACK_PARTIAL,
        PLAYBACK_ABORTED_EMPTY,
        PLAYBACK_LEGACY,
    }
)
_PLAYBACK_RANK = {
    PLAYBACK_PENDING: 0,
    PLAYBACK_PLAYING: 1,
    PLAYBACK_ABORTED_EMPTY: 2,
    PLAYBACK_PARTIAL: 3,
    PLAYBACK_COMPLETED: 4,
    PLAYBACK_LEGACY: 2,
}
_RECEIPT_TTL_SECONDS = 3600.0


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
    playback_state: str = PLAYBACK_PENDING
    handoff_status: str = HANDOFF_PENDING
    playback_version: int = 0
    ingested_played_text: str = ""
    user_ingested: bool = False

    @property
    def is_playback_settled(self) -> bool:
        return self.playback_state in SETTLED_PLAYBACK_STATES

    @property
    def effective_reply(self) -> str:
        """Confirmed spoken text only. Never falls back to unconfirmed reply_text."""
        if self.playback_state in (PLAYBACK_COMPLETED, PLAYBACK_PARTIAL, PLAYBACK_PLAYING):
            return (self.played_text or "").strip()
        if self.playback_state == PLAYBACK_LEGACY:
            return (self.played_text or self.reply_text or "").strip()
        return ""


def _merge_playback(
    old_state: str,
    old_played: str,
    new_state: str,
    new_played: str,
) -> tuple[str, str]:
    old_clean = (old_played or "").strip()
    new_clean = (new_played or "").strip()
    # Keep the longer confirmed spoken text so out-of-order or stale events never shrink playback truth.
    merged_played = new_clean if len(new_clean) >= len(old_clean) else old_clean

    if merged_played and new_state == PLAYBACK_ABORTED_EMPTY:
        new_state = PLAYBACK_PARTIAL
    if merged_played and old_state == PLAYBACK_ABORTED_EMPTY and new_state == PLAYBACK_PENDING:
        new_state = PLAYBACK_PARTIAL

    if _PLAYBACK_RANK.get(new_state, 0) >= _PLAYBACK_RANK.get(old_state, 0):
        merged_state = new_state
    else:
        merged_state = old_state

    if merged_state == PLAYBACK_ABORTED_EMPTY and merged_played:
        merged_state = PLAYBACK_PARTIAL
    return merged_state, merged_played


class FastMemoryQueue:
    """SQLite-backed state machine for fast-thinking replies awaiting handoff and ledger ingest."""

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
                    updated_at real not null,
                    playback_state text not null default 'pending',
                    handoff_status text not null default 'pending',
                    playback_version integer not null default 0,
                    ingested_played_text text not null default '',
                    user_ingested integer not null default 0
                );
                create index if not exists idx_fast_memory_pending
                    on fast_memory_queue(subject_id, memory_status, occurred_at);
                create index if not exists idx_fast_memory_reply
                    on fast_memory_queue(subject_id, reply_id);
                create table if not exists fast_memory_playback_receipts (
                    subject_id text not null,
                    reply_id text not null,
                    played_text text not null default '',
                    playback_state text not null default 'completed',
                    updated_at real not null,
                    primary key (subject_id, reply_id)
                );
                """
            )
            self._migrate_schema(conn)
            conn.execute(
                """
                create index if not exists idx_fast_memory_handoff
                    on fast_memory_queue(subject_id, handoff_status, occurred_at)
                """
            )
            conn.commit()

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        cols = {row[1] for row in conn.execute("pragma table_info(fast_memory_queue)")}
        if "playback_state" not in cols:
            conn.execute(
                "alter table fast_memory_queue add column playback_state text not null default 'legacy'"
            )
            # Legacy rows with empty played_text must NOT be reinterpreted as aborted_empty.
            conn.execute(
                """
                update fast_memory_queue
                set playback_state = case
                    when trim(played_text) != '' then 'completed'
                    else 'legacy'
                end
                """
            )
        if "handoff_status" not in cols:
            conn.execute(
                "alter table fast_memory_queue add column handoff_status text not null default 'pending'"
            )
            conn.execute(
                """
                update fast_memory_queue
                set handoff_status = case
                    when memory_status != 'pending' then 'handed_off'
                    else 'pending'
                end
                """
            )
        if "playback_version" not in cols:
            conn.execute(
                "alter table fast_memory_queue add column playback_version integer not null default 0"
            )
        if "ingested_played_text" not in cols:
            conn.execute(
                "alter table fast_memory_queue add column ingested_played_text text not null default ''"
            )
            conn.execute(
                """
                update fast_memory_queue
                set ingested_played_text = case
                    when memory_status = 'ingested' then
                        case when trim(played_text) != '' then trim(played_text) else trim(reply_text) end
                    else ''
                end
                """
            )
        if "user_ingested" not in cols:
            conn.execute(
                "alter table fast_memory_queue add column user_ingested integer not null default 0"
            )
            conn.execute(
                """
                update fast_memory_queue
                set user_ingested = case when memory_status = 'ingested' then 1 else 0 end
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
            playback_state=row["playback_state"],
            handoff_status=row["handoff_status"],
            playback_version=int(row["playback_version"]),
            ingested_played_text=row["ingested_played_text"],
            user_ingested=bool(row["user_ingested"]),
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
        rid = reply_id or ""
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            staged_played = ""
            staged_state = PLAYBACK_PENDING
            staged_version = 0
            if rid:
                staged = conn.execute(
                    """
                    select played_text, playback_state
                    from fast_memory_playback_receipts
                    where subject_id = ? and reply_id = ?
                    """,
                    (subject_id, rid),
                ).fetchone()
                if staged is not None:
                    staged_played = (staged["played_text"] or "").strip()
                    staged_state = staged["playback_state"] or PLAYBACK_PENDING
                    staged_version = 1
                    conn.execute(
                        "delete from fast_memory_playback_receipts where subject_id = ? and reply_id = ?",
                        (subject_id, rid),
                    )
            existing = conn.execute(
                "select * from fast_memory_queue where input_id = ?", (input_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    insert into fast_memory_queue (
                        input_id, subject_id, session_id, reply_id,
                        speaker_object_id, speaker_label, user_text, reply_text,
                        played_text, occurred_at, memory_status, updated_at,
                        playback_state, handoff_status, playback_version,
                        ingested_played_text, user_ingested
                    ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, 'pending', ?, '', 0)
                    """,
                    (
                        input_id,
                        subject_id,
                        session_id or "",
                        rid,
                        speaker_object_id or "",
                        speaker_label or "",
                        (user_text or "").strip(),
                        (reply_text or "").strip(),
                        staged_played,
                        at,
                        now,
                        staged_state,
                        staged_version,
                    ),
                )
            else:
                merged_state, merged_played = _merge_playback(
                    existing["playback_state"],
                    existing["played_text"],
                    staged_state,
                    staged_played,
                )
                changed_playback = (
                    merged_state != existing["playback_state"]
                    or merged_played != existing["played_text"]
                )
                new_version = int(existing["playback_version"]) + (1 if changed_playback else 0)
                new_handoff = HANDOFF_PENDING if changed_playback else existing["handoff_status"]
                new_mem_status = (
                    STATUS_PENDING
                    if (changed_playback and merged_played != existing["ingested_played_text"])
                    else existing["memory_status"]
                )
                conn.execute(
                    """
                    update fast_memory_queue
                    set reply_id = case when ? != '' then ? else reply_id end,
                        reply_text = case when ? != '' then ? else reply_text end,
                        played_text = ?,
                        playback_state = ?,
                        playback_version = ?,
                        handoff_status = ?,
                        memory_status = ?,
                        updated_at = ?
                    where input_id = ?
                    """,
                    (
                        rid,
                        rid,
                        (reply_text or "").strip(),
                        (reply_text or "").strip(),
                        merged_played,
                        merged_state,
                        new_version,
                        new_handoff,
                        new_mem_status,
                        now,
                        input_id,
                    ),
                )
            conn.commit()
            row = conn.execute(
                "select * from fast_memory_queue where input_id = ?", (input_id,)
            ).fetchone()
            return self._row_to_item(row)

    def confirm_played(
        self,
        subject_id: str,
        reply_id: str,
        played_text: str,
        *,
        final: bool = True,
        state: str | None = None,
    ) -> int:
        """Record confirmed playback progress or final settlement for a fast reply.

        Handles out-of-order receipts (arriving before record_fast_reply) via a
        durable staging table in the same SQLite database.
        """
        if not subject_id or not reply_id:
            return 0
        cleaned = (played_text or "").strip()
        if state is not None:
            if state not in VALID_PLAYBACK_STATES:
                raise ValueError(f"invalid playback state: {state}")
            target_state = state
        elif final:
            target_state = PLAYBACK_COMPLETED if cleaned else PLAYBACK_ABORTED_EMPTY
        else:
            target_state = PLAYBACK_PLAYING if cleaned else PLAYBACK_PENDING

        now = time()
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            rows = conn.execute(
                """
                select input_id, played_text, playback_state, playback_version,
                       handoff_status, memory_status, ingested_played_text
                from fast_memory_queue
                where subject_id = ? and reply_id = ?
                """,
                (subject_id, reply_id),
            ).fetchall()
            if not rows:
                staged = conn.execute(
                    """
                    select played_text, playback_state
                    from fast_memory_playback_receipts
                    where subject_id = ? and reply_id = ?
                    """,
                    (subject_id, reply_id),
                ).fetchone()
                if staged is not None:
                    merged_state, merged_played = _merge_playback(
                        staged["playback_state"],
                        staged["played_text"],
                        target_state,
                        cleaned,
                    )
                else:
                    merged_state, merged_played = target_state, cleaned
                conn.execute(
                    """
                    insert into fast_memory_playback_receipts (
                        subject_id, reply_id, played_text, playback_state, updated_at
                    ) values (?, ?, ?, ?, ?)
                    on conflict(subject_id, reply_id) do update set
                        played_text = excluded.played_text,
                        playback_state = excluded.playback_state,
                        updated_at = excluded.updated_at
                    """,
                    (subject_id, reply_id, merged_played, merged_state, now),
                )
                conn.execute(
                    "delete from fast_memory_playback_receipts where updated_at < ?",
                    (now - _RECEIPT_TTL_SECONDS,),
                )
                conn.commit()
                return 0

            updated = 0
            for row in rows:
                merged_state, merged_played = _merge_playback(
                    row["playback_state"],
                    row["played_text"],
                    target_state,
                    cleaned,
                )
                changed = (
                    merged_state != row["playback_state"]
                    or merged_played != row["played_text"]
                )
                if not changed:
                    continue
                new_version = int(row["playback_version"]) + 1
                new_handoff = HANDOFF_PENDING
                has_unwritten_play = bool(
                    merged_played and merged_played != (row["ingested_played_text"] or "").strip()
                )
                new_mem_status = (
                    STATUS_PENDING
                    if has_unwritten_play
                    else row["memory_status"]
                )
                conn.execute(
                    """
                    update fast_memory_queue
                    set played_text = ?,
                        playback_state = ?,
                        playback_version = ?,
                        handoff_status = ?,
                        memory_status = ?,
                        updated_at = ?
                    where input_id = ?
                    """,
                    (
                        merged_played,
                        merged_state,
                        new_version,
                        new_handoff,
                        new_mem_status,
                        now,
                        row["input_id"],
                    ),
                )
                updated += 1
            conn.commit()
            return updated

    def settle_unconfirmed(
        self,
        subject_id: str,
        *,
        session_id: str | None = None,
    ) -> int:
        """Finalize any pending/playing fast replies when a session closes."""
        if not subject_id:
            return 0
        now = time()
        clauses = ["subject_id = ?", "playback_state in ('pending', 'playing')"]
        params: list[object] = [subject_id]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            cur = conn.execute(
                f"""
                update fast_memory_queue
                set playback_state = case
                        when trim(played_text) != '' then 'partial'
                        else 'aborted_empty'
                    end,
                    playback_version = playback_version + 1,
                    updated_at = ?
                where {' and '.join(clauses)}
                """,
                (now, *params),
            )
            conn.execute(
                "delete from fast_memory_playback_receipts where subject_id = ? and updated_at < ?",
                (subject_id, now - _RECEIPT_TTL_SECONDS),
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

    def pending_handoff(
        self,
        subject_id: str,
        *,
        session_id: str | None = None,
    ) -> list[FastMemoryItem]:
        """Return exchanges whose latest version has not yet been consumed by slow thinking."""
        clauses = ["subject_id = ?", "handoff_status = 'pending'"]
        params: list[object] = [subject_id]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        sql = (
            "select * from fast_memory_queue where "
            + " and ".join(clauses)
            + " order by occurred_at asc, rowid asc"
        )
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_item(r) for r in rows]

    def mark_handed_off(self, versions: Sequence[tuple[str, int]]) -> int:
        """Mark specific (input_id, playback_version) snapshots as consumed by slow thinking.

        If a row's playback_version advanced while slow thinking was running, it is
        left pending so the updated playback truth is delivered on the next turn.
        """
        pairs = list(dict.fromkeys((str(iid), int(ver)) for iid, ver in versions if iid))
        if not pairs:
            return 0
        now = time()
        updated = 0
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            for iid, ver in pairs:
                cur = conn.execute(
                    """
                    update fast_memory_queue
                    set handoff_status = 'handed_off', updated_at = ?
                    where input_id = ? and playback_version = ?
                    """,
                    (now, iid, ver),
                )
                updated += cur.rowcount
            conn.commit()
            return updated

    @staticmethod
    def render_for_slow_thinking(items: list[FastMemoryItem], subject_name: str = "匠石") -> str:
        """Render fast-thinking exchanges for slow thinking, distinguishing playback truth."""
        if not items:
            return ""
        lines = ["【刚才快思考处理过的对话（供本轮接续参考；未确认播出的内容不算已说出）】"]
        for item in items:
            if item.user_text:
                who = item.speaker_label or "对方"
                text = item.user_text
                if not (text.startswith(f"{who}：") or text.startswith(f"{who}:")):
                    text = f"{who}：{text}"
                lines.append(text)
            state = item.playback_state
            played = item.effective_reply
            if state == PLAYBACK_COMPLETED and played:
                lines.append(f"{subject_name}：{played}")
            elif state == PLAYBACK_PLAYING and played:
                lines.append(f"{subject_name}（已确认播出，播报尚未结束）：{played}")
            elif state == PLAYBACK_PARTIAL and played:
                lines.append(f"{subject_name}（播放中断，仅以下部分已确认播出）：{played}")
            elif state == PLAYBACK_ABORTED_EMPTY:
                lines.append(f"{subject_name}：（已取消/中断，未确认播出任何内容）")
            elif state == PLAYBACK_PENDING:
                if item.reply_text:
                    lines.append(
                        f"{subject_name}（计划回复，播放结果尚未确认，不视为已说出）：{item.reply_text}"
                    )
            elif state == PLAYBACK_LEGACY and played:
                lines.append(f"{subject_name}：{played}")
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

    def _mark_item_ingested(
        self,
        input_id: str,
        *,
        user_ingested: bool,
        ingested_played_text: str,
        final_status: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                update fast_memory_queue
                set user_ingested = case when ? then 1 else user_ingested end,
                    ingested_played_text = ?,
                    memory_status = ?,
                    updated_at = ?
                where input_id = ?
                """,
                (
                    1 if user_ingested else 0,
                    ingested_played_text,
                    final_status,
                    time(),
                    input_id,
                ),
            )
            conn.commit()

    def ingest_pending_to_ledger(
        self,
        subject_id: str,
        ledger,
        *,
        session_id: str | None = None,
        older_than_seconds: float | None = None,
        now: float | None = None,
        filter_trivial: bool = False,
        settled_only: bool = False,
    ) -> dict[str, list[str]]:
        """Idempotently absorb pending fast replies into activity_ledger.

        - Never treats pending or aborted_empty replies as spoken text.
        - Uses atomic `append_fast_exchange` when available so user + reply
          segments and their idempotency keys commit together.
        - Supports incremental delta append if playback continues after an
          earlier partial ingest.
        """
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
                if settled_only and not item.is_playback_settled:
                    continue
                reply = item.effective_reply
                if (
                    filter_trivial
                    and not item.user_ingested
                    and not item.ingested_played_text
                    and is_trivial_exchange(item.user_text, reply)
                ):
                    self.mark_status([item.input_id], STATUS_SKIPPED)
                    skipped_ids.append(item.input_id)
                    continue

                objects = (
                    {item.speaker_label: item.speaker_object_id}
                    if item.speaker_label and item.speaker_object_id
                    else {}
                )
                mentioned = (item.speaker_object_id,) if item.speaker_object_id else ()

                need_user = bool(item.user_text and not item.user_ingested)
                user_key = f"fast:{item.input_id}" if need_user else ""
                user_text = item.user_text if need_user else ""

                prev_played = (item.ingested_played_text or "").strip()
                delta_reply = ""
                reply_key = ""
                new_ingested_played = prev_played
                if reply and reply != prev_played:
                    if prev_played and reply.startswith(prev_played):
                        delta_reply = reply[len(prev_played):].strip()
                        offset = len(prev_played)
                    else:
                        delta_reply = reply
                        offset = len(prev_played)
                    if delta_reply:
                        reply_key = f"fast-reply:{item.reply_id or item.input_id}:{offset}"
                        new_ingested_played = reply

                if user_key or reply_key:
                    if hasattr(ledger, "append_fast_exchange"):
                        ledger.append_fast_exchange(
                            subject_id,
                            user_key=user_key,
                            user_text=user_text,
                            actor_object_id=item.speaker_object_id or None,
                            reply_key=reply_key,
                            reply_text=delta_reply,
                            objects=objects,
                            mentioned_object_ids=mentioned,
                        )
                    else:
                        if user_key:
                            ledger.append_external(
                                subject_id,
                                actor_object_id=item.speaker_object_id or None,
                                text_raw=user_text,
                                objects=objects,
                                source_ids=(user_key,),
                                mentioned_object_ids=mentioned,
                            )
                        if reply_key:
                            ledger.append_subject_reply(
                                subject_id,
                                text_raw=delta_reply,
                                objects=objects,
                                mentioned_object_ids=mentioned,
                                source_ids=(reply_key,),
                            )

                final_status = (
                    STATUS_INGESTED
                    if (item.is_playback_settled or not settled_only)
                    else STATUS_PENDING
                )
                self._mark_item_ingested(
                    item.input_id,
                    user_ingested=bool(need_user or item.user_ingested),
                    ingested_played_text=new_ingested_played,
                    final_status=final_status,
                )
                if final_status == STATUS_INGESTED:
                    ingested_ids.append(item.input_id)
            return {"ingested": ingested_ids, "skipped": skipped_ids}
