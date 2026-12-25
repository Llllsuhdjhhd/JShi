from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import wraps
from itertools import islice
from threading import RLock
from typing import Mapping, Sequence

from jshi.core.params import active_zone_chars

from .port import (
    ContextAssessment,
    ContextViewState,
    ExperienceLedgerPort,
    ExperienceSegment,
    ActorKind,
    ConsumerKind,
    MemoryIngestLedgerEntry,
    OutputKind,
    SegmentStatus,
    empty_context_view,
    new_id,
    segment_view_text,
    utc_now,
)


def _locked(method):
    @wraps(method)
    def read(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return read


def _writing(method):
    """SQLite also reserves the writer before looking up the current state."""
    @wraps(method)
    def write(self, *args, **kwargs):
        with self._write_scope():
            return method(self, *args, **kwargs)
    return write


@dataclass
class _SubjectLedgerState:
    segments: list[ExperienceSegment] = field(default_factory=list)
    cursors: dict[ConsumerKind, int] = field(default_factory=dict)
    memory_cursors: dict[str, int] = field(default_factory=dict)
    ingest_entries: list[MemoryIngestLedgerEntry] = field(default_factory=list)
    context: ContextViewState = field(default_factory=empty_context_view)
    pending_sequences: list[int] = field(default_factory=list)
    # Rows changed since the last successful write; kept on failure so the next write retries them.
    dirty_segments: set[int] = field(default_factory=set)
    dirty_ingest: set[str] = field(default_factory=set)
    fast_keys: dict[str, str] = field(default_factory=dict)
    dirty_fast_keys: dict[str, str] = field(default_factory=dict)


class InProcessExperienceLedger(ExperienceLedgerPort):
    """最小活动日志：外部输入、主体回复、内部活动都按时间顺序追加。"""

    def __init__(
        self,
        *,
        active_window_chars: int | None = None,
        memory_namespace: str | None = None,
        memory_initial_cursors: dict | None = None,
    ) -> None:
        if active_window_chars is None:
            active_window_chars = active_zone_chars()
        self._lock = RLock()
        self.active_window_chars = active_window_chars
        self._states: dict[str, _SubjectLedgerState] = {}
        self.memory_namespace = memory_namespace
        self.memory_initial_cursors = memory_initial_cursors or {}

    def _write_scope(self):
        return self._lock

    def _ensure_memory_cursors(self, subject_id, state):
        if not self.memory_namespace:
            return False
        pending={}
        current=state.cursors.get(ConsumerKind.MEMORY,0)
        for name,seed in {**self.memory_initial_cursors,
                          self.memory_namespace:self.memory_initial_cursors.get(self.memory_namespace,0)}.items():
            if name not in state.memory_cursors:
                value=seed.get(subject_id,0) if isinstance(seed,dict) else (current if seed is None else seed)
                if not 0 <= value <= self.head_sequence(subject_id):
                    raise ValueError(f'Initial memory cursor for {name} is outside the ledger')
                pending[name]=value
        state.memory_cursors.update(pending)
        return bool(pending)

    def _state(self, subject_id: str, *, for_assessment=False) -> _SubjectLedgerState:
        state = self._states.get(subject_id)
        if state is None:
            state = _SubjectLedgerState(
                cursors={
                    ConsumerKind.ACTIVE_ZONE: 0,
                    ConsumerKind.MEMORY: 0,
                    ConsumerKind.AUDIT: 0,
                }
            )
            self._states[subject_id] = state
        return state

    def _metadata(self, subject_id: str) -> _SubjectLedgerState:
        return self._state(subject_id)

    def _after_write(self, subject_id: str) -> None:
        """落盘钩子。内存实现只清空改动记录。"""
        state = self._states[subject_id]
        state.dirty_segments.clear()
        state.dirty_ingest.clear()
        state.dirty_fast_keys.clear()

    def _has_fast_key(self, subject_id: str, key: str) -> bool:
        return key in self._state(subject_id).fast_keys

    def append_external(
        self,
        subject_id: str,
        *,
        actor_object_id: str,
        text_raw: str,
        objects: Mapping[str, str] | None = None,
        mentioned_object_ids: Sequence[str] = (),
        source_ids: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> ExperienceSegment:
        return self._append(
            subject_id=subject_id,
            actor_kind=ActorKind.EXTERNAL,
            output_kind=OutputKind.EXTERNAL_INPUT,
            actor_object_id=actor_object_id,
            text_raw=text_raw,
            objects=objects,
            state_delta=None,
            response_statuses=(),
            mentioned_object_ids=mentioned_object_ids,
            source_ids=source_ids,
            occurred_at=occurred_at,
        )

    def append_subject_reply(
        self,
        subject_id: str,
        *,
        text_raw: str,
        objects: Mapping[str, str] | None = None,
        source_ids: Sequence[str] = (),
        mentioned_object_ids: Sequence[str] = (),
        state_delta: Mapping[str, object] | None = None,
        response_plan: Mapping[str, object] | None = None,
        response_statuses: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> ExperienceSegment:
        return self._append(
            subject_id=subject_id,
            actor_kind=ActorKind.SUBJECT,
            output_kind=OutputKind.SUBJECT_REPLY,
            actor_object_id=None,
            text_raw=text_raw,
            objects=objects,
            state_delta=dict(state_delta) if state_delta else None,
            response_plan=dict(response_plan) if response_plan else None,
            response_statuses=tuple(dict.fromkeys(response_statuses)),
            mentioned_object_ids=mentioned_object_ids,
            source_ids=source_ids,
            occurred_at=occurred_at,
        )

    def append_subject_state(
        self,
        subject_id: str,
        *,
        state_delta: Mapping[str, object],
        objects: Mapping[str, str] | None = None,
        source_ids: Sequence[str] = (),
        mentioned_object_ids: Sequence[str] = (),
        response_plan: Mapping[str, object] | None = None,
        response_statuses: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> ExperienceSegment:
        return self._append(
            subject_id=subject_id,
            actor_kind=ActorKind.SUBJECT,
            output_kind=OutputKind.SUBJECT_STATE,
            actor_object_id=None,
            text_raw=None,
            objects=objects,
            state_delta=dict(state_delta),
            response_plan=dict(response_plan) if response_plan else None,
            response_statuses=tuple(dict.fromkeys(response_statuses)),
            mentioned_object_ids=mentioned_object_ids,
            source_ids=source_ids,
            occurred_at=occurred_at,
        )

    def append_subject_silent(
        self,
        subject_id: str,
        *,
        objects: Mapping[str, str] | None = None,
        source_ids: Sequence[str] = (),
        mentioned_object_ids: Sequence[str] = (),
        response_plan: Mapping[str, object] | None = None,
        response_statuses: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> ExperienceSegment:
        return self._append(
            subject_id=subject_id,
            actor_kind=ActorKind.SUBJECT,
            output_kind=OutputKind.SUBJECT_SILENT,
            actor_object_id=None,
            text_raw=None,
            objects=objects,
            state_delta=None,
            response_plan=dict(response_plan) if response_plan else None,
            response_statuses=tuple(dict.fromkeys(response_statuses)),
            mentioned_object_ids=mentioned_object_ids,
            source_ids=source_ids,
            occurred_at=occurred_at,
        )

    def append_internal(
        self,
        subject_id: str,
        *,
        text_raw: str | None = None,
        objects: Mapping[str, str] | None = None,
        state_delta: Mapping[str, object] | None = None,
        source_ids: Sequence[str] = (),
        mentioned_object_ids: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> ExperienceSegment:
        return self._append(
            subject_id=subject_id,
            actor_kind=ActorKind.SYSTEM,
            output_kind=OutputKind.INTERNAL,
            actor_object_id=None,
            text_raw=text_raw,
            objects=objects,
            state_delta=dict(state_delta) if state_delta else None,
            response_statuses=(),
            mentioned_object_ids=mentioned_object_ids,
            source_ids=source_ids,
            occurred_at=occurred_at,
        )

    def _append(
        self,
        *,
        subject_id: str,
        actor_kind: ActorKind,
        output_kind: OutputKind,
        actor_object_id: str | None,
        text_raw: str | None,
        objects: Mapping[str, str] | None = None,
        state_delta: Mapping[str, object] | None,
        response_statuses: Sequence[str],
        mentioned_object_ids: Sequence[str],
        source_ids: Sequence[str],
        occurred_at: datetime | None,
        response_plan: Mapping[str, object] | None = None,
    ) -> ExperienceSegment:
        space = getattr(self, '_space', None)
        source = {'space_id': space.space_id, 'run_id': space.run_id, 'run_purpose': space.run_purpose,
                  'observed_at': utc_now().isoformat()} if space else {}
        segment = ExperienceSegment(
            segment_id=new_id(),
            sequence=0,
            subject_id=subject_id,
            actor_kind=actor_kind,
            output_kind=output_kind,
            actor_object_id=actor_object_id,
            mentioned_object_ids=tuple(dict.fromkeys(mentioned_object_ids)),
            text_raw=text_raw,
            objects=dict(objects) if objects else None,
            state_delta=state_delta,
            response_plan=dict(response_plan) if response_plan else None,
            response_statuses=tuple(dict.fromkeys(response_statuses)),
            source_ids=tuple(dict.fromkeys(source_ids)),
            occurred_at=occurred_at or utc_now(),
            provenance=source,
        )
        return self._append_segment(segment)

    @_writing
    def _append_segment(self, segment: ExperienceSegment) -> ExperienceSegment:
        subject_id = segment.subject_id
        state = self._state(subject_id)
        segment = replace(segment, sequence=self.head_sequence(subject_id) + 1)
        state.segments.append(segment)
        state.pending_sequences.append(segment.sequence)
        state.dirty_segments.add(segment.sequence)
        self._after_write(subject_id)
        return segment

    @_writing
    def append_fast_exchange(
        self,
        subject_id: str,
        *,
        user_key: str = "",
        user_text: str = "",
        actor_object_id: str | None = None,
        reply_key: str = "",
        reply_text: str = "",
        objects: Mapping[str, str] | None = None,
        mentioned_object_ids: Sequence[str] = (),
        occurred_at: datetime | None = None,
    ) -> tuple[ExperienceSegment, ...]:
        """Atomically and idempotently append a fast-thinking exchange (user + confirmed reply)."""
        state = self._state(subject_id)
        space = getattr(self, "_space", None)
        provenance = (
            {
                "space_id": space.space_id,
                "run_id": space.run_id,
                "run_purpose": space.run_purpose,
                "observed_at": utc_now().isoformat(),
            }
            if space
            else {}
        )
        at = occurred_at or utc_now()
        objs = dict(objects) if objects else None
        mentioned = tuple(dict.fromkeys(mentioned_object_ids))

        to_add: list[tuple[str, ExperienceSegment]] = []
        if user_key and user_text and not self._has_fast_key(subject_id, user_key):
            to_add.append(
                (
                    user_key,
                    ExperienceSegment(
                        segment_id=new_id(),
                        sequence=0,
                        subject_id=subject_id,
                        actor_kind=ActorKind.EXTERNAL,
                        output_kind=OutputKind.EXTERNAL_INPUT,
                        actor_object_id=actor_object_id,
                        mentioned_object_ids=mentioned,
                        text_raw=user_text,
                        objects=objs,
                        state_delta=None,
                        response_plan=None,
                        response_statuses=(),
                        source_ids=(user_key,),
                        occurred_at=at,
                        provenance=provenance,
                    ),
                )
            )
        if reply_key and reply_text and not self._has_fast_key(subject_id, reply_key):
            to_add.append(
                (
                    reply_key,
                    ExperienceSegment(
                        segment_id=new_id(),
                        sequence=0,
                        subject_id=subject_id,
                        actor_kind=ActorKind.SUBJECT,
                        output_kind=OutputKind.SUBJECT_REPLY,
                        actor_object_id=None,
                        mentioned_object_ids=mentioned,
                        text_raw=reply_text,
                        objects=objs,
                        state_delta=None,
                        response_plan=None,
                        response_statuses=(),
                        source_ids=(reply_key,),
                        occurred_at=at,
                        provenance=provenance,
                    ),
                )
            )
        if not to_add:
            return ()

        prev_seg_len = len(state.segments)
        prev_pending_len = len(state.pending_sequences)
        prev_dirty_segs = set(state.dirty_segments)
        prev_fast_keys = dict(state.fast_keys)
        prev_dirty_fast = dict(state.dirty_fast_keys)
        written: list[ExperienceSegment] = []
        try:
            seq = self.head_sequence(subject_id)
            for key, seg in to_add:
                seq += 1
                assigned = replace(seg, sequence=seq)
                state.segments.append(assigned)
                state.pending_sequences.append(seq)
                state.dirty_segments.add(seq)
                state.fast_keys[key] = assigned.segment_id
                state.dirty_fast_keys[key] = assigned.segment_id
                written.append(assigned)
            self._after_write(subject_id)
        except BaseException:
            del state.segments[prev_seg_len:]
            del state.pending_sequences[prev_pending_len:]
            state.dirty_segments = prev_dirty_segs
            state.fast_keys = prev_fast_keys
            state.dirty_fast_keys = prev_dirty_fast
            raise
        return tuple(written)

    @_locked
    def current_context_view(self, subject_id: str) -> ContextViewState:
        return self._metadata(subject_id).context

    @_writing
    def apply_context_assessment(
        self,
        subject_id: str,
        assessment: ContextAssessment | None = None,
        *,
        allow_edit: bool = True,
        recall_excerpts: Sequence[tuple[str, str]] = (),
        speaker_object_id: str | None = None,
        protected_refs: Sequence[str] = (),
    ) -> ContextViewState:
        state = self._state(subject_id, for_assessment=True)
        assessment = self._coerce_assessment(assessment)
        changed = False
        focused = list(state.context.focused_refs)
        protected = set(protected_refs)
        excerpts = {
            ref: text for ref, text in state.context.recall_excerpts
        }
        for ref, text in recall_excerpts:
            if not ref:
                continue
            if excerpts.get(ref) != text:
                excerpts[ref] = text
                changed = True

        segment_refs = list(state.context.segment_refs)
        segments_by_id = {segment.segment_id: segment for segment in state.segments}

        last_applied = state.context.last_applied_sequence
        if state.pending_sequences:
            by_sequence = {segment.sequence: segment for segment in state.segments}
            for sequence in state.pending_sequences:
                segment = by_sequence.get(sequence)
                if segment is None:
                    continue
                if segment.segment_id not in segment_refs:
                    segment_refs.append(segment.segment_id)
                last_applied = max(last_applied, sequence)
            state.pending_sequences.clear()
            changed = True

        if allow_edit:
            # 删除段 / 回忆摘录（作用于合并后的完整视图；remove 与 drop_recall 合并处理）
            remove_refs = tuple(
                dict.fromkeys((*assessment.remove, *assessment.drop_recall))
            )
            for raw in remove_refs:
                if self._is_protected_ref(
                    raw, protected, speaker_object_id or state.context.speaker_object_id
                ):
                    continue
                if self._drop_excerpt(raw, excerpts):
                    changed = True
                    continue
                if raw in segments_by_id or raw in segment_refs:
                    segment_refs = [ref for ref in segment_refs if ref != raw]
                    focused = [ref for ref in focused if ref != raw]
                    changed = True
            # 聚焦（段级）
            for raw in assessment.focus:
                if raw in segments_by_id and raw not in focused:
                    focused.append(raw)
                    changed = True

        kept_speaker = speaker_object_id or state.context.speaker_object_id
        if speaker_object_id and speaker_object_id != state.context.speaker_object_id:
            changed = True

        if allow_edit:
            capped, capped_changed = self._enforce_cap(
                state, segment_refs, kept_speaker, protected
            )
            segment_refs = capped
            changed = changed or capped_changed

        if not changed:
            return state.context

        state.context = ContextViewState(
            version=state.context.version + 1,
            context_text=self._render_context(state, segment_refs, excerpts),
            segment_refs=tuple(segment_refs),
            segment_texts=tuple(
                (ref, segment.text_raw)
                for ref in segment_refs
                if (segment := segments_by_id.get(ref)) is not None
                and segment.text_raw
            ),
            recall_excerpts=tuple(excerpts.items()),
            speaker_object_id=kept_speaker,
            focused_refs=tuple(focused),
            last_applied_sequence=last_applied,
            covered_event_ids=state.context.covered_event_ids,
        )
        self._after_write(subject_id)
        return state.context

    @_writing
    def save_rewritten_context(
        self,
        subject_id: str,
        context_text: str,
        *,
        speaker_object_id: str | None = None,
        style_pack_id: str = "",
        covered_event_ids: tuple[str, ...] = (),
        through_sequence: int | None = None,
    ) -> ContextViewState:
        """保存 05 整份现场正文。空正文保留上一份；超长从尾截断（保留开头）。"""
        state = self._state(subject_id)
        old_context = state.context
        last_applied = state.context.last_applied_sequence
        covered_sequences = {seq for seq in state.pending_sequences
                             if through_sequence is None or seq <= through_sequence}
        if covered_sequences:
            last_applied = max(last_applied, max(covered_sequences))
            state.pending_sequences[:] = [seq for seq in state.pending_sequences if seq not in covered_sequences]
        kept_speaker = speaker_object_id or state.context.speaker_object_id
        text = (context_text or "").strip()
        if not text:
            if last_applied != state.context.last_applied_sequence:
                state.context = replace(
                    state.context,
                    last_applied_sequence=last_applied,
                    speaker_object_id=kept_speaker,
                )
                try:
                    self._after_write(subject_id)
                except Exception:
                    state.context = old_context
                    state.pending_sequences[:] = sorted(set(state.pending_sequences) | covered_sequences)
                    raise
            return state.context
        cap = self.active_window_chars
        if len(text) > cap:
            text = text[:cap]
        state.context = ContextViewState(
            version=state.context.version + 1,
            context_text=text,
            speaker_object_id=kept_speaker,
            last_applied_sequence=last_applied,
            style_pack_id=style_pack_id or state.context.style_pack_id,
            covered_event_ids=covered_event_ids,
        )
        try:
            self._after_write(subject_id)
        except Exception:
            state.context = old_context
            state.pending_sequences[:] = sorted(set(state.pending_sequences) | covered_sequences)
            raise
        return state.context

    @_locked
    def list_experiences(
        self,
        subject_id: str,
        *,
        after_sequence: int = 0,
    ) -> tuple[ExperienceSegment, ...]:
        rows = self._state(subject_id).segments
        begin = bisect_right(rows, after_sequence, key=lambda row: row.sequence)
        return tuple(rows[begin:])

    @_locked
    def read_experience_page(
        self, subject_id: str, *, after_sequence: int = 0, limit: int = 8,
        start: datetime | None = None, end: datetime | None = None,
        newest_first: bool = False, object_id: str | None = None,
    ) -> tuple[ExperienceSegment, ...]:
        rows = self._state(subject_id).segments
        begin = bisect_right(rows, after_sequence, key=lambda row: row.sequence)
        positions = range(begin, len(rows))
        if newest_first:
            positions = reversed(positions)
        eligible = (rows[i] for i in positions
                    if rows[i].status != SegmentStatus.ARCHIVED
                    and (object_id is None or rows[i].actor_object_id == object_id)
                    and (start is None or rows[i].occurred_at >= start)
                    and (end is None or rows[i].occurred_at < end))
        return tuple(islice(eligible, max(0, limit)))

    @_locked
    def experiences_by_ids(
        self, subject_id: str, segment_ids: Sequence[str],
    ) -> tuple[ExperienceSegment, ...]:
        wanted = dict.fromkeys(segment_ids)
        found = {row.segment_id: row for row in self._state(subject_id).segments
                 if row.segment_id in wanted and row.status != SegmentStatus.ARCHIVED}
        return tuple(found[key] for key in wanted if key in found)

    @staticmethod
    def _coerce_assessment(
        assessment: ContextAssessment | object | None,
    ) -> ContextAssessment:
        if assessment is None:
            return ContextAssessment()
        if isinstance(assessment, ContextAssessment):
            return assessment
        remove = tuple(getattr(assessment, "remove", ()) or ())
        if not remove:
            remove = tuple(getattr(assessment, "trim_refs", ()) or ())
        drop_recall = tuple(getattr(assessment, "drop_recall", ()) or ())
        focus = tuple(getattr(assessment, "focus", ()) or ())
        if not focus:
            focus = tuple(getattr(assessment, "focus_refs", ()) or ())
        return ContextAssessment(
            remove=remove,
            drop_recall=drop_recall,
            focus=focus,
        )

    @staticmethod
    def _is_protected_ref(
        raw: str,
        protected: set[str],
        speaker_object_id: str | None,
    ) -> bool:
        if raw in protected:
            return True
        if raw.startswith("object:") or raw.startswith("identity:") or raw.startswith("stance:"):
            return True
        if speaker_object_id and (
            raw == speaker_object_id or raw == f"object:{speaker_object_id}"
        ):
            return True
        return False

    @staticmethod
    def _drop_excerpt(raw: str, excerpts: dict[str, str]) -> bool:
        """按引用删除回忆摘录；命中返回 True。"""
        if raw in excerpts:
            del excerpts[raw]
            return True
        normalized = raw[7:] if raw.startswith("memory:") else raw
        if normalized:
            hits = [key for key in excerpts if key[7:] == normalized]
            for key in hits:
                del excerpts[key]
            return bool(hits)
        return False

    @staticmethod
    def _render_context(
        state: _SubjectLedgerState,
        segment_refs: Sequence[str],
        excerpts: Mapping[str, str] | None = None,
    ) -> str:
        by_id = {segment.segment_id: segment for segment in state.segments}
        parts: list[str] = []
        for ref in segment_refs:
            segment = by_id.get(ref)
            if segment is None or not segment.text_raw:
                continue
            parts.append(segment_view_text(segment))
        body = "\n".join(parts)
        if not excerpts:
            return body
        recall_block = "\n".join(
            f"[回忆 {ref}] {text}" for ref, text in excerpts.items() if text
        )
        if not recall_block:
            return body
        if body:
            return f"{body}\n{recall_block}"
        return recall_block

    def _enforce_cap(
        self,
        state: _SubjectLedgerState,
        segment_refs: Sequence[str],
        speaker_object_id: str | None,
        protected: set[str],
    ) -> tuple[list[str], bool]:
        """物理硬上限：超过 active_window_chars 时剔除最旧的非保护段。"""
        by_id = {segment.segment_id: segment for segment in state.segments}

        def is_protected(segment_id: str) -> bool:
            segment = by_id.get(segment_id)
            if segment is None:
                return True
            if segment_id in protected:
                return True
            if speaker_object_id and segment.actor_object_id == speaker_object_id:
                return True
            return False

        kept: list[str] = []
        total = 0
        dropped = 0
        for ref in reversed(segment_refs):
            segment = by_id.get(ref)
            size = len(segment.text_raw or "") if segment else 0
            if (total + size <= self.active_window_chars) or is_protected(ref):
                kept.append(ref)
                total += size
            else:
                dropped += 1
        kept.reverse()
        # 至少保留最新一段，避免视图为空
        if not kept and segment_refs:
            kept = [segment_refs[-1]]
            dropped -= 1
        return kept, dropped > 0

    @_locked
    def active_window(
        self,
        subject_id: str,
        *,
        limit_chars: int | None = None,
    ) -> tuple[ExperienceSegment, ...]:
        state = self._state(subject_id)
        start = state.cursors.get(ConsumerKind.ACTIVE_ZONE, 0)
        selected: list[ExperienceSegment] = []
        used = 0
        cap = limit_chars if limit_chars is not None else self.active_window_chars
        for segment in state.segments:
            if segment.sequence <= start:
                continue
            size = len(segment.text_raw or "")
            if used + size > cap and selected:
                break
            selected.append(segment)
            used += size
        return tuple(selected)

    @_writing
    def advance_consumer_cursor(
        self,
        subject_id: str,
        consumer: ConsumerKind,
        through_sequence: int,
    ) -> int:
        state = self._state(subject_id)
        updated = self._advance(subject_id, state, consumer, through_sequence)
        self._after_write(subject_id)
        return updated

    def _advance(self, subject_id, state, consumer, through_sequence):
        head = self.head_sequence(subject_id)
        if through_sequence > head:
            raise ValueError(
                f"cursor {through_sequence} exceeds head sequence {head}"
            )
        self._ensure_memory_cursors(subject_id, state)
        if consumer == ConsumerKind.MEMORY and self.memory_namespace:
            updated = max(state.memory_cursors[self.memory_namespace], through_sequence)
            state.memory_cursors[self.memory_namespace] = updated
            state.cursors[ConsumerKind.MEMORY] = min(state.memory_cursors.values())
            return updated
        updated = max(state.cursors.get(consumer, 0), through_sequence)
        state.cursors[consumer] = updated
        return updated

    @_locked
    def consumer_cursor(
        self,
        subject_id: str,
        consumer: ConsumerKind,
    ) -> int:
        state = self._metadata(subject_id)
        if self.memory_namespace and (
            self.memory_namespace not in state.memory_cursors
            or self.memory_initial_cursors.keys() - state.memory_cursors.keys()
        ):
            # Re-read under the write lock before bootstrapping a new generation.
            with self._write_scope():
                state = self._state(subject_id)
                if self._ensure_memory_cursors(subject_id, state):
                    self._after_write(subject_id)
        if consumer == ConsumerKind.MEMORY and self.memory_namespace:
            return state.memory_cursors[self.memory_namespace]
        return state.cursors.get(consumer, 0)

    @_locked
    def head_sequence(self, subject_id: str) -> int:
        state = self._state(subject_id)
        if not state.segments:
            return 0
        return state.segments[-1].sequence

    @_writing
    def safe_trim_point(self, subject_id: str) -> int:
        state = self._state(subject_id)
        if not self.head_sequence(subject_id):
            return 0
        if self._ensure_memory_cursors(subject_id, state):
            self._after_write(subject_id)
        return min(
            state.cursors.get(ConsumerKind.ACTIVE_ZONE, 0),
            state.cursors.get(ConsumerKind.MEMORY, 0),
            state.cursors.get(ConsumerKind.AUDIT, 0),
            *state.memory_cursors.values(),
        )

    @_writing
    def archive_before(self, subject_id: str, sequence: int) -> int:
        state = self._state(subject_id)
        archived = 0
        for index, segment in enumerate(state.segments):
            if segment.sequence >= sequence:
                break
            if segment.status != SegmentStatus.ARCHIVED:
                state.segments[index] = replace(
                    segment,
                    status=SegmentStatus.ARCHIVED,
                )
                state.dirty_segments.add(segment.sequence)
                archived += 1
        if archived:
            self._after_write(subject_id)
        return archived

    @_writing
    def register_ingest(self, batch: MemoryBatch) -> MemoryIngestLedgerEntry:
        state = self._state(batch.subject_id)
        entry = MemoryIngestLedgerEntry(
            ingest_id=new_id(),
            batch_id=batch.batch_id,
            namespace=self.memory_namespace or "",
            segments=tuple(item.segment_id for item in batch.experiences if item.segment_id),
        )
        state.ingest_entries.append(entry)
        state.dirty_ingest.add(entry.ingest_id)
        self._after_write(batch.subject_id)
        return entry

    @_writing
    def mark_ingesting(self, ingest_id: str) -> MemoryIngestLedgerEntry:
        entry = self._ledger_entry(ingest_id)
        if entry.status == "ingested":
            return entry
        updated = replace(entry, status="ingesting", attempts=entry.attempts + 1)
        self._replace_ledger(updated)
        return updated

    @_writing
    def mark_ingested(
        self,
        ingest_id: str,
        *,
        memory_event_ids: Sequence[str] = (),
        stored_marks: Mapping[str, Sequence[str]] | None = None,
    ) -> MemoryIngestLedgerEntry:
        entry = self._ledger_entry(ingest_id)
        return self._complete(entry, memory_event_ids, stored_marks)

    @_writing
    def finish_ingest(
        self,
        subject_id: str,
        ingest_id: str,
        through_sequence: int,
        *,
        memory_event_ids: Sequence[str] = (),
        stored_marks: Mapping[str, Sequence[str]] | None = None,
        failure_reason: str = "",
        warning: str = "",
    ) -> MemoryIngestLedgerEntry:
        """Advance this generation's cursor and save its receipt in one commit."""
        entry = self._ledger_entry(ingest_id)
        state = self._state(subject_id)
        if entry not in state.ingest_entries or entry.namespace != (self.memory_namespace or ""):
            raise ValueError("ingest belongs to a different subject or memory generation")
        if entry.status == "ingested":
            return entry
        previous = state.cursors.copy(), state.memory_cursors.copy()
        try:
            self._advance(subject_id, state, ConsumerKind.MEMORY, through_sequence)
            return self._complete(entry, memory_event_ids, stored_marks, failure_reason, through_sequence, warning)
        except BaseException:
            state.cursors, state.memory_cursors = previous
            raise

    def _complete(self, entry, memory_event_ids, stored_marks, failure_reason="", confirmed_through=0, warning=""):
        if entry.status == "ingested":
            return entry
        updated = replace(
            entry,
            status="failed" if failure_reason else "ingested",
            attempts=max(1, entry.attempts),
            memory_event_ids=tuple(dict.fromkeys(memory_event_ids)),
            stored_marks=dict(stored_marks or {}),
            ingested_at=None if failure_reason else utc_now(),
            reason=failure_reason or warning,
            confirmed_through=confirmed_through,
        )
        self._replace_ledger(updated)
        return updated

    @_writing
    def mark_failed(
        self,
        ingest_id: str,
        *,
        reason: str,
    ) -> MemoryIngestLedgerEntry:
        entry = self._ledger_entry(ingest_id)
        if entry.status == "ingested":
            return entry
        updated = replace(
            entry,
            status="failed",
            attempts=max(1, entry.attempts),
            reason=reason,
        )
        self._replace_ledger(updated)
        return updated

    @_locked
    def confirmed_after_failure(self, subject_id: str) -> set[str]:
        return {
            segment for entry in self._state(subject_id).ingest_entries
            if entry.status == "failed" and entry.namespace == (self.memory_namespace or "")
            for segment in entry.segments if entry.stored_marks.get(segment)
        }

    @_locked
    def unfinished_ingests(self, subject_id: str) -> tuple[MemoryIngestLedgerEntry, ...]:
        return tuple(
            entry for entry in self._state(subject_id).ingest_entries
            if entry.namespace == (self.memory_namespace or "") and entry.status in {"pending", "ingesting"}
        )

    @_locked
    def list_ingest_entries(
        self,
        subject_id: str,
    ) -> tuple[MemoryIngestLedgerEntry, ...]:
        return tuple(self._state(subject_id).ingest_entries)

    def _ledger_entry(self, ingest_id: str) -> MemoryIngestLedgerEntry:
        for state in self._states.values():
            for entry in state.ingest_entries:
                if entry.ingest_id == ingest_id:
                    return entry
        raise KeyError(ingest_id)

    def _replace_ledger(self, updated: MemoryIngestLedgerEntry) -> None:
        for subject_id, state in self._states.items():
            for index, entry in enumerate(state.ingest_entries):
                if entry.ingest_id == updated.ingest_id:
                    state.ingest_entries[index] = updated
                    state.dirty_ingest.add(updated.ingest_id)
                    try:
                        self._after_write(subject_id)
                    except BaseException:
                        state.ingest_entries[index] = entry
                        state.dirty_ingest.discard(updated.ingest_id)
                        raise
                    return
        raise KeyError(updated.ingest_id)
