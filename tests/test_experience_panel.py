from types import SimpleNamespace
from time import time

from jshi.app.experience_panel import inspect, set_place
from jshi.recognition import ObjectProfile
from tests.test_visual_scene_continuity import observe_space
from tests.test_voice import process
from tests.test_vision import image, store


def test_sidebar_selects_and_inspects_independently_and_exposes_the_actual_person_version(process):
    process.profiles.create(ObjectProfile('friend', '小何', status='provisional'))
    process.long_term_experience = SimpleNamespace(stored_portrait=lambda s, o:
        {'content':'上次一起布置房间。','version':4,'updated_at':'2026-12-02T12:00:00+08:00'})
    home = set_place(process, 'stone', 'visit', '', '', '家庭')
    school = set_place(process, 'stone', 'visit', '', '', '学校')
    data = inspect(process, 'stone', 'visit', '', home, 'friend')
    assert data['current'] == school and data['place'] == home
    assert data['personal'][0] == ('长期相处经验 · 第 4 版 · 2026-12-02', ['上次一起布置房间。'])
    assert data['place_review']['pending']
    assert set_place(process, 'stone', 'visit', '', home, '') == home
    assert inspect(process, 'stone', 'visit', '')['current'] == home


def test_sidebar_links_an_existing_place_to_a_new_camera_visit(process, store):
    home = set_place(process, 'stone', 'visit', '', '', '家庭')
    process.vision = SimpleNamespace(store=store)
    store.set_capture('stone', 'camera')
    frame = store.add_frame('stone', image(), time(), 'front', capture_id='camera')
    seen = store.publish('stone', frame, '一盏红色吊灯挂在书架上方。', model='vision')
    observe_space(process, store, 'visit', 'camera', seen)
    assert set_place(process, 'stone', 'visit', 'camera', home, '') == home
    data = inspect(process, 'stone', 'visit', 'camera')
    assert data['current'] == home
    with store.db() as db:
        assert db.execute('select place_id from active_place_facts where frame=?', (frame,)).fetchone()[0] == home


def test_fast_field_only_retrieves_experience_for_supported_utterance_owners(process):
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.core.envelope_sources import speech_envelope
    from jshi.voice.situation import read_entry
    calls = []
    def portrait(subject, person):
        calls.append(person)
        return {'brief':'喜欢把问题逐项说清楚。'}
    process.long_term_experience = SimpleNamespace(stored_portrait=portrait)
    speaker = SpeakerEvidence('track', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
    line = SceneUtterance('你好，匠石。', speaker, 0, 1000, input_id='hello', received_at_ms=time()*1000)
    env = speech_envelope('visit', (line,), (line,), speaker, line.text, ())
    known = read_entry(process, 'stone', env, (line,), None, {'I1':('lux-id',)}).material()
    assert known['已确认发言人的相处经验'] == [{'原话':['I1'],'人物':'lux','相处经验':'喜欢把问题逐项说清楚。'}]
    unknown = read_entry(process, 'stone', env, (line,), None, {'I1':()}).material()
    assert '已确认发言人的相处经验' not in unknown and calls == ['lux-id']


def test_anonymous_face_in_old_scene_is_checked_before_model_sees_it(process):
    from jshi.models import ModelRequest
    from jshi.models.prompt import build_user
    from jshi.core import SubjectState
    from jshi.recognition.face_register import ground_face_names
    from jshi.vision import VisionConfig
    from jshi.vision.faces import FaceReferences
    refs = FaceReferences(process.repository.path.parent, VisionConfig())
    refs.match_or_enroll('stone', [1.,0.], image())
    base = ModelRequest(purpose='subject_activity', subject_state=SubjectState('stone','匠石','交谈'),
                        input_text='片场上次记作 F1（小陈）。')
    assert 'F1：姓名未关联' in build_user(ground_face_names(process,'stone',base))
    refs.bind('stone','F1','lux-id',basis='manual')
    assert 'F1：lux' in build_user(ground_face_names(process,'stone',base))
    process.profiles.update_status('lux-id','provisional')
    assert 'F1：待确认档案（lux）' in build_user(ground_face_names(process,'stone',base))


def test_scene_can_resolve_face_owners_before_and_after_the_first_detection(process):
    from jshi.subject.process import SubjectProcess
    from jshi.vision import VisionConfig
    from jshi.vision.faces import LocalFaces
    root = process.repository.path.parent
    config = VisionConfig(face_enabled=True, portrait_enabled=True)
    def start():
        faces = LocalFaces(root, config, extractor=lambda data: [
            {'box':[.1,.1,.6,.8], 'feature':[1., 0.], 'image':data}])
        subject = SubjectProcess(process.repository, process.identities, process.cognition,
                                 vision=SimpleNamespace(faces=faces))
        return subject.situation.bound_face_owners, faces

    owners, faces = start()
    assert owners('stone', ['F1']) == {} and not (root/'face_references.sqlite3').exists()
    face = faces.analyze(image(), subject='stone')['faces'][0]['face']
    faces.bind('stone', face, 'lux-id', basis='manual')
    assert owners('stone', [face]) == {face:'lux-id'}
    cold_owners, cold_faces = start()
    assert cold_owners('stone', [face]) == {face:'lux-id'} and cold_faces.references is None


def test_sidebar_http_selection_uses_current_session_and_survives_refresh(process):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import VoiceConfig, create_app
    async def run():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig(api_key='')))) as client:
            initial = await (await client.get('/api/experiences')).json()
            payload = {'session':initial['session'],'capture':initial['capture'],'name':'家庭'}
            origin = {'Origin':str(client.make_url('/')).rstrip('/')}
            stale = await client.post('/api/experiences',json={**payload,'session':'old'},headers=origin)
            assert stale.status == 400
            response = await client.post('/api/experiences',json=payload,headers=origin)
            assert response.status == 200
            selected = await response.json()
            after = await (await client.get('/api/experiences',params={'person':'lux-id'})).json()
            assert after['current'] == selected['place'] and after['current_name'] == '家庭'
    asyncio.run(run())


def test_same_report_in_one_visit_and_independent_experience_budgets(process):
    from jshi.longtermexperience.view import LEVELS, experience_sections
    from jshi.app.experience_panel import place_catalog
    home = set_place(process,'stone','visit','','','家庭')
    assert set_place(process,'stone','visit','','','家庭') == home
    assert [p['id'] for p in place_catalog(process,'stone')] == [home]
    other = set_place(process,'stone','another-visit','','','家庭')
    assert other != home
    rows = [dict(content=f'第{i}次关于坡道的情况。' * 15, brief=f'东侧第{i}段雨天积水，绕行。',
                 essence=f'第{i}段逢雨绕行。') for i in range(50)]
    for level,budget in LEVELS.items():
        sections = experience_sections([('地点经验',rows),('补充',rows)],level)
        lines = [s for _,group in sections for s in group]
        assert 0 < sum(map(len,lines)) <= budget and len(lines)==len(set(lines))
        assert all(s.endswith('。') for s in lines)
