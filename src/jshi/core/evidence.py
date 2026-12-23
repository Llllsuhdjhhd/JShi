"""Small durable facts. No inference, model calls or copies of entire diagnostic payloads."""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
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
    # Resolve ownership before taking the most recent rows. A reused input ID
    # can otherwise crowd the original receipt out of a global LIMIT.
    return [json.loads(row[0]) for row in db.execute("""
        SELECT payload FROM capability_receipts WHERE id IN (
          SELECT record FROM capability_refs WHERE subject=? AND ref IN (SELECT value FROM json_each(?))
        ) ORDER BY id DESC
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


@dataclass(frozen=True)
class CapabilitySource:
    """Private lookup context. Never render identifiers as capability facts."""
    ref: str
    provenance: dict | None = None
    session_id: str = ""
    activity_only: bool = False
    originals: tuple[str, ...] = ()


def _history_anchors(root, subject, refs):
    """Look up exact original IDs only, without searching dialogue by time or wording."""
    from .withdrawal_records import database, has

    if not refs:
        return {}
    with database(root, False, 'subject.sqlite3') as db:
        if not has(db, 'histories'):
            return {}
        fields = {row['name'] for row in db.execute('PRAGMA table_info(histories)')}
        columns = sorted(fields & {'id', 'event_type', 'content', 'source_ids', 'space_id',
                                   'run_id', 'run_purpose'})
        rows = db.execute(f"""SELECT {','.join(columns)} FROM histories WHERE subject_id=?
                          AND id IN (SELECT value FROM json_each(?))""",
                          (subject, json.dumps(list(refs))))
        return {row['id']: dict(row) for row in rows}


def _resolve_sources(root, subject, sources, valid, policy):
    anchors = _history_anchors(root, subject, {s.ref for s in sources if not s.activity_only})
    for source in sources:
        if (policy.intersects(subject, (source.ref, *source.originals)) or
                source.provenance is not None and not valid(source.provenance)):
            continue
        history = anchors.get(source.ref)
        if not history:
            yield source
            continue
        if (history['event_type'] == 'withdrawn' or not valid(history) or
                source.provenance and history.get('run_id') != source.provenance.get('run_id')):
            continue
        data = json.loads(history['content'])
        if policy.intersects(subject, (json.loads(history['source_ids']), data)):
            continue
        envelope = data.get('envelope') or {}
        session = data.get('session_id') or envelope.get('session_id') or ''
        if source.session_id and source.session_id != session:
            continue
        # A main request can refer directly to the immutable input fact ID.
        yield replace(source, provenance=history, session_id=session)
        scoped = replace(source, provenance=history, session_id=session, activity_only=True)
        for key in (data.get('activity_id'), data.get('prompt_activity_id'),
                    *(call.get('prompt_activity_id') for call in envelope.get('jev_calls', ()))):
            if key:
                yield replace(scoped, ref=key)
        # The upstream receipt can precede any decision or main activity. Its
        # transport input ID is meaningful only inside its original session.
        if history['event_type'] == 'response_input' and session and data.get('input_id'):
            yield replace(scoped, ref=data['input_id'], activity_only=False)


def resolve_capabilities(root, subject, refs, read_rows, *, run_id=None, session_id=None):
    """Return verified rows and whether any individual lookup was ambiguous."""
    from .data_space import MANIFEST, _read
    from .lineage import _purpose
    from .withdrawal import WithdrawalPolicy
    from .withdrawal_records import checked_path

    space = _read(root) if checked_path(root, MANIFEST).is_file() else {}
    if space and (Path(space['root']) != root or space['subject_id'] not in ('', subject)):
        return [], False
    policy = WithdrawalPolicy(root)
    checked = {}

    def valid(item):
        origin = tuple(item.get(k) for k in ('space_id', 'run_id', 'run_purpose'))
        if not space:
            return not any(origin)
        if origin not in checked:
            owner = dict(item, subject_id=space['subject_id'])
            checked[origin] = _purpose(root, space, owner) == space['run_purpose']
        return checked[origin]

    sources = [ref if isinstance(ref, CapabilitySource) else CapabilitySource(ref) for ref in refs if ref]
    targets = list(_resolve_sources(root, subject, sources, valid, policy))
    wanted = {s.ref for s in targets}
    if not wanted:
        return [], False
    by_ref = defaultdict(list)
    denied = set()
    records = []
    for row in read_rows(wanted):
        if (row.get('subject_id') != subject or not isinstance(row.get('capability'), dict)
                or not row['capability'] or row.get('kind') not in {'call', 'capability_receipt'}
                or not valid(row)
                or run_id is not None and run_id != row.get('run_id')
                or session_id is not None and session_id != row.get('session_id')):
            continue
        owner = (row.get('run_id'), row.get('session_id'), row['activity_id'], row['purpose'])
        if policy.intersects(subject, (row,)):
            denied.add(owner)  # also hide a confirmation with less detail than the original call
        for key in wanted.intersection((owner[2], *row.get('source_refs', ()))):
            by_ref[key].append((owner, len(records)))
        records.append(row)
    selected = set()
    ambiguous = False
    for source in targets:
        # An immutable input fact ID can identify a legacy main request even
        # when its receipt predates the session field. Never relax raw aliases.
        exact_fact = (source.provenance or {}).get('id') == source.ref
        matches = [(owner, i) for owner, i in by_ref[source.ref]
                   if (not source.activity_only or owner[2] == source.ref)
                   and (not source.provenance or owner[0] == source.provenance.get('run_id'))
                   and (not source.session_id or owner[1] == source.session_id
                        or exact_fact and not owner[1] and owner[3] == 'subject_activity')]
        if len({owner[:2] for owner, _ in matches}) > 1:
            ambiguous = True
            continue
        # Two attempts bearing the same input and purpose are not necessarily
        # the same event. Never choose one by recency.
        stages = defaultdict(set)
        unscoped = []
        for owner, i in matches:
            stages[owner[3]].add(owner[2])
            # A stable main activity may legitimately assemble more than once
            # (e.g. a video follow-up). Old gate IDs could be reused per session.
            if not owner[1] and (owner[2] != source.ref or owner[3].startswith('voice_jev')):
                unscoped.append((owner, records[i]['kind']))
        if any(len(ids) > 1 for ids in stages.values()) or len(unscoped) != len(set(unscoped)):
            ambiguous = True
            continue
        selected.update(i for owner, i in matches if owner not in denied)
    return [records[i] for i in sorted(selected)], ambiguous
