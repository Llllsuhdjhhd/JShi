from threading import Event
from time import monotonic, sleep, time

from jshi.vision import VisionConfig, VisionService, VisionStore
from tests.test_vision import image


def test_brief_can_use_a_dedicated_local_endpoint_with_its_own_deadline():
    import pytest
    from jshi.vision.brief_model import BriefModel

    config = VisionConfig(brief_model='fast-local', brief_endpoint='http://127.0.0.1:12345/v1')
    writer = BriefModel(config)
    assert writer.available and writer._route()[0] == 'fast-local'
    with pytest.raises(TimeoutError):
        writer.describe(context={}, images=[{'image':image(), 'label':'当前图'}], timeout=0)
    with pytest.raises(ValueError):
        VisionConfig(brief_model='fast-local', brief_endpoint='https://example.com/v1')


def test_fast_description_precedes_deep_and_coalesces_waiting_work(tmp_path):
    slow_field, finish_field = Event(), Event()
    first_brief, finish_first, last_brief, finish_last = [Event() for _ in range(4)]

    class Field:
        def describe(self, data):
            slow_field.set()
            assert finish_field.wait(4)
            return '房间里有人。'

    class Brief:
        def __init__(self):
            self.calls = []

        def describe(self, *, context, images, timeout):
            self.calls.append((context,images,timeout))
            if len(self.calls)==1:
                first_brief.set()
                assert finish_first.wait(4)
                return '桌边的人抬起手。'
            last_brief.set()
            assert finish_last.wait(4)
            return '交往：手朝镜头摆动。'

    config = VisionConfig()
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','session')
    writer = Brief()
    service = VisionService(store,config,Field(),brief_model=writer)
    contacts = []
    service.on_update = lambda observed: contacts.append(observed) if observed.get('reason') == 'brief_contact' else None
    def submit(color):
        assert service.submit('stone',image(color),time(),'browser',clock={'capture_id':'session'})
        return store.input_observation('stone')[1]
    try:
        first = submit('red')
        assert first_brief.wait(2) and not slow_field.is_set()
        assert store.jev_background('stone',first) is None
        middle, latest = submit('green'),submit('blue')
        finish_first.set()
        assert last_brief.wait(2)
        older = store.jev_background('stone',latest)
        assert older['frame']==first and older['frames']==[first]
        assert older['text']=='桌边的人抬起手。' and older['captured']<=older['completed_at']
        assert store.latest_completed('stone') is None
        future = service.brief_worker.future
        finish_last.set()
        future.result(timeout=2)
        newest = store.jev_background('stone',latest)
        assert newest['frame']==latest and newest['frames']==[latest]
        assert newest['text']=='手朝镜头摆动。'
        assert len(contacts) == 1
        assert contacts[0]['frame'] == latest and contacts[0]['field']['initiative'] == newest['text']
        assert store.contact_is_live('stone',contacts[0]['id'])
        assert store.latest_completed('stone') is None
        assert store.jev_background('stone',middle)==older
        assert slow_field.wait(3)
        assert len(writer.calls)==2 and all(0<t<config.brief_deadline_seconds for _,_,t in writer.calls)
        assert all(all(set(page)=={'label','image'} and page['image'].startswith(b'\xff\xd8')
                       for page in pages) for _,pages,_ in writer.calls)
    finally:
        finish_field.set()
        finish_first.set()
        finish_last.set()
        service.close()


def test_repeated_relations_do_not_extend_the_cooldown(monkeypatch):
    from types import SimpleNamespace
    from jshi.vision.jev_background import BriefWorker
    store = SimpleNamespace(_brief_scope=lambda subject, frame: {
        'field_stream':'camera','captured':float(frame),'start_seq':1,'revision':0},
        known_visual_names=lambda:{},save_jev_background=lambda *args, **kwargs:True)
    material = SimpleNamespace(kind='change',context={},images=[],frames=(),owners=(),since=0,history_frame=None)
    monkeypatch.setattr('jshi.vision.jev_background.prepare_brief_inputs',lambda *args:material)
    contacts = []
    brief = BriefWorker(store,VisionConfig(),SimpleNamespace(describe=lambda **kwargs:'交往：有人正向镜头外的人递东西。'),
                        on_contact=lambda subject,frame,text:contacts.append(frame))
    try:
        for second in range(0,25,2):
            brief._produce('stone',str(second),monotonic()+1)
        assert contacts == ['0','12','24']
        brief.model.describe = lambda **kwargs:'交往：旁边的人移开椅子让同伴通过。'
        brief._produce('stone','26',monotonic()+1)
        assert contacts[-1] == '26'
    finally:
        brief.close()


def test_late_capture_and_late_response_cannot_publish_a_brief(tmp_path):
    started,release = Event(),Event()
    class Late:
        def describe(self, **kwargs):
            started.set()
            release.wait(2)
            return '逾期的结果。'
    config = VisionConfig(brief_deadline_seconds=.2,cloud_enabled=False)
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','session')
    service = VisionService(store,config,brief_model=Late())
    try:
        assert service.submit('stone',image(),time()-1,'browser',clock={'capture_id':'session'})
        assert service.brief_worker.future is None
        assert service.submit('stone',image('blue'),time(),'browser',clock={'capture_id':'session'})
        assert started.wait(2)
        future = service.brief_worker.future
        sleep(config.brief_deadline_seconds)
        release.set()
        future.result(timeout=2)
        assert store.jev_background('stone',store.input_observation('stone')[1]) is None
    finally:
        release.set()
        service.close()


def test_later_scene_break_source_switch_and_new_session_invalidate_cached_scope(tmp_path):
    store = VisionStore(tmp_path/'vision',VisionConfig())
    store.set_capture('stone','one')
    start = time()-5
    def capture(i,source='camera'):
        return store.add_frame('stone',image(),start+i,source,capture_id='one')
    a,b = capture(0),capture(1)
    assert store.save_jev_background('stone',b,'含旧场依据',[a,b],start,0,monotonic()+1)
    assert store.jev_background('stone',a) is None
    assert store.jev_background('stone',b)['frame']==b
    store.publish('stone',b,'已换到楼梯间。',model='vision',change_degree='high')
    assert store.jev_background('stone',b) is None
    boundary = store.recent_field('stone')['scene_start_seq']
    assert not store.save_jev_background('stone',b,'跨场旧结果',[a,b],start,0,monotonic()+1)
    assert store.save_jev_background('stone',b,'楼梯间',[b],start+1,boundary,monotonic()+1)
    other = capture(2,'phone')
    assert store.jev_background('stone',other) is None and store.jev_background('stone',b) is None
    store.set_capture('stone','two')
    assert not store.save_jev_background('stone',b,'断开的采集',[b],start+1,boundary,monotonic()+1)


def test_names_and_place_corrections_invalidate_completed_and_inflight_briefs(tmp_path):
    import json
    from types import SimpleNamespace

    entered,release = Event(),Event()
    class Faces:
        def analyze(self, image, *, subject):
            return {'faces':[{'object_id':'owner','basis':'本地人脸匹配'}]}
    class Brief:
        def describe(self, *, context, images, timeout):
            self.context = json.dumps(context,ensure_ascii=False)
            entered.set()
            assert release.wait(3)
            return 'Lux 在窗边。'

    config = VisionConfig(face_enabled=True,cloud_enabled=False)
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','session')
    person = SimpleNamespace(object_id='owner',label='Lux',status='confirmed',source='manual')
    store.profiles = SimpleNamespace(list=lambda: [person])
    brief = Brief()
    service = VisionService(store,config,modules={'face':Faces()},brief_model=brief)
    try:
        assert service.submit('stone',image(),time(),'browser',clock={'capture_id':'session'})
        assert entered.wait(2)
        assert 'Lux' in brief.context and 'owner' not in brief.context
        future = service.brief_worker.future
        frame = store.input_observation('stone')[1]
        store.record_place('stone',frame,'书房','窗边','当前在书房','statement')
        release.set()
        future.result(timeout=2)
        assert store.jev_background('stone',frame) is None
        field = store.recent_field('stone')
        assert store.save_jev_background('stone',frame,'Lux 在书房窗边。',[frame],field['as_of'],0,monotonic()+1,
                                         revision=field['label_revision'],names=(('owner','Lux'),))
        assert store.jev_background('stone',frame)['text']=='Lux 在书房窗边。'
        person.label = '陆'
        assert store.jev_background('stone',frame) is None
        assert not store.save_jev_background('stone',frame,'旧名字',[frame],field['as_of'],0,monotonic()+1,
                                             revision=field['label_revision'],names=(('owner','Lux'),))
    finally:
        release.set()
        service.close()


def test_field_and_brief_requests_use_the_host_camera_relation(tmp_path, monkeypatch):
    import json
    from unittest.mock import patch
    import pytest
    from jshi.vision.brief_model import BriefModel
    from jshi.vision.model import VisionModel

    monkeypatch.delenv('JSHI_DEPLOYMENT_FILE', raising=False)
    (tmp_path/'deployment.toml').write_text(
        'carrier = "隔离场景终端"\ncamera_relation = "我从桌沿朝向门口观察"\n', encoding='utf8')
    config = VisionConfig()
    packets = []

    def capture(payload):
        packets.append(payload)
        return {'choices': [{'message': {'content': '{"description":"门口","change_degree":"unknown"}'}}]}

    model = VisionModel(config, capture, data_dir=tmp_path)
    model.observe(image())
    field_text = packets[0]['messages'][0]['content'][0]['text']
    with patch('jshi.vision.brief_model.HTTPConnection') as connection:
        client = connection.return_value
        client.request.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            BriefModel(config, model).describe(context={}, images=[{'image':image(), 'label':'本帧'}], timeout=1)
        brief = json.loads(client.request.call_args.kwargs['body'])
        brief_text = brief['messages'][0]['content'][0]['text']
    for text in (field_text, brief_text):
        assert '隔离场景终端' in text and '我从桌沿朝向门口观察' in text
        assert '不能操作实物' in text


def test_repeated_frames_keep_last_observation_at_its_original_time(tmp_path):
    from jshi.vision.brief_sheet import SAME_VIEW
    from jshi.vision.jev_field import jev_field
    from types import SimpleNamespace
    cfg = VisionConfig(field_image_limit=2)
    store = VisionStore(tmp_path/'vision',cfg)
    store.set_capture('s','run')
    at = time()-5
    frames = [store.add_frame('s',image(),at+i,'browser',capture_id='run') for i in range(5)]
    store.save_jev_background('s',frames[0],'窗边有两个人。',[frames[0]],at,0,monotonic()+1,kind='initial')
    for i in range(1,len(frames)):
        assert store.save_jev_background('s',frames[i],SAME_VIEW,frames[i-1:i+1],at+i-1,0,
                                         monotonic()+1,kind='same')
    latest = store.jev_background('s',frames[-1])
    assert latest['prior'] == {'captured':at,'text':'窗边有两个人。'}
    material, parts = jev_field(SimpleNamespace(store=store,config=cfg),'s',frames[-1])
    assert not parts and material['此前的视觉观察']['描述'] == '窗边有两个人。'
    assert material['背景依据']['来源'] == '相同采样图核对'


def test_capture_deadline_uses_configured_budget_independently_of_sample_cadence(tmp_path):
    class Brief:
        def describe(self, **kwargs):
            raise AssertionError('an expired capture reached the model')
    config = VisionConfig(sample_seconds=2, brief_deadline_seconds=3, cloud_enabled=False)
    store = VisionStore(tmp_path/'vision',config)
    service = VisionService(store,config,brief_model=Brief())
    try:
        assert service.brief_worker._deadline(time()-1.6) is not None
        assert service.submit('s',image(),time()-3.1)
        assert service.brief_worker.future is None
        assert store.jev_background('s',store.input_observation('s')[1]) is None
    finally:
        service.close()


def test_observation_request_binds_each_time_and_image_to_its_own_view():
    import json
    from unittest.mock import patch
    import pytest
    from jshi.vision.brief_model import BriefModel, FIELD_COMPARISON, OBSERVATION

    writer = BriefModel(VisionConfig())
    current = {'label':'当前图', 'image':image('red')}
    history = {'label':'旧场拼图', 'image':image('blue')}
    previous = {'旧场截止':'昨天 16:20', '旧场文字（以旧场截止为准）':'旧场里的窗台'}
    def packet(context, images):
        with patch('jshi.vision.brief_model.HTTPConnection') as connection:
            client = connection.return_value
            client.request.side_effect = TimeoutError
            with pytest.raises(TimeoutError):
                writer.describe(context={'当前采样':'今天 08:10', **context},images=images,timeout=1)
            payload = json.loads(client.request.call_args.kwargs['body'])
            return [p.get('text','<图>') for p in payload['messages'][0]['content']]
    single = packet({}, [current])
    assert OBSERVATION in single[0] and FIELD_COMPARISON not in single[0]
    assert single[-2:]==['当前图','<图>']
    only_old_text = packet(previous, [current])
    assert FIELD_COMPARISON in only_old_text[0] and only_old_text[-2].startswith('仅有旧场文字')
    with_sheet = packet(previous,[current, history])
    for compared in (only_old_text, with_sheet):
        assert FIELD_COMPARISON in compared[0] and OBSERVATION not in compared[0]
        assert compared[-1].startswith('回看第一张当前图')
    assert '今天 08:10' in with_sheet[1] and '旧场里的窗台' not in with_sheet[1]
    assert with_sheet[2:4]==['当前图','<图>'] and '昨天 16:20' in with_sheet[4]
    assert with_sheet[-3:-1]==['旧场拼图','<图>']


def test_brief_contact_can_finish_during_a_continuous_encounter(tmp_path):
    conf = VisionConfig()
    store = VisionStore(tmp_path/'vision',conf)
    store.set_capture('stone','phone')
    def frame(at,color,face):
        ref = store.add_frame('stone',image(color),at,'camera',capture_id='phone')
        store.add_evidence('stone',ref,[{'frame':ref,'observed_at':at,'module':'face','status':'completed',
                                         'result':{'faces':[{'face':face}]}}])
        return ref
    now = time()
    first = frame(now-4,'red','F1')
    contact = store.publish('stone',first,'举掌朝向镜头。',reason='brief_contact',model='local',make_current=False,
                            field={'contact':'举掌朝向镜头。','initiative':'举掌朝向镜头。'})
    frame(now-2,'blue','F1')
    assert store.contact_is_live('stone',contact['id'],reviewed_frame=first)
    frame(now,'green','F2')
    assert not store.contact_is_live('stone',contact['id'],reviewed_frame=first)
