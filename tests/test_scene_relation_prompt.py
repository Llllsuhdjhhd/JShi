import json

import pytest

from jshi.models.routing import ProviderModel
from jshi.vision.config import VisionConfig
from jshi.vision.model import VisionModel, observation_format, slow_observation_format


def observe(reply, data_dir, **materials):
    def respond(payload):
        return {'choices': [{'message': {'content': json.dumps(reply)}}]}

    return VisionModel(VisionConfig(), respond, data_dir=data_dir).observe(b'current', **materials)


def test_scene_schema_separates_continuity_from_within_scene_change():
    schema = observation_format()['json_schema']['schema']
    for fields in (list(schema['properties']), schema['required']):
        assert fields[:5] == ['description', 'spatial_observation', 'scene_relation', 'change_degree', 'change_reason']
    assert schema['properties']['scene_relation']['enum'] == ['same', 'new', 'uncertain']
    assert schema['properties']['change_degree']['enum'] == ['none', 'low', 'medium', 'unknown']
    assert 'next_drop' not in schema['required']
    assert slow_observation_format(12)['json_schema']['schema']['properties']['next_drop']['maximum'] == 4


@pytest.mark.parametrize('relation', ['new', 'uncertain'])
def test_separate_scenes_cannot_be_joined_in_the_account(tmp_path, relation):
    reply = {'description': '当前画面是一辆公交车。', 'scene_relation': relation, 'change_degree': 'unknown',
             'change_reason': '旧图是足球场，当前是街道。', 'scene_account': '未经确认的连续经过'}
    result = observe(reply, tmp_path, previous_image=b'prior')
    assert result['scene_relation'] == relation and result['scene_account'] == ''
    assert result['description'] == reply['description']


@pytest.mark.parametrize('fields', [
    {'change_degree': 'high'},  # An older-format answer cannot establish a boundary.
    {'scene_relation': 'new', 'change_degree': 'medium'},
    {'scene_relation': 'uncertain', 'change_degree': 'none'},
    {'scene_relation': 'same', 'change_degree': 'high'},
    {'scene_relation': 'new', 'change_degree': 'unknown', 'change_reason': ' '},
    {'scene_relation': 'other', 'change_degree': 'unknown'},
])
def test_invalid_comparison_cannot_start_a_new_scene(tmp_path, fields):
    reply = {'description': '当前现场', 'change_reason': '旧图与当前图的依据', **fields}
    with pytest.raises(ValueError):
        observe(reply, tmp_path, previous='旧场描述')


@pytest.mark.parametrize('protocol', ['chat', 'gemini'])
def test_cloud_json_requests_receive_both_judgments_in_the_prompt(tmp_path, protocol):
    requests = []
    service = {'protocol': protocol, 'endpoint': 'https://example.invalid/api', 'api_key': 'test'}
    provider = ProviderModel(service, 'vision-test', route='vision')

    def respond(payload):
        wire = provider._payload(payload['messages'], response_format=payload['response_format']['type'])
        requests.append(json.loads(wire.data))
        reply = {'description': '蓝圆在上方。', 'scene_relation': 'same', 'change_degree': 'medium',
                 'change_reason': '底色与红块保持一致，蓝圆的位置改变。'}
        return {'choices': [{'message': {'content': json.dumps(reply)}}]}

    model = VisionModel(VisionConfig(model='vision-test', endpoint=service['endpoint']), respond, data_dir=tmp_path)
    assert model.observe(b'now', previous='蓝圆先前在右边。')['scene_relation'] == 'same'
    assert len(requests) == 1
    request = requests[0]
    if protocol == 'gemini':
        assert request['generationConfig']['responseMimeType'] == 'application/json'
        text = request['contents'][0]['parts'][0]['text']
    else:
        assert request['response_format'] == {'type': 'json_object'}
        text = request['messages'][0]['content'][0]['text']
    assert 'scene_relation填same' in text and '填new' in text and '填uncertain' in text
    assert 'new和uncertain一律填unknown' in text
    assert 'change_degree填none' in text and 'low（细微）' in text and 'medium（明显）' in text
    assert 'high（整体换场）' not in text


@pytest.mark.parametrize(('kind','detail','motion','expected'), [
    ('无','','转动','unknown'),
    ('穿过空间边界','玻璃门','转动','unknown'),
    ('读到新地点标识','南京路','无法判断','unknown'),
    ('读到新地点标识','中山路','无法判断','unknown'),
    ('穿过空间边界','越过玻璃门来到街面','平移','changed'),
])
def test_physical_arrival_requires_current_evidence(tmp_path,kind,detail,motion,expected):
    reply = {'description':'镜头越过玻璃门来到街面，路牌写着中山路。','scene_relation':'new',
             'place_relation':'changed','change_degree':'unknown','change_reason':'取景变了。',
             'arrival_kind':kind,'arrival_detail':detail,'observer_motion':motion}
    result = observe(reply,tmp_path,previous_image=b'prior')
    assert result['scene_relation']=='new' and result['place_relation']==expected
