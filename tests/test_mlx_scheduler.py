import io
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import time
from types import SimpleNamespace

import pytest

from jshi.models import mlx_scheduler
from jshi.models.routing import ProviderModel
from jshi.vision import VisionConfig
from jshi.vision.brief_model import BriefModel
from jshi.vision.jev_background import BriefWorker
from jshi.vision.model import VisionModel


def test_fast_capture_precedes_queued_writes_on_its_endpoint(monkeypatch):
    url = 'http://127.0.0.1:24681/v1'
    cfg = VisionConfig(endpoint=url.replace('127.0.0.1', 'localhost'))
    slow = VisionModel(cfg)
    fast = BriefModel(cfg)
    writer = ProviderModel({'protocol': 'mlx', 'label': 'local', 'endpoint': url}, 'writer')
    other = ProviderModel({**writer.service, 'endpoint': 'http://127.0.0.1:24682/v1'}, 'other')
    cloud = ProviderModel({**writer.service, 'protocol': 'chat', 'api_key': 'test'}, 'cloud')
    slow_started, fast_started, finish_slow, finish_fast = (Event() for _ in range(4))
    two_waiters, three_waiters = Event(), Event()
    order = []

    def slow_http(*args, **kwargs):
        slow_started.set()
        assert finish_slow.wait(5)
        return io.BytesIO(b'{}')

    def fast_http(*args):
        fast_started.set()
        assert finish_fast.wait(5)
        return 'fast'

    def writer_http(self, packet):
        label = json.loads(packet.data)['messages'][0]['content']
        order.append(label)
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    # Start each writer only once its predecessor holds a place in the queue.
    condition = mlx_scheduler._endpoint(url)
    wait_for = condition.condition.wait_for

    def inspect_queue(predicate, timeout=None):
        if len(condition.background) == 2:
            two_waiters.set()
        if len(condition.background) == 3:
            three_waiters.set()
        return wait_for(predicate, timeout)

    monkeypatch.setattr(condition.condition, 'wait_for', inspect_queue)
    monkeypatch.setattr('jshi.vision.model.urlopen', slow_http)
    monkeypatch.setattr(fast, '_describe', fast_http)
    monkeypatch.setattr(ProviderModel, '_open', writer_http)

    def write(model, purpose):
        return model.chat([{'role': 'user', 'content': purpose}], purpose=purpose).text

    with ThreadPoolExecutor(max_workers=6) as pool:
        try:
            first = pool.submit(slow._send, {})
            assert slow_started.wait(2)
            second = pool.submit(write, writer, 'write_zone')
            assert two_waiters.wait(2)
            third = pool.submit(write, writer, 'voice_jev_scene')
            assert three_waiters.wait(2)
            brief = pool.submit(fast.describe, context={}, images=[{}], timeout=5)
            assert fast_started.wait(2)
            assert pool.submit(write, other, 'vision').result(2) == 'ok'
            assert pool.submit(write, cloud, 'write_zone').result(2) == 'ok'
            finish_slow.set()
            assert first.result(2) == {}
            assert order == ['vision', 'write_zone']
            finish_fast.set()
            assert brief.result(2) == 'fast'
            assert second.result(2) == third.result(2) == 'ok'
            assert order == ['vision', 'write_zone', 'write_zone', 'voice_jev_scene']
        finally:
            finish_slow.set()
            finish_fast.set()


def test_replacing_or_cancelling_pending_capture_releases_priority(monkeypatch):
    cfg = VisionConfig(endpoint='http://127.0.0.1:24683/v1')
    worker = BriefWorker(None, cfg, BriefModel(cfg))
    state = mlx_scheduler._endpoint(cfg.endpoint)
    started, finish = Event(), Event()
    finished_frames = []

    def produce(subject, frame, deadline):
        started.set()
        assert finish.wait(5)
        finished_frames.append(frame)

    monkeypatch.setattr(worker, '_produce', produce)
    try:
        worker.submit('stone', 'one', time())
        assert started.wait(2)
        worker.submit('stone', 'two', time())
        worker.submit('stone', 'three', time())
        assert state.quick_looks == 2
        with ThreadPoolExecutor(max_workers=1) as pool:
            closing = pool.submit(worker.close)
            try:
                with worker.condition:
                    assert worker.condition.wait_for(lambda: worker.closed, timeout=2)
                    assert state.quick_looks == 1
            finally:
                finish.set()
            closing.result(2)
        assert state.quick_looks == 0
        assert finished_frames == ['one']
    finally:
        finish.set()
        worker.close()


def test_background_slot_released_on_cancelled_stream_and_transport_error(monkeypatch):
    url = 'http://127.0.0.1:24684/v1'
    model = ProviderModel({'protocol': 'mlx', 'label': 'local', 'endpoint': url}, 'writer')
    state = mlx_scheduler._endpoint(url)
    monkeypatch.setattr(model, '_messages', lambda request: [])
    monkeypatch.setattr(model, '_open', lambda packet: io.BytesIO(
        b'data: {"choices":[{"delta":{"content":"part"}}]}\n'))
    stream = model.generate_stream(SimpleNamespace(purpose='write_zone'))
    try:
        assert next(stream) == 'part'
        assert len(state.background) == 1
    finally:
        stream.close()
    assert not state.background

    def broken(packet):
        raise OSError('test transport error')

    monkeypatch.setattr(model, '_open', broken)
    with pytest.raises(OSError, match='test transport error'):
        model.chat([], purpose='voice_jev_scene')
    assert not state.background


def test_busy_local_queue_expires_without_sending_and_releases_ticket(monkeypatch):
    url = 'http://127.0.0.1:24685/v1'
    state = mlx_scheduler._endpoint(url)
    model = ProviderModel({'protocol': 'mlx', 'label': 'local', 'endpoint': url},
                          'local', timeout=0.03, route='vision')
    monkeypatch.setattr(model, '_open', lambda payload: pytest.fail('expired work reached transport'))
    with mlx_scheduler.quick_look(url), pytest.raises(mlx_scheduler.LocalQueueBusy):
        model.chat([])
    assert not state.background
    with mlx_scheduler.background_slot(url):
        assert len(state.background) == 1


def test_continuous_quick_looks_cannot_hold_field_worker_indefinitely():
    from jshi.vision.jev_background import BriefWorker

    worker = BriefWorker(None, SimpleNamespace(sample_seconds=0.01), None)
    worker.future = object()  # Represent a stream without a gap between quick looks.
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(worker.before_deep_observation, True)
            try:
                future.result(timeout=1)
            finally:
                worker.close()
    finally:
        worker.close()
