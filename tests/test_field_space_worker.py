"""Prove the two schedulers can make progress while the other model is blocked."""
import json
from threading import Event
from time import time

import pytest

from jshi.models import mlx_scheduler
from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.situation import field_batch, field_journal as journal, field_live, place_recall, place_segments
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.field_metrics import FieldMetrics
from jshi.situation.field_protocol import KINDS
from jshi.situation.store import SituationStore
from tests.test_place_grounding import live, see
from tests.test_place_recall_independence import first, picture, reference


def send(field, now, frame='current'):
    field.submit('s', 'visit', '慢看', frame, now, {
        PLACE: '白柜和木门', PEOPLE: '有人走动', EVENTS: '转向木门',
        'capture_id': 'camera', 'place_relation': 'changed', 'observed_since': now-1,
    })


def empty(prompt, *, response_schema, **kwargs):
    if response_schema['name'] == 'environment_first_view':
        return {'所见依据': '未知'}
    return {k: [] for k in KINDS}


def test_recall_and_tracking_can_publish_while_field_is_blocked(tmp_path):
    store = SituationStore(tmp_path / 'test.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        reference(db, label='卧室')
    started, release, published = Event(), Event(), Event()
    calls, errors = [], []

    def ask(prompt, *, response_schema, **kwargs):
        if response_schema['name'] == 'place_unit_recognition':
            calls.append(1)
            return first()
        if not started.is_set():
            started.set()
            assert release.wait(8)
        return empty(prompt, response_schema=response_schema)

    def on_commit(*_):
        if calls:
            published.set()

    field = EnvironmentField(store, ask, None, original=lambda *_: picture(), on_commit=on_commit,
                             on_error=lambda s, e: errors.append(e))
    try:
        field.submit('s', 'visit', '快看', 'before', time()-1, {PLACE: '一幅画', 'observed_since': time()-2})
        assert started.wait(4)
        send(field, time())
        field.submit('s', 'visit', '人物', 'person', time(), {
            PEOPLE: '一个人', 'tracks': [{'track': 7, 'presence': 'present'}]})
        assert published.wait(4), errors
        with store._transaction() as db:
            snap = journal.snapshot(db, 's', 'visit')
            assert snap['live_space']['room_name'] == '卧室'
            assert len(snap['live_people']) == 1
            assert db.execute("select done from field_inputs where event='before'").fetchone()[0] == 0
        metrics = field.metrics.snapshot('s')
        assert metrics['model_requests'] == metrics['compared_frames'] == 1
        assert metrics['repeated_frames'] == 0
        assert {'room', 'person', 'observation'} <= metrics['latency_ms'].keys()
    finally:
        release.set()
        field.close()
    assert not errors
    assert not any(t.is_alive() for t in field.threads)


def test_waiting_comparison_excludes_only_its_own_frame(tmp_path):
    store = SituationStore(tmp_path / 'test.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        reference(db, label='卧室')
    started, release, other = Event(), Event(), Event()
    calls, errors = [], []

    def ask(prompt, *, response_schema, **kwargs):
        if response_schema['name'] == 'place_unit_recognition':
            calls.append(1)
            started.set()
            assert release.wait(8)
            return first()
        return empty(prompt, response_schema=response_schema)

    def on_commit(*_):
        if not release.is_set():
            other.set()

    field = EnvironmentField(store, ask, None, original=lambda *_: picture(), on_commit=on_commit,
                             on_error=lambda s, e: errors.append(e))
    try:
        send(field, time())
        assert started.wait(4)
        field.submit('s', 'visit', '快看', 'other', time(), {PLACE: '门口的书柜', 'urgent': True})
        assert other.wait(4), errors
        with store._transaction() as db:
            assert db.execute("select count(*) from field_inputs where event='current' and done=0").fetchone()[0] == 3
    finally:
        release.set()
        field.close()
    assert not errors
    assert len(calls) == 1


@pytest.mark.parametrize('lane,outer,expected', [
    ('space', None, [.75, .25]),
    ('field', None, [.75, .25]),
    ('field', 1.5, [.6]),
])
def test_room_queue_window_starts_after_alignment_and_is_shared(live, monkeypatch, lane, outer, expected):
    with live.store._transaction(write=True) as db:
        reference(db, label='卧室')
    send(live, time())
    with live.store._transaction() as db:
        row = field_live.next_space_recall(db, time())[2][0]
        batch, _ = field_batch.choose(db, time()+11)

    clock, waits = [100.0], []
    endpoint = 'http://localhost:12519'
    state = mlx_scheduler._endpoint(endpoint)
    monkeypatch.setattr(mlx_scheduler, 'monotonic', lambda: clock[0])

    def wait(timeout):
        waits.append(timeout)
        clock[0] += timeout

    def ask(prompt, *, response_schema, **kwargs):
        if response_schema['name'] != 'place_unit_recognition':
            return empty(prompt, response_schema=response_schema)
        with mlx_scheduler.background_slot(endpoint, priority=5):
            return first()

    def recognize(store, subject, row, meta, submit):
        clock[0] += .9  # Reference selection, image alignment and encoding.
        schema = {'name': 'place_unit_recognition'}
        with mlx_scheduler.quick_look(endpoint, until=clock[0] + .75):
            submit('compare', response_schema=schema)
        with mlx_scheduler.quick_look(endpoint):
            submit('compare', response_schema=schema)

    monkeypatch.setattr(state.condition, 'wait', wait)
    monkeypatch.setattr(place_recall, 'recognize', recognize)
    live.ask = ask
    with mlx_scheduler.background_scope(None, queue_wait=outer):
        if lane == 'space':
            assert not live._run_space_recall('s', row)
        else:
            live._settle('s', batch[2])
    assert waits == pytest.approx(expected)


def test_busy_space_retries_once_at_settlement(live, monkeypatch):
    with live.store._transaction(write=True) as db:
        reference(db, label='卧室')
    live.ask = empty
    calls = []

    def recognize(*args):
        calls.append(args[2]['event'])
        if len(calls) == 1:
            raise LocalQueueBusy(1000)
        return {'recognized_unit': 'room1', 'place_recall': 'matched', 'unit_name': '卧室'}

    monkeypatch.setattr(place_recall, 'recognize', recognize)
    send(live, time())
    with live.store._transaction() as db:
        job = field_live.next_space_recall(db, time())
    assert not live._run_space_recall('s', job[2][0])
    with live.store._transaction() as db:
        assert field_live.next_space_recall(db, time()) is None
        batch, _ = field_batch.choose(db, time()+11)
    live._settle('s', batch[2])
    assert len(calls) == 2
    with live.store._transaction() as db:
        assert journal.snapshot(db, 's', 'visit')['live_space']['room_name'] == '卧室'


def test_reuse_requires_current_reference_and_masks(live):
    with live.store._transaction(write=True) as db:
        reference(db, label='卧室')
    live.ask = first
    send(live, time())
    with live.store._transaction() as db:
        job = field_live.next_space_recall(db, time())
    live._run_space_recall('s', job[2][0])
    with live.store._transaction(write=True) as db:
        row = dict(db.execute("select * from field_inputs where part=?", (PLACE,)).fetchone())
        meta = json.loads(row['meta'])
        assert place_recall.reuse(db, 's', row, meta)['unit_name'] == '卧室'
        mask = dict(tracks=[{'box': [.2, .2, .6, .8], 'presence': 'present'}])
        assert place_recall.reuse(db, 's', row, {**meta, **mask}) is None
        db.execute("delete from field_frames where frame='ref1'")
        assert place_recall.reuse(db, 's', row, meta) is None


@pytest.mark.parametrize("action,expected", [("withdraw", ""), ("replace", "客厅"), ("confirm", "书房")])
def test_revalidation_can_release_or_replace_only_its_own_tentative_assignment(live, action, expected):
    with live.store._transaction(write=True) as db:
        reference(db, label='卧室')
    live.ask = first
    send(live, time())
    with live.store._transaction() as db:
        row = field_live.next_space_recall(db, time())[2][0]
    assert live._run_space_recall('s', row)
    with live.store._transaction(write=True) as db:
        old = place_segments.owner(db, 's', row['id'])
        assert old['room_name'] == '卧室' and old['tentative']
        db.execute("delete from field_frames where frame='ref1'")
        if action == 'replace':
            reference(db, 'room2', frame='ref2', label='客厅')
        if action == 'confirm':
            from jshi.situation.field_places import new_unit
            room = new_unit(db, 's', anchor='study', category='房间')
            db.execute("update field_profiles set name='书房' where id=?", (room,))
            place_segments.revise(db, 's', {row['id']: old['revision']}, room, [row['id']], '人工纠正', learn=False)
            field_live.note_space_recognition(db, 's', 'visit', segment_id=old['segment'],
                                              at=row['captured']+1, room_id=room, room_name='书房',
                                              confidence='已确认', source='现场自述')
        batch, _ = field_batch.choose(db, time()+11)

    def ask(prompt, *, response_schema, **kwargs):
        if response_schema['name'] == 'place_unit_recognition':
            return first()
        return empty(prompt, response_schema=response_schema)

    live.ask = ask
    live._settle('s', batch[2])
    with live.store._transaction() as db:
        space = journal.snapshot(db, 's', 'visit')['live_space']
        owner = place_segments.owner(db, 's', row['id'])
        assert (space['room_name'], owner['room_name']) == (expected, expected)
        assert not owner['held']
        assert owner['tentative'] == (action == 'replace')
        assert space['seen_now'] == '白柜和木门'


@pytest.mark.parametrize('leave', [True, False])
@pytest.mark.parametrize('late', [True, False])
def test_spoken_cut_retains_only_images_after_boundary(live, leave, late):
    see(live, 1, '旧图里的床')
    if late:
        see(live, 8, '新图里的沙发', place_relation='same')
    with live.store._transaction(write=True) as db:
        reason = '否认原地点' if leave else '明确换房'
        sid = place_segments.start(db, 'stone', 's', 4, 99, reason)
        field_live.note_space_recognition(db, 'stone', 's', segment_id=sid, at=4, leave=leave,
                                          room_name='客厅', source='现场自述', confidence='已确认')
        space = field_live.space_watermark(db, 'stone', 's')
        assert space['segment_id'] == sid
        assert space['seen_now'] == ('新图里的沙发' if late else '')
        assert space['frame'] == ('f8' if late else '')
        if not late:
            assert space['seen_before'] == '旧图里的床'


def test_late_boundary_inside_the_present_visit_keeps_latest_pixels(live):
    see(live, 1, '前一段')
    see(live, 8, '最新物体', place_relation='same')
    see(live, 4, '转身的画面', place_relation='changed')
    with live.store._transaction() as db:
        state = field_live.space_watermark(db, 'stone', 's')
        assert state['segment_id'] == place_segments.active(db, 'stone', 's', 8)['id']
        assert (state['frame'], state['seen_now']) == ('f8', '最新物体')


def test_metrics_are_bounded_and_do_not_cross_subjects(monkeypatch):
    monkeypatch.setattr('jshi.situation.field_metrics.time', lambda: 2_000_000_000)
    metrics = FieldMetrics(capacity=3)
    for age in (100, .01, .02, .04):
        metrics.published('s', 'person', 2_000_000_000-age)
    metrics.published('s', 'person', 5)
    metrics.compared(('s', 'a'), 1)
    metrics.compared(('s', 'a'), 1)
    metrics.compared(('other', 'b'), 4)
    snap = metrics.snapshot('s')
    assert snap['latency_ms']['person'] == {'samples': 3, 'p50': 20, 'p95': 40}
    assert snap['compared_frames'] == snap['repeated_frames'] == 1
    assert snap['model_requests'] == 2


def test_fixed_scene_after_settlement_reuses_checked_picture(live):
    with live.store._transaction(write=True) as db:
        reference(db, label='卧室')
    calls = []

    def ask(prompt, *, response_schema, **kwargs):
        if response_schema['name'] == 'place_unit_recognition':
            calls.append(1)
            return first()
        return empty(prompt, response_schema=response_schema)

    live.ask = ask
    now = time()
    for source in ('慢看', '固定场景'):
        live.submit('s', 'visit', source, 'photo', now, {
            PLACE: '木门', 'capture_id': 'cam', 'place_relation': 'changed',
        })
        with live.store._transaction() as db:
            batch, _ = field_batch.choose(db, now+11)
        live._settle('s', batch[2])
    assert len(calls) == 1
