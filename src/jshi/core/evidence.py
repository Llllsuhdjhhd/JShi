"""Small durable facts. No inference, model calls or copies of entire diagnostic payloads."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .data_space import context_for

SPLIT_EVENTS = frozenset({'voice_jev_diagnostics', 'voice_turn_diagnostics', 'text_jev_diagnostics'})
_GATE_KEYS = ('session_id', 'input_id', 'input_ids', 'prompt_activity_id', 'activity_id',
              'decision_refs', 'process_refs', 'pending_refs', 'route', 'entry_route', 'front_choice',
              'control', 'control_applied', 'silent_operation', 'interaction', 'gate_route',
              'fallback_to_main', 'timed_out', 'failure_kind', 'failure_stage', 'judged',
              'stale_causes', 'source_versions', 'entry_playback', 'situation_read_version',
              'early_status', 'entry_started_at_ms',
              'shared_scene_revision', 'visual_snapshot_id', 'visual_field_anchor',
              'direct_reply', 'waiting_reply', 'utterance_complete')


def origin(path):
    context = context_for(path)
    if context is None:
        return {}
    context.assert_writable(path)
    return {'space_id': context.space_id, 'run_id': context.run_id,
            'run_purpose': context.run_purpose}


def _gate_receipt(row):
    receipt = {k: row[k] for k in _GATE_KEYS if k in row}
    for key in ('decision_reason', 'early_interrupted', 'work_target', 'work_playback'):
        if key in row:
            receipt[key] = row[key]
    if row.get('items'):
        receipt['items'] = [
            {k: item[k] for k in ('n','speaker_pick','speaker_level','to_jiangshi','relevance') if k in item}
            for item in row['items'] if isinstance(item, dict)]
    if row.get('model_error') and not receipt.get('failure_kind'):
        receipt['failure_kind'] = 'unclassified'
    return receipt


def compact_input(content):
    """Keep the original speaker, input, and scene. Do not duplicate embedded gate diagnostics."""
    envelope = content.get('envelope')
    if not isinstance(envelope, dict) or not envelope.get('jev_calls'):
        return content
    calls = [_gate_receipt(item) for item in envelope['jev_calls'] if isinstance(item, dict)]
    return {**content, 'envelope': {**envelope, 'jev_calls': calls}}


def split_record(root: Path, record):
    """Keep the existing event name and ID for legacy readers. The large payload is optional."""
    from .diagnostics import append_diagnostic
    row = record.content
    event = record.event_type
    if event == 'voice_turn_diagnostics':
        receipt = {key: row[key] for key in ('activity_id', 'session_id') if key in row}
        # The player snapshot can belong to a waiting cue or the previous turn.
        receipt['reply_id'] = row.get('turn_reply_id')
        receipt['response_mode'] = row.get('response_mode')
        tool = row.get('tool') or {}
        receipt['task_ids'] = list(tool.get('selected_tool_ids') or ())
        envelope = row.get('input') or {}
        if isinstance(envelope, dict):
            receipt['input_ids'] = list(dict.fromkeys(
                [x for x in (envelope.get('input_id'),) if x] +
                [u['input_id'] for u in (envelope.get('current_utterances') or ())
                 if isinstance(u, dict) and u.get('input_id')]))
    else:
        receipt = _gate_receipt(row)
        if event == 'text_jev_diagnostics' and 'input' in row:
            # A failed or direct gate may be the only durable record of this input.
            receipt['input'] = row['input']
    receipt['receipt_version'] = 1
    receipt['record_id'] = record.id
    try:
        append_diagnostic(root / 'diagnostics' / (event + '.jsonl'),
                          {**row, 'subject_id': record.subject_id, 'record_id': record.id,
                           'observed_at': record.created_at.isoformat(), 'event_type': event},
                          subject_id=record.subject_id)
    except (OSError, ValueError, TypeError):
        logging.getLogger(__name__).exception("Skipped optional %s payload", event)
    return receipt


def capability_rows(db, subject, refs):
    if not refs:
        return []
    # json_each keeps the number of SQL parameters constant, including long scenes.
    return [json.loads(row[0]) for row in db.execute("""
        SELECT payload FROM capability_receipts WHERE id IN (
          SELECT record FROM capability_refs WHERE subject=? AND ref IN (SELECT value FROM json_each(?))
        ) ORDER BY id DESC LIMIT 32
    """, (subject, json.dumps(list(refs))))]


def save_capability(db, payload):
    db.execute("CREATE TABLE IF NOT EXISTS capability_receipts(id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS capability_refs(
        subject TEXT, ref TEXT, record INTEGER, PRIMARY KEY(subject,ref,record)) WITHOUT ROWID""")
    row_id = db.execute('INSERT INTO capability_receipts(payload) VALUES(?)',
                        (json.dumps(payload, ensure_ascii=False),)).lastrowid
    refs = {payload['activity_id'], *payload.get('source_refs', ())}
    db.executemany("INSERT INTO capability_refs VALUES (?,?,?)",
                   ((payload['subject_id'], ref, row_id) for ref in refs if ref))
