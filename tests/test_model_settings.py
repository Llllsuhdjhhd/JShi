import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from jshi.app.model_settings import COGNITION_TIMEOUT_S, ModelSettings, install_model_settings
from jshi.models.base import EchoModel, ModelResponse
from jshi.models.routing import ProviderFailure, ProviderModel, RoutedModel


def process(root):
    def port(): return SimpleNamespace(_skill=SimpleNamespace(_model=EchoModel()))
    return SimpleNamespace(repository=SimpleNamespace(path=root/'subject.sqlite3'),cognition=port(),write_zone=port())


def services():
    return {'gemini':{'label':'G','protocol':'gemini','endpoint':'https://example.test/v1beta','api_key':'secret'},
            'deepseek':{'label':'D','protocol':'chat','thinking_supported':True,'paid':True,'endpoint':'https://example.test/v1','api_key':'secret'}}


def test_local_write_zone_sends_the_skill_schema_on_the_wire(monkeypatch):
    from io import BytesIO
    from jshi.core import SubjectState
    from jshi.models import ModelRequest
    from jshi.skill.zone import WOOD_WRITE_SCHEMA, WriteZoneSkill
    from jshi.style.packs import write_schema_for

    provider = ProviderModel({'label':'本机', 'protocol':'mlx', 'endpoint':'http://localhost/v1'}, 'local')
    sent = []
    def complete(request):
        sent.append(json.loads(request.data))
        schema = sent[-1].get('response_format', {}).get('json_schema', {}).get('schema', {})
        reply = '{"edit":[]}' if 'edit' in schema.get('properties', {}) else '{"rewritten_context":"已记录"}'
        return BytesIO(json.dumps({'choices':[{'message':{'content':reply}}]}).encode())

    monkeypatch.setattr(provider, '_open', complete)
    state = SubjectState('stone', '匠石', '')
    for pack, schema in [('wood', WOOD_WRITE_SCHEMA), *[(p, write_schema_for(p))
                            for p in ('smith', 'suxipo', 'aqiu')]]:
        overrides = {} if pack == 'wood' else {'persona_schema':schema, 'persona_instruction':'输出 edit'}
        WriteZoneSkill(provider).run(ModelRequest('write_zone', '写场', state, **overrides))
        wire = sent[-1]['response_format']
        assert wire['type'] == 'json_schema'
        assert wire['json_schema']['schema'] == schema

    provider.generate(ModelRequest('subject_activity', '你好', state))
    assert 'response_format' not in sent[-1]


def test_mlx_cognition_transports_its_prompt_contract_for_stream_and_light_finalize(monkeypatch):
    from io import BytesIO
    from jshi.core import SubjectState
    from jshi.models import ModelRequest
    from jshi.skill.cognition import CognitionSkill
    from jshi.subject.preparation import NeedDeep

    provider = ProviderModel({'label':'本机', 'protocol':'mlx', 'endpoint':'http://localhost/v1'}, 'local')
    sent = []
    def complete(self, request):
        wire = json.loads(request.data)
        sent.append(wire)
        reply = '{"scene_updates":[]}' if wire['stream'] else '{"need_deep":true}'
        if wire['stream']:
            event = {'choices':[{'delta':{'content':reply}}]}
            return BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n').encode())
        return BytesIO(json.dumps({'choices':[{'message':{'content':reply}}]}).encode())

    monkeypatch.setattr(ProviderModel, '_open', complete)
    skill = CognitionSkill(provider)
    for light in (True, False):
        request = ModelRequest('subject_activity', '你好', SubjectState('stone','匠石',''), light_finalize=light)
        if light:
            with pytest.raises(NeedDeep):
                skill.run(request)
        else:
            skill.run_stream(request)
        wire = sent[-1]
        schema = wire['response_format']['json_schema']['schema']
        assert wire['stream'] is (not light)
        from jshi.models.schema_check import mlx_schema
        host_schema = skill.output_schema(request)
        assert schema == mlx_schema(host_schema)
        assert json.dumps(host_schema, ensure_ascii=False, separators=(',', ':')) in wire['messages'][0]['content']


def test_interaction_scene_model_is_switchable_without_changing_person_review(tmp_path):
    from jshi.vision.config import MLX_MODEL
    from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter, scene_model_for

    runtime = process(tmp_path)
    original = runtime.person_review_model = EchoModel()
    local_profile = {'choices': [{'service': 'mlx', 'model': MLX_MODEL}], 'effort': 'off'}
    (tmp_path / 'model_settings.local.json').write_text(json.dumps({'global_profile': local_profile}))
    settings = ModelSettings(tmp_path, runtime, None)
    assert settings.routes['voice_jev_scene'].chain == (original,)
    settings.save({'name': 'voice_jev_scene', 'profile': local_profile})
    route = scene_model_for(runtime, None)
    assert route is settings.routes['voice_jev_scene'] and route.chain[0].name == MLX_MODEL
    assert runtime.person_review_model is original

    store = JEVSceneStore(tmp_path / 'interaction.json')
    store.append('sample', {'text': '阿宁刚把蓝圆挪了。'})
    provider = route.chain[0]
    class Recording:
        def generate(self, req):
            schema = provider._generation_options(req)['response_format']['json_schema']['schema']
            assert schema['required'] == ['scene'] and schema['properties']['discard_history']['maxItems'] == 0
            assert 'uniqueItems' not in schema['properties']['discard_history']
            assert req.output_schema['properties']['discard_history']['uniqueItems'] is True
            return ModelResponse(model='test', text='{"scene":"阿宁说蓝圆刚移动。"}')
    snap = store.snapshot()
    scene, _ = JEVSceneWriter(Recording()).run('stone', snap, '')
    assert store.commit(snap, scene)
    assert JEVSceneStore(store.path).snapshot()['scene'] == scene
    reopened = process(tmp_path)
    reopened.person_review_model = original
    ModelSettings(tmp_path, reopened, None)
    assert scene_model_for(reopened, None).chain[0].name == MLX_MODEL


def test_vision_defaults_to_local_qwen_and_switches_strategy_with_route(tmp_path, monkeypatch):
    from jshi.app.model_settings import MLX_MODEL
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.model import observation_format

    cfg = VisionConfig()
    runtime = process(tmp_path)
    # Installing a later route (e.g. REMS) must not rebind the image transport.
    provider = SimpleNamespace(_get_model=lambda task: 'memory', complete=lambda *args, **kw: '')
    runtime.memory = SimpleNamespace(_backend=SimpleNamespace(_pipeline=SimpleNamespace(llm=provider)))
    vision = runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    try:
        settings = ModelSettings(tmp_path, runtime, None)
        row = settings.public()['rows']['vision']
        assert vision.local_model and row['current'] == MLX_MODEL
        assert row['effective_timeout_s'] == cfg.timeout_seconds
        provider = settings.routes['vision'].chain[0]
        monkeypatch.setattr(provider,'chat',lambda *a,**kw: ModelResponse(text='本机读图',model=MLX_MODEL))
        actual=vision.model.transport({'messages':[],'max_tokens':100})
        assert actual['model']==MLX_MODEL and actual['choices'][0]['message']['content']=='本机读图'
        request = provider._payload([], response_format='json_object')
        assert json.loads(request.data)['response_format'] == observation_format()
        assert 'Authorization' not in request.headers
        assert 'response_format' not in json.loads(provider._payload([]).data)
        settings.save({'name':'vision', 'services':services(), 'profile':{
            'choices':[{'service':'deepseek','model':'deepseek-v4-flash'}]}})
        assert not vision.local_model and vision.model_name == 'deepseek-v4-flash'
    finally:
        vision.close()


def test_visual_field_pages_reach_selected_local_model_with_bounded_frame_numbers(tmp_path, monkeypatch):
    from io import BytesIO
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.model import observation_format
    from tests.test_vision import image

    cfg = VisionConfig()
    runtime = process(tmp_path)
    vision = runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    requests = []
    def read_request(request):
        requests.append(json.loads(request.data))
        answer = {'description':'杯子在右边', 'scene_relation':'same', 'change_degree':'medium',
                  'change_reason':'桌面布局相同，杯子的位置发生变化。', 'keep_scene_views':[1,7]}
        return BytesIO(json.dumps({'choices':[{'message':{'content':json.dumps(answer)}}]}).encode())
    try:
        settings = ModelSettings(tmp_path, runtime, None)
        monkeypatch.setattr(settings.routes['vision'].chain[0], '_open', read_request)
        views = [{'frame':f'private-frame-{i}', 'captured':100+i, 'image':image('green'),
                  'source':'phone-private-device-environment', 'description':f'第{i+1}次独立观察'} for i in range(7)]
        result = vision.model.observe(image('blue'), previous_image=image('red'), chronological=True,
                                      field_views=views, as_of=280)
        assert result['keep_scene_views'] == [1,7]
        wire = requests[0]
        assert wire['response_format'] == observation_format(7)
        content = wire['messages'][0]['content']
        texts = [p['text'] for p in content if p['type']=='text']
        assert '格1＝旧图1（180秒前）' in texts[1] and '格6＝旧图6（175秒前）' in texts[1]
        assert '格1＝旧图7（174秒前）' in texts[2]
        assert '本页6张，共7张' in texts[1] and '本页1张，共7张' in texts[2]
        from jshi.vision.contact_sheet import sample_time
        for i, line in enumerate([*texts[1].splitlines()[1:], *texts[2].splitlines()[1:]]):
            assert json.loads(line.split('） ', 1)[1]) == {
                '采样时间':sample_time(100+i), '来源':'手机后置镜头', '本帧背景':f'第{i+1}次独立观察'}
        assert texts[-2:] == ['对照图A：本次变化判断的起点。','当前图B：只描述这张图；对照A判断本次变化。']
        assert len([p for p in content if p['type']=='image_url']) == 4
        assert 'private-frame' not in str(content) and 'private-device' not in str(content)
    finally:
        vision.close()


def test_hot_save_persists_without_exposing_secrets(tmp_path):
    p=process(tmp_path);settings=ModelSettings(tmp_path,p,None)
    data={'services':services(),'name':'cognition','profile':{'effort':'low','choices':[{'service':'gemini','model':'gemini-3.6-flash'},{'service':'deepseek','model':'deepseek-v4-flash'}]}}
    result=settings.save(data)
    assert 'secret' not in json.dumps(result)
    assert p.cognition._skill._model.name=='gemini-3.6-flash'
    next_process=process(tmp_path)
    restored=ModelSettings(tmp_path,next_process,None)
    assert restored.public()['rows']['cognition']['current']=='gemini-3.6-flash'
    assert restored.public()['rows']['cognition']['effective_timeout_s'] == COGNITION_TIMEOUT_S
    assert all(model.timeout == COGNITION_TIMEOUT_S for model in restored.routes['cognition'].chain)
    before=settings.path.read_bytes()
    data['profile']['choices'].reverse()
    with pytest.raises(ValueError,match='DeepSeek'): settings.save(data)
    assert settings.path.read_bytes()==before
    assert p.cognition._skill._model.name=='gemini-3.6-flash'


def test_gemini_preserves_system_user_and_filters_thoughts():
    model=ProviderModel(services()['gemini'],'gemini-3.6-flash','low')
    request=model._payload([{'role':'system','content':'system rules'},{'role':'user','content':[
        {'type':'text','text':'question'},{'type':'image_url','image_url':{'url':'data:image/jpeg;base64,YQ=='}}]}])
    body=json.loads(request.data)
    assert body['systemInstruction']['parts']==[{'text':'system rules'}]
    assert body['contents'][0]['parts'][1]['inlineData']=={'mimeType':'image/jpeg','data':'YQ=='}
    assert body['generationConfig']['thinkingConfig']=={'thinkingLevel':'low'}
    assert request.get_header('User-agent').startswith('JShi/')
    assert model._text({'candidates':[{'content':{'parts':[{'text':'hidden','thought':True},{'text':'answer'}]}}]})=='answer'


def test_generic_provider_does_not_receive_deepseek_thinking_fields():
    s={**services()['deepseek'],'thinking_supported':False}
    body=json.loads(ProviderModel(s,'free-model')._payload([{'role':'user','content':'OK'}]).data)
    assert 'thinking' not in body and 'reasoning_effort' not in body


@pytest.mark.parametrize('effort,enabled,budget',[('off',False,None),('minimal',False,None),('low',True,512),('high',True,8192)])
def test_qwen_controls_thinking_explicitly(effort,enabled,budget):
    service={**services()['deepseek'],'thinking_style':'qwen'}
    model=ProviderModel(service,'qwen3.5-flash',effort)
    body=json.loads(model._payload([{'role':'user','content':'你好'}]).data)
    assert body['enable_thinking'] is enabled
    assert body.get('thinking_budget')==budget
    assert 'thinking' not in body and 'reasoning_effort' not in body


def test_fallback_and_paid_notice_before_paid_call():
    notices=[]
    class First:
        name='free';service={}
        def generate(self,request):raise ProviderFailure(429,True)
    class Last:
        name='deepseek';service={'paid':True,'label':'Paid'}
        def generate(self,request):
            assert notices==['deepseek']
            return ModelResponse(text='answer',model=self.name)
    router=RoutedModel(First(),on_paid=notices.append);router.replace([First(),Last()])
    assert router.generate(None).text=='answer'
    assert router.last['fallback']
    assert router.last['degraded'] is True
    assert router.last['fallback_reason'] == '429'
    assert router.last['model'] == 'deepseek'
    assert router.last['failed'] == [{'model': 'free', 'reason': '429'}]


def test_timeout_fallback_records_degraded_success():
    class First:
        name='preview';service={}
        def chat(self, messages, max_tokens=None):
            raise ProviderFailure(408, True, 'G · preview', '请求超时（7s）')
    class Lite:
        name='gemini-3.1-flash-lite';service={}
        def chat(self, messages, max_tokens=None):
            return ModelResponse(text='{"mode":"wait"}', model=self.name)
    router = RoutedModel(First()); router.replace([First(), Lite()])
    assert router.chat([{'role':'user','content':'hi'}]).text == '{"mode":"wait"}'
    assert router.last['degraded'] is True
    assert router.last['fallback'] is True
    assert router.last['fallback_reason'] == 'timeout'
    assert router.last['model'] == 'gemini-3.1-flash-lite'
    assert router.last['failed'][0] == {'model': 'preview', 'reason': 'timeout'}


def test_clean_success_is_not_degraded():
    class Only:
        name='gemini-3-flash-preview';service={'label':'G'}
        def chat(self, messages, max_tokens=None):
            return ModelResponse(text='ok', model=self.name)
    router = RoutedModel(Only())
    assert router.chat([{'role':'user','content':'hi'}]).text == 'ok'
    assert router.last['degraded'] is False
    assert router.last['fallback'] is False
    assert router.last['fallback_reason'] == ''
    assert router.last['failed'] == []


def test_hot_chain_gives_lite_degraded_timeout_when_not_first(tmp_path):
    settings = ModelSettings(tmp_path, process(tmp_path), None)
    settings.services['gemini'] = services()['gemini']
    profile = {
        'effort': 'low',
        'choices': [
            {'service': 'gemini', 'model': 'gemini-3-flash-preview'},
            {'service': 'gemini', 'model': 'gemini-3.1-flash-lite'},
        ],
    }
    settings.save({'name': 'cognition', 'profile': profile})
    chain = settings.routes['cognition'].chain
    assert chain[0].name == 'gemini-3-flash-preview'
    assert chain[0].timeout == COGNITION_TIMEOUT_S
    assert chain[1].name == 'gemini-3.1-flash-lite'
    from jshi.app.model_settings import DEGRADED_TIMEOUT_S
    assert chain[1].timeout == DEGRADED_TIMEOUT_S


def test_hot_chain_gives_qwen_degraded_timeout_after_lite_before_deepseek(tmp_path):
    """Qwen is slow fallback only: after lite, before DeepSeek; not hot-first."""
    settings = ModelSettings(tmp_path, process(tmp_path), None)
    settings.services['gemini'] = services()['gemini']
    settings.services['deepseek'] = services()['deepseek']
    settings.services['qwen'] = {
        'label': 'Q', 'protocol': 'chat', 'thinking_style': 'qwen', 'paid': True,
        'endpoint': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'api_key': 'secret',
    }
    profile = {
        'effort': 'low',
        'choices': [
            {'service': 'gemini', 'model': 'gemini-3-flash-preview'},
            {'service': 'gemini', 'model': 'gemini-3.1-flash-lite'},
            {'service': 'qwen', 'model': 'qwen3.5-flash'},
            {'service': 'deepseek', 'model': 'deepseek-v4-flash'},
        ],
    }
    settings.save({'name': 'cognition', 'profile': profile})
    chain = settings.routes['cognition'].chain
    from jshi.app.model_settings import DEGRADED_TIMEOUT_S, SLOW_FALLBACK_MODELS
    assert [m.name for m in chain] == [
        'gemini-3-flash-preview', 'gemini-3.1-flash-lite', 'qwen3.5-flash', 'deepseek-v4-flash',
    ]
    assert chain[0].timeout == COGNITION_TIMEOUT_S
    assert 'qwen3.5-flash' in SLOW_FALLBACK_MODELS
    assert chain[1].timeout == DEGRADED_TIMEOUT_S
    assert chain[2].timeout == DEGRADED_TIMEOUT_S
    assert chain[2].service.get('thinking_style') == 'qwen'
    # DeepSeek cognition keeps the reasoning wait even as the last fallback.
    assert chain[3].timeout == COGNITION_TIMEOUT_S


def test_no_fallback_after_stream_has_started():
    class First:
        name='free';service={}
        def generate_stream(self,request):
            yield 'partial'
            raise ProviderFailure(503,True)
    class Last:
        name='unused';service={}
        def generate_stream(self,request):raise AssertionError('must not splice outputs')
    router=RoutedModel(First());router.replace([First(),Last()])
    stream=router.generate_stream(None)
    assert next(stream)=='partial'
    with pytest.raises(ProviderFailure): next(stream)


def test_live_change_keeps_started_request_on_old_chain():
    router=None
    class Old:
        name='old';service={}
        def generate(self,request):
            router.replace([New()])
            raise ProviderFailure(429,True)
    class Tail:
        name='tail';service={}
        def generate(self,request):return ModelResponse(text='old tail',model=self.name)
    class New:
        name='new';service={}
        def generate(self,request):return ModelResponse(text='new',model=self.name)
    router=RoutedModel(Old());router.replace([Old(),Tail()])
    assert router.generate(None).text=='old tail'
    assert router.generate(None).text=='new'


def test_settings_routes_require_origin_and_never_test_on_save(tmp_path):
    async def run():
        app=web.Application();settings=install_model_settings(app,process(tmp_path),None)
        async with TestClient(TestServer(app)) as client:
            payload={'services':services(),'name':'cognition','profile':{'effort':'low','choices':[{'service':'gemini','model':'gemini-3.6-flash'}]}}
            assert (await client.post('/model-settings',json=payload)).status==403
            origin=str(client.make_url('')).rstrip('/')
            response=await client.post('/model-settings',json=payload,headers={'Origin':origin})
            assert response.status==200
            assert 'secret' not in await response.text()
            assert (await client.get('/model-settings',headers={'Sec-Fetch-Site':'cross-site'})).status==403
    asyncio.run(run())


def test_global_save_and_restart_apply_to_all_purposes(tmp_path):
    p=process(tmp_path);settings=ModelSettings(tmp_path,p,None)
    profile={'effort':'low','choices':[{'service':'gemini','model':'gemini-3.6-flash'}]}
    settings.save({'services':services(),'name':'all','profile':profile})
    assert all(route.name=='gemini-3.6-flash' for route in settings.routes.values())
    next_settings=ModelSettings(tmp_path,process(tmp_path),None)
    assert next_settings.public()['global_profile']==profile
    assert all(route.name=='gemini-3.6-flash' for route in next_settings.routes.values())
    settings.save({'name':'all','profile':{'choices':[]}})
    assert all(route.name=='deepseek-v4-flash' for route in settings.routes.values())


def test_one_save_sets_qwen_key_and_single_global_model(tmp_path):
    settings=ModelSettings(tmp_path,process(tmp_path),None)
    settings.save({'name':'all','services':{'qwen':{'endpoint':'https://dashscope.aliyuncs.com/compatible-mode/v1','api_key':'secret'}},
        'profile':{'effort':'low','choices':[{'service':'qwen','model':'qwen3.5-flash'}]}})
    assert all(len(route.chain)==1 and route.name=='qwen3.5-flash' for route in settings.routes.values())
    assert 'secret' not in json.dumps(settings.public())


def test_qwen_free_tier_error_is_specific_and_safe(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError
    def fail(request,timeout):raise HTTPError(request.full_url,403,'error',{},BytesIO(b'{"error":{"code":"AllocationQuota.FreeTierOnly","message":"quota secret"}}'))
    monkeypatch.setattr('jshi.models.routing.urlopen',fail)
    model=ProviderModel(services()['deepseek'],'qwen3.5-flash')
    with pytest.raises(ProviderFailure) as error:model.chat([{'role':'user','content':'OK'}])
    assert 'allocationquota.freetieronly' in str(error.value)
    assert 'secret' not in str(error.value)


def test_global_low_keeps_entry_jev_non_thinking_across_restart(tmp_path):
    from jshi.voice.jev import VoiceJEV
    settings=ModelSettings(tmp_path,process(tmp_path),VoiceJEV(EchoModel(), mode='legacy'))
    settings.services['deepseek']=services()['deepseek']
    profile={'effort':'low','choices':[{'service':'deepseek','model':'deepseek-v4-flash'}]}
    settings.save({'name':'all','profile':profile})
    assert settings.routes['cognition'].chain[0].effort=='low'
    assert settings.routes['voice_jev'].chain[0].effort=='off'
    restored=ModelSettings(tmp_path,process(tmp_path),VoiceJEV(EchoModel(), mode='legacy'))
    assert restored.routes['voice_jev'].chain[0].effort=='off'


@pytest.mark.parametrize('status,body,retryable',[(403,b'error code: 1010',True),(403,b'permission denied',False),(401,b'invalid key',False),(429,b'quota exceeded',True)])
def test_http_reason_classification_does_not_leak_body(monkeypatch,status,body,retryable):
    from io import BytesIO
    from urllib.error import HTTPError
    def fail(request,timeout):raise HTTPError(request.full_url,status,'error',{},BytesIO(body))
    monkeypatch.setattr('jshi.models.routing.urlopen',fail)
    model=ProviderModel(services()['gemini'],'gemini-3.6-flash')
    with pytest.raises(ProviderFailure) as error:model.chat([{'role':'user','content':'OK'}])
    assert error.value.retryable==retryable
    assert 'secret' not in str(error.value)
    assert 'gemini-3.6-flash' in str(error.value)


def test_model_status_pairs_each_fallback_attempt_and_stream_cancellation():
    events = []
    class First:
        name = 'first'
        def chat(self, messages, max_tokens=None):
            raise ProviderFailure(429, True)
    class Last:
        name = 'last'
        def chat(self, messages, max_tokens=None):
            return ModelResponse(text='ok', model=self.name)
        def generate_stream(self, request):
            yield 'one'
            yield 'two'
    router = RoutedModel(First(), on_status=events.append)
    router.replace([First(), Last()])
    assert router.chat([]).text == 'ok'
    assert [e['state'] for e in events] == ['calling', 'failed', 'calling', 'completed']
    assert events[0]['call_id'] == events[1]['call_id']
    assert events[2]['call_id'] == events[3]['call_id']
    assert events[0]['call_id'] != events[2]['call_id']
    router.replace([Last()])
    from types import SimpleNamespace
    # The visual wake-up and each speech input keep their original ownership.
    for request, refs in [
        (SimpleNamespace(purpose='subject_activity', input_items=()), []),
        (SimpleNamespace(purpose='voice_jev_entry', capability_refs=('lead','body')), ['lead','body']),
        (SimpleNamespace(purpose='subject_activity', input_items=({'input_id':'body'},)), ['body']),
    ]:
        assert list(router.generate_stream(request)) == ['one','two']
        assert events[-1]['input_ids'] == events[-2]['input_ids'] == refs
    stream = router.generate_stream(None)
    assert next(stream) == 'one'
    stream.close()
    assert [e['state'] for e in events[-2:]] == ['calling', 'cancelled']
    assert events[-1]['elapsed_ms'] >= 0


def test_model_status_callback_failure_does_not_break_response():
    class Model:
        name = 'local-test'
        def generate(self, request):
            return ModelResponse(text='ok', model=self.name)
    def broken(event):
        raise RuntimeError('observer failed')
    assert RoutedModel(Model(), on_status=broken).generate(None).text == 'ok'


def test_purpose_effort_override_survives_global_restart(tmp_path):
    from jshi.voice.jev import VoiceJEV
    settings=ModelSettings(tmp_path,process(tmp_path),VoiceJEV(EchoModel(),mode='split'))
    settings.services['deepseek']=services()['deepseek']
    default={'choices':[{'service':'deepseek','model':'deepseek-v4-flash'}],'effort':'low'}
    settings.save({'name':'all','profile':default})
    custom={**default,'effort':'high','effort_explicit':True}
    settings.save({'name':'voice_jev','profile':custom})
    again=ModelSettings(tmp_path,process(tmp_path),VoiceJEV(EchoModel(),mode='split'))
    assert again.routes['voice_jev'].chain[0].effort=='high'
    assert not again.public()['rows']['voice_jev']['inherited']
    again.save({'name':'voice_jev','profile':{'choices':[]}})
    assert again.routes['voice_jev'].chain[0].effort=='off'
    assert again.public()['rows']['voice_jev']['inherited']


def test_default_change_preserves_explicit_purpose(tmp_path):
    settings=ModelSettings(tmp_path,process(tmp_path),None)
    default={'choices':[{'service':'gemini','model':'gemini-3.6-flash'}],'effort':'low'}
    settings.save({'services':services(),'name':'all','profile':default})
    settings.save({'name':'cognition','profile':{**default,'effort':'high','effort_explicit':True}})
    settings.save({'name':'all','profile':{**default,'effort':'minimal'}})
    assert settings.routes['cognition'].chain[0].effort=='high'
    assert settings.routes['write_zone'].chain[0].effort=='minimal'


def test_memory_shared_provider_uses_selected_route(tmp_path):
    from types import SimpleNamespace
    pytest.importorskip('rems')
    class MemoryProvider:
        _invocations=[]
        def _get_model(self, task): return 'original-memory'
        def complete(self, task_type, messages, **options): return 'original'
    provider=MemoryProvider()
    p=process(tmp_path)
    p.memory=SimpleNamespace(_backend=SimpleNamespace(_pipeline=SimpleNamespace(llm=provider)))
    settings=ModelSettings(tmp_path,p,None)
    assert provider.complete('portrait',[])=='original'
    class Selected:
        name='selected-memory'
        def chat(self,messages,max_tokens=None,**options):
            assert any(m['content']=='问题' for m in messages)
            return ModelResponse(text='回答',model=self.name)
    settings.routes['memory'].replace([Selected()])
    assert provider.complete('portrait',[{'role':'user','content':'问题'}])=='回答'
    assert provider._invocations[-1].model=='selected-memory'


def test_deepseek_native_effort_max_and_invalid_explicit_minimal(tmp_path):
    settings=ModelSettings(tmp_path,process(tmp_path),None)
    settings.services['deepseek']=services()['deepseek']
    choices=[{'service':'deepseek','model':'deepseek-v4-flash'}]
    settings.save({'name':'cognition','profile':{'choices':choices,'effort':'max','effort_explicit':True}})
    model=settings.routes['cognition'].chain[0]
    payload=json.loads(model._payload([{'role':'user','content':'test'}]).data)
    assert payload['reasoning_effort']=='max' and payload['thinking']['type']=='enabled'
    with pytest.raises(ValueError,match='不支持'):
        settings.save({'name':'cognition','profile':{'choices':choices,'effort':'minimal','effort_explicit':True}})
    assert settings.routes['cognition'].chain[0].effort=='max'


def test_tool_review_uses_background_budget_without_changing_entry(tmp_path):
    settings = ModelSettings(tmp_path, process(tmp_path), None)
    profile = {'choices': [{'service': 'deepseek', 'model': 'deepseek-v4-flash'}]}
    assert settings._chain(profile, services(), purpose='tool_wrap')[0].timeout == 45.0
    assert settings._chain(profile, services(), purpose='voice_jev')[0].timeout == 7.0


def test_mlx_route_persists_without_credentials_and_keeps_message_roles(tmp_path):
    from jshi.app.model_settings import MLX_MODEL
    profile = {'choices':[{'service':'mlx','model':MLX_MODEL}], 'effort':'off', 'effort_explicit':True}
    settings = ModelSettings(tmp_path, process(tmp_path), None)
    settings.save({'name':'all', 'profile':profile})
    restored = ModelSettings(tmp_path, process(tmp_path), None)
    local = restored.routes['cognition'].chain[0]
    messages = [{'role':'system','content':'规则'}, {'role':'user','content':'你好'}]
    request = local._payload(messages, stream=True)
    body = json.loads(request.data)
    assert body['messages'] == messages
    assert body['enable_thinking'] is False
    assert body['stream_options']['include_usage']
    assert not request.has_header('Authorization')
    assert request.full_url == 'http://127.0.0.1:18765/v1/chat/completions'


def test_managed_local_model_change_reaches_saved_writers_vision_and_settings(tmp_path, monkeypatch):
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL
    old = {'choices': [{'service': 'mlx', 'model': MLX_MODEL}], 'effort': 'off'}
    (tmp_path/'model_settings.local.json').write_text(json.dumps({
        'profiles': {'write_zone': old, 'voice_jev_scene': old, 'vision': old},
        'services': {'mlx': {'protocol': 'mlx', 'endpoint': MLX_ENDPOINT}}}))
    model, endpoint = 'local/another-vlm', 'http://localhost:18771/v1'
    monkeypatch.setenv('JSHI_MLX_MODEL', model)
    monkeypatch.setenv('JSHI_MLX_ENDPOINT', endpoint)
    cfg = VisionConfig.from_env()
    assert cfg.local_mlx and (cfg.model, cfg.endpoint) == (model, endpoint)
    runtime = process(tmp_path)
    runtime.person_review_model = EchoModel()
    runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    try:
        settings = ModelSettings(tmp_path, runtime, None)
        assert settings.public()['services']['mlx']['models'] == [model]
        for name in ('write_zone','voice_jev_scene','vision'):
            route = settings.routes[name].chain[0]
            assert (route.name, route.service['endpoint']) == (model, endpoint)
        assert runtime.vision.model.local_vision_route()[0] == model
        assert runtime.vision.brief_worker.model.available
    finally:
        runtime.vision.close()


def test_limited_local_thinking_is_saved_per_field_and_only_applies_to_its_task(tmp_path):
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.config import MLX_MODEL
    from jshi.vision.model import observation_format

    runtime = process(tmp_path)
    runtime.person_review_model = EchoModel()
    cfg = VisionConfig()
    runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    profile = {'choices':[{'service':'mlx', 'model':MLX_MODEL}], 'effort':'low', 'effort_explicit':True}
    try:
        settings = ModelSettings(tmp_path, runtime, None)
        for name in ('vision', 'write_zone', 'voice_jev_scene'):
            row = settings.save({'name':name, 'profile':profile})['rows'][name]
            assert row['effective_effort'] == 'low' and '256' in row['mlx_efforts']['low']
            assert row['efforts'] == row['mlx_efforts']
        cognition = settings.save({'name':'cognition', 'profile':profile})['rows']['cognition']
        assert cognition['effective_effort'] == 'low' and '256' in cognition['mlx_efforts']['low']
        with pytest.raises(ValueError, match='不支持'):
            settings.save({'name':'cognition', 'profile':dict(profile, effort='xhigh')})
        restored = ModelSettings(tmp_path, runtime, None)
        vision = restored.routes['vision'].chain[0]
        schema = observation_format(2)
        for fmt in ('json_object', schema):
            payload = json.loads(vision._payload([], max_tokens=1200, response_format=fmt).data)
            assert payload['enable_thinking'] and payload['thinking_budget'] == 256
            assert payload['max_tokens'] == 1456
            assert payload['response_format'] == (schema if isinstance(fmt, dict) else observation_format())
        photo = json.loads(vision._payload([], max_tokens=80).data)
        assert photo['enable_thinking'] is False and 'thinking_budget' not in photo and photo['max_tokens'] == 80
        smaller = restored._chain({**profile, 'effort':'minimal'}, restored.services, 'vision')[0]
        packet = json.loads(smaller._payload([], max_tokens=1200, response_format=schema).data)
        assert packet['thinking_budget'] == 128 and packet['max_tokens'] == 1328
        for name in ('write_zone','voice_jev_scene'):
            model = restored.routes[name].chain[0]
            packet = json.loads(model._payload([], response_format='json_object').data)
            assert packet['enable_thinking'] and packet['thinking_budget'] == 256
            previous = restored._chain({k:v for k,v in profile.items() if k!='effort_explicit'}, restored.services, name)[0]
            assert previous.effort == 'off'
        off_profile = {**profile, 'effort': 'off'}
        off_row = restored.save({'name': 'write_zone', 'profile': off_profile})['rows']['write_zone']
        assert off_row['effective_effort'] == 'off'
        assert off_row['efforts']['off'] == '关闭 · 直接回答'
    finally:
        runtime.vision.close()


def test_two_independent_4b_views_with_qwen4_thinking(tmp_path, monkeypatch):
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.config import MLX_ENDPOINT, BRIEF_MLX_MODEL, BRIEF_MLX_ENDPOINT

    qwen4 = 'mlx-community/Qwen4-35B-A3B-4bit'
    slow = 'http://127.0.0.1:18768/v1'
    monkeypatch.setenv('JSHI_MLX_MODEL', qwen4)
    monkeypatch.setenv('JSHI_MLX_SLOW_ENDPOINT', slow)
    monkeypatch.setenv('JSHI_VISION_BRIEF_MODEL', BRIEF_MLX_MODEL)
    monkeypatch.setenv('JSHI_VISION_BRIEF_ENDPOINT', BRIEF_MLX_ENDPOINT)
    profile = {'choices':[{'service':'mlx','model':qwen4}], 'effort':'off'}
    path = tmp_path/'model_settings.local.json'
    path.write_text(json.dumps({'profiles':{'vision':profile}}))
    cfg = VisionConfig.from_env()
    assert cfg.local_mlx and cfg.endpoint == slow
    runtime = process(tmp_path)
    runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    try:
        jev = SimpleNamespace(model=EchoModel(), mode='split')
        settings = ModelSettings(tmp_path, runtime, jev)
        settings.save({'name':'voice_jev','profile':profile})
        fast = settings.routes['voice_jev'].chain[0]
        assert (fast.name, fast.service['endpoint']) == (qwen4, MLX_ENDPOINT)
        brief = runtime.vision.brief_worker.model
        assert brief._route()[1].geturl() == BRIEF_MLX_ENDPOINT
        assert not brief.shares_field_endpoint
        settings.save({'name':'all','profile':profile})
        assert settings.public()['rows']['vision']['current'] == BRIEF_MLX_MODEL
        assert runtime.vision.model.local_vision_route()[1].geturl() == slow
        assert json.loads(path.read_text())['profiles']['vision'] == profile
    finally:
        runtime.vision.close()


def test_independent_slow_view_rejects_remote_endpoint(monkeypatch):
    from jshi.vision import VisionConfig
    monkeypatch.setenv('JSHI_MLX_SLOW_ENDPOINT', 'https://example.test:18768/v1')
    with pytest.raises(ValueError, match='独立慢看'):
        VisionConfig.from_env()


def test_archive_instances_send_to_selected_local_services(tmp_path, monkeypatch):
    from io import BytesIO
    from jshi.subject import SubjectProcess
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.config import BRIEF_MLX_MODEL
    from tests.test_write_zone_split import ReplyModel, runtime

    large = 'mlx-community/Qwen4-35B-A3B-4bit'
    monkeypatch.setenv('JSHI_MLX_MODEL', large)
    monkeypatch.setenv('JSHI_VISION_ARCHIVE_TEXT_INSTANCE', 'mlx')
    monkeypatch.setenv('JSHI_VISION_ARCHIVE_IMAGE_INSTANCE', 'slow')
    monkeypatch.setenv('JSHI_MLX_SLOW_ENDPOINT', 'http://127.0.0.1:18767/v1')
    calls = []

    def send(request, **kwargs):
        assert not request.has_header('Authorization')
        payload = json.loads(request.data)
        calls.append((request.full_url, payload['model']))
        assert not any(k.startswith('_') for k in payload)
        if payload['stream']:
            return BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n'
                           b'data: [DONE]\n')
        return BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')

    monkeypatch.setattr('jshi.vision.model.urlopen', send)
    thinking = ReplyModel()
    initial, repo = runtime(tmp_path, thinking, None)
    cfg = VisionConfig.from_env()
    camera = VisionService(VisionStore(tmp_path / 'vision', cfg), cfg)
    try:
        SubjectProcess(repo, initial.identities, thinking, vision=camera)
        for images in ((), [('图', b'image')]):
            camera.field_organizer.ask('整理', material={}, response_schema=None, images=images)
        camera.model.review_archive('place', [('图', '', '', b'image')])
        assert calls == [('http://127.0.0.1:18765/v1/chat/completions', large),
                         ('http://127.0.0.1:18768/v1/chat/completions', BRIEF_MLX_MODEL),
                         ('http://127.0.0.1:18768/v1/chat/completions', BRIEF_MLX_MODEL)]
        assert camera.model.config.endpoint == 'http://127.0.0.1:18767/v1'
    finally:
        camera.close()


def test_managed_photo_archive_yields_but_live_description_keeps_priority(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO
    from jshi.models import mlx_scheduler
    from jshi.vision import VisionConfig, VisionService, VisionStore

    cfg = VisionConfig(endpoint='http://127.0.0.1:24961/v1')
    runtime = process(tmp_path)
    runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    scheduled = []

    @contextmanager
    def send(provider, request):
        endpoint = provider.service['endpoint']
        state = mlx_scheduler._endpoint(endpoint)
        with state.condition:
            active = state.background[0]
            scheduled.append((active[1], active[4]))
        payload = json.loads(request.data)
        assert not any(k.startswith('_') for k in payload)
        if payload['stream']:
            with mlx_scheduler.quick_look(endpoint):
                yield BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n'
                              b'data: [DONE]\n')
        else:
            yield BytesIO(b'{"choices":[{"message":{"content":"live"}}]}')

    try:
        ModelSettings(tmp_path, runtime, None)
        monkeypatch.setattr(ProviderModel, '_open', send)
        model = runtime.vision.model
        with pytest.raises(mlx_scheduler.LocalQueueBusy):
            model.review_archive('place', [('图', '', '', b'image')])
        assert model.describe(b'current', question='看到了什么？') == 'live'
        assert scheduled == [(20, 'vision_archive'), (0, 'vision')]
    finally:
        runtime.vision.close()


def test_online_field_fallback_and_schema_retry_share_budget_and_never_spill_to_camera(tmp_path, monkeypatch):
    from jshi.subject import SubjectProcess
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from tests.test_write_zone_split import ReplyModel, runtime

    monkeypatch.delenv('JSHI_VISION_ARCHIVE_TEXT_INSTANCE', raising=False)
    monkeypatch.setenv('JSHI_MLX_SLOW_ENDPOINT', 'http://127.0.0.1:18768/v1')
    thinking = ReplyModel()
    route = RoutedModel(thinking)
    initial, repo = runtime(tmp_path, thinking, None)
    thinking._skill = SimpleNamespace(_model=route)
    cfg = VisionConfig.from_env()
    camera = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    clock, calls = [0], []
    def generate(model, request):
        assert model.route == 'field_organizer'
        calls.append((model.name, model.timeout))
        if len(calls) == 1:
            clock[0] += 3
            return ModelResponse(model=model.name, text='{"x":"wrong"}')
        clock[0] += 2
        raise TimeoutError('连接失败')

    try:
        SubjectProcess(repo, initial.identities, thinking, vision=camera)
        monkeypatch.setattr('jshi.subject.process.time', SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(ProviderModel, 'generate', generate)
        monkeypatch.setattr(camera.model, 'background_json', lambda *a, **k: pytest.fail('camera fallback'))
        ask = camera.field_organizer.ask
        assert ask._local_archive_text()
        route.replace([ProviderModel(services()['deepseek'], n, timeout=30) for n in ('first','second')])
        assert not ask._local_archive_text()
        with pytest.raises(TimeoutError):
            ask('整理', material={}, response_schema={'name':'environment_experience',
                'schema':{'type':'object', 'properties':{'x':{'type':'string','enum':['ok']}},'required':['x']}})
        assert calls == [('first',9),('first',6),('second',4)]
    finally:
        camera.close()


def test_launcher_restores_native_level_without_changing_other_routes(tmp_path, monkeypatch):
    from jshi.app.model_settings import effort_options
    from jshi.core.skillconfig import SkillConfigStore

    q4 = 'mlx-community/Qwen4-35B-A3B-4bit'
    monkeypatch.setenv('JSHI_MLX_MODEL', q4)
    monkeypatch.setenv('JSHI_MODEL_THINKING', 'off')
    monkeypatch.delenv('JSHI_SKILL_INTROSPECTION_THINKING', raising=False)
    store = SkillConfigStore()
    assert store.profile('introspection').thinking == 'enabled'
    assert store.profile('cognition').thinking == 'disabled'
    monkeypatch.setenv('JSHI_SKILL_INTROSPECTION_THINKING', 'off')
    assert store.profile('introspection').thinking == 'disabled'

    def load():
        runtime = process(tmp_path)
        runtime.reflection_executor = SimpleNamespace(model=EchoModel(), skills={})
        return ModelSettings(tmp_path, runtime, None)

    profile = {'choices': [{'service':'mlx', 'model':q4}], 'effort':'off'}
    settings = load()
    rows = settings.save({'name':'all','profile':profile})['rows']
    assert rows['introspection']['label'] == '思考'
    assert rows['introspection']['effective_effort'] == 'low'
    assert rows['cognition']['effective_effort'] == rows['write_zone']['effective_effort'] == 'off'
    assert list(effort_options('deepseek', 'deepseek-v4-flash')) == ['off','low','high','max']
    assert list(effort_options('mlx', q4)) == ['off','minimal','low','native_low','high','xhigh']
    assert list(effort_options('mlx', 'Qwen3-VL-4B-Instruct-4bit')) == ['off']
    for key in ('low', 'native_low', 'high', 'xhigh', 'off'):
        settings.save({'name':'introspection','profile':dict(profile,effort=key,effort_explicit=True)})
        saved = json.loads((tmp_path/'model_settings.local.json').read_text())
        assert saved['profiles']['introspection']['effort'] == 'off'  # older checkout reads this
        settings = load()
        state = settings.public()
        assert state['services']['mlx']['defaults']['introspection'][q4] == 'low'
        assert state['rows']['introspection']['effective_effort'] == key
        assert state['rows']['cognition']['effective_effort'] == 'off'
        assert state['rows']['write_zone']['effective_effort'] == 'off'


def test_native_level_never_leaks_to_another_model_or_provider(tmp_path, monkeypatch):
    from jshi.app.model_settings import effective_effort, restored_profile
    q4 = 'mlx-community/Qwen4-35B-A3B-4bit'
    monkeypatch.setenv('JSHI_MLX_MODEL', q4)
    settings = ModelSettings(tmp_path, process(tmp_path), None)
    profile = dict(choices=[dict(service='mlx', model=q4)], effort='xhigh', effort_explicit=True)
    settings.save({'name':'cognition','profile':profile})
    raw = json.loads((tmp_path/'model_settings.local.json').read_text())['profiles']['cognition']
    assert restored_profile(raw, 'Qwen3.6-35B-A3B')['effort'] == 'off'
    assert restored_profile(raw, q4)['effort'] == 'xhigh'
    assert effective_effort('deepseek','deepseek-v4-flash','introspection',{'effort':'off'})=='low'
    assert effective_effort('deepseek','deepseek-v4-flash','introspection',{'effort':'off','effort_explicit':True})=='off'
    with pytest.raises(ValueError,match='不支持'):
        settings._chain(dict(profile,choices=[dict(service='deepseek',model='deepseek-v4-flash')]),services(),'cognition')


def test_only_background_place_conflicts_yield_to_main_writer(tmp_path, monkeypatch):
    from io import BytesIO
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.config import BRIEF_MLX_MODEL, MLX_ENDPOINT
    from jshi.situation import field_protocol, place_recall
    from jshi.models.mlx_scheduler import LocalQueueBusy, background_slot, background_scope

    large = 'mlx-community/Qwen4-35B-A3B-4bit'
    monkeypatch.setenv('JSHI_MLX_MODEL', large)
    monkeypatch.setenv('JSHI_MLX_ENDPOINT', MLX_ENDPOINT)
    monkeypatch.setenv('JSHI_MLX_SLOW_ENDPOINT', 'http://127.0.0.1:18768/v1')
    monkeypatch.delenv('JSHI_VISION_ARCHIVE_IMAGE_INSTANCE', raising=False)
    cfg = VisionConfig.from_env()
    runtime = process(tmp_path)
    runtime.vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg)
    calls = []
    def send(self, request):
        payload = json.loads(request.data)
        calls.append((payload['model'], payload['stream'], payload['enable_thinking']))
        if payload['stream']:
            return BytesIO(b'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
    monkeypatch.setattr(ProviderModel, '_open', send)
    try:
        ModelSettings(tmp_path, runtime, None)
        def submit(schema):
            runtime.vision.model.background_json('核验', images=[('图1', b'pixel')], response_schema=schema)
        with background_scope(None, queue_wait=0), background_slot(MLX_ENDPOINT, priority=10):
            with pytest.raises(LocalQueueBusy):
                submit(field_protocol.place_image_schema(1))
            submit(place_recall.recognition_schema(['L1']))
        submit(field_protocol.place_image_schema(1))
        portrait = field_protocol.contract('environment_experience', {'肖像所见':field_protocol.string(32)})
        submit(portrait)
        assert calls == [(BRIEF_MLX_MODEL, False, False), (large, True, False), (BRIEF_MLX_MODEL, True, False)]
    finally:
        runtime.vision.close()
