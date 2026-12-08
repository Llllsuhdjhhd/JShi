from __future__ import annotations

from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _restore_process_overlay():
    """CLI tests boot in this interpreter and install a process-wide config."""
    from jshi.core import param_overlay

    previous = param_overlay.current_snapshot(), param_overlay._pinned
    try:
        yield
    finally:
        param_overlay._current, param_overlay._pinned = previous


@pytest.fixture(autouse=True)
def _pin_memory_control_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the in-process memory-control default clock to noon UTC.

    ``SubjectProcess`` builds ``InProcessMemoryControl`` with the default
    ``now=utc_now`` and ``flush_night_window="00:00-06:00"``. When the suite runs
    inside that UTC window (morning in Asia/Shanghai), a single ``experience`` is
    flushed immediately and records extra ``memory_external`` facts, making
    otherwise deterministic assertions time-dependent.

    Night-window and idle tests that care about the clock already pass an explicit
    ``now``, so they are unaffected.
    """
    fixed = lambda: datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("jshi.memorycontrol.inprocess.local_now", fixed)


@pytest.fixture
def confirm_people():
    """Give face matching tests the same confirmed profiles as the camera service."""
    from jshi.recognition.profile import ObjectProfile, ObjectProfileRepository

    def create(root, *owners):
        profiles = ObjectProfileRepository(root / 'subject.sqlite3')
        for owner in owners:
            profiles.create(ObjectProfile(owner, owner, status='confirmed'))
        return profiles
    return create
