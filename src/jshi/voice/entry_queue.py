"""Bounded entry batches; a scheduling hint never decides whether to respond."""
import json
import re
from time import monotonic


def addressed(group, names=('匠石',)):
    if group.get('collection_trigger') == 'active_control':
        return True
    return any(re.match(r'^\s*(?:' + '|'.join(re.escape(n) for n in names if n) + r')[，,：:\s！？!?]', u.text)
               for u in group['current'])


def take_group(pending, *, names=('匠石',), now=None, max_rows=6, max_chars=1200):
    """Prioritize a named call, retaining queued predecessors from the same voice.

    Eight-second aging prevents indefinite postponement. Inputs are never dropped;
    queued accounting moves with each whole group, including duplicate revisions.
    """
    now = monotonic() if now is None else now
    groups = list(pending)
    selected = 0
    if now - groups[0].get('queued_at', now) < 8:
        selected = next((i for i, g in enumerate(groups) if addressed(g, names)), 0)
    tracks = {u.speaker.track_id for u in groups[selected]['current'] if u.speaker.track_id}
    # Do not move a follow-up ahead of its own unjudged premise.
    selected = next((i for i, g in enumerate(groups[:selected])
                     if any(u.speaker.track_id in tracks for u in g['current'])), selected)
    first = groups.pop(selected)
    chosen = [first]
    count = len(first['current'])
    chars = sum(len(u.text) for u in first['current'])
    # An urgent batch stays small; unrelated backlog is handled by the next batch.
    urgent = addressed(first, names)
    tracks = {u.speaker.track_id for u in first['current'] if u.speaker.track_id}
    while groups and count + len(groups[0]['current']) <= max_rows:
        if urgent and not any(u.speaker.track_id in tracks for u in groups[0]['current']):
            break  # A same-voice correction must stay with its named premise.
        size = sum(len(u.text) for u in groups[0]['current'])
        if chars + size > max_chars:
            break
        more = groups.pop(0)
        chosen.append(more)
        count += len(more['current'])
        chars += size
        if addressed(more, names):
            break
    pending.clear()
    pending.extend(groups)
    result = dict(first)
    # Enqueue clocks belong to queue entries, not mutable input records: the same
    # input can return with revised text long after its first judgment finished.
    clocks = {}
    for group in chosen:
        saved = group.get('queued_at_by_input', {})
        for utterance in group['current']:
            stamp = saved.get(utterance.input_id, group.get('queued_at'))
            if stamp is not None:
                clocks[utterance.input_id] = min(clocks.get(utterance.input_id, stamp), stamp)
    result['queued_at_by_input'] = clocks
    result['queued'] = sum(g['queued'] for g in chosen)
    result['current'] = sorted((u for g in chosen for u in g['current']), key=lambda u: (u.start_ms, u.end_ms))
    last = next((g for g in reversed(chosen) if g['collection_trigger'] == 'active_control'), chosen[-1])
    result.update(track_id=last['track_id'], collection_trigger=last['collection_trigger'],
                  expression_complete=last['expression_complete'])
    return result


def remember_fragment(row, state, record, *, pending, single):
    """Only a judged, unanswered fragment may re-enter on immediately adjacent speech."""
    previous = state.pop('asr_fragment', None)
    trigger = record.get('collection_trigger', 'ready')
    recheck = trigger == 'silence_recheck' and previous and previous['version'] == state.get('revision_version', 0)
    if (not record.get('judged') or record.get('control') == 'stop'
            or (trigger != 'ready' and not recheck)
            or record.get('utterance_complete') not in {'incomplete', 'uncertain'}
            or record.get('stale_causes') or record.get('failure_kind') or record.get('timed_out')
            or record.get('model_error') or record.get('work_error')
            or row.input_id in record.get('linked_input_ids', {})):
        return
    # A very short, undecided background line can be the start of a question.
    # It does not become pending work, trigger a recheck or gain a speaker.
    size = sum(c.isalnum() for c in row.text)
    if row.text.rstrip().endswith(('?', '？', '!', '！')):
        return
    if record.get('route') == 'background' and single:
        if not 2 <= size <= 6:
            return
    elif record.get('route') != 'wait' or not pending or not 1 <= size <= 16:
        return
    state['asr_fragment'] = {'version': state.get('revision_version', 0),
                             'gap_ms': 1200 if record.get('route') == 'background' else 2000}


def _provider_track(source):
    try:
        note = json.loads(source.identity_note or '{}')
    except (ValueError, TypeError):
        return ''
    evidence = note.get('provider_evidence') if isinstance(note, dict) else None
    if (not isinstance(evidence, dict) or evidence.get('overlap')
            or note.get('speaker_conflict') or note.get('local_overlap_ranges')):
        return ''
    return evidence.get('track', '')


def compatible_speakers(rows):
    # Do not bridge two different identified voices through an unknown one.
    return len({u.speaker.object_id for u in rows if u.speaker.object_id
                and u.speaker.status in {'recognized', 'confirmed', 'introduced'}}) <= 1


def _continuous(left, right, a, b, max_gap):
    """Provider tracks can group adjacent rows for review, never transfer identity."""
    if (not a or not b or a.overlap or b.overlap or left.overlap or right.overlap
            or a.audio_kind != 'original' or b.audio_kind != 'original'
            or a.replaces or b.replaces or a.replaces_input_ids or b.replaces_input_ids
            or left.speaker.method in {'visual_scene', 'user_selected'}
            or right.speaker.method in {'visual_scene', 'user_selected'}):
        return False
    # Alignment may trim silence on one side only. Compare word clocks when
    # available and never depend on model response time to infer a pause.
    gap = (b.words[0].start_ms if b.words else b.start_ms) - (a.words[-1].end_ms if a.words else a.end_ms)
    if a.end_ms > b.start_ms or not 0 <= gap <= max_gap:
        return False
    if a.voiceprint_id and b.voiceprint_id:
        return a.voiceprint_id == b.voiceprint_id
    if a.speaker_cluster_id and b.speaker_cluster_id:
        return a.speaker_cluster_id == b.speaker_cluster_id
    track = _provider_track(a)
    return bool(a.words and b.words and track and track == _provider_track(b))


def continuation_prefix(current, scene, records, handled, played_at=None):
    """Re-present only a contiguous, unconsumed suffix, retaining independent IDs."""
    first = current[0]
    rows = tuple(scene)
    index = next((i for i, u in enumerate(rows) if u.input_id == first.input_id), 0)
    result = []
    chars = sum(len(u.text) for u in current)
    for previous in reversed(rows[:index]):
        iid = previous.input_id
        state = records.get(iid, {})
        next_state = records.get(first.input_id, {})
        chars += len(previous.text)
        mark = state.get('asr_fragment')
        if (not mark or len(result) + len(current) >= 6 or chars > 1200
                or mark['version'] != state.get('revision_version', 0)
                or not compatible_speakers((previous, *result, current[0]))
                or state.get('input_generation') != next_state.get('input_generation')
                or played_at and (previous.received_at_ms is None or played_at > previous.received_at_ms)
                or handled(iid)
                or not _continuous(previous, first, state.get('transcript'), next_state.get('transcript'), mark['gap_ms'])):
            break
        result.insert(0, previous)
        first = previous
    return result
