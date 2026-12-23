"""Construct input facts at the handoff; scheduling and routing stay with the host."""
from dataclasses import replace

from .envelope import InputEnvelope, InputPart, SceneUtterance, SpeakerEvidence


HOST_TOOL_NOTE = '工具事项有新的结果，不是人物新发言。'
DEFAULT_TOOL_NOTE = '工具事项有新的状态或结果。依据本轮工具材料决定交代结果、必要询问或暂缓；不是用户重新提出请求。'


def _audio_part(session_id, start_ms, end_ms):
    return InputPart('audio', reference=f'session:{session_id}:{start_ms}-{end_ms}', media_type='audio/pcm')


def judging_envelope(session_id, current, speaker, text):
    typed = bool(current) and all(u.speaker.method == 'user_selected' for u in current)
    parts = (InputPart('text', text),)
    if current and not typed:
        parts += (_audio_part(session_id, current[0].start_ms, current[-1].end_ms),)
    return InputEnvelope(session_id, 'web_text' if typed else 'voice', parts, speaker,
                         current_utterances=tuple(current))


def speech_envelope(session_id, current, scene, speaker, text, jev_calls):
    typed = all(u.speaker.method == 'user_selected' for u in current)
    end = max(u.end_ms for u in current)
    parts = (InputPart('text', text),)
    if not typed:
        parts += (_audio_part(session_id, current[0].start_ms, end),)
    return InputEnvelope(session_id, 'web_text' if typed else 'microphone', parts, speaker,
                         start_ms=min(u.start_ms for u in current), end_ms=end,
                         overlap=any(u.overlap for u in current), voice_delivery=typed,
                         utterances=tuple(scene), current_utterances=tuple(current), jev_calls=jev_calls)


def typed_envelope(session_id, text, speaker, *, utterance=None, scene=(), screen_avatar=False,
                   entry_timing=None):
    parts = (InputPart('text', text),)
    if utterance is None:
        return InputEnvelope(session_id, 'web_text', parts, speaker, screen_avatar=screen_avatar,
                             entry_timing=entry_timing or {})
    return InputEnvelope(session_id, 'web_text', parts, speaker, input_id=utterance.input_id,
                         start_ms=utterance.start_ms, end_ms=utterance.end_ms, utterances=tuple(scene),
                         current_utterances=(utterance,), deferred_interrupt=True)


def visual_envelope(environment, *, received_at_ms):
    parts = (InputPart('text', '【环境观察变化或观察结果，不是人物发言】\n' + environment['description']),
             InputPart('image', reference=environment['frame'], media_type='image/jpeg'))
    envelope = InputEnvelope('visual-environment', 'visual_environment', parts,
                             SpeakerEvidence('environment', label='环境观察', method='visual_scene'),
                             visual_snapshot_id=environment['id'], deferred_interrupt=True)
    captured = environment['captured'] * 1000
    observation = SceneUtterance(envelope.text, envelope.speaker, 0, 0, input_id=envelope.input_id,
                                 received_at_ms=received_at_ms, recorded_start_at_ms=captured,
                                 recorded_end_at_ms=captured, identity_note='视觉观察，不是人物发言')
    return replace(envelope, current_utterances=(observation,))


def tool_envelope(session_id, recipient, ids=(), *, note=HOST_TOOL_NOTE, mode='conversation',
                  wake_context='', delivery_context='', delivery_source_ids=(), voice_delivery=False, screen_avatar=False):
    return InputEnvelope(session_id, 'tool_event', (InputPart('text', note),), recipient,
                         tool_event_ids=tuple(ids), cognition_mode=mode, wake_context=wake_context,
                         delivery_context=delivery_context, delivery_source_ids=tuple(delivery_source_ids), voice_delivery=voice_delivery,
                         screen_avatar=screen_avatar)


def initiative_envelope(session_id, subject_id, *, contact, wake_context, delivery_context,
                        delivery_source_ids=(), voice_delivery=False, screen_avatar=False):
    speaker = SpeakerEvidence('initiative', 'scene:' + subject_id, '现场', 'unknown', 'voice_scene')
    return InputEnvelope(session_id, 'initiative', (), speaker, cognition_mode='initiative',
                         visual_snapshot_id=contact.snapshot if contact else '',
                         visual_field_anchor=getattr(contact, 'review_anchor', ''),
                         visual_context_fixed=bool(contact), wake_context=wake_context,
                         delivery_context=delivery_context, delivery_source_ids=tuple(delivery_source_ids), voice_delivery=voice_delivery,
                         screen_avatar=screen_avatar)
