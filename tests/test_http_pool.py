"""Tests for HTTPS connect timeout bounding and retry in http_pool."""
from types import SimpleNamespace
from urllib.request import Request

import pytest

from jshi.models import http_pool


class _FakeSock:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class _FakeResponse:
    status = 200
    reason = 'OK'
    headers = {}
    will_close = True

    def isclosed(self):
        return True

    def close(self):
        pass


def test_urlopen_local_caps_connect_timeout_and_retries_fresh_socket(monkeypatch):
    seen_connect_timeouts = []
    socks = []
    closed = []

    class FakeConn:
        def __init__(self, idx, timeout):
            self.idx = idx
            self.timeout = timeout
            self.sock = None

        def connect(self):
            seen_connect_timeouts.append(self.timeout)
            if self.idx == 0:
                raise TimeoutError('handshake stalled')
            self.sock = _FakeSock()
            socks.append(self.sock)

        def request(self, method, path, body=None, headers=None):
            pass

        def getresponse(self):
            return _FakeResponse()

        def close(self):
            closed.append(self.idx)

    counter = {'n': 0}

    def fake_new_conn(key, timeout):
        idx = counter['n']
        counter['n'] += 1
        return FakeConn(idx, timeout)

    monkeypatch.setattr(http_pool, '_new_connection', fake_new_conn)
    monkeypatch.setattr(http_pool, '_idle', {})

    req = Request('https://api.example.test/v1/chat/completions', data=b'{}', method='POST')
    with http_pool._urlopen_local(req, timeout=45.0) as resp:
        assert resp.status == 200
        assert resp.transport['stale_retry'] is True
        assert resp.transport['send_attempts'] == 1
        assert resp.transport['first_attempt']['error_phase'] == 'connect'
        assert resp.transport['first_attempt']['cut'] == 'connect_deadline'

    assert seen_connect_timeouts == [
        http_pool._CONNECT_DEADLINE_S,
        http_pool._CONNECT_RETRY_DEADLINE_S,
    ]
    assert socks[0].timeouts[0] == 45.0
    assert 0 in closed


def test_urlopen_local_raises_transport_timeout_when_both_connects_timeout(monkeypatch):
    seen_connect_timeouts = []

    class FakeConn:
        def __init__(self, timeout):
            self.timeout = timeout
            self.sock = None

        def connect(self):
            seen_connect_timeouts.append(self.timeout)
            raise TimeoutError('handshake stalled')

        def close(self):
            pass

    monkeypatch.setattr(http_pool, '_new_connection', lambda key, timeout: FakeConn(timeout))
    monkeypatch.setattr(http_pool, '_idle', {})

    req = Request('https://api.example.test/v1/chat/completions', data=b'{}', method='POST')
    with pytest.raises(http_pool.TransportTimeout) as exc_info:
        http_pool._urlopen_local(req, timeout=45.0)

    assert seen_connect_timeouts == [
        http_pool._CONNECT_DEADLINE_S,
        http_pool._CONNECT_RETRY_DEADLINE_S,
    ]
    assert exc_info.value.transport['error_phase'] == 'connect'
    assert exc_info.value.transport['send_attempts'] == 0
    assert exc_info.value.transport['stale_retry'] is True
    assert exc_info.value.transport['first_attempt']['cut'] == 'connect_deadline'
