"""A local comparison may support an identity question, never a confirmed address."""
import json
from unittest.mock import Mock

import pytest

from jshi.models import ModelResponse
from jshi.models.base import model_user_content
from jshi.models.prompt import build_user
from jshi.models.routing import ProviderFailure, RoutedModel
from jshi.voice.jev import FACE_REVIEW_INSTRUCTION, SCENE_REVIEW, VoiceJEV


SUPPORT = {'本机双图比对': '支持', '距本帧秒数': 0.0, '候选人物': '陆广'}


class Judge:
    timeout = 60
    name = 'test'

    def __init__(self, **answer):
        self.answer = answer or {'route': 'quiet', 'expression': ''}
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        self.wait = self.timeout
        return ModelResponse(text=json.dumps(self.answer), model=self.name)


def test_local_comparison_reaches_only_the_text_packet_and_allows_a_question():
    judge = Judge(route='speak', recipient='核对', expression='你是{称呼}吗？')
    review = Mock(return_value={**SUPPORT, '距本帧秒数': 1.24, 'reference': b'private', 'object_id': 'internal'})
    scene = {'受话对象依据': {}, '本轮人脸复核': {'候选人物': '伪造'}}
    recorded = []
    plan = VoiceJEV(judge, fallback_models=[]).visual_response(
        's', scene, face_review=review, on_request=recorded.append,
        input_parts=[{'kind': 'image', 'image_url': 'data:image/jpeg;base64,AA=='}])
    review.assert_called_once_with(timeout=2.0)
    assert plan.verbal_text() == '你是陆广吗？'
    request, = judge.requests
    assert recorded == [request] and request.purpose == 'voice_jev_reply'
    assert not request.input_parts
    assert isinstance(model_user_content(request, build_user(request)), str)
    packet = json.loads(request.input_text)
    assert packet['本轮人脸复核'] == {**SUPPORT, '距本帧秒数': 1.2}
    assert packet['受话对象依据'] == {'核对': '陆广'}
    assert request.output_schema['properties']['recipient']['enum'] == ['现场', '核对']
    assert request.system_extra.startswith(SCENE_REVIEW.replace(
        '向这位声音候选核实称呼', '向这位候选人核实称呼') + '\n' + FACE_REVIEW_INSTRUCTION)
    assert scene == {'受话对象依据': {}, '本轮人脸复核': {'候选人物': '伪造'}}


@pytest.mark.parametrize('verdict', ['不符', '看不清'])
def test_inconclusive_comparison_supplies_no_name(verdict):
    judge = Judge()
    review = Mock(return_value={**SUPPORT, '本机双图比对': verdict, '距本帧秒数': 2.5})
    plan = VoiceJEV(judge, fallback_models=[]).visual_response('s', {}, face_review=review)
    request, = judge.requests
    assert plan.mode == 'wait'
    assert json.loads(request.input_text)['本轮人脸复核'] == {'本机双图比对': verdict, '距本帧秒数': 2.5}
    assert '陆广' not in request.input_text and '核对' not in request.output_schema['properties']['recipient']['enum']
    assert request.system_extra.startswith(SCENE_REVIEW + '\n' + FACE_REVIEW_INSTRUCTION)


@pytest.mark.parametrize('scene', [
    {'受话对象依据': {'F1': '小朱'}},
    {'同场邻近发言': {'重叠声音': True}},
    {'同场邻近发言': {'声音候选': [{'人物': '陆广'}, {'人物': '小朱'}]}},
    {'同场邻近发言': {'声音归属': '确认', '发言人': '小朱'}},
])
def test_conflicting_evidence_cannot_grant_or_leak_a_direct_address(scene):
    judge = Judge(route='speak', recipient='现场', expression='陆广，你好。', neutral_expression='你好。')
    plan = VoiceJEV(judge, fallback_models=[]).visual_response('s', scene, face_review=Mock(return_value=SUPPORT))
    request, = judge.requests
    assert plan.verbal_text() == '你好。'
    assert json.loads(request.input_text).get('受话对象依据') == scene.get('受话对象依据')
    assert '核对' not in request.output_schema['properties']['recipient']['enum']
    assert request.system_extra.startswith(SCENE_REVIEW + '\n' + FACE_REVIEW_INSTRUCTION)


@pytest.mark.parametrize('expression', ['{称呼}，你好。', '{称呼}，你好。你是{称呼}吗？'])
def test_support_does_not_authorize_a_named_greeting_even_when_voice_agrees(expression):
    judge = Judge(route='speak', recipient='核对', expression=expression)
    scene = {'同场邻近发言': {'声音候选': [{'人物': '陆广'}]}, '受话对象依据': {'核对': '陆广'}}
    plan = VoiceJEV(judge, fallback_models=[]).visual_response('s', scene, face_review=Mock(return_value=SUPPORT))
    assert not plan.verbal_text()


def test_prior_name_question_is_revoked_when_speaker_attribution_conflicts():
    judge = Judge(route='speak', recipient='核对', expression='你是{称呼}吗？')
    scene = {'同场邻近发言': {'声音候选': [{'人物': '陆广'}], '声音归属': '确认', '发言人': '小朱'},
             '受话对象依据': {'核对': '陆广'}}
    plan = VoiceJEV(judge, fallback_models=[]).visual_response('s', scene, face_review=Mock(return_value=SUPPORT))
    assert not plan.verbal_text()
    assert json.loads(judge.requests[0].input_text)['受话对象依据'] == {}
    assert scene['受话对象依据'] == {'核对': '陆广'}


@pytest.mark.parametrize('age', [None, '0', True, -0.1, 2.51, float('nan'), float('inf')])
def test_unknown_or_stale_measurement_is_ignored(age):
    judge = Judge()
    review = Mock(return_value={**SUPPORT, '距本帧秒数': age})
    VoiceJEV(judge, fallback_models=[]).visual_response('s', {}, face_review=review)
    request, = judge.requests
    assert '本轮人脸复核' not in request.input_text and FACE_REVIEW_INSTRUCTION not in request.system_extra


@pytest.mark.parametrize('outcome', ['absent', 'none', 'error', 'timeout', 'late', 'ok'])
def test_review_is_bounded_by_the_same_gate_deadline(monkeypatch, outcome):
    now = 100.0
    monkeypatch.setattr('jshi.voice.jev.monotonic', lambda: now)
    judge = Judge()
    calls = []

    def review(*, timeout):
        nonlocal now
        calls.append(timeout)
        now += 1.01 if outcome == 'late' else .25
        if outcome == 'error':
            raise ValueError('unavailable')
        if outcome == 'timeout':
            raise TimeoutError()
        return None if outcome == 'none' else SUPPORT

    plan = VoiceJEV(judge, budget_s=4, fallback_models=[]).visual_response(
        's', {'本轮人脸复核': SUPPORT}, face_review=None if outcome == 'absent' else review)
    assert calls == ([] if outcome == 'absent' else [1.0])
    assert plan.mode == 'wait' and judge.wait == pytest.approx(104 - now)
    request, = judge.requests
    assert ('本轮人脸复核' in request.input_text) == (outcome == 'ok')
    assert (FACE_REVIEW_INSTRUCTION in request.system_extra) == (outcome == 'ok')


def test_judge_failover_reuses_only_the_text_verdict():
    class Unavailable(Judge):
        def generate(self, request):
            self.requests.append(request)
            raise ProviderFailure(503, True, 'first', 'unavailable')

    first, second = Unavailable(), Judge()
    route = RoutedModel(first)
    route.replace((first, second))
    review = Mock(return_value={**SUPPORT, 'live': b'capture', 'reference': b'enrollment'})
    result = VoiceJEV(route, budget_s=12, fallback_models=[]).visual_response('s', {}, face_review=review)
    review.assert_called_once_with(timeout=2.0)
    assert result.mode == 'wait' and first.requests == second.requests
    request, = second.requests
    assert not request.input_parts and json.loads(request.input_text)['本轮人脸复核'] == SUPPORT
