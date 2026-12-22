"""隔离样本的只读重放。命令行只核对已有回执，不接通模型、外部记忆库或评分。"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace

from jshi.core.withdrawal import WithdrawalPolicy
from .inquiry import InquiryThought, budget, content, step, unpack
from .inquiry_sources import _sample, make_task, originals, target_for, window


def replay(task, *, root, subject, ask, investigate=None, seed=0):
    """用调用方提供的隔离模型和只读快照重跑一道题。不会初始化常驻系统或任务库。"""
    root = Path(root).resolve(strict=True)
    skill = InquiryThought(None)
    executor = SimpleNamespace(
        store=SimpleNamespace(path=root / 'reflection_memory.sqlite3', withdrawal_policy=WithdrawalPolicy(root)),
        process=SimpleNamespace(memory=SimpleNamespace(investigate=investigate)),
        checkpoint=lambda: None, ask=lambda mode, who, payload: skill.parse(ask(payload)))
    task = dict(task, inquiry='{}', shuffle_seed=seed)
    for _ in range(8):
        result = step(executor, subject, task)
        if result['done']:
            return result
        task['inquiry'] = json.dumps(result, ensure_ascii=False, default=str)
    raise RuntimeError('调查超过限定步数')


def _positions(details, expected):
    rows = []
    for query in details.get('lineage', []):
        for lane, lane_data in query.get('lanes', {}).items():
            if 'ranked' in lane_data:
                rows.append(dict(query=query.get('query_index'), stage='before_lane_budget', lane=lane,
                                 status=lane_data.get('status'), truncated=lane_data.get('pool_truncated'),
                                 ranks=[n for n,i in enumerate(lane_data['ranked'], 1) if i.get('id') == expected]))
            rows.append(dict(query=query.get('query_index'), stage=lane_data.get('stage'), lane=lane,
                             status=lane_data.get('status'), truncated=lane_data.get('truncated'),
                             ranks=[n for n,i in enumerate(lane_data.get('ids', []), 1) if i == expected]))
        for key in ('before_feedback','after_feedback','returned_ids'):
            if key in query:
                rows.append(dict(query=query.get('query_index'), stage=key,
                                 ranks=[n for n,i in enumerate(query[key], 1) if i == expected]))
    return rows


def compare(task, expected=None):
    """只比较原表示。比较的是当时能否装入，不假设装入就能改善。"""
    details = unpack(task.get('details'), {})
    outcome = unpack(task.get('outcome'), {})
    progress = unpack(task.get('inquiry'), {})
    events = unpack(task.get('payload'), [])
    ids = details.get('candidate_ids')
    cap = budget(details)
    actual = outcome.get('model_visible_ids') if outcome.get('response_status') == 'planned' else None
    known = ids is not None and ids == [e.get('event_id') for e in events] and all(content(e) for e in events)
    report = dict(retrieval=task.get('status', 'unknown'), candidate_count=len(ids) if ids is not None else None,
                  visible_count=len(actual) if actual is not None else None, budget=cap,
                  observation='linked', truncated=details.get('truncated'), versions_known=known,
                  cause='unknown', expected_evidence='unknown', adoption='unknown', effect='unknown',
                  method=progress.get('method'), stop=progress.get('stop'), calls=progress.get('calls'),
                  searches=len(progress.get('searches', [])), gaps=[])
    for flag in ('selected_budget_exceeded', 'alternative_budget_exceeded'):
        if exceeded := progress.get('comparison', {}).get(flag):
            report[flag] = exceeded
    if actual is None:
        report['gaps'].append('final_request')
    if cap is None:
        report['gaps'].append('assembly_budget')
    if not known:
        report['gaps'].append('candidate_versions')
    if not details.get('lineage'):
        report['gaps'].append('upstream_order')
    if cap is not None and known:
        left, retained = cap['chars'], []
        for e in events:
            cost = len(content(e))
            if (cap['items'] is None or len(retained) < cap['items']) and cost <= left:
                left -= cost
                retained.append(e['event_id'])
        report.update(replayed_count=len(retained),
                      replay_matches_request=retained == actual if actual is not None else None)
    if not expected:
        return report
    report['positions'] = _positions(details, expected)
    if details.get('mode') == 1:
        report['gaps'].append('shadow')
    elif task.get('status') in ('disabled','empty_query'):
        report['expected_evidence'] = 'not_searched'
    elif actual is not None and expected in actual:
        report['expected_evidence'] = 'visible'
    elif expected in (ids or []):
        report['merged_rank'] = ids.index(expected) + 1
        report['expected_evidence'] = 'candidate_not_visible' if actual is not None else 'candidate'
        assembly = details.get('assembly', {})
        skipped = dict(assembly.get('skipped', []))
        reason = skipped.get('memory:' + expected, skipped.get(expected))
        if known and cap is not None:
            size = len(content(events[ids.index(expected)]))
            fits = size <= cap['chars'] and cap['items'] != 0
            report.update(chars=size, fits_first=fits)
            if reason in ('budget', 'selected_limit'):
                report['cause'] = 'capacity' if not fits else reason
        elif reason:
            report['cause'] = reason
    elif expected in dict(details.get('skipped', [])):
        report.update(expected_evidence='filtered_before_selection', cause=dict(details['skipped'])[expected])
    elif task.get('status') in ('completed', 'empty') and ids is not None:
        report['expected_evidence'] = 'absent_from_retained_candidates'
    return report


def audit(root, subject, *, limit=24, seed=0, anchor_sequence=None, record_id=None, expected=None,
          ask=None, investigate=None):
    """默认只查已有记录。需要模型重放时，显式传入隔离的 ask 和可选的只读快照查询。"""
    if not 1 <= limit <= 500 or not subject:
        raise ValueError('须指定主体，每次取样 1 至 500 次')
    if expected and not record_id:
        raise ValueError('应有材料只可用于指定的组装回执')
    if anchor_sequence is not None and anchor_sequence < 1:
        raise ValueError('入口序号无效')
    root = Path(root).resolve(strict=True)
    scope, rows = window(root, subject, min(500, max(64, 4 * limit)))
    if anchor_sequence is not None:
        rows = [s for s in rows if s['anchor_sequence'] == anchor_sequence]
    if record_id:
        rows = [s for s in rows if s.get('record_id') == record_id]
    records = originals(root, subject, WithdrawalPolicy(root), rotation=seed) if rows else []
    rows.sort(key=lambda x:_sample(seed, x['anchor_sequence']))
    samples = []
    for row in rows[:limit]:
        sample = dict(anchor_sequence=row['anchor_sequence'], record_id=row.get('record_id'),
                      revision=row['revision'], channel=row['channel'], delivery=row['final_status'],
                      retrieval=row['retrieval'], candidate_count=None, budget=None,
                      observation='unconfirmed', expected_evidence='unknown', cause='unknown',
                      gaps=['observation'], methods=[])
        target = None
        if row.get('input_text'):
            sample['methods'].append('forward')
            target, reason = target_for(row, records, seed)
            sample['reverse_sampling'] = reason
            if target:
                sample['methods'].append('reverse')
        if row.get('observation'):
            task = row['observation']
            sample.update(compare(task, expected))
            if sample['candidate_count'] and unpack(task.get('details'), {}).get('mode') != 1:
                sample['methods'].append('selection')
        if row.get('multiple_assemblies'):
            sample['gaps'].append('ambiguous_assembly')
        if not row.get('input_text'):
            sample['gaps'].append('original_input')
        if ask is not None:
            trials = {}
            for method in sample['methods']:
                if method == 'selection':
                    task = dict(row['observation'], method=method)
                else:
                    task = make_task(subject, row, method, target if method == 'reverse' else None)
                result = replay(task, root=root, subject=subject, ask=ask, investigate=investigate, seed=seed)
                trials[method] = dict(stop=result['stop'], calls=result.get('calls', 0),
                    searches=len(result.get('searches', [])), cited=len(result['source_ids']),
                    expected_cited=expected in result['source_ids'] if expected else None)
            sample['trials'] = trials
        samples.append(sample)
    return dict(scope=scope, seed=seed, requested=limit, selected=len(samples), samples=samples,
                targeted=bool(record_id or anchor_sequence), applied=False,
                gap_counts=Counter(k for row in samples for k in row['gaps']),
                replayed=ask is not None,
                note='按入口取样，每次机会只记一次。methods 表示可调查的方向，trials 仅记录隔离重放结果。'
                     '不重建未知历史排名。回执可见、实际采用和改善分别判断。')
