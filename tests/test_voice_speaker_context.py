import asyncio
from dataclasses import replace
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.core.main_input import make_input
from jshi.subject.scene_writing import _scene_turn
from jshi.voice.dialogue import VoiceDialogue
from jshi.voice.jev import BatchItem
from tests.test_voice import FakeCloud, process


def test_tentative_speaker_keeps_uncertainty_in_scene_dialogue_and_fast_handoff(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            speaker = SpeakerEvidence('mic', 'lux-id', 'lux', 'provisional', 'jev_attribution')
            line = SceneUtterance('你来看一下。', speaker, 0, 900, input_id='side', received_at_ms=time()*1000)
            c._capture_jev_inputs([line])
            process.note_entry_background('stone', line)
            label = '待核声音（可能为lux）'
            assert f'{label}：{line.text}（未触发回应）' in process.pending_scene.render('stone')
            assert c.batch_text([line]) == f'{label}：{line.text}'
            note = c.dialogue.delivery_fields('stone')
            assert f'{label}（收到的原话）：{line.text}' in note['delivery_context']
            assert note['delivery_source_ids'] == ('side',)
            assert c.dialogue.state['inputs'][0]['who'] == 'lux'

            # A review of this exact line may establish the speaker later.
            c._capture_jev_inputs([replace(line, speaker=replace(speaker, status='recognized'))])
            row, = c.dialogue.recent('stone')
            assert (row['who'], row['at'], row['text']) == ('lux', line.received_at_ms, line.text)
        finally:
            await c.close()
    asyncio.run(run())


def test_reversible_identity_link_projects_over_tentative_source(tmp_path):
    path = tmp_path / 'recent.json'
    dialogue = VoiceDialogue(path)
    dialogue.input('stone', 'a', '一句', '乙', actor_id='b', speaker_status='provisional')
    dialogue.input('stone', 'b', '另一句', '乙', actor_id='b')
    dialogue.link_inputs('stone', ['a'], 'a', '甲', link_id='one')
    assert [r['who'] for r in dialogue.recent('stone')] == ['甲', '乙']
    dialogue = VoiceDialogue(path)
    dialogue.link_inputs('stone', ['a'], 'a', '甲', link_id='one', active=False)
    assert [r['who'] for r in dialogue.recent('stone')] == ['待核声音（可能为乙）', '乙']


def test_scene_turn_retains_line_specific_certainty_without_changing_quotes():
    turn = SimpleNamespace(audio_delivery=True, input_items=(
        make_input('u1', 'b', '乙', '我问的是甲。', source='audio', level='可能'),
        make_input('u2', 'b', '乙', '在那边。', source='audio', level='确定')))
    assert _scene_turn(turn, '现场') == '待核声音（可能为乙）：我问的是甲。\n乙：在那边。'


def test_unaddressed_line_does_not_override_acoustic_confirmation(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            c.candidate_cache['clip'] = [{'object_id': 'lux-id', 'label': 'lux', 'score': .16, 'source': 'voiceprint'}]
            c.input_records['clip'] = {'personal_classifier': {'ranking': [
                {'object_id': 'lux-id', 'label': 'lux', 'score': .999, 'verified': False}]}}
            line = SceneUtterance('厨房的灯还开着。', c.identities.unassigned, 0, 1000, input_id='clip')
            item = BatchItem(1, to_jiangshi='no', speaker_pick=c.assign_code('lux-id', 'lux'),
                             speaker_level='可能', speaker_reason='旁人在交谈。')
            final, = c._apply_attribution([line], [item])
            assert final.speaker.method == 'score_confirmation' and final.speaker.status == 'recognized'
            process.note_entry_background('stone', final)
            assert 'lux：厨房的灯还开着。（未触发回应）' in process.pending_scene.render('stone')
        finally:
            await c.close()
    asyncio.run(run())
