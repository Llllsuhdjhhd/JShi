"""Local manual confirmations reuse the six-question store, never an external reference provider."""
from dataclasses import replace
from datetime import timedelta

import pytest

from jshi.core.data_space import prepare_space
from jshi.core.param_overlay import override_snapshot
from jshi.experienceledger import SqliteExperienceLedger
from jshi.identity import IdentityRepository
from jshi.subject import SubjectProcess, SubjectRepository
from test_introspection import IntrospectionModel, SIX_ANSWERS, runtime


def _message(process, text='我确认上午十点可以', person='OBJ-USER', **kwargs):
    return process.activity_ledger.append_external('stone', actor_object_id=person, text_raw=text, **kwargs)


def _pending(process):
    return process.reflect('stone', '几点方便联系？', knowledge_gap='对方可联系的时间', object_id='OBJ-USER')


def _confirm(process, question, message, **kwargs):
    return process.revisit_introspection('stone', question, message.segment_id, resolve_knowledge_gap=True, **kwargs)


def _histories(process):
    return {r.content['cognitive_content_id']: r.content for r in process.repository.list_history('stone')
            if r.event_type == 'introspection_done'}


@pytest.mark.parametrize('mode', (0, 1, 2))
def test_confirm_only_latest_gap_revision_and_preserve_prior_results(tmp_path, mode):
    with override_snapshot({'INNER_ACTIVITY_MODE': mode}):
        process, _ = runtime(tmp_path)
        inner = process.reflection_executor.inner
        source = _pending(process)
        partial = _message(process, '上午一般可以')
        review = process.revisit_introspection('stone', source.id, partial.segment_id)
        assert review.evidence['knowledge_gap']
        first, = inner.drain('stone')
        assert not inner.questions.followups('stone', first.cognitive_content_id)['suggestions']
        complete = _message(process)
        with pytest.raises(ValueError, match='最新'):
            _confirm(process, source.id, complete)
        with pytest.raises(ValueError):
            _confirm(process, review.request_id, partial)
        pending = _confirm(process, review.request_id, complete)
        assert pending.evidence['knowledge_gap']
        assert inner.questions.followups('stone', pending.request_id)['knowledge_status'] == 'pending_confirmation'
        with pytest.raises(ValueError, match='仍待复查'):
            _confirm(process, review.request_id, complete)
        final, = process.drain_introspection('stone')
        assert inner.mode() == mode
        histories = _histories(process)
        for old in (source.id, first.cognitive_content_id):
            assert histories[old]['knowledge_gap'] == '对方可联系的时间'
            assert histories[old]['reference_status'] == 'not_connected'
            assert 'knowledge_resolution' not in histories[old]
        new = histories[final.cognitive_content_id]
        assert new['knowledge_gap'] == '' and new['reference_status'] == 'not_requested'
        confirmation = new['knowledge_resolution']
        assert confirmation['method'] == 'operator'
        assert confirmation['basis']['segment_id'] == complete.segment_id
        assert confirmation['basis']['cognition_id'] == first.cognitive_content_id
        assert complete.text_raw not in str(confirmation)
        latest = inner.questions.lookup('stone', pending.request_id)
        assert 'knowledge_gap' not in latest.evidence and 'knowledge_confirmation' not in latest.evidence
        report = inner.questions.followups('stone', latest.request_id)
        assert report['revision'] == 3 and report['suggestions'] and report['knowledge_status'] == 'resolved'
        assert inner.questions.followups('stone', source.id)['knowledge_status'] == 'waiting'
        assert [r['stage'] for r in report['observations']] == ['evidence', 'knowledge_confirmation']
        with pytest.raises(ValueError):
            _confirm(process, final.cognitive_content_id, _message(process))
        assert not inner.questions.has_pending('stone')


def test_gap_requires_explicit_confirmation_and_a_new_matching_external_original(tmp_path, monkeypatch):
    with override_snapshot({'INNER_ACTIVITY_MODE': 2}):
        process, _ = runtime(tmp_path)
        inner = process.reflection_executor.inner
        old = _message(process)
        question = _pending(process)
        fresh = _message(process)
        future = _message(process, occurred_at=fresh.occurred_at + timedelta(days=1))
        reply = process.activity_ledger.append_subject_reply('stone', text_raw='我猜十点')
        for message in (old, future, reply, _message(process, person='other'), _message(process, '   '),
                        replace(fresh, segment_id='absent')):
            with pytest.raises(ValueError):
                _confirm(process, question.id, message)
        for option in ({'stage': 'adopted'}, {'stage': 'outcome'}, {'suggestion': 'next_time'}):
            with pytest.raises(ValueError):
                _confirm(process, question.id, fresh, **option)
        with pytest.raises(ValueError):
            process.revisit_introspection('other', question.id, fresh.segment_id, resolve_knowledge_gap=True)
        with pytest.raises(ValueError):
            process.revisit_introspection('stone', question.id, fresh.segment_id, resolve_knowledge_gap='false')
        monkeypatch.setattr(inner.store.withdrawal_policy, 'intersects', lambda subject, ids: True)
        with pytest.raises(ValueError, match='撤回'):
            _confirm(process, question.id, fresh)
        assert not inner.questions.has_pending('stone')
        assert not inner.questions.followups('stone', question.id)['observations']


@pytest.mark.parametrize('failure', ('missing', 'withdrawn', 'changed', 'partial'))
def test_failed_confirmation_does_not_publish_unblocked_answer(tmp_path, monkeypatch, failure):
    with override_snapshot({'INNER_ACTIVITY_MODE': 2}):
        model = IntrospectionModel(payload=dict(SIX_ANSWERS, candidates=[
            dict(kind='capability', content='不能擅自确认时间', source_refs=['E1'])]))
        process, _ = runtime(tmp_path, model=model)
        inner = process.reflection_executor.inner
        source = _pending(process)
        message = _message(process, '十点' * 30000 if failure == 'partial' else '十点方便')
        pending = _confirm(process, source.id, message)
        with monkeypatch.context() as scoped:
            if failure == 'missing':
                scoped.setattr(process.activity_ledger, 'experiences_by_ids', lambda *a: ())
            if failure == 'changed':
                scoped.setattr(process.activity_ledger, 'experiences_by_ids',
                               lambda *a: (replace(message, text_raw='十点不方便'),))
            if failure == 'withdrawn':
                # Withdrawal after model computation but before publication.
                prepare = process.reflection.prepare_question
                def withdraw_after_model(*args, **kw):
                    result = prepare(*args, **kw)
                    scoped.setattr(inner.store.withdrawal_policy, 'intersects', lambda *a: True)
                    return result
                scoped.setattr(process.reflection, 'prepare_question', withdraw_after_model)
            run, = inner.drain('stone')
        history = _histories(process)[run.cognitive_content_id]
        assert history['knowledge_gap'] and history['knowledge_rejected']['reason']
        assert 'knowledge_resolution' not in history
        assert not inner.questions.followups('stone', run.cognitive_content_id)['suggestions']
        assert not run.answer.candidates
        assert len(model.purposes) == (2 if failure == 'withdrawn' else 1)
        # Rejected evidence cannot be retried under a new label. A fresh original can be reviewed.
        with pytest.raises(ValueError):
            _confirm(process, pending.request_id, message)
        _confirm(process, run.cognitive_content_id, _message(process))
        next_run, = inner.drain('stone')
        assert 'knowledge_resolution' in _histories(process)[next_run.cognitive_content_id]


def test_cli_requires_actual_segment_and_respects_data_space(tmp_path, monkeypatch, capsys):
    from jshi.app import cli
    root = tmp_path / 'isolated'
    with prepare_space(root, run_purpose='test', subject_id='stone'), override_snapshot({'INNER_ACTIVITY_MODE': 0}):
        process, _ = runtime(root, activity_ledger=SqliteExperienceLedger(root / 'subject.sqlite3'))
        monkeypatch.setattr(cli, '_runtime', lambda *a, **kw: (process, None, process.repository))

        def invoke(args):
            cli._dispatch(cli._parser().parse_args(['--data-dir', str(root), *args]))

        invoke(['reflect', 'stone', '几点见面？', '--knowledge-gap', '时间', '--object-id', 'OBJ-USER'])
        question, = _histories(process)
        capsys.readouterr()
        base = ['introspect-followup', 'stone', question]
        with pytest.raises(SystemExit, match='实际经历原段'):
            invoke(base + ['--resolve-knowledge-gap'])
        fresh = _message(process)
        with monkeypatch.context() as scoped:
            scoped.setattr(process.activity_ledger, 'experiences_by_ids',
                           lambda *a: (replace(fresh, provenance={}),))
            with pytest.raises(ValueError, match='数据空间'):
                _confirm(process, question, fresh)
        invoke(base + [fresh.segment_id, '--resolve-knowledge-gap'])
        assert '待核对原件后复查' in capsys.readouterr().out
        run, = process.drain_introspection('stone')
        assert 'knowledge_resolution' in _histories(process)[run.cognitive_content_id]


@pytest.mark.parametrize('remove_before_retry', (False, True))
def test_confirmation_rechecks_after_interruption_and_restart(tmp_path, monkeypatch, remove_before_retry):
    root = tmp_path / 'restart'
    ledger_path = root / 'subject.sqlite3'
    with prepare_space(root, run_purpose='test', subject_id='stone'), override_snapshot({'INNER_ACTIVITY_MODE': 0}):
        process, repo = runtime(root, activity_ledger=SqliteExperienceLedger(ledger_path))
        source = process.reflect('stone', '需要再核对', knowledge_gap='条件还没定')
        pending = _confirm(process, source.id, _message(process))
        with monkeypatch.context() as scoped:
            def fail(*args, **kwargs):
                raise RuntimeError('before commit')

            scoped.setattr(process.reflection, 'publish_question', fail)
            with pytest.raises(RuntimeError, match='before commit'):
                process.reflection_executor.inner.drain('stone')
        assert set(_histories(process)) == {source.id}
    with prepare_space(root, run_purpose='test', subject_id='stone'), override_snapshot({'INNER_ACTIVITY_MODE': 0}):
        model = IntrospectionModel()
        fresh = SubjectProcess(SubjectRepository(repo.path), IdentityRepository(process.identities.path),
                               model, activity_ledger=SqliteExperienceLedger(ledger_path))
        if remove_before_retry:
            monkeypatch.setattr(fresh.activity_ledger, 'experiences_by_ids', lambda *a: ())
        run, = fresh.reflection_executor.inner.drain('stone')
        assert run.request.request_id == pending.request_id
        assert not model.purposes
        assert not fresh.drain_introspection('stone')
        published = _histories(fresh)
        assert len(published) == 2
        assert bool(published[run.cognitive_content_id]['knowledge_gap']) == remove_before_retry
        assert ('knowledge_resolution' in published[run.cognitive_content_id]) != remove_before_retry
