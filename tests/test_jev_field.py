import json
from time import time
from types import SimpleNamespace

import pytest

from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
from jshi.core.inputpack import pack_input, packet
from jshi.models import ModelResponse
from jshi.models.base import model_user_content
from jshi.vision.config import VisionConfig
from jshi.vision.contact_sheet import sample_time
from jshi.vision.store import VisionStore
from jshi.voice.jev import VoiceJEV
from tests.test_vision import image


def test_web_field_preference_is_persistent_and_subject_scoped(tmp_path):
    import asyncio
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.capture import CaptureSources
    from jshi.vision import VisionService
    from jshi.vision.web import install_vision
    store=VisionStore(tmp_path, VisionConfig())
    service=VisionService(store, store.config)
    async def deliver(*args): pass
    async def run():
        app=web.Application()
        install_vision(app,SimpleNamespace(vision=service),'s',deliver,captures=CaptureSources())
        async with TestClient(TestServer(app)) as client:
            headers={'Origin':str(client.make_url('/')).rstrip('/')}
            view = await client.get('/vision')
            assert 'id="field-mode"' not in await view.text()
            assert (await client.post('/api/vision/field-preference',headers=headers,json={'mode':'both'})).status==200
            assert (await (await client.get('/api/vision')).json())['jev_field_preference']=='both'
            assert (await client.post('/api/vision/field-preference',headers=headers,json={'mode':'bad'})).status==400
    try:
        asyncio.run(run())
    finally:
        service.close()
    assert store.field_preference('s') == 'both' and store.field_preference('other') == 'default'


def test_text_gate_uses_latest_observation_and_local_evidence_without_reading_photos(tmp_path, monkeypatch):
    from jshi.vision.jev_field import jev_field
    cfg = VisionConfig(field_text_chars=18, jev_images=True, jev_field_mode='both')
    store = VisionStore(tmp_path, cfg)
    store.set_capture('s', 'run')
    store.set_field_preference('s', 'text')
    at = time()-15
    private_source = 'phone-private-device-identifier-environment'
    stream = {'source':private_source, 'capture_id':'run'}
    for i in range(5):
        frame = store.add_frame('s', image((i*30,10,15)), at+i, **stream)
        store.publish('s', frame, f'第{i+1}次观察到书柜与花盆。'+'有人在门口挥手，请留意手部动作。'*4, model='test')
    stored = store.latest_completed('s')
    pending = [store.add_frame('s',image(color),at+5+i,**stream) for i,color in enumerate(('red','red','green'))]
    store.set_observation_status(pending[0], 'observing')
    store.set_observation_status(pending[2], 'queued')
    store.add_evidence('s', pending[0], [{'module':'local_detection','frame':pending[0],'observed_at':at+5,
        'status':'completed','result':{'detector':'yolo','detections':[{'class':'cup'},{'class':'cup'}],
                                     'comparable':True,'changed':True}}])
    monkeypatch.setattr(store, 'image', lambda *_: pytest.fail('纯文字 JEV 不应读取图片'))
    material, parts = jev_field(SimpleNamespace(store=store,config=cfg),'s',pending[-1])
    assert parts == [] and '拼图说明' not in material
    assert len(material['慢看结果']) <= 18 and material['场整理进度']['场内代表图数'] == 5
    assert '本帧所见' not in material and '场的描述' not in material
    latest, = material['场内代表图']
    assert latest['本帧背景'] == stored['description'] and latest['图'] == '场图5'
    assert latest['来源'] == '手机后置镜头' and private_source not in str(material)
    one, two, three = material['尚未入场的新图']
    assert [r['处理状态'] for r in (one,two,three)] == ['正在独立看图','已采样','等待独立看图']
    assert one['距本次最新采样秒数'] == 2 and 'cup×2' in one['本地检测线索'] and '变化' in one['本地检测线索']
    assert '本地检测线索' not in three and three['本帧背景'] == '尚无本帧独立描述'
    assert all('附件' not in r and '格号' not in r for r in (latest,one,two,three))


def test_stale_main_photo_reference_is_not_presented_as_a_jev_attachment(tmp_path, monkeypatch):
    cfg = VisionConfig()
    store = VisionStore(tmp_path,cfg)
    stale = store.add_frame('s',image(),time()-240,'photo')
    store.publish('s', stale, '较早的场景',model='test')
    vision = SimpleNamespace(store=store,config=cfg)
    frozen = pack_input(InputEnvelope('session','voice',(),SpeakerEvidence('p')),vision,'s')
    assert any(p.kind == 'image' for p in frozen.parts)
    monkeypatch.setattr(store, 'image', lambda *_: pytest.fail('过期场不应读取像素'))
    data = packet(frozen,vision,'s')
    assert 'visual_field' not in data and all(p['kind'] != 'image' for p in data['parts'])


@pytest.mark.parametrize('mode,preference', [('split','text'),('decision','images'),('combined','both'),
                                           ('legacy','default'),('serial','images')])
def test_all_gate_modes_get_text_even_with_legacy_image_opt_in(tmp_path,monkeypatch,mode,preference):
    cfg = VisionConfig(jev_images=True, jev_field_mode='both')
    store = VisionStore(tmp_path,cfg)
    store.set_capture('s','run')
    if preference != 'default':
        store.set_field_preference('s',preference)
    at = time()-6
    stream = {'source':'browser','capture_id':'run'}
    seen = store.add_frame('s',image('red'),at,**stream)
    store.publish('s',seen,'书架旁边有一扇窗。',model='test')
    pending = store.add_frame('s',image('blue'),at+2,**stream)
    vision = SimpleNamespace(store=store,config=cfg)
    raw = InputEnvelope('session','web_text',(InputPart('text','你看到了什么？'),),SpeakerEvidence('text'))
    envelope = pack_input(raw,vision,'s')
    later = store.add_frame('s',image('green'),at+3,**stream)
    monkeypatch.setattr(store,'image',lambda *_:pytest.fail('JEV 入口读取了像素'))
    data = packet(envelope,vision,'s')
    assert all(p['kind'] != 'image' for p in data['parts'])
    assert data['visual_field']['最新采样时间']==sample_time(at+2) and envelope.visual_field_anchor==pending
    assert data['visual_field']['尚未入场的新图'][0]['本帧背景']=='尚无本帧独立描述'
    calls = []
    class Judge:
        def generate(self,request):
            calls.append(request)
            return ModelResponse(text='{}',model='test')
    VoiceJEV(Judge(),mode=mode,fallback_models=[]).decide_envelope('s',envelope,{'state':'completed'},vision=vision)
    assert calls
    for request in calls:
        assert isinstance(model_user_content(request,request.input_text),str)
        assert '书架旁边有一扇窗' in request.input_text and '本次列出待入场数' in request.input_text
        assert not any(value in request.input_text for value in (seen,pending,later,'base64','随附'))


@pytest.mark.parametrize('spoken,people,context,expected', [
    ('你好，F1。我是匠石。', [{'face_ref': 'F1'}], {}, '你好。我是匠石。'),
    ("Hello, F1. I'm JShi.", [{'face_ref': 'F1'}], {}, "Hello. I'm JShi."),
    ('F1，您好！', [{'face_ref': 'F1', 'label': 'F1', 'basis': '同一面孔参考，姓名未知，位于画面中部'}], {}, '您好！'),
    ('F1, hi!', [{'face_ref': 'F1'}], {}, 'hi!'),
    ('你好，F1键在哪？', [{'face_ref': 'F1'}], {}, '你好，F1键在哪？'),
    ('Hi, F1.com is up.', [{'face_ref': 'F1'}], {}, 'Hi, F1.com is up.'),
    ('我也看 F1 赛车。', [{'face_ref': 'F1'}], {}, '我也看 F1 赛车。'),
    ('他说“你好，F1。”', [{'face_ref': 'F1'}], {}, '他说“你好，F1。”'),
    ('你好，F1。', [{'face_ref': 'F1'}], {'同场邻近发言': {'原话': '你也喜欢F1吗？'}}, '你好，F1。'),
    ('Hi, F1!', [{'face_ref': 'F1', 'label': 'F1', 'basis': '本帧人脸与已关联参考照匹配'}], {}, 'Hi, F1!'),
    ('Hi, F1!', [{'face_ref': 'F1'}, {'face_ref': 'F2', 'label': 'F1'}], {}, 'Hi, F1!'),
    ('Hi, F1!', [{'face_ref': 'F1'}], {'在场人物证据': [{'人物': 'F1'}]}, 'Hi, F1!'),
    ('Hi, F1!', [{'face_ref': 'F1', 'label': 'F1'}], {}, 'Hi, F1!'),
    ('Hi, F1!', [{'face_ref': 'F10'}], {}, 'Hi, F1!'),
    ('你好，F1。', [], {}, '你好，F1。'),
])
def test_proactive_spoken_greeting_uses_only_anonymous_face_refs(spoken, people, context, expected):
    class Judge:
        def generate(self, request):
            return ModelResponse(text=json.dumps({'encounter': '现场观察', 'route': 'speak', 'recipient': '现场', 'expression': spoken}),
                                 model='test')

    material = {'视觉观察与新采样': {'场内代表图': [{'人物': people}]}, **context}
    plan = VoiceJEV(Judge(), fallback_models=[]).visual_response('s', material)
    assert plan.items[0].text == expected


@pytest.mark.parametrize(('raw','mode'), [
    ('{"route":"quiet"}','wait'), ('{"route":"speak"}',None), ('{"expression":"你好"}',None),
])
def test_visual_review_uses_json_and_requires_a_decision(raw,mode):
    from jshi.models.base import deepseek_json_output
    class Judge:
        def generate(self, request):
            assert deepseek_json_output(request, 'deepseek-v4-flash')
            assert request.output_schema['required'] == ['route','expression']
            return ModelResponse(text=raw,model='test')
    result = VoiceJEV(Judge(),fallback_models=[]).visual_response('stone',{})
    assert (result.mode if result else None) == mode


def test_proactive_jev_ignores_legacy_parts_before_recording_or_calling_model():
    from jshi.models.prompt import build_user
    requests = []
    class Judge:
        def generate(self,request):
            assert not request.input_parts
            return ModelResponse(text='{"encounter":"旁人在看窗边的桌子","route":"quiet","expression":""}', model='test')
    material = {'视觉观察与新采样':{'场的描述':'窗边有一张桌子',
                      '尚未入场的新图':[{'图片':'随附','附件':'新图拼图1','格号':2,'处理状态':'正在独立看图'}],
                      '拼图说明':{'各页':[{'附件':'新图拼图1','格数':2}]}}, '可用屏幕动作':[]}
    plan = VoiceJEV(Judge(),fallback_models=[]).visual_response('s',material,input_parts=[
        {'kind':'image','label':'新图拼图1','image_url':'data:image/jpeg;base64,AA=='}],on_request=requests.append)
    assert plan.mode=='wait' and plan.reason=='旁人在看窗边的桌子' and not plan.verbal_text() and len(requests)==1
    text=build_user(requests[0])
    assert '窗边' in text and '正在独立看图' in text and '随附' not in text and '新图拼图1' not in text


@pytest.mark.parametrize('kind,text,current_key', [
    ('scene', '当时窗边有一个人。', '本帧所见'),
    ('change', '窗边多了一把椅子。', '相较旧场的新观察'),
    ('same', '前后两次采样的画面相同。', '相同采样图核对'),
    (None, '早先的门口和后来窗边的人。', '快看结果'),
])
def test_cached_background_is_bounded_and_earlier_observations_keep_their_own_clock(
        tmp_path, kind, text, current_key):
    from time import monotonic
    from jshi.vision.jev_field import jev_field
    cfg = VisionConfig()
    store = VisionStore(tmp_path,cfg)
    store.set_capture('s','cam')
    at = time()-8
    stream = {'source':'browser','capture_id':'cam'}
    first = store.add_frame('s',image('red'),at,**stream)
    store.publish('s',first,'原来桌上有一个红杯。',model='test')
    second = store.add_frame('s',image('blue'),at+2,**stream)
    # The third distinct capture has an identical clock.
    third = store.add_frame('s',image('green'),at+2,**stream)
    options = {'kind':kind} if kind is not None else {}
    assert store.save_jev_background('s',second,text,[first,second],at,0,monotonic()+5,**options)
    vision = SimpleNamespace(store=store,config=cfg)
    latest,parts=jev_field(vision,'s',second)
    assert not parts and latest[current_key]==text and latest['背景依据']['范围']=='包含本次最新采样'
    if kind in ('change', 'same'):
        assert '红杯' in latest['慢看结果']
    older,parts=jev_field(vision,'s',third)
    assert not parts and older['背景依据']['范围']=='截至较早采样'
    assert older['较早采样的快看结果']==text and current_key not in older
    assert older['背景依据']['截止采样时间']==sample_time(at+2)
    assert '场内代表图' not in older
    remaining,=older['尚未入场的新图']
    assert remaining['本帧背景']=='尚无本帧独立描述' and remaining['图']=='新图2'


def test_fast_scene_reads_formed_field_across_cameras_and_a_long_gap(tmp_path):
    from io import BytesIO
    from PIL import Image
    from jshi.vision.brief_sheet import prepare_brief_inputs
    store = VisionStore(tmp_path, VisionConfig())
    at = time() - 26*3600
    store.set_capture('s','yesterday')
    frames = []
    for i in range(12):
        ref = store.add_frame('s',image((10*i,15*i,18*i)), at+i,'browser',capture_id='yesterday')
        store.publish('s',ref,f'窗前有第{i}个物件。',model='fixture',change_degree='medium')
        frames.append(ref)
    store.set_capture('s','today')
    now = at+26*3600
    # A recent but unformed camera frame must not displace the field's history.
    store.add_frame('s',image('green'),now-2,'phone-unit-user',capture_id='today')
    source = BytesIO()
    Image.new('RGB',(640,360),'blue').save(source,'JPEG')
    current = store.add_frame('s',source.getvalue(),now,'phone-unit-user',capture_id='today')
    result = prepare_brief_inputs(store,'s',current,store._brief_scope('s',current),{})
    assert result.frames == [*frames,current]
    assert result.history_frame == frames[-1]
    assert result.since == at and result.context['旧场截止'] == sample_time(at+11)
    assert result.context['当前采样'] == sample_time(now)
    assert result.context['距旧场截止'] == '1天1小时59分' and result.context['距上次采样'] == '2秒'
    assert '镜头来源已切换' in result.context.values()
    assert '窗前' in result.context['旧场文字（以旧场截止为准）']
    assert 'unit' not in str(result.context) and frames[0] not in str(result.context)
    latest, sheet = result.images
    with Image.open(BytesIO(sheet['image'])) as im:
        w,h = im.width//4, im.height//3
        for i in range(12):
            pixel = im.getpixel((i%4*w+w//2, i//4*h+(h+32)//2))
            assert abs(pixel[0]-10*i)<12
    with Image.open(BytesIO(latest['image'])) as im:
        assert im.size == (272,153)
        assert im.getpixel((0,0))[2] > 235
    assert len(sheet['image'])+len(latest['image']) <= 256*1024

    from time import monotonic
    from jshi.vision.jev_background import BriefWorker
    from jshi.vision.jev_field import jev_field
    class Writer:
        def describe(self, **kwargs):
            return '又看见窗边的物件。地点布局相符。'
    worker = BriefWorker(store, store.config, Writer())
    try:
        worker._produce('s', current, monotonic()+1.5)
        snapshot, attachments = jev_field(SimpleNamespace(config=store.config,store=store),'s',current)
        timing = snapshot['背景依据']['该次看图的时间依据']
        assert not attachments and timing['旧场截止']==sample_time(at+11) and timing['距上次采样']=='2秒'
        assert timing['观察间断'] == '前后是两次独立所见，中间经过未知'
    finally:
        worker.close()


def test_current_only_and_text_only_history_are_distinct(tmp_path,monkeypatch):
    from jshi.vision.brief_sheet import prepare_brief_inputs
    store = VisionStore(tmp_path,VisionConfig())
    store.set_capture('s','session')
    at = time()-5
    def capture(i, color, source='browser'):
        return store.add_frame('s',image(color),at+i,source,capture_id='session')
    def read(frame, **kwargs):
        return prepare_brief_inputs(store,'s',frame,store._brief_scope('s',frame),{},**kwargs)
    old = capture(0,'red')
    assert len(read(old).images)==1 and '旧场截止' not in read(old).context
    store.publish('s',old,'窗外红墙。',model='fixture')
    current = capture(2,'blue')
    future = capture(4,'yellow')
    store.publish('s',future,'以后才见的黄门。',model='fixture')
    # The middle frame stays readable with its own cutoff after a later result.
    get_image = store.image
    def image_with_missing_history(frame, subject):
        if frame == old:
            raise KeyError(frame)
        return get_image(frame,subject)
    monkeypatch.setattr(store,'image',image_with_missing_history)
    result = read(current)
    assert result.frames==[current] and len(result.images)==1
    assert '红墙' in result.context['旧场文字（以旧场截止为准）'] and '黄门' not in str(result.context)
    assert read(current,max_bytes=1) is None
    with monkeypatch.context() as patch:
        patch.setattr(store, 'recent_field', lambda *args, **kwargs: {'as_of':None, 'description':'', 'frames':[]})
        lost = read(current)
        assert lost.history_frame is None and '旧场截止' not in lost.context and len(lost.images)==1
    photo = capture(5,'black','photo')
    assert read(photo).history_frame is None and '距上次采样' not in read(photo).context


def test_exact_pixels_do_not_hide_new_field_or_a_long_unobserved_interval(tmp_path):
    from time import monotonic
    from jshi.vision.brief_sheet import prepare_brief_inputs
    store=VisionStore(tmp_path,VisionConfig())
    store.set_capture('s','cam')
    at=time()-3604
    def capture(seconds):
        return store.add_frame('s',image('red'),at+seconds,'browser',capture_id='cam')
    def read(ref):
        return prepare_brief_inputs(store,'s',ref,store._brief_scope('s',ref),{})
    a=capture(0)
    store.save_jev_background('s',a,'眼前有红墙。',[a],at,0,monotonic()+1)
    b=capture(2)
    assert read(b).kind=='same'
    store.publish('s',a,'原来的红墙。',model='fixture')
    assert len(read(b).images)==2
    store.save_jev_background('s',b,'仍见红墙。',[a,b],at,0,monotonic()+1,history_frame=a)
    c=capture(3602)
    result=read(c)
    assert result.context['距上次采样']=='1小时0分' and len(result.images)==2


def test_old_field_excerpt_preserves_each_observations_time_basis():
    from jshi.vision.brief_sheet import _excerpt
    text = '2小时前：旧场。' + '窗边有人。'*40 + '\n1小时前：门打开。\n本帧：门已关。' + '窗外天黑。'*35
    excerpt = _excerpt(text)
    assert 180 < len(excerpt) <= 240 and excerpt.startswith('2小时前：')
    assert '\n1小时前：门打开。\n本帧：门已关。' in excerpt
    with_change = text.replace('1小时前：门打开。', '90分前：门关着。\n1小时前：门打开了；变化：露出走廊。\n30分前：门仍开着。')
    assert '\n…\n1小时前：门打开了；变化：露出走廊。\n…\n本帧：' in _excerpt(with_change)
