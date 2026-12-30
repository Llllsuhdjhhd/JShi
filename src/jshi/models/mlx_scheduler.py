"""Admission to one local MLX server, shared by vision and scene writers."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Condition, Lock, RLock
from time import monotonic
from urllib.parse import urlsplit
from weakref import WeakValueDictionary


# Allow background writers (slow look / field organizer) to wait past a quick look or peer slow look.
BACKGROUND_QUEUE_LIMIT_S = 12.0
# Bound how long an interactive deferred writer (10 <= priority < 20) yields to
# another loopback port so continuous camera traffic cannot starve it forever.
CROSS_PORT_YIELD_LIMIT_S = 10.0


class LocalQueueBusy(RuntimeError):
    def __init__(self, elapsed_ms, blockers=()):
        self.elapsed_ms = elapsed_ms
        self.blockers = tuple(blockers)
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
    def __init__(self, lock=None):
        self.condition = Condition(lock)
        self.last_change = 0.0
        self.quick_looks = 0
        self.preparing = {}
        self.background = []
        self._seq = 0


_endpoints = WeakValueDictionary()
_lock = Lock()
# Shared lock for all loopback endpoints (127.0.0.1 / localhost / ::1) on this GPU.
# Lock order is strictly _loopback_lock -> _lock.
_loopback_lock = RLock()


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
            lock = _loopback_lock if key[1] == '127.0.0.1' else None
            state = _endpoints[key] = _Endpoint(lock)
        return state


def _loopback_peers(key, state):
    """Return other active loopback endpoints; caller must hold state.condition."""
    if key[1] != '127.0.0.1':
        return ()
    with _lock:
        return [peer for peer_key, peer in _endpoints.items()
                if peer_key[1] == '127.0.0.1' and peer is not state]


def _notify_peers(key, state):
    state.last_change = monotonic()
    state.condition.notify_all()
    for peer in _loopback_peers(key, state):
        peer.last_change = state.last_change
        peer.condition.notify_all()


def _peer_blocking(key, state, priority, now):
    """Return (blocked, wake_at) if another loopback port has higher-priority work."""
    if key[1] != '127.0.0.1' or priority < 10:
        return False, 0.0
    blocked = False
    wake_at = 0.0
    for peer in _loopback_peers(key, state):
        if peer.quick_looks > 0 or any(item[1] < priority for item in peer.background):
            return True, 0.0
        peer_prep = max(peer.preparing.values(), default=0)
        if peer_prep > now:
            blocked = True
            wake_at = peer_prep if wake_at == 0.0 else min(wake_at, peer_prep)
    return blocked, wake_at


def wait_for_archive_idle(endpoint, stopping, *, earliest, deadline, quiet, retry_since=None):
    """Wait off-queue until the camera and local writers have yielded a quiet interval.

    The deadline allows another *normal priority-20 attempt*, never direct admission.
    The archive worker holds no ticket here, so readers and interactive work can pass.
    """
    key = endpoint_key(endpoint)
    state = _endpoint(endpoint)
    pending_change, expired_at = None, 0.0
    with state.condition:
        while not stopping.is_set():
            now = monotonic()
            if now >= deadline:
                return
            peer_busy, peer_wake = _peer_blocking(key, state, 20, now)
            preparing = max(state.preparing.values(), default=0)
            if state.quick_looks or state.background or preparing > now or peer_busy:
                pending_change = state.last_change
                wake = min(t for t in (deadline, peer_wake, preparing) if t > now)
            else:
                # A face-preparation reservation can expire without a notify.
                # In that case begin the quiet interval at observed expiry.
                if pending_change is not None and state.last_change == pending_change:
                    expired_at = now
                pending_change = None
                released = max(expired_at, state.last_change)
                if retry_since is not None and released <= retry_since:
                    # No observed release. Keep backing off rather than treating
                    # an endpoint without camera signals as permanently idle.
                    wake = deadline
                else:
                    wake = max(earliest, released + quiet)
                    if now >= wake:
                        return
            # Releases signal this condition, including from another loopback
            # port. Bound cancellation latency if an endpoint never drains.
            state.condition.wait(min(wake - now, deadline - now, .25))


@contextmanager
def quick_look(endpoint, *, until=None):
    """A new capture can start immediately, including while a prior write is in flight."""
    key = endpoint_key(endpoint)
    state = _endpoint(endpoint)
    ticket = object()
    with state.condition:
        if until is None:
            state.quick_looks += 1
        else:
            state.preparing[ticket] = until
            _notify_peers(key, state)
    try:
        yield
    finally:
        with state.condition:
            if until is None:
                state.quick_looks -= 1
            else:
                del state.preparing[ticket]
            _notify_peers(key, state)


def _blockers(key, state, ticket, priority, now, peer_blocked):
    """Snapshot the actual admission vetoes while holding the scheduler lock."""
    found = set()
    def camera(owner, prefix):
        if owner.quick_looks:
            found.add(prefix + 'quick_look')
        if max(owner.preparing.values(), default=0) > now:
            found.add(prefix + 'preparing')
    camera(state, '')
    for entry in state.background:
        if entry[3] is ticket:
            break
        found.add(entry[4])
    if peer_blocked:
        for peer in _loopback_peers(key, state):
            camera(peer, 'peer:')
            found.update('peer:' + item[4] for item in peer.background if item[1] < priority)
    return sorted(found)


@contextmanager
def background_slot(endpoint, *, timeout=BACKGROUND_QUEUE_LIMIT_S, priority=10, purpose=''):
    """Serve writers by priority (lower first, FIFO tie-break) while quick looks preempt."""
    key = endpoint_key(endpoint)
    state = _endpoint(endpoint)
    ticket = object()
    started = monotonic()
    deadline = started + min(timeout, BACKGROUND_QUEUE_LIMIT_S)
    if (limit := _queue_deadline.get()) is not None:
        deadline = min(deadline, limit)
    yield_limit = (min(deadline, started + CROSS_PORT_YIELD_LIMIT_S)
                   if (key[1] == '127.0.0.1' and 10 <= priority < 20) else None)
    with state.condition:
        state._seq += 1
        entry = [1, priority, state._seq, ticket, purpose or f'priority_{priority}']
        state.background.append(entry)
        state.background.sort(key=lambda item: (item[0], item[1], item[2]))
    try:
        check = _still_current.get()
        while True:
            with state.condition:
                now = monotonic()
                preparing_until = max(state.preparing.values(), default=0)
                own_blocked = state.background[0][3] is not ticket or state.quick_looks or preparing_until > now
                if key[1] == '127.0.0.1' and priority >= 10 and (yield_limit is None or now < yield_limit):
                    peer_blocked, peer_wake = _peer_blocking(key, state, priority, now)
                else:
                    peer_blocked, peer_wake = False, 0.0
                if own_blocked or peer_blocked:
                    if now >= deadline:
                        raise LocalQueueBusy(round((now - started) * 1000, 3),
                                             _blockers(key, state, ticket, priority, now, peer_blocked))
                    # Wake on a face preparation's original deadline even if its worker is still busy.
                    wake = deadline
                    if preparing_until > now:
                        wake = min(wake, preparing_until)
                    if peer_blocked and peer_wake > now:
                        wake = min(wake, peer_wake)
                    if peer_blocked and yield_limit is not None and yield_limit > now:
                        wake = min(wake, yield_limit)
                    state.condition.wait(max(0.0, wake - now))
                    continue
                if check is None:
                    entry[0] = 0
                    break
            # Checking the camera may need a database read. Let new quick looks
            # register during the read, then honor them before issuing the POST.
            if not check():
                raise BackgroundSuperseded()
            with state.condition:
                now = monotonic()
                own_ready = (state.background[0][3] is ticket and not state.quick_looks
                             and max(state.preparing.values(), default=0) <= now)
                peer_blocked = (key[1] == '127.0.0.1' and priority >= 10
                                and (yield_limit is None or now < yield_limit)
                                and _peer_blocking(key, state, priority, now)[0])
                if own_ready and not peer_blocked:
                    entry[0] = 0
                    break
        yield round((monotonic() - started) * 1000, 3)
    finally:
        with state.condition:
            state.background = [item for item in state.background if item[3] is not ticket]
            _notify_peers(key, state)


def preempted(endpoint, *, my_priority=20):
    """Return True when a live quick look or higher-priority background task needs this endpoint."""
    key = endpoint_key(endpoint)
    state = _endpoint(endpoint)
    with state.condition:
        now = monotonic()
        if state.quick_looks > 0 or max(state.preparing.values(), default=0) > now:
            return True
        if any(item[0] == 1 and item[1] < my_priority for item in state.background):
            return True
        if key[1] == '127.0.0.1' and my_priority >= 10:
            return _peer_blocking(key, state, my_priority, now)[0]
        return False
