"""长期经验的独立端口；与活动经历账本和 Event 回忆分开。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class PersonExperience:
    object_id: str
    content: str
    variant: str
    source_event_ids: tuple[str, ...]
    updated_at: datetime | None = None
    score: float = 0.0
    type: str = "person_experience"


@dataclass(frozen=True)
class PersonExperienceRefresh:
    object_id: str
    imported_white_paintings: int
    updated: bool
    pending_white_paintings: int
    pending_chars: int
    review_outcome: str


class LongTermExperiencePort(Protocol):
    def recall_experience(
        self,
        subject_id: str,
        query: str,
        *,
        object_ids: tuple[str, ...],
        budget_chars: int = 500,
    ) -> tuple[PersonExperience, ...]: ...

    def refresh_person_experience(
        self, subject_id: str, object_id: str
    ) -> PersonExperienceRefresh: ...

def stored_person_brief(process, subject, owner, *, query=''):
    """A short, previously written experience for a grounded participant."""
    reader = getattr(getattr(process, 'long_term_experience', None), 'stored_portrait', None)
    try:
        memory = getattr(process, 'reflection_memory', None)
        if memory is not None:
            rows = memory.situation_experiences(subject, 'person', owner, people=(owner,), places=(), limit=8)
            from jshi.reflection.experience_intake import for_turn
            for row in for_turn(rows, query):
                for key in ('brief', 'content', 'essence'):
                    text = row.get(key)
                    if text and len(text) <= 160:
                        return text
            maintained, _ = memory.person_review_state(subject, owner)
            if rows or maintained:
                return ''
        portrait = reader(subject, owner) if reader else None
    except Exception:
        import logging
        logging.getLogger(__name__).exception('读取已有相处经验失败')
        return ''
    return next((text for key in ('brief','content') if (text := (portrait or {}).get(key)) and len(text) <= 160), '')
