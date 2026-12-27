"""Keep-alive HTTPS for model calls.

`urllib.request.urlopen` opens a new TCP + TLS connection per call. When the
TLS handshake is slow (security software, network gateways), every model call
pays it again; reusing connections pays it once per host.
"""
from __future__ import annotations

import http.client
import ssl
import sys
import threading
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, getproxies, proxy_bypass, urlopen as _plain_urlopen

_IDLE_PER_HOST = 4
# A prewarmed connection younger than this is assumed still open; older ones may have been closed by the server.
_FRESH_S = 15.0
# Reusing a connection that has sat idle this long usually finds it already closed.
_IDLE_DROP_S = 30.0
# Give a slow first response a fresh socket only if we shortened the caller's timeout.
_HEADERS_DEADLINE_S = 3.0
_FIELD_REUSED_HEADERS_S = 5.0
# Bound TCP+TLS handshake so a blackholed socket fails over quickly instead of burning 45s.
_CONNECT_DEADLINE_S = 3.0
_CONNECT_RETRY_DEADLINE_S = 5.0
_idle: dict[tuple[str, int, str], list[tuple[http.client.HTTPSConnection, float]]] = {}
_lock = threading.Lock()
_context = ssl.create_default_context()


class TransportTimeout(TimeoutError):
    """A socket timed out before a response was available for logging."""
    def __init__(self, message, transport):
        super().__init__(message)
        self.transport = transport


class _PooledResponse:
    def __init__(self, key, conn, response, url, transport=None, *, deadline=None):
        self._key, self._conn, self._response, self.url = key, conn, response, url
        self.status = self.code = response.status
        self.reason, self.headers = response.reason, response.headers
        self.transport = transport or {}
        self._deadline = deadline

    def read(self, *args):
        # Field responses are non-streaming JSON. Recheck the end time on
        # successive reads so a trickle of bytes cannot restart the budget.
        if self._deadline is not None and (not args or args == (-1,)) and hasattr(self._response, 'read1'):
            chunks = []
            while not self._response.isclosed():
                remaining = self._deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError('环境整理读取正文超时')
                if self._conn.sock is not None:
                    self._conn.sock.settimeout(remaining)
                block = self._response.read1(65536)
                if not block:
                    if getattr(self._response, 'length', None):
                        raise http.client.IncompleteRead(b''.join(chunks), self._response.length)
                    break
                chunks.append(block)
            return b''.join(chunks)
        return self._response.read(*args)

    def readline(self, *args):
        return self._response.readline(*args)

    def __iter__(self):
        return iter(self._response)

    def getcode(self):
        return self.status

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def close(self):
        conn, self._conn = self._conn, None
        if conn is None:
            return
        # Only a fully read response leaves the connection ready for the next request.
        if self._response.isclosed() and not self._response.will_close:
            if _park(self._key, conn):
                return
        self._response.close()
        conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _park(key, conn):
    with _lock:
        idle = _idle.setdefault(key, [])
        if len(idle) < _IDLE_PER_HOST:
            idle.append((conn, monotonic()))
            return True
    return False


def _connection(key, timeout):
    """Return (connection, reused, idle seconds); a new connection is not yet connected."""
    with _lock:
        idle = _idle.get(key) or []
        conn, since = idle.pop() if idle else (None, 0.0)
    if conn is not None:
        idle_s = monotonic() - since
        if idle_s > _IDLE_DROP_S:
            conn.close()
            return _new_connection(key, timeout), False, None
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        conn.timeout = timeout
        return conn, True, idle_s
    return _new_connection(key, timeout), False, None


def _new_connection(key, timeout):
    host, port, proxy = key
    if proxy:
        proxied = urlsplit(proxy)
        conn = http.client.HTTPSConnection(proxied.hostname, proxied.port or 80, timeout=timeout, context=_context)
        conn.set_tunnel(host, port)
        return conn
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=_context)


def _route(url):
    """Pool key and path, or None when the call must stay with plain urllib."""
    parts = urlsplit(url)
    if parts.scheme != 'https':
        return None
    proxy = '' if proxy_bypass(parts.hostname or '') else getproxies().get('https', '')
    if proxy and (urlsplit(proxy).scheme != 'http' or '@' in proxy):
        return None  # Authenticated or SOCKS proxies stay with urllib.
    path = parts.path or '/'
    if parts.query:
        path += '?' + parts.query
    return (parts.hostname or '', parts.port or 443, proxy), path


def prewarm(url: str, timeout: float = 5, count: int = 1) -> dict:
    """Keep ``count`` fresh idle TCP + TLS connections ready for concurrent calls to one host."""
    route = _route(url)
    if route is None:
        return {'status': 'unsupported'}
    key = route[0]
    count = max(1, min(count, _IDLE_PER_HOST))
    with _lock:
        idle = _idle.get(key) or []
        fresh = [since for _, since in idle if monotonic() - since < _FRESH_S]
    if len(fresh) >= count:
        return {'status': 'fresh_idle', 'idle_s': round(monotonic() - max(fresh), 1)}
    connect_ms = []
    for _ in range(count - len(fresh)):
        conn = _new_connection(key, timeout)
        started = monotonic()
        try:
            conn.connect()
        except OSError as exc:
            conn.close()
            return {'status': 'failed', 'error_type': type(exc).__name__, 'connected': len(connect_ms)}
        connect_ms.append(round((monotonic() - started) * 1000, 1))
        with _lock:
            idle = _idle.setdefault(key, [])
            if len(idle) >= _IDLE_PER_HOST:
                old, _ = idle.pop(0)
                old.close()
            idle.append((conn, monotonic()))
    return {'status': 'connected', 'connect_ms': connect_ms[0] if len(connect_ms) == 1 else connect_ms}


def retry_slow_headers_for(model: str) -> bool:
    """A gateway may serve DeepSeek under a third-party hostname."""
    return not model.lower().split('/')[-1].startswith('deepseek')


def _urlopen_local(request: Request, timeout: float = 60):
    """Drop-in for ``urllib.request.urlopen`` that reuses HTTPS connections."""
    if not isinstance(request, Request):
        return _plain_urlopen(request, timeout=timeout)
    route = _route(request.full_url)
    if route is None:
        return _plain_urlopen(request, timeout=timeout)
    key, path = route
    headers = {}
    for name, value in [('Host', urlsplit(request.full_url).netloc),
                        ('User-Agent', 'Python-urllib/%d.%d' % sys.version_info[:2]),
                        ('Connection', 'keep-alive'), *request.header_items()]:
        headers[name.title()] = value  # urllib stores 'User-agent'; avoid sending two copies.
    # Preserve the model endpoints' retry policy. Other POSTs must opt in
    # explicitly before replaying a request whose outcome is unknown.
    replay = getattr(request, "retry_after_send", None)
    if replay is None:
        replay = (request.get_method() in {"GET", "HEAD", "OPTIONS"}
                  or urlsplit(request.full_url).path.endswith("/chat/completions"))
    # Slow response headers do not establish that a DeepSeek generation
    # failed. This also covers bare requests and aliases on the official host.
    host = key[0].rstrip('.')
    retry_slow_headers = (replay and getattr(request, 'retry_slow_headers', True)
                          and host != 'deepseek.com' and not host.endswith('.deepseek.com'))
    send_attempts = 0
    stale = False
    first_attempt = None
    deadline = getattr(request, 'field_deadline', None)
    for attempt in range(2):
        if deadline is not None:
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise TransportTimeout('环境整理请求超时', {
                    'send_attempts':send_attempts, 'first_attempt':first_attempt,
                    'error_phase':'connect', 'stale_retry':stale})
        # The retry never takes another idle connection: it may be just as stale.
        conn, reused, idle_s = _connection(key, timeout) if attempt == 0 else (_new_connection(key, timeout), False, None)
        connect_ms = None
        connect_limited = False
        headers_limited = False
        phase, phase_started = 'connect', monotonic()
        try:
            if not reused:
                connect_cap = _CONNECT_DEADLINE_S if attempt == 0 else _CONNECT_RETRY_DEADLINE_S
                if timeout is None or timeout > connect_cap:
                    conn.timeout = connect_cap
                    connect_limited = True
                conn.connect()
                connect_ms = round((monotonic() - phase_started) * 1000, 1)
                if deadline is not None:
                    timeout = deadline - monotonic()
                    if timeout <= 0:
                        raise TimeoutError('环境整理连接超时')
                if connect_limited or deadline is not None:
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
            phase, sent = 'request_send', monotonic()
            phase_started = sent
            send_attempts += 1
            conn.request(request.get_method(), path, body=request.data, headers=headers)
            phase, phase_started = 'response_headers', monotonic()
            # Only the first attempt is cut short. The fresh retry keeps the caller's timeout,
            # and local MLX never reaches this pool (it is plain HTTP).
            if deadline is not None and conn.sock is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError('环境整理请求已超时')
                headers_limited = bool(replay and reused and attempt == 0
                                       and remaining > _FIELD_REUSED_HEADERS_S)
                conn.sock.settimeout(_FIELD_REUSED_HEADERS_S if headers_limited else remaining)
            elif (retry_slow_headers and attempt == 0
                    and conn.sock is not None and timeout is not None and timeout > _HEADERS_DEADLINE_S):
                conn.sock.settimeout(_HEADERS_DEADLINE_S)
                headers_limited = True
            response = conn.getresponse()
            headers_ms = round((monotonic() - sent) * 1000, 1)
            if deadline is not None and conn.sock is not None:
                conn.sock.settimeout(max(0.001, deadline - monotonic()))
            elif headers_limited and conn.sock is not None:
                conn.sock.settimeout(timeout)
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            failed_ms = round((monotonic() - phase_started) * 1000, 1)
            cut = headers_limited and isinstance(exc, TimeoutError)
            connect_cut = connect_limited and phase == 'connect' and attempt == 0 and isinstance(exc, TimeoutError)
            if isinstance(exc, TimeoutError) and not (cut or connect_cut):
                raise TransportTimeout(str(exc), {'send_attempts':send_attempts, 'error_phase':phase, 'reused':reused, 'connect_ms':connect_ms,
                    'failed_stage_ms':failed_ms, 'first_attempt':first_attempt,
                    'idle_s':round(idle_s, 1) if idle_s is not None else None, 'stale_retry':stale}) from exc
            # An idle kept-alive connection, a dead socket that never connects or returns headers,
            # or a transient gateway drop (RemoteDisconnected, reset, TLS EOF).
            if attempt == 0 and (replay or not send_attempts) and (
                cut or connect_cut or reused or isinstance(exc, http.client.RemoteDisconnected) or phase == 'connect'
            ):
                stale = True
                first_attempt = {
                    'error_type': type(exc).__name__,
                    'error_phase': phase,
                    'failed_stage_ms': failed_ms,
                    'reused': reused,
                    'idle_s': round(idle_s, 1) if idle_s is not None else None,
                    'cut': 'connect_deadline' if connect_cut else ('headers_deadline' if cut else ''),
                }
                continue
            failure = URLError(exc)
            failure.transport = {'send_attempts': send_attempts, 'error_phase': phase,
                                 'first_attempt': first_attempt, 'stale_retry': stale}
            raise failure from None
        transport = {'send_attempts': send_attempts, 'reused': reused, 'connect_ms': connect_ms, 'headers_ms': headers_ms,
                     'idle_s': round(idle_s, 1) if idle_s is not None else None, 'stale_retry': stale}
        if first_attempt:
            transport['first_attempt'] = first_attempt
        wrapped = _PooledResponse(key, conn, response, request.full_url, transport, deadline=deadline)
        if response.status >= 400:
            raise HTTPError(request.full_url, response.status, response.reason, response.headers, wrapped)
        return wrapped
    raise RuntimeError('unreachable')


def urlopen(request: Request, timeout: float = 60):
    from jshi.subject.cancellation import scoped, check
    check()
    if scoped() or getattr(request, "check_progress", None) is not None:
        from .cancellable_http import open_cancellable
        return open_cancellable(request, timeout)
    return _urlopen_local(request, timeout)
