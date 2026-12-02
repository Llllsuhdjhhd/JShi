from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from queue import Queue
from socket import socketpair

import pytest

from jshi.models.mlx_scheduler import LocalQueueBusy, background_slot
from jshi.vision import VisionConfig
from jshi.vision.brief_model import BriefModel
from jshi.vision.jev_background import BriefWorker


@pytest.fixture
def brief(monkeypatch):
    peers = Queue()
    sockets = []

    class LocalConnection(HTTPConnection):
        def connect(self):
            self.sock, peer = socketpair()
            sockets.append(peer)
            peers.put(peer)

    monkeypatch.setattr('jshi.vision.brief_model.HTTPConnection', LocalConnection)
    model = BriefModel(VisionConfig(endpoint='http://127.0.0.1:24569/v1'))
    try:
        yield model, peers
    finally:
        model.close()
        for sock in sockets:
            sock.close()


def describe(model, timeout):
    return model.describe(context={}, images=[{'label': '本帧', 'image': b'a'}], timeout=timeout)


def complete(peer):
    body = b'{"choices":[{"message":{"content":"ok"}}]}'
    headers = f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n'.encode()
    peer.sendall(headers + body)


def test_expired_post_keeps_priority_while_fresh_sample_can_finish(brief):
    model, peers = brief
    with pytest.raises(TimeoutError):
        describe(model, .15)
    first = peers.get(timeout=1)
    with pytest.raises(LocalQueueBusy), background_slot(model.config.endpoint, timeout=.02):
        pytest.fail('writer started during an outstanding quick look')

    with ThreadPoolExecutor(max_workers=1) as pool:
        fresh = pool.submit(describe, model, 1.5)
        complete(peers.get(timeout=1))
        assert fresh.result(2) == 'ok'

    with pytest.raises(TimeoutError):
        describe(model, .15)
    second = peers.get(timeout=1)
    with pytest.raises(TimeoutError, match='收尾'):
        describe(model, 1.5)
    assert peers.empty()

    complete(first)
    with pytest.raises(LocalQueueBusy), background_slot(model.config.endpoint, timeout=.02):
        pytest.fail('writer started before the last quick look finished')
    complete(second)
    with background_slot(model.config.endpoint, timeout=1):
        pass


@pytest.mark.parametrize('stop', ['deadline', 'worker_close', 'peer_error'])
def test_drain_releases_waiting_writer_and_finishes_reader(brief, monkeypatch, stop):
    model, peers = brief
    if stop == 'deadline':
        monkeypatch.setattr('jshi.vision.brief_model.RESPONSE_DRAIN_SECONDS', .2)
    with pytest.raises(TimeoutError):
        describe(model, .15)
    peer = peers.get(timeout=1)
    with model._lock:
        reader, = model._reads
    if stop == 'worker_close':
        BriefWorker(None, model.config, model).close()
        assert not reader.is_alive()
    elif stop == 'peer_error':
        peer.close()
    with background_slot(model.config.endpoint, timeout=1):
        pass
    reader.join(1)
    assert not reader.is_alive()
    with model._lock:
        assert not model._reads
