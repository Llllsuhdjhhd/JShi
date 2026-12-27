"""Replay the delivery decisions that stalled a continuous, narrated room tour."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, main_preparation, run
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('choice', ['pause', 'continue', 'stop', 'unfinished'])
def test_completed_work_must_not_consume_a_new_question_while_paused(process, choice):
    async def scenario():
        messages = []

        async def send(message):
            messages.append(message)

        answer = entry(control='keep', work_target='', work_updates={'W1': 'keep'},
                       work_playback=choice, work_links={'I1': 'W1'}, front=None)
        answer['items'][0].update(person='unknown', certainty='unknown', why='说话人待确认')
        if choice == 'pause':
            # A proposed partial receipt without any actual quick answer must not own the result.
            answer['work_coverage'] = {'W1': {'scope': 'partial', 'remaining': '核对先前的房间'}}
        elif choice == 'stop':
            answer.update(control='stop', route='background', process_refs=[], work_links={},
                          work_updates={'W1': 'end'})
        elif choice == 'unfinished':
            answer.update(control='redirect', route='wait', process_refs=[], pending_refs=['I1'],
                          work_playback='pause', work_links={}, utterance_complete='incomplete')
        gate = VoiceJEV(Model([answer, main_preparation()]), mode='split', fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate)
        try:
            c.turn_sequence = 1
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('地图和挂历眼熟吗？', 'old'))
            await c._start_plan((ResponseItem('verbal', '看到挂历了。那张地图。'),), work.owner, c.epoch, key)
            await c.tts_task
            old = c.delivery.current
            for segment, phase in [(0, 'started'), (0, 'completed'), (1, 'started')]:
                await c.acknowledge(dict(reply_id=old.reply_id, segment=segment, phase=phase))
            c.slow_work.finish(key, output=False)
            await c.apply_reviewed_playback(old.reply_id, 'pause')
            assert old.state == 'paused' and old.reviewed_pause
            text = {'stop': '你别再说了', 'unfinished': '匠石你前面'}.get(choice, '哈喽匠石')
            await c.accept(Transcript(text, 'A', 0, 1800, True))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.input_idle.wait(), 4)
            await asyncio.wait_for(c.turn_queue.join(), 4)
            await c.flush_slow_work()
            main = [r for r in process.cognition.requests if r.purpose == 'subject_activity']
            if choice == 'pause':
                revised = c.slow_work.current['W1']
                assert old.state == 'stopped' and len(main) == 1 and revised.version == 2
                assert revised.played == '看到挂历了。' and revised.partial == '那张地图。'
                assert any(text in line for line in revised.corrections)
                assert not any(m['type'] == 'resume' for m in messages)
            else:
                assert not main
                assert old.state == {'continue': 'playing', 'stop': 'stopped', 'unfinished': 'paused'}[choice]
        finally:
            await c.close()

    asyncio.run(scenario())


def test_wait_while_paused_with_a_complete_direct_question_preserves_pause_and_advances():
    state = {'state': 'paused', 'slow_work': {'W1': {'问题': '记得这张图吗？'}},
             'interaction_origin': {'text': '匠石'}}
    answer = entry('wait', 'redirect', work_updates={'W1': 'keep'}, work_target='',
                   work_playback='pause', work_links={})
    result, model = run('split', answer, delivery=state)
    assert not result.model_error and result.route == 'main'
    assert result.work_playback == 'pause' and result.process_refs == ('I1',)
    assert len(model.requests) == 2 and not result.pending_refs
    stale, _ = run('split', answer, delivery={**state, 'expression_under_review': {'before_playback': ['I1']}})
    assert stale.model_error and not stale.work_updates


def test_held_work_cannot_take_the_first_half_of_a_complete_followup():
    answer = entry('wait', 'redirect', work_updates={'W1': 'hold'}, work_target='', front=None,
                   work_playback='pause', work_links={'I1': 'W1'}, pending_refs=['I2'], decision_refs=['I1', 'I2'])
    answer['items'] = [dict(i=n, person='unknown', certainty='unknown', why='说话人待确认') for n in (1, 2)]
    gate = VoiceJEV(Model([answer, main_preparation()]), mode='split', fallback_models=[])
    batch = [dict(n=n, text=text, who='unknown', source='voice')
             for n, text in enumerate(['你还记得吗？', '哈喽匠石。'], 1)]
    result = gate.decide_batch('stone', batch, [], {'state': 'paused', 'slow_work': {'W1': {'问题': '眼熟吗？'}},
                                                   'interaction_origin': {'text': '匠石'}})
    assert not result.model_error and not result.work_links and result.work_updates == {'W1': 'hold'}
    assert result.route == 'main' and result.process_refs == ('I1', 'I2')


@pytest.mark.parametrize('complete', [True, False])
def test_explicit_revision_during_wait_has_one_owner_and_no_schema_retry(complete):
    answer = entry('wait', 'keep', work_updates={'W1': 'revise'}, work_target='W1', work_links={'I1': 'W1'},
                   utterance_complete='complete' if complete else 'incomplete')
    result, model = run('split', answer, delivery={'state': 'completed', 'slow_work': {'W1': {'问题': '地点'}},
                                                  'interaction_origin': {'text': '匠石'}})
    assert not result.model_error and not result.stage_records[0].get('work_error')
    assert sum(r.purpose == 'voice_jev_entry' for r in model.requests) == 1
    if complete:
        assert result.route == 'main' and result.work_target == 'W1' and result.process_refs == ('I1',)
    else:
        assert result.route == 'wait' and not result.work_target and not result.work_links
        assert result.pending_refs == ('I1',) and result.work_updates == {'W1': 'hold'}


def test_only_the_latest_of_consecutive_revisions_occupies_main(process):
    async def scenario():
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0))
        c.turn_worker.cancel()
        await asyncio.gather(c.turn_worker, return_exceptions=True)
        try:
            c.slow_work.open((c.epoch, 1), question('眼熟吗？', 'old'))
            c.turn_sequence = 1
            ids = ['first', 'second', 'third']
            for iid in ids:
                c.slow_work.begin_review([iid])
            for iid, words in zip(ids, ['另一个房间', '一个走廊和书架', '地图和挂历']):
                await c.settle_slow_work([iid], {'W1': 'revise'}, inputs={iid: ('lux', words, 'lux-id')})
                assert c.turn_queue.empty()
                c.enqueue_turn(question(words, iid, 'W1'))
            assert not c.waiting_revisions and c.turn_queue.qsize() == 1
            latest, _ = c.turn_queue.get_nowait()
            c.turn_queue.task_done()
            revision = c.slow_work.open((c.epoch, 2), latest)
            assert latest.input_id == 'third' and len(revision.corrections) == 3
        finally:
            await c.close()

    asyncio.run(scenario())


def test_remaining_review_sees_new_question_once_and_preserves_recipient(process):
    async def scenario():
        model = Model([{'action': 'keep', 'keep_segments': [2], 'receipt_refs': ['D1'],
                        'after_delivery_remaining': '', 'reason': '已播问候没有覆盖后续提问'}])
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0),
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        try:
            envelope = question('我带你看看好不好？', 'old')
            work = c.slow_work.open((c.epoch, 1), envelope)
            work.note_playback('greeting', '好呀。', '我跟着你走。', audience=[('好呀。', ['P1（lux）'])])
            work.needs_coverage_review = True
            work.remaining = '回答新的追问'
            work.history.additions.update(a='lux：这是另一间。', b='lux：地图眼熟吗？')
            work.waiters['b'] = 'lux', '地图眼熟吗？', 'lux-id'
            turn = SimpleNamespace(turn_key=work.key, epoch=c.epoch, envelope=envelope)
            _, items = await c._review_remaining_plan(turn, work, [],
                [ResponseItem('verbal', '好呀。我还不知道。', ('lux-id',))])
            assert [item.text for item in items] == ['我还不知道。']
            assert len(model.requests) == 1
            text = model.requests[0].input_text
            material = json.loads(text)
            assert 'lux-id' not in text and text.count('地图眼熟吗？') == 1
            assert material['后续交代'] == ['补充或更正 lux：这是另一间。', '关联发言 P1（lux）：地图眼熟吗？']
            assert material['已开播但未确认播完'] == '我跟着你走。'
            assert material['已确认交付']['D1']['已播原话'] == '好呀。'
        finally:
            await c.close()

    asyncio.run(scenario())
