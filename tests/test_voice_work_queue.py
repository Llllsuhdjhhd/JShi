"""Slow-work handoffs at the text/voice session entry, with scripted model decisions."""
import asyncio

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.voice.jev import BatchItem, InterruptDecision
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


async def session_with_running_work(process):
    async def send(message):
        pass
    session = VoiceConversation(process, 'stone', FakeCloud(), send)
    # Keep the serial main worker occupied for the duration of these fast judgments.
    session.turn_worker.cancel()
    await asyncio.gather(session.turn_worker, return_exceptions=True)
    session.slow_work.open((0,1), question('帮我查昨天的安排', 'first'))
    session.turn_sequence = 1
    return session


def judge_entry(session, monkeypatch, script):
    seen = []

    async def run(rows, speaker, overlap, envelope, retry_labels):
        ids = [u.input_id for u in rows]
        cards = session.slow_work.begin_review(ids)
        seen.append(([u.text for u in rows], cards))
        result = script(len(seen), cards)
        record = dict(judged=True, input_ids=ids, reviewed_work={ref:card['版本'] for ref, card in cards.items()},
                      work_ticket=session.slow_work.ticket(ids), work_updates={ref:'keep' for ref in cards},
                      work_target='', utterance_complete='complete', interaction='direct',
                      control='keep', route='background')
        record.update(result)
        return InterruptDecision('respond'), record, tuple(BatchItem(n,'yes') for n in range(1,len(rows)+1))
    monkeypatch.setattr(session, '_judge_once', run)
    return seen


def test_question_waiting_for_main_already_has_a_card_and_owns_subsequent_waiter(process, monkeypatch):
    async def run():
        session = await session_with_running_work(process)
        try:
            def script(number, cards):
                return {'route':'main'} if number == 1 else {'work_links':{'I1':'W2'}}
            seen = judge_entry(session, monkeypatch, script)
            await session.typed('另一件事，查今天的安排', 'lux-id')
            await asyncio.wait_for(session.input_idle.wait(), 3)
            assert session.turn_queue.qsize() == 1
            second = session.slow_work.current['W2']
            assert '排队' in second.phase and '今天' in second.question
            await session.typed('今天那个查得怎样了', 'lux-id')
            await asyncio.wait_for(session.input_idle.wait(), 3)
            assert [set(cards) for _, cards in seen] == [{'W1'}, {'W1','W2'}]
            assert not session.slow_work.current['W1'].waiters
            assert list(second.waiters.values()) == [('lux', '今天那个查得怎样了', 'lux-id')]
            assert session.turn_queue.qsize() == 1 and set(session.slow_work.current) == {'W1','W2'}
        finally:
            await session.close()
    asyncio.run(run())


def test_failed_handoff_retries_once_then_borrows_next_opportunity_with_original_words(process, monkeypatch):
    async def run():
        session = await session_with_running_work(process)
        try:
            def script(number, cards):
                return {'work_error':'漏了事项'} if number <= 2 else {'work_links':{'I1':'W1'}}
            seen = judge_entry(session, monkeypatch, script)
            await session.typed('昨天的安排有结果了吗', 'lux-id')
            await asyncio.wait_for(session.input_idle.wait(), 3)
            work = session.slow_work.current['W1']
            assert len(seen) == 2 and work.disposition == 'hold' and not work.waiters
            assert len(session.unsettled_work_inputs) == 1 and session.turn_queue.empty()
            await session.typed('我先拿杯水', 'lux-id')
            await asyncio.wait_for(session.input_idle.wait(), 3)
            assert [words for words, _ in seen] == [
                ['昨天的安排有结果了吗'], ['昨天的安排有结果了吗'], ['昨天的安排有结果了吗','我先拿杯水']]
            assert not session.unsettled_work_inputs and list(work.waiters.values()) == [
                ('lux','昨天的安排有结果了吗','lux-id')]
            assert session.turn_queue.empty()
        finally:
            await session.close()
    asyncio.run(run())


def test_one_changed_asr_word_does_not_discard_its_unchanged_batch_neighbour(process):
    async def run():
        session = await session_with_running_work(process)
        try:
            work = session.slow_work
            original = ('corrected','independent')
            work.begin_review(original)
            old = work.ticket(original)
            work.begin_review(['corrected'], force=True)
            who = SpeakerEvidence('mic', 'lux-id', 'lux')
            batch = [SceneUtterance(words, who, n, n+1, input_id=iid) for n, (iid, words) in enumerate(
                zip(original, ['周一', '见面地点也查一下']))]
            await session._settle_judgment(batch, InterruptDecision(), {
                'reviewed_work':{'W1':1}, 'work_ticket':old, 'stale_causes':['source']}, (), origin='speech')
            assert list(session.unsettled_work_inputs) == ['independent']
            assert session.unsettled_work_inputs['independent'].text == '见面地点也查一下'
            assert work.ticket(['corrected'])['corrected'] > old['corrected']
        finally:
            await session.close()
    asyncio.run(run())


def test_failed_followup_recheck_keeps_entire_batch_without_also_forwarding_it(process):
    async def run():
        session = await session_with_running_work(process)
        try:
            session.slow_work.finish((0,1))
            who = SpeakerEvidence('mic', 'lux-id', 'lux')
            current = [SceneUtterance(s, who, n, n+1, input_id=str(n)) for n,s in enumerate(
                ('你跟他打招呼了吗？','他还在这里。'))]
            session.waiter_rechecks['0'] = (None, '旧答没回到这个问题')
            proceed, _ = await session._settle_judgment(current, InterruptDecision('respond'),
                {'timed_out':True,'fallback_to_main':True}, (), origin='speech')
            assert not proceed and list(session.unsettled_work_inputs.values()) == current
            assert '0' in session.waiter_rechecks and session.turn_queue.empty()
        finally:
            await session.close()
    asyncio.run(run())
