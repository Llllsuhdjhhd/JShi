"""Read-only, bounded review of response opportunities from upstream history.

Identifiers never cross run/session boundaries. Only opportunity_refs exposes
references, for programmatic joins inside the same subject and data space.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path

from jshi.core.data_space import MANIFEST, _read, context_for
from jshi.core.lineage import _purpose
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import checked_path, database, has


_GATES = {'voice_jev_diagnostics', 'text_jev_diagnostics'}
_PLAYER = {'voice_playback_clock', 'voice_delivery'}
_EVENTS = _GATES | _PLAYER | {
    'response_input', 'response_delivery', 'external_input', 'activity_created',
    'voice_scene_input', 'web_text_input', 'voice_asr_revision', 'voice_asr_cross_speaker_revision',
    'voice_source_preparation', 'voice_turn_diagnostics', 'withdrawn',
}
_FLAGS = (
    'ambiguous', 'revised', 'decision_unknown', 'decision_failed', 'stale_decision',
    'main_activity', 'direct_decision', 'direct_reply', 'early_reply', 'waiting_ack', 'wait', 'background',
    'control_stop', 'silent', 'text_sent', 'audio_sent', 'playback_started',
    'playback_completed', 'playback_stopped', 'early_retracted', 'delivery_unknown',
    'delivery_failed', 'callback', 'queued',
)


def _ids(values):
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(x for x in values if isinstance(x, str) and x))


def _records(root, subject, limit, scope):
    """One read snapshot. Validate just the files read, including each run manifest."""
    if not subject or type(limit) is not int or not 1 <= limit <= 5000:
        raise ValueError('须指定主体，每次核对 1 至 5000 次机会')
    bound = context_for(root)
    if bound and root != bound.root:
        raise ValueError('须指定当前数据空间根目录')
    manifest = bound.manifest if bound else _read(root) if checked_path(root, MANIFEST).exists() else {}
    if manifest and (Path(manifest['root']) != root or manifest.get('subject_id') not in (subject, '', None)):
        raise ValueError('主体或目录与档案不符')
    policy = WithdrawalPolicy(root)
    scope.update(purpose=manifest.get('run_purpose', 'unknown'), limit=limit,
                 first_sequence=None, last_sequence=None, truncated=False, excluded=Counter())
    checked = {}
    with database(root, False, 'subject.sqlite3') as db:
        if bound is not None and db is not None:
            # A live WAL writer can briefly hold the schema lock at startup.
            # Only the background reader waits, never the foreground recorder.
            db.execute('PRAGMA busy_timeout=25')
        if db is None or not has(db, 'histories'):
            scope['excluded']['missing_history'] += 1
            return
        columns = {r[1] for r in db.execute('PRAGMA table_info(histories)')}
        provenance = ','.join(sorted(columns & {'space_id', 'run_id', 'run_purpose'}))
        if provenance:
            provenance = ',' + provenance
        # Use the subject/sequence index even when an archive has no speech.
        budget = max(256, limit * 32)
        rows = db.execute(f"""SELECT sequence, id, subject_id, event_type, source_ids,
            CASE WHEN event_type IN (SELECT value FROM json_each(?)) THEN content END AS body
            {provenance} FROM histories WHERE subject_id=? ORDER BY sequence DESC LIMIT ?""",
            (json.dumps(sorted(_EVENTS)), subject, budget + 1))
        for n, row in enumerate(rows):
            if n == budget:
                scope['truncated'] = True
                break
            if not n:
                scope['last_sequence'] = row['sequence']
            scope['first_sequence'] = row['sequence']
            if row['body'] is None:
                continue
            item = dict(row)
            origin = tuple(item.get(k) for k in ('space_id', 'run_id', 'run_purpose'))
            if manifest or any(origin):
                if origin not in checked:
                    checked[origin] = _purpose(root, manifest, item)
                if checked[origin] != scope['purpose'] or checked[origin] == 'unknown':
                    scope['excluded']['unverified_or_inherited'] += 1
                    continue
            try:
                data, refs = json.loads(row['body']), json.loads(row['source_ids'])
                if not isinstance(data, dict) or not isinstance(refs, list):
                    raise ValueError
            except (TypeError, ValueError):
                scope['excluded']['invalid'] += 1
                continue
            if item['event_type'] == 'withdrawn' or policy.intersects(subject, [
                    row['id'], *refs, data, data.get('reply_id'), data.get('prompt_activity_id')]):
                scope['excluded']['withdrawn'] += 1
                continue
            # Drop texts, portraits, plans and past scene material before buffering the window.
            env = data.get('envelope')
            if item['event_type'] == 'external_input' and env:
                if not isinstance(env, dict) or env.get('source') not in ('voice', 'microphone', 'web_text'):
                    continue
                batch = env.get('current_utterances') or ()
                if not isinstance(batch, (list, tuple)):
                    scope['excluded']['invalid'] += 1
                    continue
                data = dict(session_id=env.get('session_id'), input_id=env.get('input_id'),
                            input_ids=[u.get('input_id') for u in batch if isinstance(u, dict)], envelope=True)
            else:
                data = {k: data[k] for k in (
                    'session_id', 'input_id', 'input_ids', 'channel', 'activity_id', 'kind', 'reply_id',
                    'prompt_activity_id', 'stale_causes', 'failure_kind', 'judged', 'fallback_to_main',
                    'route', 'control', 'silent_operation', 'response_mode', 'state', 'medium', 'phase',
                    'segment', 'segments', 'reason', 'status', 'outputs') if k in data}
            yield origin[1], item['event_type'], row['sequence'], row['id'], data, _ids(refs)


@dataclass
class _Opportunity:
    channel: str
    first: int
    inputs: set = field(default_factory=set)
    sources: set = field(default_factory=set)
    activities: set = field(default_factory=set)
    flags: set = field(default_factory=set)
    actions: list = field(default_factory=list)
    decision: bool = False

    def gate(self, data):
        if data.get('stale_causes') or data.get('failure_kind') == 'stale':
            self.flags.add('stale_decision')
            return
        if data.get('failure_kind') or data.get('judged') is False:
            self.flags.add('decision_failed')
            if not data.get('fallback_to_main'):
                return
        route = data.get('route')
        if data.get('control') == 'stop':
            self.flags.add('control_stop')
            self.decision = True
        if route in ('wait', 'background', 'main', 'self_reply'):
            self.decision = True
            if route in ('wait', 'background'):
                self.flags.add(route)
            elif route == 'self_reply':
                self.flags.add('direct_decision')
        if data.get('silent_operation'):
            self.flags.add('silent')

    def delivery(self, data, playback):
        kind = data.get('kind')
        if kind not in ('self_reply', 'main', 'early_reply', 'waiting_ack'):
            return
        if kind == 'self_reply' or kind == 'early_reply' and 'direct_decision' in self.flags:
            self.flags.add('direct_reply')
        if kind in ('early_reply', 'waiting_ack'):
            self.flags.add(kind)
        if data.get('response_mode') in ('ignore', 'think', 'wait'):
            self.flags.add('silent')
        state, medium = data.get('state'), data.get('medium')
        if state in ('queued', 'callback'):
            self.flags.add(state)
        if state == 'no_text':
            return
        status = 'unknown'
        if state == 'unsent':
            status = 'failed'
        elif state == 'sent' and medium == 'text':
            status = 'sent'
            if kind != 'waiting_ack':
                self.flags.add('text_sent')
        action = {'kind': kind}
        if medium == 'audio':
            if state == 'sent' and kind != 'waiting_ack':
                self.flags.add('audio_sent')
            completed = set()
            action['started'] = False
            for ident, event, value in playback:
                self.sources.add(ident)
                if event == 'voice_playback_clock':
                    if value.get('phase') == 'started':
                        action['started'] = True
                        if kind != 'waiting_ack':
                            self.flags.add('playback_started')
                    if value.get('phase') == 'completed' and type(value.get('segment')) is int:
                        completed.add(value['segment'])
                elif value.get('state') == 'completed':
                    status = 'completed'
                elif value.get('state') == 'stopped':
                    status = 'stopped'
                    if kind != 'waiting_ack':
                        self.flags.add('playback_stopped')
                    if kind == 'early_reply' and value.get('reason') == 'early_reply_retracted':
                        self.flags.add('early_retracted')
                elif value.get('state') == 'failed':
                    status = 'failed'
            total = data.get('segments')
            if type(total) is int and total > 0 and len(completed) == total and min(completed) == 0 and max(completed) == total - 1:
                status = 'completed'
            action['completed_segments'] = len(completed)
            if status == 'completed' and kind != 'waiting_ack':
                self.flags.add('playback_completed')
        if status == 'failed':
            self.flags.add('delivery_failed')
        self.actions.append(dict(action, status=status))

    def result(self):
        if self.activities:
            self.flags.add('main_activity')
        elif not self.decision:
            self.flags.add('decision_unknown')
        answers = [a for a in self.actions if a['kind'] != 'waiting_ack']
        if (any(a['status'] == 'unknown' for a in answers)
                or not answers and not self.flags.intersection({'wait', 'background', 'silent', 'control_stop'})):
            self.flags.add('delivery_unknown')
        return dict(channel=self.channel, first_sequence=self.first, input_count=len(self.inputs),
                    flags=sorted(self.flags), actions=self.actions,
                    known_activity_ids=sorted(self.activities), source_ids=sorted(self.sources))


def _session(rows, scope):
    """Merge explicit ASR replacements. Joint batches with uncertain boundaries stay separate in reporting."""
    history_ids = {row[2] for row in rows}
    anchors, parent = {}, {}
    actions, playback, activities = [], defaultdict(list), defaultdict(list)
    evidence = []
    uncertain = set()

    def root(key):
        while key in parent:
            key = parent[key]
        return key

    def join(ids):
        if ids:
            owner = root(ids[0])
            for other in ids[1:]:
                target = root(other)
                if owner != target:
                    parent[target] = owner

    for event, sequence, ident, data, refs in rows:
        iid = data.get('input_id')
        ids = _ids(data.get('input_ids')) or _ids([iid])
        if event == 'activity_created':
            if len(refs) == 1 and data.get('kind') == 'external':
                activities[refs[0]].append((ident, data.get('activity_id')))
            continue
        if event == 'external_input' and not data.get('envelope'):
            ids = (ident,)
            anchors[ident] = (sequence, 'external_text')
        if event == 'response_input' and ids and data.get('channel') in ('voice', 'typed', 'web_text'):
            anchors.setdefault(ids[0], (sequence, data['channel']))
        if event == 'voice_asr_revision':
            join(ids)
        if event == 'voice_asr_cross_speaker_revision':
            uncertain.update(ids)
        if event == 'voice_source_preparation' and data.get('status') == 'separated':
            ids += _ids(data.get('outputs'))
            uncertain.update(ids)
            join(ids)
        if event == 'voice_jev_diagnostics' and len(ids) > 1:
            # A gate can contain held fragments and independent requests. Never
            # claim its per-request denominator from the number of transcripts.
            sources = [i for i in ids if anchors.get(i, (None, None))[1] == 'voice']
            if len({root(i) for i in sources}) > 1:
                uncertain.update(sources)
                join(sources)
        if event in _PLAYER:
            if rid := _ids([data.get('reply_id')]):
                playback[rid[0]].append((ident, event, data))
        elif event == 'response_delivery':
            actions.append((ids, ident, data))
        else:
            evidence.append((event, ids, ident, data))

    groups = {}
    for iid, (sequence, channel) in anchors.items():
        group = groups.setdefault(root(iid), _Opportunity(channel, sequence))
        group.inputs.add(iid)
        group.sources.add(iid)
        if iid in uncertain:
            group.flags.add('ambiguous')

    def resolve(ids):
        return [groups[i] for i in {root(x) for x in ids} if i in groups]

    for event, ids, ident, data in evidence:
        matched = resolve(ids)
        if event in _GATES and not matched:
            scope['excluded']['unanchored_gate'] += 1
        for group in matched:
            group.sources.add(ident)
            if event in _GATES:
                group.sources.update(_ids([data.get('prompt_activity_id')]))
                if len(matched) > 1:
                    group.flags.add('ambiguous')
                else:
                    group.gate(data)
            elif event == 'voice_asr_revision':
                group.flags.add('revised')
            elif event == 'external_input':
                for aid, activity in activities.get(ident, ()):
                    group.sources.add(aid)
                    group.activities.update(_ids([activity]))
            elif event == 'voice_turn_diagnostics' and data.get('response_mode') in ('ignore', 'think', 'wait'):
                group.flags.add('silent')

    for ids, ident, data in actions:
        matched = resolve(ids)
        if not matched:
            scope['excluded']['unanchored_delivery'] += 1
        for group in matched:
            if len(matched) > 1:
                group.flags.add('ambiguous')
                continue
            group.sources.add(ident)
            rid = _ids([data.get('reply_id')])
            group.sources.update(rid)
            group.delivery(data, playback.get(rid[0], ()) if rid else ())
    # Session-local input and playback keys can be reused after restart.
    return [dict(group.result(), history_ids=sorted(history_ids & group.sources)) for group in groups.values()]


def _audit(root, subject, limit):
    scope = {}
    sessions, facts = defaultdict(list), {}
    for run, event, sequence, ident, data, refs in reversed(
            list(_records(Path(root).resolve(strict=True), subject, limit, scope))):
        session = data.get('session_id')
        if event == 'external_input':
            if not data.get('envelope'):
                session = None
            facts[run, ident] = session
        elif event == 'activity_created':
            if len(refs) != 1 or (run, refs[0]) not in facts:
                continue
            session = facts[run, refs[0]]
        if session is not None and not isinstance(session, str):
            scope['excluded']['invalid'] += 1
            continue
        sessions[run, session].append((event, sequence, ident, data, refs))
    groups = [row for rows in sessions.values() for row in _session(rows, scope)]
    groups.sort(key=lambda row: row['first_sequence'], reverse=True)
    scope['truncated'] |= len(groups) > limit
    return scope, groups[:limit]


def opportunity_refs(root, subject, *, limit=200):
    """Local only. Includes input, gate, history, playback and actual main activity references."""
    return _audit(root, subject, limit)[1]


def audit_opportunities(root, subject, *, limit=200):
    """Report overlapping facts once per opportunity. Do not infer correctness or human reception."""
    return summarize_opportunities(*_audit(root, subject, limit))


def summarize_opportunities(scope, rows):
    counts = dict.fromkeys(_FLAGS, 0)
    counts['opportunities'] = len(rows)
    channels = Counter()
    samples = {}
    for row in rows:
        flags = row['flags']
        channels[row['channel']] += 1
        for flag in flags:
            counts[flag] += 1
        category = next((k for k in ('ambiguous', 'delivery_failed', 'decision_unknown',
                                     'delivery_unknown', 'playback_stopped') if k in flags), 'observed')
        key = (category, row['channel'])
        if key not in samples:
            samples[key] = dict(category=category, channel=row['channel'], input_count=row['input_count'],
                                flags=flags, actions=row['actions'][:8], action_count=len(row['actions']))
    return dict(version=1, scope=scope, counts=counts, channels=dict(channels), samples=list(samples.values()),
                note='仅统计已落盘的文字提交、语音最终转写与无信封外部文字事实。多段切分存疑单列。'
                     '标志可重叠，等待提示不算正式答复。发送不代表已读，停止不代表误停，缺回执不判为漏答。')
