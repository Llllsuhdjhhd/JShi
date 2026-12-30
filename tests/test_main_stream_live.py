"""Drive a real voice turn while the model is paused between two JSON chunks."""
import asyncio
from contextlib import asynccontextmanager, closing, suppress
import json
from dataclasses import replace
from threading import Event

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance
from jshi.models import ResponseItem
from jshi.models.routing import ProviderModel
from jshi.skill.base import SkillModelPort
from jshi.skill.cognition import CognitionSkill
from jshi.subject.cancellation import TurnCancelled
from tests.test_model_timeouts import service
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


ACK = '我想一下。'
FIRST = '上午去古镇。'
LAST = '下午去博物馆。'


class StreamingAnswer(ProviderModel):
    def __init__(self, opening):
        super().__init__(service(), 'controlled', 'off', route='cognition')
        self.opening = opening
        self.begin, self.finish = Event(), Event()
        self.entered, self.split = Event(), Event()
        self.truncated = False

    def _open(self, payload):
        assert json.loads(payload.data)['stream']
        return closing(self._lines())

    def _lines(self):
        def delta(content):
            data = {'choices': [{'delta': {'content': content}}]}
            return ('data: ' + json.dumps(data) + '\n').encode()

        self.entered.set()
        assert self.begin.wait(5)
        yield delta('{"mode":"respond","reply":"' + self.opening + LAST[:1])
        self.split.set()
        assert self.finish.wait(5)
        if not self.truncated:
            yield delta(LAST[1:] + '","action":"","reason":"回答行程"}')
            yield b'data: [DONE]\n'


@asynccontextmanager
async def stream_turn(process, *, ack=None):
    opening = {'playing': ACK + FIRST, 'completed': ACK, None: FIRST}[ack]
    model = StreamingAnswer(opening)
    process.style_packs.set('stone', 'smith')
    process.zone_store.boot('stone', value='我是匠石。', scene=['在商量明天的安排。'])
    process.cognition = SkillModelPort(CognitionSkill(model))
    messages = []
    first_audio = asyncio.Event()

    async def send(payload):
        messages.append(payload)
        if payload['type'] == 'audio':
            first_audio.set()

    c = VoiceConversation(process, 'stone', FakeCloud(), send)
    envelope = question('明天怎么安排？', 'input')
    line = SceneUtterance(envelope.text, envelope.speaker, 0, 800, input_id=envelope.input_id)
    envelope = replace(envelope, session_id=c.session_id, source='microphone',
                       current_utterances=(line,), utterances=(line,),
                       jev_calls=({**envelope.jev_calls[0], 'mode': 'combined',
                                   'waiting_reply': ACK if ack else ''},))
    task = asyncio.create_task(c._respond(envelope, c.epoch))
    try:
        assert await asyncio.to_thread(model.entered.wait, 3)
        yield c, task, model, messages, first_audio
    finally:
        model.begin.set()
        model.finish.set()
        await asyncio.gather(task, return_exceptions=True)
        await c.close()


@pytest.mark.parametrize('ack', ['playing', 'completed'])
def test_waiting_ack_and_streamed_answer_each_play_once(process, monkeypatch, ack):
    monkeypatch.setenv('JSHI_JEV_WAIT_ACK_ENABLED', 'true')

    async def run():
        async with stream_turn(process, ack=ack) as (c, task, model, events, first_audio):
            await asyncio.wait_for(first_audio.wait(), 3)
            await asyncio.wait_for(c.tts_task, 3)
            waiting = c.delivery.current
            assert waiting.texts == (ACK,)
            receipt = dict(reply_id=waiting.reply_id, segment=0)
            await c.acknowledge(dict(receipt, phase='started'))
            if ack == 'completed':
                await c.acknowledge(dict(receipt, phase='completed'))

            model.begin.set()
            assert await asyncio.to_thread(model.split.wait, 3)
            await asyncio.sleep(0)
            # For a completed ack the first available sentence is an exact
            # duplicate. The next sentence still belongs to this same turn.
            assert [e['text'] for e in events if e['type'] == 'audio'] == [ACK]
            model.finish.set()
            await asyncio.wait_for(task, 3)
            await asyncio.sleep(0)
            if ack == 'playing':
                assert c.delivery.current is waiting
                assert not any(e['type'] == 'stop' for e in events)
                await c.acknowledge(dict(receipt, phase='completed'))
            await asyncio.wait_for(c.tts_task, 3)
            answer = c.delivery.current
            assert answer.reply_id != waiting.reply_id
            expected = (FIRST, LAST) if ack == 'playing' else (LAST,)
            assert answer.texts == expected and answer.generated
            assert [e['text'] for e in events if e['type'] == 'audio'] == [ACK, *expected]
            assert [e['reply_kind'] for e in events if e['type'] == 'reply'] == ['waiting_ack', 'answer']
            for i in range(len(expected)):
                for phase in ('started', 'completed'):
                    await c.acknowledge(dict(reply_id=answer.reply_id, segment=i, phase=phase))
            assert answer.snapshot()['played_text'] == ''.join(expected)
            assert not c.pending_plans

    asyncio.run(run())


@pytest.mark.parametrize('vocative', ['', '陆兴，'])
def test_name_review_keeps_safe_sentence_and_releases_only_corrected_question(process, vocative):
    from tests.test_name_spelling import ambiguity
    ambiguity(process)

    async def run():
        async with stream_turn(process) as (c, task, model, events, first_audio):
            model.opening = vocative + FIRST + '你的名字是陆信还是陆兴？'
            model.begin.set()
            assert await asyncio.to_thread(model.split.wait, 3)
            if not vocative:
                await asyncio.wait_for(first_audio.wait(), 3)
            assert [e['text'] for e in events if e['type'] == 'audio'] == ([] if vocative else [FIRST])
            model.finish.set()
            await asyncio.wait_for(task, 3)
            await asyncio.sleep(0)
            await asyncio.wait_for(c.tts_task, 3)
            expected = [FIRST, '你名字的最后一个字，能用它组个词吗？', LAST]
            assert [e['text'] for e in events if e['type'] == 'audio'] == expected
            assert len([e for e in events if e['type'] == 'reply']) == 1
            assert ''.join(e['text'] for e in events if e['type'] in ('reply', 'reply_append')) == ''.join(expected)

    asyncio.run(run())


def test_ack_completion_releases_stream_without_waiting_for_last_sentence(process, monkeypatch):
    monkeypatch.setenv('JSHI_JEV_WAIT_ACK_ENABLED', 'true')

    async def run():
        async with stream_turn(process, ack='playing') as (c, task, model, events, audio):
            await asyncio.wait_for(audio.wait(), 3)
            await asyncio.wait_for(c.tts_task, 3)
            receipt = dict(reply_id=c.delivery.current.reply_id, segment=0)
            await c.acknowledge(dict(receipt, phase='started'))
            audio.clear()
            model.opening = FIRST
            model.begin.set()
            assert await asyncio.to_thread(model.split.wait, 3)
            assert not audio.is_set()
            await c.acknowledge(dict(receipt, phase='completed'))
            await asyncio.wait_for(audio.wait(), 3)
            assert not task.done() and [e['text'] for e in events if e['type'] == 'audio'] == [ACK, FIRST]
            model.finish.set()
            await asyncio.wait_for(task, 3)
            await asyncio.wait_for(c.tts_task, 3)
            assert [e['text'] for e in events if e['type'] == 'audio'] == [ACK, FIRST, LAST]
            timing = next(metrics for _, metrics in c.voice_timings.values() if 'main_first_sentence_ms' in metrics)
            assert timing['main_first_sentence_ms'] <= timing['model_to_reply_ms']
            assert timing['combined_event_search'] == 'no_handoff'
    asyncio.run(run())


@pytest.mark.parametrize('decision', ['end', 'revise', 'stop'])
def test_interrupted_stream_cannot_resume_after_stop_or_replacement(process, decision):
    async def run():
        async with stream_turn(process) as (c, task, model, events, first_audio):
            model.begin.set()
            await asyncio.wait_for(first_audio.wait(), 3)
            original = c.delivery.current
            assert original.texts == (FIRST,) and not original.generated and not task.done()
            receipt = dict(reply_id=original.reply_id, segment=0)
            await c.acknowledge(dict(receipt, phase='started'))
            if decision == 'stop':
                await c.apply_reviewed_playback(original.reply_id, 'stop')
            else:
                c.slow_work.begin_review(['new'])
                await c.settle_slow_work(['new'], {'W1': decision})
            assert original.state == 'stopped'
            if decision != 'stop':
                await c._start_plan((ResponseItem('verbal', '好的。'),), 'lux-id', c.epoch, 'jev-new')
                await asyncio.wait_for(c.tts_task, 3)
            current = c.delivery.current
            model.finish.set()
            with suppress(TurnCancelled):
                await asyncio.wait_for(task, 3)
            await c.acknowledge(dict(receipt, phase='completed'))
            await c.flush_slow_work()
            assert c.delivery.current is current and not c.pending_plans
            assert original.snapshot()['played_text'] == ''
            expected = [FIRST] if decision == 'stop' else [FIRST, '好的。']
            assert [e['text'] for e in events if e['type'] == 'reply'] == expected
            assert [e['text'] for e in events if e['type'] == 'audio'] == expected
            assert [e['reply_id'] for e in events if e['type'] == 'stop'] == [original.reply_id]
            assert not any(e['type'] == 'reply_append' for e in events)

    asyncio.run(run())


def test_sse_cut_off_after_first_audio_releases_player_without_a_partial_tail(process):
    async def run():
        async with stream_turn(process) as (c, task, model, events, first_audio):
            model.truncated = True
            model.begin.set()
            await asyncio.wait_for(first_audio.wait(), 3)
            delivery = c.delivery.current
            await c.acknowledge(dict(reply_id=delivery.reply_id, segment=0, phase='started'))
            playback = c.tts_task
            model.finish.set()
            with pytest.raises(RuntimeError, match='未收到完成标记'):
                await asyncio.wait_for(task, 3)
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(playback, 3)
            assert delivery.state == 'stopped'
            assert [e['reply_id'] for e in events if e['type'] == 'stop'] == [delivery.reply_id]
            await c.acknowledge(dict(reply_id=delivery.reply_id, segment=0, phase='completed'))
            assert delivery.snapshot()['played_text'] == ''
            assert not any(e['type'] == 'reply_append' for e in events)
            assert [e['text'] for e in events if e['type'] == 'audio'] == [FIRST]
            await c._start_plan((ResponseItem('verbal', '请继续。'),), 'lux-id', c.epoch, 'jev-new')
            await asyncio.wait_for(c.tts_task, 3)
            assert [e['text'] for e in events if e['type'] == 'audio'] == [FIRST, '请继续。']
            assert not c.pending_plans

    asyncio.run(run())
