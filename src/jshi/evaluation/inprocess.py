from __future__ import annotations

from collections import deque
from datetime import datetime
from threading import Lock

from .port import EvaluationCollectorPort, EvaluationEvent, EvaluationEventPort


class InProcessEvaluationSystem(EvaluationEventPort, EvaluationCollectorPort):
    """主链路旁路事件收集器。不是有效性分析，不含报告与策略。"""

    def __init__(self, *, capacity: int = 4096) -> None:
        self._events: deque[EvaluationEvent] = deque(maxlen=capacity)
        self._lock = Lock()
        self.dropped = 0

    def emit(self, event: EvaluationEvent) -> None:
        with self._lock:
            if len(self._events) == self._events.maxlen:
                self.dropped += 1
            self._events.append(event)

    def collect(
        self,
        subject_id: str | None = None,
        *,
        since: datetime | None = None,
    ) -> tuple[EvaluationEvent, ...]:
        with self._lock:
            events = tuple(self._events)
        if subject_id is not None:
            events = [event for event in events if event.subject_id == subject_id]
        if since is not None:
            events = [event for event in events if event.occurred_at >= since]
        return tuple(events)
