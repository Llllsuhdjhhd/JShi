"""Isolated model decisions, transaction limits, index catch-up and expiry."""
import json
import time
from types import SimpleNamespace

import pytest

from jshi.core.param_overlay import override_snapshot
from jshi.memory.port import RecalledFragment
from jshi.memory.shell import MemoryShell
from jshi.reflection import retention
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.reflection.result_evaluation import ReflectionResultEvaluator
from jshi.skill.base import SkillError


@pytest.fixture
def store(tmp_path):
    return ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')


def seed(store, text, refs=('a',), actor='P'):
    key, = store.add_candidates('s', [dict(content=text, relation='同一约定', source_ids=list(refs))],
                                set(refs), actor)
    return key


def write(store, key, **choice):
    return store.admit('s', [key], 0, choices={key:choice})


def snapshot(store):
    with store.connect() as db:
        return {r['id']:dict(r) for r in db.execute('SELECT * FROM insights')}


def test_tightening_considers_crossing_and_important_never_overflows(store):
    key = seed(store, '重要例外' * 20)
    with override_snapshot({'REFLECTION_MEMORY_BYTES':700}):
        assert not write(store, key)
        assert write(store, key, important=True)
        assert not write(store, key, important=True)
        big = seed(store, '不可超出容量' * 40)
        assert not write(store, big, important=True)
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM memory_growth').fetchone()[0] == 1
        assert retention.budget(db, 's', time.time())['used'] == snapshot(store)[key]['bytes']


def test_daily_deferred_and_rolling_growth_without_repeat_judgment(store):
    first = seed(store, '时间按周调整')
    second = seed(store, '周末照旧')
    with override_snapshot({'REFLECTION_DAY_BYTES':300, 'REFLECTION_YEAR_BYTES':600}):
        assert write(store, first)
        assert not write(store, second)
        retention.maintain(store, 's', time.time()+86401)
        assert set(snapshot(store)) == {first,second}
        with store.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM memory_deferred').fetchone()[0] == 0
            assert retention.budget(db,'s', time.time()+367*86400)['year_left'] == 600
        assert not write(store, seed(store,'重要约定'*12), important=True)


def test_complete_replacement_keeps_original_and_independent_experience(store):
    old = seed(store, '周末另定' * 20)
    store.admit('s', [old], 0, outlets={old:['personal_experience', 'memory']}, choices={})
    old_row = snapshot(store)[old]
    target = [(old, old_row['created'])]
    for key in [seed(store,'他人', actor='B'), seed(store,'无关', refs=('b',))]:
        assert not write(store, key, replace=target)
    merged = seed(store,'周末另定，临时变更以通知为准', refs=('a','b'))
    with override_snapshot({'REFLECTION_MEMORY_BYTES':old_row['bytes']}):
        assert write(store, merged, replace=target)
        assert not write(store, seed(store,'过时替换'), replace=target)
    rows = snapshot(store)
    assert json.loads(rows[old]['outlets']) == ['personal_experience']
    assert json.loads(rows[merged]['payload'])['source_ids'] == ['a','b']
    assert not write(store, seed(store,'周末另定'*20))
    with store.connect() as db:
        assert db.execute('SELECT SUM(added) FROM memory_growth').fetchone()[0] == old_row['bytes']


def correction(store):
    old = seed(store, '每周两点')
    assert write(store, old)
    new = seed(store, '改为每周三点', refs=('a', 'b'))
    return old, new, dict(correction=True, replace=[(old, snapshot(store)[old]['created'])])


@pytest.mark.parametrize('limit', [{'REFLECTION_DAY_BYTES':1}, {'REFLECTION_TIGHTEN_PERCENT':0}])
def test_only_verified_correction_bypasses_soft_limits_and_charges_net_growth(store, limit):
    old, new, choice = correction(store)
    before = snapshot(store)[old]['bytes']
    with override_snapshot(limit):
        assert not write(store, new, correction=True)
        assert not write(store, seed(store, '没有新依据'), **choice)
        assert not write(store, new, correction=True, replace=choice['replace'] * 2)
        assert set(snapshot(store)) == {old}
        assert write(store, new, **choice)
        assert not write(store, new, **choice)
    current = snapshot(store)[new]
    item = json.loads(current['payload'])
    assert item['supersedes'] == ['insight:' + old] and not item.get('important')
    with store.connect() as db:
        assert db.execute('SELECT successor FROM memory_retired').fetchone()[0] == new
        assert db.execute('SELECT added FROM memory_growth WHERE id=?', (new,)).fetchone()[0] == current['bytes'] - before
        assert db.execute('SELECT COUNT(*) FROM memory_deferred').fetchone()[0] == 0


@pytest.mark.parametrize('hard', ['REFLECTION_MEMORY_BYTES', 'REFLECTION_YEAR_BYTES'])
def test_hard_limit_retires_now_then_recovers_verified_correction_once(store, hard):
    old, new, choice = correction(store)
    now = time.time()
    with override_snapshot({hard:256, 'REFLECTION_DAY_BYTES':1, 'REFLECTION_TIGHTEN_PERCENT':0}):
        assert not write(store, new, **choice)
        assert not snapshot(store)
        fragment = RecalledFragment('insight:'+old, 'event', '每周两点', kind='reflection_insight',
                                    object_id='P', source_ids=('a',))
        assert not store.current_fragments('s', (fragment,))
        assert not write(store, new, **choice)
        assert not write(store, new)  # A later sample comparison must not erase the verified decision.
        reopened = ReflectionMemoryStore(store.path)
        retention.maintain(reopened, 's', now+86401)
        assert not snapshot(store)
        with store.connect() as db:
            assert db.execute('SELECT successor FROM memory_retired').fetchone()[0] == ''
            assert db.execute('SELECT id FROM memory_deferred').fetchone()[0] == new
            assert db.execute('SELECT COUNT(*) FROM memory_growth').fetchone()[0] == 1
    # Hard capacity was restored before the next daily retry. No second soft gate
    # and no credit for the bytes already released in an earlier transaction.
    with override_snapshot({'REFLECTION_DAY_BYTES':1, 'REFLECTION_TIGHTEN_PERCENT':0}):
        retention.maintain(reopened, 's', now+86402)
        retention.maintain(store, 's', now+86402)
    current = snapshot(store)[new]
    assert json.loads(current['payload'])['supersedes'] == ['insight:' + old]
    with store.connect() as db:
        assert db.execute('SELECT successor FROM memory_retired').fetchone()[0] == new
        assert db.execute('SELECT COUNT(*) FROM memory_deferred').fetchone()[0] == 0
        assert [r[0] for r in db.execute('SELECT added FROM memory_growth WHERE id=?', (new,))] == [current['bytes']]


@pytest.mark.parametrize('hard', ['REFLECTION_MEMORY_BYTES', 'REFLECTION_YEAR_BYTES'])
def test_correction_recovers_as_occupancy_expires_or_growth_ages_out(store, hard):
    _, new, choice = correction(store)
    other = seed(store, '月底作废的其他事项')
    now = time.time()
    assert write(store, other, valid_until=now+120)
    cap = sum(row['bytes'] for row in snapshot(store).values())
    with override_snapshot({hard:cap}):
        assert not write(store, new, **choice)
        retention.maintain(store, 's', now+121)
        if hard == 'REFLECTION_YEAR_BYTES':
            assert not snapshot(store)  # Expiry alone does not refund annual growth.
            retention.maintain(store, 's', now+365*86400+121)
        assert set(snapshot(store)) == {new}


def test_failed_publish_rolls_back_then_concurrent_maintenance_charges_once(store):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    old, new, choice = correction(store)
    with override_snapshot({'REFLECTION_MEMORY_BYTES':256}):
        assert not write(store, new, **choice)
    with store.connect() as db:
        db.execute("""CREATE TRIGGER failed_insert BEFORE INSERT ON insights
            BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
    now = time.time()
    with pytest.raises(sqlite3.IntegrityError, match='injected failure'):
        retention.maintain(store, 's', now)
    with store.connect() as db:
        assert db.execute('SELECT successor FROM memory_retired WHERE id=?', (old,)).fetchone()[0] == ''
        assert db.execute('SELECT id FROM memory_deferred').fetchone()[0] == new
        db.execute('DROP TRIGGER failed_insert')
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(retention.maintain, store, 's', now) for _ in range(2)]
        for task in tasks:
            task.result()
    assert set(snapshot(store)) == {new}
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM memory_growth WHERE id=?', (new,)).fetchone()[0] == 1


@pytest.mark.parametrize('reason', ['expiry', 'withdrawal', 'sample_changed', 'scope_changed'])
def test_pending_correction_cannot_be_published_after_invalidation(store, reason):
    old, new, choice = correction(store)
    now = time.time()
    with override_snapshot({'REFLECTION_MEMORY_BYTES':256}):
        assert not write(store, new, valid_until=now+120, **choice)
    if reason == 'withdrawal':
        from jshi.core.withdrawal import apply_withdrawal
        apply_withdrawal(store.path.parent, 's', 'insight', new, 'derived')
    elif reason == 'sample_changed':
        with store.connect() as db:
            db.execute("UPDATE pressure SET payload=json_set(payload,'$.source_ids[1]','unrelated') WHERE id=?", (new,))
    elif reason == 'scope_changed':
        store._local = (False, 'copied-space', 'trial')
    retention.maintain(store, 's', now+121 if reason == 'expiry' else now+1)
    assert not snapshot(store)
    with store.connect() as db:
        assert db.execute('SELECT successor FROM memory_retired WHERE id=?', (old,)).fetchone()[0] == ''
        assert db.execute('SELECT COUNT(*) FROM memory_deferred').fetchone()[0] == 0


def test_pressure_prefers_pending_corrections_but_trim_still_cancels_them(store):
    _, new, choice = correction(store)
    ordinary = seed(store, '普通项')
    with override_snapshot({'REFLECTION_MEMORY_BYTES':256}):
        assert not write(store, new, **choice)
    with override_snapshot({'REFLECTION_PRESSURE_BYTES':300}):
        store.order_and_trim('s', [ordinary, new])
        assert [r['id'] for r in store.samples('s')] == [new]
    other = seed(store, '原来周一', refs=('c',))
    assert write(store, other)
    next_item = seed(store, '改为周二', refs=('c', 'd'))
    with override_snapshot({'REFLECTION_MEMORY_BYTES':256}):
        assert not write(store, next_item, correction=True, replace=[(other, snapshot(store)[other]['created'])])
    with override_snapshot({'REFLECTION_PRESSURE_BYTES':300}):
        store.order_and_trim('s', [next_item, new])
        assert [r['id'] for r in store.samples('s')] == [next_item]
    retention.maintain(store, 's', time.time()+86401)
    assert set(snapshot(store)) == {next_item}
    with store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM memory_deferred').fetchone()[0] == 0


def test_expiry_does_not_wait_for_backend_reconciliation(store, monkeypatch):
    now = time.time()
    key = seed(store, '只限今日')
    assert write(store, key, valid_until=now+100)
    item = RecalledFragment('insight:'+key, 'event', '只限今日', kind='reflection_insight',
                            object_id='P', source_ids=('a',))
    from dataclasses import replace
    assert not store.current_fragments('s', (replace(item, object_id='B'), replace(item, source_ids=('z',))))
    assert not store.recall_insights('s', '只限今日', None, 3)
    assert store.current_fragments('s', (item,))
    monkeypatch.setattr(retention.time,'time', lambda:now+101)
    assert not store.current_fragments('s', (item,))
    assert not store.recall_insights('s','只限今日','P',3)
    retention.maintain(store,'s',now+101)
    assert not snapshot(store)


def test_comparison_limits_and_known_references_only(store):
    old = seed(store, '仍然有效')
    write(store, old)
    new = seed(store, '仅限本周')
    sample = [s for s in store.samples('s') if s['id']==new]
    info, existing = retention.alternatives(store,'s',sample)
    sample[0].update(budget=info, existing=existing)
    def answer(payload, replace):
        assert old not in json.dumps(payload) and payload['existing'][0]['id']=='R1'
        return dict(ordered_ids=['S1'], reasons=[dict(id='S1', reason='有明确例外')], standard='',
                    admit_ids=['S1'], discard_ids=[], outlets=[dict(id='S1', kinds=['memory'],replace=replace)])
    for refs in [['R2'],['R1','R1']]:
        with pytest.raises(SkillError):
            ReflectionResultEvaluator().compare(sample, '', False, lambda p:answer(p,refs))
    decision = ReflectionResultEvaluator().compare(sample, '', False, lambda p:answer(p,['R1']))
    assert decision.choices[new]['replace'] == [(old,snapshot(store)[old]['created'])]


def test_failed_receipt_is_retryable_without_lexical_fallback_or_lost_racing_change(store):
    first, second = seed(store,'等对方说完'), seed(store,'停顿时别急')
    write(store, first)
    seen = []
    def initial(subject, rows):
        seen.append(rows)
        if len(seen)==1:
            return {'ids':[], 'active':0}
        write(store, second)
        return {'ids':['insight:'+first], 'active':1}
    def incremental(subject, rows, removed):
        assert [r['id'] for r in rows] == [second] and not removed
        return {'ids':['insight:'+second], 'active':2}
    shell = MemoryShell(SimpleNamespace(supports_derived=True, sync_derived=initial, apply_derived=incremental,
                                       recall=lambda *args,**kwargs:()))
    shell.reflection_store = store
    with pytest.raises(ValueError):
        shell.sync_derived('s')
    assert not shell.recall('s','等对方说完',object_id='P',limit=5)
    assert shell.sync_derived('s')['full']
    assert not shell.sync_derived('s')['full']
    assert shell.sync_derived('s')['status']=='unchanged'
    with store.connect() as db:
        receipt = db.execute('SELECT * FROM memory_receipt WHERE subject=?', ('s',)).fetchone()
        assert receipt['published'] == 2 and receipt['last_full'] is not None


def test_budget_resumes_after_restart_and_low_yield_tapers(store):
    with override_snapshot({'REFLECTION_INQUIRY_HOURLY_CALLS':1, 'REFLECTION_SAMPLE_PERCENT':10}):
        assert store.reserve_inquiry('s', 10) is None
        reopened = ReflectionMemoryStore(store.path)
        assert reopened.reserve_inquiry('s', 12) == 3610
        assert reopened.reserve_inquiry('other', 12) is None
        assert reopened.reserve_inquiry('s', 3610) is None
        assert [store.sample_rate(n) for n in (0,8,16,24,32)] == [10,5,2,1,1]


def test_late_missing_can_reopen_previously_unsampled_record(store):
    from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT':0}):
        request=RecallRequestContext('s','a','b','问题')
        store.observe_run(RecallCandidateBatch(request,assembly={'memory_chars':50},status='empty'), ())
        store.link_run_outcome(request.run_id, [], {})
        assert store.pending('s') is None
        store.link_run_outcome(request.run_id, [], {'coverage':'missing'})
        assert json.loads(store.pending('s')['outcome'])['sampling']=='directed'


def test_semantic_rollback_never_mixes_both_paths(store):
    key = seed(store,'等对方说完')
    write(store,key)
    backend = SimpleNamespace(supports_derived=True, recall=lambda *a,**kw: () if not kw['include_derived'] else None)
    shell = MemoryShell(backend)
    shell.reflection_store=store
    with override_snapshot({'REFLECTION_SEMANTIC_ENABLED':0}):
        item, = shell.recall('s','等对方说完',object_id='P',limit=2)
        assert item.event_id=='insight:'+key
        assert not shell.recall('s','等对方说完',limit=2)


def test_untrusted_legacy_rows_are_held_without_blocking_healthy_rows(store):
    key = seed(store,'合法记录')
    write(store,key)
    with store.connect() as db:
        db.execute("INSERT INTO insights(subject,id,payload,created,outlets) VALUES ('s','bad','{}',1,'invalid')")
    shell = MemoryShell(SimpleNamespace(supports_derived=True,
                        sync_derived=lambda s,rows:dict(active=len(rows),ids=[x['id'] for x in rows])))
    shell.reflection_store=store
    receipt = shell.sync_derived('s')
    assert receipt['held']==1 and receipt['ids']==[key]
