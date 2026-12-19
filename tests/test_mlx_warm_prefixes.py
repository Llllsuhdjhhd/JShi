from dataclasses import replace
from io import BytesIO
import json
from unittest.mock import Mock

from jshi.core import SubjectState
from jshi.models.base import EchoModel, ModelRequest
from jshi.models.prompt import build_system
from jshi.skill.cognition import CognitionSkill
from jshi.skill.zone import WriteZoneSkill
from jshi.style.packs import SMITH, reply_instruction_for, reply_schema_for, write_instruction_for, zone_chars_for
from jshi.style.zone import ZoneStore
from jshi.app.talk_session import save_session
from jshi.vision.config import MLX_MODEL
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, main_preparation
from tools.start_mlx_chat import configured_prefixes, warm_prefixes


def test_select_only_preferred_local_routes_for_active_persona_and_mode(tmp_path):
    local = {'service': 'mlx', 'model': MLX_MODEL}
    cloud = {'service': 'qwen', 'model': 'qwen3.5-flash'}
    path = tmp_path / 'model_settings.local.json'
    save_session(tmp_path, subject_id='stone')
    (tmp_path / 'style_pack.json').write_text('{"stone":"smith"}')
    assert configured_prefixes(tmp_path) == []
    saved = {'global_profile': {'choices': [cloud, local]}, 'profiles': {
        'voice_jev_scene': {'choices': [local]}, 'write_zone': {'choices': [local]}}}
    path.write_text(json.dumps(saved))
    assert configured_prefixes(tmp_path) == ['interaction-write']
    ZoneStore(tmp_path / 'zone.json').save('stone', ['在场'])
    assert configured_prefixes(tmp_path) == ['interaction-write', 'smith-write']
    assert configured_prefixes(tmp_path, 'second') == ['interaction-write', 'wood-write']
    saved.update(global_profile={'choices': [local]}, profiles={}, jev_mode='combined')
    path.write_text(json.dumps(saved))
    assert configured_prefixes(tmp_path) == ['fast-combined', 'initiative', 'smith-l3', 'smith-l1', 'smith-write']
    saved['jev_mode'] = 'split'
    path.write_text(json.dumps(saved))
    assert configured_prefixes(tmp_path)[:2] == ['fast-entry', 'fast-handoff']
    assert [name for name, _ in warm_prefixes(['fast-handoff', 'smith-l1', 'fast-handoff'])] == ['fast-handoff', 'smith-l1']
    assert warm_prefixes([]) == []


def test_selected_prefixes_match_real_model_requests_before_current_material():
    choices = dict(warm_prefixes(['fast-entry', 'fast-handoff', 'smith-l1']))
    line = '这是一句本次私有输入'
    model = Model([entry(control='keep'), main_preparation()])
    VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': line}], [], {'state': 'completed'})
    assert [r.purpose for r in model.requests] == ['voice_jev_entry', 'voice_jev_handoff']
    for request, name in zip(model.requests, ['fast-entry', 'fast-handoff']):
        assert build_system(request).startswith(choices[name] + '\nJSON Schema：')

    state = SubjectState('stone', '', '', commitments=('一项本轮承诺',))
    request = ModelRequest('subject_activity', line, state,
        persona_instruction=reply_instruction_for(SMITH, prompt_level=1, zone_chars=zone_chars_for(SMITH)),
        persona_schema=reply_schema_for(SMITH, prompt_level=1))
    skill = CognitionSkill(EchoModel())
    system = build_system(replace(request, system_extra=skill.system_extra(request)))
    assert system.startswith(choices['smith-l1'] + '\n\n【承诺】')
    for prefix in choices.values():
        assert line not in prefix and '一项本轮承诺' not in prefix


def test_writer_prefixes_stop_before_the_first_variable_section(tmp_path, monkeypatch):
    from jshi.voice.jev_prompts import SCENE_INSTRUCTION
    from tools import start_mlx_chat as launcher

    names = ('interaction-write', 'suxipo-write', 'aqiu-write', 'wood-write', 'smith-write', 'fast-entry')
    selected = dict(warm_prefixes(names))
    assert selected['interaction-write'] == SCENE_INSTRUCTION
    wood = ModelRequest('write_zone', '', SubjectState('wood', '', ''))
    assert WriteZoneSkill(EchoModel()).system_extra(wood).strip().startswith(selected['wood-write'])
    for pack in ('suxipo', 'aqiu', 'smith'):
        prefix = selected[pack + '-write']
        for fixed, budget in ((True, 3000), (False, 1250)):
            instruction = write_instruction_for(pack, has_fixed_intro=fixed, zone_chars=budget)
            assert instruction.startswith(prefix)
            assert str(budget) not in prefix
        assert 'B1 是固定自我介绍' not in prefix and '已有场景块从 B1 起编号' not in prefix
    assert selected['suxipo-write'] == selected['aqiu-write']

    model = 'local/other-model'
    endpoint = 'http://127.0.0.1:18770/v1'
    monkeypatch.setenv('JSHI_MLX_MODEL', model)
    monkeypatch.setenv('JSHI_MLX_ENDPOINT', endpoint)
    # This fixture simulates one chat server. Do not probe a separate fast vision server.
    monkeypatch.setenv('JSHI_VISION_BRIEF_MODEL', '')
    monkeypatch.setenv('JSHI_VISION_BRIEF_ENDPOINT', '')
    save_session(tmp_path, subject_id='stone')
    (tmp_path / 'style_pack.json').write_text('{"stone":"suxipo"}')
    ZoneStore(tmp_path / 'zone.json').save('stone', ['此前已保存'])
    local = {'choices': [{'service': 'mlx', 'model': MLX_MODEL}]}
    (tmp_path / 'model_settings.local.json').write_text(json.dumps({'profiles': {
        'voice_jev_scene': local, 'write_zone': local}}))
    child = Mock()
    child.poll.side_effect = [None, None, 0]
    child.wait.return_value = 0
    spawn = Mock(return_value=child)
    monkeypatch.setattr(launcher.subprocess, 'Popen', spawn)
    monkeypatch.setattr(launcher.signal, 'signal', lambda *a: None)
    payloads = []
    def open_local(request, timeout):
        if isinstance(request, str):
            assert request == 'http://127.0.0.1:18770/health'
            return BytesIO(json.dumps({'model_ready': True, 'loaded_model': model}).encode())
        assert request.full_url == endpoint + '/chat/completions'
        payloads.append(json.loads(request.data))
        return BytesIO(b'{"usage":{"prompt_tokens":1}}')
    monkeypatch.setattr(launcher, 'build_opener', lambda *_: Mock(open=open_local))
    monkeypatch.setattr(launcher.sys, 'argv', ['start_mlx_chat.py', '--data-dir', str(tmp_path), '--warm-prefixes', *names])
    assert launcher.main() == 0
    assert spawn.call_args.args[0][1:] == ['--host','127.0.0.1','--port','18770','--model',model]
    assert all(payload['model'] == model for payload in payloads)
    assert [p['messages'][0]['content'] for p in payloads] == [selected['interaction-write'], selected['suxipo-write']]
    assert all(p['messages'][1] == {'role': 'user', 'content': '。'} and p['max_tokens'] == 1 for p in payloads)
