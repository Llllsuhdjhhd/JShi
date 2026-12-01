"""Third mode: controls, identity, fallbacks, loop ownership and settings."""
import asyncio
from copy import copy, deepcopy
from time import monotonic
import json

import pytest

from jshi.decision.base import DecisionResult
from jshi.decision.entry_policy import ENTRY, entry_action
from jshi.decision.service import DecisionService, defaults
from jshi.voice.jev import VoiceJEV
from jshi.voice.jev_decision import entry_bridge
from tests.test_decision_runtime import answers
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_voice import process, FakeCloud, Model as MainModel


def decision(address='direct', expression='complete', effect='redirect', work='none'):
    return DecisionResult('success', answers(ENTRY, dict(address=address, expression=expression,
                           task_effect=effect, work_after_stop=work)), model='decision-fixture')


def native_answer(questions):
    values = {}
    defaults = dict(effect='redirect', work='none', level='L2', memory='no', image='no', route='main', ack='no')
    for key in questions:
        values[key] = defaults.get(key, {'p':'unknown','c':'unknown','a':'direct','e':'complete'}.get(key[0]))
    return DecisionResult('success', answers(questions, values), model='native-fixture')


def run(result=None, *, bound=True, outputs=None, callback=None, current=None, batch=None):
    config = defaults()
    config['mode'] = 'active'
    result = result or decision()
    model = Model(outputs or [])
    gate = VoiceJEV(model, mode='decision', fallback_models=[])
    batch = batch or [{'n': 1, 'who': 'P1', 'text': '请解释一下', 'source': 'web_text' if bound else 'audio',
                      'speaker': {'method': 'user_selected' if bound else 'voiceprint'},
                      'candidates': [{'who': 'P1'}]}]
    delivery = {'state': 'completed', '_decision_entry': lambda state, **kwargs: (result, config)}
    return gate.decide_batch('stone', batch, [], delivery, on_entry=callback, is_current=current), model


def test_bound_input_on_old_decision_protocol_hands_off_without_chat():
    value, model = run()
    assert not value.model_error and value.route == 'main'
    assert value.items[0].speaker_pick == 'P1'
    assert not model.requests and value.main_prompt_hint['level'] == 1
    assert value.process_refs == ('I1',) and value.needs_main_review
    assert value.stage_records[0]['stage'] == 'decision_entry'


def test_voice_identity_on_old_decision_protocol_is_the_only_chat_request():
    identity = {'items': entry()['items'], 'source_conflict': False}
    value, model = run(bound=False, outputs=[identity])
    assert not value.model_error and value.items[0].speaker_level == '确定'
    assert [r.purpose for r in model.requests] == ['voice_jev_identity']
    assert '不选择路由' in model.requests[0].system_extra


@pytest.mark.parametrize('expression,route', [('incomplete', 'wait'), ('complete', 'background')])
def test_wait_and_background_do_not_prepare(expression, route):
    value, model = run(decision(address='direct' if route == 'wait' else 'other',
                                expression=expression, effect='keep'), outputs=[])
    assert value.route == route and not value.model_error and not model.requests
    assert value.pending_refs == (('I1',) if route == 'wait' else ())


def test_stop_before_identity_and_no_duplicate_callback():
    calls = []
    def identity(request):
        assert len(calls) == 1 and calls[0].control == 'stop'
        return {'items': entry()['items'], 'source_conflict': False}
    def applied(value):
        calls.append(value)
        return 3
    value, _ = run(decision(effect='stop'), bound=False, outputs=[identity], callback=applied)
    assert value.control == 'stop' and value.control_applied and value.applied_epoch == 3
    assert len(calls) == 1 and not value.model_error


def test_stop_and_tool_operation_is_silent_l1():
    calls = []
    value, _ = run(decision(effect='stop', work='required'),
                   callback=lambda v: calls.append(v))
    assert len(calls) == 1 and value.silent_operation
    assert value.route == 'main' and value.main_prompt_hint['level'] == 1
    assert not value.direct_reply and not value.waiting_reply


def test_uncertain_falls_back_to_complete_entry_with_main_hint():
    first = entry(front=preparation(level=2))
    value, model = run(decision(address='uncertain'), outputs=[first])
    assert value.route == 'main' and not value.model_error
    assert value.main_prompt_hint['level'] == 2 and value.process_refs == ('I1',)
    assert [r.purpose for r in model.requests] == ['voice_jev_entry']
    assert '回应许可与材料可用性' in model.requests[0].input_text
    assert sum(r['stage'] == 'decision_fallback' for r in value.stage_records) == 1


def test_source_conflict_falls_back_without_restoring_stopped_answer():
    value, model = run(decision(effect='stop'), bound=False,
        outputs=[{'items': entry()['items'], 'source_conflict': True}, entry()], callback=lambda v: 9)
    assert value.control == 'stop' and value.silent_operation and value.applied_epoch == 9
    assert not value.model_error and value.route == 'main'
    assert [r.purpose for r in model.requests] == ['voice_jev_identity', 'voice_jev_entry']


def test_stale_never_calls_identity_or_split():
    calls = 0
    def current():
        nonlocal calls
        calls += 1
        return calls == 1
    value, model = run(current=current)
    assert value.model_error and not model.requests


def test_multiple_inputs_do_not_call_decision_bridge():
    rows = [{'n': n, 'who': 'P1', 'text': '半句', 'candidates': [{'who': 'P1'}]} for n in (1, 2)]
    first = entry(items=entry()['items'] + [dict(entry()['items'][0], i=2)], process_refs=['I1', 'I2'])
    value, model = run(batch=rows, outputs=[first])
    assert not value.model_error
    assert value.stage_records[0]['reason'] == 'unsupported_scope'
    assert [r.purpose for r in model.requests] == ['voice_jev_entry']


@pytest.mark.parametrize('provider', ['bailian', 'typesafe'])
def test_provider_specific_thresholds_and_missing_confidence(provider):
    config = defaults()
    data = decision()
    thresholds = config['entry_thresholds'][provider]
    assert entry_action(data, ['I1'], thresholds)['route'] == 'prepare'
    modified = deepcopy(data.answers)
    modified['task_effect'].pop('confidence')
    assert entry_action(DecisionResult('success', modified), ['I1'], thresholds) is None


def test_saved_old_settings_merge_new_defaults(tmp_path):
    old = defaults()
    for key in ('entry', 'entry_timeout_ms', 'entry_thresholds'):
        old.pop(key)
    old['provider'] = 'typesafe'
    (tmp_path/'decision_settings.local.json').write_text(json.dumps(old), encoding='utf8')
    config = DecisionService(tmp_path).config
    assert config['provider'] == 'typesafe' and config['entry'] is True


@pytest.mark.parametrize('mode', ['off', 'shadow', 'active'])
def test_bridge_uses_host_loop_and_frozen_configuration(tmp_path, mode):
    async def scenario():
        service = DecisionService(tmp_path)
        service.config['mode'] = mode
        calls = []
        async def decide(purpose, state, **kwargs):
            assert asyncio.get_running_loop() is loop
            calls.append((purpose, kwargs['config_snapshot']['mode']))
            return decision()
        service.decide = decide
        loop = asyncio.get_running_loop()
        bridge = entry_bridge(service)
        service.config['mode'] = 'off'
        result, config = await asyncio.to_thread(bridge, {'material': '合成测试'})
        await asyncio.sleep(.01)
        assert config['mode'] == mode
        assert len(calls) == (0 if mode == 'off' else 1)
        assert result.status == ('success' if mode == 'active' else 'unavailable')
        await service.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('prepare_times_out', [False, True])
def test_voice_host_keeps_accepted_entry_and_runs_main_once(process, prepare_times_out):
    from jshi.app.voice import VoiceConversation
    from jshi.models import ModelResponse, ResponsePlan
    from jshi.voice.volc import Transcript
    class Quiet(MainModel):
        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(model='quiet', response_plan=ResponsePlan(mode='ignore'))
    process.cognition = Quiet()
    process.style_packs.set('stone', 'smith')
    model = Model([])
    async def scenario():
        async def send(message):
            pass
        voice = VoiceConversation(process, 'stone', FakeCloud(), send, timeout_s=.15 if prepare_times_out else 3,
                                  jev=VoiceJEV(model, mode='decision', fallback_models=[]))
        voice.decisions.config['mode'] = 'active'
        calls = []
        release = asyncio.Event()
        async def decide(purpose, state, **kwargs):
            calls.append(purpose)
            if prepare_times_out and len(calls) == 2:
                await release.wait()
            return native_answer(kwargs['questions'])
        voice.decisions.decide = decide
        try:
            await voice.accept(Transcript('匠石，解释一下', 'A', 0, 1000, True))
            await asyncio.wait_for(voice.queue.join(), 4)
            await asyncio.wait_for(voice.turn_queue.join(), 4)
            assert calls == ['entry', 'entry'], [r.input_text for r in model.requests]
            assert len(process.cognition.requests) == 1 and voice.epoch == 1
            assert [r.purpose for r in model.requests if r.purpose != 'voice_jev_scene'] == []
            diagnostics = [row.content for row in process.repository.list_history('stone')
                           if row.event_type == 'voice_jev_diagnostics'][-1]
            assert diagnostics['timed_out'] == prepare_times_out
            assert diagnostics['route'] == 'main' and diagnostics['process_refs'] == ['I1']
            assert diagnostics['front_choice'] == 'main_silent'
        finally:
            release.set()
            await asyncio.gather(*voice.jev_running, return_exceptions=True)
            await voice.close()
    asyncio.run(scenario())


def test_third_mode_persists_across_restart(tmp_path):
    from jshi.app.model_settings import ModelSettings
    from tests.test_model_settings import process as settings_process
    from jshi.models.base import EchoModel
    settings = ModelSettings(tmp_path, settings_process(tmp_path), VoiceJEV(EchoModel(), mode='split'))
    assert settings.save({'jev_mode': 'decision'})['jev_mode'] == 'decision'
    gate = VoiceJEV(EchoModel(), mode='split')
    restored = ModelSettings(tmp_path, settings_process(tmp_path), gate)
    assert restored.public()['jev_mode'] == gate.mode == 'decision'


def test_selected_text_http_uses_same_decision_service(process):
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    from jshi.decision import decision_service
    model = Model([preparation()])
    gate = VoiceJEV(model, mode='decision', fallback_models=[])
    service = decision_service(process)
    service.config['mode'] = 'active'
    calls = []
    async def decide(purpose, state, **kwargs):
        calls.append(purpose)
        return native_answer(kwargs['questions'])
    service.decide = decide
    async def scenario():
        async with TestClient(TestServer(create_app(process, 'stone', VoiceConfig(api_key=''), jev=gate))) as client:
            response = await client.post('/text-input', headers={
                'Origin': str(client.make_url('')).rstrip('/'), 'Accept': 'application/x-ndjson'},
                json={'text': '解释一下', 'object_id': 'lux-id'})
            assert response.status == 200
            await response.read()
            assert calls == ['entry', 'entry']
            assert [r.purpose for r in model.requests if r.purpose != 'voice_jev_scene'] == []
    asyncio.run(scenario())


def test_legacy_auth_failure_cools_down_the_original_gate():
    class Denied:
        def generate(self, request):
            exc = RuntimeError('denied')
            exc.status = 401
            raise exc
    gate = VoiceJEV(Denied(), mode='legacy', fallback_models=[])
    snapshot = copy(gate)
    snapshot._cooldown_owner = gate
    snapshot.decide_batch('stone', [{'n': 1, 'text': '你好', 'who': 'P1'}], [], {'state': 'completed'})
    assert gate._unavailable_until > monotonic()
    assert '401' in gate._unavailable_error
    assert snapshot._unavailable_until == 0


@pytest.mark.parametrize('expression', ['incomplete', 'uncertain'])
def test_background_unfinished_scope_uses_full_entry(expression):
    result = decision(address='other', expression=expression, effect='keep')
    assert entry_action(result, ['I1'], defaults()['entry_thresholds']['bailian']) is None


@pytest.mark.parametrize('variant', ['split', 'combined', 'legacy', 'native-decisions', 'identity-review'])
def test_final_identity_request_joins_voice_presence_scene_and_textual_visual_background(variant):
    from time import time
    from jshi.models.base import model_user_content
    from jshi.vision.contact_sheet import sample_time

    spoken = '我把门打开了'
    visual = '左侧书架旁有人抬头。'
    scene = '前一句在问隔壁房间是谁。'
    face = '同次采样的人脸与档案匹配，只支持该人在场。'
    at = time()
    background = {'场的描述':visual, '背景依据':{'截止采样时间':sample_time(at-2), '范围':'截至较早采样'}}
    batch = [{'n':1,'who':'unknown','text':spoken,'source':'voice','at':at*1000,
              'voice_evidence':{'pick':'P1','strength':'weak','basis':'原始声纹','score':.213},
              'candidates':[{'who':'P1','source':'voiceprint','score':.213},
                            {'who':'P2','source':'visual_presence','applicability':face}]}]
    delivery = {'state':'completed','now':at*1000,'jev_scene':scene,
                'envelope':{'environment':{'frame':'host-frame','captured':at,'described_at':at,'image_available':True},
                            'visual_field':background,'parts':[{'kind':'image','image_url':'data:image/jpeg;base64,old'}]}}
    bridge_calls = []
    native = variant == 'native-decisions'
    if native or variant == 'identity-review':
        def bridge(state, **kwargs):
            bridge_calls.append((state,kwargs))
            answer = native_answer(kwargs['questions']) if native else decision()
            return answer, defaults()
        if native:
            bridge.protocol='native-v3'
            bridge.report=lambda *_: None
        delivery['_decision_entry']=bridge
    identity = {'items':entry()['items'],'source_conflict':False}
    outputs = {'split':[entry(front=preparation())], 'combined':[{**entry(),'preparation':preparation()}],
               'legacy':[{**entry(),'level':2,'route':'main','recall_memory':False,'reply':''}],
               'identity-review':[identity], 'native-decisions':[]}
    model = Model(outputs[variant])
    mode = 'decision' if delivery.get('_decision_entry') else variant
    result = VoiceJEV(model,mode=mode,fallback_models=[]).decide_batch('stone',batch,[],delivery)
    if native:
        assert bridge_calls and result.stage_records[0]['stage']=='decision_entry'
        state,kwargs=bridge_calls[0]
        assert set(kwargs['questions']['p1']['criteria']) == {'unknown','P1','P2'}
        text = state['material']
    else:
        final = model.requests[0]
        assert final.purpose == {'identity-review':'voice_jev_identity','split':'voice_jev_entry',
                                 'combined':'voice_jev','legacy':'voice_jev'}[variant]
        text = final.input_text
        assert isinstance(model_user_content(final,text),str)
    assert all(value in text for value in (spoken,visual,sample_time(at-2),scene,face,'0.213','voiceprint','visual_presence'))
    assert 'base64' not in text and 'host-frame' not in text
