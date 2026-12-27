"""Cancellable HTTP boundary. Worker owns only transport, never business state."""
import multiprocessing
from time import monotonic
from email.message import Message
from urllib.request import Request
from urllib.error import HTTPError, URLError


def _worker(pipe, spec, timeout):
    from .http_pool import _urlopen_local
    response = None
    try:
        request = Request(spec[0], data=spec[1], headers=spec[2], method=spec[3])
        request.retry_after_send = spec[4]
        request.retry_slow_headers = spec[5]
        request.field_deadline = spec[6]
        pipe.send(("ready", None))
        try:
            response = _urlopen_local(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        transport = getattr(response, "transport", None) or getattr(
            getattr(response, "fp", None), "transport", {}
        )
        pipe.send(("opened", (response.status, list(response.headers.items()),
                              getattr(response, "reason", ""), transport)))
        while True:
            method, size = pipe.recv()
            if method == "close":
                return
            pipe.send(("data", getattr(response, method)(size)))
    except (EOFError, BrokenPipeError):
        pass
    except BaseException as exc:
        try:
            pipe.send(("error", (type(exc).__name__, str(exc), getattr(exc, "transport", None))))
        except (EOFError, BrokenPipeError):
            pass
    finally:
        if response is not None:
            response.close()
        pipe.close()


class CancellableResponse:
    def __init__(self, request, timeout):
        self._started = monotonic()
        self.transport = {}
        # Only the parent observes turn progress. The worker owns HTTP alone.
        self._check_progress = getattr(request, "check_progress", None)
        context = multiprocessing.get_context("spawn")
        self.pipe, child = context.Pipe()
        self.process = context.Process(target=_worker, args=(child,
            (request.full_url, request.data, dict(request.header_items()), request.get_method(),
             getattr(request, "retry_after_send", None), getattr(request, "retry_slow_headers", True),
             getattr(request, "field_deadline", None)),
             timeout), daemon=True)
        self.closed = False
        self.url = request.full_url
        try:
            self.process.start()
        except BaseException:
            self.pipe.close()
            self.process.close()
            raise
        finally:
            child.close()
        try:
            status, headers, self.reason, transport = self._receive()
            self.transport.update(transport)
            self.transport["headers_ready_ms"] = round((monotonic() - self._started) * 1000, 1)
            self.status = self.code = status
            self.headers = Message()
            for key, value in headers:
                self.headers[key] = value
        except BaseException:
            self.close()
            raise

    def _receive(self):
        from jshi.subject.cancellation import check
        try:
            while True:
                while True:
                    ready = self.pipe.poll(.025)
                    check()
                    if self._check_progress is not None:
                        self._check_progress()
                    if ready:
                        break
                    if not self.process.is_alive():
                        raise URLError("模型请求进程意外退出")
                kind, value = self.pipe.recv()
                if kind != "ready":
                    break
                self.transport["worker_ready_ms"] = round((monotonic() - self._started) * 1000, 1)
            if kind == "error":
                self.transport.update(value[2] or {})
                if value[0] == "TransportTimeout":
                    from .http_pool import TransportTimeout
                    raise TransportTimeout(value[1], value[2])
                if value[0] in {"TimeoutError", "socket.timeout"}:
                    raise TimeoutError(value[1])
                raise URLError(value[1])
            return value
        except BaseException as exc:
            self.close()
            exc.transport = self.transport
            raise

    def _read(self, method, size):
        from jshi.subject.cancellation import check
        check()
        self.pipe.send((method, size))
        return self._receive()

    def read(self, size=-1):
        return self._read("read", size)

    def readline(self, size=-1):
        return self._read("readline", size)

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def getcode(self):
        return self.status

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def close(self):
        if self.closed:
            return
        self.closed = True
        started = monotonic()
        try:
            self.pipe.send(("close", None))
        except (OSError, EOFError):
            pass
        self.process.join(.1)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join()  # Do not release cognition ownership before actual exit.
        self.pipe.close()
        self.process.close()
        self.transport["worker_close_ms"] = round((monotonic() - started) * 1000, 1)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_cancellable(request, timeout):
    response = CancellableResponse(request, timeout)
    if response.status is not None and response.status >= 400:
        raise HTTPError(request.full_url, response.status, response.reason, response.headers, response)
    return response
