"""Exercise visual queue admission with synthetic camera samples and no model server."""
from threading import Event
from time import time
from types import SimpleNamespace

import pytest

from jshi.models import mlx_scheduler as mlx
from jshi.situation import field_journal as journal
from jshi.situation.environment import EnvironmentField, FieldInbox
from jshi.situation.field import PEOPLE
from jshi.situation.store import SituationStore
from jshi.vision import VisionConfig, VisionService, VisionStore
from tests.test_vision import image


ENDPOINT = 'http://127.0.0.1:24971/v1'


def test_idle_camera_keeps_rolling_window_and_resumes_on_movement(tmp_path, monkeypatch):
    cfg = VisionConfig(processing_mode='five_frame', cloud_enabled=False,
                       face_detector_model='yunet', face_recognizer_model='sface')
    store = VisionStore(tmp_path / 'vision', cfg)
    store.set_capture('stone', 'live')
    detector = SimpleNamespace(raw_person_count=0, detect=lambda _: ([], False))
    service = VisionService(store, cfg, detector=detector, brief_model=object())
    clock, windows = [100.0], []
    base = time() - 25
    monkeypatch.setattr('jshi.vision.service.monotonic', lambda: clock[0])
    monkeypatch.setattr('jshi.vision.jev_background.monotonic', lambda: clock[0])
    worker = service.brief_worker
    monkeypatch.setattr(worker, '_deadline', lambda *a, **kw: clock[0] + 2)
    monkeypatch.setattr(worker, '_produce', lambda subject, frame, deadline, window, scope:
                        windows.append([s.captured - base for s in window]))
    try:
        for i in range(45):
            clock[0] = 100 + i / 2
            if i == 5:
                service._last_visual_change['stone'] = clock[0] - 31
            color = 'blue' if i == 44 else 'red'
            assert service.submit('stone', image(color), base + i/2, 'browser', clock={'capture_id':'live'})
            worker.executor.submit(lambda: None).result(timeout=2)
        assert [w[-1] for w in windows] == [2, 4, 20, 22]
        assert windows[-1] == [20, 20.5, 21, 21.5, 22]
    finally:
        service.close()


def test_slow_opening_frame_is_unique_while_quick_window_is_being_prepared(tmp_path, monkeypatch):
    cfg = VisionConfig(endpoint=ENDPOINT, cloud_enabled=False)
    store = VisionStore(tmp_path / 'vision', cfg)
    service = VisionService(store, cfg)
    waiting, release, done = Event(), Event(), Event()
    sent = []

    def preparing(shared):
        waiting.set()
        assert release.wait(3)

    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=preparing, close=lambda: None)
    def observe(subject, frame, *args, **kwargs):
        sent.append(frame)
        if len(sent) == 2:
            done.set()

    monkeypatch.setattr(service, '_observe_and_publish', observe)
    try:
        key = ('stone', 'browser')
        first = store.add_frame('stone', image(), time(), 'browser')
        service._schedule_online('stone', first, [], key, 'initial')
        assert waiting.wait(2)
        assert service._local_reason(key, False, '') is None
        for color in ('blue', 'green'):
            newest = store.add_frame('stone', image(color), time(), 'browser')
            service._schedule_online('stone', newest, [], key, 'scene_change')
        assert [r.frame for r in service.online_pending.values()] == [first, newest]
        release.set()
        assert done.wait(2)
        assert sent == [first, newest]
    finally:
        release.set()
        service.close()


@pytest.mark.parametrize('reason,independent,keep', [
    ('periodic_refresh', False, False), ('initial', False, True), ('scene_change', True, True),
])
def test_pending_mlx_refresh_replaced_only_before_admission(tmp_path, monkeypatch, reason, independent, keep):
    cfg = VisionConfig(endpoint=ENDPOINT, cloud_enabled=False)
    store = VisionStore(tmp_path / 'vision', cfg)
    service = VisionService(store, cfg)
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=lambda shared: None, close=lambda: None)
    waiting, done = Event(), Event()
    sent = []
    state = mlx._endpoint(ENDPOINT)
    wait = state.condition.wait

    def waiting_for_slot(timeout):
        waiting.set()
        return wait(timeout)

    def observe(subject, frame, *args, **kwargs):
        # Slow observation adds its own capture guard inside the service guard.
        with mlx.background_scope(lambda: True), mlx.background_slot(ENDPOINT):
            sent.append(frame)
            if frame == latest:
                done.set()

    monkeypatch.setattr(state.condition, 'wait', waiting_for_slot)
    monkeypatch.setattr(service, '_observe_and_publish', observe)
    try:
        with mlx.quick_look(ENDPOINT):
            old = store.add_frame('stone', image(), time(), 'browser')
            service._schedule_online('stone', old, [], ('stone','browser'), reason, independent=independent)
            assert waiting.wait(2)
            latest = store.add_frame('stone', image('blue'), time(), 'browser')
            service._schedule_online('stone', latest, [], ('stone','browser'), 'periodic_refresh')
        assert done.wait(2)
        assert sent == ([old, latest] if keep else [latest])
    finally:
        service.close()
    assert not store.observation_states() and not store.errors('stone')


@pytest.fixture
def engine(tmp_path):
    # Run one worker synchronously, without starting a competing review thread.
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
    engine = EnvironmentField.__new__(EnvironmentField)
    FieldInbox.__init__(engine, store)
    engine.ask = SimpleNamespace(_local_mlx=True)
    engine.field_retry = engine.review_retry = engine.experience_failures = 0
    engine.profile_repo = engine.bind_face = None
    engine.closed = False
    engine.errors = []

    def stop(subject, exc):
        engine.errors.append(exc)
        engine.closed = True

    engine.on_error = stop
    return engine


def test_busy_mlx_does_not_poison_field_or_block_fresh_correction(engine, monkeypatch):
    now = time()
    monkeypatch.setattr('jshi.situation.environment.time', lambda: now)
    engine.submit('stone', 'visit', '快看', 'early', now - 13,
                  {PEOPLE:'有人在桌边', 'observed_since':now - 15})
    engine.submit('stone', 'visit', '人物', 'track', now - 1,
                  {PEOPLE:'一人在画面中部', 'tracks':[{'identity_status':'unknown'}]})
    with engine.store._transaction(write=True) as db:
        db.execute("update field_inputs set attempts=2, received=? where event='early'", (now - 11,))
    waits = []
    state = mlx._endpoint(ENDPOINT)

    def busy(timeout):
        waits.append(timeout)
        raise mlx.LocalQueueBusy(timeout * 1000)

    def settle(subject, rows):
        with mlx.background_slot(ENDPOINT):
            pytest.fail('quick look still owns the endpoint')

    monkeypatch.setattr(state.condition, 'wait', busy)
    engine._settle = settle
    with mlx.quick_look(ENDPOINT):
        engine._worker('field')
    assert len(waits) == 1 and 0 < waits[0] <= 2
    assert isinstance(engine.errors[0], mlx.LocalQueueBusy)
    with engine.store._transaction() as db:
        old = db.execute("select * from field_inputs where event='early'").fetchone()
        assert old['attempts'] == 2 and not old['done'] and not old['isolated_retry']
        assert now < old['retry'] < now + 2
    engine.submit('stone', 'visit', '纠正', 'fix', now, {PEOPLE:'这是阿青', 'feedback':{'target':1}})
    job, _ = engine._next('field')
    assert [r['event'] for r in job[2]] == ['fix']
    with engine.store._transaction(write=True) as db:
        db.execute("update field_inputs set done=1 where event='fix'")
    now = old['retry']
    assert engine._next('field')[0][2][0]['event'] == 'early'


def test_local_archive_and_identity_review_yield_to_live_visual_inbox(engine):
    now = time()
    engine.submit('stone', 'visit', '慢看', 'scene', now, {PEOPLE:'有人在桌边'})
    with engine.store._transaction(write=True) as db:
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 'visit', now - 700, '[]', '[]'))
    assert engine._next('review')[0] is None
    with engine.store._transaction(write=True) as db:
        db.execute("insert into field_identity_claims(subject,session,kind,name,source,created,updated) "
                   "values('stone','visit','person','阿青','自述',?,?)", (now, now))
    assert engine._next('review')[0] is None
    with engine.store._transaction(write=True) as db:
        db.execute('update field_inputs set done=1')
    assert engine._next('review')[0] == ('experience', 'stone', [])
    with engine.store._transaction(write=True) as db:
        db.execute("update field_identity_claims set status='done'")
    assert engine._next('review')[0] is None
    with engine.store._transaction(write=True) as db:
        db.execute('update field_inputs set received=?', (now - 30,))
    assert engine._next('review')[0] == ('experience', 'stone', [])


def test_archive_does_not_wait_behind_new_quick_look(engine, monkeypatch):
    with engine.store._transaction(write=True) as db:
        db.execute('insert into field_versions values(?,?,?,?,?,?)',
                   ('stone', 1, 'visit', time() - 700, '[]', '[]'))
    state = mlx._endpoint(ENDPOINT)
    monkeypatch.setattr(state.condition, 'wait', lambda timeout: pytest.fail('archive entered wait queue'))

    def review(*args, **kwargs):
        with mlx.background_slot(ENDPOINT, priority=20):
            pytest.fail('archive displaced live work')

    monkeypatch.setattr('jshi.situation.field_experience.review', review)
    with mlx.quick_look(ENDPOINT):
        engine._worker('review')
    assert isinstance(engine.errors[0], mlx.LocalQueueBusy)
    assert engine.experience_failures == 0 and engine.review_retry > time()
    assert not state.background
    with mlx.background_slot(ENDPOINT, priority=20):
        pass


def test_continuous_dialogue_gives_online_review_a_bounded_slot(engine, monkeypatch):
    from jshi.situation import environment, field_experience
    now = time()
    monkeypatch.setattr(environment, 'time', lambda: now)
    engine.ask._local_archive_text = False
    with engine.store._transaction(write=True) as db:
        for v in range(1, 57):
            db.execute('insert into field_versions values(?,?,?,?,?,?)',
                       ('stone', v, 's', now - 60 + v, '[]', '[]'))
        db.execute("""insert into field_inputs
            (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
            values('stone','s','交谈陈述','e','近期经过',?,?,'对方说：你好','{}','field',0,1)""", (now,now))
    slots = []
    for t in range(40):
        with engine.store._transaction(write=True) as db:
            db.execute('update field_inputs set received=?', (now,))
        if engine._next('review')[0]:
            slots.append(t)
            field_experience.review(engine.store, 'stone', engine.ask)
        now += 1
    assert slots == [6,12,18,24,30,36]
    with engine.store._transaction() as db:
        assert db.execute('select version from field_review_cursor').fetchone()[0] == 56


def test_single_online_tail_version_does_not_require_silence_or_ten_versions(engine, monkeypatch):
    from jshi.situation import environment, field_experience
    now = time()
    monkeypatch.setattr(environment, 'time', lambda: now)
    engine.ask._local_archive_text = lambda: False
    with engine.store._transaction(write=True) as db:
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 's', now, '[]', '[]'))
        db.execute("""insert into field_inputs
            (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
            values('stone','s','交谈陈述','e','近期经过',?,?,'对方说：你好','{}','field',0,1)""", (now,now))
        assert not field_experience.due(db, now+14.9, online=True)
        assert not field_experience.due(db, now+15)
        assert field_experience.due(db, now+15, online=True)
    now += 15
    assert engine._next('review')[0] is None
    now += 6
    assert engine._next('review')[0] == ('experience', 'stone', [])


@pytest.mark.parametrize(('lane','failed_fact','fact','owner','ready'), [
    ('person', 741, 751, '甲', True),
    ('person', 741, 741, '甲', False),
    ('person', 741, 741, '乙', False),
    ('person', 741, None, '甲', False),
    ('person', None, 751, '甲', False),
    ('place', 741, 751, '甲', False),
])
def test_old_failure_only_blocks_dependent_jobs(engine, lane, failed_fact, fact, owner, ready):
    from jshi.situation import field_archive
    with engine.store._transaction(write=True) as db:
        db.executemany("""insert into field_review_items
            (subject,lane,version,change_idx,fact,owner,status,detail)
            values('stone',?,?,0,?,?,?,'')""", [
            (lane,1339,failed_fact,'甲','失败待复核'), (lane,1384,fact,owner,'待处理')])
        assert bool(field_archive.due(db)) == ready


def test_review_cycle_serves_old_and_new_independent_jobs_in_order(engine, monkeypatch):
    from jshi.situation import field_experience, field_archive
    with engine.store._transaction(write=True) as db:
        for v, lane in enumerate(('import','portrait','person','place','person','place'), 1):
            db.execute('insert into field_versions values(?,?,?,?,?,?)',
                       ('stone', v, 's', time(), '[{}]', '[]'))
            db.execute("""insert into field_review_items
                (subject,lane,version,change_idx,owner,status,detail)
                values('stone',?,?,0,'','待处理','')""", (lane,v))
        db.execute("insert into field_review_cursor values('stone',6)")
        db.execute("""insert into field_place_evidence(subject,input_ids,originals,status,detail,updated)
            values('stone','[]','[]','待处理','',0)""")
    visited = []

    def consume(store, subject, ask, jobs, *, original=None):
        job, = jobs
        visited.append((job['lane'],job['version']))
        with store._transaction(write=True) as db:
            field_archive.finish(db, job, '已跳过', '')

    monkeypatch.setattr(field_experience, '_review_page', consume)
    monkeypatch.setattr(field_experience, '_portrait', lambda s, p, a, job, *, original=None: consume(s,p,a,[job],original=original))
    monkeypatch.setattr(field_experience.place_evidence, 'review', lambda *args: visited.append(('image',0)))
    for lane in field_experience.REVIEW_TURNS:
        field_experience.review(engine.store, 'stone', engine.ask, preferred_lane=lane, max_items=1)
    assert visited == [('place',4),('person',3),('image',0),('portrait',2),('import',1)]


def test_model_timeout_does_not_freeze_the_entire_inbox(engine, monkeypatch):
    now = time()
    monkeypatch.setattr('jshi.situation.environment.time', lambda: now)
    engine.submit('stone', 'visit', '快看', 'old', now, {PEOPLE:'有人在走廊'})
    def timeout(subject, rows):
        raise TimeoutError('等响应头超时')
    engine._settle = timeout
    engine._worker('field')
    with engine.store._transaction() as db:
        old = db.execute("select * from field_inputs where event='old'").fetchone()
        assert old['attempts'] == 0 and old['retry'] == now + 5
        assert old['captured'] == now and old['done'] == 0
    engine.submit('stone','visit','纠正','fresh',now,{PEOPLE:'这是阿青','feedback':{'target':1}})
    job, _ = engine._next('field')
    assert [r['event'] for r in job[2]] == ['fresh']
