"""High-level SayHelloCoordinator facade bridging perception, watches, tools, reflection, and delivery."""
from __future__ import annotations

from pathlib import Path
from time import time
from typing import Any, Sequence
from uuid import uuid4

from .delivery import DeliveryBinding, DeliverySettlement
from .models import (
    ArbitrationResult,
    AudienceContext,
    ConditionVerdict,
    DecisionTrace,
    DurationRule,
    MatterForm,
    ObservationRequest,
    ObservationSample,
    ObservationTier,
    Opportunity,
    OpportunityState,
    PrivacyLevel,
    RouteKind,
    ScopeKind,
    SourceKind,
)
from .observation import ObservationHub
from .policy import select_and_route
from .registry import SayHelloRegistry


class SayHelloCoordinator:
    """Unified proactive interaction coordinator for JShi.

    Supports both `shadow_mode=True` (Stage 1 audit/replay without altering existing
    dispatch) and live arbitration mode (Stages 2-4).
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        shadow_mode: bool = False,
        max_vlm_focuses: int = 2,
        allow_multi_confirmable: bool = False,
    ) -> None:
        self.registry = SayHelloRegistry(db_path)
        self.observations = ObservationHub(max_vlm_focuses=max_vlm_focuses)
        self.shadow_mode = bool(shadow_mode)
        self.allow_multi_confirmable = bool(allow_multi_confirmable)

    # ------------------------------------------------------------------
    # Registration helpers for the 5 proactive sources
    # ------------------------------------------------------------------

    def register_opportunity(self, opp: Opportunity, *, now: float | None = None) -> Opportunity:
        return self.registry.register(opp, now=now)

    def register_watch_opportunity(
        self,
        subject_id: str,
        *,
        watch_id: int | str,
        revision: int = 1,
        goal: str,
        summary: str = "",
        context_text: str = "",
        target_object_id: str = "",
        proposer_object_id: str = "",
        privacy: PrivacyLevel = PrivacyLevel.NORMAL,
        scope: ScopeKind = ScopeKind.SESSION,
        session_id: str = "",
        expires_at: float | None = None,
        ready: bool = True,
        needs_main_cognition: bool = False,
        urgency: int = 1,
        priority: int = 80,
        now: float | None = None,
    ) -> Opportunity:
        ref = f"W{watch_id}" if not str(watch_id).startswith("W") else str(watch_id)
        opp = Opportunity(
            opportunity_id=f"watch:{subject_id}:{ref}",
            subject_id=subject_id,
            source_kind=SourceKind.WATCH,
            source_ref=ref,
            source_version=int(revision),
            form=MatterForm.COMMITMENT,
            scope=scope,
            target_object_id=target_object_id,
            proposer_object_id=proposer_object_id,
            privacy=privacy,
            goal=goal,
            summary=summary or goal,
            context_text=context_text or goal,
            priority=priority,
            urgency=urgency,
            needs_main_cognition=needs_main_cognition,
            requires_confirmation=True,
            prunable_by_reflection=False,
            expires_at=expires_at,
            session_id=session_id,
            state=OpportunityState.ELIGIBLE if ready else OpportunityState.WAITING_EVIDENCE,
        )
        return self.registry.register(opp, now=now)

    def register_tool_opportunity(
        self,
        subject_id: str,
        *,
        task_id: str,
        version: int = 1,
        goal: str,
        summary: str = "",
        context_text: str = "",
        target_object_id: str = "",
        privacy: PrivacyLevel = PrivacyLevel.NORMAL,
        scope: ScopeKind = ScopeKind.CROSS_SESSION,
        session_id: str = "",
        expires_at: float | None = None,
        needs_main_cognition: bool = True,
        priority: int = 75,
        now: float | None = None,
    ) -> Opportunity:
        opp = Opportunity(
            opportunity_id=f"tool:{subject_id}:{task_id}",
            subject_id=subject_id,
            source_kind=SourceKind.TOOL,
            source_ref=str(task_id),
            source_version=int(version),
            form=MatterForm.COMMITMENT,
            scope=scope,
            target_object_id=target_object_id,
            privacy=privacy,
            goal=goal,
            summary=summary or goal,
            context_text=context_text or goal,
            priority=priority,
            urgency=0,
            needs_main_cognition=needs_main_cognition,
            requires_confirmation=True,
            prunable_by_reflection=False,
            expires_at=expires_at,
            session_id=session_id,
            state=OpportunityState.ELIGIBLE,
        )
        return self.registry.register(opp, now=now)

    def register_reflection_interest(
        self,
        subject_id: str,
        *,
        interest_id: str,
        version: int = 1,
        goal: str,
        summary: str = "",
        context_text: str = "",
        target_object_id: str = "",
        privacy: PrivacyLevel = PrivacyLevel.NORMAL,
        activity_score: float = 0.8,
        needs_main_cognition: bool = True,
        priority: int = 40,
        now: float | None = None,
    ) -> Opportunity:
        opp = Opportunity(
            opportunity_id=f"reflection:{subject_id}:{interest_id}",
            subject_id=subject_id,
            source_kind=SourceKind.REFLECTION,
            source_ref=str(interest_id),
            source_version=int(version),
            form=MatterForm.OPEN_INTEREST,
            scope=ScopeKind.LONG_TERM,
            target_object_id=target_object_id,
            privacy=privacy,
            goal=goal,
            summary=summary or goal,
            context_text=context_text or goal,
            priority=priority,
            urgency=0,
            needs_main_cognition=needs_main_cognition,
            requires_confirmation=False,
            prunable_by_reflection=True,
            activity_score=activity_score,
            state=OpportunityState.ELIGIBLE,
        )
        return self.registry.register(opp, now=now)

    def apply_reflection_review(
        self,
        subject_id: str,
        *,
        interest_id: str,
        action: str,
        new_activity_score: float | None = None,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        return self.registry.apply_reflection_review(
            subject_id,
            source_ref=interest_id,
            action=action,
            new_activity_score=new_activity_score,
            reason=reason,
            now=now,
        )

    # ------------------------------------------------------------------
    # Observation demands (Section 5)
    # ------------------------------------------------------------------

    def register_observation(
        self,
        request: ObservationRequest,
    ) -> None:
        self.observations.register(request)

    def record_observation_sample(
        self,
        request_id: str,
        sample: ObservationSample,
    ) -> tuple[ConditionVerdict, Any]:
        verdict, state = self.observations.record_sample(request_id, sample)
        if verdict == ConditionVerdict.SATISFIED:
            # Promote linked opportunity from WAITING_EVIDENCE to ELIGIBLE if present.
            req = self.observations._requests.get(request_id)
            if req is not None:
                opp = self.registry.get(req.opportunity_id)
                if opp is not None and opp.state == OpportunityState.WAITING_EVIDENCE:
                    self.registry.register(
                        Opportunity(
                            **{**opp.__dict__, "state": OpportunityState.ELIGIBLE, "captured_at": sample.captured_at}
                        ),
                        now=sample.captured_at,
                    )
        return verdict, state

    def has_due_observation(
        self,
        subject_id: str,
        *,
        tier: ObservationTier | None = None,
        now: float | None = None,
    ) -> bool:
        return self.observations.has_due_request(subject_id, tier=tier, now=now)

    # ------------------------------------------------------------------
    # Arbitration, visual focus bridge, delivery & restart recovery
    # ------------------------------------------------------------------

    def arbitrate(
        self,
        subject_id: str,
        scene: AudienceContext,
        *,
        extra_opportunities: Sequence[Opportunity] = (),
        claim_token: str = "",
        max_merged: int = 1,
        now: float | None = None,
    ) -> ArbitrationResult:
        ts = float(time() if now is None else now)
        persisted = self.registry.list_active(subject_id)
        by_id = {opp.opportunity_id: opp for opp in persisted}
        for extra in extra_opportunities:
            by_id[extra.opportunity_id] = extra
        pool = list(by_id.values())

        result = select_and_route(
            pool,
            scene,
            now=ts,
            max_merged=max_merged,
            allow_multi_confirmable=self.allow_multi_confirmable,
        )

        if not self.shadow_mode and claim_token and result.primary is not None:
            persisted_selected = [
                o.opportunity_id for o in result.selected_opportunities
                if o.opportunity_id in {p.opportunity_id for p in persisted}
            ]
            if persisted_selected:
                claimed = set(
                    self.registry.claim_opportunities(
                        subject_id, persisted_selected, claim_token=claim_token, now=ts
                    )
                )
                if result.primary.opportunity_id in persisted_selected and result.primary.opportunity_id not in claimed:
                    result = ArbitrationResult(
                        route=RouteKind.DEFER,
                        primary=None,
                        merged=(),
                        deferred=(
                            *result.deferred,
                            (result.primary.opportunity_id, "claim_conflict", "retry_if_valid"),
                        ),
                        dropped=result.dropped,
                        allow_waiting_ack=False,
                        reason="claim_conflict",
                    )

        trace = DecisionTrace(
            trace_id=uuid4().hex,
            subject_id=subject_id,
            session_id=scene.session_id,
            occurred_at=ts,
            channel=scene.channel,
            shadow_mode=self.shadow_mode,
            route=result.route.value,
            selected_ids=tuple(o.opportunity_id for o in result.selected_opportunities),
            merged_ids=tuple(o.opportunity_id for o in result.merged),
            deferred_reasons={oid: reason for oid, reason, _ in result.deferred},
            dropped_reasons={oid: reason for oid, reason in result.dropped},
            audience_summary={
                "visible_person_count": scene.visible_person_count,
                "identity_confirmed": scene.identity_confirmed,
                "unknown_person_present": scene.unknown_person_present,
                "user_speaking": scene.user_speaking,
                "in_call_or_side_talk": scene.in_call_or_side_talk,
            },
            outcome=result.route.value,
            reason=result.reason,
        )
        self.registry.record_trace(trace)
        return result

    def arbitrate_visual_focus(
        self,
        subject_id: str,
        focus_items: Sequence[Any],
        *,
        allow_merge: bool = True,
        session_id: str = "",
        scene_scope: tuple[Any, ...] = (),
        now: float | None = None,
    ) -> tuple[Any, str, tuple[Any, ...]]:
        """Bridge for `VisualArrival._arbitrate_focus` with explainable audit logging.

        Preserves exact `FocusItem` selection semantics while recording every arbitration
        decision into `sayhello_traces` for observability.
        """
        ts = float(time() if now is None else now)
        if not focus_items:
            return (None, "", ())

        ordered = sorted(focus_items, key=lambda c: c.priority, reverse=True)
        primary = ordered[0]
        merged: list[Any] = []
        context = primary.text
        deferred_reasons: dict[str, str] = {}

        if allow_merge and primary.kind in ("instant", "initial_greeting"):
            for cand in ordered[1:]:
                if not merged and cand.kind in ("watch", "watch_hint") and cand.summary:
                    merged.append(cand)
                    label = "【顺带一并关注的留心事项】" if cand.kind == "watch" else "【留心中待核对事项】"
                    hint_tail = (
                        "\n若时机自然，可在本次回应中顺带一起处理，不必拆成两次开口。"
                        if cand.kind == "watch"
                        else "\n该项仍在评估中；结合本次回归与条件判断，若条件已满足可顺带一起提醒，否则只正常打招呼。"
                    )
                    context = primary.text + "\n" + label + cand.summary + hint_tail
                else:
                    deferred_reasons[f"{cand.kind}:{cand.fingerprint}"] = "lower_priority_or_not_mergeable"
        else:
            for cand in ordered[1:]:
                deferred_reasons[f"{cand.kind}:{cand.fingerprint}"] = (
                    "merge_disallowed" if not allow_merge else "primary_not_mergeable"
                )

        trace = DecisionTrace(
            trace_id=uuid4().hex,
            subject_id=subject_id,
            session_id=session_id,
            occurred_at=ts,
            channel="voice",
            shadow_mode=self.shadow_mode,
            route=RouteKind.FAST.value if primary.kind in ("instant", "initial_greeting") else RouteKind.MAIN.value,
            selected_ids=(f"{primary.kind}:{primary.fingerprint}",),
            merged_ids=tuple(f"{m.kind}:{m.fingerprint}" for m in merged),
            deferred_reasons=deferred_reasons,
            audience_summary={"scene_scope": list(scene_scope), "allow_merge": allow_merge},
            outcome="visual_focus_selected",
            reason=f"primary={primary.kind}",
        )
        self.registry.record_trace(trace)
        return (primary, context, tuple(merged))

    def bind_delivery(
        self,
        delivery_id: str,
        opportunities: Sequence[Opportunity],
        *,
        segment_map: dict[str, tuple[int, ...]] | None = None,
        now: float | None = None,
    ) -> int:
        seg_map = segment_map or {}
        bindings = [
            DeliveryBinding(
                delivery_id=delivery_id,
                opportunity_id=opp.opportunity_id,
                source_kind=opp.source_kind.value,
                source_ref=opp.source_ref,
                source_version=opp.source_version,
                target_object_id=opp.target_object_id,
                segment_indices=tuple(seg_map.get(opp.opportunity_id, ())),
                required_semantic=opp.goal,
                requires_confirmation=opp.requires_confirmation,
            )
            for opp in opportunities
        ]
        return self.registry.bind_delivery(bindings, now=now)

    def settle_delivery(
        self,
        delivery_id: str,
        delivery_snapshot: dict[str, Any],
        *,
        actual_target_ids: Sequence[str] | None = None,
        now: float | None = None,
    ) -> DeliverySettlement:
        settlement = self.registry.settle_delivery(
            delivery_id,
            delivery_snapshot,
            actual_target_ids=actual_target_ids,
            now=now,
        )
        # Clean up observation requests for confirmed items.
        for item in settlement.items:
            if item.status == "confirmed":
                self.observations.remove_for_opportunity(item.opportunity_id)
        return settlement

    def reconcile_on_restart(
        self,
        subject_id: str,
        *,
        active_session_id: str = "",
        active_scene_scope: tuple[Any, ...] = (),
        now: float | None = None,
    ) -> dict[str, int]:
        self.observations.prune_expired(now=now)
        return self.registry.reconcile_on_restart(
            subject_id,
            active_session_id=active_session_id,
            active_scene_scope=active_scene_scope,
            now=now,
        )

    def explain(self, subject_id: str, opportunity_id: str | None = None, *, limit: int = 20) -> dict[str, Any]:
        if opportunity_id:
            return self.registry.explain_opportunity(subject_id, opportunity_id)
        return {
            "subject_id": subject_id,
            "active_opportunities": [o.opportunity_id for o in self.registry.list_active(subject_id)],
            "active_observations": [r.request_id for r in self.observations.active_requests(subject_id)],
            "recent_traces": self.registry.recent_traces(subject_id, limit=limit),
        }
