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


def test_brief_runs_alongside_the_field_and_coalesces_only_waiting_work(tmp_path):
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
            return '手朝镜头摆动。'

    config = VisionConfig()
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','session')
    writer = Brief()
    service = VisionService(store,config,Field(),brief_model=writer)
    def submit(color):
        assert service.submit('stone',image(color),time(),'browser',clock={'capture_id':'session'})
        return store.input_observation('stone')[1]
    try:
        first = submit('red')
        assert first_brief.wait(2) and slow_field.wait(2)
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
        assert newest['frame']==latest and newest['frames']==[first,middle,latest]
        assert newest['text']=='手朝镜头摆动。'
        assert store.jev_background('stone',middle)==older
        assert len(writer.calls)==2 and all(0<t<config.brief_deadline_seconds for _,_,t in writer.calls)
        assert all(all(set(page)=={'label','image'} and page['image'].startswith(b'\xff\xd8')
                       for page in pages) for _,pages,_ in writer.calls)
    finally:
        finish_field.set()
        finish_first.set()
        finish_last.set()
        service.close()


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
