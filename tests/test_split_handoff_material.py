import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

from jshi.capabilities import bind_gate, describe
from jshi.core import SubjectState
from jshi.core.environment_scene import ADDITIONS
from jshi.models import ModelRequest
from jshi.voice.jev_material import apply_split_image_policy, split_entry_text, split_handoff_text
from jshi.voice.jev_prompts import SPLIT_ENTRY_INSTRUCTION, SPLIT_HANDOFF_INSTRUCTION


def block(text, name):
    return json.loads(text.split('【' + name + '】\n', 1)[1].split('\n\n', 1)[0])


def test_split_business_text_matches_approved_revisions():
    # P10-30.0 and P10-35.0 as recorded in the source branch's prompt catalog.
    from pathlib import Path
    docs = Path(__file__).resolve().parents[1] / 'doc' / '提示词'
    assert SPLIT_ENTRY_INSTRUCTION in (docs / 'P10-30.0-快思考.md').read_text(encoding='utf-8')
    assert SPLIT_HANDOFF_INSTRUCTION in (docs / 'P10-35.0-快思考交接.md').read_text(encoding='utf-8')
    assert len(SPLIT_ENTRY_INSTRUCTION) == 6320
    assert sha256(SPLIT_ENTRY_INSTRUCTION.encode()).hexdigest() == 'b54062f0d6acbbb7d74ae79ba241322d35ea90a3e15b7040bce6005cb88b151c'
    assert len(SPLIT_HANDOFF_INSTRUCTION) == 1323
    assert sha256(SPLIT_HANDOFF_INSTRUCTION.encode()).hexdigest() == 'acc3ff669db8fc201d23ff96233c1b8434e7954975ff288b450fbe3744e8b0c3'


def test_handoff_scopes_inputs_and_uses_the_same_frozen_frames_and_budget():
    snapshot = {
        'lines': [{'i': n, 'evidence_ref': f'I{n}', 'text': f'原话{n}', 'at': -n,
                   'source': 'voice', 'p': f'P{n}'} for n in range(1, 5)],
        'state': {'state': 'completed', 'time_basis': '相对于入口的秒数', 'spoken': '已经交付的部分'},
        'environment': {'captured': -8, 'described_at': -16, 'description': '较早帧只有局部'},
        'environment_scene': {'版本': 6, ADDITIONS: [{'本批序号': n, '条目': f'言{n}'} for n in range(1, 5)]},
        'visual_field': {'本轮可供主认知核对的采样': ['2026-11-29T10:00:00+08:00']},
        'scene': '先前在讨论快递的投递结果。', 'media': [], 'evidence': [], 'scope': {},
        'events': [{'ref': 'E1', 'text': '相关的前问'}, {'ref': 'E2', 'text': '不相关的前问'}],
        'task_context': [{'ref': 'Q1', 'purpose': '核对包裹交付'}, {'ref': 'Q2', 'purpose': '另一项任务'}],
        'short_chat': {'allowed': True, 'recent': ['私人接续']},
        'waiting': {'allowed': True, 'levels': {'L1': {'max_chars': 6, 'expected_seconds': 2.6, 'samples': 20}}},
        'availability': {'image_available': True, 'memory': '本次入口未预先召回'}}
    entry = {'interaction': 'direct', 'control': 'keep', 'utterance_complete': 'complete',
             'items': [{'i': n, 'person': f'P{n}', 'certainty': 'tentative'} for n in range(1, 5)],
             'process_refs': ['I1'], 'pending_refs': [], 'decision_refs': ['I3', 'E1', 'Q1']}
    original = deepcopy((snapshot, entry))
    first = split_entry_text(snapshot)
    handoff = split_handoff_text(snapshot, entry)
    assert '"samples"' not in first and '私人接续' in first
    assert [r['text'] for r in block(handoff, '本次处理原话')] == ['原话1']
    assert [r['text'] for r in block(handoff, '本批引用的旁证')] == ['原话3']
    assert block(handoff, '本轮信封现场材料')[ADDITIONS] == [snapshot['environment_scene'][ADDITIONS][n] for n in [0, 2]]
    assert block(handoff, '第一步引用的现场记录') == [snapshot['events'][0]]
    assert block(handoff, '第一步引用的任务') == [snapshot['task_context'][0]]
    assert block(handoff, '有效观察') == snapshot['environment']
    assert block(handoff, '视觉观察与新采样') == snapshot['visual_field']
    assert block(handoff, '表达状态与时间依据')['spoken'] == '已经交付的部分'
    assert '私人接续' not in handoff and '原话4' not in handoff
    assert block(handoff, '交接许可与材料可用性')['waiting'] == {
        'allowed': True, 'levels': {'L1': {'expected_seconds': 2.6, 'max_chars': 6}}}
    assert (snapshot, entry) == original
    pending = split_handoff_text(snapshot, {**entry, 'pending_refs': ['I2']})
    accepted = block(pending, '第一步已采纳的结论')
    assert [item['i'] for item in accepted['items']] == [1, 2]
    assert '原话2' not in pending
    assert block(pending, '交接许可与材料可用性')['waiting'] == {'allowed': False}


def test_handoff_capabilities_distinguish_sample_metadata_and_visual_observation():
    request = ModelRequest(purpose='voice_jev_handoff', subject_state=SubjectState('s', '匠石', '判断'),
                           input_text='本次原话', system_extra=SPLIT_HANDOFF_INSTRUCTION)
    packet = {'visual_field': {'最新采样时间': '2026-11-29T10:00:00+08:00'}}
    gate = SimpleNamespace(mode='split')
    material = describe(bind_gate(request, gate, [{'source': 'voice'}], {'envelope': packet}))
    assert '语音转写' in material and '视觉采样及快慢看记录' in material
    assert '视觉观察文字' not in material and '请求未附画面像素' in material
    assert '主认知可使用的记忆与工具' in material
    packet['visual_field']['本帧所见'] = '有人举起手'
    assert '视觉观察文字' in describe(bind_gate(request, gate, [], {'envelope': packet}))


def test_main_image_requires_both_a_frame_and_a_host_that_accepts_pixels():
    for stored, configured in [(True, True), (True, False), (False, True), (False, False)]:
        snapshot = {'availability': {'image_available': stored}, 'environment': {'description': '桌面有一张纸'}}
        process = SimpleNamespace(vision=SimpleNamespace(config=SimpleNamespace(cognition_images=configured)))
        apply_split_image_policy(snapshot, process)
        assert snapshot['availability']['image_available'] == (stored and configured)
        assert snapshot['environment']['description'] == '桌面有一张纸'
