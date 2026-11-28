from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.capabilities import SCREEN_AVATAR_RULE, bind, describe, face_observation
from jshi.core import SubjectState
from jshi.models import ModelRequest
from jshi.models.prompt import build_system


def request(purpose):
    return ModelRequest(purpose, '你好', SubjectState('stone','匠石','对话'))


@pytest.mark.parametrize('purpose',['subject_activity','voice_jev','voice_jev_entry','voice_jev_prepare','voice_jev_identity','voice_jev_scene'])
def test_live_request_includes_current_deployment_boundary_once(purpose):
    text = build_system(request(purpose))
    assert text.count('【当前部署的身份与能力】') == 1 and '绑定镜头' in text
    assert '主认知串行' not in text


def test_unrelated_request_has_no_injected_robot_identity():
    assert '【当前部署的身份与能力】' not in build_system(request('transcription'))


def test_screen_actions_only_reach_current_visible_web_main_cognition():
    main = request('subject_activity')
    assert SCREEN_AVATAR_RULE not in build_system(main)
    shown = replace(main, screen_avatar=True)
    assert build_system(shown).count(SCREEN_AVATAR_RULE) == 1
    assert SCREEN_AVATAR_RULE not in build_system(replace(shown, purpose='voice_jev'))


def test_grounded_media_and_on_frame_recognition(tmp_path):
    observation = {'frame':'f','captured':2,'analysis':[]}
    row = {'module':'face','frame':'f','observed_at':2,'status':'completed','result':{'faces':[]}}
    observation['analysis'] = [row]
    assert '零张脸' in face_observation(observation)
    assert '失败' in face_observation({**observation, 'analysis':[{**row, 'status':'failed'}]})
    assert '没有可核对' in face_observation({**observation, 'analysis':[{**row, 'frame':'previous'}]})
    text = bind(request('subject_activity'), facts=('语音转写文字',), observation=observation)
    refs = replace(text, input_parts=({'kind':'image', 'reference':'f'},))
    assert '请求未附画面像素' in describe(refs)
    old = replace(text, input_parts=({'kind':'image','role':'memory_overview','image_url':'data:image/jpeg;base64,YQ=='},))
    assert '历史照片' in describe(old) and '当前画面像素' not in describe(old)


def test_reflection_uses_original_activity_after_installation_changes(tmp_path):
    from tests.test_voice import Model
    from tests.test_write_zone_split import runtime
    from jshi.reflection.port import IntrospectionScene
    from datetime import datetime, timezone

    process, _ = runtime(tmp_path, Model(), None)
    config = tmp_path / 'deployment.toml'
    config.write_text('carrier="书桌电脑"\nlocation="书房"\n')
    result = process.experience('stone','我来了',object_ref='user')
    config.write_text('carrier="客厅终端"\nlocation="客厅"\nscreen_avatar=false\n')
    moment = datetime.now(timezone.utc)
    inquiry = SimpleNamespace(subject_id='stone',entry_ref='activity:'+result.activity.id,evidence={})
    scene = IntrospectionScene(inquiry, (moment,moment))
    note = describe(process.reflection._model_request(inquiry, scene))
    now, past = note.split('回看当时：')
    assert '客厅终端' in now and '书桌电脑' in past and '客厅终端' not in past
    assert '本轮文字' in past and '模型已返回' in past
    for section in ('听','看','表达','计算','记忆与工具','所在'):
        assert section+'：' in now and section+'：' in past
    assert not process.step_inputs.capabilities_for('another', [result.activity.id])
    inquiry.entry_ref = 'activity:old-unknown'
    assert '当时可知与可做的范围待核对' in describe(process.reflection._model_request(inquiry, scene))


def test_configured_sensors_and_registered_tools_are_scoped_to_reader(tmp_path):
    from jshi.capabilities import available_screen_actions, bind_gate
    from jshi.vision.config import VisionConfig
    from jshi.voice.config import VoiceConfig

    (tmp_path / 'deployment.toml').write_text('microphones="双麦克风，近场"\nscreen_avatar=false\n')
    process = SimpleNamespace(
        repository=SimpleNamespace(path=tmp_path / 'subject.db'),
        voice_config=VoiceConfig(api_key='secret-for-test', asr_backend='deepgram'),
        vision=SimpleNamespace(config=VisionConfig(enabled=True, face_enabled=True, sample_seconds=3)),
        tool_service=SimpleNamespace(planner=SimpleNamespace(engine_tools=({'name': '查资料'},))),
    )
    frame = {'frame': 'A', 'captured': 10, 'description': '桌旁',
             'analysis': [{'module': 'face', 'frame': 'A', 'observed_at': 10,
                           'status': 'completed', 'result': {'faces': []}}]}
    gate = bind_gate(request('voice_jev_entry'), SimpleNamespace(capability_process=process),
                     [{'source': 'voice', 'input_id': 's'}], {'envelope': {'environment': frame}})
    assert not available_screen_actions(process, visible=True)
    entry = build_system(gate)
    assert all(t in entry for t in ('双麦克风', '3 秒', '语音转写', '视觉观察文字', '零张脸', '请求未附画面像素'))
    main = build_system(bind(replace(request('subject_activity'), screen_avatar=True), process))
    assert '查资料' in main and '没有可用的屏幕形象动作' in main
    reflection = build_system(bind(request('introspection'), process))
    assert 'nova-3' in reflection and '主认知串行' in reflection
    assert '查资料' not in entry and 'nova-3' not in entry + main
    assert 'secret-for-test' not in entry + main + reflection

def test_retention_keeps_recent_snapshot_with_its_prompt(tmp_path):
    from jshi.effectiveness.step_inputs import StepInputStore

    store = StepInputStore(tmp_path / 'steps.jsonl', max_bytes=6000)
    for i in range(16):
        store.append_call(subject_id='stone', activity_id=str(i), purpose='subject_activity', model='m',
                          system_text=str(i) * 320, user_text='问', capability={'载体': '测试设备'})
    rows = store._read()
    hashes = {r['hash'] for r in rows if r['kind'] == 'prompt'}
    assert all(r['system_hash'] in hashes for r in rows if r['kind'] == 'call')
    assert '测试设备' in store.capabilities_for('stone', ['15'])
    assert not store.capabilities_for('stone', ['0'])


def test_scene_writer_and_prompt_preview_read_host_deployment(tmp_path):
    from jshi.app.talk_session import TalkSession
    from tests.test_write_zone_split import ReplyModel, WriteModel, runtime

    (tmp_path / 'deployment.toml').write_text('carrier="展厅终端"\nscreen_avatar=false\n')
    writer = WriteModel()
    process, _ = runtime(tmp_path, ReplyModel(), writer)
    process.experience('stone', '你好', object_ref='user')
    assert '展厅终端' in build_system(writer.last_request)
    # Same read-only assembly as the terminal prompt inspector.
    session = SimpleNamespace(process=process, subject_id='stone', last_line='你好',
                              speaker='user', channel=None, carriers=())
    system, _ = TalkSession._prompt_parts(session)
    assert '展厅终端' in system and '没有可用的屏幕形象动作' in system


def test_public_interface_and_scene_review_respect_disabled_screen(tmp_path):
    import json
    from jshi.capabilities import presentation_actions, web_capabilities
    from jshi.models import ModelResponse, ResponseItem
    from jshi.voice.jev import VoiceJEV

    (tmp_path / 'deployment.toml').write_text('screen_avatar=false\nspeaker="连接展厅音箱"\n')
    process = SimpleNamespace(repository=SimpleNamespace(path=tmp_path / 's.db'))
    public = web_capabilities(process)
    assert public['speaker'] == '连接展厅音箱' and public['screen_actions'] == ()
    assert public['input']['source'] is None
    plan = (ResponseItem('embodied', '屏幕点头'), ResponseItem('embodied', '记录地点'))
    assert presentation_actions(process, True, plan) == ['记录地点']
    seen = []
    class Model:
        def generate(self, req):
            seen.append(json.loads(req.input_text))
            return ModelResponse(model='test', text='{"route":"act","expression":"屏幕点头"}')
    gate = VoiceJEV(Model(), fallback_models=[])
    gate.capability_process = process
    assert gate.visual_response('stone', {'可用屏幕动作': ['屏幕点头']}) is None
    assert seen[0]['可用屏幕动作'] == []


def test_input_route_specs_follow_session_and_freeze_with_request(tmp_path):
    from jshi.app.capture import CaptureSource, CaptureSources, DESKTOP
    from jshi.capabilities import web_capabilities

    (tmp_path / 'deployment.toml').write_text(
        'camera_mount="固定桌面摄像头"\n[sources."mic:wireless"]\nmicrophones="无线领夹麦"\n'
        '[sources.phone]\ncamera_mount="手机镜头"\n[sources."phone:paired"]\nfield_of_view="实测广角"\n')
    captures = CaptureSources()
    process = SimpleNamespace(repository=SimpleNamespace(path=tmp_path / 's.db'), capture_sources=captures)
    desktop = captures.acquire(DESKTOP, 'first')
    desktop.microphone_id = 'wireless'
    assert web_capabilities(process)['input']['source'] is None
    desktop.accepting = True
    first = bind(request('voice_jev'), process)
    assert '无线领夹麦' in describe(first) and '固定桌面摄像头' in describe(first)
    captures.release(desktop)
    phone = captures.acquire(CaptureSource('phone', 'paired'), 'second')
    phone.accepting = True
    captures.release(desktop)
    current = web_capabilities(process)['input']
    assert current['source'] == 'phone' and current['field_of_view'] == '实测广角'
    assert current['microphones'] == '数量及远近场未登记'
    second = describe(bind(request('voice_jev'), process))
    assert '配对手机' in second and '手机镜头' in second and '请求未附画面像素' in second
    assert '无线领夹麦' not in second and '固定桌面摄像头' not in second
    assert '配对手机' not in describe(first)
    captures.release(phone)
    assert web_capabilities(process)['input']['source'] is None
