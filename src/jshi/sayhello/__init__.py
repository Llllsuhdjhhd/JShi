"""SayHello proactive interaction coordinator."""
from .coordinator import SayHelloCoordinator
from .delivery import DeliveryBinding, DeliverySettlement, ItemSettlement, settle_delivery_bindings
from .models import (
    ArbitrationResult,
    AudienceContext,
    ConditionVerdict,
    DecisionTrace,
    DurationRule,
    DurationTrackerState,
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
from .observation import DurationConditionEvaluator, ObservationHub
from .policy import evaluate_opportunity, select_and_route
from .registry import SayHelloRegistry

__all__ = [
    "ArbitrationResult",
    "AudienceContext",
    "ConditionVerdict",
    "DecisionTrace",
    "DeliveryBinding",
    "DeliverySettlement",
    "DurationConditionEvaluator",
    "DurationRule",
    "DurationTrackerState",
    "ItemSettlement",
    "MatterForm",
    "ObservationHub",
    "ObservationRequest",
    "ObservationSample",
    "ObservationTier",
    "Opportunity",
    "OpportunityState",
    "PrivacyLevel",
    "RouteKind",
    "SayHelloCoordinator",
    "SayHelloRegistry",
    "ScopeKind",
    "SourceKind",
    "evaluate_opportunity",
    "select_and_route",
    "settle_delivery_bindings",
]
