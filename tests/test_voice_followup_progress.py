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


@pytest.mark.parametrize('case', ['stopped', 'active', 'background', 'unfinished'])
def test_normalized_wait_revises_only_a_finished_undelivered_answer(process, case):
    async def scenario():
        answer = entry('background' if case == 'background' else 'wait', 'keep',
                       work_updates={'W1': 'keep'}, work_links={'I1': 'W1'}, work_target='',
                       preparation=None, utterance_complete='incomplete' if case == 'unfinished' else 'complete')
        answer['items'][0].update(person='unknown', certainty='unknown', why='本句声纹不清')
        gate = VoiceJEV(Model([answer]), mode='combined', fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0), jev=gate)
        try:
            c.turn_sequence = 1
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('还记得以前的房间吗？', 'old'))
            if case != 'active':
                work.waiters['earlier'] = ('原提问人', '和刚才一样吗？', 'lux-id')
                await c._start_plan((ResponseItem('verbal', '我在对照。还有些疑问。'),), work.owner, c.epoch, key)
                await c.tts_task
                reply = c.delivery.current
                await c.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase='started'))
                c.slow_work.finish(key, output=False)
                await c.apply_reviewed_playback(reply.reply_id, 'stop')
                assert work.output_done and not work.delivered and not work.closed
            await c.accept(Transcript('还有别的细节吗？', 'A', 0, 1900, True, input_id='follow',
                                      identity_uncertain=case == 'active'))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.input_idle.wait(), 4)
            await asyncio.wait_for(c.turn_queue.join(), 4)
            main = [r for r in process.cognition.requests if r.purpose == 'subject_activity']
            if case == 'stopped':
                assert len(main) == 1
                revision = c.slow_work.current['W1']
                assert revision.version == 2 and revision.revised_by == ()
                assert 'follow' in revision.waiters and 'earlier' in revision.waiters
                assert any('还有别的细节吗' in text for text in revision.corrections)
            else:
                assert not main and c.slow_work.current['W1'] is work
                if case == 'active':
                    # The original listener receives the complete answer. An
                    # unassigned link is neither a new listener nor proof it was answered.
                    assert 'follow' in work.waiters
                    c.slow_work.finish(key, output=False)
                    await c._start_plan((ResponseItem('verbal', '我还记得。', (work.owner,)),),
                                        work.owner, c.epoch, key)
                    await c.tts_task
                    for phase in ('started', 'completed'):
                        await c.acknowledge(dict(reply_id=c.delivery.current.reply_id, segment=0, phase=phase))
                    assert work.delivered and work.deferred_waiters == {'follow'}
                    assert c.turn_queue.empty() and not work.answered_waiters
        finally:
            await c.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('source', ['start', 'other', None])
def test_timed_out_followup_can_be_reviewed_after_a_long_delivered_answer(process, source):
    from time import time
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence

    async def run():
        async def send(event): pass
        first = entry(control='keep', preparation={'route': 'main', 'level': 2},
                      items=[dict(i=1, person='unknown', certainty='unknown', why='姓名待核')])
        model = Model([first, TimeoutError('入口请求超时')])
        gate = VoiceJEV(model, mode='combined', fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate)
        try:
            speaker = SpeakerEvidence('A', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
            now = time()*1000
            start = SceneUtterance('匠石，我们先这样，怎么样？', speaker, 0, 1400,
                                   input_id='start', received_at_ms=now-16750)
            _, initial, _ = await c._judge_once((start,), speaker, False)
            assert initial['interaction'] == 'direct', initial
            c.input_records['start'] = {'revision_version': 0}
            if source:
                c.reply_input_ids['jev-delivery'] = [source]
                c._remember_reply_origin('jev-delivery', '', {source: 0})
            await c._start_plan((ResponseItem('verbal', '好，那就先这样。', ('lux-id',)),),
                                'lux-id', c.epoch, 'jev-delivery')
            await c.tts_task
            for phase in ('started', 'completed'):
                await c.acknowledge(dict(reply_id=c.delivery.current.reply_id, segment=0, phase=phase))
            c.played_history[-1]['at'] = now-4900
            followup = SceneUtterance('你没觉得我在跟你说话吗？', speaker, 14000, 16750,
                                      input_id='question', received_at_ms=now)
            _, record, _ = await c._judge_once((followup,), speaker, False)
            if source != 'start':
                assert record['path'] != 'active_speech_review', record
                return
            assert record['path'] == 'active_speech_review', record
            assert record['route'] == 'main' and record['process_refs'] == ['I1']
            assert not record['direct_reply']
        finally:
            await c.close()
    asyncio.run(run())


def test_revision_context_keeps_the_order_and_scope_of_each_original_input(process):
    async def scenario():
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0))
        try:
            work = c.slow_work.open((c.epoch, 1), question('以前见过吗？', 'old'))
            # The later correction was reviewed first and also became a waiter.
            work.history.additions.update(second='lux：电脑还在原处。', first='lux：我带你过来了。')
            work.waiters['second'] = ('lux', '电脑还在原处。', 'lux-id')
            work.waiters['third'] = ('乙', '电脑还在原处。', 'other-id')
            work.waiter_sources['third'] = SimpleNamespace(speaker=SimpleNamespace(status='provisional'))
            work.deferred_waiters.add('third')
            c.input_records.update(first={'received_at_ms': 10}, second={'received_at_ms': 20},
                                   third={'received_at_ms': 30})
            context = c._revision_context(work)
            card = json.loads(context.split('\n', 1)[1])
            assert '补充或更正' not in card and '等这份结果的追问' not in card
            assert card['后续交代'] == ['补充或更正 lux：我带你过来了。',
                                      '关联发言 P1（lux）：电脑还在原处。',
                                      '补充或更正 待核声音（可能为乙）：电脑还在原处。']
            assert 'lux-id' not in context and 'other-id' not in context
            assert len(work.history.additions) == 2 and len(work.waiters) == 2
            for n in range(13):
                work.history.additions[str(n)] = '甲：' + '长' * 211 + str(n)
            assert '长' * 211 + '12' in c._revision_context(work)
            assert len(c._review_followups(work)) == 13
        finally:
            await c.close()

    asyncio.run(scenario())
