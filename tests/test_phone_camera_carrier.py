"""The phone supplies the viewpoint. The configured host remains the carrier."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.app.capture import CaptureSource, CaptureSources, DESKTOP
from jshi.capabilities import bind, snapshot
from jshi.models.prompt import build_system
from jshi.voice.jev import VoiceJEV
from tests.test_deployment_capabilities import request
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_write_zone_split import ReplyModel, WriteModel, runtime

PHONE = CaptureSource('phone', 'private-device-id')
NOTE = '配对手机拍摄时，视角随手机移动。仅凭视角变化无法判断电脑是否也移动了。'


@pytest.mark.parametrize('purpose', ['voice_jev', 'voice_jev_entry', 'voice_jev_prepare', 'voice_jev_handoff',
                                     'voice_jev_reply', 'subject_activity'])
def test_only_active_phone_capture_changes_relation_and_request_keeps_it(purpose):
    captures = CaptureSources()
    process = SimpleNamespace(capture_sources=captures)
    phone = captures.acquire(PHONE, 'phone')
    assert NOTE not in build_system(bind(request(purpose), process))
    phone.accepting = True
    frozen = bind(request(purpose), process)
    captures.release(phone)
    desktop = captures.acquire(DESKTOP, 'desktop')
    desktop.accepting = True
    try:
        assert NOTE not in build_system(bind(request(purpose), process))
    finally:
        captures.release(desktop)
    system = build_system(frozen)
    assert system.count(NOTE) == 1 and PHONE.device_id not in system
    assert '请求未附画面像素' in system and '不能自行移动' in system
    assert NOTE[:-1] in snapshot(frozen)['镜头关系']


def test_phone_preserves_configured_host_and_unrelated_tasks(tmp_path):
    (tmp_path / 'deployment.toml').write_text('carrier="讲台终端"\ncamera_relation="当前视角来自外接镜头"\n')
    process = SimpleNamespace(repository=SimpleNamespace(path=tmp_path / 's.db'), capture_sources=CaptureSources())
    phone = process.capture_sources.acquire(PHONE, 'phone')
    phone.accepting = True
    try:
        system = build_system(bind(request('subject_activity'), process))
        assert '当前视角来自外接镜头' in system and NOTE.replace('电脑', '讲台终端') in system
        for purpose in ('write_zone', 'voice_preparation', 'introspection', 'voice_jev_scene', 'voice_jev_identity'):
            assert '视角随手机移动' not in build_system(bind(request(purpose), process))
        boot = replace(request('subject_activity'), boot=True)
        assert '视角随手机移动' not in build_system(bind(boot, process))
    finally:
        process.capture_sources.release(phone)


@pytest.mark.parametrize('mode', ['combined', 'split'])
def test_phone_relation_reaches_real_entry_and_main_system_not_writing(tmp_path, mode):
    class InspectReply(ReplyModel):
        def generate(self, request):
            self.last_request = request
            return super().generate(request)

    main, writer = InspectReply(), WriteModel()
    process, _ = runtime(tmp_path, main, writer)
    process.capture_sources = CaptureSources()
    phone = process.capture_sources.acquire(PHONE, 'phone')
    phone.accepting = True
    model = Model([entry(**{'preparation' if mode == 'combined' else 'front': preparation()})])
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    gate.capability_process = process
    words = '我带你转过来看。'
    try:
        batch = [dict(n=1, who='P1', source='voice', text=words, _has_speech_observation=True)]
        result = gate.decide_batch('stone', batch, [], {'state': 'completed'})
        assert result.route == 'main' and not result.model_error
        process.experience('stone', words, object_ref='user')
    finally:
        process.capture_sources.release(phone)
    assert len(model.requests) == 1
    for outgoing in (model.requests[0], main.last_request):
        assert build_system(outgoing).count(NOTE) == 1
    assert NOTE not in build_system(writer.last_request)


def test_inspector_shows_only_the_affected_camera_variants(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools/debug_inspector'))
    from build import collect_prompts

    covered = set()
    for row in collect_prompts(0)[0]:
        for variant in row['current'] + row.get('otherModes', []):
            parts = [p for p in variant['parts'] if p['label'] == '部署 · 配对手机的镜头关系']
            if parts:
                covered.add(row['code'])
                assert len(parts) == 1 and parts[0]['optional']
                assert parts[0]['text'].format(载体='电脑') == NOTE
                assert '配对手机采集已启用' in variant['condition']
    assert covered == {'P10-27.0', 'P10-30.0', 'P10-35.0', 'P10-70.0', 'P10-75.0', 'P10-80.0', 'P10-100.0',
                       'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'}
