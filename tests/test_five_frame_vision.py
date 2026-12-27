import base64
from io import BytesIO
import json
from threading import Event
from time import time

from PIL import Image

from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.five_frame import FiveFrameSchedule, Sample
from jshi.vision.jev_field import jev_field
from tests.test_vision import image


LEFT = (.1,.1,.4,.95)
RIGHT = (.6,.1,.9,.95)
OVERLAP = (.2,.1,.48,.95)


def sample(index, boxes=(LEFT, RIGHT), faces=('F1','F2'), *, captured=None):
    people = [{'class':'person','track':i,'box':box} for i,box in enumerate(boxes, 1)]
    matches = [{'track':i,'face':face,'score':.85,'box':box} for i,(face,box) in enumerate(zip(faces,boxes),1) if face]
    return Sample(str(index), index*.5 if captured is None else captured, (
        {'module':'local_detection','result':{'detections':people,'raw_person_count':len(people)}},
        {'module':'face','status':'completed','result':{'faces':matches}}))


def test_five_frame_cadence_does_not_change_at_a_person_crossing():
    schedule = FiveFrameSchedule()
    for i in range(4):
        assert not schedule.add('camera', sample(i))
    first = schedule.add('camera', sample(4))
    assert [s.frame for s in first] == ['0','1','2','3','4']
    assert not schedule.add('camera', sample(5, (LEFT, OVERLAP), ('F1','')))
    assert not schedule.add('camera', sample(6, (LEFT, RIGHT), ('F2','')))
    assert not schedule.add('camera', sample(7, faces=('F2','F1')))
    regular = schedule.add('camera', sample(8, faces=('F2','F1')))
    assert [s.frame for s in regular] == ['4','5','6','7','8']
    assert not schedule.add('camera', sample(9, captured=7))
    assert not schedule.add('different-camera', sample(10, captured=7.5))
    assert len(schedule.samples) == 1


def test_three_camera_clocks_keep_their_own_cadence_under_load(tmp_path, monkeypatch):
    config = VisionConfig(processing_mode='five_frame', face_detector_model='yunet', face_recognizer_model='sface')
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone', 'live')
    started, release = Event(), Event()
    class Detector:
        raw_person_count = 0
        def detect(self, data):
            started.set()
            assert release.wait(3)
            return [], False

    service = VisionService(store, config, detector=Detector(), brief_model=object())
    frames, observations = [], []
    at = time()-4
    monkeypatch.setattr(service, '_schedule_online', lambda *args, **kwargs: observations.append(args[1]))
    monkeypatch.setattr(service.brief_worker, '_deadline', lambda *args, **kwargs: None)
    monkeypatch.setattr(service, '_local_reason', lambda *args, has_person=None: 'periodic_refresh')
    raw = image()
    try:
        for i in range(31):
            assert service.submit('stone', raw, at+i/10, 'browser', clock={'capture_id':'live'})
            if i == 0:
                assert started.wait(1)
            window = service.brief_worker.five_frame_schedules['stone']
            if window.steps == 0 and len(window.samples) == 5 and window.samples[-1].frame not in frames:
                frames.append(window.samples[-1].frame)
        def stamps(ids):
            return [round(store.frame(frame,'stone')['captured']-at,2) for frame in ids]
        assert stamps(observations) == [0,.6,1.2,1.8,2.4,3]
        assert stamps(frames) == [2]
        assert stamps([row.frame for row in window.samples]) == [1,1.5,2,2.5,3]
        release.set()
        service.executor.submit(lambda: None).result(timeout=2)
        with store.db() as db:
            tracks = [row[0] for row in db.execute("select frame from evidence where module='local_detection' order by rowid")]
        assert stamps(tracks) == [0,3]  # The stalled tracker coalesces to the latest person frame.
    finally:
        release.set()
        service.close()


def test_every_stable_frame_remeasures_and_keeps_conflicting_face_evidence(tmp_path, monkeypatch):
    from jshi.vision.faces import LocalFaces

    config = VisionConfig(processing_mode='five_frame', face_detector_model='yunet', face_recognizer_model='sface')
    face_box = (.2,.2,.3,.35)
    faces = LocalFaces(tmp_path,config,extractor=lambda _: [{'box':face_box,'image':b'crop'}])
    matches = iter(('F1','F1','F2'))
    monkeypatch.setattr(faces, '_measure', lambda *a, **kw: {'face':next(matches),'score':.8,'gap':.17})
    def measure(at):
        result = faces.analyze(b'image',subject='stone', observed_at=at,track_view=('browser','a'),
                              detections=[{'class':'person','track':1,'box':LEFT}],raw_person_count=1)
        return result['faces'][0]
    assert measure(10)['face'] == 'F1'
    assert measure(10.5)['score'] == .8
    disputed = measure(11)
    assert disputed['ambiguous'] and disputed['track_disagreement']
    assert disputed['direct_comparison']['face'] == 'F2'


def test_five_frame_service_marks_latest_detection_and_older_summary(tmp_path, monkeypatch):
    import jshi.vision.service as service_module

    config = VisionConfig(processing_mode='five_frame', cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    assert config.sample_seconds == .1 and config.detector == 'yolo' and config.face_enabled
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone','camera')
    started, release = Event(), Event()
    face_started, face_release = Event(), Event()

    class Detector:
        def __init__(self, weights):
            self.raw_person_count = 1

        def detect(self, raw):
            return [{'class':'person','track':1,'box':LEFT}], False

    class Faces:
        def analyze(self, raw, subject, *, detections):
            face_started.set()
            assert face_release.wait(2)
            return {'faces':[{'box':LEFT,'face':'F1','track':1,'score':.85}]}

    class Brief:
        def describe(self, **material):
            self.material = material
            started.set()
            assert release.wait(2)
            return '人物：左侧的人抬头。'

    monkeypatch.setattr(service_module, 'YoloDetector', Detector)
    model = Brief()
    service = VisionService(store,config,modules={'face':Faces()},brief_model=model)
    published = []
    service.on_field_material = lambda *args, **kwargs: published.append(args)
    data = image()
    start = time()-2.55
    def submit(index):
        assert service.submit('stone',data,start+index*.5,'browser',clock={'capture_id':'camera'})
        return store.input_observation('stone')[1]
    try:
        # Establish the first body measurement before the synthetic burst.
        # The face result stays blocked until the entire quick look finishes.
        submit(0)
        assert face_started.wait(1)
        for index in range(1, 4):
            submit(index)
        assert service.brief_worker.future is None
        # Body tracks and the fifth-frame summary run independently. Establish
        # a measured track before checking how that track is presented.
        detection = service.future
        if detection:
            detection.result(timeout=2)
        anchor = submit(4)
        assert started.wait(1)
        pages = model.material['images']
        assert len(pages) == 5
        assert [p['facts']['距末帧秒数'] for p in pages] == [-2,-1.5,-1,-.5,0]
        assert not face_release.is_set()
        assert all(set(p['facts']) <= {'距末帧秒数','同期人物锚点'} for p in pages)
        assert any(p['facts'].get('同期人物锚点') for p in pages)
        for page in pages:
            for anchor_item in page['facts'].get('同期人物锚点',[]):
                assert anchor_item['轨迹'].startswith('T') and anchor_item['方位'] in ('左侧','中部','右侧')
                assert 'object_id' not in anchor_item
        from jshi.vision.brief_model import BriefModel
        writer = BriefModel(config)
        emitted = []
        monkeypatch.setattr(writer, '_send', lambda name, url, blocks, deadline: emitted.extend(blocks))
        writer._describe('qwen',None,model.material['context'],pages,0)
        # 5 frames are now compressed & stitched into 1 single collage image (~1× frame budget).
        image_parts = [p for p in emitted if p['type'] == 'image_url']
        assert len(image_parts) == 1
        meta_block = emitted[1]['text']
        for i, page in enumerate(pages, 1):
            assert f'图{i}（' in meta_block
            assert json.dumps(page['facts'], ensure_ascii=False, separators=(',', ':')) in meta_block
        collage_bytes = base64.b64decode(image_parts[0]['image_url']['url'].split(',', 1)[1])
        with Image.open(BytesIO(collage_bytes)) as col:
            assert col.width <= 644 and col.height > 0
        writer.close()
        full = Image.open(BytesIO(pages[-1]['image'])).size
        assert Image.open(BytesIO(pages[0]['image'])).size == tuple(n//2 for n in full)
        newer = submit(5)
        future = service.brief_worker.future
        release.set()
        future.result(timeout=2)
        assert len(published) == 1
        assert published[0][:4] == ('stone',anchor,start+2,'快看')
        material = published[0][4]
        assert material['现场人物与关系'] == '左侧的人抬头。'
        assert len(material['evidence']) == 5 and material['evidence'][-1] == anchor
        assert material['observed_since'] == start
        material,_ = jev_field(service,'stone',newer)
        assert material['背景依据']['来源'] == '千问五帧综合'
        assert material['背景依据']['范围'] == '截至较早采样'
        assert material['背景依据']['距本次最新采样秒数'] == .5
        assert store.input_observation('stone')[1] == newer
        assert store.jev_background('stone',newer)['frame'] == anchor
    finally:
        release.set()
        face_release.set()
        service.close()


def test_five_frame_compact_five_field_contract_parses_cleanly():
    from jshi.vision.look_result import look_schema, parse_look

    schema = look_schema(5)['json_schema']['schema']
    assert set(schema['properties']) == {'观察', '末图人物', '变动级别', '对匠石示意', '依据图号'}
    window = tuple(sample(i) for i in range(5))
    raw = json.dumps({
        '观察': '左侧的人走近镜头并挥手。',
        '末图人物': '可见',
        '变动级别': '紧急切换',
        '对匠石示意': '朝镜头挥手',
        '依据图号': [3, 5],
    }, ensure_ascii=False)
    text, material, contact, review = parse_look(raw, window)
    assert text == '左侧的人走近镜头并挥手。'
    assert contact == '朝镜头挥手'
    assert review is None
    assert material['urgent'] is True
    assert material['evidence'] == ('2', '4')
    assert material['look']['visibility'] == '可见'
