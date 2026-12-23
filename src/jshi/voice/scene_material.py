"""Model-facing dialogue first; detailed identity evidence has a separate budget."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
import re


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')))


def spatial_comparison(observation):
    """Describe the vision module's comparison at this observation's capture time."""
    field = observation.get('field') or {}
    relation = {'same':'可接上原场', 'new':'已换到另一现场', 'uncertain':'两次取景关系待核'}.get(field.get('scene_relation'))
    previous = field.get('previous_frame')
    if not relation or not previous or previous == observation['frame']:
        return {}
    evidence = {'与先前取景':relation}
    if reason := observation.get('change_reason'):
        evidence['比较依据'] = reason[:220]
    if field.get('scene_relation') == 'same' and field.get('observer_motion') and field.get('observer_basis'):
        evidence['观察位置'] = field['observer_motion'] + '：' + field['observer_basis'][:160]
    return evidence


def place_clue(observation):
    """Carry the name's source and certainty alongside the current visual observation."""
    experience = observation.get('environment_experience') or {}
    status, name = experience.get('status'), experience.get('place')
    if name and status in ('reported','consistent','candidate'):
        if status=='candidate':
            basis = experience.get('basis') or '本帧布局与过去见过的地点相似'
            text = f'{basis}，地点可能是{name}，待核实。'
        elif status=='reported':
            text = f'当时有人说明这里是{name}。'
        else:
            text = f'本次连续观察与已说明的地点{name}相符。'
        references = experience.get('references') or ()
        if references:
            first = references[0]
            if first.get('observation'):
                text += f'当时的地点原话：“{first["observation"][:120]}”。'
            if first.get('feature') and first.get('feature_source')=='visual':
                text += f'同次独立取景见到“{first["feature"][:100]}”。'
            return text, tuple(ref for key in ('observation_source','visual_source') if (ref:=first.get(key)))
        return text, ()
    return experience.get('familiarity') or '', ()


def audio_delivery_evidence(record):
    """Only measured packet/ASR clocks establish delayed delivery, never sample time.

    The interval ends at recognition arrival, not at the current model call. A
    later read of this material must not turn processing time into speech age.
    """
    timing = record.get('asr_timing') or {}
    end, arrival = timing.get('_audio_end_received_mono'), timing.get('_asr_return_mono')
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (end, arrival)):
        return {}
    if arrival - end < 1:
        return {}  # Includes inconsistent clocks; missing evidence is not a zero delay.
    return {'recognition_delay_seconds': round(arrival - end)}


def dialogue_row(payload):
    keys = ('ref', 'p', 'text', 'at', 'basis', 'status', 'track', 'entry_status', 'entry_interaction', 'targets',
            'scope', 'corrected_events', 'environment', 'kind', 'source', 'audio_delivery', '取景比较', '空间熟悉线索')
    row = {k: deepcopy(payload[k]) for k in keys if k in payload}
    judgment = payload.get('judgment') or {}
    if judgment:
        row['identity'] = {k: judgment[k] for k in ('person', 'certainty') if k in judgment}
    row = mark_evidence_role(row)
    return row


def mark_evidence_role(row):
    """Label provenance, never infer addressee or acoustic identity from text."""
    row = deepcopy(row)
    if row.get('kind') == 'visual_observation':
        row['evidence_role'] = 'visual_observation'
    elif row.get('kind') == 'understanding_update':
        row['evidence_role'] = 'interpretation'
    elif row.get('p', row.get('who', row.get('speaker'))) == '匠石':
        row['evidence_role'] = 'self_output'
    elif row.get('text') and (row.get('p') or row.get('speaker') or row.get('who')):
        row['evidence_role'] = 'external_input'
    return row


def identity_evidence(payload):
    """One compact comparison; never repeat synthetic short-audio candidates."""
    voice = payload.get('voice') or {}
    result = {'voice': {k: voice[k] for k in ('pick', 'strength') if k in voice}} if voice else {}
    joint = payload.get('joint_evidence') or {}
    if joint:
        result['joint'] = {k: joint[k] for k in ('state', 'voice_reliable', 'mlp_high', 'mlp_priority') if k in joint}
    candidates = []
    for item in payload.get('candidates', ()):
        from .jev_material import support_evidence
        candidates.append(support_evidence(item))
    if candidates:
        result['candidates'] = candidates
    why = (payload.get('judgment') or {}).get('why')
    if why:
        result['entry_reason'] = why
    if payload.get('short_voice_hint'):
        result['short_audio'] = '同句重复拼接，仅辅助比较，不增加独立证据'
    return result


MAIN_SCENE_REFERENCE_CHARS = 1200


def recent_scene_blocks(main_scene, cap=MAIN_SCENE_REFERENCE_CHARS):
    """Only recent references, never resurrect an old question as today's task."""
    blocks = re.split(r'\n(?=B\d+(?:\[|\s))', main_scene.strip()) if main_scene.strip() else []
    kept, size = [], 0
    for block in reversed(blocks):
        age = re.match(r'B\d+\[([^]]+)\]', block)
        if not age:
            continue  # Undated persona/standing material is not a recent event.
        if age:
            label = age[1]
            minutes = re.fullmatch(r'(\d+)分钟前', label)
            if not ('秒前' in label or label in {'刚才', '现在'} or minutes):
                continue
        block = re.sub(r'^B\d+(?=\[)', '', block)
        from jshi.core.scene_text import observation_text
        block = observation_text(block)
        cost = len(block) + int(bool(kept))  # The join below also inserts a newline.
        if size + cost <= cap:
            kept.insert(0, block)
            size += cost
    return '\n'.join(kept), len(blocks) - len(kept)
