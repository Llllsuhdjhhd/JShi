"""Reproduce the admission-policy comparison with only a model_calls.jsonl trace.

Run with PYTHONPATH=src:. python3 -B tests/test_archive_idle_replay.py <log>.
This is a simulation, not a timing measurement. The log has no photo job IDs
or complete camera reservations. Treat each run of attempts ending in success
as one pending job, with service time taken from that success minus queue time.
Freeze the recorded intervals of live local work, including its own queueing.
"""
from collections import Counter
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jshi.models import mlx_scheduler
from jshi.vision import archive


class Clock(nullcontext):
    def __init__(self, windows):
        super().__init__()
        self.condition = self
        self.windows = windows
        self.now = 0.
        self.background = []
        self.preparing = {}

    def __call__(self):
        return self.now

    def wait(self, duration):
        self.now += duration

    @property
    def quick_looks(self):
        return int(any(a <= self.now < b for a, b in self.windows))

    @property
    def last_change(self):
        return max((b for _, b in self.windows if b <= self.now), default=0.)

    def attempt(self, service_time):
        # Both policies use the same one-second queue and yield immediately
        # to new foreground requests. No actual wall-clock waits or traffic.
        limit = self.now + 1
        while self.quick_looks and self.now < limit:
            self.now = min(limit, max(b for a, b in self.windows if a <= self.now < b))
        if self.quick_looks:
            return 'denied'
        next_start = min((a for a, _ in self.windows if a > self.now), default=float('inf'))
        if next_start < self.now + service_time:
            self.now = next_start
            return 'preempted'
        self.now += service_time
        return 'completed'


def simulate(windows, jobs, adaptive):
    clock = Clock(windows)
    counts, completions = Counter(), []
    model = SimpleNamespace(local_vision_route=lambda: ('local', 'http://localhost:24691/v1'))
    worker = archive.ArchiveExperience(SimpleNamespace(model=model, store=None))
    try:
        with (patch.object(archive, 'monotonic', clock), patch.object(mlx_scheduler, 'monotonic', clock),
              patch.object(mlx_scheduler, '_endpoint', lambda endpoint: clock),
              patch.object(mlx_scheduler, '_peer_blocking', lambda *args: (False, 0))):
            for arrival, duration in jobs:
                clock.now = max(arrival, clock.now)
                while True:
                    if adaptive:
                        worker._wait_for_idle()
                    elif worker.busy_delay:
                        clock.wait(2)
                    outcome = clock.attempt(duration)
                    counts[outcome] += 1
                    if outcome == 'completed':
                        completions.append(clock.now)
                        worker.busy_delay = 0
                        break
                    worker.busy_since = clock.now
                    worker.busy_delay = min(worker.MAX_RETRY_DELAY,
                                            max(worker.RETRY_DELAY, worker.busy_delay * 2))
    finally:
        worker.close()
    return counts, completions


def compare(rows):
    windows, jobs, arrival = [], [], None
    for row in rows:
        if row.get('service') != '本机 MLX':
            continue
        start = (row['at_ms'] - row['total_ms']) / 1000
        if row.get('purpose') in {'visual_current', 'visual_slow_group', 'place_unit_recognition', 'write_zone'}:
            windows.append((start, row['at_ms'] / 1000))
        if row.get('purpose') == 'vision_archive':
            if arrival is None:
                arrival = start
            if row['status'] == 'ok':
                jobs.append((arrival, (row['total_ms'] - row.get('local_queue_ms', 0)) / 1000))
                arrival = None
    old, before = simulate(windows, jobs, False)
    new, after = simulate(windows, jobs, True)
    return dict(windows=len(windows), jobs=len(jobs), old=old, new=new,
                completion_delta_seconds=[round(b - a, 3) for a, b in zip(before, after)])


def test_replay_holds_jobs_through_busy_windows_and_finishes_after_release():
    old, _ = simulate([(100, 123)], [(100, 2)], False)
    new, times = simulate([(100, 123)], [(100, 2)], True)
    assert old['denied'] > 5 and new == {'completed': 1}
    assert times == [127.5]


if __name__ == '__main__':
    import sys
    with Path(sys.argv[1]).open() as trace:
        print(json.dumps(compare(map(json.loads, trace))))
