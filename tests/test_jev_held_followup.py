"""Replay the contradictory ownership signals seen in live follow-ups."""
import asyncio
import json

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation, run
from tests.test_voice import FakeCloud, process


DELIVERY = {'state': 'playing', 'slow_work': {'W3': {'问题': '上一问'}, 'W6': {'问题': '转过来是什么？'}},
            'interaction_origin': {'text': '匠石'}}
HOLD = {'work_updates': {'W3': 'hold', 'W6': 'hold'}, 'work_links': {'I1': 'W6'}, 'work_target': ''}


@pytest.mark.parametrize('mode', ['combined', 'split'])
def test_complete_direct_question_can_take_floor_from_held_work(mode):
    result, model = run(mode, entry('wait', 'redirect', work_playback='pause', **HOLD), delivery=DELIVERY)
    assert result.judged and not result.routing_error and not result.model_error
    assert result.route == 'main' and result.process_refs == ('I1',) and not result.pending_refs
    assert result.work_updates == HOLD['work_updates'] and result.work_playback == 'pause'
    assert not result.work_links and not result.direct_reply
    assert sum(request.purpose in ('voice_jev', 'voice_jev_entry') for request in model.requests) == 1


def test_pre_playback_speech_cannot_pause_the_player():
    result, _ = run('combined', entry('wait', 'redirect', work_playback='pause', **HOLD),
                    delivery={**DELIVERY, 'expression_under_review': {'before_playback': ['I1']}})
    assert result.routing_error and not result.work_updates and not result.work_playback


REVISION = {'work_updates': {'W3': 'hold', 'W6': 'revise'}, 'work_links': {'I1': 'W6'}, 'work_target': 'W6'}


@pytest.mark.parametrize('mode', ['combined', 'split'])
@pytest.mark.parametrize('state', ['thinking', 'playing', 'paused'])
def test_complete_revision_routes_to_the_named_work_without_rejudging(mode, state):
    delivery = {**DELIVERY, 'state': state}
    answer = entry('wait', 'redirect', **REVISION)
    if state != 'thinking':
        # The correction reached ASR just after the answer it revises started.
        delivery['expression_under_review'] = {'work': 'W6', 'before_playback': ['I1']}
        answer['work_playback'] = 'pause'
    received = []
    result, model = run(mode, answer, delivery=delivery, on_entry=received.append)
    assert not result.model_error and not result.routing_error
    assert len(received) == 1 and received[0].work_target == 'W6'
    assert result.route == 'main' and result.process_refs == ('I1',) and not result.pending_refs
    assert result.work_links == REVISION['work_links'] and result.work_updates == REVISION['work_updates']
    assert result.work_playback == answer.get('work_playback', '') and not result.direct_reply
    assert result.stage_records[0]['normalization'] == 'complete_inputs_revise_work'
    assert json.loads(result.stage_records[0]['raw'])['route'] == 'wait'
    assert sum(r.purpose in ('voice_jev', 'voice_jev_entry') for r in model.requests) == 1


@pytest.mark.parametrize('work,bad', [
    ('W3', {}), ('', {}), ('W6', {'work_links': {}}), ('W6', {'work_playback': 'continue'}),
    ('W6', {'work_updates': {'W6': 'revise'}}), ('W6', {'work_links': {'I1': 'W3'}}),
])
def test_wait_cannot_revise_or_pause_an_unrelated_or_unconfirmed_answer(work, bad):
    delivery = {**DELIVERY, 'expression_under_review': {'work': work, 'before_playback': ['I1']}}
    received = []
    answer = entry('wait', 'redirect', **{**REVISION, 'work_playback': 'pause', **bad})
    result, _ = run('combined', answer, delivery=delivery, on_entry=received.append)
    assert result.routing_error and not result.work_target and not result.work_playback and not received


def test_direct_yield_during_paused_quick_reply_neither_resumes_nor_answers(process):
    async def scenario():
        messages = []

        async def send(message):
            messages.append(message)

        answer = entry('wait', 'redirect', preparation=None, items=[
            {'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '说话人待确认'}])
        model = Model([answer])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='combined', fallback_models=[]))
        try:
            c.jev_interaction_origin = {'text': '请匠石回答我的问题'}
            await c._start_plan((ResponseItem('verbal', '第一句。第二句。', ('lux-id',)),),
                                'lux-id', c.epoch, (c.epoch, 1))
            reply = c.delivery.current
            await c.acknowledge({'reply_id': reply.reply_id, 'segment': 0, 'phase': 'started'})
            assert c.delivery.pause()
            await c.accept(Transcript('好了。', 'A', 3, 5, True, input_id='new'))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.input_idle.wait(), 4)
            await c.noise()
            assert reply.state == 'stopped' and 'new' in c.jev_pending_inputs
            assert not any(m['type'] == 'resume' for m in messages)
            assert not process.cognition.requests
        finally:
            await c.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('state,before', [('playing', []), ('paused', ['I1']), ('completed', [])])
def test_ambiguous_complete_turn_cannot_cancel_unpaused_or_later_speech(state, before):
    received = []
    response = entry('wait', 'redirect', preparation=None)
    gate = VoiceJEV(Model([response]), mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'source': 'voice', 'who': 'P1', 'text': '匠石，稍等。'}], [],
                               {'state': state, 'expression_under_review': {'before_playback': before}},
                               on_entry=received.append)
    assert result.routing_error and not received


def test_unfinished_direct_question_stays_in_listening_queue():
    result, _ = run('combined', entry('wait', 'redirect', work_playback='pause',
                                     utterance_complete='incomplete', **HOLD), delivery=DELIVERY)
    assert not result.routing_error and result.route == 'wait' and result.pending_refs == ('I1',)
    assert not result.work_links


def test_redundant_revision_target_on_hold_does_not_steal_main_input():
    answer = entry(control='keep', **{**HOLD, 'work_target': 'W6'})
    result, model = run('combined', answer, delivery={**DELIVERY, 'state': 'stopped'})
    assert result.judged and result.route == 'main' and result.process_refs == ('I1',)
    assert not result.work_links and not result.work_target and result.work_updates == HOLD['work_updates']
    assert len(model.requests) == 1 and not result.stage_records[0].get('work_error')


def test_incomplete_coverage_defers_untrusted_draft_without_losing_pause_or_owner():
    answer = entry(work_updates={'W3': 'hold', 'W6': 'keep'}, work_target='', work_playback='pause',
                   work_links={'I1': 'W6'}, work_coverage={'W6': {'scope': 'full'}})
    result, model = run('combined', answer, preparation(route='self_reply', reply='好呀。', level=3),
                        delivery=DELIVERY)
    assert result.judged and result.route == 'main' and result.process_refs == ('I1',)
    assert not result.work_coverage and not result.direct_reply
    assert result.work_updates == answer['work_updates'] and result.work_links == answer['work_links']
    assert result.work_playback == 'pause' and not result.stage_records[0].get('work_error')
    assert len(model.requests) == 1


def test_future_greeting_followup_does_not_claim_playback_for_missing_coverage():
    answer = entry(work_updates={'W3': 'hold', 'W6': 'keep'}, work_target='', work_playback='pause',
                   work_links={'I1': 'W6'}, work_coverage={'W6': {'scope': 'full'}},
                   preparation={'route': 'self_reply', 'reply': '好，等你回来。'})
    model = Model([answer])
    batch = [{'n': 1, 'source': 'voice', 'who': 'P1', 'text': '我走开以后，等我回来，你再给我打个招呼。'}]
    result = VoiceJEV(model, mode='combined', fallback_models=[]).decide_batch('stone', batch, [], DELIVERY)
    assert len(model.requests) == 1 and result.route == 'main'
    assert not result.direct_reply and not result.work_coverage and not result.stage_records[0].get('work_error')
    assert result.work_links == {'I1': 'W6'} and result.work_playback == 'pause'


@pytest.mark.parametrize('bad', [
    {'work_target': 'W9'}, {'work_links': {'I1': 'W3'}},
    {'work_updates': {'W3': 'keep', 'W6': 'keep'}}, {'work_coverage': {'W9': {'scope': 'full'}}},
])
def test_conflicting_or_unknown_ownership_still_needs_review(bad):
    answer = entry(**{'work_updates': {'W3': 'hold', 'W6': 'keep'}, 'work_target': '',
                      'work_playback': 'pause', 'work_links': {'I1': 'W6'},
                      'work_coverage': {'W6': {'scope': 'full'}}, **bad})
    result, _ = run('combined', answer, preparation(route='self_reply', reply='好呀。', level=3),
                    delivery=DELIVERY)
    assert not result.work_updates and not result.work_links and not result.work_coverage
    assert result.stage_records[0].get('work_error')


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('control', ['keep', 'stop'])
def test_paused_answer_uses_the_decision_not_a_stop_word(mode, control):
    # The same acknowledgement can encourage the speaker or close the topic.
    # Check the actual request and both structured outcomes, without an online model.
    decision = entry('background', control, decision_reason='应和' if control == 'keep' else '结束解释')
    decision['preparation' if mode == 'combined' else 'front'] = None
    model = Model([decision])
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    batch = [{'n': 1, 'source': 'voice', 'who': 'P1', 'text': '好了。', 'at': 1000,
              'voice_evidence': {'pick': 'P1', 'strength': 'weak'},
              'candidates': [{'who': 'P1', 'score': 1., 'source': 'personal_classifier', 'verified': False}]}]
    result = gate.decide_batch('stone', batch, [], {
        'state': 'paused', 'now': 2000, 'interaction_origin': {'text': '请解释一下'}})
    assert result.judged and not result.routing_error and result.control == control
    assert not result.direct_reply and not result.waiting_reply
    request, = model.requests
    assert '好了。' in request.input_text and '暂停' in request.input_text
    assert '暂停时 keep 会允许续播' in request.system_extra
    assert 'withdraw、stop 和 background' in request.system_extra


@pytest.mark.parametrize('mode', ['combined', 'split'])
@pytest.mark.parametrize('state', ['paused', 'thinking'])
def test_revision_has_one_answer_even_with_short_reply_permission(mode, state):
    delivery = {**DELIVERY, 'state': state, 'short_chat': {'allowed': True, 'scope': 'person', 'person_code': 'P1'}}
    answer = entry('prepare', 'redirect', **REVISION, work_coverage={k: {'scope':'none'} for k in DELIVERY['slow_work']})
    if state == 'paused':
        answer['work_playback'] = 'pause'
    result, _ = run(mode, answer, preparation(route='self_reply', reply='好，你指给我看。', level=3),
                    delivery=delivery)
    assert result.route == 'main' and result.work_target == 'W6' and not result.model_error
    assert not result.direct_reply and not result.work_coverage and result.work_links == {'I1':'W6'}


@pytest.mark.parametrize('recall', [True, False])
def test_unaccounted_ack_does_not_drop_revision_or_its_recall_choice(recall):
    plan = preparation(level=2, waiting_reply='我想想', recall_memory=recall, recall_query='上次的布局' if recall else '')
    result, _ = run('combined', entry('prepare', 'redirect', **REVISION, work_coverage={}, work_playback='pause'),
                    plan, delivery={**DELIVERY, 'state':'paused'})
    assert result.work_target == 'W6' and not result.waiting_reply and not result.model_error
    assert result.main_prompt_hint['recall_memory'] is recall
    assert result.stage_records[0]['waiting_offer']['proposed']
