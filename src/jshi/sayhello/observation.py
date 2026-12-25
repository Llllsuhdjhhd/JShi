"""Observation demand hub and continuous/cumulative condition verification."""
from __future__ import annotations

import threading
from time import time

from .models import (
    ConditionVerdict,
    DurationRule,
    DurationTrackerState,
    ObservationRequest,
    ObservationSample,
    ObservationTier,
)


class DurationConditionEvaluator:
    """Evaluates continuous or cumulative duration conditions strictly on capture time.

    Key invariants from SayHello design (Section 5):
    - Uses original `captured_at`, never wall-clock recognition arrival time.
    - Deduplicates repeated frame IDs and rejects non-advancing timestamps so
      re-delivered descriptions cannot inflate duration.
    - Distinguishes `continuous` vs `cumulative`, and `UNSATISFIED` vs
      `INSUFFICIENT_EVIDENCE` (occlusion / dropout / unconfirmed identity).
    """

    @staticmethod
    def update(
        state: DurationTrackerState,
        rule: DurationRule,
        sample: ObservationSample,
    ) -> ConditionVerdict:
        if sample.frame_id and sample.frame_id in state.seen_frame_ids:
            state.reason = "duplicate_frame_ignored"
            return state.verdict

        captured = float(sample.captured_at)
        if state.last_sample_captured_at is not None and captured <= state.last_sample_captured_at:
            state.reason = "stale_or_non_monotonic_capture"
            return state.verdict

        if sample.frame_id:
            state.seen_frame_ids.append(sample.frame_id)
            if len(state.seen_frame_ids) > 128:
                del state.seen_frame_ids[:-128]
        state.last_sample_captured_at = captured

        # Identity guard: if a specific target is required, unconfirmed/wrong person is insufficient evidence.
        if rule.require_target_object_id:
            if not sample.identity_confirmed or sample.target_object_id != rule.require_target_object_id:
                return DurationConditionEvaluator._handle_insufficient(
                    state, rule, captured, "target_identity_unconfirmed"
                )

        if sample.evidence is None:
            return DurationConditionEvaluator._handle_insufficient(
                state, rule, captured, sample.note or "evidence_occluded_or_uncertain"
            )

        if sample.evidence is False:
            if rule.mode == "continuous":
                if (
                    rule.allow_brief_pause_seconds > 0
                    and state.last_positive_captured_at is not None
                    and (captured - state.last_positive_captured_at) <= rule.allow_brief_pause_seconds
                ):
                    state.last_negative_captured_at = captured
                    state.verdict = ConditionVerdict.UNSATISFIED
                    state.reason = "within_brief_pause_grace"
                    return state.verdict
                # Explicit stop resets strict continuous interval.
                state.accumulated_seconds = 0.0
                state.interval_start_at = None
                state.last_positive_captured_at = None
                state.last_negative_captured_at = captured
                state.verdict = ConditionVerdict.UNSATISFIED
                state.reason = "explicitly_stopped_reset"
                return state.verdict
            # Cumulative mode: pause accumulation without erasing prior supported intervals.
            state.interval_start_at = None
            state.last_positive_captured_at = None
            state.last_negative_captured_at = captured
            state.verdict = (
                ConditionVerdict.SATISFIED
                if state.accumulated_seconds >= rule.target_seconds
                else ConditionVerdict.UNSATISFIED
            )
            state.reason = "cumulative_paused_on_negative"
            return state.verdict

        # Positive evidence (sample.evidence is True)
        if state.last_positive_captured_at is None:
            state.interval_start_at = captured
            state.last_positive_captured_at = captured
        else:
            gap = captured - state.last_positive_captured_at
            if gap > rule.max_gap_seconds:
                if rule.mode == "continuous":
                    # Gap exceeded allowed window: cannot prove continuous duration across gap.
                    state.accumulated_seconds = 0.0
                    state.interval_start_at = captured
                    state.last_positive_captured_at = captured
                    state.verdict = ConditionVerdict.UNSATISFIED
                    state.reason = "gap_exceeded_continuous_reset"
                    return state.verdict
                # Cumulative: do not count the missing gap, start a fresh supported sub-interval.
                state.interval_start_at = captured
                state.last_positive_captured_at = captured
            else:
                state.accumulated_seconds += gap
                state.last_positive_captured_at = captured

        if state.accumulated_seconds >= rule.target_seconds:
            state.verdict = ConditionVerdict.SATISFIED
            state.reason = "duration_target_reached"
        else:
            state.verdict = ConditionVerdict.UNSATISFIED
            state.reason = "duration_accumulating"
        return state.verdict

    @staticmethod
    def _handle_insufficient(
        state: DurationTrackerState,
        rule: DurationRule,
        captured: float,
        reason: str,
    ) -> ConditionVerdict:
        if state.last_positive_captured_at is not None:
            gap = captured - state.last_positive_captured_at
            if gap > rule.max_gap_seconds:
                if rule.mode == "continuous":
                    state.accumulated_seconds = 0.0
                    state.interval_start_at = None
                    state.last_positive_captured_at = None
                else:
                    state.interval_start_at = None
                    state.last_positive_captured_at = None
        state.verdict = ConditionVerdict.INSUFFICIENT_EVIDENCE
        state.reason = reason
        return state.verdict


class ObservationHub:
    """Coordinates budgeted observation demands between SayHello and vision/audio."""

    def __init__(self, *, max_vlm_focuses: int = 2) -> None:
        self._lock = threading.RLock()
        self._max_vlm_focuses = max(1, int(max_vlm_focuses))
        self._requests: dict[str, ObservationRequest] = {}
        self._trackers: dict[str, DurationTrackerState] = {}

    def register(self, request: ObservationRequest) -> None:
        with self._lock:
            existing = self._requests.get(request.request_id)
            if existing is None or existing.source_version != request.source_version:
                self._trackers[request.request_id] = DurationTrackerState()
            self._requests[request.request_id] = request

    def remove(self, request_id: str) -> None:
        with self._lock:
            self._requests.pop(request_id, None)
            self._trackers.pop(request_id, None)

    def remove_for_opportunity(self, opportunity_id: str) -> int:
        with self._lock:
            targets = [
                rid for rid, req in self._requests.items()
                if req.opportunity_id == opportunity_id
            ]
            for rid in targets:
                self._requests.pop(rid, None)
                self._trackers.pop(rid, None)
            return len(targets)

    def prune_expired(self, now: float | None = None) -> int:
        ts = float(time() if now is None else now)
        with self._lock:
            expired = [rid for rid, req in self._requests.items() if req.is_expired(ts)]
            for rid in expired:
                self._requests.pop(rid, None)
                self._trackers.pop(rid, None)
            return len(expired)

    def active_requests(
        self,
        subject_id: str,
        *,
        tier: ObservationTier | None = None,
        now: float | None = None,
    ) -> list[ObservationRequest]:
        ts = float(time() if now is None else now)
        with self._lock:
            self.prune_expired(ts)
            items = [
                req for req in self._requests.values()
                if req.subject_id == subject_id and (tier is None or req.tier == tier)
            ]
            items.sort(key=lambda r: (r.interval_seconds, r.created_at))
            if tier == ObservationTier.VLM_SEMANTIC:
                return items[: self._max_vlm_focuses]
            return items

    def has_due_request(
        self,
        subject_id: str,
        *,
        tier: ObservationTier | None = None,
        now: float | None = None,
    ) -> bool:
        ts = float(time() if now is None else now)
        for req in self.active_requests(subject_id, tier=tier, now=ts):
            if req.is_due(ts):
                return True
        return False

    def mark_checked(self, request_id: str, checked_at: float | None = None) -> None:
        ts = float(time() if checked_at is None else checked_at)
        with self._lock:
            req = self._requests.get(request_id)
            if req is not None:
                self._requests[request_id] = ObservationRequest(
                    request_id=req.request_id,
                    subject_id=req.subject_id,
                    opportunity_id=req.opportunity_id,
                    source_ref=req.source_ref,
                    source_version=req.source_version,
                    tier=req.tier,
                    target_object_id=req.target_object_id,
                    focus_description=req.focus_description,
                    interval_seconds=req.interval_seconds,
                    expires_at=req.expires_at,
                    duration_rule=req.duration_rule,
                    created_at=req.created_at,
                    last_checked_at=ts,
                )

    def record_sample(
        self,
        request_id: str,
        sample: ObservationSample,
    ) -> tuple[ConditionVerdict, DurationTrackerState | None]:
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, None
            if req.is_expired(sample.captured_at):
                self.remove(request_id)
                return ConditionVerdict.UNSATISFIED, None
            self.mark_checked(request_id, sample.captured_at)
            if req.duration_rule is None:
                if sample.evidence is True:
                    return ConditionVerdict.SATISFIED, None
                if sample.evidence is False:
                    return ConditionVerdict.UNSATISFIED, None
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, None
            state = self._trackers.setdefault(request_id, DurationTrackerState())
            verdict = DurationConditionEvaluator.update(state, req.duration_rule, sample)
            return verdict, state

    def vlm_focus_hints(self, subject_id: str, *, now: float | None = None) -> list[str]:
        """Bounded, deduplicated semantic hints for VLM quick-look without overloading prompts."""
        reqs = self.active_requests(subject_id, tier=ObservationTier.VLM_SEMANTIC, now=now)
        seen: set[str] = set()
        hints: list[str] = []
        for req in reqs:
            text = (req.focus_description or "").strip()
            if text and text not in seen:
                seen.add(text)
                hints.append(text)
        return hints[: self._max_vlm_focuses]
