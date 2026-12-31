"""High-level SayHelloCoordinator facade bridging perception, watches, tools, reflection, and delivery."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from time import time
from typing import Any, Sequence
from uuid import uuid4

from .delivery import DeliveryBinding, DeliverySettlement, ITEM_CONFIRMED, ITEM_PROMPTED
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
        resolution_reason: str = "",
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
            state=(OpportunityState.RESOLVED if resolution_reason else
                   OpportunityState.ELIGIBLE if ready else OpportunityState.WAITING_EVIDENCE),
            resolution_reason=resolution_reason,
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
        opp = self.registry.get(request.opportunity_id)
        if opp is not None and (
            opp.subject_id != request.subject_id or opp.source_ref != request.source_ref
            or opp.source_version != request.source_version
            or opp.state == OpportunityState.RESOLVED
        ):
            return
        self.observations.register(request)

    def record_observation_sample(
        self,
        request_id: str,
        sample: ObservationSample,
    ) -> tuple[ConditionVerdict, Any]:
        req = self.observations.get(request_id)
        if req is None:
            return ConditionVerdict.INSUFFICIENT_EVIDENCE, None
        verdict, state, _ = self._record_sample(req, sample, now=sample.captured_at)
        return verdict, state

    def _record_sample(
        self, req: ObservationRequest, sample: ObservationSample, *, now: float
    ) -> tuple[ConditionVerdict, Any, Opportunity | None]:
        verdict, state = self.observations.record_sample(req.request_id, sample, expected=req)
        if verdict != ConditionVerdict.SATISFIED:
            return verdict, state, None
        promoted = self.registry.promote_observation(req, sample.captured_at, now=now)
        if promoted is None:
            self.observations.remove(req.request_id, version=req.source_version)
            return ConditionVerdict.INSUFFICIENT_EVIDENCE, state, None
        self.observations.remove_for_opportunity(req.opportunity_id, version=req.source_version)
        return verdict, state, promoted

    def has_due_observation(
        self,
        subject_id: str,
        *,
        tier: ObservationTier | None = None,
        include_presence: bool = True,
        now: float | None = None,
    ) -> bool:
        return self.observations.has_due_request(subject_id, tier=tier, include_presence=include_presence, now=now)

    # ------------------------------------------------------------------
    # Arbitration, visual focus bridge, delivery & restart recovery
    # ------------------------------------------------------------------

    def arbitrate(
        self,
        subject_id: str,
        scene: AudienceContext,
        *,
        extra_opportunities: Sequence[Opportunity] = (),
        include_registered: bool = True,
        merge_filter=None,
        claim_token: str = "",
        max_merged: int = 1,
        now: float | None = None,
    ) -> ArbitrationResult:
        ts = float(time() if now is None else now)
        persisted = self.registry.list_active(subject_id) if include_registered or claim_token else ()
        by_id = {opp.opportunity_id: opp for opp in persisted} if include_registered else {}
        for extra in extra_opportunities:
            if extra.subject_id == subject_id:
                by_id.setdefault(extra.opportunity_id, extra)
        pool = list(by_id.values())

        result = select_and_route(
            pool,
            scene,
            now=ts,
            max_merged=max_merged,
            merge_filter=merge_filter,
            allow_multi_confirmable=self.allow_multi_confirmable,
        )

        if not self.shadow_mode and claim_token and result.primary is not None:
            persisted_ids = {p.opportunity_id for p in persisted}
            persisted_selected = {
                o.opportunity_id: o.source_version for o in result.selected_opportunities
                if o.opportunity_id in persisted_ids
            }
            if persisted_selected:
                claimed = self.registry.claim_opportunities(
                    subject_id, list(persisted_selected), claim_token=claim_token,
                    expected_versions=persisted_selected, now=ts,
                )
                if len(claimed) != len(persisted_selected):
                    result = ArbitrationResult(
                        route=RouteKind.DEFER,
                        primary=None,
                        merged=(),
                        deferred=(
                            *result.deferred,
                            *((o.opportunity_id, "claim_conflict", "retry_if_valid")
                              for o in result.selected_opportunities),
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
        audience: AudienceContext | None = None,
        now: float | None = None,
    ) -> tuple[Any, str, tuple[Any, ...]]:
        """Rank the actual visual cues. Other sources need their own deliverable payloads.

        A field watch and its registry projection are ONE candidate. The visual cue
        supplies wording, never an alternative identity, version or privacy policy.
        """
        from .visual import compose_focus, question_ref, visual_opportunity

        if not focus_items:
            return None, "", ()
        ts = float(time() if now is None else now)
        scene = audience or AudienceContext(session_id=session_id, scene_scope=tuple(scene_scope))
        if session_id or scene_scope:
            scene = replace(scene, session_id=session_id or scene.session_id,
                            scene_scope=tuple(scene_scope) or scene.scene_scope)
        items = {}
        pool = []
        for idx, item in enumerate(focus_items):
            raw = item.raw if isinstance(getattr(item, "raw", None), dict) else {}
            if item.kind == "question" and (ref := question_ref(raw)):
                # The first read after process restart may precede a new organizer commit.
                # An inferred place question has no fact row, so register its actual view.
                current = self.registry.get(f"field_q:{subject_id}:{ref}")
                if raw.get("inferred") or not current or int(raw.get("version") or 1) > current.source_version:
                    self.sync_field_question(subject_id, scene.session_id, raw, now=ts)
            opp = visual_opportunity(self.registry, subject_id, item, idx, scene, ts)
            if opp is not None and opp.opportunity_id not in items:
                pool.append(opp)
                items[opp.opportunity_id] = item

        def can_compose(primary, other):
            companion = items[other.opportunity_id]
            return (primary.form == MatterForm.INSTANT and companion.kind == "watch"
                    and bool(companion.summary))

        arb = self.arbitrate(
            subject_id, scene, extra_opportunities=pool, include_registered=False,
            max_merged=int(allow_merge), merge_filter=can_compose, now=ts,
        )
        if self.shadow_mode:
            return compose_focus(sorted(focus_items, key=lambda c: c.priority, reverse=True), allow_merge)
        if arb.primary is None or arb.route in (RouteKind.QUIET, RouteKind.DEFER):
            return None, "", ()
        selected = arb.selected_opportunities
        primary, context, merged = compose_focus([items[o.opportunity_id] for o in selected], allow_merge)
        if hasattr(primary, "opportunities"):
            primary = replace(primary, route=arb.route.value, opportunities=selected)
        return primary, context, merged

    def choose_notices(
        self, subject_id: str, scene: AudienceContext, owner: str, task_ids: Sequence[str],
        *, contact: Sequence[Opportunity] = (), now: float | None = None,
    ) -> tuple[str, ...]:
        """Only claimed tool results may compete with a ready, deliverable visual cue.

        The caller owns the tool-service lease and releases any unselected tasks.
        A visual cue already has its final wording, so the two channels cannot merge.
        """
        if not task_ids:
            return ()
        candidates = []
        for task_id in task_ids:
            oid = f"tool:{subject_id}:{task_id}"
            opp = self.registry.get(oid)
            if opp is None:
                # Planning errors and older notices may predate the result listener.
                opp = Opportunity(
                    oid, subject_id, SourceKind.TOOL, task_id,
                    form=MatterForm.COMMITMENT, scope=ScopeKind.CROSS_SESSION,
                    priority=75, needs_main_cognition=True, requires_confirmation=True,
                    target_object_id=owner, privacy=PrivacyLevel.NORMAL,
                )
            if opp.target_object_id and opp.target_object_id != owner:
                continue
            candidates.append(replace(opp, target_object_id=owner))
        result = self.arbitrate(
            subject_id, scene, extra_opportunities=[*candidates, *contact[:1]],
            include_registered=False, max_merged=0, now=now,
        )
        if self.shadow_mode:
            return tuple(task_ids)
        winner = result.primary
        if winner and winner.source_kind == SourceKind.TOOL:
            return (winner.source_ref,)
        return ()

    def visual_current(
        self, subject_id: str, opportunities: Sequence[Opportunity], scene: AudienceContext,
        *, now: float | None = None,
    ) -> bool:
        """Recheck a queued bundle before forwarding any of its original wording."""
        from .policy import evaluate_opportunity
        ts = time() if now is None else now
        for item in opportunities:
            if item.subject_id != subject_id:
                return False
            if item.source_kind == SourceKind.WATCH:
                current = self.registry.get(item.opportunity_id)
                if current is None or current.source_version != item.source_version:
                    return False
                # Keep the unique profile ID resolved from this revision's owner.
                item = replace(current, target_object_id=item.target_object_id or current.target_object_id)
            elif item.source_kind == SourceKind.FIELD and item.opportunity_id.startswith("field_q:"):
                from .visual import question_link
                if not self.field_question_current(subject_id, question_link(item), scene, now=ts):
                    return False
                continue
            if evaluate_opportunity(item, scene, now=ts)[0] != "eligible":
                return False
        return True

    def field_question_current(self, subject, link, scene, *, now=None):
        from .policy import evaluate_opportunity
        current = self.registry.get(f"field_q:{subject}:{link['ref']}")
        if (not current or current.subject_id != subject or current.source_version != link['version']
                or current.session_id != link['session'] or current.session_id != scene.session_id
                or current.target_object_id and current.target_object_id != link['target']):
            return False
        # An untargeted spoken question still needs a listener. Explicit
        # absence and expiry both clear the visual audience.
        if (scene.channel == 'voice' and not link['target'] and not scene.visible_person_count
                and not scene.unknown_person_present and not (scene.identity_confirmed and scene.identified_object_ids)):
            return False
        # The view may further restrict a generic question to the current speaker.
        current = replace(current, target_object_id=link['target'])
        return evaluate_opportunity(current, scene, now=time() if now is None else now)[0] == "eligible"

    def bind_delivery(
        self,
        delivery_id: str,
        opportunities: Sequence[Opportunity],
        *,
        segment_map: dict[str, tuple[int, ...]] | None = None,
        expected_text: str = "",
        claim_token: str = "",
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
                required_semantic=expected_text or opp.goal,
                requires_confirmation=opp.requires_confirmation,
            )
            for opp in opportunities
        ]
        return self.registry.bind_delivery(bindings, claim_token=claim_token, now=now)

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
        # Both proactive delivery and a later prompted greeting end observation.
        for item in settlement.items:
            if item.status in (ITEM_CONFIRMED, ITEM_PROMPTED):
                self.observations.remove_for_opportunity(item.opportunity_id, version=item.source_version)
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
            "shadow_mode": self.shadow_mode,
            "active_opportunities": [o.opportunity_id for o in self.registry.list_active(subject_id)],
            "active_observations": [r.request_id for r in self.observations.active_requests(subject_id)],
            "recent_traces": self.registry.recent_traces(subject_id, limit=limit),
        }

    # ------------------------------------------------------------------
    # Live Runtime Bridges (Watches, Tools, Delivery, Web Display, Vision)
    # ------------------------------------------------------------------

    def sync_watch_row(
        self,
        subject_id: str,
        session_id: str,
        row: Any,
        *,
        now: float | None = None,
    ) -> Opportunity | None:
        """Synchronize a `field_watches` row into SayHello's registry."""
        if not subject_id or row is None:
            return None
        get = row.get if isinstance(row, dict) else (lambda k, d=None: row[k] if k in row.keys() else d)
        watch_id = get("id")
        if watch_id is None:
            return None
        source_ref = str(watch_id) if str(watch_id).startswith("W") else f"W{watch_id}"
        status = str(get("status", "") or "")
        version = int(get("revision", 1) or 1)
        # Record terminal rows through the same atomic version check as active
        # ones. Even a cancellation arriving before its original row is durable.
        closed = status in ("已兑现", "已补说", "已取消", "已过期", "done", "cancelled", "expired")
        # Match real field_watches.READY ('待兑现') as well as test aliases.
        ready = status in ("待兑现", "已成熟", "ready")
        goal = str(get("goal", "") or get("condition", "") or source_ref)
        owner = str(get("owner", "") or "")
        expires_at = get("expires_at")
        opp = self.register_watch_opportunity(
            subject_id=subject_id,
            watch_id=source_ref,
            goal=goal,
            target_object_id=owner,
            revision=version,
            expires_at=float(expires_at) if expires_at else None,
            ready=ready,
            resolution_reason=f"watch_{status}" if closed else "",
            session_id=session_id or "",
            now=now,
        )
        if opp.source_version == version:
            self.observations.sync_watch(
                opp, trigger_kinds=get("trigger_kinds"), condition=get("condition", ""), now=now,
            )
        return opp

    def sync_field_question(
        self,
        subject_id: str,
        session_id: str,
        row: Any,
        *,
        now: float | None = None,
    ) -> Opportunity | None:
        """Synchronize an Environment Field question into SayHello's registry.

        Two-state separation:
        - SayHello tracks whether the question was spoken and whether the user replied.
        - Environment Field owns whether the underlying ambiguity is actually solved and
          closes this opportunity (including spontaneous user statements before asking).
        """
        if not subject_id or row is None:
            return None
        get = row.get if isinstance(row, dict) else (lambda k, d=None: row[k] if k in row.keys() else d)
        qid = get("id")
        if qid is None:
            return None
        source_ref = str(qid) if str(qid).startswith("Q") else f"Q{qid}"
        active = bool(get("active", 1))
        q_state = str(get("question_state", "") or "")
        closed = (not active) or q_state == "已解决"
        version = int(get("version", 1) or 1)
        text = str(get("text", "") or "").strip()
        target = get("target_object_id") or ""
        meta = {}
        if get("inferred"):
            offer = get("place_offer") or {}
            if not offer.get("segment") or not offer.get("target"):
                return None
            version = int(offer["target"])
            meta = dict(segment=offer["segment"], target=version,
                        visit=offer["context"].get("visit"))
        raw_details = get("details")
        if isinstance(raw_details, str) and raw_details.strip():
            try:
                import json as _json
                parsed = _json.loads(raw_details)
                if isinstance(parsed, dict):
                    target = str(parsed.get("空间核对") or target).strip()
            except ValueError:
                pass
        opp = Opportunity(
            opportunity_id=f"field_q:{subject_id}:{source_ref}",
            subject_id=subject_id,
            source_kind=SourceKind.FIELD,
            source_ref=source_ref,
            source_version=version,
            form=MatterForm.COMMITMENT,
            scope=ScopeKind.SESSION,
            session_id=session_id or "",
            target_object_id=target,
            privacy=PrivacyLevel.NORMAL,
            goal=(text or source_ref)[:160],
            summary=(text or source_ref)[:240],
            context_text=text or source_ref,
            priority=50,
            urgency=0,
            needs_main_cognition=False,
            requires_confirmation=False,
            state=OpportunityState.RESOLVED if closed else OpportunityState.ELIGIBLE,
            resolution_reason="field_resolved" if closed else "",
            meta=meta,
        )
        return self.registry.register(opp, now=now)

    def resolve_field_questions(
        self,
        subject_id: str,
        question_ids: Sequence[int | str],
        *,
        reason: str = "field_resolved",
        now: float | None = None,
    ) -> int:
        """Cancel/close SayHello question opportunities once Environment Field solves or retires them."""
        if not subject_id or not question_ids:
            return 0
        closed = 0
        for qid in question_ids:
            ref = str(qid) if str(qid).startswith("Q") else f"Q{qid}"
            if self.registry.withdraw(subject_id, SourceKind.FIELD, ref, reason=reason, now=now):
                closed += 1
        return closed

    def note_field_question_played(self, subject_id, link, delivery_id, *, now):
        if not self.registry.record_field_receipt(subject_id, link, delivery_id, now=now):
            return False
        self.registry.record_trace(DecisionTrace(
            trace_id=uuid4().hex, subject_id=subject_id, session_id=link["session"], occurred_at=now,
            channel="field_question_playback", shadow_mode=self.shadow_mode, route=RouteKind.QUIET.value,
            selected_ids=(f"field_q:{subject_id}:{link['ref']}",), delivery_id=delivery_id,
            outcome="played", reason="field_question_played",
        ))
        return True

    def note_field_question_reply(
        self,
        subject_id: str,
        question_id: int | str,
        *,
        session_id: str = "",
        reply_ref: str = "",
        link: dict | None = None,
        delivery_id: str = "",
        speaker: str = "",
        now: float | None = None,
    ) -> bool:
        """Record that SayHello routed a user reply to a spoken field question.

        Does NOT resolve the opportunity: Environment Field independently decides whether
        the user's reply actually solved the underlying ambiguity (e.g. "你猜猜看" does not).
        """
        if not subject_id or not question_id:
            return False
        ref = str(question_id) if str(question_id).startswith("Q") else f"Q{question_id}"
        oid = f"field_q:{subject_id}:{ref}"
        ts = float(time() if now is None else now)
        if link is not None:
            if (not reply_ref or link["ref"] != ref or link["session"] != session_id
                    or not self.registry.record_field_receipt(
                        subject_id, link, delivery_id, now=ts, reply_ref=reply_ref, speaker=speaker)):
                return False
        else:
            # A legacy notification without a delivery token is audit-only.
            existing = self.registry.get(oid)
            if (not existing or existing.state == OpportunityState.RESOLVED
                    or session_id and existing.session_id != session_id):
                return False
        trace = DecisionTrace(
            trace_id=uuid4().hex[:12],
            subject_id=subject_id,
            session_id=session_id,
            occurred_at=ts,
            channel="field_question_reply",
            delivery_id=delivery_id,
            outcome="replied" if link is not None else "unverified",
            shadow_mode=self.shadow_mode,
            route=RouteKind.QUIET.value,
            selected_ids=(oid,),
            reason=f"field_question_replied:{reply_ref}" if reply_ref else "field_question_replied",
        )
        self.registry.record_trace(trace)
        return True

    @staticmethod
    def tool_result_version(record: Any) -> int:
        """A task can receive several results. HangStore assigns a monotonic position to each."""
        positions = getattr(record, "result_positions", None) or {}
        return max((int(pos) for pos in positions.values()), default=int(
            getattr(record, "revision", None) or getattr(record, "version", None) or 1
        ))

    def note_tool_result(self, record: Any, items: Sequence[Any] = ()) -> Opportunity | None:
        """Bound-method listener compatible with `hang_store.add_result_listener` (`WeakMethod`)."""
        try:
            subject_id = getattr(record, "subject_id", "") or ""
            if not subject_id:
                return None
            task_id = str(
                getattr(record, "task_id", "")
                or getattr(record, "hang_id", "")
                or getattr(record, "request_id", "")
                or getattr(record, "id", "")
                or ""
            )
            if not task_id:
                return None
            object_id = str(getattr(record, "object_id", "") or getattr(record, "target_object_id", "") or "")
            summary = str(getattr(record, "summary", "") or getattr(record, "goal", "") or "")
            if not summary and items:
                first = items[0]
                summary = str(
                    (first.get("text") if isinstance(first, dict) else getattr(first, "text", ""))
                    or (first.get("summary") if isinstance(first, dict) else getattr(first, "summary", ""))
                    or ""
                )
            if not summary:
                summary = f"工具任务 {task_id} 已有结果"
            version = self.tool_result_version(record)
            return self.register_tool_opportunity(
                subject_id=subject_id,
                task_id=task_id,
                goal=summary[:240],
                target_object_id=object_id,
                version=version,
            )
        except Exception:
            return None

    def bind_turn_delivery(
        self,
        subject_id: str,
        delivery_id: str,
        items: Sequence[Any],
        *,
        watch_refs: dict[int, int] | None = None,
        tool_refs: dict[str, int] | None = None,
        segment_matters: Sequence[Sequence[str]] = (),
        now: float | None = None,
    ) -> int:
        """Bind proven segments only, retaining the source versions seen by cognition."""
        if not subject_id or not delivery_id:
            return 0
        if not segment_matters:
            from jshi.voice.delivery import sentences
            segment_matters = tuple(
                getattr(item, "matter_ids", ()) for item in items
                for _ in sentences(item.text)
            )
        opportunities = {}
        segments = {}
        for index, tokens in enumerate(segment_matters):
            for token in dict.fromkeys(tokens):
                token = str(token or "").strip()
                if not token:
                    continue
                opp = self.registry.get(token)
                if opp is None:
                    ref = f"W{token}" if token.isdigit() else token
                    opp = self.registry.get_by_source(subject_id, SourceKind.WATCH, ref)
                if opp is None or opp.subject_id != subject_id:
                    continue
                if opp.source_kind == SourceKind.WATCH and watch_refs is not None:
                    wid = opp.source_ref.removeprefix("W")
                    if not wid.isdigit() or watch_refs.get(int(wid)) != opp.source_version:
                        continue
                if opp.source_kind == SourceKind.TOOL and tool_refs is not None:
                    if tool_refs.get(opp.source_ref) != opp.source_version:
                        continue
                opportunities[opp.opportunity_id] = opp
                segments.setdefault(opp.opportunity_id, set()).add(index)
        if not opportunities:
            return 0
        return self.bind_delivery(
            delivery_id, tuple(opportunities.values()),
            segment_map={k: tuple(sorted(v)) for k, v in segments.items()}, now=now,
        )

    def settle_web_display(
        self,
        delivery_id: str,
        displayed_text: str,
        *,
        target_object_id: str = "",
        now: float | None = None,
    ) -> DeliverySettlement:
        """A page acknowledges a single displayed block with its server-side recipient."""
        snapshot = {
            "reply_id": delivery_id,
            "state": "completed",
            "completed": [0] if displayed_text else [],
            "played_text": displayed_text or "",
            "segment_texts": [displayed_text or ""],
        }
        return self.settle_delivery(
            delivery_id, snapshot,
            actual_target_ids=(target_object_id,) if target_object_id else (), now=now,
        )

    def record_vision_observation(
        self,
        subject_id: str,
        *,
        frame_id: str,
        captured_at: float,
        description: str,
        detections: Sequence[Any] = (),
        scene_relation: str = "unknown",
        confirmed_object_ids: Sequence[str] = (),
        structured_verdicts: dict[str, tuple[bool | None, str]] | None = None,
        requests: Sequence[ObservationRequest] | None = None,
        now: float | None = None,
    ) -> list[Opportunity]:
        """Feed structured vision observation evidence into active observation demands.

        Never uses naive substring matching on raw descriptions (which fails on negations
        like '桌上没有手机') and never fabricates `identity_confirmed` without explicit
        identity confirmation evidence.
        """
        ts = float(time() if now is None else now)
        if requests is None:
            requests = self.observations.active_requests(subject_id, now=ts)
        if not requests:
            return []
        confirmed_set = {str(oid) for oid in (confirmed_object_ids or ()) if oid}
        verdicts = structured_verdicts or {}
        promoted: list[Opportunity] = []
        for req in requests:
            if req.subject_id != subject_id or req.is_expired(ts):
                continue
            target = req.required_target
            id_ok = bool(target and target in confirmed_set)
            if scene_relation == "new":
                evidence: bool | None = None
                note = "scene_changed"
            elif req.evidence_kind == "presence":
                evidence = True if id_ok else None
                note = "confirmed_present" if id_ok else "target_identity_unconfirmed"
            elif req.evidence_kind == "structured" and req.request_id in verdicts:
                evidence, note = verdicts[req.request_id]
            else:
                # Without an explicit structured verdict, do NOT guess from raw text substrings.
                evidence = None
                note = "no_structured_verdict"
            sample = ObservationSample(
                captured_at=captured_at,
                frame_id=frame_id,
                target_object_id=target if id_ok else "",
                identity_confirmed=id_ok,
                evidence=evidence,
                note=note,
                source_version=req.source_version,
            )
            _, _, opp = self._record_sample(req, sample, now=ts)
            if opp is not None:
                promoted.append(opp)
        return promoted
