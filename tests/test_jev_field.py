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
    assert len(material['场的描述']) <= 18 and material['场整理进度']['场内代表图数'] == 5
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


def test_proactive_jev_ignores_legacy_parts_before_recording_or_calling_model():
    from jshi.models.prompt import build_user
    requests = []
    class Judge:
        def generate(self,request):
            assert not request.input_parts
            return ModelResponse(text='{"route":"quiet","expression":""}', model='test')
    material = {'视觉场与新图':{'场的描述':'窗边有一张桌子',
                      '尚未入场的新图':[{'图片':'随附','附件':'新图拼图1','格号':2,'处理状态':'正在独立看图'}],
                      '拼图说明':{'各页':[{'附件':'新图拼图1','格数':2}]}}, '可用屏幕动作':[]}
    plan = VoiceJEV(Judge(),fallback_models=[]).visual_response('s',material,input_parts=[
        {'kind':'image','label':'新图拼图1','image_url':'data:image/jpeg;base64,AA=='}],on_request=requests.append)
    assert plan.mode=='wait' and len(requests)==1
    text=build_user(requests[0])
    assert '窗边' in text and '正在独立看图' in text and '随附' not in text and '新图拼图1' not in text


def test_cached_background_is_bounded_and_earlier_observations_keep_their_own_clock(tmp_path):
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
    text = '当时窗边有一个人。'
    assert store.save_jev_background('s',second,text,[first,second],at,0,monotonic()+5)
    vision = SimpleNamespace(store=store,config=cfg)
    latest,parts=jev_field(vision,'s',second)
    assert not parts and latest['场的描述']==text and latest['背景依据']['范围']=='包含本次最新采样'
    older,parts=jev_field(vision,'s',third)
    assert not parts and older['背景依据']['范围']=='截至较早采样'
    assert older['背景依据']['截止采样时间']==sample_time(at+2)
    assert '场内代表图' not in older
    remaining,=older['尚未入场的新图']
    assert remaining['本帧背景']=='尚无本帧独立描述' and remaining['图']=='新图2'


@pytest.mark.parametrize('pending_count',[0,1,2,3])
def test_brief_writer_has_one_compact_old_page_and_one_clear_latest_page(tmp_path,pending_count):
    from io import BytesIO
    from PIL import Image
    from jshi.vision.brief_sheet import prepare_brief_inputs
    store=VisionStore(tmp_path,VisionConfig())
    store.set_capture('s','cam')
    at=time()-16
    colors,frames={},[]
    for i in range(12+pending_count):
        color=(17*i,7*i,240-10*i)
        with BytesIO() as buf:
            Image.new('RGB',(840,480),color).save(buf,'JPEG')
            frame=store.add_frame('s',buf.getvalue(),at+i,'phone-private-id-user',capture_id='cam')
        colors[frame]=color
        frames.append(frame)
        if i<12:
            store.publish('s',frame,f'桌上第{i+1}种摆法',model='test')
    anchor=frames[-1]
    field=store.recent_field('s',anchor_frame=anchor)
    context,pages=prepare_brief_inputs(store,'s',field,anchor)
    assert context['场内代表图数']==12 and context['待入场总数']==pending_count
    assert context['附件数']==len(pages)==2
    assert [p['张数'] for p in context['图页']]==[6,max(1,pending_count)]
    assert sum(len(page['image']) for page in pages)<=256*1024
    assert all(raw not in str(context) for raw in frames+['private-id'])
    latest_refs=pages[-1]['source_frames']
    assert [r['frame'] for r in latest_refs]==(frames[12:] or [anchor])
    for page,legend in zip(pages,context['图页']):
        refs=page['source_frames']
        times=[r['captured'] for r in refs]
        assert times==sorted(times) and page['label']==legend['附件']
        with Image.open(BytesIO(page['image'])) as sheet:
            cols=min(3,len(refs))
            rows=(len(refs)+cols-1)//cols
            tile_w,tile_h=sheet.width//cols,sheet.height//rows
            assert tile_w <= (148 if page is pages[0] else 388)
            if page is pages[-1]:
                assert tile_w >= 380
            for i,(ref,entry) in enumerate(zip(refs,legend['逐格'])):
                assert ref['cell']==entry['格号']==i+1
                assert entry['采样时间']==sample_time(ref['captured']) and entry['来源']=='手机前置镜头'
                assert entry['距最新采样秒数']==at+len(frames)-1-ref['captured']
                if ref['frame'] in frames[:12]:
                    assert f'第{frames.index(ref["frame"])+1}种摆法' in entry['本帧背景']
                else:
                    assert entry['本帧背景']=='尚无本帧独立描述'
                pixel=sheet.getpixel((int((i%cols+.5)*tile_w),int((i//cols+.5)*tile_h)))
                assert all(abs(got-want)<8 for got,want in zip(pixel,colors[ref['frame']]))


def test_brief_writer_keeps_equal_time_repeated_views_and_skips_missing_anchor(tmp_path,monkeypatch):
    from jshi.vision.brief_sheet import prepare_brief_inputs
    store=VisionStore(tmp_path,VisionConfig())
    store.set_capture('s','run')
    at=time()-3
    frames=[store.add_frame('s',image(color),at,'browser',capture_id='run') for color in ('red','green','red')]
    field=store.recent_field('s',anchor_frame=frames[-1])
    read=store.image
    unavailable={frames[1]}
    def pixels(frame,subject):
        if frame in unavailable:
            raise KeyError(frame)
        return read(frame,subject)
    monkeypatch.setattr(store,'image',pixels)
    context,pages=prepare_brief_inputs(store,'s',field,frames[-1])
    assert [r['frame'] for r in pages[0]['source_frames']]==frames[::2]
    assert context['附件数']==1 and context['图页'][0]['张数']==2
    assert context['图页'][0]['逐格'][0]['采样时间']==context['图页'][0]['逐格'][1]['采样时间']
    context,pages=prepare_brief_inputs(store,'s',field,frames[-1],max_bytes=len(read(frames[-1],'s')))
    assert [r['frame'] for r in pages[0]['source_frames']]==[frames[-1]]
    unavailable.add(frames[-1])
    assert prepare_brief_inputs(store,'s',field,frames[-1])==({},[])
