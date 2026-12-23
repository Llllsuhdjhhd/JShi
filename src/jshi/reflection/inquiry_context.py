"""Project only material frozen at the decision, never a later response or a live view."""
from __future__ import annotations

import re

from jshi.core.envelope import DELIVERY_CONTEXT_CHARS, DELIVERY_CONTEXT_TURNS

from .inquiry import timestamp, unpack


_LINE = re.compile(r'^(\d{1,5}秒前) ([^（）\n]{1,80})（([^）\n]{1,40})）：(.+)$')
_INTERNAL = re.compile(r'OBJ-[\w-]+|[0-9a-fA-F]{24,}|(?:input|pending|track)[:-][\w-]+')
_VISUAL = re.compile(r'^(\d{1,5}(?:\.\d+)?)秒前((?:（[^）\n]*）)*)：([^。\n]{1,180}。)')


def parse_dialogue(text):
    """Read only the shared conversation paragraph. Later blocks can contain control/task notes."""
    if not isinstance(text, str):
        return []
    lines = text.splitlines()
    if not lines or lines[0] != '【共享近期对话·原话与实际交付】':
        return []
    rows = []
    for line in lines[1:]:
        if line.lstrip().startswith('【'):
            break
        match = _LINE.fullmatch(line)
        if not match:
            continue
        ago, speaker, delivery, sentence = match.groups()
        if _INTERNAL.search(speaker):
            speaker = '归属待定'
        rows.append(dict(ago=ago, speaker=speaker, delivery=delivery, text=sentence))
    return rows


def _visual(envelope):
    # The quick look and the most recent frame need not refer to the same moment.
    # Retain the age attached to the description itself, never borrow the frame's age.
    scene = unpack(envelope.get('environment_scene'), {})
    notes = unpack(scene.get('视觉观察与新采样'), {}).get('慢看结果')
    if not isinstance(notes, str):
        return ''
    matches = [m for line in notes.splitlines() if (m := _VISUAL.match(line))
               and not _INTERNAL.search(m[3]) and '【' not in m[3]]
    if not matches:
        return ''
    latest = min(matches, key=lambda m: float(m[1]))
    # The visual observation cannot establish the current speaker's identity.
    older = '（较早依据）' if '较早依据' in latest[2] else ''
    return f'当时记录的视觉描述，人物归属未核实。采样时点的{latest[1]}秒前{older}，{latest[3]}'


def _target_text(task):
    target = task.get('target') or {}
    return (target.get('content') or target.get('text') or '').strip()


def _dialogue(envelope, task):
    rows = parse_dialogue(envelope.get('delivery_context'))
    selected, size = [], 0
    target = _target_text(task)
    for row in reversed(rows):
        if row['delivery'].startswith(('已生成但未确认播出', '未播')):
            continue
        if target and target in (row['text'].strip(), f"{row['speaker']}：{row['text']}".strip()):
            continue
        cost = sum(len(s) for s in row.values())
        if len(selected) >= DELIVERY_CONTEXT_TURNS or size + cost > DELIVERY_CONTEXT_CHARS:
            break
        size += cost
        selected.append(row)
    return selected[::-1], len(selected) < len(rows)


def matching_fact(row, facts):
    """Associate one ASR/text revision by its original input key and content, never proximity."""
    if row['event_type'] == 'external_input':
        return row
    if len(facts) != 1:
        return None
    fact = facts[0]
    entry = unpack(row['content'], {})
    ids = entry.get('input_ids') or [entry.get('input_id')]
    envelope = unpack(unpack(fact['content'], {}).get('envelope'), {})
    utterances = envelope.get('current_utterances') or []
    if (not isinstance(ids, list) or not ids or not ids[0] or fact['sequence'] <= row['sequence']
            or not isinstance(utterances, list)
            or len(utterances) != 1 or not isinstance(utterances[0], dict)
            or utterances[0].get('input_id') != ids[0] or utterances[0].get('text') != entry.get('text')
            or entry.get('session_id') and entry['session_id'] != envelope.get('session_id')):
        return None
    return fact


def frozen_input(task, details, row, policy):
    """Validate an exact input hit. The caller verifies the space, run and subject."""
    raw = unpack(row['content'], {})
    envelope = unpack(raw.get('envelope'), {})
    subject = row['subject_id']
    refs = unpack(row.get('source_ids'), [])
    if row['event_type'] == 'withdrawn' or policy.intersects(subject, [row['id'], refs, raw]):
        return [], dict(status='withdrawn')
    at, cutoff = timestamp(row.get('created_at')), timestamp(task.get('created'))
    text = raw.get('text')
    if not at or not cutoff or not isinstance(text, str) or not text.strip():
        return [], dict(status='missing')
    if (at > cutoff or row['event_type'] not in ('external_input', 'voice_scene_input',
            'voice_asr_revision', 'web_text_input') or (details.get('session_id') and envelope.get('session_id')
            and details['session_id'] != envelope['session_id'])):
        return [], dict(status='mismatch')
    speaker = task.get('object_id')
    if speaker and raw.get('object_status') == 'confirmed' and raw.get('object_id') != speaker:
        return [], dict(status='mismatch')
    utterances = envelope.get('current_utterances') or []
    if (not isinstance(utterances, list)
            or any(not isinstance(u, dict) or not isinstance(u.get('input_id', ''), str) for u in utterances)
            or any(not isinstance(ref, str) for ref in refs)):
        return [], dict(status='mismatch')
    members = [unpack(u.get('speaker'), {}).get('object_id') for u in utterances]
    if any(member is not None and not isinstance(member, str) for member in members):
        return [], dict(status='mismatch')
    mixed = len(members) > 1 and (not all(members) or len(set(members)) != 1)
    if speaker and not mixed and members and members[0] and members[0] != speaker:
        return [], dict(status='mismatch')
    forms = {text}
    if utterances and all(isinstance(u.get('text'), str) for u in utterances):
        if not mixed:
            forms.add('\n'.join(u['text'] for u in utterances))
    given = details.get('input_text')
    if given and (not isinstance(given, str) or given not in forms and not (
            details.get('input_truncated') and any(form.startswith(given) for form in forms))):
        return [], dict(status='mismatch')
    fields = dict(status='linked', input_text=text, input_at=at, mixed_speakers=mixed,
                  dialogue=[], dialogue_cut=False, scene='')
    sources = [row['id'], *refs]
    if row['event_type'] != 'external_input':
        return sources, fields
    delivery_ids = envelope.get('delivery_source_ids') or []
    if not isinstance(delivery_ids, (list, tuple)) or any(not isinstance(i, str) or not i for i in delivery_ids):
        return [], dict(status='mismatch')
    sources.extend(u['input_id'] for u in utterances if u.get('input_id'))
    # Old notes contain no per-turn IDs. A withdrawal could affect one of those sentences.
    withdrawn = bool(policy.refs.get(subject))
    if delivery_ids or not withdrawn:
        fields['dialogue'], fields['dialogue_cut'] = _dialogue(envelope, task)
        sources.extend(delivery_ids)
    elif envelope.get('delivery_context'):
        fields['dialogue_cut'] = True
    if not withdrawn:
        fields['scene'] = _visual(envelope)
        if fields['scene'] and isinstance(envelope.get('visual_snapshot_id'), str) and envelope['visual_snapshot_id']:
            sources.append(envelope['visual_snapshot_id'])
    if policy.intersects(subject, sources):
        return [], dict(status='withdrawn')
    return list(dict.fromkeys(sources)), fields
