from dataclasses import replace
from time import time
import pytest

from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.model import VisionModel
from tests.test_vision import image


def test_live_face_samples_join_the_field_only_after_local_evidence_is_ready(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    config = VisionConfig(face_enabled=True, field_pending_limit=3)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone','camera-run')
    first_read, finish_read, second_face, finish_face = [Event() for _ in range(4)]
    stamp = time() - 185
    class Detector:
        def detect(self, image):
            return [{'class':'person','confidence':.9,'box':[.2,.2,.5,.8]}], True
    class Faces:
        def analyze(self, image, *, subject, observed_at):
            if observed_at == stamp+175:
                second_face.set()
                assert finish_face.wait(5)
            return {'faces':[{'object_id':'lux','basis':'本地人脸匹配'}]}
    class Reader:
        def describe(self, image):
            if not first_read.is_set():
                first_read.set()
                assert finish_read.wait(5)
            return '桌旁的人举手。'
    vision = VisionService(store,config,Reader(),Detector(),{'face':Faces()})
    def send(color, offset):
        return vision.submit('stone',image(color),stamp+offset,'browser',clock={'capture_id':'camera-run'})
    try:
        assert send('red',0) and first_read.wait(2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            accepted = pool.submit(send,'green',175)
            try:
                assert second_face.wait(2)
                # Even the very first reader of this sample must see the local face attempt.
                assert store.recent_field('stone')['as_of'] == stamp
            finally:
                finish_face.set()
            assert accepted.result(timeout=2)
        assert send('blue',179)
        blue = store.recent_field('stone')['pending'][-1]
        assert (blue['captured'], blue['status']) == (stamp+179, 'queued')
        assert send('white',181)
        field = store.recent_field('stone',label={'lux':'Lux'}.get)
        assert field['formed_through'] is None and field['pending_total'] == 4
        assert [r['captured']-stamp for r in field['pending']] == [0,179,181]
        # Full-frame colour changes are independent observations. The first
        # reader is still held, so white must not evict the queued blue frame.
        assert [r['status'] for r in field['pending']] == ['observing','queued','queued']
        assert all(r['source']=='browser' and r['people'][0]['label']=='Lux' for r in field['pending'])
        assert all('person×1' in r['local_cues'] for r in field['pending'])
        assert '与本路采样基准相比' not in field['pending'][0]['local_cues']
        assert '与本路采样基准相比' in field['pending'][-1]['local_cues']
        context = store.recent_field('stone',include_anchor=False,label={'lux':'Lux'}.get)['anchor_context']
        assert context['people'] == field['pending'][-1]['people']
        assert context['local_cues'] == field['pending'][-1]['local_cues']
        assert not send('black',180)
        assert store.recent_field('stone')['as_of'] == stamp+181
    finally:
        finish_face.set()
        finish_read.set()
        vision.close()
    with store.db() as c:
        assert not list(c.execute('select * from inflight'))


def test_sample_suffix_advances_with_independent_observation_and_resets_on_source_change(tmp_path):
    store = VisionStore(tmp_path/'vision',VisionConfig(field_pending_limit=3))
    store.set_capture('stone','run')
    t = time()-200
    def capture(offset,source='browser'):
        return store.add_frame('stone',image(),t+offset,source,capture_id='run')
    initial, waiting, observed, last = [capture(s) for s in (0,1,2,190)]
    store.publish('stone',initial,'人物进入房间',model='vision')
    before = store.recent_field('stone')
    assert before['formed_through'] == {'frame':initial,'captured':t,'description':'人物进入房间'}
    assert [r['frame'] for r in before['pending']] == [waiting,observed,last]
    store.publish('stone',observed,'人物坐下',model='vision')
    after = store.recent_field('stone')
    assert after['formed_through'] == {'frame':observed,'captured':t+2,'description':'人物坐下'}
    assert [r['frame'] for r in after['pending']] == [last]
    assert not any(r['frame']==waiting for r in after['frames'])
    moved = capture(191,'phone')
    assert store.recent_field('stone')['formed_through'] is None
    assert [r['frame'] for r in store.recent_field('stone')['pending']] == [moved]


def test_skipped_local_work_keeps_the_capture_without_claiming_a_description(tmp_path):
    from threading import Event
    entered, resume = Event(), Event()
    class SlowDetector:
        def detect(self, data):
            entered.set()
            assert resume.wait(4)
            return [], False
    config = VisionConfig(field_pending_limit=3,cloud_enabled=False)
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','run')
    service = VisionService(store,config,detector=SlowDetector())
    start = time()-20
    try:
        def submit(i,color):
            assert service.submit('stone',image(color),start+i,'browser',clock={'capture_id':'run'})
        submit(0,'red')
        assert entered.wait(2)
        submit(2,'blue')
        submit(4,'green')
        scene = store.recent_field('stone')
        assert [r['captured'] for r in scene['pending']] == [start,start+2,start+4]
        assert all(r['status']=='sampled' and not r['local_cues'] for r in scene['pending'])
        resume.set()
        service.executor.submit(lambda: None).result(timeout=3)
        scene = store.recent_field('stone')
        assert scene['formed_through'] is None
        assert scene['pending'][0]['local_cues'] and scene['pending'][-1]['local_cues']
        assert not scene['pending'][1]['local_cues']
    finally:
        resume.set()
        service.close()


def test_small_color_change_does_not_become_a_claim_that_the_picture_is_unchanged(tmp_path):
    from io import BytesIO
    from PIL import Image, ImageDraw

    config = VisionConfig(cloud_enabled=False,field_pending_limit=3)
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','run')
    service = VisionService(store,config)
    start = time()-10
    try:
        for i,(background,patch) in enumerate([('black','red'),('black','blue'),('white','green')]):
            frame = Image.new('RGB',(160,120),background)
            ImageDraw.Draw(frame).rectangle((10,10,20,20),fill=patch)
            payload = BytesIO()
            frame.save(payload,'PNG')
            assert service.submit('stone',payload.getvalue(),start+i,'browser',clock={'capture_id':'run'})
            service.executor.submit(lambda: None).result(timeout=2)
        cues = [row['local_cues'] for row in store.recent_field('stone')['pending']]
        assert '阈值' not in cues[0]
        assert '整幅缩略灰度图的平均差未超过阈值' in cues[1]
        assert '整幅缩略灰度图的平均差超过阈值' in cues[2]
        assert all('物体、颜色和局部动作仍需看图确认' in cue for cue in cues[1:])
    finally:
        service.close()


def test_bounded_field_separates_new_samples_and_keeps_time_and_capture(tmp_path):
    store = VisionStore(tmp_path/'vision', VisionConfig(field_image_limit=1, field_text_chars=320, field_pending_limit=1))
    store.set_capture('stone', 'capture')
    start = time() - 15
    def frame(offset, description=None, source='phone'):
        key = store.add_frame('stone', image(), start+offset, source, capture_id='capture')
        if description:
            store.publish('stone', key, description, model='model')
        return key
    first = frame(0, '书房里只有一把椅子。')
    second = frame(4, '女孩和父亲并排坐下。')
    third = frame(6)
    fourth = frame(8)
    scene = store.recent_field('stone')
    assert [r['frame'] for r in scene['frames']] == [second]
    assert [r['frame'] for r in scene['pending']] == [fourth]
    assert 'description' not in scene['pending'][0]
    assert 0 < len(scene['description']) <= 320
    assert scene['description'].index('椅子') < scene['description'].index('坐下')
    assert store.recent_field('stone',anchor_frame=third)['pending'][0]['frame'] == third
    assert store.recent_field('stone',anchor_frame=first,include_anchor=False)['frames'] == []
    frame(9, '另一视角', source='desktop')
    again = frame(12)
    assert store.recent_field('stone')['frames'] == []
    assert [r['frame'] for r in store.recent_field('stone')['pending']] == [again]


def test_slow_observer_starts_with_the_latest_image_without_a_recording(tmp_path):
    from tests.test_slow_views import model_reply
    from base64 import b64decode

    config = replace(VisionConfig(), face_enabled=False)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone', 'session')
    requests = []
    def transport(payload):
        requests.append(payload)
        return model_reply(payload, 眼前环境='桌面清晰', 眼前人物='右侧的人手掌转动', 末图人物可见='可见')
    service = VisionService(store, config, VisionModel(config, transport))
    try:
        at = time()-6
        first, prior, now = [store.add_frame('stone', image(col), at+i, 'phone', capture_id='session')
                             for i,col in enumerate(['red','green','blue'])]
        store.publish('stone', first, '人抬起手臂', model='test')
        scene = service._observe_and_publish('stone', now, [], ('stone','phone'), 'scene_change')
        parts = requests[0]['messages'][0]['content']
        pixels = [b64decode(p['image_url']['url'].split(',')[1]) for p in parts if p['type']=='image_url']
        assert pixels == [store.image(now,'stone')]
        assert '图1（最新）' in parts[-2]['text']
        assert not scene['field']['previous_frame']
        assert scene['field']['contact'] == ''
        assert 'retire_image' not in requests[0]['response_format']['json_schema']['schema']['properties']
    finally:
        service.close()


def test_new_frame_labels_are_attached_before_the_first_description(tmp_path):
    store = VisionStore(tmp_path/'vision', VisionConfig(face_enabled=True))
    store.set_capture('stone','phone')
    at = time()-1
    first = store.add_frame('stone',image(),at,'camera',capture_id='phone')
    store.add_evidence('stone',first,[{'module':'face','status':'completed','frame':first,'observed_at':at,
        'result':{'faces':[{'object_id':'long-owner-key','basis':'本帧匹配'}]}}])
    store.record_place('stone',first,'书房','位置','当前在书房','statement')
    scene = store.recent_field('stone', label={'long-owner-key':'lux'}.get)
    assert not scene['description'] and not scene['frames']
    new = scene['pending'][0]
    assert new['people'][0]['label']=='lux' and new['place']=={'name':'书房','status':'reported'}
    assert 'description' not in new
    store.publish('stone',first,'两个人在书桌旁',model='test')
    scene = store.recent_field('stone', label={'long-owner-key':'lux'}.get)
    assert 'lux' in scene['description'] and '书房' in scene['description']
    assert 'long-owner-key' not in scene['description']


def test_scene_account_does_not_outlive_its_sources_or_feed_itself(tmp_path):
    store = VisionStore(tmp_path/'vision', VisionConfig(recent_scene_seconds=10, field_text_chars=160))
    store.set_capture('stone','c')
    t = time()-14
    def sample(second, color):
        return store.add_frame('stone',image(color),t+second,'cam',capture_id='c')
    first = sample(0, 'red')
    store.publish('stone',first,'一人站在桌左侧。',model='test')
    second = sample(4, 'blue')
    current = store.publish('stone',second,'桌上多了一个瓶子。',model='test',field={
        'scene_account':'两次观察中人物都在桌左侧。', 'scene_since': t,
        'observer_motion':'基本稳定', 'observer_basis':'窗框与桌沿位置一致。'})
    rendered = store.render(current)
    assert '截至本帧约4.0秒内的场：两次观察中人物都在桌左侧。' in rendered
    assert '观察点相对环境：基本稳定。窗框与桌沿位置一致。' in rendered
    scene = store.recent_field('stone')
    assert '两次观察' in scene['description'] and '基本稳定' in scene['description']
    assert len(scene['description']) <= 160 and scene['frames'][-1]['observer_motion'] == '基本稳定'
    sample(8,'yellow')
    assert '两次观察' not in store.recent_field('stone',include_anchor=False)['description']
    sample(12,'black')
    scene = store.recent_field('stone')
    assert '12至8秒前的场景' in scene['description'] and '两次观察' in scene['description']
    assert scene['frames'][0]['observer_motion'] == '无法判断'
    last = sample(13,'white')
    store.publish('stone',last,'新地点',model='test',change_degree='high')
    assert [r['frame'] for r in store.recent_field('stone')['frames']] == [last]


@pytest.mark.parametrize('local', [True, False], ids=['local-images', 'cloud-images'])
def test_uncertain_scene_rechecks_selected_images_after_cleanup(tmp_path, local):
    from base64 import b64decode
    from tests.test_slow_views import model_reply

    config = VisionConfig(retention_seconds=1, field_image_limit=1)
    if not local:
        config = replace(config, model='cloud-test', endpoint='https://example.invalid/v1')
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone', 'capture')
    at = time()-600
    requests = []
    def transport(payload):
        requests.append(payload['messages'][0]['content'])
        words = ['旧场全景，有一排红色座椅。', '雾中只看见一条线。', '镜头穿过出口门槛来到街上。']
        args = {'眼前环境': words[len(requests)-1]}
        if len(requests) == 3:
            args.update(现场衔接='疑似换场', 跨门抵达='穿过出口门槛')
        return model_reply(payload, **args)

    service = VisionService(store,config,VisionModel(config,transport))
    # The fixture exercises the slow observer. Fixed-room review runs on its own model route.
    if service.room_review:
        service.room_review.close()
        service.room_review = None
    try:
        def observe(offset, colour):
            frame = store.add_frame('stone',image(colour),at+offset,'cam',capture_id='capture')
            return service._observe_and_publish('stone',frame,[],('stone','cam'),'periodic_refresh')
        baseline = observe(0,'red')
        pixels = store.image(baseline['frame'],'stone')
        obscured = observe(1,'blue')
        assert obscured['field']['comparison_anchor'] == baseline['frame']
        store.cleanup()
        store = service.store = VisionStore(store.root,config)
        street = observe(4,'white')
        assert street['field']['previous_frame'] == baseline['frame']
        assert street['field']['place_relation'] == 'changed' and street['change_degree'] == 'high'
        assert len(requests)==3
        for n,parts in enumerate(requests,1):
            images = [b64decode(p['image_url']['url'].split(',')[1]) for p in parts if p['type']=='image_url']
            assert len(images) == (1 if n == 1 else 2)
        all_last = '\n'.join(p['text'] for p in requests[-1] if p.get('type') == 'text')
        # The two historical images stay addressable even after cleanup.
        # Their previous interpretations must not bias the new comparison.
        assert '图1 ' in all_last and '图2 ' in all_last
        assert '一排红色座椅' not in all_last and '雾中' not in all_last
        assert 'comparison_anchor' not in street['field']
    finally:
        service.close()


def test_recent_field_switches_stream_without_reintroducing_old_frames(tmp_path):
    store = VisionStore(tmp_path/'vision', VisionConfig())
    store.set_capture('stone','capture')
    at = time()-200
    def sample(n,source):
        return store.add_frame('stone',image(),at+n,source,capture_id='capture')
    original = sample(0,'cam')
    store.publish('stone',original,'早先的全景。',model='test')
    sample(110,'other')
    back = sample(180,'cam')
    assert not store.recent_field('stone')['frames']
    assert store.publish('stone',original,'先前摄像头的迟到结果。',model='test') is None
    store.publish('stone',back,'重新回到镜头后的近景。',model='test')
    assert [r['frame'] for r in store.recent_field('stone')['frames']] == [back]


def test_field_capacity_bounds_pinned_evidence_and_releases_it_when_capture_ends(tmp_path):
    import pytest
    store = VisionStore(tmp_path/'vision', VisionConfig(field_image_limit=99, retention_seconds=2))
    store.set_capture('stone','capture')
    at = time()-200
    def sample(second, description, detections=()):
        frame = store.add_frame('stone',image(),at+second,'cam',capture_id='capture')
        store.publish('stone',frame,description,detections,model='test')
        return frame
    wide = sample(0,'书房全景，门在桌子的左侧。',[
        {'class':'door','box':[0,0,.2,1]}, {'class':'desk','box':[.5,.5,1,1]}])
    for n in range(13):
        sample(170+n,'桌上物品的编号为 '+str(n))
    latest = sample(199,'桌上物品的编号为 12')
    store.cleanup()
    views = store.recent_field('stone')['frames']
    assert len(views)==12 and views[0]['frame']==wide and views[-1]['frame']==latest
    assert {r['retention_rank'] for r in views}==set(range(1,13))
    store.set_capture('stone','')
    store.cleanup()
    with pytest.raises(KeyError):
        store.image(wide,'stone')
