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


def test_local_observation_uses_newest_prior_pixels_and_only_completed_text(tmp_path):
    import json
    config = replace(VisionConfig(), face_enabled=False, field_text_chars=180)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone','session')
    requests = []
    def transport(payload):
        requests.append(payload)
        return {'choices':[{'message':{'content':json.dumps({'description':'手掌转动', 'scene_relation':'same', 'change_degree':'low',
            'change_reason':'手的位置改变', 'contact':'右侧的人朝镜头挥动手掌。', 'contact_cue':'朝镜头挥手',
            'next_check':'', 'possible_next':'旧测试供应端的推测'})}}]}
    model = VisionModel(config, transport)
    service = VisionService(store, config, model)
    try:
        at=time()-6
        first, prior, now = [store.add_frame('stone',image(col),at+i,'phone',capture_id='session')
                             for i,col in enumerate(['red','green','blue'])]
        store.publish('stone', first, '人抬起手臂', model='test')
        scene = service._observe_and_publish('stone',now,[],('stone','phone'),'scene_change')
        parts = requests[0]['messages'][0]['content']
        from base64 import b64decode
        pixels = [b64decode(p['image_url']['url'].split(',')[1]) for p in parts if p['type']=='image_url']
        assert len(pixels)==3 and pixels[-2:]==[store.image(prior,'stone'),store.image(now,'stone')]
        assert '旧场拼图1' in parts[1]['text']
        from jshi.vision.contact_sheet import sample_time
        title, legend = parts[-4]['text'].split('\n', 1)
        assert title == '对照图A：本次变化判断的起点。'
        assert json.loads(legend) == {'采样时间': sample_time(at+1), '来源':'手机镜头', '本帧背景':'尚无本帧独立描述',
                                      '距当前图秒数':1}
        assert parts[-2]['text'] == '当前图B：只描述这张图；对照A判断本次变化。'
        assert sample_time(at+2) in parts[0]['text']
        assert '旧场拼图是已记录的现场' in parts[0]['text'] and '尚未写进旧场的采样' in parts[0]['text']
        assert '人抬起手臂' in parts[0]['text'] and '历史图在当前图前1秒' in parts[0]['text']
        assert scene['field']['previous_frame'] == prior
        assert scene['field']['contact'] == '右侧的人朝镜头挥动手掌。'
        assert scene['field']['initiative'] == scene['field']['contact']
        assert 'possible_next' not in scene['field']
        schema = requests[0]['response_format']['json_schema']['schema']['properties']
        assert 'enum' not in schema['contact'] and 'contact_cue' not in schema
        assert 'possible_next' not in schema and 'next_check' in schema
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


def test_model_selects_field_evidence_across_time_and_cleanup(tmp_path):
    import json
    import pytest
    config = VisionConfig(retention_seconds=10)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone','camera')
    at = time()-183
    def sample(second,color,source='cam'):
        return store.add_frame('stone',image(color),at+second,source,capture_id='camera')
    wide = sample(0,'red')
    store.publish('stone',wide,'门在桌子后面，两个人站在两边。',model='test')
    detail = sample(169,'blue')
    store.publish('stone',detail,'桌上的杯子。',model='test')
    selected, relation, degree = [1], 'new', 'unknown'
    def transport(payload):
        return {'choices':[{'message':{'content':json.dumps({'description':'桌上杯口的近景。',
            'scene_relation':relation,'change_degree':degree,'change_reason':'两图关系待核对',
            'keep_scene_views':selected})}}]}
    service = VisionService(store,config,VisionModel(config,transport))
    try:
        latest = sample(180,'yellow')
        snap = service._observe_and_publish('stone',latest,[],('stone','cam'),'scene_change')
        assert snap['change_degree']=='unknown' and '矛盾' in snap['change_reason']
        assert snap['field']['scene_relation'] == 'uncertain'
        store.cleanup()
        store = VisionStore(store.root,config)
        service.store = store
        field = store.recent_field('stone')
        assert wide in [r['frame'] for r in field['frames']]
        assert '180秒前（较早依据）' in field['description'] and store.image(wide,'stone')
        # A malformed keep list in a claimed scene break cannot erase the evidence.
        selected = [True]
        uncertain = sample(181,'pink')
        snap = service._observe_and_publish('stone',uncertain,[],('stone','cam'),'scene_change')
        assert snap['change_degree']=='unknown' and '无法核对' in snap['change_reason']
        assert wide in [r['frame'] for r in store.recent_field('stone')['frames']]
        # The same old frame is discarded by this later completed decision only.
        selected, relation, degree = [], 'same', 'none'
        current = sample(182,'green')
        service._observe_and_publish('stone',current,[],('stone','cam'),'periodic_refresh')
        assert wide not in [r['frame'] for r in store.recent_field('stone')['frames']]
        assert wide in [r['frame'] for r in store.recent_field('stone',anchor_frame=latest)['frames']]
        store.cleanup()
        with pytest.raises(KeyError):
            store.image(wide,'stone')
    finally:
        service.close()


@pytest.mark.parametrize('local', [True, False], ids=['local-pixels', 'cloud-history'])
def test_uncertain_scene_rechecks_established_field_across_cleanup(tmp_path, local):
    import json
    from base64 import b64decode

    config = VisionConfig(retention_seconds=1, field_image_limit=1)
    if not local:
        config = replace(config, model='cloud-test', endpoint='https://example.invalid/v1')
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone', 'capture')
    at = time() - 600
    def sample(offset, color):
        return store.add_frame('stone', image(color), at+offset, 'cam', capture_id='capture')

    baseline = sample(0, 'red')
    baseline_pixels = store.image(baseline, 'stone')
    store.publish('stone', baseline, '旧场全景，有一排红色座椅。', model='test')
    requests = []
    relation = 'uncertain'
    def transport(payload):
        parts = payload['messages'][0]['content']
        from jshi.vision.fixed_room import ROOM_REVIEW_TASK
        if parts[0]['text'].startswith(ROOM_REVIEW_TASK):
            count = sum(part.get('text','').startswith('当前图') for part in parts[1:])
            row = {'所在':'未知','看到':'街景','关系':'待确认','依据':['没有已登记房间可供对照']}
            return {'choices':[{'message':{'content':json.dumps({'逐图':[row]*count}, ensure_ascii=False)}}]}
        requests.append(parts)
        response = {'description':'雾中只看得到一条线。', 'scene_relation':relation,
                    'change_degree':'unknown', 'change_reason':'前后环境暂时无法辨清。',
                    'scene_account':'未经证实的连续经过。'}
        if relation == 'new':
            response.update(description='镜头穿过出口门槛来到街上，公交车停在街边。', change_reason='镜头越过看台出口到达街道。',
                            place_relation='changed', arrival_kind='穿过空间边界', arrival_detail='穿过出口门槛',
                            observer_motion='平移', observer_basis='原在前方的门槛已经位于镜头后方。')
        return {'choices':[{'message':{'content':json.dumps(response, ensure_ascii=False)}}]}

    service = VisionService(store, config, VisionModel(config, transport))
    try:
        obscured = sample(1, 'blue')
        result = service._observe_and_publish('stone', obscured, [], ('stone','cam'), 'scene_change')
        assert result['field']['comparison_anchor'] == baseline
        assert result['description'] == '雾中只看得到一条线。'
        assert 'scene_account' not in result['field']
        scene = store.recent_field('stone')
        assert scene['scene_start_seq'] == 0 and '与原场关系待核对' in scene['description']
        from jshi.vision.contact_sheet import frame_context
        assert frame_context(scene['frames'][-1])['与原场的关系'] == '待核对'
        store.cleanup()
        assert store.image(baseline, 'stone') == baseline_pixels
        # Reload the store and add a newer, uninterpreted sample before the normal observations.
        store = VisionStore(store.root, config)
        service.store = store
        sample(2, 'green')
        unresolved = sample(3, 'yellow')
        result = service._observe_and_publish('stone', unresolved, [], ('stone','cam'), 'periodic_refresh')
        assert result['field']['comparison_anchor'] == baseline
        assert result['field']['previous_frame'] == baseline
        store.cleanup()
        relation = 'new'
        street = sample(4, 'white')
        result = service._observe_and_publish('stone', street, [], ('stone','cam'), 'periodic_refresh')
        assert result['field']['scene_relation'] == 'new' and result['field']['change_degree'] == 'unknown'
        assert result['change_degree'] == 'high' and 'comparison_anchor' not in result['field']
        latest_history = store.field_history('stone', limit=1)[0]
        assert latest_history['change_degree'] == 'high' and latest_history['within_scene_change'] == 'unknown'
        for parts in requests[1:]:
            assert '一排红色座椅' in parts[0]['text'] and '雾中只看得到一条线' not in parts[0]['text']
            images = [b64decode(x['image_url']['url'].split(',')[1]) for x in parts if x['type'] == 'image_url']
            if local:
                assert len(images) == 2 and images[0] == baseline_pixels
            else:
                assert len(images) == 1
        scene = store.recent_field('stone')
        assert scene['scene_start_seq'] > 0 and [r['frame'] for r in scene['frames']] == [street]
        store.cleanup()
        with pytest.raises(KeyError):
            store.image(baseline, 'stone')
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
