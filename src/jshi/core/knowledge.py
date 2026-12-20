"""Boundary for future reference material. No retrieval, writes or retries."""
from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class ReferenceNeed:
    module: Literal[300, 400]
    question_id: str
    claim: str
    missing: str
    applicable_at: str
    constraints: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reference:
    source: str
    content: str
    scope: str
    obtained_at: str
    applicable_at: str
    availability: Literal['known_then', 'available_then', 'later', 'unknown']


@dataclass(frozen=True)
class ReferenceResult:
    status: Literal['not_requested', 'not_connected', 'no_match', 'partial', 'conflict', 'available']
    materials: tuple[Reference, ...] = ()
    unresolved: tuple[str, ...] = ()


class KnowledgePort(Protocol):
    def lookup(self, need: ReferenceNeed) -> ReferenceResult: ...


def reference_status(need: ReferenceNeed | None, provider: KnowledgePort | None = None) -> ReferenceResult:
    if need is None:
        return ReferenceResult('not_requested')
    if provider is None:
        return ReferenceResult('not_connected', unresolved=(need.missing,))
    return provider.lookup(need)


def knowledge_status(evidence: dict) -> str | None:
    """Status of this version's manual gap, independent of provider availability."""
    if evidence.get('knowledge_confirmation'):
        return 'pending_confirmation'
    if evidence.get('knowledge_rejected'):
        return 'rejected'
    if evidence.get('knowledge_gap'):
        return 'waiting'
    if evidence.get('knowledge_resolution'):
        return 'resolved'
    return None
