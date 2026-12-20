"""300/400 integration on temporary stores. No provider, server, or memory service."""
import json
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace

import pytest

from jshi.core.data_space import prepare_space
from jshi.core.knowledge import ReferenceNeed, reference_status
from jshi.data import main
from jshi.effectiveness.review import review
from jshi.identity import IdentityRepository, IdentityProfile
from jshi.models import ModelResponse
from jshi.models.mlx_scheduler import quick_look
from jshi.models.review_budget import admission, reviewing, ReviewDeferred
from jshi.models.routing import ProviderModel
from jshi.subject import SubjectRepository, SubjectProcess


class Model:
    name = 'offline'

    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        if request.purpose == 'introspection':
            data = dict(what='测试', choice_and_result='计划过', why='原因未明', better='先核对',
                        next_time='先确认', worth_learning=True, tool_need=False,
                        candidates=[dict(kind='capability', content='不要直接套用')])
        else:
            data = dict(response_plan=dict(mode='respond', reason='测试',
                            items=[dict(channel='verbal', text='合成测试答复')]),
                        context_assessment=dict(remove=[], drop_recall=[], focus=[]),
                        rewritten_context='合成记录')
        return ModelResponse(text=json.dumps(data, ensure_ascii=False), model=self.name)


def process_for(root):
    identities = IdentityRepository(root / 'identities.json')
    identities.create(IdentityProfile('stone', '匠石', '测试', '测试身份'))
    return SubjectProcess(SubjectRepository(root / 'subject.sqlite3'), identities, Model())


def test_endpoint_and_quick_look_defer_only_background(monkeypatch):
    local = {'protocol': 'mlx', 'endpoint': 'http://localhost:18765/v1', 'label': 'local'}
    other = {'protocol': 'chat', 'endpoint': 'https://remote.test/v1', 'label': 'other'}
    provider = ProviderModel(local, 'test')
    sent = []
    def open_mock(request):
        sent.append(True)
        return BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
    monkeypatch.setattr(provider, '_open', open_mock)
    with quick_look('http://127.0.0.1:18765'):
        with reviewing(lambda: False) as budget:
            with pytest.raises(ReviewDeferred, match='local_queue_busy'):
                provider.chat([], purpose='introspection')
            assert not sent
            assert budget.attempts[-1]['status'] == 'local_queue_busy'
        with reviewing(lambda: False) as budget:
            with admission(other, nullcontext(), 10):
                pass
            assert budget.attempts[0]['status'] == 'ok'
            assert 'remote.test' not in str(budget.attempts)
    with admission(local, nullcontext(), 1):
        with reviewing(lambda: False):
            with pytest.raises(ReviewDeferred, match='endpoint_busy'):
                provider.chat([], purpose='introspection')
    with reviewing(lambda: True):
        with pytest.raises(ReviewDeferred, match='conversation_priority'):
            provider.chat([], purpose='introspection')
    assert not sent
    with reviewing(lambda: False) as budget:
        assert provider.chat([], purpose='introspection').text == 'ok'
    assert len(sent) == 1 and budget.attempts[0]['status'] == 'ok'


def test_interrupted_work_does_not_turn_into_a_failed_experience(tmp_path, monkeypatch):
    process = process_for(tmp_path)
    executor = process.reflection_executor
    from jshi.memory.port import RecalledFragment
    store = process.reflection_memory
    store.observe('stone', 'test', '', [RecalledFragment('ref', 'event', 'old')])
    before = store.pending('stone')
    def interrupted(*args):
        raise ReviewDeferred('endpoint_busy')
    monkeypatch.setitem(executor.handlers, 'evaluate', interrupted)
    assert not executor.tick('stone', force=True)
    assert store.pending('stone')['id'] == before['id']
    assert store.pending('stone')['retry_count'] == 0
    resumed = []
    monkeypatch.setitem(executor.handlers, 'evaluate', lambda subject, task: resumed.append(task['id']))
    resume = executor._resume_after['stone']
    assert not executor.tick('stone', now=resume - 1)
    assert executor.tick('stone', now=resume + 1)
    assert resumed == [before['id']]


def test_no_knowledge_calls_and_review_never_leaks_input(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'off')
    root = tmp_path / 'review'
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        process = process_for(root)
        process.experience('stone', '不应出现在核对报告的私人输入', object_ref='user')
        process.reflect('stone', '检查一次', knowledge_gap='暂缺的私人条件')
        process.repository.flush_history()
        assert not process.reflection_memory.pending_thought('stone')
        assert not any(item.event_type=='introspection_candidate'
                       for item in process.repository.list_history('stone'))
    report = review(root, 'stone')
    assert not report['applied']
    assert report['cognition']['questions'][0]['reference_status'] == 'not_connected'
    assert report['cognition']['questions'][0]['knowledge_status'] == 'waiting'
    assert report['cognition']['questions'][0]['waiting_for_evidence']
    sample = report['cognition']['samples'][0]
    assert sample['activity_id']
    assert sample['adoption'] == sample['effect'] == 'unknown'
    assert sample['observation'] == 'linked'
    assert report['backlog']['retained'] == 1
    assert '私人' not in json.dumps(report, ensure_ascii=False)
    assert not (root / 'step_inputs.jsonl').exists()
    main(['review', str(root), '--subject', 'stone', '--record-id', sample['record_id'], '--expected', 'example'])
    output = json.loads(capsys.readouterr().out)
    assert output['cognition']['samples'][0]['expected_evidence'] == 'absent_from_retained_candidates'
    with pytest.raises(ValueError):
        review(root, 'other')
    with pytest.raises(ValueError):
        review(root, 'stone', expected='example')


def test_no_question_never_calls_reference_port():
    assert reference_status(None, object()).status == 'not_requested'
    need = ReferenceNeed(400, 'abc', 'cost', 'baseline', '2026-01')
    result = reference_status(need)
    assert result.status == 'not_connected' and result.unresolved == ('baseline',)


def test_periodic_check_runs_when_reflection_disabled(tmp_path, monkeypatch):
    process = process_for(tmp_path)
    worker = process.reflection_executor
    monkeypatch.setattr('jshi.reflection.executor.introspection_enabled', lambda: False)
    checked = []
    monkeypatch.setattr(process.effectiveness, 'run_due', checked.append)
    for now in (101, 102, 161):
        assert not worker.poll('stone', now=now)
    assert checked == ['stone', 'stone']


def test_runtime_closes_review_threads_even_without_explicit_quit(tmp_path):
    from jshi.app.cli import _runtime
    from jshi.core.data_space import context_for
    process, _, _ = _runtime(tmp_path)
    worker = process.reflection_executor
    space = context_for(tmp_path)
    try:
        token = worker.start('stone', lambda: False)
        old = worker._thread
        worker.detach(token)
        worker.start('stone', lambda: False)
        assert worker._thread.is_alive()
    finally:
        space.close()
    assert not old.is_alive() and not worker._thread.is_alive()
    with pytest.raises(RuntimeError):
        worker.start('stone', lambda: False)


def test_settings_updates_actual_skills_and_leaves_custom_model(tmp_path):
    from jshi.app.model_settings import ModelSettings
    from jshi.models.call_log import configure
    process = process_for(tmp_path)
    worker = process.reflection_executor
    custom = SimpleNamespace(_model=Model())
    worker.skills['custom'] = custom
    try:
        settings = ModelSettings(tmp_path, process, None)
        route = settings.routes['introspection']
        assert worker.model is process.reflection._skill._model is route
        assert worker.skills['evaluate']._model is route
        assert isinstance(custom._model, Model)
    finally:
        configure(None)


def test_followup_and_knowledge_gap_are_distinct_and_scoped(tmp_path):
    from jshi.core.exchange import handoff
    from jshi.core.param_overlay import override_snapshot
    root = tmp_path / 'questions'
    with prepare_space(root, run_purpose='test', subject_id='stone'), override_snapshot({'INNER_ACTIVITY_MODE': 2}):
        process = process_for(root)
        origin = process.reflect('stone', '回顾相处')
        blocked = process.reflect('stone', '另一道题', knowledge_gap='需要核对的私人背景')
        ledger = process.activity_ledger
        receipt = ledger.append_external('stone', actor_object_id='speaker', text_raw='私人反馈')
        with pytest.raises(ValueError, match='可用建议：无'):
            process.revisit_introspection('stone', blocked.id, receipt.segment_id, stage='adopted')
        for stage in ('adopted', 'outcome'):
            process.revisit_introspection('stone', origin.id, receipt.segment_id, stage=stage, suggestion='next_time')
        process.repository.flush_history()
    questions = {row['cognition_id']: row for row in review(root, 'stone')['cognition']['questions']}
    assert [f['stage'] for f in questions[origin.id]['followups']] == ['adopted', 'outcome']
    assert not questions[blocked.id]['followups']
    handoff(root, 'stone', questions[blocked.id]['record_id'], 'recall', apply=True)
    report = review(root, 'stone')
    assert report['exchange']['topics'][0]['reference_status'] == 'not_connected'
    assert '私人' not in json.dumps(report, ensure_ascii=False)


def test_reviews_include_only_scoped_revisions_and_foreground_yields(tmp_path, monkeypatch):
    from jshi.core.diagnostics import iter_diagnostics
    from jshi.effectiveness import InProcessEffectiveness, JsonlRatingStore
    from jshi.models import MemoryRating, MemoryRatings
    root = tmp_path / 'ratings'
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'full')
    monkeypatch.setattr('jshi.reflection.executor.introspection_enabled', lambda: False)
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        process = process_for(root)
        eff = process.effectiveness = InProcessEffectiveness(
            ratings=JsonlRatingStore(root / 'memory_ratings.jsonl'),
            reports_path=root / 'effectiveness_reports.jsonl')
        for key in range(8):
            eff.record_ratings('stone', str(key), MemoryRatings(items=(MemoryRating('private', 'related'),)))
        worker = process.reflection_executor
        worker.poll('stone', busy=lambda: True, now=1)
        assert not eff.reports()
        worker.poll('stone', now=62)
        eff.record_ratings('stone', '0', MemoryRatings(items=(MemoryRating('private', 'unrelated'),)))
        worker.poll('stone', now=123)
        def locked(*args, **kwargs):
            import sqlite3
            error = sqlite3.OperationalError('busy')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        with monkeypatch.context() as scoped:
            scoped.setattr('jshi.effectiveness.opportunities.audit_opportunities', locked)
            worker.poll('stone', now=184)
    cycles = list(iter_diagnostics(root / 'review_cycles.jsonl', subject_id='stone'))
    assert [r['status'] for r in cycles] == ['deferred', 'ok', 'ok', 'deferred']
    assert cycles[-1]['reason'] == 'history_busy'
    path = root / 'effectiveness_reports.jsonl'
    first = json.loads(path.read_bytes().splitlines()[0])
    with path.open('a') as out:
        out.write(json.dumps(dict(first, source={})) + '\n' + '{"partial"')
    report = review(root, 'stone')
    current, previous = report['reports']['revisions']
    assert current['revises'] == previous['report_id']
    assert current['rated_activities'] == 8 and current['revision'] == 2
    assert current['decision']['applied'] is False
    assert current['decision']['improvement_verified'] is None
    assert report['reports']['excluded'] == 2
    assert 'private' not in json.dumps(report)


def test_review_empty_space_does_not_invent_receipts(tmp_path):
    root = tmp_path / 'empty'
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        pass
    assert review(root, 'stone')['cognition']['sampled'] == 0
    assert not (root / 'subject.sqlite3').exists()


def test_saved_insight_to_actual_main_reply_tracks_exposure_only(tmp_path):
    from jshi.recognition import ObjectProfile
    root = tmp_path / 'trace'
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        process = process_for(root)
        process.profiles.create(ObjectProfile(object_id='person', label='user', source='test', status='confirmed'))
        store = process.reflection_memory
        ids = store.add_candidates('stone', [dict(content='约好见面先核对时间', source_ids=['first'])],
                                   {'first'}, 'person')
        assert store.admit('stone', ids, 1000000) == ids
        process.experience('stone', '约好见面先核对时间', object_ref='user')
        process.repository.flush_history()
    row, = review(root, 'stone')['cognition']['insights']
    assert row['ref'] == 'insight:' + ids[0]
    seen, = row['appearances']
    assert seen['visible'] is True
    report = review(root, 'stone', record_id=seen['record_id'], expected=row['ref'])
    sample, = report['cognition']['samples']
    assert sample['expected_evidence'] == 'visible'
    assert row['adoption'] == row['effect'] == 'unknown'


def test_topic_uses_explicit_segment_lineage_and_ignores_reused_input_ids(tmp_path):
    from jshi.core.exchange import handoff
    from jshi.subject import HistoryKind, HistoryRecord
    from jshi.experienceledger import SqliteExperienceLedger
    root = tmp_path / 'lineage'
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        repo = SubjectRepository(root / 'subject.sqlite3')
        entry = HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='external_input',
                              content={'text': '私人交谈'})
        repo.add_history(entry)
        repo.add_history(HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='response_input',
                                       content={'input_id': 'shared', 'channel': 'voice'}))
        ledger = SqliteExperienceLedger(repo.path)
        segment = ledger.append_external('stone', actor_object_id='person', text_raw='私人交谈', source_ids=(entry.id,))
        done = HistoryRecord(subject_id='stone', kind=HistoryKind.SUBJECT, event_type='introspection_done',
                             content={'activity_id': 'review'}, source_ids=('review', segment.segment_id, 'shared'))
        repo.add_history(done)
        repo.flush_history()
    handoff(root, 'stone', done.id, 'delivery', apply=True)
    data = review(root, 'stone')
    assert data['opportunities']['counts']['opportunities'] == 2
    assert data['exchange']['topics'][0]['matching_opportunities'] == 1
    assert '私人' not in json.dumps(data, ensure_ascii=False)
