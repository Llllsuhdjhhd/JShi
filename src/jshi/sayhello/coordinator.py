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
        audience: AudienceContext | None = None,
        now: float | None = None,
    ) -> tuple[Any, str, tuple[Any, ...]]:
        """Bridge for `VisualArrival._arbitrate_focus` routed through unified `arbitrate()`.

        Converts incoming `FocusItem` candidates into ephemeral `Opportunity` objects and runs
        the unified SayHello policy engine (privacy gate, audience isolation, social timing,
        and cross-source arbitration). In `shadow_mode`, logs the unified decision while
        preserving legacy selection output.
        """
        ts = float(time() if now is None else now)
        if not focus_items:
            return (None, "", ())

        ordered = sorted(focus_items, key=lambda c: c.priority, reverse=True)
        legacy_primary = ordered[0]
        legacy_merged: list[Any] = []
        legacy_context = legacy_primary.text
        if allow_merge and legacy_primary.kind in ("instant", "initial_greeting"):
            for cand in ordered[1:]:
                if not legacy_merged and cand.kind in ("watch", "watch_hint") and cand.summary:
                    legacy_merged.append(cand)
                    label = "【顺带一并关注的留心事项】" if cand.kind == "watch" else "【留心中待核对事项】"
                    hint_tail = (
                        "\n若时机自然，可在本次回应中顺带一起处理，不必拆成两次开口。"
                        if cand.kind == "watch"
                        else "\n该项仍在评估中；结合本次回归与条件判断，若条件已满足可顺带一起提醒，否则只正常打招呼。"
                    )
                    legacy_context = legacy_primary.text + "\n" + label + cand.summary + hint_tail

        item_by_id: dict[str, Any] = {}
        ephemerals: list[Opportunity] = []
        for idx, cand in enumerate(ordered):
            oid = f"visual:{cand.kind}:{cand.fingerprint or idx}"
            item_by_id[oid] = cand
            is_instant = cand.kind in ("instant", "initial_greeting")
            is_watch = cand.kind in ("watch", "watch_hint")
            ephemerals.append(
                Opportunity(
                    opportunity_id=oid,
                    subject_id=subject_id,
                    source_kind=(
                        SourceKind.PERCEPTION
                        if is_instant
                        else (SourceKind.WATCH if is_watch else SourceKind.FIELD)
                    ),
                    source_ref=str(cand.fingerprint or idx),
                    form=MatterForm.INSTANT if is_instant else MatterForm.COMMITMENT,
                    scope=ScopeKind.MOMENT if is_instant else ScopeKind.SESSION,
                    privacy=PrivacyLevel.PUBLIC if is_instant else PrivacyLevel.NORMAL,
                    goal=str(cand.summary or cand.text)[:160],
                    summary=str(cand.summary or cand.text)[:240],
                    context_text=str(cand.text),
                    priority=int(cand.priority),
                    urgency=2 if getattr(cand, "urgent", False) else (1 if is_watch else 0),
                    needs_main_cognition=not is_instant and not (is_watch and bool(cand.summary)),
                    requires_confirmation=is_watch,
                    prunable_by_reflection=False,
                    captured_at=ts,
                    session_id=session_id,
                    scene_scope=tuple(scene_scope),
                    state=OpportunityState.ELIGIBLE,
                )
            )

        eff_audience = audience or AudienceContext(
            channel="voice",
            session_id=session_id,
            scene_scope=tuple(scene_scope),
            single_camera_only=True,
        )
        arb = self.arbitrate(
            subject_id,
            eff_audience,
            extra_opportunities=ephemerals,
            now=ts,
        )
        if self.shadow_mode:
            return (legacy_primary, legacy_context, tuple(legacy_merged))

        if arb.route in (RouteKind.QUIET, RouteKind.DEFER) or not arb.selected:
            return (None, "", ())

        selected_items = [item_by_id[o.opportunity_id] for o in arb.selected if o.opportunity_id in item_by_id]
        if not selected_items:
            return (legacy_primary, legacy_context, tuple(legacy_merged))
        primary = selected_items[0]
        merged: list[Any] = []
        context = primary.text
        if allow_merge and primary.kind in ("instant", "initial_greeting"):
            for cand in selected_items[1:]:
                if not merged and cand.kind in ("watch", "watch_hint") and cand.summary:
                    merged.append(cand)
                    label = "【顺带一并关注的留心事项】" if cand.kind == "watch" else "【留心中待核对事项】"
                    hint_tail = (
                        "\n若时机自然，可在本次回应中顺带一起处理，不必拆成两次开口。"
                        if cand.kind == "watch"
                        else "\n该项仍在评估中；结合本次回归与条件判断，若条件已满足可顺带一起提醒，否则只正常打招呼。"
                    )
                    context = primary.text + "\n" + label + cand.summary + hint_tail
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
        source_ref = f"W{watch_id}"
        status = str(get("status", "") or "")
        version = int(get("revision", 1) or 1)
        if status in ("已兑现", "已取消", "已过期", "done", "cancelled", "expired"):
            self.registry.withdraw(
                subject_id,
                SourceKind.WATCH,
                source_ref,
                reason=f"watch_{status}",
                now=now,
            )
            return self.registry.get_by_source(subject_id, SourceKind.WATCH, source_ref)
        # Match real field_watches.READY ('待兑现') as well as test aliases.
        ready = status in ("待兑现", "已成熟", "ready")
        goal = str(get("goal", "") or get("condition", "") or source_ref)
        owner = str(get("owner", "") or "")
        expires_at = get("expires_at")
        return self.register_watch_opportunity(
            subject_id=subject_id,
            watch_id=source_ref,
            goal=goal,
            target_object_id=owner,
            revision=version,
            expires_at=float(expires_at) if expires_at else None,
            ready=ready,
            session_id=session_id or "",
            now=now,
        )

    def note_tool_result(self, record: Any, items: Sequence[Any] = ()) -> Opportunity | None:
        """Bound-method listener compatible with `hang_store.add_result_listener` (`WeakMethod`)."""
        try:
            subject_id = getattr(record, "subject_id", "") or ""
            if not subject_id:
                return None
            hang_id = str(
                getattr(record, "hang_id", "")
                or getattr(record, "request_id", "")
                or getattr(record, "id", "")
                or ""
            )
            if not hang_id:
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
                summary = f"工具任务 {hang_id} 已有结果"
            version = int(getattr(record, "revision", 1) or getattr(record, "version", 1) or 1)
            return self.register_tool_opportunity(
                subject_id=subject_id,
                task_id=hang_id,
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
        watch_refs: Sequence[Any] = (),
        segment_matters: Sequence[Sequence[str]] = (),
        now: float | None = None,
    ) -> int:
        """Bind ResponseItem.matter_ids and legacy watch refs to actual TTS audio segment indices."""
        if not subject_id or not delivery_id:
            return 0
        opp_by_id: dict[str, Opportunity] = {}
        seg_map: dict[str, list[int]] = {}

        def _resolve_opp(token: str) -> Opportunity | None:
            opp = self.registry.get(token)
            if opp is not None:
                return opp
            ref = f"W{token}" if token.isdigit() else token
            return self.registry.get_by_source(subject_id, SourceKind.WATCH, ref)

        # Prefer actual TTS-split `segment_matters` from DeliveryTracker.begin(); if absent,
        # split items with the exact same `sentences()` splitter so indices never drift.
        if segment_matters:
            for seg_idx, raw_matters in enumerate(segment_matters):
                for raw_id in raw_matters or ():
                    token = str(raw_id or "").strip()
                    if not token:
                        continue
                    opp = _resolve_opp(token)
                    if opp is None:
                        continue
                    opp_by_id[opp.opportunity_id] = opp
                    seg_map.setdefault(opp.opportunity_id, []).append(seg_idx)
        else:
            from jshi.voice.delivery import sentences as _split_sentences
            seg_cursor = 0
            for item in items or ():
                seg_count = len(_split_sentences(getattr(item, "text", "") or ""))
                matter_ids = getattr(item, "matter_ids", ()) or ()
                for raw_id in matter_ids:
                    token = str(raw_id or "").strip()
                    if not token:
                        continue
                    opp = _resolve_opp(token)
                    if opp is None:
                        continue
                    opp_by_id[opp.opportunity_id] = opp
                    if seg_count > 0:
                        seg_map.setdefault(opp.opportunity_id, []).extend(range(seg_cursor, seg_cursor + seg_count))
                seg_cursor += seg_count

        for ref in watch_refs or ():
            token = str(ref or "").strip()
            if not token:
                continue
            opp = _resolve_opp(token)
            if opp is None:
                continue
            opp_by_id[opp.opportunity_id] = opp

        if not opp_by_id:
            return 0
        return self.bind_delivery(
            delivery_id,
            list(opp_by_id.values()),
            segment_map={k: tuple(v) for k, v in seg_map.items()},
            now=now,
        )

    def settle_web_display(
        self,
        delivery_id: str,
        displayed_text: str,
        *,
        target_object_id: str = "",
        now: float | None = None,
    ) -> DeliverySettlement:
        """Settle a web-text delivery using the same receipt store as voice."""
        snapshot = {
            "reply_id": delivery_id,
            "state": "completed",
            "played_text": displayed_text or "",
            "segment_states": ("completed",),
        }
        actual_targets = (target_object_id,) if target_object_id else None
        return self.settle_delivery(
            delivery_id,
            snapshot,
            actual_target_ids=actual_targets,
            now=now,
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
        now: float | None = None,
    ) -> list[Opportunity]:
        """Feed structured vision observation evidence into active observation demands.

        Never uses naive substring matching on raw descriptions (which fails on negations
        like '桌上没有手机') and never fabricates `identity_confirmed` without explicit
        identity confirmation evidence.
        """
        requests = self.observations.active_requests(subject_id, now=now)
        if not requests:
            return []
        confirmed_set = {str(oid) for oid in (confirmed_object_ids or ()) if oid}
        verdicts = structured_verdicts or {}
        promoted: list[Opportunity] = []
        for req in requests:
            if scene_relation == "new" or not (description or "").strip():
                evidence: bool | None = None
                note = "scene_changed" if scene_relation == "new" else "empty_description"
            elif req.request_id in verdicts:
                evidence, note = verdicts[req.request_id]
            else:
                # Without an explicit structured verdict, do NOT guess from raw text substrings.
                evidence = None
                note = "no_structured_verdict"
            id_ok = (not req.target_object_id) or (req.target_object_id in confirmed_set)
            sample = ObservationSample(
                captured_at=captured_at,
                frame_id=frame_id,
                target_object_id=req.target_object_id if id_ok else "",
                identity_confirmed=id_ok,
                evidence=evidence,
                note=note,
            )
            verdict, _ = self.record_observation_sample(req.request_id, sample)
            if verdict == ConditionVerdict.SATISFIED:
                opp = self.registry.get(req.opportunity_id)
                if opp is not None:
                    promoted.append(opp)
        return promoted
