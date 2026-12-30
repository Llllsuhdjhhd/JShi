"""Core domain models and state enums for the SayHello coordinator."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from time import time
from typing import Any


class SourceKind(str, Enum):
    """Five proactive sources defined in SayHello design."""

    PERCEPTION = "perception"      # 即时感知
    WATCH = "watch"                # 约定条件
    TOOL = "tool"                  # 工具任务
    FIELD = "field"                # 环境场
    REFLECTION = "reflection"      # 反思


class MatterForm(str, Enum):
    """Three matter forms governing expiration and follow-up behavior."""

    INSTANT = "instant"                # 即时事件：错过窗口即放弃
    COMMITMENT = "commitment"          # 明确待办：保留至完成/取消/过期/失效
    OPEN_INTEREST = "open_interest"    # 开放性关注：可长期不提，自然衰减或由反思撤下


class ScopeKind(str, Enum):
    """Lifecycle scope determining cross-session and restart recovery."""

    MOMENT = "moment"                  # 当前瞬间（挥手、短暂招呼）
    SCENE = "scene"                    # 当前场景（询问桌上物品）
    SESSION = "session"                # 当前会话（稍后接续话题）
    CROSS_SESSION = "cross_session"    # 跨会话待办（明天提醒、下次见面转告）
    LONG_TERM = "long_term"            # 长期关注（朋友近况）


class OpportunityState(str, Enum):
    """Lifecycle state of a single proactive opportunity."""

    WAITING_EVIDENCE = "waiting_evidence"
    ELIGIBLE = "eligible"
    DEFERRED = "deferred"
    CLAIMED = "claimed"
    AWAITING_FEEDBACK = "awaiting_feedback"
    RESOLVED = "resolved"


class PrivacyLevel(str, Enum):
    """Sensitivity level controlling multi-person and channel gating."""

    PUBLIC = "public"
    NORMAL = "normal"
    SENSITIVE = "sensitive"


class RouteKind(str, Enum):
    """Target cognition path selected by SayHello (zero extra LLM routing)."""

    FAST = "fast"                      # 快思考直接完成
    MAIN = "main"                      # 主认知直接处理
    SILENT_HANDOFF = "silent_handoff"  # 快思考把握不足时静默转主认知（禁占位话）
    QUIET = "quiet"                    # 保持安静
    DEFER = "defer"                    # 暂缓，记录恢复条件


class ConditionVerdict(str, Enum):
    """Tri-state condition evaluation result."""

    SATISFIED = "satisfied"
    UNSATISFIED = "unsatisfied"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class ObservationTier(str, Enum):
    """Cost tier for visual/auditory observation requests."""

    LOCAL = "local"                # 低成本本地检测（在场/人脸/YOLO/计时）
    VLM_SEMANTIC = "vlm_semantic"  # 受预算约束的语义视觉核对


@dataclass(frozen=True)
class AudienceContext:
    """Snapshot of who is present, social timing, and channel safety."""

    channel: str = "voice"  # voice | web_text | cli
    visible_person_count: int = 0
    identified_object_ids: tuple[str, ...] = ()
    identity_confirmed: bool = False
    unknown_person_present: bool = False
    # True when only a single camera view is available (1 visible person != alone).
    single_camera_only: bool = True
    private_channel_confirmed: bool = False
    recent_other_voice_seconds: float | None = None
    in_call_or_side_talk: bool = False
    user_speaking: bool = False
    recently_paused: bool = False
    conversation_active: bool = False
    scene_scope: tuple[Any, ...] = ()
    session_id: str = ""
    # Public, role-addressed greetings verified on this sample only. No new
    # identities are added to identified_object_ids.
    newcomer_watches: tuple[tuple[str, int, str, str], ...] = ()

    def is_conservatively_private_for(self, target_object_id: str) -> tuple[bool, str]:
        """Conservative privacy check for sensitive matters."""
        if not target_object_id:
            return False, "missing_target_for_sensitive"
        if not self.identity_confirmed or target_object_id not in self.identified_object_ids:
            return False, "target_identity_unconfirmed"
        if self.unknown_person_present or self.visible_person_count > 1:
            return False, "other_people_visible"
        if self.recent_other_voice_seconds is not None and self.recent_other_voice_seconds <= 60.0:
            return False, "recent_other_voice"
        if self.single_camera_only and not self.private_channel_confirmed:
            return False, "single_camera_cannot_prove_alone"
        return True, "private_confirmed"


@dataclass(frozen=True)
class Opportunity:
    """Reference to a proactive interaction candidate managed by SayHello.

    Holds scheduling, version, audience, and privacy metadata while keeping
    primary business truth in its owning source module.
    """

    opportunity_id: str
    subject_id: str
    source_kind: SourceKind
    source_ref: str
    source_version: int = 1
    form: MatterForm = MatterForm.INSTANT
    scope: ScopeKind = ScopeKind.MOMENT
    target_object_id: str = ""
    proposer_object_id: str = ""
    privacy: PrivacyLevel = PrivacyLevel.PUBLIC
    goal: str = ""
    summary: str = ""
    context_text: str = ""
    priority: int = 50
    urgency: int = 0
    allow_interrupt: bool = False
    needs_main_cognition: bool = False
    requires_confirmation: bool = False
    prunable_by_reflection: bool = False
    created_at: float = field(default_factory=time)
    captured_at: float = field(default_factory=time)
    expires_at: float | None = None
    session_id: str = ""
    scene_scope: tuple[Any, ...] = ()
    state: OpportunityState = OpportunityState.ELIGIBLE
    activity_score: float = 1.0
    do_not_mention: bool = False
    defer_reason: str = ""
    resume_condition: str = ""
    delivery_id: str = ""
    claimed_by: str = ""
    claimed_at: float = 0.0
    attempt_count: int = 0
    resolution_reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and float(now) >= float(self.expires_at)


@dataclass(frozen=True)
class ArbitrationResult:
    """Outcome of a single SayHello policy evaluation pass."""

    route: RouteKind
    primary: Opportunity | None = None
    merged: tuple[Opportunity, ...] = ()
    deferred: tuple[tuple[str, str, str], ...] = ()  # (opportunity_id, reason, resume_condition)
    dropped: tuple[tuple[str, str], ...] = ()        # (opportunity_id, reason)
    allow_waiting_ack: bool = False                  # Always False for proactive turns
    reason: str = ""

    @property
    def selected_opportunities(self) -> tuple[Opportunity, ...]:
        if self.primary is None:
            return ()
        return (self.primary, *self.merged)


@dataclass(frozen=True)
class DurationRule:
    """Explicit continuous vs cumulative duration rule for condition verification."""

    mode: str = "continuous"  # continuous | cumulative
    target_seconds: float = 600.0
    max_gap_seconds: float = 45.0
    allow_brief_pause_seconds: float = 0.0
    require_target_object_id: str = ""


@dataclass
class DurationTrackerState:
    """Mutable state for a single continuous/cumulative condition tracker."""

    accumulated_seconds: float = 0.0
    interval_start_at: float | None = None
    last_positive_captured_at: float | None = None
    last_sample_captured_at: float | None = None
    last_negative_captured_at: float | None = None
    seen_frame_ids: list[str] = field(default_factory=list)
    verdict: ConditionVerdict = ConditionVerdict.UNSATISFIED
    reason: str = ""


@dataclass(frozen=True)
class ObservationRequest:
    """Observation demand issued by SayHello to vision/audio modules."""

    request_id: str
    subject_id: str
    opportunity_id: str
    source_ref: str
    source_version: int
    tier: ObservationTier
    target_object_id: str = ""
    focus_description: str = ""
    interval_seconds: float = 5.0
    expires_at: float | None = None
    duration_rule: DurationRule | None = None
    created_at: float = field(default_factory=time)
    last_checked_at: float = 0.0
    # Presence is an explicit predicate. A confirmed person alone cannot prove
    # an activity. Field watches retain their own structured condition evaluator.
    evidence_kind: str = "structured"  # structured | presence | field_watch

    @property
    def required_target(self) -> str:
        return self.target_object_id or (self.duration_rule.require_target_object_id if self.duration_rule else "")

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and float(now) >= float(self.expires_at)

    def is_due(self, now: float) -> bool:
        if self.is_expired(now):
            return False
        if self.last_checked_at <= 0:
            return True
        return (float(now) - self.last_checked_at) >= max(0.5, float(self.interval_seconds))


@dataclass(frozen=True)
class ObservationSample:
    """Timestamped evidence returned by vision/audio for condition evaluation."""

    captured_at: float
    frame_id: str = ""
    target_object_id: str = ""
    identity_confirmed: bool = False
    # True = condition observed, False = explicitly not occurring, None = occluded/uncertain
    evidence: bool | None = None
    note: str = ""
    source_version: int | None = None


@dataclass(frozen=True)
class DecisionTrace:
    """Explainable decision audit record (without duplicating sensitive raw prose)."""

    trace_id: str
    subject_id: str
    session_id: str
    occurred_at: float
    channel: str
    shadow_mode: bool
    route: str
    selected_ids: tuple[str, ...] = ()
    merged_ids: tuple[str, ...] = ()
    deferred_reasons: dict[str, str] = field(default_factory=dict)
    dropped_reasons: dict[str, str] = field(default_factory=dict)
    audience_summary: dict[str, Any] = field(default_factory=dict)
    delivery_id: str = ""
    outcome: str = ""
    reason: str = ""
