"""Synthetic recall observations only. No runtimes, live stores or model calls."""
import json
import sqlite3
import time
from contextlib import closing

import pytest

from jshi.core.data_space import prepare_space
from jshi.core.param_overlay import override_snapshot
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.reflection.backlog import MAX_ATTEMPTS, read_backlog
from jshi.reflection.memory_store import ReflectionMemoryStore


@pytest.fixture
def store(tmp_path):
    return ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')


def observe(store, run, *, subject='s', created=None, status='completed', mode=2, waiting=False):
    request = RecallRequestContext(subject, 'activity-' + run, 'session', '等多久', run_id=run,
                                   created_at=created or time.time(), mode=mode,
                                   object_ids=('p',), interlocutor_object_id='p')
    fragment = RecalledFragment('event-' + run, 'event', '等我讲完')
    store.observe_run(RecallCandidateBatch(request, (fragment,), status=status), (fragment,))
    if not waiting:
        store.link_run_outcome(run, [], {})


def finish(store, task, *, judgment='helpful', reprocess=False):
    event = 'event-' + task['run_id']
    answer = dict(feedback=[dict(event_id=event, judgment=judgment, reason='与原问题有关')],
                  needs_reprocess=reprocess)
    return store.finish_legacy_evaluation(task, answer, {event}, reprocess)


def test_alternation_survives_restart_and_resumes_in_progress_first(store):
    now = time.time()
    for index in (2, 1, 3):
        observe(store, str(index), created=now - 100 + index)
    first = store.next_recall('s')
    assert first['run_id'] == '1'
    assert store.next_recall('s') == first
    assert finish(store, first, reprocess=True)
    reopened = ReflectionMemoryStore(store.path)
    assert reopened.next_recall('s')['stage'] == 'reprocess'
    reopened.set_proposals(first['id'], [])
    newest = reopened.next_recall('s')
    assert newest['run_id'] == '3'
    assert finish(reopened, newest)
    observe(reopened, 'newer')
    assert reopened.next_recall('s')['run_id'] == '2'


def test_failed_item_is_deferred_without_holding_other_work(store):
    observe(store, 'first')
    observe(store, 'second')
    now = time.time()
    with pytest.raises(RuntimeError):
        with store.recall_attempt(store.next_recall('s'), now=now, ignore=(RuntimeError,)):
            raise RuntimeError('foreground')
    assert store.next_recall('s')['retry_count'] == 0
    for attempt in range(MAX_ATTEMPTS):
        task = store.next_recall('s', now=now)
        assert task['run_id'] == 'first'
        with pytest.raises(ValueError):
            with store.recall_attempt(task, now=now):
                raise ValueError('invalid review')
        assert store.next_recall('s', now=now)['run_id'] == 'second'
        if attempt == 0:
            assert read_backlog(store.path, 's', now=now)['blocked'] == {'retry_backoff': 1}
        now += 1000
    reopened = ReflectionMemoryStore(store.path)
    assert read_backlog(store.path, 's', now=now)['blocked'] == {'retry_exhausted': 1}
    assert reopened.next_recall('s', now=now)['run_id'] == 'second'
    # Force admits exhausted work, but does not let it block a healthy task.
    healthy = reopened.next_recall('s', now=now, force=True)
    assert healthy['run_id'] == 'second'
    assert finish(reopened, healthy)
    assert reopened.next_recall('s', now=now) is None
    assert reopened.next_recall('s', now=now, force=True)['run_id'] == 'first'
    reopened.link_delivery('activity-first', 'sent')
    assert reopened.next_recall('s', now=now)['retry_count'] == 0


def test_stale_feedback_does_not_rejuvenate_at_review_time(store):
    now = time.time()
    with override_snapshot({'REFLECTION_FEEDBACK_DAYS': 2}):
        observe(store, 'stale', created=now - 3 * 86400)
        observe(store, 'half', created=now - 86400)
        for _ in range(2):
            assert finish(store, store.next_recall('s'))
        scores = store.adjustments('s', '等多久', 'p', object_ids=('p',))
        assert scores == {'event-half': pytest.approx(0.175, abs=0.0001)}
        assert read_backlog(store.path, 's')['evaluated'] == 2


def test_late_receipt_revises_one_observation_and_waits_for_previous_export(store):
    now = time.time()
    observe(store, 'r', created=now - 500, waiting=True)
    first = store.next_recall('s', now=now)
    assert json.loads(first['details'])['wait_expired'] == 1
    assert json.loads(first['outcome'])['response_status'] == 'not_generated'
    assert finish(store, first)
    store.link_run_outcome('r', [], {})
    store.link_delivery('activity-r', 'sent')
    assert not store.next_recall('s')
    report = read_backlog(store.path, 's', now=now)
    assert report['pending_projection'] == report['pending_recheck'] == report['retained'] == 1
    assert report['blocked'] == {'waiting_for_projection': 1}
    previous = store.claim_projection('s', first['id'])
    assert json.loads(previous['outcome'])['response_status'] == 'not_generated'
    store.finish_projection('s', previous, success=True)
    task = store.next_recall('s')
    assert task['id'] == first['id'] and task['deep_owner'] == first['deep_owner']
    assert not finish(store, first)  # stale model result
    assert finish(store, task, judgment='irrelevant')
    store.link_delivery('activity-r', 'sent')
    store.fail_run('r', 'duplicate late failure')
    assert not store.next_recall('s')
    with store.connect() as db:
        row = db.execute('SELECT * FROM observations').fetchone()
        review = json.loads(row['evaluation'])
        assert review['revision'] == 2 and review['previous']['feedback'][0]['judgment'] == 'helpful'
        assert [r[0] for r in db.execute('SELECT effect FROM feedback')] == [-1]


def test_only_changed_evidence_can_invalidate_an_inflight_review(store):
    observe(store, 'r')
    task = store.next_recall('s')
    store.link_delivery('activity-r', 'cancelled')
    assert not finish(store, task)
    assert not store.pending_projection('s')
    assert finish(store, store.next_recall('s'))
    assert not finish(store, task)


def test_capacity_and_non_evaluating_runs_are_not_successes(store):
    with override_snapshot({'REFLECTION_OBSERVATIONS': 1}):
        observe(store, 'ready')
        observe(store, 'failed', waiting=True)
        store.fail_run('failed', 'failed')
        assert read_backlog(store.path, 's')['skipped'] == {'queue_capacity': 1}
        assert store.next_recall('s')['run_id'] == 'ready'
    observe(store, 'shadow', mode=1)
    observe(store, 'disabled', status='disabled')
    observe(store, 'empty', status='empty_query')
    observe(store, 'waiting', waiting=True)
    observe(store, 'other', subject='someone-else')
    report = read_backlog(store.path, 's')
    assert report['retained'] == 6 and report['pending'] == 2 and report['evaluated'] == 0
    assert report['blocked'] == {'waiting_for_outcome': 1}
    assert report['skipped'] == dict(shadow=1, disabled=1, empty_query=1, queue_capacity=1)


def test_backlog_read_is_scoped_and_excludes_withdrawn_evidence(tmp_path):
    root = tmp_path / 'test-space'
    with prepare_space(root, subject_id='s', run_purpose='test') as space:
        store = ReflectionMemoryStore(root / 'reflection_memory.sqlite3')
        observe(store, 'new')
        observe(store, 'withdrawn')
        observe(store, 'unknown')
        with store.connect() as db:
            db.execute("UPDATE observations SET details='{}' WHERE run_id='unknown'")
        assert read_backlog(store.path, 's', run_id=space.run_id)['retained'] == 2
        assert read_backlog(store.path, 's', run_id='elsewhere')['retained'] == 0
        with pytest.raises(ValueError):
            read_backlog(store.path, 'other')
    (root / 'withdrawals.json').write_text(json.dumps({'version': 1, 'entries': [
        dict(subject_id='s', state='applied', kind='memory', target_id='event-withdrawn',
             level='original', refs=['event-withdrawn'], pending=[])]}))
    report = read_backlog(store.path, 's')
    assert report['retained'] == report['outside_scope'] == 1
    assert '等我讲完' not in json.dumps(report, ensure_ascii=False)


def test_legacy_probe_does_not_create_or_migrate_databases(tmp_path):
    path = tmp_path / 'old.sqlite'
    assert not read_backlog(path, 's')['available'] and not path.exists()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE observations(id INTEGER,subject TEXT,stage TEXT,created REAL)')
        db.execute("INSERT INTO observations VALUES(1,'s','evaluate',10)")
    before = path.read_bytes()
    assert read_backlog(path, 's', now=60)['oldest_pending_age_seconds'] == 50
    assert path.read_bytes() == before


def test_timeout_cannot_overfill_queue_or_erase_pending_projection(store):
    now = time.time()
    with override_snapshot({'REFLECTION_OBSERVATIONS': 1}):
        observe(store, 'old', created=now - 500, waiting=True)
        observe(store, 'recent', created=now - 400, waiting=True)
        task = store.next_recall('s', now=now)
        assert task['run_id'] == 'old'
        assert read_backlog(store.path, 's', now=now)['blocked'] == {'queue_capacity': 1}
        assert finish(store, task)
        assert store.next_recall('s', now=now)['run_id'] == 'recent'
        observe(store, 'overflow')
        assert store.pending_projection('s') == {'id': task['id']}
        assert read_backlog(store.path, 's')['retained'] == 3


def test_foreign_observations_never_become_local_work_or_exports(tmp_path):
    with prepare_space(tmp_path / 'copy', subject_id='s', run_purpose='test') as space:
        store = ReflectionMemoryStore(space.root / 'reflection_memory.sqlite3')
        observe(store, 'inherited')
        original = store.next_recall('s')
        assert finish(store, original)
        observe(store, 'elsewhere')
        observe(store, 'unknown')
        with store.connect() as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.origin.space_id','other')")
            db.execute("UPDATE observations SET details='{}' WHERE run_id='unknown'")
        assert not store.pending_projection('s')
        assert not store.claim_projection('s', original['id'])
        assert not store.next_recall('s', force=True)
        with override_snapshot({'REFLECTION_OBSERVATIONS': 1}):
            observe(store, 'local')
            assert store.next_recall('s')['run_id'] == 'local'
        report = read_backlog(store.path, 's')
        assert report['outside_scope'] == 3 and report['pending'] == 1


def test_legacy_review_and_rating_handoff_commit_together(store, monkeypatch):
    observe(store, 'r')
    task = store.next_recall('s')

    def broken(*args, **kwargs):
        raise RuntimeError('write interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(store, 'save_evaluation', broken)
        with pytest.raises(RuntimeError):
            finish(store, task)
    assert store.next_recall('s') == task
    assert not store.pending_projection('s')
    assert not store.adjustments('s', '等多久', 'p', object_ids=('p',))
    assert finish(store, task)
    reopened = ReflectionMemoryStore(store.path)
    assert reopened.pending_projection('s') == {'id': task['id']}
    assert not reopened.next_recall('s')


def test_broken_projection_yields_to_other_ratings_without_losing_ownership(store):
    observe(store, 'first')
    first = store.next_recall('s')
    assert finish(store, first)
    observe(store, 'second')
    second = store.next_recall('s')
    assert finish(store, second)
    store.finish_projection('s', store.claim_projection('s', first['id']), success=False)
    assert store.pending_projection('s')['id'] == second['id']
    store.finish_projection('s', store.claim_projection('s', second['id']), success=True)
    assert store.pending_projection('s')['id'] == first['id']


def test_one_unreadable_record_cannot_block_healthy_work(store):
    observe(store, 'a')
    observe(store, 'b')
    with store.connect() as db:
        db.execute("UPDATE observations SET details='broken' WHERE run_id='a'")
    assert store.next_recall('s')['run_id'] == 'b'
    assert read_backlog(store.path, 's')['unreadable'] == 1
