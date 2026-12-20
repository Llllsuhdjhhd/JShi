"""Offline fault injection at the boundaries between voice workers."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.audio_buffer import SessionAudio
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from jshi.voice.utterance_organizer import UtteranceOrganizer
from tests.test_voice import FakeCloud, process


@asynccontextmanager
async def conversation(process, send, **kwargs):
    voice = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(mode='split', fallback_models=[]), **kwargs)
    try:
        async with asyncio.timeout(6):
            yield voice
    finally:
        await voice.close()
        process.repository.flush_history()


async def drain(voice):
    await voice.queue.join()
    await voice.turn_queue.join()
    if voice.tts_task:
        await asyncio.gather(voice.tts_task, return_exceptions=True)


@pytest.mark.parametrize('pause', ['collect', 'prepare', 'jev'])
def test_explicit_stop_retires_inflight_input_but_accepts_next_speech(process, pause, monkeypatch):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()
        events = []

        async def wait():
            entered.set()
            await resume.wait()

        async def send(message):
            events.append(message)
            if (pause == 'collect' and message.get('stage') == pause
                    or pause == 'jev' and message['type'] == pause):
                await wait()

        async with conversation(process, send) as voice:
            if pause == 'prepare':
                async def prepare(batch):
                    await wait()
                    return batch
                monkeypatch.setattr(voice, '_prepare_speaker_audio', prepare)
            try:
                await voice.accept(Transcript('旧问题', 'a', 0, 1000, True, input_id='old'))
                await entered.wait()
                await voice.stop()
            finally:
                resume.set()
            await drain(voice)
            assert not process.cognition.requests
            assert not any(m['type'] in {'reply', 'audio'} for m in events)
            assert any(row['id'] == 'old' for row in voice.dialogue.state['inputs'])
            # A late ASR correction belongs to the stopped input, too.
            await voice.accept(Transcript('旧问题修订', 'a', 0, 1000, True, replaces_input_ids=('old',)))
            assert not voice.judge_pending
            await voice.accept(Transcript('新问题', 'a', 2000, 3000, True, input_id='new'))
            await drain(voice)
            assert len(process.cognition.requests) == 1
            assert any(m['type'] == 'audio' for m in events)

    asyncio.run(run())


def test_stop_distinguishes_delayed_asr_and_new_speech_during_delivery(process):
    async def run():
        stopping, release = asyncio.Event(), asyncio.Event()

        async def send(message):
            if message['type'] == 'stop':
                stopping.set()
                await release.wait()

        async with conversation(process, send) as voice:
            received = monotonic()
            stop = asyncio.create_task(voice.stop())
            try:
                await stopping.wait()
                await voice.accept(Transcript('旧问题', 'a', 0, 1000, True, input_id='old'),
                                   asr_received_mono=received)
                await voice.accept(Transcript('新问题', 'a', 2000, 3000, True, input_id='new'),
                                   asr_received_mono=monotonic())
            finally:
                release.set()
                await stop
            await drain(voice)
            assert len(process.cognition.requests) == 1
            assert '新问题' in process.cognition.requests[0].input_text
            assert '旧问题' not in process.cognition.requests[0].input_text
            assert any(row['id'] == 'old' for row in voice.dialogue.state['inputs'])

    asyncio.run(run())


def test_stop_during_archive_does_not_requeue_the_rest_of_the_batch(process):
    async def run():
        entered, resume = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def save(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(3)

        async def send(message):
            pass

        audio = SessionAudio(archive=SimpleNamespace(save_input=save, update=lambda *a, **kw: None))
        async with conversation(process, send, sample_source=audio) as voice:
            task = asyncio.create_task(voice.accept_batch([
                Transcript('甲', 'a', 0, 100, True, input_id='one'),
                Transcript('乙', 'b', 100, 200, True, input_id='two')]))
            try:
                await entered.wait()
                await voice.stop()
            finally:
                resume.set()
                await task
            await drain(voice)
            assert not process.cognition.requests
            assert {row['id'] for row in voice.dialogue.state['inputs']} == {'one', 'two'}

    asyncio.run(run())


@pytest.mark.parametrize('fault', ['lookup', 'group', 'flush'])
def test_judge_survives_transient_failure_and_settles_all_queue_items(process, monkeypatch, fault):
    async def run():
        async def send(message):
            pass

        def fail(*args):
            raise sqlite3.OperationalError('temporary database error')

        async def fail_flush():
            fail()

        async with conversation(process, send) as voice:
            with monkeypatch.context() as patch:
                if fault == 'lookup':
                    patch.setattr(process.profiles, 'all_terms', fail)
                elif fault == 'group':
                    patch.setattr(voice, '_take_judge_group', fail)
                else:
                    patch.setattr(voice, 'flush_slow_work', fail_flush)
                await voice.accept(Transcript('第一句', 'a', 0, 1000, True))
                await drain(voice)
            await voice.stop()
            await voice.accept(Transcript('恢复后的第二句', 'a', 1000, 2000, True))
            await drain(voice)
            assert not voice.judge_worker.done()
            assert voice.judging == 0 and not voice.judge_pending and voice.input_idle.is_set()
            assert any('第二句' in r.input_text for r in process.cognition.requests)

    asyncio.run(run())


def test_scene_write_error_still_releases_all_workers_and_executors(process):
    async def run():
        async def send(message):
            pass

        async with conversation(process, send) as voice:
            voice.delivery.begin('待播。', 'lux-id')
            blocked = voice.jev_scene_store.path.with_suffix('.tmp')
            blocked.mkdir(parents=True)
            try:
                with pytest.raises(OSError):
                    await voice.close()
            finally:
                blocked.rmdir()
            assert voice.closed
            assert all(task.done() for task in (voice.worker, voice.judge_worker, voice.turn_worker,
                       voice.autonomous_worker, voice.person_review_worker, voice.write_worker))
            for executor in (voice.turn_executor, voice.write_executor, voice.jev_executor,
                             voice.candidate_executor, voice.sample_executor, voice.person_review_executor):
                with pytest.raises(RuntimeError):
                    executor.submit(lambda: None)
            await voice.close()
            await voice.accept(Transcript('已断开', 'a', 0, 1000, True))
            assert voice.queue.empty()

    asyncio.run(run())


def test_future_audio_never_reads_disk_and_evicted_audio_does_not_hold_microphone_lock(process):
    async def run():
        loop = asyncio.get_running_loop()
        entered, resume = asyncio.Event(), Event()
        calls = []

        def segment(capture, start, end):
            calls.append((start, end))
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(3)
            return bytes((end-start)*32)

        async def send(message):
            pass

        archive = SimpleNamespace(segment=segment, enqueue=lambda *a: None,
                                  save_input=lambda *a, **kw: None, update=lambda *a, **kw: None)
        audio = SessionAudio(seconds=1, archive=archive)
        audio.append(bytes(32000))
        assert audio.segment(0, 1100) is None and not calls
        audio.append(bytes(32000))
        async with conversation(process, send, sample_source=audio) as voice:
            reading = asyncio.create_task(voice.accept(Transcript('旧片段', 'a', 0, 1000, True)))
            try:
                await entered.wait()
                await voice.stop()
                audio.append(bytes(3200))
                assert not reading.done() and audio.segment(2000, 2100) == bytes(3200)
            finally:
                resume.set()
                await reading
            assert not process.cognition.requests
            await voice.accept(Transcript('回放', 'a', 0, 1000, True))
            await drain(voice)
            assert calls == [(0, 1000), (0, 1000)]  # one read per accept, none in preparation

    asyncio.run(run())


def test_continuous_input_sends_each_fragment_once_and_keeps_revision_ids():
    async def run():
        records = {}
        changes = []

        async def accept(row, **kwargs):
            records[row.input_id] = {'transcript': row}
            if len(records) > 128:
                records.pop(next(iter(records)))

        async def emit(kind, *, updates):
            assert kind == 'utterance_updates'
            changes.extend(updates)

        organizer = UtteranceOrganizer()
        host = SimpleNamespace(utterance_organizer=organizer, input_records=records, input_generation=0,
                               accepting_batch=asyncio.Lock(), queue=asyncio.Queue(), record=lambda *a: None,
                               emit=emit, accept=accept)
        for n in range(1000):
            await VoiceConversation.accept_batch(host, [
                Transcript(str(n), 'a', n*2000, n*2000+1300, True, voiceprint_id='a', input_id=str(n))])
        assert [p['input_id'] for u in changes for p in u['parts']] == [str(n) for n in range(1000)]
        assert len(organizer.sources) == len(organizer.records['U1'].parts) == organizer.max_parts
        assert organizer.material()[0]['text'] == ' / '.join(map(str, range(1000)))[-800:]
        await VoiceConversation.accept_batch(host, [
            Transcript('修订', 'a', 1800000, 1801400, True, voiceprint_id='a', input_id='900',
                       replaces=((1800000, 1801300),))])
        latest = changes[-1]
        assert latest['delta'] and latest['removed'] == [(1800000, 1801300)]
        assert [r['input_id'] for r in latest['parts']] == ['900']
        assert (1800000, 1801300) not in organizer.sources

    asyncio.run(run())
