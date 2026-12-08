"""Select samples on capture time, keeping separate deadlines for each consumer."""
from math import floor

PERSON_INTERVAL = .2
ENVIRONMENT_INTERVAL = .6
QUICK_FRAME_INTERVAL = .5
CAMERA_INTERVAL = .1


class CaptureClock:
    def __init__(self, interval):
        self.interval = interval
        self.scope = None
        self.start = 0.0
        self.tick = 0

    def due(self, scope, captured):
        return scope != self.scope or captured - self.start + .015 >= self.tick * self.interval

    def accept(self, scope, captured):
        if scope != self.scope:
            self.scope, self.start = scope, captured
        self.tick = floor((captured - self.start + .015) / self.interval) + 1
