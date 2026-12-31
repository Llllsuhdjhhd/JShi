"""Replay the contradictory ownership signals seen in live follow-ups."""
import pytest

from tests.test_jev_split_modes import entry, preparation, run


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
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model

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
