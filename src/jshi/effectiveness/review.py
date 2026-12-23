"""Scoped projections over receipts. Never infer adoption from a text match."""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
from time import monotonic

from jshi.core.data_space import context_for
from jshi.core.diagnostics import append_diagnostic
from jshi.core.exchange import _open, exchange
from jshi.core.knowledge import ReferenceNeed, knowledge_status, reference_status
from jshi.core.lineage import _purpose
from jshi.core.withdrawal_records import checked_path, database, has
from jshi.reflection.backlog import read_backlog
from jshi.models.review_budget import recorded_resources

logger = logging.getLogger(__name__)


def _history(db, subject, space, policy, event, limit):
    if not has(db, 'histories') or not {'space_id', 'run_purpose', 'run_id'} <= {
            row['name'] for row in db.execute('PRAGMA table_info(histories)')}:
        return
    rows = db.execute("""
        SELECT sequence,id,subject_id,space_id,run_purpose,run_id,created_at,source_ids,content FROM histories
        WHERE subject_id=? AND space_id=? AND run_purpose=? AND event_type=?
        ORDER BY sequence DESC LIMIT ?
    """, (subject, space['space_id'], space['run_purpose'], event, limit))
    verified = {}
    for row in rows:
        if row['run_id'] not in verified:
            verified[row['run_id']] = _purpose(Path(space['root']), space, dict(row)) == space['run_purpose']
        if not verified[row['run_id']]:
            continue
        refs = json.loads(row['source_ids'])
        content = json.loads(row['content'])
        if not policy.intersects(subject, [row['id'], refs, content]):
            yield row, content, refs


def _observations(db, subject, space, policy, records):
    if not has(db, 'observations'):
        return {}
    fields = {row['name'] for row in db.execute('PRAGMA table_info(observations)')}
    if not {'run_id', 'activity_id', 'details', 'outcome', 'evaluation', 'payload'} <= fields:
        return {}
    runs = [data['recall_run_id'] for _, data, _ in records if data.get('recall_run_id')]
    if not runs:
        return {}
    rows = db.execute("""SELECT run_id,activity_id,details,outcome,evaluation,payload
        FROM observations WHERE subject=? AND run_id IN (SELECT value FROM json_each(?))""",
        (subject, json.dumps(runs)))
    found = {}
    for row in rows:
        details, outcome, evaluation = (json.loads(row[k] or '{}') for k in ('details', 'outcome', 'evaluation'))
        origin = details.get('origin', {})
        if (not origin.get('run_id') or any(origin.get(k) != space[k] for k in ('space_id', 'run_purpose'))
                or policy.intersects(subject, [row['run_id'], row['activity_id'], details, outcome,
                                               evaluation, json.loads(row['payload'])])):
            continue
        found[origin['run_id'], row['activity_id'], row['run_id']] = details, outcome, evaluation
    return found


def _sample(record, observed, expected, traces):
    row, state, _ = record
    status = state.get('recall_status', 'unknown')
    sample = {'record_id': row['id'], 'activity_id': state.get('activity_id'),
              'resources': recorded_resources(state.get('resources')),
              'at': row['created_at'], 'retrieval': status, 'observation': 'unconfirmed',
              'candidate_count': state.get('recall_candidates'), 'visible_count': None,
              'reviewed_count': None, 'visible_insights': None, 'claimed_used': None,
              'delivery': None, 'adoption': 'unknown', 'effect': 'unknown'}
    link = observed.get((row['run_id'], state.get('activity_id'), state.get('recall_run_id')))
    if expected:
        sample['expected_evidence'] = 'not_searched' if status in ('disabled', 'empty_query') else 'unknown'
    if not link:
        return sample
    details, outcome, evaluation = link
    visible = set(outcome.get('model_visible_ids', ()))
    returned = outcome.get('response_status') == 'planned'
    main = outcome.get('main_ratings') or {}
    used = {item['ref'] for item in main.get('items', ()) if item.get('ref') in visible
            and item.get('used_in_reply') in ('alluded', 'relied')}
    for ref in set(details.get('candidate_ids', ())) | visible:
        if ref.startswith('insight:'):
            traces.setdefault(ref, []).append(dict(record_id=row['id'], visible=ref in visible if returned else None,
                                                    claimed_used=ref in used if main.get('items') else None))
    sample.update(observation='linked', candidate_count=len(details.get('candidate_ids', ())),
                  visible_count=len(visible) if returned else None,
                  assembled_count=len(visible), visible_insights=sum(
                      ref.startswith('insight:') for ref in visible) if returned else None,
                  reviewed_count=len(evaluation['reviewed_ids']) if 'reviewed_ids' in evaluation else None,
                  coverage=main.get('coverage') or evaluation.get('coverage') or 'unknown',
                  claimed_used=len(used) if main.get('items') else None,
                  delivery=outcome.get('delivery_status'), skipped=outcome.get('evaluation_skipped'),
                  truncated=details.get('truncated'), response=outcome.get('response_status'))
    # This is a user-selected expected reference. Never treat every unrelated
    # conversation in the window as a missed recall.
    if expected and status not in ('disabled', 'empty_query'):
        if expected in visible and returned:
            sample['expected_evidence'] = 'claimed_used' if expected in used else 'visible'
        elif expected in details.get('candidate_ids', ()):
            sample['expected_evidence'] = 'candidate_not_visible' if returned else 'candidate'
        elif any(ref == expected for ref, reason in details.get('skipped', ())):
            sample['expected_evidence'] = 'filtered_before_selection'
        elif status in ('completed', 'empty'):
            sample['expected_evidence'] = 'absent_from_retained_candidates'
    return sample


def _insights(db, subject, space, policy, traces, expected, limit):
    """Only explicitly linked later use. A lack of links says nothing about applicability."""
    if not has(db, 'insights') or 'origin' not in {r['name'] for r in db.execute('PRAGMA table_info(insights)')}:
        return []
    wanted = [k.removeprefix('insight:') for k in (*traces, expected or '') if k.startswith('insight:')]
    rows = db.execute("""SELECT id,created,payload,origin,outlets FROM insights WHERE subject=? AND
        (id IN (SELECT value FROM json_each(?)) OR id IN (
            SELECT id FROM insights WHERE subject=? ORDER BY created DESC LIMIT ?))
        ORDER BY created DESC""", (subject, json.dumps(wanted), subject, limit))
    result, checked = [], {}
    for row in rows:
        ref = 'insight:' + row['id']
        try:
            origin = json.loads(row['origin'])
            key = tuple(origin[k] for k in ('space_id', 'run_id', 'run_purpose'))
            if key not in checked:
                checked[key] = _purpose(Path(space['root']), space, dict(origin, subject_id=subject)) == space['run_purpose']
            if not checked[key] or policy.intersects(subject, [row['id'], ref, json.loads(row['payload'])]):
                continue
            result.append(dict(ref=ref, saved_at=datetime.fromtimestamp(row['created'], timezone.utc).isoformat(),
                               outlets=json.loads(row['outlets']), appearances=traces.get(ref, []),
                               adoption='unknown', effect='unknown'))
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    return result


def _followups(db, subject, request, policy):
    if not request or not all(has(db, name) for name in ('inner_requests', 'inner_runs', 'inner_followups')):
        return []
    rows = db.execute("""SELECT f.segment, f.stage, f.suggestion, f.occurred_at
        FROM inner_requests i JOIN inner_runs r ON i.job_id=r.job_id AND i.subject=r.subject
        JOIN inner_followups f ON r.subject=f.subject AND r.topic=f.topic AND r.job_id=f.proposal_job
        WHERE i.subject=? AND i.request_id=? ORDER BY f.rowid""", (subject, request))
    return [dict(stage=row['stage'], suggestion=row['suggestion'], at=row['occurred_at'])
            for row in rows if not policy.intersects(subject, [row['segment']])]


def cognition_review(root, subject, space, policy, limit, *, record_id=None, expected=None):
    """Sample before looking at recall outcomes. Never include raw queries or model prose."""
    if bool(record_id) != bool(expected):
        raise ValueError('请同时指定组装回执和独立核对过的预期原件')
    with database(root, False, 'subject.sqlite3') as db:
        records = list(_history(db, subject, space, policy, 'current_state_assembled', limit))
        reviews = list(_history(db, subject, space, policy, 'introspection_done', limit))
    if record_id:
        records = [r for r in records if r[0]['id'] == record_id]
        if not records or policy.intersects(subject, [expected, expected.removeprefix('insight:')]):
            raise ValueError('当前范围内没有可复核的回执或原件')
    with database(root, False, 'reflection_memory.sqlite3') as db:
        observed = _observations(db, subject, space, policy, records)
        traces = {}
        samples = [_sample(r, observed, expected, traces) for r in records]
        insights = _insights(db, subject, space, policy, traces, expected, limit)
        questions = []
        for row, data, _ in reviews:
            followups = _followups(db, subject, data.get('request_id'), policy)
            questions.append(dict(record_id=row['id'], at=row['created_at'],
                                  cognition_id=data.get('cognitive_content_id'),
                                  knowledge_status=knowledge_status(data),
                                  reference_status=data.get('reference_status', 'unknown'),
                                  waiting_for_evidence=bool(data.get('waiting_for') or data.get('open_question')
                                                            or data.get('knowledge_gap')),
                                  followups=followups))
    counts = Counter(s['retrieval'] for s in samples)
    return dict(scope='main_assemblies', sampled=len(samples), retrieval=dict(counts),
                observations_linked=sum(s['observation'] == 'linked' for s in samples),
                samples=samples, questions=questions, insights=insights)


def _reports(root, subject, space, policy, limit):
    """Read the revision trail without starting a writer or opening an archive."""
    from .memory_analyzer import ANALYZER_NAME
    recent = deque(maxlen=limit)
    verified = {}
    excluded = 0
    path = checked_path(root, 'effectiveness_reports.jsonl')
    if not path.is_file():
        return dict(available=False, revisions=[])
    with path.open('rb') as handle:
        for line in handle:
            try:
                row = json.loads(line)
                if row.get('subject_id') != subject or row.get('analyzer') != ANALYZER_NAME:
                    continue
                ids, source = row['activity_ids'], row['source']
                key = tuple(source[field] for field in ('space_id', 'run_id', 'run_purpose'))
                if key not in verified:
                    verified[key] = _purpose(root, space, dict(source, subject_id=subject)) == space['run_purpose']
                if (not verified[key] or not ids or not isinstance(ids, list) or len(set(ids)) != len(ids)
                        or policy.intersects(subject, [row['report_id'], ids])):
                    excluded += 1
                    continue
                findings = row['findings']
                decision, sample = findings['decision'], findings['sample']
                recent.append(dict(report_id=row['report_id'], batch_id=row['batch_id'], revision=row['revision'],
                                   revises=row.get('revises_report_id'), cutoff_at=sample['cutoff_at'],
                                   rated_activities=len(ids), coverage=sample['coverage'],
                                   evaluation_version=findings['evaluation']['version'],
                                   mechanism=findings['mechanism']['status'],
                                   decision={k: decision.get(k) for k in ('status', 'approved', 'applied',
                                             'improvement_verified', 'supersedes_suggestion_id')}))
            except (AttributeError, KeyError, ValueError, TypeError):
                excluded += 1
    return dict(available=True, scope='rated_activities_only', excluded=excluded,
                revisions=list(reversed(recent)))


def _match_topics(root, subject, topics, opportunities, policy):
    """Follow explicit original references, never a reusable player/input key or a time guess."""
    originals = {ref.removeprefix('segment:') for topic in topics for ref in topic['source_ids']}
    segments = {}
    with database(root, False, 'subject.sqlite3') as db:
        if has(db, 'experience_segments'):
            for key, raw in db.execute("""SELECT segment_id, json_extract(payload, '$.source_ids')
                    FROM experience_segments WHERE subject_id=?
                    AND segment_id IN (SELECT value FROM json_each(?))
                    AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0""",
                    (subject, json.dumps(sorted(originals)))):
                refs = json.loads(raw or '[]')
                if not policy.intersects(subject, [key, refs]):
                    segments[key] = refs
    for topic in topics:
        sources = set(topic['source_ids'])
        for ref in topic['source_ids']:
            sources.update(segments.get(ref.removeprefix('segment:'), ()))
        topic['matching_opportunities'] = sum(
            bool(sources.intersection(item['history_ids'] + item['known_activity_ids']))
            for item in opportunities)


def review(root, subject, *, limit=50, record_id=None, expected=None, anchor_sequence=None):
    """Read only. The gate and main-assembly windows have separate denominators."""
    from .opportunities import _audit, select_opportunity, summarize_opportunities
    if not 1 <= limit <= 500:
        raise ValueError('查询条数应在 1 至 500 之间')
    root = Path(root).resolve(strict=True)
    space, policy = _open(root, subject)
    cognition = cognition_review(root, subject, space, policy, limit, record_id=record_id, expected=expected)
    scope, opportunities = _audit(root, subject, limit)
    gate = summarize_opportunities(scope, opportunities)
    if anchor_sequence is not None:
        gate['selected'] = select_opportunity(scope, opportunities, anchor_sequence)
    handoffs = exchange(root, subject, limit=limit) if (root / 'subject.sqlite3').is_file() else dict(
        objective_notes=[], topics=[], configuration_history=[])
    if handoffs['topics']:
        _match_topics(root, subject, handoffs['topics'], opportunities, policy)
        for topic in handoffs['topics']:
            # A reviewed topic can carry a blocked claim. Do not expose its text.
            question = next((q for q in cognition['questions'] if q['record_id'] == topic['record_id']), None)
            if question and question['reference_status'] == 'not_connected':
                need = ReferenceNeed(400, topic['record_id'], topic['issue'], 'see_original_review', question['at'])
                topic['reference_status'] = reference_status(need).status
    return dict(space_id=space['space_id'], run_purpose=space['run_purpose'], limit=limit,
                as_of=datetime.now(timezone.utc).isoformat(), cognition=cognition,
                backlog=read_backlog(root / 'reflection_memory.sqlite3', subject),
                reports=_reports(root, subject, space, policy, limit),
                opportunities=gate, exchange=handoffs, level='L0', applied=False)


def record_cycle(process, subject, row):
    path = getattr(getattr(process, 'repository', None), 'path', None)
    if not path or context_for(path) is None:
        return
    append_diagnostic(Path(path).parent / 'review_cycles.jsonl', row, subject_id=subject)


def check_due(process, subject, *, busy, include_opportunities=True):
    """Check independent windows. Return False only if ratings were postponed."""
    effectiveness = getattr(process, 'effectiveness', None)
    if effectiveness is None:
        return True
    from .opportunities import audit_opportunities
    started = monotonic()
    path = getattr(getattr(process, 'repository', None), 'path', None)
    bound = context_for(path) if path else None
    ratings = 'deferred'
    if not busy():
        try:
            ratings = effectiveness.run_due(subject) or 'ok'
        except Exception:
            logger.exception('ratings check failed')
            ratings = 'failed'
    if not bound or bound.subject_id != subject:
        return ratings != 'deferred'
    cycle = dict(module=400, level='L0', ratings_status=ratings,
                 opportunities_status='not_due', reason='')
    if ratings == 'deferred':
        cycle['reason'] = 'foreground_busy'
    if include_opportunities:
        if ratings == 'deferred' or busy():
            cycle.update(opportunities_status='deferred', reason='foreground_busy')
        else:
            try:
                result = audit_opportunities(bound.root, subject, limit=100)
                # Re-read details under the withdrawal policy when inspecting a sample.
                samples = [{key: s[key] for key in ('anchor_sequence', 'category', 'channel', 'final_status')}
                           for s in result['samples']]
                cycle.update(opportunities_status='ok', counts=result['counts'], scope=result['scope'],
                             final_counts=result['final_counts'], samples=samples, version=result['version'])
            except Exception as exc:
                if (isinstance(exc, sqlite3.OperationalError) and
                        (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                    cycle.update(opportunities_status='deferred', reason='history_busy')
                else:
                    logger.exception('opportunity check failed')
                    cycle.update(opportunities_status='failed', reason='history_check_failed')
    statuses = (ratings, cycle['opportunities_status'])
    cycle['status'] = next((s for s in ('failed', 'incomplete', 'deferred') if s in statuses), 'ok')
    cycle['total_ms'] = round((monotonic()-started)*1000, 2)
    record_cycle(process, subject, cycle)
    return ratings != 'deferred'
