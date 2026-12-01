"""Failure isolation, field validation and explicit-text fallback."""
import asyncio
import json
from urllib.error import URLError

import pytest
from aiohttp.test_utils import TestClient, TestServer

from jshi.models.routing import ProviderFailure
from jshi.models import ModelResponse
from jshi.voice.jev import VoiceJEV, BatchDecision
from jshi.voice.jev_errors import failure_details, JEVStaleError, JEVCooldownError
from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_voice import process


@pytest.mark.parametrize('exc,phase,expected', [
    (ProviderFailure(402, False), 'model_call', 'billing'),
    (ProviderFailure(403, False), 'model_call', 'authentication'),
    (ProviderFailure(429, True), 'model_call', 'rate_limit'),
    (ProviderFailure(500, True), 'model_call', 'provider_http'),
    (URLError('closed connection'), 'model_call', 'transport'),
    (TimeoutError(), 'model_call', 'timeout'),
    (JEVStaleError(), 'output_schema', 'stale'),
    (JEVCooldownError(), 'internal', 'cooldown'),
    (URLError(TimeoutError()), 'model_call', 'timeout'),
    (ValueError('length 402 invalid'), 'output_schema', 'output_schema'),
])
def test_failure_category_uses_operation_and_http_status(exc, phase, expected):
    assert failure_details(exc, phase)['error_kind'] == expected


def test_schema_error_reports_missing_and_extra_fields():
    from jshi.voice.jev_serial import validate, preparation_schema
    with pytest.raises(ValueError, match=r'missing=.*route.*extra=.*oops'):
        validate({'oops': 1}, preparation_schema())


def test_billing_failure_cools_down_without_a_second_model_call():
    model = Model([ProviderFailure(402, False)])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    batch = [{'n': 1, 'who': 'P1', 'text': '?'}]
    first = gate.decide_batch('stone', batch, [], {})
    assert first.stage_records[-1]['error_kind'] == 'billing'
    second = gate.decide_batch('stone', batch, [], {})
    assert second.stage_records[-1]['error_kind'] == 'cooldown'
    assert len(model.requests) == 1


def test_bad_answer_preserves_entry_control_scope_and_original_raw():
    first = entry(front={'route': 'self_reply', 'reply': '字段不足，不能交付'})
    model = Model([first, TimeoutError('handoff timeout')])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': 'hello'}], [], {})
    assert not result.model_error and result.control == 'redirect' and result.route == 'main'
    assert result.process_refs == ('I1',) and not result.direct_reply and not result.waiting_reply
    assert [request.purpose for request in model.requests] == ['voice_jev_entry', 'voice_jev_handoff']
    assert any(stage.get('error_kind') == 'timeout' and stage['stage'] == 'voice_jev_handoff' for stage in result.stage_records)
    assert result.stage_records[0]['discarded_preparation']
    assert json.loads(result.stage_records[0]['raw']) == first


@pytest.mark.parametrize('mode,field', [('split', 'front'), ('combined', 'preparation')])
def test_eligible_answer_does_not_need_to_repeat_entry_reason(mode, field):
    short = preparation(route='self_reply', level=3, reply='你好。')
    del short['reason']
    model = Model([entry(**{field: short})])
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '匠石，你好', 'source': 'web_text'}], [],
        {'state': 'completed', 'short_chat': {'allowed': True, 'person_code': 'P1'}})
    assert result.route == 'self_reply' and result.direct_reply == '你好。'
    assert result.decision_reason == '当前明确向匠石交往' and len(model.requests) == 1


@pytest.mark.parametrize('route,control', [('wait', 'keep'), ('background', 'stop')])
def test_invalid_unsolicited_front_cannot_erase_a_valid_control_or_wait(route, control):
    first = entry(route=route, control=control, front={'reply': '未经许可'})
    model = Model([first])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '匠石，等一下。', 'source': 'voice'}], [],
        {'state': 'playing'})
    assert result.route == route and result.control == control and not result.model_error
    assert result.pending_refs == (('I1',) if route == 'wait' else ())
    assert not result.direct_reply and len(model.requests) == 1


def test_empty_optional_history_list_is_accepted_without_history(tmp_path):
    class SceneModel:
        def generate(self, request):
            schema = json.loads(request.system_extra.split('JSON Schema：')[1])
            assert schema['properties']['discard_history']['maxItems'] == 0
            return ModelResponse(text='{"scene":"当前问候","discard_history":[]}', model='fake')
    store = JEVSceneStore(tmp_path/'scene.json')
    store.append('a', {'text':'hello'})
    snapshot = store.snapshot()
    scene, _ = JEVSceneWriter(SceneModel()).run('stone', snapshot, '')
    assert store.commit(snapshot, scene)
    assert not store.snapshot()['events']


def test_scene_billing_failure_preserves_cooldown_and_pending_events(tmp_path):
    model = Model([ProviderFailure(402, False)])
    # This fixture special-cases scene generation, so use a counted failing model.
    calls = []
    def fail(request):
        calls.append(request)
        raise ProviderFailure(402, False)
    model.generate = fail
    writer = JEVSceneWriter(model)
    store = JEVSceneStore(tmp_path/'scene.json')
    store.append('a', {'text':'hello'})
    snapshot = store.snapshot()
    with pytest.raises(ProviderFailure):
        writer.run('stone', snapshot, '')
    assert snapshot['failure']['error_kind'] == 'billing'
    with pytest.raises(JEVCooldownError):
        writer.run('stone', store.snapshot(), '')
    assert len(calls) == 1 and len(store.snapshot()['events']) == 1


@pytest.mark.parametrize('kind,control,fallback', [
    ('output_schema', 'keep', True), ('transport', 'keep', True),
    ('stale', 'keep', False), ('output_schema', 'stop', False),
])
def test_selected_text_failure_is_explicit_and_never_silently_ignored(process, kind, control, fallback):
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    class FailedGate(VoiceJEV):
        def decide_envelope(self, *args, **kwargs):
            return BatchDecision(action='ignore', route='background', control=control,
                model_error='fixture failure', stage_records=({'stage':'voice_jev_entry',
                'status':'failed', 'error_kind':kind},))
    async def run():
        app = create_app(process, 'stone', VoiceConfig(api_key=''), jev=FailedGate())
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url('')).rstrip('/')
            response = await client.post('/text-input', headers={
                'Origin':origin, 'Accept':'application/x-ndjson'}, json={'text':'？','object_id':'lux-id'})
            events = [json.loads(line) for line in (await response.text()).splitlines()]
            if fallback:
                assert any(e['type']=='jev_fallback' and e['failure_kind']==kind for e in events)
                done = next(e for e in events if e['type']=='complete')
                assert done['route']=='main' and done['jev_fallback']
                assert process.last_model_response is not None
            else:
                assert events[-1]['type']=='error'
                assert process.last_model_response is None
            diagnostics = [r.content for r in process.repository.list_history('stone')
                           if r.event_type=='text_jev_diagnostics']
            assert diagnostics and diagnostics[-1]['failure_kind']==kind
            assert diagnostics[-1]['fallback_to_main'] == fallback
    asyncio.run(run())


def test_background_scene_schema_failure_keeps_raw_and_request_link(process):
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    class SceneModel:
        name = 'fixture-scene'
        def generate(self, request):
            return ModelResponse(text='{"scene":"当前现场","unexpected":[]}', model=self.name)
    class BackgroundGate(VoiceJEV):
        def decide_envelope(self, *args, **kwargs):
            return BatchDecision(action='ignore', route='background', control='keep', judged=True)
    async def run():
        gate = BackgroundGate(SceneModel(), mode='split')
        async with TestClient(TestServer(create_app(process, 'stone', VoiceConfig(api_key=''), jev=gate))) as client:
            origin = str(client.make_url('')).rstrip('/')
            response = await client.post('/text-input', headers={'Origin':origin},
                                         json={'text':'hello','object_id':'lux-id'})
            body = await response.json()
            assert body['route'] == 'control'
        rows = [r.content for r in process.repository.list_history('stone')
                if r.event_type=='text_jev_scene_failure']
        assert len(rows) == 1
        assert rows[0]['error_kind'] == 'output_schema'
        assert "extra=['unexpected']" in rows[0]['error']
        assert json.loads(rows[0]['model_raw'])['unexpected'] == []
        assert rows[0]['prompt_activity_id'].startswith('jev-scene-text-')
    asyncio.run(run())


def test_failed_spoken_gate_reports_only_its_own_inputs_without_handoff(process):
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from tests.test_tool_lifecycle import FakeCloud

    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        gate = VoiceJEV(Model([TimeoutError('fixture timeout')]), mode='split', fallback_models=[])
        conversation = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate)
        try:
            speaker = SpeakerEvidence('track1', 'guest', '访客', 'unknown', 'unassigned_audio')
            row = SceneUtterance('你知道我跟你一起在哪里吗', speaker, 256321, 257821, input_id='body')
            decision, record, items = await conversation._judge((row,), speaker, False)
            proceed, _ = await conversation._settle_judgment((row,), decision, record, items, origin='speech')
            event = next(message for message in messages if message['type'] == 'jev_completeness')
            assert event['failed'] and event['failure_kind'] == record['failure_kind'] == 'timeout'
            assert event['input_ids'] == ['body'] and not event['main_input_ids']
            assert event['route'] == 'background' and not event['fallback_to_main'] and not proceed
        finally:
            await conversation.close()

    asyncio.run(run())
