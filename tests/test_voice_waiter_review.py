"""Playback receipt, follow-up coverage and subsequent fast judgment have separate owners."""
import asyncio
from threading import Event
from dataclasses import replace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance
from jshi.models import ResponseItem
from jshi.voice.jev import InterruptDecision
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


async def start(process):
    async def send(message):
        pass

    c = VoiceConversation(process, 'stone', FakeCloud(), send)
    # Inspect the next ordinary fast-judge batch before a worker consumes it.
    c.judge_worker.cancel()
    await asyncio.gather(c.judge_worker, return_exceptions=True)
    envelope = question('先不要继续说。', 'first')
    work = c.slow_work.open((c.epoch, 1), envelope)
    c.slow_work.finish(work.key, output=False)
    await c._start_plan((ResponseItem('verbal','好，我不说了。',('lux-id',)),), 'lux-id', c.epoch, work.key)
    await c.tts_task
    return c, work, envelope.speaker


def incoming(c, speaker, texts):
    rows = [SceneUtterance(text, speaker, n*100, n*100+75, input_id=f'follow{n}')
            for n,text in enumerate(texts,1)]
    c.scene.extend(rows)
    c.slow_work.begin_review([r.input_id for r in rows])
    return rows


async def link(c, work, rows):
    ids = [r.input_id for r in rows]
    return await c.settle_slow_work(ids, {work.ref:'keep'}, ticket=c.slow_work.ticket(ids),
        links={i:work.ref for i in ids}, inputs={r.input_id:(r.speaker.label,r.text,r.speaker.object_id) for r in rows},
        utterances={r.input_id:r for r in rows})


async def ack(c, phase):
    await c.acknowledge({'reply_id':c.delivery.current.reply_id,'segment':0,'phase':phase})


@pytest.mark.parametrize('late_link', [True,False])
@pytest.mark.parametrize('all_missed', [True,False])
def test_two_waiters_heard_same_real_reply_but_only_answered_followups_close(process, monkeypatch, late_link, all_missed):
    async def run():
        c, work, who = await start(process)
        requests = []
        try:
            def review(subject, **kwargs):
                requests.append(kwargs)
                return {'K1': {'action':'recheck','reason':'问候尚未回应','receipt_refs':[]},
                        'K2': {'action':'recheck' if all_missed else 'covered','reason':'按收到的实际答复核对',
                               'receipt_refs':[] if all_missed else ['D1']}}
            monkeypatch.setattr(c.jev,'review_waiters',review)
            rows = incoming(c, who, ['你好，听见了吗？','你好呀。' if all_missed else '你会先停下吧？'])
            if not late_link:
                await link(c,work,rows)
            await ack(c,'started')
            assert not requests and not c.slow_work.waiter_reviews and not work.answered_waiters
            await ack(c,'completed')
            if late_link:
                assert not c.slow_work.waiter_reviews
                await link(c,work,rows)
            await asyncio.wait_for(c._waiter_review_task, 3)
            assert work.closed and not c.slow_work.waiter_reviews
            assert len(requests) == 1
            assert requests[0]['goal'] == work.question
            assert requests[0]['delivered'] == [{'text':'好，我不说了。','recipients':[c._recipient_reference('lux-id')]}]
            assert requests[0]['waiters'] == [{'text':r.text,'recipient':c._recipient_reference('lux-id')} for r in rows]
            outstanding = rows if all_missed else rows[:1]
            assert list(c.judge_pending)[0]['current'] == outstanding and len(c.judge_pending) == 1
            assert work.answered_waiters == (() if all_missed else ('lux',))
            assert list(c.waiter_rechecks) == [r.input_id for r in outstanding]
            assert [r['原话'] for r in c.waiter_recheck_material(c.waiter_rechecks)] == [r.text for r in outstanding]
            await ack(c,'completed')
            c._schedule_waiter_reviews(retry=True)
            assert len(requests) == 1 and len(c.judge_pending) == 1
            c._finish_waiter_rechecks(outstanding, valid=False)
            assert list(c.unsettled_work_inputs.values()) == outstanding
            c._finish_waiter_rechecks(outstanding, valid=True)
            assert not c.waiter_rechecks
        finally:
            await c.close()
    asyncio.run(run())


def test_failed_reviewer_waits_for_next_trigger(process, monkeypatch):
    async def run():
        c, work, who = await start(process)
        requests = []
        try:
            def review(*args, **kwargs):
                requests.append(kwargs)
                if len(requests) == 2:
                    return {'K1':{'action':'recheck','reason':'问候未答','receipt_refs':[]}}
            monkeypatch.setattr(c.jev,'review_waiters',review)
            rows = incoming(c,who,['你好。'])
            await link(c,work,rows)
            await ack(c,'completed')
            initial = c._waiter_review_task
            await asyncio.wait_for(initial,3)
            assert c.slow_work.waiter_reviews[rows[0].input_id].status == 'failed'
            c._schedule_waiter_reviews()
            assert initial is c._waiter_review_task and not c.judge_pending
            c._schedule_waiter_reviews(retry=True)
            await asyncio.wait_for(c._waiter_review_task,3)
            assert list(c.judge_pending)[0]['current'] == rows
        finally:
            await c.close()
    asyncio.run(run())


def test_new_main_turn_receives_the_rechecked_words_and_the_actual_old_answer(process, monkeypatch):
    async def run():
        c, work, who = await start(process)
        try:
            monkeypatch.setattr(c.jev, 'review_waiters', lambda *args, **kwargs: {
                'K1':{'action':'recheck','reason':'已播的答复没有回应招呼','receipt_refs':[]}})
            rows = incoming(c, who, ['请跟他打招呼。'])
            await link(c, work, rows)
            await ack(c, 'completed')
            await asyncio.wait_for(c._waiter_review_task, 3)
            current = c._take_judge_group()['current']
            call = {'judged':True, 'route':'main', 'ms':0, 'input_ids':[u.input_id for u in current]}
            proceed, _ = await c._settle_judgment(current, InterruptDecision('respond'), call, (), origin='speech')
            assert proceed and not c.waiter_rechecks
            received = []
            async def receive(envelope, epoch):
                received.append(envelope.delivery_context)
            monkeypatch.setattr(c, '_respond', receive)
            c.enqueue_turn(replace(question(current[0].text, current[0].input_id), current_utterances=tuple(current),
                                   jev_calls=(call,)))
            await asyncio.wait_for(c.turn_queue.join(), 3)
            assert len(received) == 1
            handoff = received[0].split('【快思考交回的未答事项】')[1]
            assert all(words in handoff for words in ('请跟他打招呼。', '好，我不说了。', '没有回应招呼'))
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('supersede', ['epoch','asr'])
def test_review_in_flight_yields_to_current_epoch_or_corrected_source(process, monkeypatch, supersede):
    async def run():
        c, work, who = await start(process)
        entered, resume = Event(), Event()
        requests = []
        try:
            def review(*args, **kwargs):
                requests.append(kwargs)
                if len(requests) == 1:
                    entered.set()
                    assert resume.wait(3)
                    return {'K1':{'action':'covered','reason':'旧判断','receipt_refs':['D1']}}
                return {'K1':{'action':'recheck','reason':'新轮重新核对','receipt_refs':[]}}
            monkeypatch.setattr(c.jev,'review_waiters',review)
            rows = incoming(c,who,['你好呀。'])
            await link(c,work,rows)
            await ack(c,'completed')
            assert await asyncio.to_thread(entered.wait,3)
            old_task = c._waiter_review_task
            if supersede == 'asr':
                c.slow_work.begin_review([rows[0].input_id], force=True)
            else:
                c.epoch += 1
            resume.set()
            await asyncio.wait_for(old_task,3)
            if supersede == 'epoch':
                await asyncio.sleep(0)
                await asyncio.wait_for(c._waiter_review_task,3)
                assert len(requests) == 2 and list(c.judge_pending)[0]['current'] == rows
            else:
                assert len(requests) == 1 and not c.judge_pending
            assert not work.answered_waiters and not c.slow_work.waiter_reviews
        finally:
            resume.set()
            await c.close()
    asyncio.run(run())


def test_waiter_review_expires_while_model_runs_without_discarding_fresh_siblings(process, monkeypatch):
    async def run():
        c, work, who = await start(process)
        try:
            now = [1_798_719_717.1]
            monkeypatch.setattr('jshi.app.voice_waiter_review.time', lambda: now[0])
            def review(*args, **kwargs):
                now[0] += .7
                return {f'K{i}': {'action': 'recheck', 'reason': '旧答尚未回答', 'receipt_refs': []}
                        for i in (1, 2)}
            monkeypatch.setattr(c.jev, 'review_waiters', review)
            rows = [replace(r, received_at_ms=(now[0] - delay) * 1000)
                    for r, delay in zip(incoming(c, who, ['知道了不？', '那这里呢？']), (14.5, 5.))]
            await link(c, work, rows)
            await ack(c, 'started')
            await ack(c, 'completed')
            await asyncio.wait_for(c._waiter_review_task, 3)
            assert c.judge_pending[0]['current'] == rows[1:]
            assert not c.slow_work.waiter_reviews and list(c.waiter_rechecks) == [rows[1].input_id]
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['linked', 'other_speaker', 'unlinked', 'older', 'old_version', 'ack', 'partial'])
def test_review_includes_only_actual_quick_answers_to_same_work_and_person(process, monkeypatch, case):
    from time import time
    from jshi.voice.delivery import Delivery
    async def run():
        c, work, who = await start(process)
        requests = []
        try:
            def review(*args, **kwargs):
                requests.append(kwargs)
                return {f'K{i}': {'action': 'recheck', 'reason': '另有请求未答', 'receipt_refs': []}
                        for i in (1, 2)}
            monkeypatch.setattr(c.jev, 'review_waiters', review)
            t = time() * 1000
            rows = [replace(r, received_at_ms=t - 2000 + i * 100)
                    for i, r in enumerate(incoming(c, who, ['知道了不？', '知道了吗？']))]
            await link(c, work, rows)
            key = 'ack-quick' if case == 'ack' else 'quick'
            iid = 'unrelated' if case == 'unlinked' else rows[1].input_id
            owner = 'not-lux' if case == 'other_speaker' else who.object_id
            quick = Delivery('quick-id', owner, ('知道了。',), state='completed', completed={0},
                             targets=((owner,),), started_at_ms=t - (3000 if case == 'older' else 1000))
            c.input_records[iid] = {'answered': True}
            c.reply_records[key] = quick
            c.answer_status[key] = 'playing' if case == 'partial' else 'completed'
            c.direct_reply_ids.add(quick.reply_id)
            c.reply_input_ids[key] = [iid]
            c._remember_reply_origin(key, key, {iid: int(case == 'old_version')})
            await ack(c, 'started')
            await ack(c, 'completed')
            await asyncio.wait_for(c._waiter_review_task, 3)
            assert len(requests) == 1 and len(requests[0]['waiters']) == 2
            expected = (['知道了。'] if case == 'linked' else []) + ['好，我不说了。']
            assert [r['text'] for r in requests[0]['delivered']] == expected
            assert [r['实际答复'] for r in c.waiter_recheck_material(c.waiter_rechecks)] == [expected, expected]
        finally:
            await c.close()
    asyncio.run(run())
