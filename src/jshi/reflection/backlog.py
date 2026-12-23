"""Read-only status of retained recall observations. No queue or model access."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import time

from jshi.core.data_space import MANIFEST, _read, context_for
from jshi.core.lineage import _purpose
from jshi.core.params import reflection_param as param
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import checked_path, database, has


# Leave the original stage intact for explicit recovery after repeated failures.
MAX_ATTEMPTS = 3


def _skip_reason(row, details, outcome):
    if outcome.get('evaluation_skipped'):
        return outcome['evaluation_skipped']
    if row.get('run_id'):
        if row.get('status') in ('disabled', 'empty_query'):
            return row['status']
        if details.get('mode') == 1:
            return 'shadow'
    return ''


def read_backlog(path, subject, *, now=None, space_id=None, run_purpose=None, run_id=None):
    """Count retained rows for one subject. Missing provenance never satisfies a filter.

    Each row counts once, even after a late correction. A pending projection is
    reported separately. Availability of foreground resources isn't observable here.
    """
    if not subject:
        raise ValueError('须指定回忆所属主体')
    path = Path(path)
    root = path.parent.resolve()
    now = time.time() if now is None else now
    bound = context_for(root)
    if bound and root != bound.root:
        raise ValueError('须指定当前档案根目录')
    policy = WithdrawalPolicy(root)
    manifest = bound.manifest if bound else _read(root) if checked_path(root, MANIFEST).exists() else {}
    if manifest:
        if (Path(manifest['root']) != root or manifest.get('subject_id') not in ('', None, subject)
                or (space_id and space_id != manifest['space_id'])
                or (run_purpose and run_purpose != manifest['run_purpose'])):
            raise ValueError('回忆积压查询与档案范围不符')
        space_id, run_purpose = manifest['space_id'], manifest['run_purpose']
    scope = dict(space_id=space_id, run_purpose=run_purpose, run_id=run_id)
    stages, blocked, skipped = Counter(), Counter(), Counter()
    pending = evaluated = projections = outside_scope = rechecks = unreadable = 0
    active = awaiting_slot = 0
    checked = {}
    oldest = None
    wait = float(param('RECALL_OUTCOME_WAIT_SECONDS'))
    with database(root, False, path.name) as db:
        if db is None or not has(db, 'observations'):
            return {'available': False, 'scope': scope}
        db.execute('BEGIN')
        exports = {r[0] for r in db.execute('SELECT observation FROM inner_rating_exports WHERE subject=?',
                                           (subject,))} if has(db, 'inner_rating_exports') else set()
        columns = {r['name'] for r in db.execute('PRAGMA table_info(observations)')}
        fields = ['id', 'stage', 'created', 'details', 'outcome', 'evaluation', 'status',
                  'retry_after', 'retry_count', 'run_id', 'recheck', 'activity_id']
        if policy.refs.get(subject):
            fields.extend(('payload', 'proposals'))
        selected = ','.join(k for k in fields if k in columns)
        for item in db.execute(f'SELECT {selected} FROM observations WHERE subject=?', (subject,)):
            row = dict(item)
            try:
                details, outcome, evaluation = (json.loads(row.get(k) or '{}')
                                                for k in ('details', 'outcome', 'evaluation'))
                if policy.intersects(subject, (row, details, outcome, evaluation,
                                               json.loads(row.get('payload') or '[]'),
                                               json.loads(row.get('proposals') or '[]'))):
                    continue
                if not all(isinstance(v, dict) for v in (details, outcome, evaluation)):
                    raise ValueError
                origin = details.get('origin') or {}
                if origin and (not isinstance(origin, dict) or any(not isinstance(origin.get(k), str) for k in scope)):
                    raise ValueError
            except (TypeError, ValueError):
                unreadable += 1
                continue
            identity = tuple(origin.get(k) for k in scope)
            if identity not in checked:
                checked[identity] = (not origin and not manifest) or (
                    bool(manifest and origin.get('run_id')) and
                    _purpose(root, manifest, dict(origin, subject_id=subject)) == run_purpose)
            if not checked[identity] or any(value is not None and origin.get(k) != value for k, value in scope.items()):
                outside_scope += 1
                continue
            stage = row['stage']
            stages[stage] += 1
            projections += row['id'] in exports
            evaluated += bool(evaluation.get('evaluated_at'))
            if reason := _skip_reason(row, details, outcome):
                skipped[reason] += 1
                continue
            if row.get('recheck'):
                rechecks += 1
            elif stage == 'done':
                continue
            pending += 1
            if stage in ('evaluate', 'reprocess', 'compare') and row.get('retry_count', 0) < MAX_ATTEMPTS:
                active += 1
            if row['created'] and 0 < row['created'] <= now:
                oldest = min(oldest or row['created'], row['created'])
            if row.get('retry_count', 0) >= MAX_ATTEMPTS:
                blocked['retry_exhausted'] += 1
            elif row.get('retry_after', 0) > now:
                blocked['retry_backoff'] += 1
            elif stage == 'waiting' and not row['created']:
                blocked['unknown_time'] += 1
            elif stage == 'waiting' and outcome.get('sampling') != 'directed' and row['created'] + wait > now:
                blocked['waiting_for_outcome'] += 1
            elif row['id'] in exports and stage == 'done':
                blocked['waiting_for_projection'] += 1
            elif stage in ('waiting', 'done'):
                awaiting_slot += 1
    slots = max(0, int(param('REFLECTION_OBSERVATIONS')) - active)
    if awaiting_slot > slots:
        blocked['queue_capacity'] = awaiting_slot - slots
    return dict(available=True, scope=scope, outside_scope=outside_scope, unreadable=unreadable,
                retained=sum(stages.values()), stages=dict(stages), evaluated=evaluated,
                skipped=dict(skipped), pending=pending, blocked=dict(blocked),
                pending_projection=projections, pending_recheck=rechecks,
                oldest_pending_age_seconds=now - oldest if oldest is not None else None)
