"""Inspect request payloads with a local fixture, without contacting a model."""
from io import BytesIO
import json

import pytest

from jshi.core import SubjectState
from jshi.models import ModelRequest, call_log
from jshi.models.routing import ProviderModel, is_qwen4


QWEN4 = 'mlx-community/Qwen4-35B-A3B-4bit'
MLX = {'protocol': 'mlx', 'label': 'local', 'endpoint': 'http://localhost/v1'}


@pytest.mark.parametrize('level,native,budget', [
    ('off', None, None), ('minimal', None, 128), ('low', None, 256),
    ('native_low', 'low', None), ('high', 'high', None), ('xhigh', 'xhigh', None),
])
def test_mlx_introspection_payload_and_log_agree(monkeypatch, level, native, budget):
    provider = ProviderModel(MLX, QWEN4, level, route='introspection', max_tokens=900)
    records, sent = [], []

    def complete(request):
        sent.append(json.loads(request.data))
        return BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"stop"}]}')

    monkeypatch.setattr(provider, '_open', complete)
    monkeypatch.setattr(call_log, 'record', records.append)
    provider.generate(ModelRequest('introspection', '整理材料', SubjectState('stone', '匠石', ''),
                                   output_schema={'type': 'object', 'properties': {}}))
    body, = sent
    row, = records
    assert body['response_format']['json_schema']['name'] == 'introspection'
    assert body['enable_thinking'] is (level != 'off')
    assert row['effort'] == level
    assert row.get('reasoning_effort') == body.get('reasoning_effort') == native
    assert row.get('thinking_budget') == body.get('thinking_budget') == budget
    assert body['max_tokens'] == 900 + (budget or 0)


@pytest.mark.parametrize('route', ['cognition', 'voice_jev', 'voice_jev_scene', 'write_zone', 'vision'])
def test_mlx_qwen4_native_effort_preserves_restricted_subtasks(route):
    provider = ProviderModel(MLX, QWEN4, 'xhigh', route=route)
    body = json.loads(provider._payload([], response_format='json_object').data)
    assert body['reasoning_effort'] == 'xhigh' and body['enable_thinking']
    assert 'thinking_budget' not in body and 'max_tokens' not in body
    if route == 'vision':
        schema = {'type': 'json_schema', 'json_schema': {'name': 'visual_current'}}
        body = json.loads(provider._payload([], response_format=schema).data)
        assert not body['enable_thinking'] and 'reasoning_effort' not in body


def test_streaming_thinking_off_overrides_native_effort_for_one_request(monkeypatch):
    provider = ProviderModel(MLX, QWEN4, 'native_low', route='cognition')
    records, sent = [], []

    def complete(self, request):
        sent.append(json.loads(request.data))
        return BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n')

    monkeypatch.setattr(ProviderModel, '_open', complete)
    monkeypatch.setattr(call_log, 'record', records.append)
    for off in (True, False):
        request = ModelRequest('subject_activity', '问候', SubjectState('stone', '匠石', ''), thinking_off=off)
        assert list(provider.generate_stream(request)) == ['{}']
    assert [row['effort'] for row in records] == ['off', 'native_low']
    assert not sent[0]['enable_thinking'] and 'reasoning_effort' not in sent[0]
    assert sent[1]['enable_thinking'] and sent[1]['reasoning_effort'] == 'low'


def test_qwen4_native_parameters_stay_out_of_other_models():
    assert is_qwen4(QWEN4) and is_qwen4('qwen4')
    for name in ('mlx-community/Qwen3.6-35B-A3B-4bit', 'Qwen40', 'nonqwen4', 'Qwen4/other'):
        assert not is_qwen4(name)
        body = json.loads(ProviderModel(MLX, name, 'high', route='write_zone')._payload([]).data)
        assert not body['enable_thinking'] and 'reasoning_effort' not in body
    limited = json.loads(ProviderModel(MLX, 'Qwen3.6', 'low', route='write_zone')._payload([]).data)
    assert limited['thinking_budget'] == 256
