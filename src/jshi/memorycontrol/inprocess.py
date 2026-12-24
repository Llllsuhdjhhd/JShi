from __future__ import annotations

import logging
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping

from jshi.core.params import memory_flush_chars
from jshi.experienceledger import ConsumerKind, ExperienceLedgerPort, OutputKind
from jshi.experienceledger.port import DELIVERY_PLANNED_AUDIO, DELIVERY_PLAYED, segment_delivery
from jshi.memory.contracts import (
    BackendIngestResult,
    MemoryBatch,
    MemoryExperience,
    new_id,
)

from .narrative import NO_ACTION, PENDING, PLAYED, external_text
from .port import (
    MemoryBatchIngestPort,
    MemoryControlPort,
    MemoryControlResult,
    MemoryProcessStatus,
    MemoryTriggerDecision,
)


logger = logging.getLogger(__name__)


def local_now() -> datetime:
    """夜间窗口等墙钟概念用本地时间；时间戳仍走 UTC。"""
    return datetime.now().astimezone()


def _origin_for(output_kind: OutputKind) -> str:
    """经历段 → 记忆 origin：内部段 internal，其余 external（Jshi_memory 210 映射）。"""
    return "internal" if output_kind is OutputKind.INTERNAL else "external"


def _name_for_object(objects: Mapping[str, str] | None, object_id: str | None) -> str:
    if not object_id:
        return ""
    for key, value in dict(objects or {}).items():
        name = str(key).strip()
        if name and str(value).strip() == object_id:
            return name
    return ""


def _speaker_name(segment, subject_name: str) -> str:
    if getattr(segment, "output_kind", None) is OutputKind.EXTERNAL_INPUT:
        return _name_for_object(
            getattr(segment, "objects", None),
            getattr(segment, "actor_object_id", None),
        )
    return subject_name


def _prefix_speaker(name: str, body: str) -> str:
    if not name:
        return body
    if body.startswith(f"{name}：") or body.startswith(f"{name}:"):
        return body
    return f"{name}：{body}"


_NO_ACTION_VALUES = frozenset({"", "无动作", NO_ACTION, "(动作：无动作)", "（动作:无动作）", "(动作:无动作)"})


def _embodied_from_state(state_delta: Mapping[str, object] | None) -> str:
    if not isinstance(state_delta, dict):
        return ""
    raw = state_delta.get("embodied")
    if isinstance(raw, str):
        value = raw.strip()
        return "" if value in _NO_ACTION_VALUES else value
    if isinstance(raw, (list, tuple)):
        parts = [
            item.strip()
            for item in raw
            if isinstance(item, str) and item.strip() not in _NO_ACTION_VALUES
        ]
        return "；".join(parts)
    return ""


def _strip_subject_no_action(raw: str, speaker: str) -> str:
    text = raw.strip()
    for prefix in (f"{speaker}：", f"{speaker}:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if text in _NO_ACTION_VALUES:
        return ""
    if text.endswith(NO_ACTION):
        text = text[: -len(NO_ACTION)].rstrip()
    return "" if text in _NO_ACTION_VALUES else text


def _voice_reply_id(segment) -> str:
    if getattr(segment, "output_kind", None) is not OutputKind.SUBJECT_REPLY:
        return ""
    if segment_delivery(segment) != DELIVERY_PLAYED:
        return ""
    delta = getattr(segment, "state_delta", None)
    if not isinstance(delta, Mapping):
        return ""
    return str(delta.get("voice_reply_id") or "").strip()


def _join_reply_fragments(parts: list[str]) -> str:
    merged = ""
    for part in parts:
        chunk = part.strip()
        if not chunk:
            continue
        if not merged:
            merged = chunk
        elif merged[-1].isascii() and merged[-1].isalnum() and chunk[0].isascii() and chunk[0].isalnum():
            merged = f"{merged} {chunk}"
        else:
            merged += chunk
    return merged


def _strip_speaker_prefix(text: str, speaker: str) -> str:
    for prefix in (f"{speaker}：", f"{speaker}:"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _experience_text(segment, subject_name: str = "匠石") -> str:
    speaker = _speaker_name(segment, subject_name or "匠石")
    raw = getattr(segment, "text_raw", None)
    kind = getattr(segment, "output_kind", None)
    delivery = segment_delivery(segment)
    if raw and kind is OutputKind.EXTERNAL_INPUT:
        passage = external_text(raw, speaker)
        return passage if passage is not None else _prefix_speaker(speaker, raw)
    # Planned speech is not an experience; the player appends each sentence it actually completed.
    if delivery == DELIVERY_PLANNED_AUDIO:
        raw = None
    elif raw and kind is OutputKind.SUBJECT_REPLY:
        if delivery == DELIVERY_PLAYED:
            raw = raw.removeprefix(PLAYED)
        elif getattr(segment, "response_plan", None) and raw.startswith(PENDING):
            raw = None
        if raw:
            from .filter import is_empty_subject_shell
            raw = _strip_subject_no_action(raw, speaker) or None
            if raw and is_empty_subject_shell(raw):
                raw = None
    elif raw and kind is OutputKind.SUBJECT_STATE:
        from .filter import is_empty_subject_shell
        raw = _strip_subject_no_action(raw, speaker) or None
        if raw and is_empty_subject_shell(raw):
            raw = None
    if raw:
        return _prefix_speaker(speaker, raw)
    embodied = _embodied_from_state(getattr(segment, "state_delta", None))
    if not embodied:
        return ""
    action = embodied if embodied.startswith("（动作：") else f"（动作：{embodied}）"
    return _prefix_speaker(speaker, action)


def _interlocutor_for(segment, subject_id: str) -> str | None:
    """本段对话对象：外部输入用说话人；回复段从映射表取，多人不任取。"""
    actor = getattr(segment, "actor_object_id", None)
    if actor:
        return actor
    peers = tuple(
        dict.fromkeys(
            value
            for raw in dict(getattr(segment, "objects", None) or {}).values()
            if (value := str(raw).strip()) and value != subject_id
        )
    )
    if len(peers) == 1:
        return peers[0]
    if len(peers) > 1:
        mentioned = getattr(segment, "mentioned_object_ids", ()) or ()
        for oid in mentioned:
            if oid in peers:
                return oid
        return None
    return None


def _window_minutes(raw: str) -> tuple[int, int]:
    start_raw, _, end_raw = raw.partition("-")
    def minutes(value: str) -> int:
        hour_text, _, minute_text = value.strip().partition(":")
        return int(hour_text) * 60 + int(minute_text or "0")

    return minutes(start_raw), minutes(end_raw)


@dataclass
class _ControlState:
    previous_status: str = "idle"
    attempts: int = 0
    last_error: str = ""
    last_flush_at: datetime | None = None


class InProcessMemoryControl(MemoryControlPort):
    """30 最小实现：冲刷策略（220）+ 批次构造 + 游标 / 重试 / 台账。

    触发参数全部可配置（默认见 Jshi_memory design/220）；后端 ingest_batch
    只负责接收（有序、失败隔离），行为不随策略变化。
    """

    def __init__(
        self,
        ledger: ExperienceLedgerPort,
        memory: MemoryBatchIngestPort,
        *,
        max_retry: int = 3,
        flush_max_chars: int | None = None,
        flush_max_segments: int = 20,
        flush_max_idle_seconds: float = 600,
        flush_on_idle_seconds: float = 1800,
        flush_session_gap_seconds: float | None = 1800,
        flush_night_window: str = "00:00-06:00",
        now: Callable[[], datetime] | None = None,
        subject_name: Callable[[str], str] | None = None,
        session_filter=None,
    ) -> None:
        self._ledger = ledger
        self._memory = memory
        self._subject_name = subject_name
        self._session_filter = session_filter
        self._max_retry = max_retry
        self._flush_max_chars = (
            flush_max_chars if flush_max_chars is not None else memory_flush_chars()
        )
        self._flush_max_segments = flush_max_segments
        self._flush_max_idle_seconds = flush_max_idle_seconds
        self._flush_on_idle_seconds = flush_on_idle_seconds
        self._flush_session_gap_seconds = flush_session_gap_seconds
        self._flush_night_window = flush_night_window
        self._now = now or local_now
        self._states: dict[str, _ControlState] = {}
        # Reserve and settle under the same lock. Never hold it across backend I/O.
        self._lock = threading.RLock()
        self._inflight: dict[str, tuple[MemoryBatch, str, Future, MemoryTriggerDecision]] = {}
        self._completed: dict[str, MemoryControlResult] = {}
        self._workers: set[threading.Thread] = set()
        self._closed = False

    # ------------------------------------------------------------------

    def _state(self, subject_id: str) -> _ControlState:
        state = self._states.get(subject_id)
        if state is None:
            state = _ControlState()
            self._states[subject_id] = state
        return state

    def _resolve_subject_name(self, subject_id: str) -> str:
        lookup = self._subject_name
        if lookup is None:
            return "匠石"
        try:
            name = lookup(subject_id)
        except KeyError:
            return "匠石"
        return str(name or "").strip() or "匠石"

    def _pending(self, subject_id: str):
        memory_start = self._ledger.consumer_cursor(subject_id, ConsumerKind.MEMORY)
        return self._ledger.list_experiences(subject_id, after_sequence=memory_start)

    def _first_session(self, pending):
        """Return the earliest contiguous session slice before any long silence gap."""
        gap = self._flush_session_gap_seconds
        if not pending or gap is None or gap <= 0:
            return pending
        prev_at = getattr(pending[0], "occurred_at", None)
        for index in range(1, len(pending)):
            curr_at = getattr(pending[index], "occurred_at", None)
            if isinstance(prev_at, datetime) and isinstance(curr_at, datetime):
                try:
                    delta = (curr_at - prev_at).total_seconds()
                except TypeError:
                    delta = 0.0
                if delta > gap:
                    return pending[:index]
            if isinstance(curr_at, datetime):
                prev_at = curr_at
        return pending

    def _coalesce_played_replies(self, subject_id: str, pending, speaker: str):
        """Merge consecutive played TTS sentences sharing one voice_reply_id."""
        experiences = []
        sequences = []
        index = 0
        total = len(pending)
        while index < total:
            segment = pending[index]
            reply_id = _voice_reply_id(segment)
            if not reply_id:
                experiences.append(
                    MemoryExperience(
                        subject_id=subject_id,
                        text=_experience_text(segment, speaker),
                        objects=dict(segment.objects or {}),
                        interlocutor=_interlocutor_for(segment, subject_id),
                        source_ids=tuple(segment.source_ids),
                        occurred_at=segment.occurred_at,
                        segment_id=segment.segment_id,
                        origin=_origin_for(segment.output_kind),
                    )
                )
                sequences.append(segment.sequence)
                index += 1
                continue
            group = [segment]
            origin = _origin_for(segment.output_kind)
            index += 1
            while index < total:
                nxt = pending[index]
                if _voice_reply_id(nxt) != reply_id or _origin_for(nxt.output_kind) != origin:
                    break
                group.append(nxt)
                index += 1
            if len(group) == 1:
                experiences.append(
                    MemoryExperience(
                        subject_id=subject_id,
                        text=_experience_text(segment, speaker),
                        objects=dict(segment.objects or {}),
                        interlocutor=_interlocutor_for(segment, subject_id),
                        source_ids=tuple(segment.source_ids),
                        occurred_at=segment.occurred_at,
                        segment_id=segment.segment_id,
                        origin=origin,
                    )
                )
                sequences.append(segment.sequence)
                continue
            parts = []
            merged_objects: dict[str, str] = {}
            merged_sources: list[str] = []
            interlocutor = None
            for item in group:
                rendered = _experience_text(item, speaker)
                if rendered:
                    parts.append(_strip_speaker_prefix(rendered, speaker))
                if item.objects:
                    merged_objects.update(dict(item.objects))
                if interlocutor is None:
                    interlocutor = _interlocutor_for(item, subject_id)
                merged_sources.extend(item.source_ids)
                if item is not group[-1] and item.segment_id:
                    merged_sources.append(item.segment_id)
            body = _join_reply_fragments(parts)
            text = _prefix_speaker(speaker, body) if body else ""
            experiences.append(
                MemoryExperience(
                    subject_id=subject_id,
                    text=text,
                    objects=merged_objects,
                    interlocutor=interlocutor,
                    source_ids=tuple(dict.fromkeys(merged_sources)),
                    occurred_at=group[0].occurred_at,
                    segment_id=group[-1].segment_id,
                    origin=origin,
                )
            )
            sequences.append(group[-1].sequence)
        return tuple(experiences), tuple(sequences)

    def build_batch(self, subject_id: str) -> MemoryBatch | None:
        """取 memory_start 之后的未投递段，按会话间隔切分并构造 MemoryBatch；无未投递段返回 None。"""
        all_pending = self._pending(subject_id)
        if not all_pending:
            return None
        confirmed = self._ledger.confirmed_after_failure(subject_id)
        remaining = all_pending
        pending = ()
        end = all_pending[-1].sequence
        while remaining:
            session = self._first_session(remaining)
            end = session[-1].sequence
            unconfirmed = tuple(row for row in session if row.segment_id not in confirmed) if confirmed else session
            if unconfirmed:
                pending = unconfirmed
                break
            remaining = remaining[len(session):]
        if not pending:
            return None
        speaker = self._resolve_subject_name(subject_id)
        experiences, sequences = self._coalesce_played_replies(subject_id, pending, speaker)
        source_ids = tuple(
            dict.fromkeys(
                source_id
                for segment in pending
                for source_id in (segment.segment_id, *segment.source_ids)
            )
        )
        return MemoryBatch(
            batch_id=new_id(),
            subject_id=subject_id,
            experiences=experiences,
            from_sequence=pending[0].sequence,
            to_sequence=end,
            sequences=sequences,
            source_ids=source_ids,
        )

    # ------------------------------------------------------------------
    # 触发策略（Jshi_memory design/220）
    # ------------------------------------------------------------------

    def _flush_reason(self, subject_id: str, pending, *, has_next_session: bool = False) -> str | None:
        if has_next_session:
            return "flush_session_gap"
        now = self._now()
        state = self._state(subject_id)
        chars = sum(len(segment.text_raw or "") for segment in pending)
        if chars >= self._flush_max_chars:
            return "flush_max_chars"
        if len(pending) >= self._flush_max_segments:
            return "flush_max_segments"
        if state.last_flush_at is not None:
            idle_since_flush = (now - state.last_flush_at).total_seconds()
            if idle_since_flush >= self._flush_max_idle_seconds:
                return "flush_max_idle"
        newest = max(segment.occurred_at for segment in pending)
        if (now - newest).total_seconds() >= self._flush_on_idle_seconds:
            return "flush_on_idle"
        if self._in_night_window(now):
            return "flush_night_window"
        return None

    def _in_night_window(self, now: datetime) -> bool:
        raw = (self._flush_night_window or "").strip()
        if not raw or "-" not in raw:
            return False
        try:
            start, end = _window_minutes(raw)
        except ValueError:
            return False
        current = now.hour * 60 + now.minute
        if start <= end:
            return start <= current <= end
        return current >= start or current <= end  # 跨午夜时段

    # ------------------------------------------------------------------

    def evaluate(self, subject_id: str) -> MemoryTriggerDecision:
        with self._lock:
            return self._evaluate(subject_id)

    def _evaluate(self, subject_id: str) -> MemoryTriggerDecision:
        if self._closed:
            return MemoryTriggerDecision(False, "memory_control_closed")
        state = self._state(subject_id)
        if state.previous_status in {"pending", "ingesting"}:
            return MemoryTriggerDecision(
                should_trigger=False,
                reason="previous_memory_process_not_finished",
            )
        if state.previous_status == "failed" and state.attempts >= self._max_retry:
            return MemoryTriggerDecision(
                should_trigger=False,
                reason="max_retry_reached",
            )
        pending = self._pending(subject_id)
        if not pending:
            return MemoryTriggerDecision(
                should_trigger=False,
                reason="insufficient_memory_data",
            )
        session = self._first_session(pending)
        reason = self._flush_reason(
            subject_id,
            session,
            has_next_session=len(session) < len(pending),
        )
        if reason is None:
            return MemoryTriggerDecision(
                should_trigger=False,
                reason="insufficient_memory_data",
            )
        return MemoryTriggerDecision(
            should_trigger=True,
            reason=reason,
            from_sequence=session[0].sequence,
            to_sequence=session[-1].sequence,
        )

    def recover(self, subject_id: str) -> None:
        """Called once after acquiring the exclusive profile lease, before accepting work."""
        with self._lock:
            if subject_id in self._inflight:
                raise RuntimeError("当前主体仍有记忆投递任务")
            for entry in self._ledger.unfinished_ingests(subject_id):
                self._ledger.mark_failed(entry.ingest_id, reason="上次运行中断，未确认投递完成")

    def run_once(self, subject_id: str) -> MemoryControlResult:
        return self._start(subject_id, background=False)

    def run_async(self, subject_id: str) -> MemoryControlResult:
        return self._start(subject_id, background=True)

    def _start(self, subject_id: str, *, background: bool) -> MemoryControlResult:
        with self._lock:
            if not self._closed:
                prior = self.drain(subject_id)
                if prior and subject_id in self._inflight:
                    return prior
            decision = self._evaluate(subject_id)
            batch = self.build_batch(subject_id) if decision.should_trigger else None
            if batch is None:
                return MemoryControlResult(decision, "skipped")
            entry = self._ledger.register_ingest(batch)
            self._ledger.mark_ingesting(entry.ingest_id)
            self._state(subject_id).previous_status = "ingesting"
            future = Future()
            self._inflight[subject_id] = (batch, entry.ingest_id, future, decision)
            if background:
                thread = threading.Thread(
                    target=self._deliver, args=(batch, future, True),
                    name=f"jshi-memory-{subject_id}", daemon=True,
                )
                self._workers.add(thread)
                try:
                    thread.start()
                except Exception as exc:
                    self._workers.discard(thread)
                    future.set_exception(exc)
                    return self._settle(subject_id)
                return MemoryControlResult(decision, "ingesting", entry.ingest_id)
        return self._deliver(batch, future, False)

    def _deliver(self, batch, future, background):
        subject_id = batch.subject_id
        error = None
        try:
            grade = self._session_filter.grade(batch.experiences) if self._session_filter is not None else None
            if grade is not None and not grade.keep_for_long_term:
                result = BackendIngestResult(
                    subject_id=subject_id,
                    stored_marks={},
                    sealed_event_ids=(),
                    errors=(),
                    batch_accepted=True,
                )
            else:
                result = self._memory.ingest_batch(batch)
            if result.subject_id != subject_id:
                raise ValueError("记忆回执主体不匹配")
            consumed, failure, warning = self._receipt(batch, result)
        except BaseException as exc:
            error = exc
        with self._lock:
            try:
                if error is not None:
                    future.set_exception(error if isinstance(error, Exception) else RuntimeError(type(error).__name__))
                else:
                    future.set_result((result, consumed, failure, warning))
                outcome = self._settle(subject_id)
                if background:
                    self._completed[subject_id] = outcome
                if error is not None and not isinstance(error, Exception):
                    raise error
                return outcome
            finally:
                if background:
                    self._workers.discard(threading.current_thread())

    def _settle(self, subject_id: str) -> MemoryControlResult:
        _, ingest_id, future, decision = self._inflight[subject_id]
        warning = ""
        state = self._state(subject_id)
        try:
            try:
                result, consumed, failure, warning = future.result()
            except Exception as exc:
                failure = str(exc) or type(exc).__name__
                self._ledger.mark_failed(ingest_id, reason=failure)
            else:
                self._ledger.finish_ingest(
                    subject_id, ingest_id, consumed,
                    memory_event_ids=result.sealed_event_ids,
                    stored_marks=result.stored_marks,
                    failure_reason=failure, warning=warning,
                )
        except Exception as exc:
            # The backend already ran. Keep its exact receipt for a local-only retry.
            state.last_error = str(exc)
            logger.exception("记忆投递回执尚未提交 %s", ingest_id)
            return MemoryControlResult(decision, "failed", ingest_id, str(exc))
        del self._inflight[subject_id]
        state.last_error = failure or warning
        state.previous_status = "failed" if failure else "idle"
        state.attempts = state.attempts + 1 if failure else 0
        if not failure:
            state.last_flush_at = self._now()
        return MemoryControlResult(decision, "failed" if failure else "ingested", ingest_id, failure or warning)

    def drain(self, subject_id: str) -> MemoryControlResult | None:
        """Nonblocking poll. A receipt stays pending until both local writes commit."""
        with self._lock:
            completed = self._completed.pop(subject_id, None)
            current = self._inflight.get(subject_id)
            if current and current[2].done():
                return self._settle(subject_id)
            return completed

    def close(self) -> None:
        """Stop admission before releasing the backend or the profile's writer lease."""
        with self._lock:
            self._closed = True
            workers = tuple(self._workers)
            pending = tuple(item[2] for item in self._inflight.values())
        for worker in workers:
            worker.join(timeout=30)
            if worker.is_alive():
                logger.warning("仍在等待记忆投递，保持档案独占锁直到任务退出")
                worker.join()
        for future in pending:
            future.exception()
        with self._lock:
            for subject in tuple(self._inflight):
                self._completed[subject] = self._settle(subject)
            if self._inflight:
                raise RuntimeError("记忆投递回执未能提交，已保留未完成批次")

    def _receipt(self, batch: MemoryBatch, result: BackendIngestResult) -> tuple[int, str, str]:
        errors, warnings = [], []
        for raw in result.errors:
            error = str(raw)
            key = error.partition(": ")[0]
            kind, _, reference = key.partition(" ")
            if ((kind == "index" and reference in result.sealed_event_ids)
                    or (kind == "stored_marks" and result.stored_marks.get(reference))):
                logger.warning("记忆已接收，附属写入未完成 %s", key)
                warnings.append(key)
            elif error.startswith("segment ") and error.endswith(": empty text") and any(
                not item.text.strip() and error == f"segment {item.segment_id}: empty text"
                for item in batch.experiences
            ):
                continue  # An intentionally non-verbal row has no text to send.
            else:
                errors.append(error)
        warning = " / ".join(warnings)
        if not errors:
            consumed = self._consumed_sequence(batch, result.stored_marks)
            # The backend's unclosed count may include unrelated batches.
            # Credit a trailing gap only if its exact rows were confirmed earlier.
            if consumed == batch.sequences[-1] or getattr(result, "batch_accepted", False):
                consumed = batch.to_sequence
            return consumed, "", warning
        reason = " / ".join(errors)
        if any(error.startswith("batch ingest:") for error in errors):
            raise RuntimeError(reason)
        # Keep sparse receipts for the next attempt, advancing only over the prefix.
        through = self._ledger.consumer_cursor(batch.subject_id, ConsumerKind.MEMORY)
        for seq, item in zip(batch.sequences, batch.experiences):
            if not result.stored_marks.get(item.segment_id):
                break
            through = seq
        return through, reason, warning

    def _consumed_sequence(self, batch: MemoryBatch, stored_marks) -> int:
        """凭 stored_marks 推进游标：推进到后端已接管的最远段。

        - 有 stored_marks：按封存段计算（未封存段内容已由后端缓冲持有，30 越过）；
        - 无 stored_marks（整批未封存）：推进到批次末端（后端已接管全部，等待闭环）。
        """
        sequences = batch.sequences or [
            batch.from_sequence + index
            for index in range(len(batch.experiences))
        ]
        by_segment = {
            experience.segment_id: sequence
            for experience, sequence in zip(batch.experiences, sequences)
        }
        covered = [
            sequence
            for segment_id, sequence in by_segment.items()
            if segment_id in stored_marks
        ]
        return max(covered) if covered else batch.to_sequence

    def monitor(self, subject_id: str) -> MemoryProcessStatus:
        with self._lock:
            return self._monitor(subject_id)

    def _monitor(self, subject_id: str) -> MemoryProcessStatus:
        state = self._state(subject_id)
        memory_start = self._ledger.consumer_cursor(subject_id, ConsumerKind.MEMORY)
        pending = self._ledger.list_experiences(
            subject_id, after_sequence=memory_start
        )
        return MemoryProcessStatus(
            subject_id=subject_id,
            previous_status=state.previous_status,
            attempts=state.attempts,
            last_error=state.last_error,
            pending_sequences=tuple(segment.sequence for segment in pending),
        )
