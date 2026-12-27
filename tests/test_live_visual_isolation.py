"""The process history must never become a caption of the latest pixels."""
import json
from time import monotonic, time
from types import SimpleNamespace

import pytest

from jshi.models.mlx_scheduler import BackgroundSuperseded, LocalQueueBusy
from jshi.situation import field_journal
from jshi.situation.environment import EnvironmentField, FieldInbox
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.place_read import independent_view
from jshi.situation.store import SituationStore
from jshi.vision import VisionConfig, VisionService, VisionStore, slow_views
from jshi.vision.brief_model import BriefModel
from jshi.vision.five_frame import Sample
from jshi.vision.jev_background import BriefWorker
from jshi.vision.look_result import LookSummary
from jshi.vision.model import VisionModel
from tests.test_slow_views import model_reply
from tests.test_vision import image


@pytest.fixture
def camera(tmp_path):
    config = VisionConfig(face_enabled=False, brief_enabled=False, fixed_room_review=False)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone', 'cam')
    requests = []

    def transport(payload):
        schema = payload['response_format']['json_schema']
        requests.append(schema['name'])
        if schema['name'] == 'visual_current':
            content = payload['messages'][0]['content']
            assert sum(p['type'] == 'image_url' for p in content) == 1
            assert '旧挂历' not in str(content) and '轨迹与交叉摘要' not in str(content)
            return model_reply(payload, 眼前环境='一扇浅色门。', 眼前人物='中间有一人。', 末图人物可见='可见')
        return model_reply(payload, 现场衔接='同场有变化', 眼前环境='旧挂历和书架。', 眼前人物='上一位访客',
                           对匠石示意='有访客挥手', 过程变化=[{'observation':'有人走过', 'images':[1, 2]}])

    service = VisionService(store, config, VisionModel(config, transport))
    service.field_organizer = SimpleNamespace(summary=lambda *a: LookSummary({'旧挂历':'旧挂历'}, []),
                                              close=lambda: None)
    database = SituationStore(tmp_path/'session.db')
    with database._transaction(write=True) as db:
        field_journal.initialize(db)
    inbox = FieldInbox(database, original=lambda s, f: store.image(f, s))
    service.on_field_material = lambda subject, frame, at, src, data, **kw: inbox.submit(
        subject, 'run', src, frame, at, data)
    at = time()-30

    def sample(n):
        frame = store.add_frame('stone', image((n, 55, 30)), at+n, 'camera', capture_id='cam')
        return service._observe_and_publish('stone', frame, [], ('stone', 'camera'), 'periodic_refresh')

    try:
        yield service, sample, requests, database
    finally:
        service.close()


def test_live_sequence_keeps_the_actual_time_and_evidence_of_each_part(camera, monkeypatch):
    _, sample, requests, database = camera
    monkeypatch.setattr(slow_views, 'adjacent_change', lambda *args: False)
    snaps = [sample(i) for i in range(4)]
    assert requests == ['visual_current'] * 4 + ['visual_slow_group']
    current = snaps[-1]
    assert current['field']['previous_frame'] == snaps[-2]['frame']
    assert current['field']['independent_view']
    assert current['description'] == '一扇浅色门。 中间有一人。'
    assert not current['field']['contact'] and '有人走过' in current['field']['scene_account']
    with database._transaction() as db:
        rows = db.execute('select * from field_inputs where event=?', (current['frame'],)).fetchall()
        meta = {r['part']: json.loads(r['meta']) for r in rows}
        for part in (PLACE, PEOPLE):
            assert independent_view('慢看', current['frame'], meta[part])
            assert meta[part]['observation_since'] == current['captured']
        assert not meta[EVENTS]['independent_view']
        assert meta[EVENTS]['observation_frames'] == [s['frame'] for s in snaps]
        assert meta[EVENTS]['observation_since'] == snaps[0]['captured']
        assert '旧挂历' not in str([r['text'] for r in rows])


def test_live_cut_discards_old_comparison_and_stale_window(camera, monkeypatch):
    service, sample, requests, _ = camera
    changes = iter([True, None])
    monkeypatch.setattr(slow_views, 'adjacent_change', lambda *a: next(changes))
    sample(0)
    cut = sample(1)
    assert requests == ['visual_current'] * 2
    assert cut['field']['place_relation'] == 'unknown'
    assert cut['field']['scene_relation'] == 'new'
    assert not cut['field']['previous_frame']
    with service.store.db() as db:
        assert [r[0] for r in db.execute('select frame from slow_views')] == [cut['frame']]
    next_view = sample(2)
    assert next_view['field']['previous_frame'] == cut['frame']
    assert next_view['field']['place_relation'] == 'unknown'
    assert next_view['description'] == '一扇浅色门。 中间有一人。'
    later = sample(19)
    assert not later['field']['previous_frame']
    assert requests == ['visual_current'] * 3 + ['visual_slow_group', 'visual_current']


def test_an_earlier_quick_cut_also_bounds_the_slow_process(camera, monkeypatch):
    service, sample, requests, database = camera
    monkeypatch.setattr(slow_views, 'adjacent_change', lambda *args: False)
    first = sample(0)
    at = first['captured'] + .5
    FieldInbox(database).submit('stone', 'run', '快看', 'sample', at, {
        PLACE: '另一扇门', 'capture_id': 'cam', 'trigger': '突然换场'})
    ctx = SimpleNamespace(store=database, session_for_time=lambda t: 'run')
    service.field_organizer.vision_summary = lambda *args: EnvironmentField.summary(ctx, *args, for_vision=True)
    summary = service.field_organizer.vision_summary('stone', at)
    assert summary.segment_since == at
    assert 'segment_since' not in summary
    result = sample(1)
    assert not result['field']['previous_frame']
    assert result['field']['place_relation'] == 'unknown'
    assert requests == ['visual_current', 'visual_current']


def test_quick_reference_before_group_start_is_not_a_process_note(tmp_path):
    store = VisionStore(tmp_path/'camera', VisionConfig())
    store.set_capture('stone','cam')
    at = time()-1
    old = store.add_frame('stone',image('red'),at-.3,'camera',capture_id='cam')
    latest = store.add_frame('stone',image('blue'),at,'camera',capture_id='cam')
    scope = store._brief_scope('stone',latest)
    store.save_jev_background('stone',latest,'旧挂历',[old,latest],at,scope['start_seq'],monotonic()+1,witnesses=[old])
    assert slow_views.window_notes(store,'stone',latest,'')
    assert not slow_views.window_notes(store,'stone',latest,'',since=at-.1)


@pytest.mark.parametrize('failure', [LocalQueueBusy(10), ValueError('schema_union'), BackgroundSuperseded()])
def test_an_optional_history_failure_does_not_lose_a_completed_single(camera, monkeypatch, failure):
    service, sample, _, _ = camera
    original = service.model.transport

    def fail_group(payload):
        if payload['response_format']['json_schema']['name'] == 'visual_slow_group':
            raise failure
        return original(payload)

    monkeypatch.setattr(service.model, 'transport', fail_group)
    monkeypatch.setattr(slow_views, 'adjacent_change', lambda *a: None)
    sample(0)
    snap = sample(1)
    assert snap['field']['independent_view'] and snap['field']['place_relation'] == 'unknown'
    assert snap['description'] == '一扇浅色门。 中间有一人。'


@pytest.mark.parametrize('five', [False, True])
def test_quick_field_request_isolated_from_previous_picture_and_summary(tmp_path, monkeypatch, five):
    config = VisionConfig()
    store = VisionStore(tmp_path/'camera', config)
    store.set_capture('stone', 'cam')
    at = time()-2
    frames = [store.add_frame('stone', image((i, 55, 44)), at+.25*i, 'camera', capture_id='cam')
              for i in range(6)]
    store.publish('stone', frames[0], '旧挂历', model='test')
    calls, sent = [], []

    class Brief(BriefModel):
        @property
        def available(self):
            return True

        def describe(self, *, context, images, timeout):
            calls.append((context, images))
            return json.dumps(dict(观察='门板', 画面人物='未见', 所见位置='', 新发现='门板', 参照=0,
                                   栏目='环境', 判断='首次观察', 依据=[1], 交往=''))

    worker = BriefWorker(store, config, Brief(config))
    worker.field_summary = lambda *a: LookSummary({'旧挂历':'旧挂历'}, [])
    worker.on_material = lambda *a: sent.append(a[-1])
    try:
        kwargs = {}
        if five:
            monkeypatch.setattr(slow_views, 'adjacent_change', lambda *args: True)
            scope = store._brief_scope('stone', frames[-1])
            kwargs = dict(scope_key=(scope['field_stream'], scope['start_seq']),
                          window=[Sample(f, at+.25*i, ()) for i, f in enumerate(frames[1:], 1)])
        worker._produce('stone', frames[-1], monotonic()+2, **kwargs)
        (context, pictures), = calls
        assert len(pictures) == 1 and '旧挂历' not in str(context)
        assert '环境场检查摘要' not in context and '旧场截止' not in context
        assert sent[0]['observation_frames'] == [frames[-1]]
        assert sent[0]['independent_view'] and sent[0][PLACE] == '门板'
    finally:
        worker.close()
