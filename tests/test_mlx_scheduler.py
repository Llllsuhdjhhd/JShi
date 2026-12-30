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


def test_arrival_during_capture_ownership_check_has_priority(monkeypatch):
    endpoint = 'http://127.0.0.1:24685/v1'
    checking, finish_check, waiting_again, sent = (Event() for _ in range(4))
    checks = 0
    def current():
        nonlocal checks
        checks += 1
        if checks == 2:  # The second ownership check is immediately before HTTP admission.
            checking.set()
            assert finish_check.wait(3)
        return True
    state = mlx_scheduler._endpoint(endpoint)
    wait = state.condition.wait
    def wait_for_fast(timeout):
        waiting_again.set()
        return wait(timeout)
    monkeypatch.setattr(state.condition, 'wait', wait_for_fast)
    def background():
        with mlx_scheduler.background_scope(current), mlx_scheduler.background_slot(endpoint):
            sent.set()
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(background)
        try:
            assert checking.wait(2)
            with mlx_scheduler.quick_look(endpoint):
                finish_check.set()
                assert waiting_again.wait(2) and not sent.is_set()
            future.result(2)
            assert sent.is_set()
        finally:
            finish_check.set()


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
    wait = condition.condition.wait

    def inspect_queue(timeout=None):
        if len(condition.background) == 2:
            two_waiters.set()
        if len(condition.background) == 3:
            three_waiters.set()
        return wait(timeout)

    monkeypatch.setattr(condition.condition, 'wait', inspect_queue)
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
        assert len(state.preparing) == 2
        with ThreadPoolExecutor(max_workers=1) as pool:
            closing = pool.submit(worker.close)
            try:
                with worker.condition:
                    assert worker.condition.wait_for(lambda: worker.closed, timeout=2)
                    assert len(state.preparing) == 1
            finally:
                finish.set()
            closing.result(2)
        assert not state.preparing and state.quick_looks == 0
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


@pytest.mark.parametrize('phase', ['visual_current', 'visual_evidence', 'visual_relation'])
def test_routed_field_segments_keep_foreground_priority_and_small_output(monkeypatch, phase):
    url = 'http://127.0.0.1:24687/v1'
    provider = ProviderModel({'protocol':'mlx', 'label':'local', 'endpoint':url},
                             'qwen', effort='low', timeout=.03, route='vision')
    schema = {'type':'json_schema', 'json_schema':{'name':phase, 'strict':True,
              'schema':{'type':'object', 'properties':{}, 'required':[], 'additionalProperties':False}}}
    sent = []

    def send(request):
        sent.append(json.loads(request.data))
        return io.BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"stop"}]}')

    monkeypatch.setattr(provider, '_open', send)
    with mlx_scheduler.quick_look(url), pytest.raises(mlx_scheduler.LocalQueueBusy):
        provider.chat([], 100, response_format=schema, purpose=phase)
    assert not sent
    provider.chat([], 100, response_format=schema, purpose=phase)
    assert len(sent) == 1
    assert sent[0]['max_tokens'] == 100 and not sent[0]['enable_thinking']
    assert 'thinking_budget' not in sent[0]


def test_face_preparation_yields_only_until_the_original_capture_deadline(tmp_path, monkeypatch):
    from jshi.vision import VisionService, VisionStore
    from tests.test_vision import image

    url = 'http://localhost:24686/v1'
    cfg = VisionConfig(endpoint=url, face_enabled=True, brief_deadline_seconds=.25)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone', 'session')
    service = VisionService(store, cfg)
    preparing, release = Event(), Event()

    def slow_face(*args, **kwargs):
        preparing.set()
        assert release.wait(3)
        return []

    def unexpected_http(*args, **kwargs):
        pytest.fail('expired capture reached the model')

    monkeypatch.setattr(service.modules, 'analyze', slow_face)
    monkeypatch.setattr(service.brief_worker.model, '_describe', unexpected_http)
    # This test exercises admission, without doing a periodic background inference.
    monkeypatch.setattr(service, '_schedule_online', lambda *args, **kwargs: None)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                frame = pool.submit(service.submit, 'stone', image(), time(), 'camera',
                                    clock={'capture_id':'session'})
                assert preparing.wait(2)
                with pytest.raises(mlx_scheduler.LocalQueueBusy):
                    with mlx_scheduler.background_slot(url, timeout=.01):
                        pytest.fail('background admitted before the frame was ready')
                # The face worker is still running. Its expired reservation must
                # not delay the next background segment indefinitely.
                with mlx_scheduler.background_slot(url, timeout=1):
                    assert not frame.done()
                release.set()
                assert frame.result(timeout=2)
                assert service.brief_worker.future is None
            finally:
                release.set()
    finally:
        service.close()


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


def test_background_slot_prioritizes_higher_priority_over_experience_and_strips_send_marker(monkeypatch):
    url = 'http://127.0.0.1:24689/v1'
    state = mlx_scheduler._endpoint(url)
    holder_started, two_queued, release_holder = Event(), Event(), Event()
    order = []

    wait = state.condition.wait

    def inspect_wait(timeout=None):
        if len(state.background) == 3:
            two_queued.set()
        return wait(timeout)

    monkeypatch.setattr(state.condition, 'wait', inspect_wait)

    def run_task(label, priority):
        with mlx_scheduler.background_slot(url, timeout=5, priority=priority):
            order.append(label)
            if label == 'holder':
                holder_started.set()
                assert release_holder.wait(3)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_holder = pool.submit(run_task, 'holder', 10)
        assert holder_started.wait(2)
        f_exp = pool.submit(run_task, 'experience', 20)
        f_vis = pool.submit(run_task, 'slow_group', 0)
        assert two_queued.wait(2)
        release_holder.set()
        for f in (f_holder, f_exp, f_vis):
            f.result(timeout=3)
    assert order == ['holder', 'slow_group', 'experience']

    # Verify VisionModel caps local_mlx environment_experience max_tokens and strips _mlx_priority
    model = VisionModel(VisionConfig(endpoint=url))
    sent_payloads = []
    seen_priorities = []

    def fake_urlopen(req, timeout=None):
        sent_payloads.append(json.loads(req.data.decode('utf-8')))
        sse = (
            'data: {"choices":[{"delta":{"content":"{\\"ok\\":true}"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ).encode('utf-8')
        return io.BytesIO(sse)

    real_slot = mlx_scheduler.background_slot

    def spy_slot(ep, *, timeout=12.0, priority=10):
        seen_priorities.append(priority)
        return real_slot(ep, timeout=timeout, priority=priority)

    monkeypatch.setattr('jshi.vision.model.urlopen', fake_urlopen)
    monkeypatch.setattr('jshi.vision.model.background_slot', spy_slot)
    out = model.background_json('test', material={'a': 1}, response_schema={'name': 'environment_experience', 'type': 'object'})
    assert out == {'ok': True}
    assert seen_priorities == [20]
    assert sent_payloads[0]['max_tokens'] == 2400
    assert sent_payloads[0]['stream'] is True
    assert '_mlx_priority' not in sent_payloads[0]
    assert '_mlx_preemptible' not in sent_payloads[0]


def test_standalone_photo_archive_rejects_dropped_stream_even_after_valid_json(monkeypatch):
    url = 'http://127.0.0.1:24690/v1'
    model = VisionModel(VisionConfig(endpoint=url))
    def dropped(request, timeout):
        payload = json.loads(request.data)
        assert payload['stream'] and not any(key.startswith('_') for key in payload)
        assert mlx_scheduler._endpoint(url).background[0][1] == 20
        return io.BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n')
    monkeypatch.setattr('jshi.vision.model.urlopen', dropped)
    with pytest.raises(RuntimeError, match='中途结束'):
        model.review_archive('person', [('图', '', '', b'image')])


def test_background_experience_stream_preempts_on_quick_look(monkeypatch):
    url = 'http://127.0.0.1:24690/v1'
    model = VisionModel(VisionConfig(endpoint=url))

    class PreemptingStream:
        def __init__(self):
            self.ctx = None
            self.calls = 0
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

        def __iter__(self):
            return self

        def __next__(self):
            self.calls += 1
            if self.calls == 1:
                return b'data: {"choices":[{"delta":{"content":"{\\"V1\\":["},"finish_reason":null}]}\n\n'
            if self.calls == 2:
                self.ctx = mlx_scheduler.quick_look(url)
                self.ctx.__enter__()
                return b'data: {"choices":[{"delta":{"content":"123"},"finish_reason":null}]}\n\n'
            raise AssertionError('stream should have aborted before third chunk')

    stream_obj = PreemptingStream()
    monkeypatch.setattr('jshi.vision.model.urlopen', lambda req, timeout=None: stream_obj)
    try:
        with pytest.raises(mlx_scheduler.LocalQueueBusy):
            model.background_json('test', material={'a': 1}, response_schema={'name': 'environment_experience', 'type': 'object'})
        assert stream_obj.closed is True
    finally:
        if stream_obj.ctx is not None:
            stream_obj.ctx.__exit__(None, None, None)


def test_archive_budget_preserves_complete_json_and_rejects_partial_records():
    record = {'V1': [{'内容': '甲' * 250} for _ in range(5)]}
    text = json.dumps(record, ensure_ascii=False)
    def send(payload):
        assert payload['max_tokens'] == 2400
        return {'choices': [{'message': {'content': text}, 'finish_reason': 'length'}]}
    model = VisionModel(VisionConfig(endpoint='http://127.0.0.1:24690/v1'), send)
    schema = {'name': 'environment_experience'}
    assert model.background_json('test', response_schema=schema) == record
    text = text[:-1]
    with pytest.raises(ValueError, match='重复的连续 16 字符片段') as exc:
        model.background_json('test', response_schema=schema)
    assert '甲' not in str(exc.value)


@pytest.mark.parametrize('interrupt', [True, False])
def test_managed_vision_archive_yields_to_live_work(monkeypatch, interrupt):
    url = 'http://127.0.0.1:24690/v1'
    provider = ProviderModel({'protocol': 'mlx', 'endpoint': url, 'label': 'local'}, 'local', route='vision')
    fmt = {'type': 'json_schema', 'json_schema': {'name': 'environment_experience', 'schema': {'type': 'object'}}}
    stream = io.BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"length"}]}\n'
                        b'data: [DONE]\n')
    def send(packet):
        assert json.loads(packet.data)['stream'] is True
        return stream
    monkeypatch.setattr(provider, '_open', send)
    monkeypatch.setattr('jshi.models.routing.preempted', lambda endpoint, my_priority: interrupt and my_priority == 20)
    if interrupt:
        with pytest.raises(mlx_scheduler.LocalQueueBusy):
            provider.chat([], 2400, response_format=fmt)
    else:
        response = provider.chat([], 2400, response_format=fmt)
        assert response.text == '{}' and response.metadata['finish_reason'] == 'length'
    assert stream.closed


def test_write_zone_yields_to_cross_port_quick_look_and_live_vision():
    writer_url = 'http://127.0.0.1:24691/v1'
    brief_url = 'http://127.0.0.1:24692/v1'
    slow_url = 'http://127.0.0.1:24693/v1'
    started = Event()
    entered = Event()

    def run_writer():
        started.set()
        with mlx_scheduler.background_slot(writer_url, timeout=3, priority=10):
            entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        with mlx_scheduler.quick_look(brief_url):
            fut = pool.submit(run_writer)
            assert started.wait(2)
            assert not entered.wait(0.08)
        assert entered.wait(2)
        fut.result(2)

        started.clear()
        entered.clear()
        with mlx_scheduler.background_slot(slow_url, timeout=3, priority=0):
            fut = pool.submit(run_writer)
            assert started.wait(2)
            assert not entered.wait(0.08)
        assert entered.wait(2)
        fut.result(2)


def test_cross_port_write_zone_admits_after_yield_limit_while_archive_preempts(monkeypatch):
    writer_url = 'http://127.0.0.1:24694/v1'
    slow_url = 'http://127.0.0.1:24695/v1'
    brief_url = 'http://127.0.0.1:24696/v1'
    monkeypatch.setattr(mlx_scheduler, 'CROSS_PORT_YIELD_LIMIT_S', 0.05)

    with mlx_scheduler.background_slot(slow_url, timeout=3, priority=0):
        with mlx_scheduler.background_slot(writer_url, timeout=1, priority=10) as waited_ms:
            assert waited_ms >= 40
        with mlx_scheduler.background_scope(None, queue_wait=0), pytest.raises(mlx_scheduler.LocalQueueBusy):
            with mlx_scheduler.background_slot(writer_url, timeout=1, priority=20):
                pytest.fail('archive must not bypass active cross-port live vision')
        assert mlx_scheduler.preempted(writer_url, my_priority=20) is True
        assert mlx_scheduler.preempted(writer_url, my_priority=10) is True
        assert mlx_scheduler.preempted(writer_url, my_priority=0) is False

    with mlx_scheduler.quick_look(brief_url):
        assert mlx_scheduler.preempted(writer_url, my_priority=20) is True
        assert mlx_scheduler.preempted(writer_url, my_priority=10) is True
    assert mlx_scheduler.preempted(writer_url, my_priority=20) is False


def test_dedicated_vision_recovers_schema_purpose_and_orders_ahead_of_place_recall(monkeypatch):
    url = 'http://127.0.0.1:24697/v1'
    provider = ProviderModel({'protocol': 'mlx', 'endpoint': url, 'label': 'local'}, 'local', route='vision')
    state = mlx_scheduler._endpoint(url)
    holder_started, release_holder, both_queued = Event(), Event(), Event()
    order = []
    logged = []

    wait = state.condition.wait

    def inspect_wait(timeout=None):
        if len(state.background) == 3:
            both_queued.set()
        return wait(timeout)

    def fake_open(packet):
        return io.BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"stop"}]}')

    def fake_log(self, *args, **kwargs):
        logged.append(kwargs.get('purpose'))

    monkeypatch.setattr(state.condition, 'wait', inspect_wait)
    monkeypatch.setattr(provider, '_open', fake_open)
    monkeypatch.setattr(ProviderModel, '_log', fake_log)

    def run_holder():
        with mlx_scheduler.background_slot(url, timeout=5, priority=10):
            holder_started.set()
            assert release_holder.wait(3)

    def call_schema(name):
        fmt = {'type': 'json_schema', 'json_schema': {'name': name, 'schema': {'type': 'object'}}}
        provider.chat([], 64, response_format=fmt)
        order.append(name)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_holder = pool.submit(run_holder)
        assert holder_started.wait(2)
        f_recall = pool.submit(call_schema, 'place_unit_recognition')
        f_live = pool.submit(call_schema, 'visual_slow_group')
        assert both_queued.wait(2)
        release_holder.set()
        for f in (f_holder, f_recall, f_live):
            f.result(timeout=3)
    assert order == ['visual_slow_group', 'place_unit_recognition']
    assert 'visual_slow_group' in logged and 'place_unit_recognition' in logged
