"""Replay the speech/control contradictions from the living-room run."""
import asyncio
import json

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry
from tests.test_voice import FakeCloud, process


def replay(state, words, *, contact=True, before=(), overlap=False, **fields):
    refs = [f'I{i}' for i in range(1, len(words) + 1)]
    batch = [{'n': i, 'source': 'voice', 'text': text, 'who': 'unknown'}
             for i, text in enumerate(words, 1)]
    data = entry('wait', 'stop', utterance_complete='incomplete', pending_refs=refs,
                 preparation=None, decision_refs=refs,
                 participation={'verdict': 'continue', 'basis': '对方仍在纠正回答内容'},
                 items=[dict(i=r['n'], person='unknown', certainty='unknown', why='未辨人') for r in batch])
    data.update(fields)
    delivery = {'state': state, 'expression_under_review': {'before_playback': list(before)}}
    if contact:
        delivery['interaction_origin'] = {'text': '匠石，你看一下这个房间。'}
    if 'work_updates' in data:
        data.setdefault('work_target', '')
        delivery['slow_work'] = {ref: {'版本': 1} for ref in data['work_updates']}
    calls = []
    model = Model([data])
    result = VoiceJEV(model, mode='combined', fallback_models=[]).decide_batch(
        'stone', batch, [], delivery, overlap=overlap, on_entry=calls.append)
    assert len(model.requests) == 1
    assert not result.direct_reply and not result.waiting_reply
    if not result.model_error:
        assert len(calls) == 1
        assert (calls[0].route, calls[0].control) == (result.route, result.control)
    return result, calls


@pytest.mark.parametrize('state, words', [
    ('paused', ['我不是这个，不是这个，你。']),
    ('playing', ['我不是这个，不是这个，你。', '我。']),
])
def test_interrupted_correction_yields_to_speaker_and_discards_draft(state, words):
    # The speaker's correction is cited. The isolated “我” is pending, not evidence.
    result, _ = replay(state, words, decision_refs=['I1'], work_updates={'W7': 'hold'}, work_playback='stop',
                       preparation={'route': 'main', 'level': 2} if len(words) > 1 else None)
    assert result.judged and not result.routing_error
    assert (result.control, result.route, result.work_playback) == ('redirect', 'wait', 'stop')
    assert result.pending_refs == tuple(f'I{i}' for i in range(1, len(words) + 1))
    assert not result.process_refs and result.work_updates == {'W7': 'hold'}
    assert json.loads(result.model_raw)['control'] == 'stop'


def test_uncertain_overlap_after_stop_does_not_interrupt_or_own_next_turn():
    result, _ = replay('stopped', ['送货司机一边又创办了一个小餐饮品牌不过他', '还是'],
                       overlap=True, interaction='uncertain', work_updates={'W3': 'hold', 'W4': 'hold'},
                       participation={'verdict': 'uncertain', 'basis': '原表达已撤下，归属未定'})
    assert result.judged and not result.routing_error
    assert result.route == 'background' and result.control == 'keep'
    assert not result.process_refs and not result.pending_refs and not result.work_playback
    assert result.work_updates == {'W3': 'hold', 'W4': 'hold'}


def test_completed_direct_continuation_after_playback_is_handed_off_once():
    result, _ = replay('completed', ['嗯，你。', '我带到客厅里面了，你要不要看一下这个地方？'],
                       control='redirect', utterance_complete='complete')
    assert result.judged and not result.routing_error
    assert (result.control, result.route) == ('keep', 'main')
    assert result.process_refs == ('I1', 'I2') and not result.pending_refs


def test_unfinished_revision_keeps_the_utterance_without_starting_a_revision():
    result, _ = replay('thinking', ['现在你没有被搬过来，我。'], route='prepare', control='keep',
                       process_refs=['I1'], pending_refs=[], work_updates={'W7': 'revise'},
                       work_target='W7', work_links={'I1': 'W7'},
                       preparation={'route': 'main', 'level': 2, 'recall_memory': True})
    assert result.judged and not result.routing_error
    assert (result.control, result.route, result.pending_refs) == ('keep', 'wait', ('I1',))
    assert not result.process_refs and not result.work_target and not result.work_links
    assert result.work_updates == {'W7': 'hold'}


@pytest.mark.parametrize('options', [
    {'contact': False}, {'overlap': True}, {'decision_refs': ['I1']},
    {'before': ['I1']}, {'interaction': 'uncertain'}, {'work_updates': {'W7': 'keep'}},
])
def test_ambiguous_wait_does_not_invent_a_new_answer(options):
    result, calls = replay('completed', ['嗯。', '等一下。'], control='redirect',
                           utterance_complete='complete', **options)
    assert result.route != 'main'
    assert all(c.control == 'keep' and c.route == 'background' for c in calls)


def test_withdrawal_still_ends_the_turn():
    result, _ = replay('playing', ['好了，停。'], work_updates={'W7': 'end'}, work_playback='stop',
                       participation={'verdict': 'withdraw', 'basis': '对方要求结束'})
    assert result.control == 'stop' and result.route == 'background'
    assert not result.pending_refs and result.work_updates == {'W7': 'end'}


def test_correction_before_playback_cannot_cancel_the_new_player():
    result, calls = replay('playing', ['我不是这个，你。', '我。'], before=['I1'], decision_refs=['I1'],
                           work_updates={'W7': 'hold'}, work_playback='stop')
    assert result.routing_error and not calls and not result.work_playback


def test_ungrounded_input_cannot_stop_an_answer():
    result, _ = replay('playing', ['不是，你。'], contact=False,
                       work_updates={'W7': 'hold'}, work_playback='stop')
    assert result.control == 'keep' and result.route == 'background'
    assert not result.work_playback and not result.work_updates


def test_runtime_retains_the_correction_without_resuming_or_reanswering(process):
    async def scenario():
        answer = entry('wait', 'stop', utterance_complete='incomplete', preparation=None,
                       participation={'verdict': 'continue', 'basis': '对方正在纠正'},
                       items=[dict(i=1, person='unknown', certainty='unknown', why='待辨人')])
        model = Model([answer])
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda _: asyncio.sleep(0),
                              jev=VoiceJEV(model, mode='combined', fallback_models=[]))
        try:
            c.jev_interaction_origin = {'text': '匠石，帮我看一下。'}
            await c._start_plan((ResponseItem('verbal', '这是厨房。', ('lux-id',)),),
                                'lux-id', c.epoch, (c.epoch, 1))
            previous = c.delivery.current
            await c.acknowledge({'reply_id': previous.reply_id, 'segment': 0, 'phase': 'started'})
            await c.accept(Transcript('不是这个，你。', 'A', 3, 5, True, input_id='correction'))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.input_idle.wait(), 4)
            assert previous.state == 'stopped' and list(c.jev_pending_inputs) == ['correction']
            assert not process.cognition.requests
        finally:
            await c.close()
    asyncio.run(scenario())
