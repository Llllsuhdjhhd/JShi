import json
from io import BytesIO
from threading import Event
from time import time

from PIL import Image, ImageDraw, ImageFilter

from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.organizer import FieldOrganizer
from jshi.situation.questions import QuestionLedger
from jshi.situation.store import SituationStore
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.fixed_room import FixedRoomReview, assess_review
from jshi.vision.model import VisionModel


def picture(color):
    data = BytesIO()
    Image.new('RGB', (96, 96), color).save(data, 'JPEG')
    return data.getvalue()


def test_people_pipeline_with_late_frame_and_crossing(tmp_path):
    config = VisionConfig(processing_mode='five_frame', cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('stone','camera')
    blocked, release = Event(), Event()
    start = time() - 6
    left = [.1,.1,.4,.9]
    right = [.6,.1,.9,.9]
    crossing = [.2,.1,.5,.9]

    class Tracker:
        raw_person_count = 2

        def detect(self, image):
            second = crossing if self.index == 3 else right
            return [{'class':'person','track':1,'box':left}, {'class':'person','track':2,'box':second}], False

    class FaceMatcher:
        def analyze(self, image, *, subject, observed_at, compare_only):
            assert compare_only
            index = round((observed_at-start)*2)
            if index == 1:
                return {'faces':[]}
            if index == 2:
                blocked.set()
                assert release.wait(3)
            owner = 'a' if index <= 2 else 'b'
            return {'faces':[{'track':1,'box':left, 'face':owner, 'object_id':owner, 'score':.8}]}

    tracker = Tracker()
    service = VisionService(store,config,detector=tracker,modules={'face':FaceMatcher()})

    def submit(i, wait=True):
        tracker.index = i
        at = start + i*.5
        assert service.submit('stone', picture((i*20,4,200)), at, 'browser', clock={'capture_id':'camera'})
        service.executor.submit(lambda: None).result(timeout=2)
        if wait:
            service.people.executor.submit(lambda: None).result(timeout=2)
        return service.people.snapshot('stone','browser','camera',at)['result'][0]

    try:
        assert submit(0)['object_id'] == 'a'
        assert submit(1)['object_id'] == 'a'  # The face is not visible from behind.
        assert submit(2, False)['object_id'] == 'a'
        assert blocked.wait(2)
        assert submit(3, False)['identity_status'] == 'conflict'
        assert submit(4, False)['identity_status'] == 'conflict'
        release.set()
        service.people.executor.submit(lambda: None).result(timeout=2)
        assert service.people.snapshot('stone','browser','camera',start+2)['result'][0]['object_id'] == ''
        assert submit(5)['object_id'] == 'b'
        assert not (tmp_path/'face_references.sqlite3').exists()
    finally:
        release.set()
        service.close()


def _person_camera(tmp_path, measure):
    from types import SimpleNamespace
    from jshi.vision.people import PeopleWorker

    config = VisionConfig(processing_mode='five_frame', cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'camera')
    start = time() - 10
    frames = {}

    def analyze(image, *, subject, observed_at, compare_only):
        return {'faces': measure(round((observed_at - start) * 2), compare_only)}

    worker = PeopleWorker(store, SimpleNamespace(analyze=analyze), collect_unknown=lambda: True)

    def submit(i, tracks=(1,), *, wait=True):
        at = start + i * .5
        image = picture((i * 20, 10, 80))
        frames[i] = store.add_frame('stone', image, at, 'browser', capture_id='camera')
        item = SimpleNamespace(subject='stone', source='browser', clock={'capture_id':'camera'},
                               captured=at, image=image, frame=frames[i])
        boxes = {1: [.1, .1, .4, .9], 2: [.6, .1, .9, .9]}
        worker.tracked(item, [{'class':'person', 'track':t, 'box':boxes[t]} for t in tracks], len(tracks))
        if wait:
            worker.executor.submit(lambda: None).result(timeout=3)
            assert not store.errors('stone')
        return worker.snapshot('stone', 'browser', 'camera', at)['result']

    return worker, submit, frames


def test_face_occlusion_keeps_identity_but_reused_body_number_requires_new_face(tmp_path):
    def measure(i, compare_only):
        if i == 1:
            return [{'track':1, 'face':'', 'object_id':'', 'reason':'low_detail'}]
        if i in (2, 4):
            return []
        owner = 'a' if i == 0 else 'b'
        return [{'track':1, 'face':owner, 'object_id':owner}]

    worker, submit, frames = _person_camera(tmp_path, measure)
    try:
        original, = submit(0)
        for i in (1, 2):
            same, = submit(i)
            assert same['object_id'] == 'a' and same['identity_at'] == original['identity_at']
            assert same['identity_evidence'] == [frames[0]]
        absent, = submit(3, ())
        assert absent['presence'] == 'not_seen'
        new, = submit(4)
        assert new['first_frame'] == frames[4] and new['identity_status'] == 'unknown'
        assert not new['object_id'] and not new['identity_evidence'] and new['identity_at'] is None
        worker.review('stone', 'browser', 'camera', original['segment_start'], same['last_seen'], same['box'])
        assert worker.snapshot('stone', 'browser', 'camera', new['last_seen'])['result'] == [new]
        confirmed, = submit(5)
        assert confirmed['object_id'] == 'b' and confirmed['identity_evidence'] == [frames[5]]
    finally:
        worker.close()


def test_old_face_cannot_relabel_or_signal_a_new_segment(tmp_path):
    blocked, release = Event(), Event()
    callbacks, updates = [], []

    def measure(i, compare_only):
        if i == 0:
            blocked.set()
            assert release.wait(3)
            return [{'track':1, 'face':'a', 'object_id':'a'}]
        return []

    worker, submit, frames = _person_camera(tmp_path, measure)
    worker.on_face_evidence = lambda subject, frame: callbacks.append(frame)
    worker.on_update = lambda item, snapshot, stage: updates.append(snapshot.get('face_frame'))
    try:
        submit(0, wait=False)
        assert blocked.wait(2)
        submit(1, (), wait=False)
        submit(2, wait=False)
        release.set()
        worker.executor.submit(lambda: None).result(timeout=3)
        assert not worker.store.errors('stone')
        assert callbacks == [frames[2]] and frames[0] not in updates
        assert worker.store.evidence(frames[0], 'stone')[0]['result']['faces'][0]['ambiguous']
        current, = submit(3)
        assert current['identity_status'] == 'unknown' and not current['identity_evidence']
    finally:
        release.set()
        worker.close()


def test_late_face_on_continuous_track_still_counts_when_other_number_was_reused(tmp_path):
    blocked, release = Event(), Event()

    def measure(i, compare_only):
        if i == 0:
            blocked.set()
            assert release.wait(3)
            return [{'track':1, 'face':'a', 'object_id':'a'}, {'track':2, 'face':'b', 'object_id':'b'}]
        return []

    worker, submit, frames = _person_camera(tmp_path, measure)
    try:
        submit(0, (1, 2), wait=False)
        assert blocked.wait(2)
        submit(1, (2,), wait=False)
        submit(2, (1, 2), wait=False)
        release.set()
        worker.executor.submit(lambda: None).result(timeout=3)
        returned, continuous = submit(3, (1, 2))
        assert returned['identity_status'] == 'unknown' and not returned['identity_evidence']
        assert continuous['object_id'] == 'b' and continuous['identity_evidence'] == [frames[0]]
    finally:
        release.set()
        worker.close()


def test_unknown_face_enrollment_needs_two_samples_from_one_segment(tmp_path):
    blocked, release = Event(), Event()
    enrollments = []

    def measure(i, compare_only):
        if i == 1:
            blocked.set()
            assert release.wait(3)
        if not compare_only:
            enrollments.append(i)
        return [{'track':1, 'face':'', 'object_id':''}]

    worker, submit, _ = _person_camera(tmp_path, measure)
    try:
        submit(0)
        submit(1, wait=False)
        assert blocked.wait(2)
        submit(2, (), wait=False)
        submit(3, wait=False)
        release.set()
        worker.executor.submit(lambda: None).result(timeout=3)
        assert not enrollments
        submit(4)
        assert enrollments == [4]
    finally:
        release.set()
        worker.close()


def test_fixed_room_worker_compares_originals_and_reports_before_and_after(tmp_path):
    from jshi.vision.place_views import clear_reference

    def reference(color, left):
        image = Image.new('RGB',(96,96),color)
        draw = ImageDraw.Draw(image)
        draw.rectangle((left,16,left+18,80),outline='white',width=3)
        draw.line((0,80,95,80),fill='black',width=3)
        source = BytesIO()
        image.save(source,'JPEG')
        return source.getvalue()

    image = Image.open(BytesIO(reference('red',10)))
    blurry = BytesIO()
    image.filter(ImageFilter.GaussianBlur(8)).save(blurry,'JPEG')
    assert not clear_reference(blurry.getvalue())
    config = VisionConfig(cloud_enabled=False)
    store = VisionStore(tmp_path/'vision',config)
    now = time()
    for key, color, other, name in [('red','red','purple','客厅'), ('green','green','orange','厨房')]:
        store.set_capture('stone', key)
        frame = store.add_frame('stone',reference(color,10),now-60,'browser',capture_id=key)
        store.record_place('stone',frame,name,'','登记参考视角',key)
        with store.db() as db:
            place_id = db.execute('select place_id from active_place_facts where frame=?',(frame,)).fetchone()[0]
        frame = store.add_frame('stone',reference(other,60),now-59,'browser',capture_id=key)
        store.record_place('stone',frame,name,'','登记同一房间的另一视角',key+'-second',selected_place=place_id)
        frame = store.add_frame('stone',blurry.getvalue(),now-58,'browser',capture_id=key)
        store.record_place('stone',frame,name,'','同地点但已失焦',key+'-blurred',selected_place=place_id)
    store.set_capture('stone','reconnect')
    for index, color in enumerate(('blue','gold','white')):
        frame = store.add_frame('stone',picture(color),now-2+index*.5,'browser',capture_id='reconnect')
    snapshot = store.publish('stone',frame,'从门口看到白色台面。',reason='reconnect',model='fake',
                             field={'place_relation':'unknown'})
    submitted = Event()
    release = Event()
    output, attempts = [], []

    def transport(payload):
        parts = payload['messages'][0]['content']
        labels = [item['text'] for item in parts[1:] if item['type'] == 'text']
        attempts.append(labels)
        if len(attempts) == 1:
            raise LocalQueueBusy(2000)
        assert sum(label.startswith('当前图') for label in labels) == 3
        assert sum(label.startswith('档案R1') for label in labels) == 2
        assert sum(label.startswith('档案R2') for label in labels) == 2
        submitted.set()
        assert release.wait(2)
        rows = [
            {'所在':'R1','看到':'透过门看见厨房','关系':'同处','依据':['左侧固定墙与门框对应']},
            {'所在':'R1','看到':'门槛','关系':'同处','依据':['地板接缝仍在前方']},
            {'所在':'R2','看到':'白色台面','关系':'到达','依据':['门框移到相机后方，台面左边的立柱与参考一致']},
        ]
        return {'choices':[{'message':{'content':json.dumps({'逐图':rows},ensure_ascii=False)}}]}

    model = VisionModel(config,transport)
    worker = FixedRoomReview(store,model.background_json,lambda *args: output.append(args))
    try:
        worker.submit('stone',snapshot)
        assert submitted.wait(2)
        assert store.input_observation('stone')[1] == frame
        release.set()
        worker.executor.submit(lambda: None).result(timeout=2)
        assert not store.errors('stone')
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert output and output[0][3]['status'] == 'confirmed'
        assert not output[0][3]['arrival']  # A reconnect cannot prove a cut in the prior stream.
        assert store.snapshot(snapshot['id'],'stone')['environment_experience']['status'] == 'consistent'
    finally:
        release.set()
        worker.close()


def test_late_face_dispute_reaches_field_when_tracking_pauses(tmp_path):
    from types import SimpleNamespace

    config = VisionConfig(processing_mode='five_frame',cloud_enabled=False,
                          face_detector_model='yunet',face_recognizer_model='sface')
    store = VisionStore(tmp_path/'vision',config)
    store.set_capture('stone','camera')
    start = time()-2
    blocked, release = Event(), Event()
    box = [.1,.1,.4,.9]

    class Tracker:
        index = 0
        raw_person_count = 1

        def detect(self, image):
            return ([{'class':'person','track':1,'box':box}] if self.index < 2 else []), False

    class Faces:
        def analyze(self, image, *, subject, observed_at):
            owner = 'a'
            if observed_at > start:
                blocked.set()
                assert release.wait(3)
                owner = 'b'
            return {'faces':[{'track':1,'face':owner,'object_id':owner,'box':box}]}

    tracker = Tracker()
    service = VisionService(store,config,detector=tracker,modules={'face':Faces()})
    service.field_organizer = SimpleNamespace(close=lambda: None)
    materials = []
    service.on_field_material = lambda subject,frame,at,source,data,**kwargs: materials.append((frame,at,data))
    try:
        for index in range(3):
            tracker.index = index
            assert service.submit('stone',picture((20*index,10,90)),start+index*.2,'browser',clock={'capture_id':'camera'})
            service.executor.submit(lambda: None).result(timeout=2)
            if index == 0:
                service.people.executor.submit(lambda: None).result(timeout=2)
            if index == 1:
                assert blocked.wait(2)
                face_frame = service.people.last_item.frame
        last_track = service.people.last_item.frame
        release.set()
        service.people.executor.submit(lambda: None).result(timeout=2)
        frame, at, material = materials[-1]
        assert frame == last_track and at == start+.4
        assert material['conflicts'] == ('T1',)
        assert material['evidence'][:2] == [last_track,face_frame]
    finally:
        release.set()
        service.close()


def test_fixed_room_view_through_door_is_not_a_cut():
    rooms = {'R1':('living','客厅'), 'R2':('kitchen','厨房')}
    current = [{'id':'before','captured':1}, {'id':'after','captured':2}]
    from_living = {'所在':'R1','看到':'厨房','关系':'同处','依据':['门槛在相机前方']}
    into_kitchen = {'所在':'R2','看到':'厨房','关系':'到达','依据':['门框已越到镜头后方']}
    same = assess_review({'逐图':[from_living,from_living]}, current, rooms, 'living', 'living')
    assert same['place_id'] == 'living' and not same['arrival'] and same['seen'] == '厨房'
    walls = [{**from_living,'看到':wall,'依据':['同一门框和地板相接']} for wall in ('挂钟墙','电视墙')]
    turned = assess_review({'逐图':walls,'变化':'新视角'},current,rooms,'living','living')
    assert turned['place_id'] == 'living' and not turned['arrival'] and turned['change'] == '新视角'
    cut = assess_review({'逐图':[from_living,into_kitchen]}, current, rooms, 'kitchen', 'living')
    assert cut['place_id'] == 'kitchen' and cut['arrival']
    assert assess_review({'逐图':[from_living,into_kitchen]}, current, rooms, 'living', 'living')['status'] == 'pending'
    unknown = {**into_kitchen,'所在':'未知','关系':'待确认','依据':['固定结构看不清']}
    assert assess_review({'逐图':[from_living,unknown]}, current, rooms, '', 'living')['status'] == 'pending'


def test_field_live_read_and_semantic_refresh_while_organizing(tmp_path):
    store = SituationStore(tmp_path/'subject.sqlite3')
    ledger = QuestionLedger(store.path)
    entered, release = Event(), Event()
    now = time()
    calls, errors, attempts = [], [], []

    def model(task, *, material, response_schema):
        attempts.append(material)
        if len(attempts) == 1:
            raise LocalQueueBusy(2000)
        calls.append(material)
        entered.set()
        assert release.wait(3)
        current = {'依据':['E1'], '状态':'待确认','依据性质':'证据不足','缺口':'现在在哪个房间？'}
        partner = {'依据':['E1'], '状态':'待确认','依据性质':'证据不足','缺口':'正在交谈的人是谁？'}
        fact = {'栏目':EVENTS,'归入':'新增','内容':'左边的人在门边。','依据':['E1']}
        if material['新材料']['E1']['来源'] == '快思考':
            partner = {'依据':['E1'], '状态':'已确认','依据性质':'直接依据','缺口':''}
        if len(calls) > 1:
            fact['归入'] = 'F1'
        overview = {'栏目':EVENTS,'内容':'一个人走到门边。','依据':['E1']}
        if len(calls) > 1:
            overview['内容'] = '门旁有个人。'
        return {'检查':{'地点':current,'交谈对象':partner},'栏目':[fact],'概况':[overview],'现场人物':[],'疑问':[]}

    worker = FieldOrganizer(store,ledger,model,on_error=lambda *args: errors.append(args))
    try:
        worker.submit('stone','session','快看','frame1',now-2,{EVENTS:'左边的人在门边。'})
        assert entered.wait(2)
        assert attempts[0] == attempts[1]
        worker.submit('stone','session','慢看','frame2',now-1,
                      {EVENTS:'门旁有个人。','suggestion':'刷新'})
        assert worker.live('stone')[0].event == 'frame2'
        assert [row.event for row in worker.live('stone',exclude=['frame2'])] == ['frame1']
        release.set()
        worker.executor.submit(lambda: None).result(timeout=2)
        state = store.current('stone','session')
        first = ledger.read('stone',state['process_id'])
        assert len(first['refs']) == 2
        from jshi.voice.situation import Evidence
        code = next(key for key, row in first['context'].items() if '交谈' in row['疑问'])
        worker.feedback('stone','session','快思考','response',state,first,{'I1':Evidence('voice1',now-.5)},[
            {'类型':'回答','问题':code,'内容':'正在交谈的人是阿青','记入':PEOPLE,'进度':'已解决',
             '场版本':state['environment_assessment']['version'],'新证据':['I1']}])
        worker.executor.submit(lambda: None).result(timeout=2)
        assert not errors
        state = store.current('stone','session')
        assert len([r for r in state['environment_material'] if r['section']==EVENTS]) == 1
        assert state['environment_assessment']['概况'][EVENTS]['text'] == '一个人走到门边。'
        assert state['environment_assessment']['检查']['交谈对象']['状态'] == '已确认'
        final = ledger.read('stone',state['process_id'])
        assert set(final['refs'].values()) == set(first['refs'].values())
        assert any(row['状态']=='观察已解开' for row in final['context'].values())
    finally:
        release.set()
        worker.close()


def test_late_field_material_keeps_newer_checks_and_records_distinct_fact(tmp_path):
    store = SituationStore(tmp_path/'subject.sqlite3')
    start = time()-4
    errors = []

    def organize(task, *, material, response_schema):
        row = material['新材料']['E1']
        late = row['来源'] == '慢看'
        if late:
            assert material['上次检查']['交谈对象']['距末条秒数'] == 2
        return {'检查':{
            '地点':{'状态':'待确认','依据性质':'证据不足','缺口':'这是哪里？','依据':['E1']},
            '交谈对象':{'状态':'不适用' if late else '已确认','依据性质':'直接依据','缺口':'','依据':['E1']}},
            '现场人物':[], '疑问':[],
            '概况':[],'栏目':[{'栏目':EVENTS,'归入':'新增','内容':row[EVENTS],'依据':['E1']}]}

    worker = FieldOrganizer(store,QuestionLedger(store.path),organize,on_error=lambda _,exc:errors.append(exc))
    try:
        for source, at, observation in [('交谈',start+2,'阿青正在交谈'),('慢看',start,'窗外经过一辆车')]:
            worker.submit('stone','visit',source,source,at,{EVENTS:observation})
            worker.executor.submit(lambda: None).result(timeout=2)
        assert not errors
        state = store.current('stone','visit')
        assert state['environment_assessment']['检查']['交谈对象']['状态'] == '已确认'
        assert state['environment_assessment']['timestamp'] == start+2
        assert [r['text'] for r in state['environment_material']] == ['阿青正在交谈','窗外经过一辆车']
    finally:
        worker.close()


def test_room_confirmation_survives_uninformative_newer_picture(tmp_path):
    store = SituationStore(tmp_path/'subject.sqlite3')
    errors = []
    def organize(task, *, material, response_schema):
        source = material['新材料']['E1']['来源']
        status = '已确认' if source == '固定场景' else '待确认'
        kind = {'固定场景':'沿用','慢看':'反证'}.get(source,'证据不足')
        return {'检查':{'地点':{'状态':status,'依据性质':kind,'依据':['E1'],'缺口':'身处何地？' if status=='待确认' else ''},
                       '交谈对象':{'状态':'不适用','依据性质':'直接依据','依据':['E1'],'缺口':''}},
                '栏目':[], '概况':[], '疑问':[], '现场人物':[]}
    worker = FieldOrganizer(store,QuestionLedger(store.path),organize,on_error=lambda _,exc:errors.append(exc))
    start = time()-10
    try:
        for sec, source, content, expected in [(2,'人物','看到有人','待确认'),(0,'固定场景','确认客厅','已确认'),
            (3,'快看','杯子换了位置','已确认'),(4,'慢看','已经跨门，原房间在身后','待确认'),
            (1,'固定场景','跨门前的位置仍是客厅','待确认')]:
            worker.submit('stone','visit',source,str(sec),start+sec,{PLACE:content,'capture_id':'camera'})
            worker.executor.submit(lambda:None).result(timeout=2)
            assert not errors
            assert store.current('stone','visit')['environment_assessment']['检查']['地点']['状态'] == expected
    finally:
        worker.close()


def test_camera_matches_confirmed_people_before_unconfirmed_faces(tmp_path, confirm_people, monkeypatch):
    from contextlib import closing
    from math import cos, radians, sin
    import sqlite3
    from jshi.recognition.profile import ObjectProfile
    from jshi.vision.faces import FaceReferences

    profiles = confirm_people(tmp_path, 'a', 'b')
    profiles.create(ObjectProfile('possible','可能的名字',status='provisional'))
    profiles.create(ObjectProfile('removed','已否决',status='rejected'))
    config = VisionConfig(processing_mode='five_frame', cloud_enabled=False, face_match_threshold=.8,
                          face_detector_model='yunet', face_recognizer_model='sface')
    gallery = FaceReferences(tmp_path,config)

    def vector(angle):
        return [cos(radians(angle)),sin(radians(angle))]

    # Two face numbers belong to A; the anonymous face matches the first query exactly.
    templates = [('F1','a',20),('F2','a',25),('F3','b',-32),('F4','',0),
                 ('F5','possible',90),('F6','',-165),('F7','removed',-100)]
    with closing(sqlite3.connect(gallery.path)) as db, db:
        for face,owner,angle in templates:
            db.execute('insert into faces(subject,face,object_id) values(?,?,?)',('stone',face,owner))
            db.execute('insert into samples(subject,face,hash,image,feature) values(?,?,?,?,?)',
                       ('stone',face,face,b'test reference',json.dumps(vector(angle))))

    class Tracker:
        raw_person_count = 1
        def detect(self, _):
            return [{'class':'person','track':self.track,'box':[0,0,1,1]}],False

    store = VisionStore(tmp_path/'vision',config)
    tracker = Tracker()
    visit = 'isolated-camera'
    store.set_capture('stone',visit)
    service = VisionService(store,config,detector=tracker)
    base = time()-10
    from jshi.vision import faces
    compared = []
    cosine = faces.cosine
    def measure(a,b):
        compared.append(b)
        return cosine(a,b)
    monkeypatch.setattr(faces,'cosine',measure)

    def capture(index, angle, track_id=None):
        compared.clear()
        tracker.track = index if track_id is None else track_id
        at = base+index
        service.faces.extractor = lambda image:[{'box':[.1,.1,.3,.3],'feature':vector(angle),'image':image}]
        assert service.submit('stone',picture((int(index*20),5,100)),at,'browser',clock={'capture_id':visit})
        service.executor.submit(lambda:None).result(timeout=3)
        service.people.executor.submit(lambda:None).result(timeout=3)
        track, = [r for r in service.people.snapshot('stone','browser',visit,at)['result'] if r['track']==tracker.track]
        frame = store.latest_sample('stone',read_only=True)['frame']
        report, = [r for r in store.evidence(frame,'stone') if r['module']=='face']
        finding, = report['result']['faces']
        return track, finding

    try:
        track, face = capture(1,0)
        assert (track['identity_status'],face['object_id'],face['face'])==('confirmed','a','F1')
        assert face['gap']==round(cos(radians(20))-cos(radians(32)),3)
        assert len(compared)==3
        track, face = capture(1.5,25,1)
        assert (track['identity_status'],face['object_id'],face['face'])==('confirmed','a','F2')
        track, face = capture(2,-6)
        assert track['identity_status']=='candidate' and face['ambiguous'] and face['gap']==0
        assert len(compared)==6 and face['anonymous_familiarity']=='F4'
        track, face = capture(3,90)
        assert len(compared)==6
        assert track['identity_status']=='familiar' and not face['object_id']
        assert (face['face'],face['candidate_object_id'])==('F5','possible')
        track, face = capture(4,-165)
        assert track['identity_status']=='familiar' and face['face']=='F6' and not face['object_id']
        track, face = capture(5,-100)
        assert track['identity_status']=='unknown' and not face['face']
        profiles.update_status('b','provisional')
        track, face = capture(6,0)
        assert track['object_id']=='a' and face['gap'] is None
        profiles.update_status('a','rejected')
        track, face = capture(7,0)
        assert track['identity_status']=='familiar' and (face['face'],face['object_id'])==('F4','')
        with closing(sqlite3.connect(gallery.path)) as db:
            assert db.execute('select count(*) from samples').fetchone()[0]==len(templates)
    finally:
        service.close()


def test_fixed_room_review_disabled_by_default(tmp_path):
    cfg = VisionConfig(cloud_enabled=True)
    assert cfg.fixed_room_review is False
    store = VisionStore(tmp_path / 'vision', cfg)
    service = VisionService(store, cfg)
    try:
        assert service.room_review is None
    finally:
        service.close()
