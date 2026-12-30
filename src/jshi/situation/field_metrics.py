"""Bounded, process-local latency samples. Never record pixels, utterances or labels."""
from collections import OrderedDict, defaultdict, deque
from math import ceil
from threading import Lock
from time import time


class FieldMetrics:
    def __init__(self, capacity=256):
        self._capacity = capacity
        self._lock = Lock()
        self._latency = defaultdict(lambda: deque(maxlen=capacity))
        self._calls = OrderedDict()

    def published(self, subject, channel, captured):
        # Do not mix synthetic offsets or future timestamps with wall clock times.
        now = time()
        if 1_000_000_000 <= captured <= now:
            with self._lock:
                self._latency[subject, channel].append(round(1000 * (now - captured)))

    def compared(self, key, requests):
        with self._lock:
            self._calls[key] = self._calls.pop(key, 0) + requests
            if len(self._calls) > self._capacity:
                self._calls.popitem(last=False)

    def snapshot(self, subject):
        """Capture to committed projection, in ms. Counts include model retries."""
        with self._lock:
            series = {kind: list(values) for (owner, kind), values in self._latency.items() if owner == subject}
            calls = [n for key, n in self._calls.items() if key[0] == subject]
        latency = {}
        for kind, values in series.items():
            values.sort()
            latency[kind] = dict(samples=len(values), p50=values[ceil(len(values)*.50)-1],
                                 p95=values[ceil(len(values)*.95)-1])
        return dict(latency_ms=latency, compared_frames=len(calls), model_requests=sum(calls),
                    repeated_frames=sum(n > 1 for n in calls))
