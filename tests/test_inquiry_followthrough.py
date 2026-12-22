"""Bounded continuation and interaction of the blind and outcome-aware review lanes."""
import json
from types import SimpleNamespace
import time

import pytest

from jshi.core.contracts import SubjectState
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.memory.recall_flow import RecallFlow
from jshi.memory.working_set import RecallWorkingSetStore
from jshi.models import ModelRequest, ModelResponse
from jshi.reflection.executor import ReflectionExecutor
from jshi.reflection.memory_store import ReflectionMemoryStore, dump
from jshi.skill.cognition import CognitionSkill
from jshi.subject.repository import SubjectRepository
from tests.test_recall_inquiry import NOW, answer, candidate
from tests.test_reflection_memory import ThoughtsModel


@pytest.fixture
def worker(tmp_path, monkeypatch):
    store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    monkeypatch.setattr(store, 'sample_rate', lambda quiet: 100)
    process = SimpleNamespace(repository=SubjectRepository(tmp_path/'subject.sqlite3'),
        activity_ledger=SimpleNamespace(list_experiences=lambda subject: ()),
        activity_close=SimpleNamespace(close=lambda *a, **kw: None))
    executor = ReflectionExecutor(process, SimpleNamespace(), store, ThoughtsModel())
    executor._last_input = time.time() - 60
    try:
        yield executor
    finally:
        executor.close()


def batch(activity='one', question='会议几点', *, created=None, budget=20):
    ctx = RecallRequestContext('stone', activity, 'session', question, object_ids=('person',),
        interlocutor_object_id='person', created_at=created or time.time(), input_revision='input-' + activity)
    events = (RecalledFragment('prior', 'fact', '原定两点', object_id='person'),
              RecalledFragment('change', 'fact', '改为三点', object_id='person'))
    return RecallCandidateBatch(ctx, events, assembly=dict(memory_chars=budget, selected_limit=2),
                                input_text=question)


def observe(worker, *, budget=20):
    run = batch(budget=budget)
    worker.store.observe_run(run, run.candidates[:1])
    worker.store.link_run_outcome(run.request.run_id, [dict(channel='verbal', text='两点')], {})
    return worker.store.pending('stone')


def snapshot(worker):
    with worker.store.connect() as db:
        return dict(db.execute('SELECT * FROM observations ORDER BY id LIMIT 1').fetchone())


def test_independent_reverse_task_resumes_only_its_own_checkpoint(worker):
    now = time.time()
    calls = []
    worker.ask = lambda mode, subject, p: calls.append(p['task']) or answer('irrelevant')
    task = dict(method='reverse', target=candidate(), object_id='private-actor',
                created=max(now, NOW.timestamp()), query='几点？', details=dict(expand_situations=True))
    for name in ('first', 'second'):
        worker.store.enqueue_thought('stone', 'inquiry', dict(task, theme=name), name)
    assert worker.tick('stone', now=now)
    assert not worker.tick('stone', now=now+2, busy=lambda:True)
    worker._inquiry_resume['stone'] = now + 6
    assert not worker.tick('stone', now=now+4)
    assert worker.tick('stone', now=now+6)
    assert worker.tick('stone', now=now+8)
    assert not worker.tick('stone', now=now+10)
    assert calls == ['situations', 'need', 'verify']
    assert worker.store.pending_thought('stone')['theme'] == 'second'


def test_late_delivery_preserves_budgeted_selection_but_conflict_reopens_feedback(worker):
    observe(worker)
    calls = []
    def ask(mode, subject, packet):
        calls.append(mode)
        if mode == 'evaluate':
            assert packet['main_cognition']['delivery_status'] == 'interrupted'
            return dict(feedback=[])
        worker.store.link_delivery('one', 'played')
        refs = {e['text']:e['ref'] for e in packet['events']}
        return answer(refs=[refs['改为三点']], alternative=[refs['原定两点']])
    worker.ask = ask
    assert worker.tick('stone', force=True)
    row = snapshot(worker)
    assert json.loads(row['outcome'])['delivery_status'] == 'played'
    assert json.loads(row['inquiry'])['feedback_skipped'] == 'selection_agrees'
    assert row['stage'] == 'done' and row['evaluation'] == '{}'
    assert worker.store.pending('stone') is None
    worker.store.link_delivery('one', 'interrupted')
    assert worker.tick('stone', force=True)
    assert calls == ['inquiry', 'evaluate']


@pytest.mark.parametrize('key,new', [('payload', '[]'), ('inquiry', '{"changed":true}'), ('details', '{}')])
def test_changed_blind_material_cannot_receive_a_stale_result(worker, key, new):
    observe(worker)
    def ask(mode, subject, packet):
        with worker.store.connect() as db:
            db.execute(f'UPDATE observations SET {key}=?', (new,))
        return answer(refs=['E1'], proposal=dict(content='新联系', relation='合并', refs=['E1']))
    worker.ask = ask
    assert worker.tick('stone', force=True)
    row = snapshot(worker)
    assert row['inquiry'] == (new if key == 'inquiry' else '{}')
    assert worker.store.pending_thought('stone') is None


def test_over_budget_does_not_consume_retries_or_count_as_quiet(worker):
    observe(worker, budget=3)
    worker.model.generate = lambda req:ModelResponse(text=dump(answer(refs=['E1'])), model='fixture')
    assert worker.tick('stone', force=True)
    row = snapshot(worker)
    assert row['retry_count'] == 0 and row['stage'] == 'done'
    assert json.loads(row['inquiry'])['stop'] == 'budget_exceeded'
    with worker.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM inquiry_calls').fetchone()[0] == 1
        assert not db.execute('SELECT * FROM inquiry_sampling').fetchone()


def test_mismatch_keeps_feedback_but_not_two_syntheses(worker):
    observe(worker)
    def ask(mode, subject, packet):
        if mode == 'inquiry':
            ref = next(i['ref'] for i in packet['events'] if i['text'] == '改为三点')
            return answer(refs=[ref], proposal=dict(content='开会前需核对改期', relation='例外', refs=[ref]))
        assert mode == 'evaluate' and '开会前需核对改期' not in dump(packet)
        return dict(feedback=[], needs_reprocess=True, reprocess_reason='时间有变化')
    worker.ask = ask
    assert worker.tick('stone', force=True)
    assert json.loads(snapshot(worker)['inquiry'])['submitted_ids']
    worker.evaluate('stone', worker.store.pending('stone'))
    assert snapshot(worker)['stage'] == 'done'
    assert worker.store.pending_thought('stone')['mode'] == 'review_behavior_result'


@pytest.mark.parametrize('persona', [False, True])
def test_explicit_correction_without_common_memory_bypasses_zero_sampling(worker, persona):
    store = worker.store
    store.sample_rate = lambda quiet: 0
    flow = RecallFlow(None, store, RecallWorkingSetStore(store))
    original = batch(created=time.time()-2)
    flow.record_visible(original, original.candidates[:1])
    flow.complete(original, original.candidates[:1], ModelResponse(text='两点', model='fixture'), {})
    store.link_delivery('one', 'sent')
    assert json.loads(snapshot(worker)['outcome'])['evaluation_skipped'] == 'not_sampled'
    quote = '昨天已经改三点了'
    correction = batch('two', quote)
    flow.record_visible(correction, ())
    raw = dict(memory_ratings=dict(previous_correction=quote), mode='respond', reply='收到',
               response_plan=dict(mode='respond', items=[dict(channel='verbal', text='收到')]))
    def generate(request):
        assert 'previous_correction' in request.system_extra
        assert request.output_schema['properties']['memory_ratings']['properties']['previous_correction']
        return ModelResponse(text=dump(raw), model='fixture')
    req = ModelRequest(purpose='subject_activity', subject_state=SubjectState('stone','',''),
        input_text=quote, persona_schema={'type':'object','properties':{'reply':{'type':'string'}}} if persona else None,
        persona_instruction='交流' if persona else '')
    result = CognitionSkill(SimpleNamespace(name='fixture',generate=generate)).run(req)
    assert not flow.complete(correction, (), result, {}).has_content()
    assert store.pending('stone')['run_id'] == original.request.run_id
    calls = []
    def ask(mode, subject, packet):
        calls.append(mode)
        if mode == 'inquiry':
            assert quote not in dump(packet)
            return answer(refs=[next(e['ref'] for e in packet['events'] if e['text'] == '原定两点')])
        assert quote in packet['subsequent_exchange']
        return dict(feedback=[])
    worker.ask = ask
    assert worker.tick('stone', force=True)
    assert worker.tick('stone', force=True)
    assert calls == ['inquiry', 'evaluate']


def test_text_dispatch_in_subject_process_links_real_observations(tmp_path):
    from jshi.core.param_overlay import override_snapshot
    from tests.test_write_zone_split import runtime

    def generate(request):
        text = '两点'
        raw = {}
        if request.input_text.endswith('三点了'):
            text = '知道了'
            raw['memory_ratings'] = dict(previous_correction='昨天已经改三点了')
        raw['response_plan'] = dict(mode='respond', items=[dict(channel='verbal', text=text)])
        return ModelResponse(text=dump(raw), model='fixture')
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT':0, 'RECALL_FLOW_MODE':2}):
        skill = CognitionSkill(SimpleNamespace(name='fixture', generate=generate))
        process, _ = runtime(tmp_path, SimpleNamespace(name='fixture', generate=skill.run), None)
        try:
            first = process.experience('stone', '会议几点？', object_ref='user')
            store = process.reflection_memory
            assert not store.pending('stone')
            process.experience('stone', '昨天已经改三点了', object_ref='user')
            task = store.pending('stone')
            assert task and task['activity_id'] == first.activity.id
            assert json.loads(task['outcome'])['delivery_status'] == 'text_dispatched'
            assert store.followup_quote(task) == '昨天已经改三点了'
        finally:
            process.reflection_executor.close()
            process.repository.flush_history()


def test_reviewed_self_experience_follows_admission_without_a_second_interval(worker):
    from tests.test_experience_intake import action
    store = worker.store
    entry, = store.prepare_candidates([dict(content='核对日期', relation='改期', source_ids=['s1'])],
                                       {'s1'}, 'person', 'stone')
    store.enqueue_thought('stone', 'review_behavior_result', dict(proposals=[entry]), 'recall-case')
    worker.model.comparison = lambda samples:dict(outlets=[dict(id=samples[0]['id'], kinds=['personal_experience'])])
    now = time.time()
    assert worker.tick('stone', now=now)
    assert not store.situation_experiences('stone','self','stone')
    assert not worker.tick('stone', now=now+2, busy=lambda:True)
    worker.ask = lambda *args:action('涉及改期先核对原始日期', cues=['改期'])
    assert worker.tick('stone', now=now+4)
    entry, = store.situation_experiences('stone','self','stone')
    assert entry['content'] == '涉及改期先核对原始日期'
    assert not worker.tick('stone', now=now+6)


def test_correction_supplies_new_original_only_after_blind_review(worker):
    store = worker.store
    store.sample_rate = lambda quiet: 0
    old = batch(created=time.time()-2)
    quote = '昨天已经改三点了'
    later = batch('two', quote)
    store.observe_run(old, old.candidates[:1])
    store.link_run_outcome(old.request.run_id, [dict(channel='verbal',text='两点')], {})
    store.link_delivery('one', 'played')
    store.observe_run(later, ())
    store.link_run_outcome(later.request.run_id, [], dict(previous_correction=quote))
    def ask(mode, subject, packet):
        refs = {e['content']:e['event_id'] for e in packet.get('events', ()) if 'content' in e}
        assert 'input-two' not in dump(packet)
        if mode == 'inquiry':
            assert quote not in dump(packet)
            return answer(refs=['E1'], proposal=dict(content='可能仍是原定安排',relation='待核实',refs=['E1']))
        if mode == 'evaluate':
            assert quote not in refs and quote in packet['subsequent_exchange']
            return dict(feedback=[], needs_reprocess=True, reprocess_reason='用户主动纠正')
        assert mode == 'reprocess' and quote in refs
        assert quote not in packet['subsequent_exchange']
        return dict(candidates=[
            dict(content='旧说法',relation='只看过去',source_ids=[refs['原定两点']]),
            dict(content='新说法',relation='只看后来',source_ids=[refs[quote]]),
            dict(content='本周会议以三点的更正为准',relation='有改期原话',source_ids=[refs['原定两点'],refs[quote]])])
    worker.ask = ask
    for _ in range(3):
        assert worker.tick('stone', force=True)
        assert store.pending_thought('stone') is None
    task = store.pending('stone')
    assert task['stage'] == 'compare'
    proposal, = json.loads(task['proposals'])
    assert proposal['source_ids'] == ['prior', 'input-two']
    assert proposal['evidence_excerpts']['input-two'] == quote


@pytest.mark.parametrize('original_stage', ['reprocess', 'compare', 'done'])
def test_later_correction_replaces_unfinished_synthesis_once(worker, original_stage):
    store = worker.store
    old = observe(worker)
    store.link_delivery('one', 'sent')
    old = store.pending('stone')
    result = dict(feedback=[], needs_reprocess=True, reprocess_reason='有旧事')
    assert store.finish_legacy_evaluation(old, result, {'prior'}, True)
    store.finish_projection('stone', store.claim_projection('stone', old['id']), success=True)
    if original_stage != 'reprocess':
        store.set_proposals(old['id'], [{'id':'stale'}] if original_stage == 'compare' else [])
    store.enqueue_thought('stone', 'review_behavior_result', {'proposals':[]}, 'recall-selection-'+old['run_id'])
    store.sample_rate = lambda quiet: 0
    later = batch('two', '时间错了')
    store.observe_run(later, ())
    store.link_run_outcome(later.request.run_id, [], dict(previous_correction='时间错了'))
    store.set_proposals(old['id'], [{'id':'outdated'}])
    assert store.pending_thought('stone') is None
    task = store.pending('stone')
    assert task['stage'] == 'evaluate' and task['recheck'] and not json.loads(task['proposals'])
    assert store.finish_legacy_evaluation(task, result, {'prior'}, True)
    assert snapshot(worker)['stage'] == 'reprocess'
    store.set_proposals(old['id'], [])
    store.finish_projection('stone', store.claim_projection('stone', old['id']), success=True)
    store.link_delivery('one', 'played')
    assert store.finish_legacy_evaluation(store.pending('stone'), result, {'prior'}, True)
    assert snapshot(worker)['stage'] == 'done'


def test_hourly_pause_does_not_block_a_following_outcome_review(worker):
    first = observe(worker)
    later = batch('next')
    store = worker.store
    store.observe_run(later, later.candidates)
    store.link_run_outcome(later.request.run_id, [], {})
    with store.connect() as db:
        db.execute('UPDATE observations SET inquiry=? WHERE run_id=?',
                   (dump(dict(done=True)),later.request.run_id))
    now = time.time()
    store.ran('stone',now)
    worker._inquiry_resume['stone'] = now+1800
    calls = []
    worker.ask = lambda mode, subject, packet: calls.append(mode) or dict(feedback=[])
    assert worker.tick('stone',now=now+2)
    assert calls == ['evaluate'] and store.pending('stone')['id'] == first['id']


def test_inner_checkpoint_does_not_start_an_unrelated_inquiry_early(worker, monkeypatch):
    observe(worker)
    now = time.time()
    worker.store.ran('stone', now)
    worker.inner.supported = True
    calls = []
    monkeypatch.setattr(worker.inner.questions, 'has_pending', lambda subject:True)
    worker.inner.drain = lambda subject, **kwargs:calls.append('inner')
    worker.ask = lambda *a:pytest.fail('new inquiry')
    assert worker.tick('stone', now=now+2)
    assert calls == ['inner'] and snapshot(worker)['inquiry'] == '{}'


def test_discovery_revision_keeps_later_quote_separate_from_visible_memories(worker):
    from jshi.reflection.scene import freeze_question_materials
    store = worker.store
    original = observe(worker)
    store.link_delivery('one', 'played')
    reason = '核对本次改期'
    def submit():
        task = store.pending('stone')
        materials = worker.materials('stone', task)
        question = worker.inner.recall_question('stone', task, materials, reason)
        with store.connect() as db:
            store.questions.submit_one(db, 'stone', question)
        return store.questions.lookup('stone', question.request_id)
    before = submit()
    store.sample_rate = lambda quiet:0
    quote = '昨天已经改三点了'
    later = batch('two', quote)
    store.observe_run(later, ())
    store.link_run_outcome(later.request.run_id, [], dict(previous_correction=quote))
    after = submit()
    assert 'input-two' not in before.evidence['source_versions']
    assert 'input-two' in after.evidence['source_versions']
    assert 'change' not in after.evidence['source_versions']
    packet = freeze_question_materials(after, worker.process.activity_ledger, None)
    assert '[E1] 后续原话（待核对）' in packet['text'] and '[M1] 原事件' in packet['text']
    assert packet['references']['E1'] == ['input-two', quote, original['object_id']]
    assert 'input-two' not in packet['text']
