"""只用隔离档案、明确回执和可复现的模型替身。"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.core.contracts import SubjectState
from jshi.core.data_space import prepare_space
from jshi.core.evidence import origin
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.experienceledger.sqlite import SqliteExperienceLedger
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.models import ModelRequest
from jshi.models.prompt import build_system, build_user
from jshi.reflection import inquiry, inquiry_sources
from jshi.reflection.inquiry_replay import audit, compare, replay
from jshi.reflection.memory_store import ReflectionMemoryStore, dump
from jshi.skill.base import SkillError
from jshi.subject.domain import HistoryKind, HistoryRecord
from jshi.subject.repository import SubjectRepository


NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


def answer(decision='enough', *, query='', refs=(), alternative=(), **fields):
    return dict(decision=decision, reason='核对本次日期与变更条件', query=query, refs=list(refs),
                alternative=list(alternative), **fields)


def candidate(ident='private-base', text='通常两点', actor='private-actor'):
    return dict(event_id=ident, text=text, content=text, object_id=actor, score=0.812345,
                interlocutor_object_ids=[actor], occurred_at=(NOW-timedelta(days=1)).isoformat(),
                source_ids=['private-source'], kind='fact')


def selection():
    items = [candidate(), candidate('private-more', '本周改三点'), candidate('private-long', '旧会议纪要的全部细节与经过')]
    return dict(run_id='private-run', created=NOW.timestamp(), object_id='private-actor', query='服务器的检索词',
                subject='stone', status='completed', payload=dump(items), details=dump(dict(
                    candidate_ids=[e['event_id'] for e in items], input_text='这次几点过去？', mode=2,
                    assembly=dict(memory_chars=9, selected_limit=2, skipped=[['memory:private-long','budget']]),
                    lineage=[dict(query_index=1, lanes={'recent':dict(stage='fused', ids=['private-more'])},
                                  returned_ids=['private-base','private-more','private-long'])])),
                outcome=dump(dict(model_visible_ids=['private-base'], response_status='planned',
                                  planned_response='不能先泄露的回答')))


def test_blind_selection_equal_budget_and_role_codes(tmp_path):
    def ask(packet):
        material = dump(packet)
        assert all(s not in material for s in ('服务器','private-', '泄露', '0.812345', 'planned','selected_limit'))
        assert packet['task'] == 'select' and packet['budget'] == dict(chars=9, items=2)
        assert all(e['speakers'] == [packet['speaker']] and e['sources'] == ['S1'] for e in packet['events'])
        refs = [e['ref'] for e in packet['events'] if e['chars'] <= 5]
        return answer(refs=refs, proposal=dict(content='这次例外只限本周', relation='时间修订', refs=refs))
    result = replay(selection(), root=tmp_path, subject='stone', ask=ask)
    assert result['comparison'] == dict(actual=['private-base'], budget=dict(chars=9,items=2),
                                         count=3, truncated=None, selected_chars=9,
                                         selected_ids=result['source_ids'], alternative_ids=[])
    assert set(result['source_ids']) == {'private-base', 'private-more'}
    assert result['proposals'][0]['person_scope'] == 'private-actor'
    assert result['done'] and result['calls'] == 1
    assert list(tmp_path.iterdir()) == []


def test_actual_prompt_excludes_current_clock_commitments_and_feedback():
    skill = inquiry.InquiryThought(None)
    request = ModelRequest(purpose='introspection', cognition_mode='recall_inquiry', now=NOW,
            subject_state=SubjectState('private-id', '', '', commitments=('不能泄露',)),
            input_text=dump({'task':'need'}), system_extra=skill.system_extra(), wake_context='不能泄露')
    assert '【这一步要弄清什么】' in build_user(request)
    assert '没有可核实的前文' in build_user(request) and '不能泄露' not in build_user(request)
    assert request.input_text not in build_user(request)
    assert skill.instruction in build_system(request) and '不能泄露' not in build_system(request)
    assert '2026' not in build_system(request)
    with pytest.raises(SkillError):
        skill.parse(answer('lookup'))


@pytest.mark.parametrize('bad', ['unavailable', 'duplicated'])
def test_invalid_selections_are_never_accepted(tmp_path, bad):
    def ask(packet):
        refs = [e['ref'] for e in packet['events']]
        if bad == 'unavailable':
            return answer(refs=['private-base'])
        return answer(refs=[refs[0]] * 2)
    with pytest.raises(SkillError):
        replay(selection(), root=tmp_path, subject='stone', ask=ask)


@pytest.mark.parametrize('over', ['selected', 'alternative'])
@pytest.mark.parametrize('chars,limit', [(8, 2), (9, 1)])
def test_one_excess_does_not_retry_or_corrupt_the_other_selection(tmp_path, over, chars, limit):
    task = selection()
    details = json.loads(task['details'])
    details['assembly'].update(memory_chars=chars, selected_limit=limit)
    task['details'] = dump(details)
    def ask(packet):
        refs = sorted((e['ref'] for e in packet['events'] if e['chars'] <= 5))
        return answer(refs=refs if over == 'selected' else refs[:1],
                      alternative=refs if over == 'alternative' else refs[:1],
                      proposal=dict(content='改期仅限当周', relation='例外', refs=refs[:1]))
    result = replay(task, root=tmp_path, subject='stone', ask=ask)
    assert result['calls'] == 1 and result['done']
    key = over + '_budget_exceeded'
    assert result['comparison'][key] == compare(dict(task, inquiry=result))[key] == dict(chars=9, items=2)
    assert not result['comparison'][over + '_ids']
    if over == 'selected':
        assert result['stop'] == 'budget_exceeded' and result['decision'] == 'unknown'
        assert result['alternative_ids'] and not result['source_ids'] and not result['proposals']
    else:
        assert result['stop'] == 'enough' and not result['alternative_ids']
        assert len(result['source_ids']) == len(result['proposals']) == 1


def test_forward_hides_events_until_lookup_and_stops_on_repeated_direction(tmp_path):
    task = dict(selection(), method='forward')
    calls = []
    def ask(packet):
        calls.append(packet['task'])
        if packet['task'] == 'need':
            assert 'events' not in packet and '通常两点' not in dump(packet)
            return answer('lookup', query='会议改期')
        assert packet['task'] == 'verify' and packet['already_searched'] == ['会议改期']
        assert [e['text'] for e in packet['events']] == ['原句']
        return answer('lookup', query='会议 改期', refs=['E1'])
    def investigate(subject, query, *, object_id, cutoff, limit):
        assert (subject, query, object_id, cutoff, limit) == ('stone','会议改期','private-actor',NOW.timestamp(),20)
        calls.append('read')
        return dict(fragments=(RecalledFragment('prior', 'event', '原句', content='摘要',
                          occurred_at=NOW-timedelta(days=1)), RecalledFragment('unknown','event','时间缺失'),
                          RecalledFragment('later', 'event', '后来纠正', occurred_at=NOW+timedelta(seconds=1))),
                    errors={'long_term':'offline'}, lanes={'recent':{'ids':['prior']}})
    result = replay(task, root=tmp_path, subject='stone', ask=ask, investigate=investigate)
    assert result['searches'][0]['errors'] == ['long_term'] and not result['searches'][0]['historical']
    assert result['stop'] == 'repeated_query' and result['source_ids'] == ['prior']
    assert calls == ['need','read','verify']


def test_unknown_is_not_wrong_and_no_fallback_to_reinforcing_recall(tmp_path):
    task = dict(selection(), payload='[]')
    result = replay(task, root=tmp_path, subject='stone', ask=lambda _:answer('lookup', query='变更'))
    assert result['stop'] == 'no_new_evidence' and result['proposals'] == []
    assert result['searches'][0]['errors'] == ['unsupported'] and result['calls'] == 1
    assert replay(task, root=tmp_path, subject='stone', ask=lambda _:answer('irrelevant'))['calls'] == 1


def test_reverse_hides_target_and_independent_need_before_reveal(tmp_path):
    task = dict(selection(), method='reverse', target=candidate('private-id','本周三点'), payload='[]')
    requests = []
    def ask(packet):
        requests.append(packet)
        return answer('irrelevant')
    result = replay(task, root=tmp_path, subject='stone', ask=ask)
    assert result['calls'] == 2 and result['stop'] == 'irrelevant' and not result['proposals']
    assert '三点' not in dump(requests[0]) and 'reverse' not in dump(requests[0])
    assert '本周三点' in dump(requests[1]) and 'private-' not in dump(requests[1])
    task['target']['occurred_at'] = NOW.isoformat()
    assert replay(task, root=tmp_path, subject='stone', ask=ask)['stop'] == 'unavailable_target'


def test_withdrawal_before_resume_is_terminal(tmp_path):
    store = SimpleNamespace(path=tmp_path / 'reflection_memory.sqlite3', withdrawal_policy=WithdrawalPolicy(tmp_path))
    store.withdrawal_policy.refs['stone'] = {'private-source'}
    result = inquiry.step(SimpleNamespace(store=store), 'stone', selection())
    assert result['stop'] == 'withdrawn' and result['done'] and '通常' not in dump(result)


def test_replay_reports_capacity_but_never_invents_missing_versions(tmp_path):
    task = selection()
    report = compare(task, 'private-long')
    assert not report['fits_first'] and report['cause'] == 'capacity' and report['merged_rank'] == 3
    assert compare(task, 'private-more')['positions'][0]['ranks'] == [1]
    details = json.loads(task['details'])
    details.pop('assembly')
    report = compare(dict(task,details=details), 'private-long')
    assert report['budget'] is None and 'fits_first' not in report and report['cause'] == 'unknown'
    assert compare(dict(task, payload='[]'), 'private-long')['versions_known'] is False
    assert compare(dict(task, details=dict(details, mode=1)), 'private-more')['expected_evidence'] == 'unknown'
    with pytest.raises(ValueError):
        audit(tmp_path, 'stone', expected='some-id')


def record(repo, event, *, refs=(), **data):
    row = HistoryRecord(subject_id='stone', event_type=event, kind=HistoryKind.FACT,
                        content=data, source_ids=refs)
    repo.add_history(row)
    return row.id


def seed_segment(root):
    path = root / 'subject.sqlite3'
    stamp = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    e = dict(segment_id='segment', subject_id='stone', actor_kind='external', output_kind='external_input',
             text_raw='只有本周改到三点', actor_object_id='speaker', occurred_at=stamp, source_ids=['original'],
             **origin(path))
    with closing(sqlite3.connect(path)) as db, db:
        SqliteExperienceLedger._create_tables(db)
        db.execute('INSERT INTO experience_segments VALUES(?,?,?,?)', ('stone',1,'segment',dump(e)))
        receipt = dict(stored_marks={'segment':['recalled']}, ingested_at=stamp)
        db.execute('INSERT INTO experience_ingest VALUES(?,?,?,?)', ('stone',1,'ingest',dump(receipt)))


def test_read_only_join_dedup_and_reverse_without_semantic_hit(tmp_path, monkeypatch):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        seed_segment(tmp_path)
        record(repo, 'external_input', text='不相关原话', object_id='speaker', object_status='confirmed')
        fact = record(repo, 'external_input', text='周五出发时间', object_id='speaker', object_status='confirmed')
        record(repo, 'activity_created', refs=(fact,), kind='external', activity_id='main')
        request = RecallRequestContext('stone','main','s','问句',interlocutor_object_id='speaker')
        supplied = RecalledFragment('recalled','event','本周改三点')
        batch = RecallCandidateBatch(request, candidates=(supplied,), assembly=dict(memory_chars=3,
                            selected_limit=None, skipped=[['memory:recalled','budget']]))
        store.observe_run(batch, ())
        store.link_run_outcome(request.run_id, [], {})
        receipt = record(repo, 'current_state_assembled', refs=(fact,), activity_id='main',
                         recall_run_id=request.run_id, recall_status='completed')
        repo.flush_history()
        monkeypatch.setattr(inquiry_sources, 'param', lambda k: 100 if k.endswith('PERCENT') else 24000)
        executor = SimpleNamespace(store=store,checkpoint=lambda:None)
        tasks = []
        for _ in range(5):
            task = inquiry.discover(executor, 'stone')
            if not task:
                break
            tasks.append(task)
            ident = store.enqueue_thought('stone', 'inquiry', task, task['theme'])
            store.finish_thought(ident)
        assert sorted(t['method'] for t in tasks) == ['forward','reverse','reverse']
        assert all(t['target']['event_id'] == 'segment' for t in tasks if t['method']=='reverse')
        assert inquiry.discover(executor, 'stone') is None
        before = (tmp_path/'reflection_memory.sqlite3').read_bytes()
        results = audit(tmp_path,'stone',record_id=receipt, expected='recalled')
        row, = results['samples']
        assert row['cause'] == 'capacity' and row['methods'] == ['forward','reverse','selection']
        assert row['expected_evidence'] == 'candidate_not_visible'
        assert '周五' not in dump(results) and '三点' not in dump(results)
        offline = audit(tmp_path,'stone',record_id=receipt, ask=lambda _:answer('irrelevant'))
        trials = offline['samples'][0]['trials']
        assert {k:v['calls'] for k,v in trials.items()} == {'forward':1,'reverse':2,'selection':1}
        assert not offline['applied'] and '周五出发' not in dump(offline)
        assert audit(tmp_path,'stone',anchor_sequence=row['anchor_sequence'])['selected'] == 1
        assert before == (tmp_path/'reflection_memory.sqlite3').read_bytes()
        with pytest.raises(ValueError):
            audit(tmp_path, 'other')
        with store.connect() as db:
            db.execute("UPDATE observations SET inquiry=?", (dump(dict(trace_ids=['revoked'])),))
        policy = WithdrawalPolicy(tmp_path)
        policy.refs['stone'] = {'revoked'}
        monkeypatch.setattr(inquiry_sources, 'WithdrawalPolicy', lambda root: policy)
        filtered = audit(tmp_path, 'stone', record_id=receipt)
        assert filtered['samples'][0]['observation'] == 'unconfirmed'


def test_executor_tick_resumes_once_and_dispatches_one_verified_proposal(tmp_path, monkeypatch):
    from jshi.models import ModelResponse
    from jshi.reflection.executor import ReflectionExecutor
    from jshi.reflection import memory_store
    from tests.test_reflection_memory import ThoughtsModel

    calls = []
    class Model(ThoughtsModel):
        def generate(self, request):
            if request.cognition_mode != 'recall_inquiry':
                data = json.loads(request.input_text)
                if 'samples' in data:
                    calls.append('retention')
                    return super().generate(request)
                calls.append('feedback')
                return ModelResponse(text=dump(dict(feedback=[], coverage='unknown')), model=self.name)
            packet = json.loads(request.input_text)
            assert '后来的纠正' not in build_user(request) + build_system(request)
            calls.append(packet['task'])
            if packet['task'] == 'need':
                result = answer('lookup', query='会议时间例外')
            else:
                assert {'prior', 'a1'} <= set(request.capability_refs)
                assert 'prior' not in dump(packet['events'])
                result = answer(refs=['E1'], proposal=dict(content='安排周五接送时应先核对该周改期',
                    relation='本周评审时间有例外', refs=['E1']))
            return ModelResponse(text=dump(result), model=self.name)

    def investigate(*args, **kwargs):
        calls.append('investigate')
        return dict(fragments=(RecalledFragment('prior','event','只有这周改三点', occurred_at=NOW),))

    def restart():
        store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
        return ReflectionExecutor(process, legacy, store, Model())

    repo = SubjectRepository(tmp_path/'subject.sqlite3')
    process = SimpleNamespace(memory=SimpleNamespace(investigate=investigate), repository=repo,
        activity_ledger=SimpleNamespace(list_experiences=lambda _:()), activity_close=SimpleNamespace(close=lambda *a, **k:None))
    legacy = SimpleNamespace(enqueue_idle=lambda _:None, drain=lambda *a,**k:None)
    executor = restart()
    param = memory_store.param
    monkeypatch.setattr(memory_store, 'param', lambda key: 0 if key == 'REFLECTION_SAMPLE_PERCENT' else param(key))
    no_sample = RecallRequestContext('stone','a0','s','普通抽样')
    batch = RecallCandidateBatch(no_sample, status='empty', assembly=dict(memory_chars=200,selected_limit=2))
    executor.store.observe_run(batch, ())
    executor.store.link_run_outcome(no_sample.run_id, [], {})
    assert executor.store.pending('stone') is None
    triggered = RecallRequestContext('stone','a1','s','周五几点',original_input='周五是几点的会议？')
    executor.store.observe_run(RecallCandidateBatch(triggered,status='empty',assembly=batch.assembly), ())
    executor.store.link_run_outcome(triggered.run_id, ['后来的纠正'], {'coverage':'missing'})
    assert not executor.tick('stone',force=True,busy=lambda:True)
    assert calls == []
    assert executor.tick('stone',force=True)
    assert calls == ['need'] and json.loads(executor.store.pending('stone')['inquiry'])['stage']=='lookup'
    executor.close()
    executor = restart()
    assert executor.tick('stone',force=True)
    assert calls == ['need', 'investigate']
    assert executor.tick('stone',force=True)
    assert calls == ['need','investigate','verify']
    queued = executor.store.pending_thought('stone')
    proposal, = json.loads(queued['payload'])['proposals']
    assert queued['mode']=='review_behavior_result' and proposal['source_ids']==['prior']
    assert executor.tick('stone',force=True)
    assert calls[-1]=='retention'
    assert executor.tick('stone',force=True)
    assert calls[-1]=='feedback'
    executor.close()
    executor = restart()
    executor.tick('stone',force=True)
    assert calls == ['need','investigate','verify','retention','feedback']
    executor.close()


def test_large_window_expands_target_only_once_and_masks_scenarios(tmp_path, monkeypatch):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        seed_segment(tmp_path)
        for n in range(6):
            record(repo,'external_input',text=f'独立问题{n}',object_id='speaker',object_status='confirmed')
        record(repo,'external_input',text='不同人的原话',object_id='someone',object_status='confirmed')
        repo.flush_history()
        monkeypatch.setattr(inquiry_sources, 'param', lambda k:100 if k.endswith('PERCENT') else 24000)
        executor = SimpleNamespace(store=store,checkpoint=lambda:None)
        packets = []
        def ask(packet):
            packets.append(packet)
            if packet['task'] == 'situations':
                return answer(scenarios=['同事相约出发', '下周恢复'])
            return answer('irrelevant')
        checked = 0
        for _ in range(16):
            task = inquiry.discover(executor,'stone')
            if not task:
                break
            if task['method']=='reverse':
                assert task['object_id']=='speaker'
                task['inquiry'] = replay(task,root=tmp_path,subject='stone',ask=ask)
                checked += 1
            ident = store.enqueue_thought('stone','inquiry',task,task['theme'])
            store.finish_thought(ident)
        assert checked == 6
        assert [p['task'] for p in packets].count('situations') == 1
        assert '独立问题' not in dump(packets[0])
        assert all('同事相约出发' not in dump(p) for p in packets)
        assert all('本周改到三点' not in dump(p) for p in packets if p['task']=='need')
        assert inquiry.discover(executor,'stone') is None


def test_independent_original_fallback_does_not_establish_old_availability(tmp_path):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        seed_segment(tmp_path)
        task = dict(selection(), payload='[]', object_id='speaker', created=datetime.now(timezone.utc).timestamp())
        def ask(packet):
            if packet['task'] == 'need':
                return answer('lookup',query='改到三点')
            assert packet['events'][0]['text']=='只有本周改到三点'
            return answer(refs=['E1'])
        result = replay(task,root=tmp_path,subject='stone',ask=ask)
        assert result['stop']=='enough' and result['source_ids']==['segment']
        assert result['searches'][0]['errors']==['unsupported'] and not result['searches'][0]['historical']
        assert '只有本周改到三点' not in dump(result)
        task['object_id']='other'
        assert replay(task,root=tmp_path,subject='stone',ask=ask)['stop']=='no_new_evidence'
        repo.flush_history()


def test_lookups_are_bounded_even_if_model_always_wants_more(tmp_path):
    attempts = []
    def ask(packet):
        return answer('lookup', query=f'有无变化{len(attempts)}')
    def investigate(subject, query, **options):
        attempts.append(query)
        fragment = RecalledFragment(query,'event','一段原文',occurred_at=NOW-timedelta(hours=1))
        return {'fragments':(fragment,)}
    result = replay(dict(selection(),payload='[]'),root=tmp_path,subject='stone',ask=ask,investigate=investigate)
    assert result['stop']=='search_budget' and len(attempts)==2 and result['calls']==3


def test_discarded_alternative_cannot_seed_a_proposal(tmp_path):
    def ask(packet):
        refs = {i['chars']:i['ref'] for i in packet['events']}
        large = refs[max(refs)]
        return answer(refs=[refs[4]], alternative=[large],
                      proposal=dict(content='不应保留', relation='超额材料', refs=[large]))
    result = replay(selection(), root=tmp_path, subject='stone', ask=ask)
    assert result['source_ids'] == ['private-base']
    assert not result['proposals']


def test_no_search_terms_as_original_and_no_inconsistent_empty_selection(tmp_path):
    task = selection()
    details = json.loads(task['details'])
    task['details'] = dict(details, input_text='')
    result = replay(task, root=tmp_path, subject='stone', ask=lambda p: pytest.fail('missing input'))
    assert result['stop'] == 'missing_input' and not result['question']
    for decision, refs in [('use_candidates', []), ('no_memory_needed', ['E1'])]:
        result = replay(selection(), root=tmp_path, subject='stone', ask=lambda p: answer(decision, refs=refs))
        assert result['stop'] == 'inconsistent_selection'
        assert not result['proposals'] and result['decision'] == 'unknown'


@pytest.mark.parametrize('stage', ['select', 'need', 'verify', 'situations'])
def test_task_specific_prompt_and_schema(stage):
    skill = inquiry.InquiryThought(None)
    raw = ('甲说还有一条旧约定。\n【环境观察 2026-12-01T10:31:30+00:00；描述依据 2026-12-01T10:28:20+00:00；环境变化 unknown】'
           '\n书架靠墙。\n【本地检测】[{"class":"person","box":[13]}]\n【视觉模块证据】[{"module":"face"}]')
    items = [candidate('e1',raw), candidate('e2', '同一件事')]
    details = dict(dialogue=[dict(ago='6秒前',speaker='匠石',delivery='已播',text='我们之前约过。')],
                   scene='采样时点的10秒前，画面中有白色书架。')
    packet,_ = inquiry._packet(selection(), details, dict(stage=stage,question='这次几点？',need='核对安排'), items)
    request = ModelRequest(purpose='introspection', cognition_mode='recall_inquiry',
        subject_state=SubjectState('stone', '', ''),input_text=dump(packet))
    system = skill.system_extra(request)
    user = build_user(request)
    schema = skill.output_schema(request)
    assert ('use_candidates' in system) == (stage=='select')
    assert ('scenarios' in system) == (stage=='situations')
    assert ('proposal' in system) == (stage in ('select','verify'))
    assert ('这次几点' in user and '我们之前约过' in user and '白色书架' in user) == (stage!='situations')
    assert ('旧约定' in user and '共同出处 S1' in user) == (stage!='need')
    assert all(x not in user for x in ('【本地检测】','【视觉模块证据】','private-', '服务器的检索词', 'planned_response'))
    assert ('refs' in schema['properties']) == (stage in ('select','verify'))
    if stage == 'select':
        assert f'原长 {len(raw)} 字符' in user
        assert user.index('前面的交谈') < user.index('这次原话') < user.index('供挑选的候选')
        assert '剩余空间未知' in user
    if stage == 'verify':
        assert '核对安排' in user


def test_embedded_identity_and_non_control_text_are_preserved():
    from jshi.reflection.inquiry_prompt import clean_text
    people = {}
    def actor(key):
        return people.setdefault(key, f'P{len(people)+1}')
    text = '甲 [对象=OBJ-aaa；轨迹=0；0–1568ms]：你好。\nOBJ-bbb 遇见 OBJ-aaa。\n有人说【视觉模块证据】[123]'
    display = clean_text(text, actor)
    assert display.count('P1') == 2 and display.count('P2') == 1
    assert 'OBJ-' not in display and '1568' not in display and '有人说【视觉模块证据】[123]' in display
