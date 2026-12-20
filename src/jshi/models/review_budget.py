"""Admission for reflection on the *actual* provider, including retries.

A busy server can postpone background work. A foreground request never waits
for this bookkeeping. Only an endpoint fingerprint is kept in diagnostics.
"""
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from time import monotonic, time

from .mlx_scheduler import LocalQueueBusy, background_slot, endpoint_key, queue_snapshot


class ReviewDeferred(Exception):
    """Nothing was sent. Release the job for a later turn."""


@dataclass
class ReviewBudget:
    interrupted: Callable[[], bool]
    attempts: list = field(default_factory=list)
    deferred: str = ''


_budget = ContextVar('background_review_budget', default=None)
_active = Counter()
_guard = Lock()


def resource_snapshot():
    """Overlapping gauges, not total load. None means the gauge was busy."""
    at = round(time() * 1000)
    active = None
    if _guard.acquire(blocking=False):
        try:
            active = sum(_active.values())
        finally:
            _guard.release()
    return dict(scope='process', captured_at_ms=at, provider_active=active, mlx=queue_snapshot())


def recorded_resources(value):
    """Only expose known gauges from history, including for imported records."""
    if not isinstance(value, dict) or value.get('scope') != 'process':
        return None

    def count(n):
        return n if type(n) is int and n >= 0 else None

    local = value.get('mlx')
    return dict(scope='process', captured_at_ms=count(value.get('captured_at_ms')),
                provider_active=count(value.get('provider_active')),
                mlx={k: count(local.get(k)) for k in ('quick', 'preparing', 'running', 'waiting')}
                if isinstance(local, dict) else None)


@contextmanager
def reviewing(interrupted):
    budget = ReviewBudget(interrupted)
    token = _budget.set(budget)
    try:
        yield budget
    finally:
        _budget.reset(token)


@contextmanager
def admission(service, ordinary_slot, timeout):
    """Check the selected route just before dispatch. Do not log endpoint URLs."""
    budget = _budget.get()
    url = service.get('endpoint') or ''
    if not url:
        with ordinary_slot as delay:
            yield delay
        return
    key = endpoint_key(url)
    local = service.get('protocol') == 'mlx'
    if budget is not None:
        attempt = {'endpoint': sha256(repr(key).encode()).hexdigest()[:16],
                   'backend': 'mlx' if local else 'remote', 'timeout_s': timeout}
        budget.attempts.append(attempt)
        if budget.interrupted():
            budget.deferred = attempt['status'] = 'conversation_priority'
            raise ReviewDeferred(budget.deferred)
    with _guard:
        if budget is not None and _active[key]:
            budget.deferred = attempt['status'] = 'endpoint_busy'
            raise ReviewDeferred(budget.deferred)
        _active[key] += 1
    try:
        if budget is None:
            with ordinary_slot as delay:
                yield delay
            return
        # The model may share a local server with a quick look or a visual
        # writer which never passed through ProviderModel.
        slot = background_slot(url, timeout=0, priority=30) if local else nullcontext()
        started = monotonic()
        try:
            with slot as delay:
                if budget.interrupted():
                    budget.deferred = attempt['status'] = 'conversation_priority'
                    raise ReviewDeferred(budget.deferred)
                attempt.update(status='sent', local_queue_ms=delay)
                yield delay
                attempt['status'] = 'ok'
        except LocalQueueBusy as exc:
            if attempt.get('status') == 'sent':
                attempt['status'] = 'interrupted'
                raise
            budget.deferred = attempt['status'] = 'local_queue_busy'
            attempt['local_queue_ms'] = exc.elapsed_ms
            raise ReviewDeferred(budget.deferred) from exc
        except ReviewDeferred:
            raise
        except Exception as exc:
            attempt['status'] = 'remote_rate_limited' if getattr(exc, 'status', None) == 429 else 'failed'
            raise
        finally:
            attempt['elapsed_ms'] = round((monotonic() - started) * 1000, 2)
    finally:
        with _guard:
            _active[key] -= 1
            if not _active[key]:
                del _active[key]
