"""Admission to one local MLX server, shared by vision and scene writers."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition, Lock
from time import monotonic
from urllib.parse import urlsplit
from weakref import WeakValueDictionary


# Allow background writers (slow look / field organizer) to wait past a quick look or peer slow look.
BACKGROUND_QUEUE_LIMIT_S = 12.0


class LocalQueueBusy(RuntimeError):
    def __init__(self, elapsed_ms):
        self.elapsed_ms = elapsed_ms
        super().__init__(f'本机模型繁忙，后台请求等待 {elapsed_ms / 1000:.2f} 秒后已退出排队')


class BackgroundSuperseded(Exception):
    """The queued visual sample no longer belongs to the active capture."""
    phase = 'local_queue'


_still_current = ContextVar('mlx_background_still_current', default=None)
_queue_deadline = ContextVar('mlx_background_queue_deadline', default=None)


@contextmanager
def background_scope(still_current, *, queue_wait=None):
    # A replaceable refresh and its camera ownership check must both survive
    # asynchronous admission. Only check these guards before sending.
    outer = _still_current.get()
    def current():
        return (outer is None or outer()) and (still_current is None or still_current())
    check = current if outer is not None else still_current
    token = _still_current.set(check)
    deadline = _queue_deadline.get()
    if queue_wait is not None:
        limit = monotonic() + max(0, queue_wait)
        deadline = min(deadline, limit) if deadline is not None else limit
    deadline_token = _queue_deadline.set(deadline)
    try:
        if check is not None and not check():
            raise BackgroundSuperseded()
        yield
    finally:
        _queue_deadline.reset(deadline_token)
        _still_current.reset(token)


class _Endpoint:
    def __init__(self):
        self.condition = Condition()
        self.quick_looks = 0
        self.preparing = {}
        self.background = []
        self._seq = 0


_endpoints = WeakValueDictionary()
_lock = Lock()


def queue_snapshot():
    """Process-local gauges. Never wait for a scheduler lock on the input path."""
    if not _lock.acquire(blocking=False):
        return None
    try:
        endpoints = list(_endpoints.values())
    finally:
        _lock.release()
    quick = preparing = running = waiting = 0
    for state in endpoints:
        if not state.condition.acquire(blocking=False):
            return None
        try:
            quick += state.quick_looks
            now = monotonic()
            preparing += sum(deadline > now for deadline in state.preparing.values())
            waiting += sum(entry[0] == 1 for entry in state.background)
            running += sum(entry[0] == 0 for entry in state.background)
        finally:
            state.condition.release()
    return dict(quick=quick, preparing=preparing, running=running, waiting=waiting)


def endpoint_key(url):
    address = urlsplit(url)
    host = '127.0.0.1' if address.hostname in {'localhost', '::1'} else address.hostname
    return address.scheme, host, address.port or (443 if address.scheme == 'https' else 80)


def _endpoint(url):
    key = endpoint_key(url)
    with _lock:
        state = _endpoints.get(key)
        if state is None:
            state = _endpoints[key] = _Endpoint()
        return state


@contextmanager
def quick_look(endpoint, *, until=None):
    """A new capture can start immediately, including while a prior write is in flight."""
    state = _endpoint(endpoint)
    ticket = object()
    with state.condition:
        if until is None:
            state.quick_looks += 1
        else:
            state.preparing[ticket] = until
            state.condition.notify_all()
    try:
        yield
    finally:
        with state.condition:
            if until is None:
                state.quick_looks -= 1
            else:
                del state.preparing[ticket]
            state.condition.notify_all()


@contextmanager
def background_slot(endpoint, *, timeout=BACKGROUND_QUEUE_LIMIT_S, priority=10):
    """Serve writers by priority (lower first, FIFO tie-break) while quick looks preempt."""
    state = _endpoint(endpoint)
    ticket = object()
    started = monotonic()
    deadline = started + min(timeout, BACKGROUND_QUEUE_LIMIT_S)
    if (limit := _queue_deadline.get()) is not None:
        deadline = min(deadline, limit)
    with state.condition:
        state._seq += 1
        entry = [1, priority, state._seq, ticket]
        state.background.append(entry)
        state.background.sort(key=lambda item: (item[0], item[1], item[2]))
    try:
        check = _still_current.get()
        while True:
            with state.condition:
                now = monotonic()
                preparing_until = max(state.preparing.values(), default=0)
                if state.background[0][3] is not ticket or state.quick_looks or preparing_until > now:
                    if now >= deadline:
                        raise LocalQueueBusy(round((now - started) * 1000, 3))
                    # Wake on a face preparation's original deadline even if its worker is still busy.
                    wake = min(preparing_until, deadline) if preparing_until > now else deadline
                    state.condition.wait(wake - now)
                    continue
                if check is None:
                    entry[0] = 0
                    break
            # Checking the camera may need a database read. Let new quick looks
            # register during the read, then honor them before issuing the POST.
            if not check():
                raise BackgroundSuperseded()
            with state.condition:
                if (state.background[0][3] is ticket and not state.quick_looks
                        and max(state.preparing.values(), default=0) <= monotonic()):
                    entry[0] = 0
                    break
        yield round((monotonic() - started) * 1000, 3)
    finally:
        with state.condition:
            state.background = [item for item in state.background if item[3] is not ticket]
            state.condition.notify_all()


def preempted(endpoint, *, my_priority=20):
    """Return True when a live quick look or higher-priority background task needs this endpoint."""
    state = _endpoint(endpoint)
    with state.condition:
        now = monotonic()
        if state.quick_looks > 0 or max(state.preparing.values(), default=0) > now:
            return True
        return any(item[0] == 1 and item[1] < my_priority for item in state.background)
