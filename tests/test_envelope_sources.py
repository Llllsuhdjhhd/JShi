"""Pin the handoff facts independently of the decision made by the next module."""
from types import SimpleNamespace

import pytest

from jshi.core import envelope_sources as sources
from jshi.core.envelope import InputEnvelope, InputPart, SceneUtterance, SpeakerEvidence


@pytest.mark.parametrize('typed', [False, True])
def test_judge_and_main_preserve_different_batch_bounds(typed):
    person = SpeakerEvidence('track', 'person', method='user_selected' if typed else 'voiceprint_match')
    current = (SceneUtterance('先', person, 20, 100), SceneUtterance('后', person, 10, 50, overlap=True))
    text = (InputPart('text', '先 后'),)
    judge_parts = text if typed else (*text, InputPart('audio', reference='session:s:20-50', media_type='audio/pcm'))
    main_parts = text if typed else (*text, InputPart('audio', reference='session:s:20-100', media_type='audio/pcm'))
    judge = sources.judging_envelope('s', current, person, '先 后')
    assert judge == InputEnvelope('s', 'web_text' if typed else 'voice', judge_parts, person,
                                  input_id=judge.input_id, current_utterances=current)
    calls = ({'route': 'main'},)
    main = sources.speech_envelope('s', current, current, person, '先 后', calls)
    assert main == InputEnvelope('s', 'web_text' if typed else 'microphone', main_parts, person,
                                 input_id=main.input_id, start_ms=10, end_ms=100, overlap=True,
                                 voice_delivery=typed, utterances=current, current_utterances=current,
                                 jev_calls=calls)


def test_typed_hosts_keep_their_own_delivery_context():
    person = SpeakerEvidence('typed', 'person', method='user_selected')
    u = SceneUtterance('你好', person, 10, 10, input_id='typed-line')
    parts = (InputPart('text', '你好'),)
    assert sources.typed_envelope('s', u.text, person, utterance=u, scene=[u]) == InputEnvelope(
        's', 'web_text', parts, person, input_id='typed-line', start_ms=10, end_ms=10,
        utterances=(u,), current_utterances=(u,), deferred_interrupt=True)
    timing = {'received_mono': 5}
    page = sources.typed_envelope('page', u.text, person, entry_timing=timing, screen_avatar=True)
    assert page == InputEnvelope('page', 'web_text', parts, person, input_id=page.input_id,
                                 entry_timing=timing, screen_avatar=True)


def test_visual_observation_keeps_frame_identity_and_two_clocks():
    envelope = sources.visual_envelope({'description': '挥手', 'frame': 'frame1', 'id': 'obs1',
                                         'captured': 1.25}, received_at_ms=4090)
    speaker = SpeakerEvidence('environment', 'input:' + envelope.input_id, '环境观察', method='visual_scene')
    text = '【环境观察变化或观察结果，不是人物发言】\n挥手'
    observation = SceneUtterance(text, speaker, 0, 0, input_id=envelope.input_id,
                                 received_at_ms=4090, recorded_start_at_ms=1250,
                                 recorded_end_at_ms=1250, identity_note='视觉观察，不是人物发言')
    assert envelope == InputEnvelope('visual-environment', 'visual_environment', (
        InputPart('text', text), InputPart('image', reference='frame1', media_type='image/jpeg')),
        speaker, input_id=envelope.input_id, current_utterances=(observation,),
        visual_snapshot_id='obs1', deferred_interrupt=True)


@pytest.mark.parametrize('fallback', [False, True])
def test_tool_recipient_and_result_references(fallback):
    person = SpeakerEvidence('tool-recipient', 'p', '甲', 'recognized', 'tool_recipient')
    if fallback:
        env = sources.tool_envelope('s', person, note=sources.DEFAULT_TOOL_NOTE)
        text = '工具事项有新的状态或结果。依据本轮工具材料决定交代结果、必要询问或暂缓；不是用户重新提出请求。'
        assert env == InputEnvelope('s', 'tool_event', (InputPart('text', text),), person, input_id=env.input_id)
    else:
        env = sources.tool_envelope('s', person, ['task'], mode='initiative', wake_context='唤起',
                                    delivery_context='交付', voice_delivery=True)
        assert env == InputEnvelope('s', 'tool_event', (InputPart('text', '工具事项有新的结果，不是人物新发言。'),),
                                    person, input_id=env.input_id, tool_event_ids=('task',),
                                    cognition_mode='initiative', wake_context='唤起',
                                    delivery_context='交付', voice_delivery=True)


@pytest.mark.parametrize('contact', [None, SimpleNamespace(snapshot='observed')])
def test_initiative_has_no_speech_and_freezes_only_a_bound_snapshot(contact):
    env = sources.initiative_envelope('s', 'stone', contact=contact, wake_context='观察',
                                      delivery_context='交付', screen_avatar=True)
    assert env == InputEnvelope('s', 'initiative', (), SpeakerEvidence('initiative', 'scene:stone', '现场',
                                method='voice_scene'), input_id=env.input_id, cognition_mode='initiative',
                                visual_context_fixed=bool(contact), visual_snapshot_id='observed' if contact else '',
                                delivery_context='交付', wake_context='观察', screen_avatar=True)
