"""All producers yield text and optional media before the shared JEV entry."""
from copy import deepcopy
from dataclasses import asdict, replace
from .envelope import InputPart


def pack_input(envelope, vision=None, subject_id='', *, observation=None, contact_snapshots=()):
    if envelope.visual_snapshot_id or envelope.visual_context_fixed:
        return envelope
    anchor = ''
    frames = ()
    if observation is None and vision:
        read_pair = getattr(vision.store, 'input_observation', None)
        speech = getattr(vision.store, 'speech_observation', None)
        if speech and envelope.source in ('voice', 'microphone', 'web_text'):
            starts = (u.recorded_start_at_ms / 1000 for u in envelope.current_utterances if u.recorded_start_at_ms)
            observation, anchor, frames = speech(subject_id, contact_snapshots, min(starts, default=None))
            if envelope.source == 'web_text':
                frames = frames[-1:]  # A keystroke has no speech span. Bind its latest available sample.
        elif read_pair:
            observation, anchor = read_pair(subject_id)
        else:
            observation = vision.store.latest_completed(subject_id)
    if frames:
        parts = tuple(p for p in envelope.parts if p.kind != 'image')
        return replace(envelope, parts=parts + tuple(InputPart('image', reference=frame, media_type='image/jpeg')
                                                     for frame, _ in frames), visual_frames=frames,
                       visual_field_anchor=anchor, visual_context_fixed=True,
                       visual_snapshot_id=observation['id'] if observation else '')
    if not observation:
        return replace(envelope, visual_context_fixed=True, visual_field_anchor=anchor) if vision else envelope
    parts = tuple(p for p in envelope.parts if p.kind != 'image')
    if observation['image_available']:
        parts += (InputPart('image', reference=observation['frame'], media_type='image/jpeg'),)
    return replace(envelope, parts=parts, visual_snapshot_id=observation['id'], visual_field_anchor=anchor or observation['frame'])


def packet(envelope, vision=None, subject_id='', *, label=None):
    # Historical scene and prior JEV calls have their own bounded context channel.
    # Do not resend them as part of every current multimodal packet.
    # Image references in the shared envelope remain available to main cognition.
    # JEV consumes the visual background as text, including on a stale/empty field.
    data = {'input_id':envelope.input_id, 'source':envelope.source,
            'parts':[asdict(p) for p in envelope.parts if p.kind != 'image'], 'speaker':asdict(envelope.speaker),
            'start_ms':envelope.start_ms, 'end_ms':envelope.end_ms,
            'times':[{'input_id':u.input_id,'start_ms':u.start_ms,'end_ms':u.end_ms,
                      'captured_start_ms':u.recorded_start_at_ms,'captured_end_ms':u.recorded_end_at_ms,
                      'received_ms':u.received_at_ms} for u in envelope.current_utterances]}
    if envelope.environment_scene:
        data['environment_scene'] = envelope.environment_inputs()
    if vision and envelope.visual_snapshot_id:
        data['environment'] = vision.store.snapshot(envelope.visual_snapshot_id, subject_id)
        if data['environment']:
            data['environment'] = {k:v for k,v in data['environment'].items() if k != 'field'}
            if getattr(vision.config, 'face_enabled', None) is False:
                data['environment']['analysis'] = [a for a in data['environment'].get('analysis', ())
                    if a.get('module') not in {'face', 'face_review'}]
    if vision:
        from jshi.vision.jev_field import jev_field
        anchor = envelope.visual_field_anchor or (data.get('environment') or {}).get('frame')
        if envelope.environment_scene:
            field = deepcopy(envelope.environment_scene.get('视觉观察与新采样', {}))
        else:
            field, _ = jev_field(vision, subject_id, anchor, label=label)
        if field:
            data['visual_field'] = field
        if envelope.visual_frames:
            from jshi.vision.contact_sheet import sample_time
            data.setdefault('visual_field', {})['本轮可供主认知核对的采样'] = [
                sample_time(at) for _, at in envelope.visual_frames]
            data['handoff_image_available'] = True
    return data
