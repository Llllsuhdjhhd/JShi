"""Pure programmatic arbitration, privacy gate, audience check, and routing policy."""
from __future__ import annotations

from typing import Callable, Sequence

from .models import (
    ArbitrationResult,
    AudienceContext,
    MatterForm,
    Opportunity,
    OpportunityState,
    PrivacyLevel,
    RouteKind,
    ScopeKind,
    SourceKind,
)


def evaluate_opportunity(
    opp: Opportunity,
    scene: AudienceContext,
    *,
    now: float,
) -> tuple[str, str, str]:
    """Evaluate one opportunity against current audience, scope, privacy, and social timing.

    Returns `(disposition, reason, resume_condition)` where `disposition` is one of:
    - `'eligible'`: ready for ranking & selection
    - `'defer'`: temporarily unsuitable, keep for later with `resume_condition`
    - `'drop'`: expired, suppressed, or out-of-scope (should not be spoken)
    """
    if opp.do_not_mention:
        return "drop", "do_not_mention", ""

    if opp.state == OpportunityState.RESOLVED:
        return "drop", "already_resolved", ""

    if opp.opportunity_id.startswith("field_q:") and "field_played_at" in opp.meta:
        if now - opp.meta["field_played_at"] < 60:
            return "defer", "question_just_played", "await_answer"

    if opp.state == OpportunityState.WAITING_EVIDENCE:
        return "defer", "waiting_evidence", "new_evidence"

    if opp.state in (OpportunityState.CLAIMED, OpportunityState.AWAITING_FEEDBACK):
        return "defer", "already_in_flight", "delivery_settled"

    if opp.is_expired(now):
        return "drop", "expired", ""

    if opp.scope == ScopeKind.SCENE and opp.scene_scope and scene.scene_scope:
        if tuple(opp.scene_scope) != tuple(scene.scene_scope):
            return "drop", "scene_changed", ""

    if opp.scope == ScopeKind.SESSION and opp.session_id and scene.session_id:
        if opp.session_id != scene.session_id:
            return "drop", "session_ended", ""

    # Audience verification: targeted commitments/results must never leak to another person.
    public_arrival = (
        opp.source_kind == SourceKind.WATCH and opp.privacy != PrivacyLevel.SENSITIVE
        and opp.scope == ScopeKind.SESSION and scene.session_id and scene.session_id == opp.session_id
        and scene.channel == 'voice' and scene.visible_person_count == 2
        and (opp.opportunity_id, opp.source_version, opp.target_object_id, opp.goal) in scene.newcomer_watches)
    if opp.target_object_id and not public_arrival:
        if not scene.identity_confirmed:
            if opp.form == MatterForm.INSTANT:
                return "drop", "target_unconfirmed_for_instant", ""
            return "defer", "target_identity_unconfirmed", "identity_confirmed"
        if opp.target_object_id not in scene.identified_object_ids:
            if opp.form == MatterForm.INSTANT:
                return "drop", "target_not_present", ""
            return "defer", "target_not_present", f"person_present:{opp.target_object_id}"

    # Privacy gate: conservative protection for sensitive matters.
    if opp.privacy == PrivacyLevel.SENSITIVE:
        ok, privacy_reason = scene.is_conservatively_private_for(opp.target_object_id)
        if not ok:
            return "defer", f"privacy_blocked:{privacy_reason}", "private_environment"

    # Social timing & interruption guard.
    if scene.user_speaking or scene.in_call_or_side_talk or scene.recently_paused:
        if not opp.allow_interrupt:
            busy_reason = (
                "user_speaking" if scene.user_speaking
                else "in_call_or_side_talk" if scene.in_call_or_side_talk
                else "recently_paused"
            )
            if opp.form == MatterForm.INSTANT:
                return "drop", f"missed_window:{busy_reason}", ""
            return "defer", busy_reason, "conversation_idle"

    return "eligible", "ok", ""


def _rank_key(opp: Opportunity, now: float) -> tuple[float, ...]:
    """Stable ranking that prevents fresh visual cues from starving expiring commitments."""
    # Expiring commitment boost (within 5 minutes of expiry).
    expiring_boost = 0
    if opp.form == MatterForm.COMMITMENT and opp.expires_at is not None:
        remaining = float(opp.expires_at) - float(now)
        if 0 < remaining <= 300.0:
            expiring_boost = 1

    form_weight = {
        MatterForm.COMMITMENT: 2,
        MatterForm.INSTANT: 1,
        MatterForm.OPEN_INTEREST: 0,
    }.get(opp.form, 0)

    wait_bonus = min(max(0.0, float(now) - float(opp.created_at)) / 600.0, 2.0)
    return (
        float(opp.urgency),
        float(expiring_boost),
        float(opp.priority),
        float(form_weight),
        float(opp.activity_score),
        wait_bonus,
        -float(opp.created_at),
        opp.opportunity_id,
    )


def _can_merge(
    primary: Opportunity,
    candidate: Opportunity,
    *,
    allow_multi_confirmable: bool,
    open_interest_count: int,
    max_open_interests: int,
) -> tuple[bool, str]:
    """Check whether `candidate` can safely ride along with `primary`."""
    # Never merge another person's matter into a greeting or reply.
    if primary.target_object_id and candidate.target_object_id:
        if primary.target_object_id != candidate.target_object_id:
            return False, "different_target"
    elif candidate.target_object_id and not primary.target_object_id:
        return False, "untargeted_primary_cannot_carry_targeted_matter"

    # Privacy compatibility: never attach a sensitive item to a public opening.
    if candidate.privacy == PrivacyLevel.SENSITIVE and primary.privacy != PrivacyLevel.SENSITIVE:
        return False, "privacy_incompatible"

    # Never let a complex main-cognition item slow down a fast instant reaction.
    if not primary.needs_main_cognition and candidate.needs_main_cognition:
        return False, "would_slow_fast_primary"

    # Respect open-interest cap per proactive opening (default 1).
    if candidate.form == MatterForm.OPEN_INTEREST and open_interest_count >= max_open_interests:
        return False, "open_interest_limit_reached"

    # Until per-item confirmation is enabled, allow at most 1 confirmation-required commitment.
    if (
        not allow_multi_confirmable
        and primary.requires_confirmation
        and candidate.requires_confirmation
    ):
        return False, "single_confirmable_limit"

    # Instant primary (e.g. wave / return greeting) may carry at most 1 ready commitment companion.
    if primary.form == MatterForm.INSTANT and candidate.form == MatterForm.INSTANT:
        return False, "redundant_instant"

    return True, "compatible"


def select_and_route(
    opportunities: Sequence[Opportunity],
    scene: AudienceContext,
    *,
    now: float,
    max_merged: int = 1,
    merge_filter: Callable[[Opportunity, Opportunity], bool] | None = None,
    max_open_interests: int = 1,
    allow_multi_confirmable: bool = False,
) -> ArbitrationResult:
    """Programmatically filter, rank, merge, and route proactive opportunities.

    Never invokes an LLM and always sets `allow_waiting_ack=False` for proactive turns.
    """
    eligible: list[Opportunity] = []
    deferred: list[tuple[str, str, str]] = []
    dropped: list[tuple[str, str]] = []

    for opp in opportunities:
        disposition, reason, resume_cond = evaluate_opportunity(opp, scene, now=now)
        if disposition == "eligible":
            eligible.append(opp)
        elif disposition == "defer":
            deferred.append((opp.opportunity_id, reason, resume_cond))
        else:
            dropped.append((opp.opportunity_id, reason))

    if not eligible:
        route = RouteKind.DEFER if deferred else RouteKind.QUIET
        return ArbitrationResult(
            route=route,
            primary=None,
            merged=(),
            deferred=tuple(deferred),
            dropped=tuple(dropped),
            allow_waiting_ack=False,
            reason="no_eligible_opportunity",
        )

    ordered = sorted(eligible, key=lambda o: _rank_key(o, now), reverse=True)
    primary = ordered[0]
    merged: list[Opportunity] = []
    open_interest_count = 1 if primary.form == MatterForm.OPEN_INTEREST else 0

    for cand in ordered[1:]:
        if len(merged) >= max_merged:
            deferred.append((cand.opportunity_id, "lower_priority_deferred", "next_opportunity"))
            continue
        ok, merge_reason = _can_merge(
            primary,
            cand,
            allow_multi_confirmable=allow_multi_confirmable,
            open_interest_count=open_interest_count,
            max_open_interests=max_open_interests,
        )
        if ok and merge_filter is not None and not merge_filter(primary, cand):
            ok, merge_reason = False, "separate_dispatch"
        if ok:
            merged.append(cand)
            if cand.form == MatterForm.OPEN_INTEREST:
                open_interest_count += 1
        else:
            deferred.append((cand.opportunity_id, f"not_merged:{merge_reason}", "next_opportunity"))

    # Routing rule (Section 6):
    # - web_text / cli always use MAIN cognition.
    # - voice uses MAIN when primary (or any merged item) requires deep verification, else FAST.
    # - Proactive turns NEVER use placeholder waiting_ack.
    if scene.channel != "voice":
        route = RouteKind.MAIN
    elif primary.needs_main_cognition or any(m.needs_main_cognition for m in merged):
        route = RouteKind.MAIN
    else:
        route = RouteKind.FAST

    return ArbitrationResult(
        route=route,
        primary=primary,
        merged=tuple(merged),
        deferred=tuple(deferred),
        dropped=tuple(dropped),
        allow_waiting_ack=False,
        reason="selected",
    )
