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
from jshi.models.review_budget import recorded_resources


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
_FINAL = ('delivered', 'stopped', 'failed', 'silent', 'waiting', 'unknown', 'ambiguous')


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
    scope.update(purpose=manifest.get('run_purpose', 'unknown'), limit=limit, scanned_rows=0,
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
            scope['scanned_rows'] += 1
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
                    'revision_version', 'source_versions', 'early_status', 'resources',
                    'route', 'control', 'silent_operation', 'response_mode', 'state', 'medium', 'phase',
                    'segment', 'segments', 'reason', 'status', 'outputs') if k in data}
            yield origin[1], item['event_type'], row['sequence'], row['id'], data, _ids(refs)


@dataclass
class _Opportunity:
    channel: str
    first: int
    resources: dict | None = None
    inputs: set = field(default_factory=set)
    sources: set = field(default_factory=set)
    activities: set = field(default_factory=set)
    flags: set = field(default_factory=set)
    actions: list = field(default_factory=list)
    versions: dict = field(default_factory=dict)
    revision: int = 0
    decision_count: int = 0
    decision_known: bool = False
    route: str = 'unknown'
    prompt: str = ''
    main_id: str = ''
    answer: dict | None = None
    early: list = field(default_factory=list)
    early_accepted: bool = False

    def revise(self, iid, version):
        self.flags.add('revised')
        previous = self.versions.get(iid, 0)
        if type(version) is not int or version < 0:
            version = previous + 1
        if version <= previous:
            return  # A cosmetic update can keep the same semantic version.
        self.versions[iid] = version
        self.revision += 1
        self.route, self.prompt, self.main_id = 'unknown', '', ''
        self.answer = None
        self.early.clear()
        self.decision_known = False
        self.early_accepted = False

    def current_version(self, ids, data):
        versions = data.get('source_versions')
        if not isinstance(versions, dict):
            return True  # Earlier receipts lack versions. Use explicit revision boundaries.
        relevant = {i: versions[i] for i in ids if type(versions.get(i)) is int}
        if any(v < self.versions.get(i, 0) for i, v in relevant.items()):
            return False
        for iid, version in relevant.items():
            if version > self.versions.get(iid, 0):
                self.revise(iid, version)
        return True

    def gate(self, ids, data):
        self.decision_count += 1
        if (data.get('stale_causes') or data.get('failure_kind') == 'stale'
                or not self.current_version(ids, data)):
            self.flags.add('stale_decision')
            return
        self.route, self.answer = 'unknown', None
        self.decision_known = False
        self.prompt = data.get('prompt_activity_id') or ''
        self.early_accepted = data.get('early_status') == 'accepted'
        if data.get('failure_kind') or data.get('judged') is False:
            self.flags.add('decision_failed')
            if not data.get('fallback_to_main'):
                return
        route = 'main' if data.get('fallback_to_main') else data.get('route')
        if data.get('control') == 'stop':
            self.flags.add('control_stop')
            if not self.early_accepted and not data.get('silent_operation'):
                self.route = 'stop'
                self.decision_known = True
                return
        if route in ('wait', 'background', 'main', 'self_reply'):
            self.route = route
            if route in ('wait', 'background'):
                self.flags.add(route)
            elif route == 'self_reply':
                self.flags.add('direct_decision')
        if data.get('silent_operation'):
            self.flags.add('silent')
            self.route = 'silent'
        self.decision_known = self.route != 'unknown'

    def response_mode(self, data):
        activity = data.get('activity_id')
        if activity and activity != self.main_id and (self.main_id or activity in self.activities):
            return
        mode = data.get('response_mode')
        if mode in ('ignore', 'think', 'wait'):
            self.route = 'wait' if mode == 'wait' else 'silent'
            self.decision_known = True
            self.flags.add(self.route)
            self.answer = None

    def delivery(self, ids, sequence, data, playback):
        kind = data.get('kind')
        if kind not in ('self_reply', 'main', 'early_reply', 'waiting_ack'):
            return
        if kind == 'self_reply':
            self.flags.add('direct_reply')
        if kind in ('early_reply', 'waiting_ack'):
            self.flags.add(kind)
        current = self.current_version(ids, data)
        prompt = data.get('prompt_activity_id') or ''
        if prompt and self.prompt and self.prompt != prompt and kind != 'early_reply':
            current = False
        state, medium = data.get('state'), data.get('medium')
        if state in ('queued', 'callback'):
            self.flags.add(state)
        if state == 'no_text':
            if current:
                self.response_mode(data)
            return
        status = 'unknown'
        if state == 'unsent':
            status = 'failed'
        elif state == 'sent' and medium == 'text':
            status = 'sent'
            if kind != 'waiting_ack':
                self.flags.add('text_sent')
        action = {'kind': kind, 'sequence': sequence, 'revision': self.revision if current else None}
        if medium == 'audio':
            if state == 'sent' and kind != 'waiting_ack':
                self.flags.add('audio_sent')
            completed = set()
            terminal = {status} if status != 'unknown' else set()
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
                    terminal.add('completed')
                elif value.get('state') == 'stopped':
                    terminal.add('stopped')
                    if kind != 'waiting_ack':
                        self.flags.add('playback_stopped')
                    if kind == 'early_reply' and value.get('reason') == 'early_reply_retracted':
                        self.flags.add('early_retracted')
                elif value.get('state') == 'failed':
                    terminal.add('failed')
            total = data.get('segments')
            if type(total) is int and total > 0 and len(completed) == total and min(completed) == 0 and max(completed) == total - 1:
                terminal.add('completed')
            status = next(iter(terminal)) if len(terminal) == 1 else 'unknown'
            if len(terminal) > 1:
                action['conflicting_receipts'] = True
            action['completed_segments'] = len(completed)
            if status == 'completed' and kind != 'waiting_ack':
                self.flags.add('playback_completed')
        if status == 'failed':
            self.flags.add('delivery_failed')
        action['status'] = status
        self.actions.append(action)
        if not current or kind == 'waiting_ack':
            return
        if kind == 'early_reply':
            # Its actual send may precede the gate's final decision. It can
            # only satisfy a confirmed direct reply, never a handoff to main.
            self.early.append((prompt, action))
        elif self.route == kind or not self.main_id or kind == 'main':
            # Legacy gates may offer direct text while routing to main. The host
            # can accept that offer before creating a main activity.
            self.route = kind
            self.answer = action

    def result(self):
        if self.activities:
            self.flags.add('main_activity')
        if not self.decision_known:
            self.flags.add('decision_unknown')
        if self.route == 'self_reply' and self.early_accepted and self.early and not self.answer:
            # The provisional turn key is the judgment's ID plus "-early".
            # A receipt without that key can only resolve a single candidate.
            matches = [action for prompt, action in self.early
                       if self.prompt and prompt in (self.prompt, self.prompt + '-early')]
            if len(matches) == 1:
                self.answer = matches[0]
            elif len(self.early) == 1 and (not self.prompt or not self.early[0][0]):
                self.answer = self.early[0][1]
            if self.answer:
                self.flags.add('direct_reply')
        if self.answer:
            status = self.answer['status']
            if status in ('completed', 'sent'):
                status = 'delivered'
        elif self.route in ('background', 'silent', 'stop'):
            status = 'silent'  # A stop instruction alone is not a player receipt.
        elif self.route == 'wait':
            status = 'waiting'
        else:
            status = 'unknown'
        if status == 'unknown':
            self.flags.add('delivery_unknown')
        return dict(channel=self.channel, first_sequence=self.first, input_count=len(self.inputs),
                    resources=self.resources,
                    anchor_sequence=self.first, revision=self.revision, decision_count=self.decision_count,
                    final_action_sequence=self.answer['sequence'] if self.answer else None,
                    final_route=self.route, final_status='ambiguous' if 'ambiguous' in self.flags else status,
                    flags=sorted(self.flags), actions=self.actions,
                    known_activity_ids=sorted(self.activities), source_ids=sorted(self.sources))


def _session(rows, scope):
    """Merge explicit ASR replacements. Joint batches with uncertain boundaries stay separate in reporting."""
    history_ids = {row[2] for row in rows}
    anchors, parent = {}, {}
    resources = {}
    playback, activities = defaultdict(list), defaultdict(list)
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
            resources[sequence] = recorded_resources(data.get('resources'))
        if event == 'response_input' and ids and data.get('channel') in ('voice', 'typed', 'web_text'):
            anchors.setdefault(ids[0], (sequence, data['channel']))
            resources[sequence] = recorded_resources(data.get('resources'))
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
        else:
            evidence.append((event, sequence, ids, ident, data))

    groups = {}
    for iid, (sequence, channel) in anchors.items():
        group = groups.setdefault(root(iid), _Opportunity(channel, sequence, resources.get(sequence)))
        group.inputs.add(iid)
        group.sources.add(iid)
        if iid in uncertain:
            group.flags.add('ambiguous')

    def resolve(ids):
        return [groups[i] for i in {root(x) for x in ids} if i in groups]

    # Replay decisions and dispatches in history order. A late player receipt
    # updates only its own dispatch, even if another answer has since started.
    for event, sequence, ids, ident, data in evidence:
        matched = resolve(ids)
        if event in _GATES and not matched:
            scope['excluded']['unanchored_gate'] += 1
        if event == 'response_delivery' and not matched:
            scope['excluded']['unanchored_delivery'] += 1
        for group in matched:
            group.sources.add(ident)
            if event in _GATES:
                group.sources.update(_ids([data.get('prompt_activity_id')]))
                if len(matched) > 1:
                    group.flags.add('ambiguous')
                else:
                    group.gate(ids, data)
            elif event == 'voice_asr_revision':
                group.revise(ids[0], data.get('revision_version'))
            elif event == 'external_input':
                for aid, activity in activities.get(ident, ()):
                    group.sources.add(aid)
                    group.activities.update(_ids([activity]))
                    group.main_id = activity
                    group.decision_known = True
                    if group.route != 'silent':
                        group.route, group.answer = 'main', None
            elif event == 'voice_turn_diagnostics':
                group.response_mode(data)
            elif event == 'response_delivery':
                if len(matched) > 1:
                    group.flags.add('ambiguous')
                    continue
                rid = _ids([data.get('reply_id')])
                group.sources.update(rid)
                group.delivery(ids, sequence, data, playback.get(rid[0], ()) if rid else ())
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
    selected = groups[:limit]
    scope.update(sample_first_sequence=selected[-1]['first_sequence'] if selected else None,
                 sample_last_sequence=selected[0]['first_sequence'] if selected else None,
                 sampled=len(selected))
    return scope, selected


def opportunity_refs(root, subject, *, limit=200):
    """Local only. Includes input, gate, history, playback and actual main activity references."""
    return _audit(root, subject, limit)[1]


def audit_opportunities(root, subject, *, limit=200):
    """Report overlapping facts once per opportunity. Do not infer correctness or human reception."""
    return summarize_opportunities(*_audit(root, subject, limit))


def _sample(row):
    flags = row['flags']
    category = next((k for k in ('ambiguous', 'delivery_failed', 'decision_unknown',
                                 'delivery_unknown', 'playback_stopped') if k in flags), 'observed')
    return dict(category=category, channel=row['channel'], input_count=row['input_count'],
                resources=row['resources'],
                anchor_sequence=row['anchor_sequence'], revision=row['revision'],
                final_route=row['final_route'], final_status=row['final_status'],
                final_action_sequence=row['final_action_sequence'],
                decision_count=row['decision_count'], flags=flags,
                actions=row['actions'][-8:], action_count=len(row['actions']))


def review_opportunity(root, subject, *, anchor_sequence, limit=200):
    """Re-evaluate one previously sampled anchor under the current withdrawal policy."""
    return select_opportunity(*_audit(root, subject, limit), anchor_sequence)


def select_opportunity(scope, rows, anchor_sequence):
    """Select a redacted sample from the very same window used for the totals."""
    if type(anchor_sequence) is not int or anchor_sequence < 1:
        raise ValueError('须指定有效的入口序号')
    row = next((row for row in rows if row['anchor_sequence'] == anchor_sequence), None)
    first = scope['sample_first_sequence'] or scope['first_sequence']
    outside = scope['truncated'] and first is not None and anchor_sequence < first
    return dict(available=row is not None, scope=scope, sample=_sample(row) if row else None,
                reason='' if row else 'outside_window' if outside else 'unavailable')


def summarize_opportunities(scope, rows):
    counts = dict.fromkeys(_FLAGS, 0)
    final_counts = dict.fromkeys(_FINAL, 0)
    counts['opportunities'] = len(rows)
    channels = Counter()
    samples = {}
    for row in rows:
        flags = row['flags']
        final_counts[row['final_status']] += 1
        channels[row['channel']] += 1
        for flag in flags:
            counts[flag] += 1
        sample = _sample(row)
        key = (sample['category'], row['channel'], row['final_status'])
        if key not in samples:
            samples[key] = sample
    return dict(version=2, scope=scope, counts=counts, final_counts=final_counts,
                channels=dict(channels), samples=list(samples.values()),
                note='仅统计已落盘的文字提交、语音最终转写与无信封外部文字事实。多段切分存疑单列。'
                     '过程标志可重叠，最终状态每次机会只计一次。等待提示不算正式答复。'
                     '文字写出或语音播完不代表对方已理解，停止不代表误停，缺回执不判为漏答。')
