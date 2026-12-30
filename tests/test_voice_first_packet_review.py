"""A new utterance can arrive after publishing the plan but before TTS returns."""
import asyncio
from time import monotonic

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


class ControlledCloud(FakeCloud):
    def __init__(self):
        self.entered = asyncio.Event()
        self.ready = asyncio.Event()
        self.returned = asyncio.Event()
        self.calls = []

    async def synthesize(self, text):
        self.calls.append(text)
        self.entered.set()
        await self.ready.wait()
        self.returned.set()
        yield b"\0\0" * 10


@pytest.mark.parametrize('decision', ['revise', 'end', 'keep'])
def test_followup_while_synthesizing_waits_for_original_review_owner(process, decision):
    async def run():
        cloud, messages = ControlledCloud(), []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', cloud, send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('你想再了解一下这个房间吗？', 'original'))
            c.reply_input_ids[key] = ['original']
            c.voice_timings[key] = (monotonic(), {})
            words = '想啊，你说这是哪个房间？'
            await c._start_plan((ResponseItem('verbal', words),), work.owner, c.epoch, key)
            delivery, tts = c.delivery.current, c.tts_task
            await asyncio.wait_for(cloud.entered.wait(), 1)
            c.slow_work.begin_review(['followup'])
            cloud.ready.set()
            await asyncio.wait_for(cloud.returned.wait(), 1)
            assert not any(m['type'] == 'audio' for m in messages)
            assert 'first_audio_ms' not in c.voice_timings[key][1]
            await c.settle_slow_work(['followup'], {work.ref: decision}, defer_flush=True)
            await asyncio.create_task(c.flush_slow_work())
            assert not any(m['type'] == 'audio' for m in messages)
            await c.flush_slow_work()
            await asyncio.wait_for(tts, 1)
            assert cloud.calls == [words]
            assert not delivery.completed and not delivery.started_at_ms
            if decision == 'keep':
                assert [m['text'] for m in messages if m['type'] == 'audio'] == [words]
                assert 'first_audio_ms' in c.voice_timings[key][1]
            else:
                assert delivery.state == 'stopped'
                assert not any(m['type'] == 'audio' for m in messages)
                assert [m['reply_id'] for m in messages if m['type'] == 'stop'] == [delivery.reply_id]
                await c._start_plan((ResponseItem('verbal', '我先对照昨天的记录。'),),
                                    work.owner, c.epoch, 'new-reply')
                await asyncio.wait_for(c.tts_task, 1)
                assert [m['text'] for m in messages if m['type'] == 'audio'] == ['我先对照昨天的记录。']
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['redirect', 'unchanged', 'own_input'])
def test_fast_reply_waits_only_for_newer_input_before_first_audio(process, outcome):
    async def run():
        cloud, messages = ControlledCloud(), []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', cloud, send)
        try:
            key = 'fast-reply'
            c.last_input_at = monotonic()
            c.voice_timings[key] = (monotonic(), {'route': 'self_reply'})
            c.reply_input_ids[key] = ['first']
            c.input_idle.clear()
            await c._start_plan((ResponseItem('verbal', '我记得。'),), 'lux-id', c.epoch, key)
            delivery, tts = c.delivery.current, c.tts_task
            await asyncio.wait_for(cloud.entered.wait(), 1)
            if outcome != 'own_input':
                c.last_input_at = monotonic()
            cloud.ready.set()
            await asyncio.wait_for(cloud.returned.wait(), 1)
            if outcome != 'own_input':
                assert not any(m['type'] == 'audio' for m in messages)
                if outcome == 'redirect':
                    await c.stop('semantic_redirect')
                c.input_idle.set()
            await asyncio.wait_for(tts, 1)
            assert [m['reply_id'] for m in messages if m['type'] == 'audio'] == (
                [] if outcome == 'redirect' else [delivery.reply_id])
        finally:
            c.input_idle.set()
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('reviewed', ['new', 'unrelated', None])
def test_later_fast_answer_preserves_only_independent_work_it_kept(process, reviewed):
    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('昨天去的是哪里？', 'earlier'))
            c.reply_input_ids[key] = ['earlier']
            c.voice_timings[key] = (monotonic(), {})
            if reviewed:
                c.slow_work.begin_review([reviewed])
                await c.settle_slow_work([reviewed], {work.ref: 'keep'})
            c.reply_input_ids['fast'] = ['new']
            c.voice_timings['fast'] = (monotonic(), {'route': 'self_reply'})
            await c._start_plan((ResponseItem('verbal', '能听见。'),), work.owner, c.epoch, 'fast')
            await c._start_plan((ResponseItem('verbal', '昨天去了古镇。'),), work.owner, c.epoch, key)
            await c.tts_task
            delivery = c.delivery.current
            await c.acknowledge({'reply_id': delivery.reply_id, 'segment': 0, 'phase': 'completed'})
            await c.tts_task
            assert [m['text'] for m in messages if m['type'] == 'audio'] == (
                ['能听见。', '昨天去了古镇。'] if reviewed == 'new' else ['能听见。'])
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('phase', ['answer', 'packet', 'speech', 'presence', 'urgent', 'watch', 'mixed'])
def test_only_uncommitted_ordinary_contact_yields_to_speech(process, phase):
    from types import SimpleNamespace

    async def run():
        cloud, messages = ControlledCloud(), []
        entered, release = asyncio.Event(), asyncio.Event()
        applied = []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', cloud, send)

        async def review(envelope, epoch, cards, settle, during_work, **kwargs):
            assert during_work and work.ref in cards
            entered.set()
            await release.wait()
            # Stale callbacks cannot revoke the human answer after yielding.
            applied.append(await settle({work.ref: 'end'}))
            return True, None, envelope

        c._review_new_scene = review
        key = (c.epoch, 1)
        work = c.slow_work.open(key, question('我在哪？', 'original'))
        c.reply_input_ids[key] = ['original']
        words = (ResponseItem('verbal', '你在卧室里。'),)
        job = None
        try:
            if phase == 'packet':
                await c._start_plan(words, work.owner, c.epoch, key)
                await asyncio.wait_for(cloud.entered.wait(), 1)
            kinds = ['perception', 'watch'] if phase == 'mixed' else ['watch'] if phase == 'watch' else []
            c.wakeups.offer('visual_contact', 'contact', '有人面向镜头。', snapshot='snap', ttl=30,
                urgent=phase == 'urgent', presence_change=phase == 'presence',
                opportunities=tuple(SimpleNamespace(source_kind=kind) for kind in kinds))
            job = asyncio.create_task(c._review_contact_during_work(c.wakeups.claim(only_contact=True)))
            await asyncio.wait_for(entered.wait(), 1)
            assert len(work.pending) == 1
            if phase == 'speech':
                c._yield_autonomous_review('asr_final')
                c.slow_work.begin_review(['followup'])
                assert set(work.pending) == {'followup'}
            if phase != 'packet':
                await c._start_plan(words, work.owner, c.epoch, key)
            if phase in ('presence', 'urgent', 'watch', 'mixed'):
                assert work.pending and c.delivery.current is None
                release.set()
                await job
                assert applied == [True] and work.closed
                return
            if phase == 'speech':
                assert c.delivery.current is None
                await c.settle_slow_work(['followup'], {work.ref: 'keep'})
            cloud.ready.set()
            assert c.tts_task is not None
            await asyncio.wait_for(c.tts_task, 1)
            assert [m['text'] for m in messages if m['type'] == 'audio'] == [words[0].text]
            release.set()
            await job
            assert applied == [False]
            assert not work.closed and not work.pending
            assert 'visual_contact' not in c.wakeups.pending
        finally:
            release.set()
            if job:
                await job
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('text', ['我想问，怎么走。', '我想问怎么回去？'])
@pytest.mark.parametrize('pending', [('first',), ('tail',), ('first', 'tail')])
def test_combined_asr_keeps_one_live_review_and_rejects_previous_ticket(process, text, pending):
    from jshi.voice.contracts import Transcript
    from tests.test_voice_response_repair import speech

    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('我在哪？', 'original'))
            await c._start_plan((ResponseItem('verbal', '你在卧室。'),), work.owner, c.epoch, key)
            for u in (speech('first', '我想问', start=0), speech('tail', '怎么走', start=1100)):
                c.input_records[u.input_id] = {'transcript': Transcript(u.text, 'a', u.start_ms, u.end_ms, True)}
                c.scene.append(u)
            ids = ('first', 'tail')
            c.slow_work.begin_review(pending)
            previous = c.slow_work.ticket(ids)
            await c._revise_transcript(Transcript(text, 'a', 0, 2100, True, replaces_input_ids=ids))
            assert set(work.pending) == {'first'}
            assert not await c.settle_slow_work(ids, {work.ref: 'keep'}, ticket=previous)
            assert not any(m['type'] == 'audio' for m in messages)
            await c.settle_slow_work(['first'], {work.ref: 'keep'}, ticket=c.slow_work.ticket(['first']))
            await asyncio.wait_for(c.tts_task, 1)
            assert not work.pending
            assert [m['text'] for m in messages if m['type'] == 'audio'] == ['你在卧室。']
        finally:
            await c.close()
    asyncio.run(run())
