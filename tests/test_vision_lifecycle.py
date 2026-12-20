"""Offline checks for capture cadence, durable frame references and rolling cleanup."""
from contextlib import contextmanager
import gc
import sqlite3
from time import time

import pytest

from jshi.vision import VisionConfig, VisionService, VisionStore, jev_background, service
from jshi.vision import store as store_module
from tests.test_vision import image


def test_idle_throttles_complete_windows_and_a_short_change_resumes(tmp_path, monkeypatch):
    class Detector:
        raw_person_count = 0

        def detect(self, data):
            return [], False

    config = VisionConfig(processing_mode='five_frame', face_detector_model='stub',
                          face_recognizer_model='stub', cloud_enabled=False)
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('u', 'live')
    vision = VisionService(store, config, detector=Detector(), model=object(), brief_model=object())
    try:
        start, elapsed = time() - 70, 0.
        windows = []
        monkeypatch.setattr(service, 'monotonic', lambda: 100 + elapsed)
        monkeypatch.setattr(jev_background, 'monotonic', lambda: 100 + elapsed)
        monkeypatch.setattr(jev_background, 'time', lambda: start + elapsed)
        worker = vision.brief_worker

        def record(subject, frame, deadline, window, scope):
            windows.append([round(row.captured - start, 1) for row in window])

        monkeypatch.setattr(worker, '_produce', record)
        still, gesture = image('gray'), image('white')
        for i in range(641):
            elapsed = i / 10
            # 62.5s is between two environment samples, while the fast worker is idle.
            data = gesture if i == 625 else still
            assert vision.submit('u', data, start + elapsed, 'browser', clock={'capture_id':'live'})
            if (task := worker.future) is not None:
                task.result(timeout=5)
        assert [w[-1] for w in windows] == [*range(2, 31, 2), 46, 62, 64]
        assert windows[-1] == [62, 62.5, 63, 63.5, 64]
    finally:
        vision.close()


def test_reopen_reaps_abandoned_owner_but_preserves_other_readers(tmp_path):
    cfg = VisionConfig(retention_seconds=1, rolling_bytes=1, cloud_enabled=False)
    root = tmp_path / 'vision'
    first = VisionStore(root, cfg)
    first.set_capture('u', 'old')
    data, at = first.prepare_image(image()), time() - 60
    args = dict(subject='u', encoded=data, source='browser', capture_id='old', live_sample=True)
    orphan = first.add_prepared_frame(**args, captured=at)
    shared = first.add_prepared_frame(**args, captured=at + .1)
    second = VisionStore(root, cfg)
    second.protect(shared)
    second.protect(shared)
    second.protect(orphan, False)  # Cannot release a reference it does not own.
    second.set_capture('u', 'new')
    second.cleanup()
    assert second.image(orphan, 'u') == data
    del first  # Lose the OS lease without decrementing the two counters.
    gc.collect()
    with second.db() as db:
        assert db.execute('select sum(users) from inflight').fetchone()[0] == 4
    third = VisionStore(root, cfg)
    third.cleanup()
    with third.db() as db:
        assert dict(db.execute('select frame,users from inflight')) == {shared: 2}
        assert [r[0] for r in db.execute('select id from frames')] == [shared]
    second.protect(shared, False)
    third.cleanup()
    assert third.image(shared, 'u') == data
    second.protect(shared, False)
    third.cleanup()
    with third.db() as db:
        assert not db.execute('select 1 from inflight').fetchone()
        assert not db.execute('select 1 from assets').fetchone()


def test_cleanup_batches_keep_shared_pixels_and_expire_old_frames(tmp_path):
    store = VisionStore(tmp_path / 'vision', VisionConfig(retention_seconds=1))
    data = store.prepare_image(image())
    at = time() - 100
    ids = [store.add_prepared_frame('u', data, at + i / 10, 'browser') for i in range(136)]
    store.protect(ids[0])
    try:
        store.cleanup(scheduled=True)
        with store.db() as db:
            assert db.execute('select count(*) from frames').fetchone()[0] == 136 - 64
        store.cleanup()
        with store.db() as db:
            assert {r[0] for r in db.execute('select id from frames')} == {ids[0], ids[-1]}
            assert {r[0] for r in db.execute('select frame from envelopes')} == {ids[0], ids[-1]}
        assert store.image(ids[-1], 'u') == data
    finally:
        store.protect(ids[0], False)


def test_scheduled_cleanup_runs_on_time_or_byte_threshold(tmp_path, monkeypatch):
    data = image()
    store = VisionStore(tmp_path / 'vision', VisionConfig(rolling_bytes=len(data) * 32))
    clock = 100
    calls = []
    monkeypatch.setattr(store_module, 'monotonic', lambda: clock)
    sweep = store._sweep

    def count():
        calls.append(clock)
        return sweep()

    monkeypatch.setattr(store, '_sweep', count)
    store.cleanup(scheduled=True)
    store.add_prepared_frame('u', data, time(), 'browser')
    for _ in range(100):
        store.cleanup(scheduled=True)
    assert calls == [100]
    store.add_prepared_frame('u', data, time(), 'browser')
    store.cleanup(scheduled=True)
    clock += 2
    store.cleanup(scheduled=True)
    assert calls == [100, 100, 102]


def test_failed_first_reference_and_busy_slots_do_not_block_another_store(tmp_path, monkeypatch):
    root, cfg = tmp_path / 'vision', VisionConfig()
    first = VisionStore(root, cfg)
    second = VisionStore(root, cfg)

    def fail(*args):
        raise RuntimeError('selection failed')

    monkeypatch.setattr(first, '_select_sample', fail)
    with pytest.raises(RuntimeError, match='selection failed'):
        first.add_prepared_frame('u', image(), time(), 'browser', live_sample=True)
    assert first._owner is None
    with first.db() as db:
        assert not db.execute('select 1 from frames').fetchone()
        assert not db.execute('select 1 from inflight').fetchone()
    # Between the rollback and its finally block a different writer can
    # encounter a held lock with no corresponding inflight row.
    with first._holder_lock(0):
        second.protect('live')
        try:
            with second.db() as db:
                assert db.execute('select owner from inflight').fetchone()[0] == 1
        finally:
            second.protect('live', False)


def test_close_releases_only_its_store_after_workers_join(tmp_path, monkeypatch):
    root, cfg = tmp_path / 'vision', VisionConfig(cloud_enabled=False)
    first, second = VisionStore(root, cfg), VisionStore(root, cfg)
    vision = VisionService(first, cfg, model=object())
    first.protect('in-use')
    second.protect('in-use')
    first.protect('abandoned')
    observed = []
    shutdown = vision.model_executor.shutdown

    def join(**kwargs):
        with first.db() as db:
            observed.append(db.execute("select count(*) from inflight where frame='in-use'").fetchone()[0])
        shutdown(**kwargs)

    monkeypatch.setattr(vision.model_executor, 'shutdown', join)
    try:
        vision.close()
        assert observed == [2]
        assert first._owner is None
        with first.db() as db:
            assert [tuple(row) for row in db.execute('select frame,owner from inflight')] == [('in-use', second._owner)]
    finally:
        second.protect('in-use', False)


def test_cleanup_propagates_operational_errors_without_sqlite_code(tmp_path, monkeypatch):
    store = VisionStore(tmp_path / 'vision', VisionConfig())

    def fail():
        raise sqlite3.OperationalError('unknown failure')

    monkeypatch.setattr(store, '_sweep', fail)
    with pytest.raises(sqlite3.OperationalError, match='unknown failure'):
        store.cleanup(scheduled=True)


def test_cleanup_rechecks_protection_acquired_during_planning(tmp_path, monkeypatch):
    root, cfg = tmp_path / 'vision', VisionConfig(retention_seconds=1)
    store, reader = VisionStore(root, cfg), VisionStore(root, cfg)
    data = store.prepare_image(image())
    frame = store.add_prepared_frame('u', data, time() - 60, 'browser')
    store.add_prepared_frame('u', data, time(), 'browser')
    entered = []
    db = store.db

    def acquire(statement):
        if statement.startswith('delete from visual_views') and not entered:
            reader.protect(frame)
            entered.append(frame)

    @contextmanager
    def inject():
        with db() as c:
            c.set_trace_callback(acquire)
            yield c

    monkeypatch.setattr(store, 'db', inject)
    try:
        store.cleanup()
        assert entered == [frame]
        assert store.image(frame, 'u') == data
    finally:
        reader.protect(frame, False)
    store.cleanup()
    with db() as c:
        assert not c.execute('select 1 from frames where id=?', (frame,)).fetchone()


def test_upgrade_drops_legacy_counts_and_prunes_orphans_without_expired_frames(tmp_path):
    root, cfg = tmp_path / 'vision', VisionConfig()
    store = VisionStore(root, cfg)
    data = store.prepare_image(image())
    frame = store.add_prepared_frame('u', data, time(), 'browser')
    with store.db() as db:
        db.execute('drop table inflight')
        db.execute('create table inflight(frame text primary key, users integer not null default 1)')
        db.execute('insert into inflight values(?, 1)', (frame,))
        db.executemany('insert into envelopes values(?, ?)', ((str(i), '{}') for i in range(78)))
        db.execute("insert into assets values('obsolete', x'00', 1)")
        db.execute("insert into visual_views values('u','unused','','null','obsolete')")
        db.execute("insert into assets values('detached', x'00', 1)")
    upgraded = VisionStore(root, cfg)
    upgraded.cleanup()
    with upgraded.db() as db:
        assert not db.execute('select 1 from inflight').fetchone()
        assert not db.execute('select 1 from visual_views').fetchone()
        assert [r[0] for r in db.execute('select frame from envelopes')] == [frame]
        assert db.execute('select count(*) from assets').fetchone()[0] == 1
    assert upgraded.image(frame, 'u') == data
