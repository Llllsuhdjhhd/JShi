"""只用隔离观察、可追溯回执和离线模型替身验证迟到的定向线索。"""
from dataclasses import replace
import json
import time

import pytest

from jshi.core.data_space import prepare_space
from jshi.core.param_overlay import override_snapshot
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.memory.recall_flow import RecallFlow
from jshi.memory.working_set import RecallWorkingSetStore
from jshi.models import MemoryRatings, ModelResponse
from jshi.reflection.backlog import read_backlog
from jshi.reflection.inquiry_replay import replay
from jshi.reflection.memory_store import ReflectionMemoryStore, dump
from jshi.subject import CognitiveContent, CognitiveKind, EpistemicStatus, EvidenceKind


QUOTE = '昨天已经改三点了'
PLAN = [{'channel': 'verbal', 'text': '两点去。'}]


@pytest.fixture
def store(tmp_path):
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT': 0}):
        yield ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')


def observe(store, run, *, actor='p', session='text', subject='s', activity=None, single=True,
            event='old', created=None, mode=2, text='约好了几点去？', ratings=None, plan=PLAN,
            delivery=None, status='completed'):
    request = RecallRequestContext(subject, activity or 'a-' + run, session, text, run_id=run,
        created_at=created or time.time(), mode=mode, interlocutor_object_id=actor,
        object_ids=(actor,), input_revision='fact-' + run, single_speaker_input=single)
    events = (RecalledFragment(event, 'event', '通常是两点'),) if event else ()
    store.observe_run(RecallCandidateBatch(request, events, input_text=text, status=status,
                      assembly=dict(memory_chars=20, selected_limit=1)), events)
    store.link_run_outcome(run, plan, ratings or {})
    if delivery:
        store.link_delivery(request.activity_id, delivery)


def correction(store, **kwargs):
    settings = dict(text='不对，' + QUOTE, ratings={'previous_correction': QUOTE}, event='', plan=[])
    observe(store, 'next', **(settings | kwargs))


def row(store, run='old'):
    with store.connect() as db:
        return dict(db.execute('SELECT * FROM observations WHERE run_id=?', (run,)).fetchone())


@pytest.mark.parametrize('late', [True, False])
def test_exact_quote_reopens_skipped_original_and_is_hidden_from_blind_selection(store, late):
    observe(store, 'old', delivery=None if late else 'text_dispatched', ratings={'coverage':'sufficient'})
    assert json.loads(row(store)['outcome'])['evaluation_skipped'] == 'not_sampled'
    correction(store)
    if late:
        assert not store.next_recall('s')
        store.link_delivery('a-old', 'played')
    task = store.next_recall('s')
    assert task['run_id'] == 'old' and not task['recheck']
    outcome = json.loads(task['outcome'])
    assert 'evaluation_skipped' not in outcome and outcome['sampling'] == 'directed'
    assert outcome['recall_followup']['input_id'] == 'fact-next'
    assert outcome['recall_followup']['created'] == row(store, 'next')['created'] > task['created']
    assert QUOTE not in dump(task) and store.followup_quote(task) == QUOTE
    assert row(store,'next')['stage'] == 'done'
    def ask(packet):
        assert packet['task'] == 'select' and QUOTE not in dump(packet) and 'fact-next' not in dump(packet)
        return dict(decision='enough', reason='旧材料可供核对', query='', refs=['E1'], alternative=[])
    assert replay(task, root=store.path.parent, subject='s', ask=ask)['done']
    assert store.finish_legacy_evaluation(task, dict(feedback=[]), set(), False)
    store.link_run_outcome('next', [], {'previous_correction': QUOTE})
    store.link_delivery('a-old', outcome['delivery_status'])
    assert not row(store)['recheck']
    store.withdrawal_policy.refs['s'] = {'fact-next'}
    assert store.followup_quote(task) == ''


@pytest.mark.parametrize('first,second', [
    ({}, {'actor': 'stranger'}), ({}, {'actor': None}), ({}, {'single':False}),
    ({'single':False}, {}), ({}, {'session':'other'}), ({}, {'subject':'other'}),
    ({}, {'text':'主认知自己想出来的原话'}), ({}, {'ratings': {}}),
    ({}, {'ratings': {'previous_correction':'三'}}), ({}, {'mode':1}), ({'mode':1}, {}),
    ({'status':'disabled'}, {}), ({}, {'status':'disabled', 'mode':1}),
    ({}, {'status':'disabled', 'event':'old', 'ratings':{'items':[{'ref':'old', 'misleading':True}]}}),
    ({'plan':[]}, {}), ({'delivery':'cancelled'}, {}), ({'delivery':'partially_played'}, {}),
    ({}, {'activity':'a-old'}), ({'created':1}, {}),
    ({'created':2}, {'created':1}), ({'created':1}, {'created':1}),
])
def test_no_guessing_or_crossing_boundaries(store, first, second):
    observe(store, 'old', **({'delivery':'sent'} | first))
    correction(store, **second)
    assert not store.next_recall('s')
    assert 'recall_followup' not in json.loads(row(store)['outcome'])


@pytest.mark.parametrize('reason', ['turn','duplicate','foreign','withdrawn'])
def test_never_skip_an_intervening_turn_or_resolve_an_ambiguous_source(store, reason):
    observe(store, 'old', delivery='sent')
    if reason == 'turn':
        observe(store, 'intervening', actor='other')
    elif reason == 'duplicate':
        observe(store, 'another', activity='a-old', delivery='sent')
    elif reason == 'foreign':
        with store.connect() as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.origin.space_id','foreign')")
    else:
        store.withdrawal_policy.refs['s'] = {'fact-old'}
    correction(store)
    assert not store.next_recall('s')


@pytest.mark.parametrize('event,flag,trigger', [('old', True, True), ('other', True, False), ('old', 'false', False)])
def test_structured_conflict_requires_same_visible_source(store, event, flag, trigger):
    observe(store, 'old', delivery='played')
    correction(store, event=event, ratings={'items':[{'misleading': flag, 'ref':event}]})
    assert (row(store)['stage'] == 'evaluate') == trigger
    if trigger:
        assert json.loads(row(store)['outcome'])['recall_followup']['kind'] == 'misleading'
        assert not store.followup_quote(row(store))


def test_disabled_following_turn_can_supply_a_quote_but_cannot_itself_feed_back(store):
    observe(store, 'old', delivery='sent')
    request = RecallRequestContext('s', 'a-next', 'text', QUOTE, run_id='next', enabled=False,
        object_ids=('p',), interlocutor_object_id='p', input_revision='fact-next')
    flow = RecallFlow(None, store, RecallWorkingSetStore(store))
    batch = replace(flow.load_candidates(request), input_text=QUOTE)
    assert batch.status == 'disabled' and not batch.candidates
    flow.record_visible(batch, ())
    response = ModelResponse(text='谢谢提醒', model='local', memory_ratings=MemoryRatings(previous_correction=QUOTE))
    flow.complete(batch, (), response, {})
    assert store.followup_quote(store.next_recall('s')) == QUOTE
    assert row(store, 'next')['stage'] == 'done'
    assert read_backlog(store.path, 's')['skipped'] == {'disabled':1}


def test_queued_review_rechecks_after_export_and_drops_stale_replies(store):
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT': 100}):
        observe(store, 'old', delivery='sent')
    task = store.next_recall('s')
    assert store.finish_legacy_evaluation(task, dict(feedback=[]), set(), False)
    correction(store)
    assert not store.next_recall('s') and row(store)['recheck']
    projection = store.claim_projection('s', task['id'])
    store.finish_projection('s', projection, success=True)
    updated = store.next_recall('s')
    assert updated['id'] == task['id'] and store.followup_quote(updated) == QUOTE
    assert not store.finish_legacy_evaluation(task, dict(feedback=[]), set(), False)
    assert store.finish_legacy_evaluation(updated, dict(feedback=[]), set(), False)
    assert json.loads(row(store)['evaluation'])['revision'] == 2


def test_reopened_space_can_review_the_original_pair_but_never_link_different_runs(tmp_path):
    path = tmp_path / 'reflection_memory.sqlite3'
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT':0}):
        with prepare_space(tmp_path, run_purpose='test', subject_id='s'):
            store = ReflectionMemoryStore(path)
            observe(store, 'old', delivery='sent')
            correction(store)
            observe(store, 'before_restart', delivery='sent')
        with prepare_space(tmp_path, run_purpose='test', subject_id='s'):
            store = ReflectionMemoryStore(path)
            assert store.followup_quote(store.next_recall('s')) == QUOTE
            observe(store, 'after_restart', text=QUOTE, ratings={'previous_correction':QUOTE})
            assert row(store, 'before_restart')['stage'] == 'done'


def test_correction_defers_until_slot_available_without_resampling(store):
    observe(store, 'occupied', ratings={'coverage':'missing'})
    observe(store, 'old', delivery='sent')
    with override_snapshot({'REFLECTION_OBSERVATIONS':1, 'REFLECTION_SAMPLE_PERCENT':0}):
        correction(store)
        assert read_backlog(store.path,'s')['blocked'] == {'queue_capacity':1}
        task = store.next_recall('s')
        assert task['run_id'] == 'occupied'
        assert store.finish_legacy_evaluation(task, dict(feedback=[]), set(), False)
        assert store.next_recall('s')['run_id'] == 'old'


def test_late_playback_conflict_reopens_only_once(store):
    observe(store, 'old', delivery='sent')
    with store.connect() as db:
        db.execute('UPDATE observations SET inquiry=?, outcome=json_remove(outcome,?)',
                   (dump(dict(feedback_skipped='selection_agrees', done=True)), '$.evaluation_skipped'))
    store.link_delivery('a-old', 'cancelled')
    task = store.next_recall('s')
    assert task and json.loads(task['outcome'])['delivery_conflict']
    assert json.loads(task['inquiry'])['previous_feedback_skip'] == 'selection_agrees'
    assert store.finish_legacy_evaluation(task, dict(feedback=[]), set(), False)
    store.link_delivery('a-old', 'cancelled')
    assert not row(store)['recheck']


def test_manual_revision_routes_exact_activity_even_when_discovery_off(tmp_path):
    from test_introspection import runtime
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT':0, 'INNER_ACTIVITY_MODE':0}):
        process, repo = runtime(tmp_path)
        try:
            store = process.reflection_memory
            observe(store, 'old', subject='stone')
            observe(store, 'another', subject='stone')
            cognition = CognitiveContent(subject_id='stone', activity_id='a-old', kind=CognitiveKind.PERCEPTION,
                content='本周两点', epistemic_status=EpistemicStatus.ACCEPTED, evidence_kind=EvidenceKind.REPORT)
            repo.add_cognitive_content(cognition)
            process.transition_cognition(cognition.id, EpistemicStatus.REVISED, QUOTE)
            task = store.next_recall('stone')
            assert task['run_id'] == 'old' and QUOTE not in dump(task)
            assert json.loads(task['outcome'])['recall_followup']['kind'] == 'epistemic_revision'
        finally:
            process.reflection_executor.close()
            repo.flush_history()


def test_silent_empty_query_turn_does_not_block_followup_but_verbal_reply_does(store):
    observe(store, 'old', delivery='played')
    observe(store, 'silent', actor=None, single=False, text='', plan=[], status='empty_query', event='')
    correction(store)
    task = store.next_recall('s')
    assert task and task['run_id'] == 'old'
    assert store.followup_quote(task) == QUOTE

    observe(store, 'old2', delivery='played')
    observe(store, 'spoken_empty', actor=None, single=False, text='',
            plan=[{'channel': 'verbal', 'text': '我看到你回来了'}], status='empty_query', event='')
    observe(store, 'next2', activity='a-next2', text='不对，' + QUOTE,
            ratings={'previous_correction': QUOTE}, event='', plan=[])
    assert store.next_recall('s')['run_id'] == 'old'
    assert 'recall_followup' not in json.loads(row(store, 'old2')['outcome'])


def test_fast_path_segment_quote_links_only_when_unambiguous_and_unwithdrawn(tmp_path):
    from jshi.experienceledger.sqlite import SqliteExperienceLedger
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT': 0}):
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        ledger = SqliteExperienceLedger(tmp_path / 'subject.sqlite3')
        observe(store, 'old', delivery='played')
        time.sleep(0.01)
        seg = ledger.append_external('s', actor_object_id='p', text_raw='p：' + QUOTE)
        time.sleep(0.01)
        correction(store, text='你怎么在这里瞎扯呢？')
        task = store.next_recall('s')
        assert task and task['run_id'] == 'old'
        followup = json.loads(task['outcome'])['recall_followup']
        assert followup['source'] == 'segment' and followup['segment_id'] == seg.segment_id
        assert followup['input_id'] == seg.segment_id
        assert store.followup_quote(task) == QUOTE

        # Withdrawing the segment removes the quote on read.
        store.withdrawal_policy.refs['s'] = {seg.segment_id}
        assert store.followup_quote(task) == ''


@pytest.mark.parametrize('case', ['other_actor', 'ambiguous', 'withdrawn'])
def test_segment_quote_rejects_wrong_actor_ambiguous_or_withdrawn(tmp_path, case):
    from jshi.experienceledger.sqlite import SqliteExperienceLedger
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT': 0}):
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        ledger = SqliteExperienceLedger(tmp_path / 'subject.sqlite3')
        observe(store, 'old', delivery='played')
        time.sleep(0.01)
        if case == 'other_actor':
            ledger.append_external('s', actor_object_id='other', text_raw='other：' + QUOTE)
        elif case == 'ambiguous':
            ledger.append_external('s', actor_object_id='p', text_raw='p：' + QUOTE)
            ledger.append_external('s', actor_object_id='p', text_raw='p：再说一次' + QUOTE)
        else:
            seg = ledger.append_external('s', actor_object_id='p', text_raw='p：' + QUOTE)
            store.withdrawal_policy.refs['s'] = {seg.segment_id}
        time.sleep(0.01)
        correction(store, text='你怎么在这里瞎扯呢？')
        assert not store.next_recall('s')
        assert 'recall_followup' not in json.loads(row(store)['outcome'])
