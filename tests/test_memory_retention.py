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


def test_correction_blocks_invalid_version_even_if_new_one_does_not_fit(store):
    old = seed(store,'每周两点')
    write(store, old)
    version = snapshot(store)[old]['created']
    new = seed(store, '取消原安排'*25, refs=('a','b'))
    with override_snapshot({'REFLECTION_MEMORY_BYTES':256}):
        assert not write(store, new, correction=True, replace=[(old,version)])
    assert not snapshot(store)
    assert not store.current_fragments('s', (RecalledFragment('insight:'+old,'event','每周两点'),))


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
