"""A busy MLX endpoint should defer archive work before it spends any model tokens."""
from contextlib import nullcontext
from io import BytesIO
from threading import Event
from time import monotonic
from urllib.parse import urlsplit

import pytest

from jshi.models import call_log, mlx_scheduler as scheduler
from jshi.models.routing import ProviderModel
from jshi.vision import archive
from jshi.vision.service import VisionService
from tests.test_archive_experience import Review
from tests.test_vision import snapshot, store


ENDPOINT = 'http://127.0.0.1:24696/v1'
PEER = 'http://localhost:24697/v1'


class LocalReview(Review):
    def local_vision_route(self):
        return 'local', urlsplit(ENDPOINT)


def add_view(store):
    s = snapshot(store, 'red', 1_700_000_000, '桌上一本书')
    store.record_place('stone', s['frame'], '客厅', '桌', s['description'], '一次')


def test_busy_streak_doubles_caps_requeues_once_and_resets(store, monkeypatch):
    add_view(store)
    windows = []
    finished = Event()

    def record(endpoint, stopping, *, earliest, deadline, quiet, retry_since):
        assert endpoint == ENDPOINT
        if retry_since is not None:
            windows.append(round(deadline - retry_since))

    monkeypatch.setattr(archive, 'wait_for_archive_idle', record)

    class Interruptions(LocalReview):
        def review_archive(self, kind, inputs):
            if len(windows) < 6:
                raise scheduler.LocalQueueBusy(1)
            finished.set()
            return super().review_archive(kind, inputs)

    service = VisionService(store, store.config, Interruptions())
    worker = service.archive_experience
    try:
        worker.read('stone', 'place', '客厅')
        assert finished.wait(3)
        cards, _ = worker.read('stone', 'place', '客厅', wait=True)
        assert cards[0]['archive_description'] == '画面 0'
        assert windows == [2, 4, 8, 16, 30, 30]
        assert worker.busy_delay == 0
        assert len(worker.jobs) == len(service.model.calls) == 1
        with store.db() as db:
            assert db.execute('select count(*) from calls').fetchone()[0] == 1
    finally:
        service.close()


def test_idle_wakes_archive_without_queueing_and_bursts_extend_quiet_window(monkeypatch):
    # A priority-10 writer on another loopback port releases at 101.0.
    # A camera burst finishes at 101.5, restarting the one-second quiet interval.
    clock = [100.0]
    monkeypatch.setattr(scheduler, 'monotonic', lambda: clock[0])
    state = scheduler._endpoint(ENDPOINT)
    peer = scheduler.background_slot(PEER, priority=10, purpose='write_zone')
    peer.__enter__()
    released = burst = False

    def advance(timeout):
        nonlocal released, burst
        assert not state.background and timeout > 0
        clock[0] += timeout
        if not released and clock[0] >= 101:
            released = True
            peer.__exit__(None, None, None)
        if not burst and clock[0] >= 101.5:
            burst = True
            with scheduler.quick_look(ENDPOINT):
                pass

    monkeypatch.setattr(state.condition, 'wait', advance)
    try:
        scheduler.wait_for_archive_idle(ENDPOINT, Event(), earliest=100.5, deadline=130,
                                        quiet=1, retry_since=100)
        assert clock[0] == pytest.approx(102.5)
    finally:
        if not released:
            peer.__exit__(None, None, None)


def test_reservation_deadline_wakes_archive_even_if_face_worker_has_not_returned(monkeypatch):
    clock = [100.]
    state = scheduler._endpoint(ENDPOINT)
    monkeypatch.setattr(scheduler, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(state.condition, 'wait', lambda timeout: clock.__setitem__(0, clock[0] + timeout))
    with scheduler.quick_look(PEER, until=103):
        scheduler.wait_for_archive_idle(ENDPOINT, Event(), earliest=102, deadline=130,
                                        quiet=1, retry_since=100)
        assert clock[0] == pytest.approx(104)


@pytest.mark.parametrize('blocked', [False, True])
def test_retry_deadline_bounds_wait_but_never_overrides_busy_camera(monkeypatch, blocked):
    clock = [100.]
    state = scheduler._endpoint(ENDPOINT)
    monkeypatch.setattr(scheduler, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(state.condition, 'wait', lambda timeout: clock.__setitem__(0, clock[0] + timeout))
    with scheduler.quick_look(ENDPOINT) if blocked else nullcontext():
        scheduler.wait_for_archive_idle(ENDPOINT, Event(), earliest=102, deadline=108,
                                        quiet=1, retry_since=100)
        assert clock[0] == pytest.approx(108)
        assert not state.background
        if blocked:
            with pytest.raises(scheduler.LocalQueueBusy), scheduler.background_slot(
                    ENDPOINT, priority=20, timeout=0):
                pytest.fail('a retry may not displace a quick look')


def test_busy_camera_records_no_call_and_close_cancels_idle_wait(store, monkeypatch):
    add_view(store)
    sleeping = Event()
    state = scheduler._endpoint(ENDPOINT)
    wait = state.condition.wait

    def observe(timeout):
        sleeping.set()
        return wait(timeout)

    monkeypatch.setattr(state.condition, 'wait', observe)
    service = VisionService(store, store.config, LocalReview())
    worker = service.archive_experience
    with scheduler.quick_look(PEER):
        try:
            worker.read('stone', 'place', '客厅')
            assert sleeping.wait(2)
            assert not state.background
            worker.read('stone', 'place', '客厅')
            assert len(worker.jobs) == 1
            start = monotonic()
        finally:
            service.close()
        assert monotonic() - start < 2
    assert not service.model.calls
    assert all(job.done() for job, _ in worker.jobs.values())


def test_stale_selection_is_rechecked_after_idle_wait(store, monkeypatch):
    add_view(store)
    service = VisionService(store, store.config, LocalReview())
    worker = service.archive_experience
    snapshot_id = worker._selection('stone', 'place', '客厅')[0][0]['frame']
    def reassign(*args, **kwargs):
        store.record_place('stone', snapshot_id, '书房', '桌', '书房一角', '更正')
    monkeypatch.setattr(archive, 'wait_for_archive_idle', reassign)
    try:
        assert worker.read('stone', 'place', '客厅', wait=True) == ([], [])
        assert not service.model.calls
    finally:
        service.close()


@pytest.mark.parametrize('purpose', ['vision_archive', 'environment_experience'])
def test_distinguish_unadmitted_archive_from_preempted_http_stream(monkeypatch, purpose):
    provider = ProviderModel({'protocol': 'mlx', 'endpoint': ENDPOINT, 'label': 'local'},
                             'local', route='vision')
    rows = []
    monkeypatch.setattr(call_log, 'record', rows.append)
    monkeypatch.setattr(provider, '_open', lambda p: pytest.fail('unadmitted request sent'))
    with scheduler.background_scope(None, queue_wait=0), scheduler.quick_look(PEER):
        with pytest.raises(scheduler.LocalQueueBusy):
            provider.chat([], purpose=purpose)
    assert rows[-1]['error_phase'] == 'local_queue'
    assert rows[-1]['local_blockers'] == ['peer:quick_look']
    stream = BytesIO(b'data: {"choices":[{"delta":{"content":"x"}}]}\n'
                     b'data: {"choices":[{"delta":{"content":"y"}}]}\n')
    checks = iter((False, True))
    monkeypatch.setattr('jshi.models.routing.preempted', lambda *a, **kw: next(checks))
    monkeypatch.setattr(provider, '_local_slot', lambda purpose: nullcontext(25.5))
    monkeypatch.setattr(provider, '_open', lambda p: stream)
    with pytest.raises(scheduler.LocalQueueBusy):
        provider.chat([], purpose=purpose)
    assert stream.closed and len(rows) == 2
    assert rows[-1]['error_phase'] == 'local_stream_preempted'
    assert rows[-1]['local_queue_ms'] == 25.5
    assert rows[-1]['first_text_ms'] >= 0
