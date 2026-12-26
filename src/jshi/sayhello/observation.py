"""Observation demand hub and continuous/cumulative condition verification."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from math import isfinite
from time import time

from .models import (
    ConditionVerdict,
    DurationRule,
    DurationTrackerState,
    ObservationRequest,
    ObservationSample,
    ObservationTier,
    Opportunity,
    OpportunityState,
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
        previous_sample = state.last_sample_captured_at
        if not isfinite(captured) or (previous_sample is not None and captured <= previous_sample):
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

        if type(sample.evidence) is not bool:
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
            pause_exceeded = (
                state.last_negative_captured_at is not None
                and state.last_negative_captured_at > state.last_positive_captured_at
                and gap > rule.allow_brief_pause_seconds
            )
            if gap > rule.max_gap_seconds or pause_exceeded:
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
            elif previous_sample != state.last_positive_captured_at:
                # A short occlusion or allowed pause preserves supported time
                # but cannot bridge the two positive samples across it.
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
            if existing and existing.source_version > request.source_version:
                return
            if existing is None or existing.source_version != request.source_version:
                self._trackers[request.request_id] = DurationTrackerState()
            elif (
                existing.subject_id != request.subject_id
                or existing.opportunity_id != request.opportunity_id
                or existing.source_ref != request.source_ref
                or existing.target_object_id != request.target_object_id
                or existing.duration_rule != request.duration_rule
                or existing.evidence_kind != request.evidence_kind
            ):
                raise ValueError("Changing an observation's source or rule requires a new revision")
            else:
                request = replace(request, created_at=existing.created_at, last_checked_at=existing.last_checked_at)
            self._requests[request.request_id] = request

    def sync_watch(
        self, opp: Opportunity, *, trigger_kinds, condition: str = "", now: float | None = None
    ) -> None:
        """Request fresh visual material. Only field_watches decides when the watch matures."""
        ts = float(time() if now is None else now)
        if isinstance(trigger_kinds, str):
            try:
                trigger_kinds = json.loads(trigger_kinds)
            except ValueError:
                trigger_kinds = ()
        active = opp.state == OpportunityState.WAITING_EVIDENCE and not opp.is_expired(ts)
        visual = active and isinstance(trigger_kinds, (tuple, list)) and "视觉" in trigger_kinds
        with self._lock:
            for req in list(self._requests.values()):
                if req.opportunity_id != opp.opportunity_id:
                    continue
                if req.source_version > opp.source_version:
                    return
                if not active or req.source_version < opp.source_version or (
                    req.evidence_kind == "field_watch" and not visual
                ):
                    self.remove(req.request_id)
            if visual:
                self.register(ObservationRequest(
                    request_id=f"visual:{opp.opportunity_id}",
                    subject_id=opp.subject_id, opportunity_id=opp.opportunity_id,
                    source_ref=opp.source_ref, source_version=opp.source_version,
                    tier=ObservationTier.VLM_SEMANTIC, evidence_kind="field_watch",
                    focus_description=condition or opp.goal, interval_seconds=30.0,
                    created_at=ts, expires_at=opp.expires_at,
                ))

    def get(self, request_id: str) -> ObservationRequest | None:
        with self._lock:
            return self._requests.get(request_id)

    def remove(self, request_id: str, *, version: int | None = None) -> None:
        with self._lock:
            req = self._requests.get(request_id)
            if req is None or version is not None and req.source_version != version:
                return
            self._requests.pop(request_id, None)
            self._trackers.pop(request_id, None)

    def remove_for_opportunity(self, opportunity_id: str, *, version: int | None = None) -> int:
        with self._lock:
            targets = [
                rid for rid, req in self._requests.items()
                if req.opportunity_id == opportunity_id and (version is None or req.source_version == version)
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
            items.sort(key=lambda r: (not r.is_due(ts), r.last_checked_at, r.interval_seconds, r.created_at))
            if tier == ObservationTier.VLM_SEMANTIC:
                return items[: self._max_vlm_focuses]
            return items

    def has_due_request(
        self,
        subject_id: str,
        *,
        tier: ObservationTier | None = None,
        include_presence: bool = True,
        now: float | None = None,
    ) -> bool:
        ts = float(time() if now is None else now)
        for req in self.active_requests(subject_id, tier=tier, now=ts):
            if req.is_due(ts) and (include_presence or req.evidence_kind != "presence"):
                return True
        return False

    def mark_checked(self, request_id: str, checked_at: float | None = None) -> None:
        ts = float(time() if checked_at is None else checked_at)
        with self._lock:
            req = self._requests.get(request_id)
            if req is not None and ts > req.last_checked_at:
                self._requests[request_id] = replace(req, last_checked_at=ts)

    def record_sample(
        self,
        request_id: str,
        sample: ObservationSample,
        *,
        expected: ObservationRequest | None = None,
    ) -> tuple[ConditionVerdict, DurationTrackerState | None]:
        with self._lock:
            req = self._requests.get(request_id)
            if req is None or (
                expected is not None and expected.source_version != req.source_version
            ) or (
                sample.source_version is not None and sample.source_version != req.source_version
            ):
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, None
            if not isfinite(sample.captured_at):
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, None
            if req.is_expired(sample.captured_at):
                self.remove(request_id)
                return ConditionVerdict.UNSATISFIED, None

            state = self._trackers[request_id]
            if (sample.frame_id and sample.frame_id in state.seen_frame_ids) or (
                state.last_sample_captured_at is not None and sample.captured_at <= state.last_sample_captured_at
            ):
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, state
            if req.evidence_kind == "field_watch":
                # A fresh frame satisfies the sampling demand, never the business condition.
                if sample.captured_at >= req.created_at and req.is_due(sample.captured_at):
                    self.mark_checked(request_id, sample.captured_at)
                return ConditionVerdict.INSUFFICIENT_EVIDENCE, None

            self.mark_checked(request_id, sample.captured_at)
            if req.required_target and (
                not sample.identity_confirmed or req.required_target != sample.target_object_id
            ):
                sample = replace(sample, evidence=None, note="target_identity_unconfirmed")
            rule = req.duration_rule or DurationRule(target_seconds=0)
            verdict = DurationConditionEvaluator.update(state, rule, sample)
            return verdict, state if req.duration_rule else None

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
