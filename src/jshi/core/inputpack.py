"""All producers yield text and optional media before the shared JEV entry."""
from dataclasses import asdict, replace
from .envelope import InputPart


def pack_input(envelope, vision=None, subject_id='', *, observation=None):
    if envelope.visual_snapshot_id or envelope.visual_context_fixed:
        return envelope
    anchor = ''
    if observation is None and vision:
        read_pair = getattr(vision.store, 'input_observation', None)
        if read_pair:
            observation, anchor = read_pair(subject_id)
        else:
            observation = vision.store.latest_completed(subject_id)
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
        field, _ = jev_field(vision, subject_id, anchor, label=label)
        if field:
            data['visual_field'] = field
    return data
