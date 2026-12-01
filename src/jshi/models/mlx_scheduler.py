"""Admission to one local MLX server, shared by vision and scene writers."""
from collections import deque
from contextlib import contextmanager
from threading import Condition, Lock
from time import monotonic
from urllib.parse import urlsplit
from weakref import WeakValueDictionary


# An unstarted writer can yield after one default camera sampling interval.
BACKGROUND_QUEUE_LIMIT_S = 2.0


class LocalQueueBusy(RuntimeError):
    def __init__(self, elapsed_ms):
        self.elapsed_ms = elapsed_ms
        super().__init__(f'本机模型繁忙，后台请求等待 {elapsed_ms / 1000:.2f} 秒后已退出排队')


class _Endpoint:
    def __init__(self):
        self.condition = Condition()
        self.quick_looks = 0
        self.background = deque()


_endpoints = WeakValueDictionary()
_lock = Lock()


def _endpoint(url):
    address = urlsplit(url)
    # BriefModel connects to IPv4 explicitly when configured with localhost.
    host = '127.0.0.1' if address.hostname == 'localhost' else address.hostname
    key = address.scheme, host, address.port or (443 if address.scheme == 'https' else 80)
    with _lock:
        state = _endpoints.get(key)
        if state is None:
            state = _endpoints[key] = _Endpoint()
        return state


@contextmanager
def quick_look(endpoint):
    """A new capture can start immediately, including while a prior write is in flight."""
    state = _endpoint(endpoint)
    with state.condition:
        state.quick_looks += 1
    try:
        yield
    finally:
        with state.condition:
            state.quick_looks -= 1
            state.condition.notify_all()


@contextmanager
def background_slot(endpoint, *, timeout=BACKGROUND_QUEUE_LIMIT_S):
    """Serve writers in arrival order and give pending quick looks first use of the server."""
    state = _endpoint(endpoint)
    ticket = object()
    started = monotonic()
    with state.condition:
        state.background.append(ticket)
    try:
        with state.condition:
            admitted = state.condition.wait_for(
                lambda: state.background[0] is ticket and not state.quick_looks,
                timeout=min(timeout, BACKGROUND_QUEUE_LIMIT_S))
            if not admitted:
                raise LocalQueueBusy(round((monotonic() - started) * 1000, 3))
        yield round((monotonic() - started) * 1000, 3)
    finally:
        with state.condition:
            state.background.remove(ticket)
            state.condition.notify_all()
