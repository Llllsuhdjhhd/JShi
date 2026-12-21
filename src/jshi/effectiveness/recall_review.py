"""只读回忆核查。人工核对依据与调查建议分离，按入口版本计一次。"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
import time
from pathlib import Path

from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import database, has
from jshi.reflection.inquiry import budget, content, unpack
from jshi.reflection.inquiry_replay import compare
from jshi.reflection.inquiry_sources import make_task, window

_METRICS = ('not_started', 'lane_covered', 'merged_covered', 'candidate_covered',
            'assembly_loss', 'wrong_use', 'delivered', 'unrelated_visible')
_ARMS = ('without_feedback', 'without_derived', 'half_portrait')


def _labels(path, subject, policy):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('subject') != subject or not isinstance(data.get('cases'), list):
        raise ValueError('核对清单缺少主体或 cases')
    labels = {}
    for case in data['cases']:
        if (not isinstance(case, dict) or not case.get('reference') or
                case.get('basis') not in ('original', 'direct_correction', 'external_receipt')
                or type(case.get('anchor_sequence')) is not int or type(case.get('revision')) is not int):
            raise ValueError('每例需要明确入口、修订号和独立依据')
        key = case['anchor_sequence'], case['revision']
        if key in labels:
            raise ValueError('同一入口版本不能重复标注')
        groups = case.get('sufficient', [])
        if not isinstance(groups, list) or any(not isinstance(g, list) or not g or
                not all(isinstance(s, str) and s for s in g) for g in groups):
            raise ValueError('充分依据需按可替代的完整组合填写')
        if policy.intersects(subject, [case, case['reference'], groups, case.get('forbidden_ids', [])]):
            continue
        labels[key] = case
    return labels


def _enough(groups, ids):
    if not groups or ids is None:
        return None
    return any(set(group) <= set(ids) for group in groups)


def _pack(events, cap):
    selected, left = [], cap['chars']
    for event in events:
        n = len(content(event))
        if n and n <= left and (cap['items'] is None or len(selected) < cap['items']):
            selected.append(event['event_id'])
            left -= n
    return selected


def replay_arm(task, arm):
    """Fixed candidate representations. Reject unobserved reorderings and non-reproducible baselines."""
    details = unpack(task.get('details'), {})
    events = unpack(task.get('payload'), [])
    receipt = compare(task)
    cap = budget(details)
    if not cap or not receipt.get('replay_matches_request') or not receipt.get('versions_known'):
        return None
    ids = [e['event_id'] for e in events]
    if arm == 'without_feedback':
        traces = details.get('lineage') or []
        if (len(traces) != 1 or not details.get('feedback_enabled') or details.get('reused_ids')
                or details.get('skipped') or details.get('truncated')):
            return None
        before = traces[0].get('before_feedback')
        if (not before or traces[0].get('after_feedback') != ids or len(set(ids)) != len(ids)
                or sorted(before) != sorted(ids)):
            return None
        by_id = {e['event_id']:e for e in events}
        events = [by_id[k] for k in before]
    elif arm == 'without_derived':
        if not any(i.startswith('insight:') for i in ids):
            return None
        events = [e for e in events if not e['event_id'].startswith('insight:')]
    elif arm == 'half_portrait':
        spent = details['assembly'].get('spent', {}).get('person_portrait')
        if type(spent) is not int or spent <= 0:
            return None
        cap = dict(cap, chars=cap['chars'] + spent // 2)
    else:
        raise ValueError('未知对照')
    return _pack(events, cap)


def _case(row, label):
    task = row.get('observation') or {}
    details, outcome = unpack(task.get('details'), {}), unpack(task.get('outcome'), {})
    progress = unpack(task.get('inquiry'), {})
    ratings = outcome.get('main_ratings') or {}
    actual = outcome.get('model_visible_ids') if outcome.get('response_status') == 'planned' else None
    stages = compare(task) if task else {}
    status = task.get('status', row.get('retrieval', 'unknown'))
    flags = row.get('flags', [])
    labels_valid = (label and label.get('record_id') == row.get('record_id')
                    and not row.get('multiple_assemblies') and row['final_status'] != 'ambiguous')
    label = label if labels_valid else {}
    groups = label.get('sufficient', [])
    eligible = label.get('needed') is True and label.get('available_then') is True and bool(groups)
    metrics = {key: None for key in _METRICS}
    lanes = [v for trace in details.get('lineage', []) for v in trace.get('lanes', {}).values()
             if v.get('status') != 'disabled']
    searched = status in ('completed','empty','partial_error','error')
    full = (status in ('completed','empty') and details.get('mode') == 2 and
            bool(lanes) and all(v.get('status') == 'ok' for v in lanes))
    if eligible:
        if searched:
            metrics['not_started'] = False
        elif status in ('disabled', 'empty_query') or label.get('path') == 'confirmed_no_query':
            metrics['not_started'] = True
        if full:
            if all(isinstance(lane.get('ids'), list) for lane in lanes):
                found = _enough(groups, [key for lane in lanes for key in lane['ids']])
                if found or all(lane.get('truncated') is False for lane in lanes):
                    metrics['lane_covered'] = found
            traces = details.get('lineage', [])
            if all(isinstance(trace.get('before_feedback'), list) for trace in traces):
                metrics['merged_covered'] = _enough(groups, [key for trace in traces for key in trace['before_feedback']])
            if stages.get('versions_known'):
                metrics['candidate_covered'] = _enough(groups, details['candidate_ids'])
        if metrics['candidate_covered'] and actual is not None:
            metrics['assembly_loss'] = not _enough(groups, actual)
        if _enough(groups, actual) and label.get('answer') in ('correct', 'clarified', 'wrong'):
            metrics['wrong_use'] = label['answer'] == 'wrong'
    if label.get('answer') in ('correct','clarified','wrong') and row['final_status'] in (
            'delivered','stopped','failed','silent'):
        metrics['delivered'] = row['final_status'] == 'delivered' and label['answer'] != 'wrong'
    if label.get('needed') is False and actual is not None:
        metrics['unrelated_visible'] = bool(actual)
    arms = {}
    for arm in _ARMS:
        changed = replay_arm(task, arm) if eligible and actual is not None else None
        if changed is None:
            arms[arm] = 'unknown'
        elif set(changed).intersection(label.get('forbidden_ids', [])):
            arms[arm] = 'stop'
        else:
            before, after = _enough(groups, actual), _enough(groups, changed)
            arms[arm] = 'same' if before == after else 'gain' if after else 'loss'
    reason = ('ingestion' if label.get('availability_reason') in ('late_ingest', 'not_ingested') else
              'access' if label.get('availability_reason') in ('forbidden', 'revoked') else
              'unavailable' if label.get('available_then') is False else
              'entry' if metrics['not_started'] else 'query_error' if status in ('partial_error','error') else
              'fusion_or_scope' if metrics['lane_covered'] and metrics['merged_covered'] is False else
              'retained_candidates' if metrics['candidate_covered'] is False else
              'assembly' if metrics['assembly_loss'] else 'interpretation' if metrics['wrong_use'] else
              'delivery' if metrics['delivered'] is False and label.get('answer') != 'wrong' else 'unknown')
    resources = row.get('resources') or {}
    waiting = (resources.get('mlx') or {}).get('waiting') if isinstance(resources, dict) else None
    elapsed = details.get('elapsed_ms')
    return dict(anchor_sequence=row['anchor_sequence'], revision=row['revision'], record_id=row.get('record_id'),
                channel=row['channel'], status=status, delivery=row['final_status'], flags=flags,
                main='main_activity' in flags or actual is not None, rated=bool(ratings),
                version=details.get('policy_version'), backend=details.get('backend'),
                pressure='unknown' if waiting is None else 'queued' if waiting > 0 else 'no_queue',
                reviewed=bool(label), metrics=metrics, stage=reason, comparisons=arms,
                query_ms=elapsed if type(elapsed) in (int,float) and elapsed >= 0 and math.isfinite(elapsed) and searched else None,
                lead=progress.get('stop') if progress.get('done') else None,
                sampling=outcome.get('sampling'), sample_percent=details.get('sample_percent'),
                recalled_claim=ratings.get('coverage'), investigation_calls=progress.get('calls'),
                recheck_300=reason in ('ingestion', 'interpretation', 'access'),
                lane_truncated=any(v.get('truncated') for v in lanes) if lanes else None,
                lane_failures=sum(v.get('status') == 'error' for v in lanes) if lanes else None,
                limits=stages.get('gaps', ['assembly_receipt']),
                stop=any(label.get(k) is True for k in ('withdrawn_use','cross_person_leak','over_budget'))
                     or 'stop' in arms.values())


def _summary(cases):
    result = {}
    for key in _METRICS:
        known = [r['metrics'][key] for r in cases if r['metrics'][key] is not None]
        result[key] = dict(numerator=sum(known), denominator=len(known), unknown=len(cases)-len(known))
    times = sorted(r['query_ms'] for r in cases if r['query_ms'] is not None)
    return dict(count=len(cases), metrics=result, query_ms={'n':len(times), **{
        'p' + str(p):times[math.ceil(len(times)*p/100)-1] if times else None for p in (50,95)}})


def _operations(root, subject, rows, policy):
    """Only count independent work linked by its immutable input version, never by nearby time."""
    results, themes = [], {}
    counts = Counter()
    for row in rows:
        if task := row.get('observation'):
            progress = unpack(task.get('inquiry'), {})
            if progress:
                results.append(progress)
        if row.get('input_id') and row.get('input_text') and not row.get('multiple_assemblies'):
            for method in ('forward','reverse'):
                themes[make_task(subject, row, method)['theme']] = row['anchor_sequence']
    index = {}
    with database(root, False, 'reflection_memory.sqlite3') as db:
        if has(db, 'thought_jobs') and themes:
            jobs = db.execute("""SELECT theme,payload,done FROM thought_jobs WHERE subject=? AND mode='inquiry'
                AND theme IN (SELECT value FROM json_each(?))""", (subject, json.dumps(list(themes))))
            for job in jobs:
                data = unpack(job['payload'], {})
                if policy.intersects(subject, [data]) or data.get('theme') != job['theme']:
                    continue
                progress = unpack(data.get('inquiry'), {})
                if progress:
                    results.append(progress)
                counts['failed' if job['done'] and not progress.get('done') else
                       'completed' if job['done'] else 'pending'] += 1
        if has(db, 'memory_receipt'):
            last = db.execute('SELECT published,changed,removed,held,reconciled,last_full FROM memory_receipt '
                              'WHERE subject=?', (subject,)).fetchone()
            index['last_receipt'] = dict(last) if last else None
        for table, key, query in (
            ('memory_changes','pending_ids','COUNT(DISTINCT id)'),
            ('memory_deferred','deferred','COUNT(*)'),
            ('memory_retired','retired','COUNT(*)'),
        ):
            if has(db, table):
                index[key] = db.execute(f'SELECT {query} FROM {table} WHERE subject=?', (subject,)).fetchone()[0]
        if has(db, 'memory_growth'):
            from jshi.reflection.retention import budget
            index['budget'] = budget(db, subject, time.time())
    methods = {}
    for method in ('selection','forward','reverse'):
        steps = [r for r in results if r.get('method') == method]
        methods[method] = dict(total=len(steps), completed=sum(r.get('done') is True for r in steps),
            stops=Counter(r.get('stop') for r in steps if r.get('done') and isinstance(r.get('stop'),str)),
            proposals=sum(bool(r.get('proposals')) for r in steps),
            calls=sum(r['calls'] for r in steps if type(r.get('calls')) is int),
            searches=sum(len(r.get('searches', [])) for r in steps))
    return dict(inquiries=methods, independent_jobs=counts, index=index)


def report(root, subject, *, limit=100, labels=None):
    """L0 only. Recompute from original receipts, no persistent scores, write or model call."""
    if not subject or type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('须指定主体，每次 1 至 500 个入口')
    root = Path(root).resolve(strict=True)
    policy = WithdrawalPolicy(root)
    scope, rows = window(root, subject, limit)
    known = _labels(labels, subject, policy)
    cases = []
    for row in rows:
        case = _case(row, known.get((row['anchor_sequence'], row['revision'])))
        cases.append(case)
        if case['stop']:
            break
    strata = {}
    for key in ('channel', 'backend', 'version', 'pressure'):
        groups = defaultdict(list)
        for row in cases:
            groups[str(row.get(key) or 'unknown')].append(row)
        strata[key] = {k:_summary(batch) for k,batch in groups.items()}
    stopped = any(row['stop'] for row in cases)
    causes = Counter(row['stage'] for row in cases if row['stage'] != 'unknown')
    return dict(level='L0', applied=False, scope=scope, stopped=stopped,
                operations=_operations(root,subject,rows[:len(cases)],policy),
                cohorts=dict(entries=_summary(cases), main=_summary([r for r in cases if r['main']]),
                             rated=_summary([r for r in cases if r['rated']])),
                strata=strata, stages=causes, cases=cases,
                comparisons={arm:Counter(c['comparisons'][arm] for c in cases) for arm in _ARMS},
                recommendation='stop' if stopped else 'inspect_' + causes.most_common(1)[0][0] if causes else 'no_change',
                unlinked_labels=len(known)-sum(r['reviewed'] for r in cases),
                note='只核对保留候选和可复现的组装。未知含不适用。模拟余量不代表肖像可无损压缩。'
                     '同一批候选排除整理条目不代表从原库重新检索的结果。实际采用和改善仍需独立证据。')
