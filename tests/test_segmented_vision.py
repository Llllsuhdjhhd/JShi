"""Shared environment review keeps foreground admission points and source-bound visual evidence."""
import base64
from io import BytesIO
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.vision.config import VisionConfig
from jshi.vision.contact_sheet import sample_time
from jshi.vision.model import VisionModel


NOW = 1_796_090_020
CURRENT = {'description': '左侧白墙上有蓝牌，右侧有人举起手掌。', 'spatial_observation': '白墙蓝牌。',
           'contact': '有人朝镜头举掌。', 'next_check': '', 'people_observation':'右侧的人举掌。'}
RELATION = {'scene_relation': 'same', 'place_relation': 'same', 'change_degree': 'medium',
            'change_reason': '白墙蓝牌仍相接，观察角度改变。', 'observer_motion': '转动', 'observer_basis': '蓝牌移入画面。',
            'arrival_kind': '无', 'arrival_detail': '', 'keep_scene_views': [1]}


def picture(color):
    with BytesIO() as output:
        Image.new('RGB', (700, 460), color).save(output, 'JPEG')
        return output.getvalue()


def message(payload):
    name = payload['response_format']['json_schema']['name']
    return {'visual_current': CURRENT, 'visual_evidence': {'description': '桌边可见灯罩'},
            'visual_relation': RELATION}[name].copy()


def reply(value):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(value, ensure_ascii=False)}}]}


def test_staged_current_history_and_bounded_comparison():
    calls = []
    def send(payload):
        calls.append(payload)
        return reply(message(payload))

    model = VisionModel(VisionConfig(), send)
    old = [{'frame': 'private-storage-key', 'image': picture('red'), 'description': '旧图中人物低头。' * 70,
            'change_reason': '左墙下是壁炉。', 'captured': NOW - 18.5, 'spatial_observation': '红桌靠门。'}]
    result = model.observe_segmented(picture('blue'), previous_image=picture('yellow'),
                                     previous_view={'captured': NOW - 2.1}, previous='已整理的旧场' * 1500,
                                     field_views=old, as_of=NOW)
    assert [c['response_format']['json_schema']['name'] for c in calls] == [
        'visual_current', 'visual_evidence', 'visual_relation']
    for call, expected in zip(calls, (1, 1, 0)):
        assert not call['enable_thinking'] and not call['stream'] and call['max_tokens'] <= 216
        parts = call['messages'][0]['content']
        text = parts[0]['text']
        assert 'private-storage-key' not in text and len(text) < 1200
        images = [p['image_url']['url'] for p in parts if p['type'] == 'image_url']
        assert len(images) == expected
        for url in images:
            with Image.open(BytesIO(base64.b64decode(url.split(',', 1)[1]))) as im:
                assert max(im.size) == 448
    now, old_photo, compare = [c['messages'][0]['content'][0]['text'] for c in calls]
    assert '红桌靠门' not in now and '旧图中人物低头' not in now
    assert sample_time(NOW - 2.1) in old_photo and '白墙蓝牌' not in old_photo
    assert '18.5秒前' in compare and '此前比较：左墙下是壁炉' in compare and '红桌靠门' in compare
    assert '"空间参照":"白墙蓝牌。"' in compare
    assert result['description'] == CURRENT['description'] and result['keep_scene_views'] == [1]
    account = result['scene_account']
    assert account.index(sample_time(NOW - 18.5)) < account.index(sample_time(NOW - 2.1)) < account.index(sample_time(NOW))
    assert '壁炉' not in account  # Prior comparative evidence is not a direct sighting.


def test_busy_segment_retries_in_place_and_comparison_failure_preserves_current():
    attempts = []
    def send(payload):
        name = payload['response_format']['json_schema']['name']
        attempts.append(name)
        if name == 'visual_evidence' and attempts.count(name) == 1:
            raise LocalQueueBusy(2000)
        if name == 'visual_relation':
            return reply({**RELATION, 'keep_scene_views': [99]})
        return reply(message(payload))

    model = VisionModel(VisionConfig(), send)
    result = model.observe_segmented(picture('blue'), previous_image=picture('red'),
                                     previous_view={'captured': NOW - 4}, as_of=NOW)
    assert attempts == ['visual_current', 'visual_evidence', 'visual_evidence', 'visual_relation']
    assert result['description'] == CURRENT['description'] and result['contact'] == CURRENT['contact']
    assert result['scene_relation'] == 'uncertain' and result['place_relation'] == 'unknown'
    assert not result['scene_account'] and 'keep_scene_views' not in result


def test_missing_current_does_not_publish_history():
    def truncated(payload):
        return {'choices': [{'finish_reason': 'length', 'message': {'content': '{"description":'}}]}
    with pytest.raises(ValueError, match='未完整返回'):
        VisionModel(VisionConfig(), truncated).observe_segmented(picture('red'), previous='旧场')


def test_quick_look_arriving_during_current_read_precedes_relation_request(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from jshi.models import mlx_scheduler
    from jshi.models.routing import ProviderModel

    url = 'http://localhost:24688/v1'
    provider = ProviderModel({'protocol':'mlx', 'label':'local', 'endpoint':url}, 'local', route='vision')
    model = VisionModel(VisionConfig())
    model.route = SimpleNamespace(chain=(provider,))
    current_started, finish_current, relation_waiting = Event(), Event(), Event()
    sent = []
    state = mlx_scheduler._endpoint(url)
    wait = state.condition.wait

    def waiting(timeout=None):
        relation_waiting.set()
        return wait(timeout)

    def open_phase(request):
        payload = json.loads(request.data)
        name = payload['response_format']['json_schema']['name']
        sent.append(name)
        if name == 'visual_current':
            current_started.set()
            assert finish_current.wait(3)
        result = CURRENT if name == 'visual_current' else {**RELATION, 'keep_scene_views': []}
        return BytesIO(json.dumps(reply(result)).encode())

    monkeypatch.setattr(state.condition, 'wait', waiting)
    monkeypatch.setattr(provider, '_open', open_phase)
    with ThreadPoolExecutor(max_workers=1) as pool:
        group = pool.submit(model.observe_segmented, picture('blue'), previous='蓝牌紧靠白墙。', as_of=NOW)
        try:
            assert current_started.wait(2)
            with mlx_scheduler.quick_look(url):
                finish_current.set()
                assert relation_waiting.wait(2)
                assert sent == ['visual_current']
            assert group.result(timeout=2)['scene_relation'] == 'same'
            assert sent == ['visual_current', 'visual_relation']
        finally:
            finish_current.set()


def test_future_old_photo_cannot_supply_scene_or_invalidate_current():
    names = []
    def send(payload):
        names.append(payload['response_format']['json_schema']['name'])
        return reply(message(payload))
    model = VisionModel(VisionConfig(), send)
    result = model.observe_segmented(picture('red'), previous_image=picture('blue'), as_of=NOW,
                                     previous_view={'captured':NOW + 1})
    assert names == ['visual_current']
    assert result['description'] == CURRENT['description'] and result['scene_relation'] == 'uncertain'


def test_route_swap_keeps_started_observation_on_one_local_provider():
    purposes = []
    model = VisionModel(VisionConfig(), lambda _: pytest.fail('used a route that can fall back'))
    class Local:
        service = {'protocol': 'mlx', 'endpoint': 'http://localhost:18765/v1'}
        name = 'local-test'
        def chat(self, messages, max_tokens, *, purpose, response_format):
            purposes.append(purpose)
            model.route.chain = (SimpleNamespace(service={'protocol':'chat'}, name='newly-selected'),)
            value = CURRENT if purpose == 'visual_current' else {**RELATION, 'keep_scene_views': []}
            return SimpleNamespace(text=json.dumps(value, ensure_ascii=False), model=self.name, metadata={})

    model.route = SimpleNamespace(chain=(Local(),))
    result = model.observe_segmented(picture('red'), previous='白墙上看得到蓝牌。', as_of=NOW)
    assert result['scene_relation'] == 'same' and model.response.model == 'local-test'
    assert purposes == ['visual_current', 'visual_relation']
    with pytest.raises(ValueError, match='本机视觉端点'):
        model.observe_segmented(picture('white'))


def test_visual_delta_uses_this_samples_people_and_frozen_room_refs():
    from jshi.vision.look_result import LookSummary, look_decision

    history = LookSummary({'地点':'待确认'},[{'section':'所处环境','text':'窗边放有椅子','event':'private-event-id'}])
    calls = []
    def send(payload):
        name = payload['response_format']['json_schema']['name']
        calls.append((name,payload['messages'][0]['content'][0]['text']))
        if name=='visual_current':
            return reply({**CURRENT,'people_observation':'靠门一人站在右侧'})
        return reply({**RELATION,'keep_scene_views':[], '栏目':'环境','参照':1,'新发现':'',
                      '画面人物':'可见','所见位置':'右侧','判断':'复见'})

    model = VisionModel(VisionConfig(),transport=send)
    result = model.observe_segmented(picture('blue'), previous='昨日的椅子在窗旁',
                                     current_view={'captured':NOW,'field_summary':history})
    assert [name for name,_ in calls] == ['visual_current','visual_relation']
    assert '窗边放有椅子' not in calls[0][1]
    assert '靠门一人站在右侧' in calls[1][1] and '窗边放有椅子' in calls[1][1]
    assert all('private-event-id' not in text for _,text in calls)
    action = look_decision(result,history)
    assert action['suggestion']=='刷新' and action['look']['target']==('private-event-id','所处环境')
