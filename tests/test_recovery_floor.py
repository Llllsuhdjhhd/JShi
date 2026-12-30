"""Replay closed speech at the end of a rolling acoustic window."""
import asyncio
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.voice.audio_buffer import SessionAudio
from jshi.voice.audio_timeline import AudioTimeline
from jshi.voice.contracts import SpeechSegment, Transcript, TimedWord
from jshi.voice.playback_echo import PlaybackEcho
from jshi.voice.transcription_recovery import RecoveryIntake
from tests.test_voice import FakeCloud, process


def span(start, end, track='acoustic-58'):
    return SpeechSegment([], track, start, end, speaker_cluster_id=track)


# Session-relative acoustic boundaries at 21:30:30.729 and 21:30:31.683.
OPEN = span(306354, 307315)
TAIL = span(306358, 308062)


def samples():
    return SimpleNamespace(segment=lambda a, b: bytes((b - a) * 32))


async def offer_tail(intake):
    await intake.offer((OPEN,), 299320, 307320)
    return await intake.offer((TAIL,), 300320, 308320)


def test_new_audio_confirms_quiet_boundary_before_next_regular_window():
    async def run():
        audio, calls = SessionAudio(), []
        first, second, requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
        def analyze(pcm, start):
            end = start + len(pcm) // 16
            calls.append(end)
            return (replace(OPEN if end == 307320 else TAIL, samples=pcm),)
        def report(kind, row):
            if kind == 'audio_timeline_window':
                (first if row['revision'] == 1 else second).set()
        async def recognize(pcm, offset):
            requested.set()
            return ()
        intake = RecoveryIntake(audio, recognize, None, report)
        timeline = AudioTimeline(audio, SimpleNamespace(analyze=analyze), report, on_window=intake.offer)
        try:
            audio.offset = 299320 * 32
            audio.append(bytes(8000 * 32))
            timeline.feed()
            await asyncio.wait_for(first.wait(), 2)
            audio.append(bytes(1000 * 32))
            timeline.feed()
            await asyncio.wait_for(second.wait(), 2)
            assert timeline.recheck_at_ms == 308382 and not requested.is_set()
            audio.append(bytes(60 * 32))
            timeline.feed()
            await asyncio.sleep(0)
            assert len(calls) == 2
            audio.append(bytes(20 * 32))
            timeline.feed()
            await asyncio.wait_for(requested.wait(), 2)
            assert calls == [307320, 308320, 308400]
            assert timeline.recheck_at_ms is None
        finally:
            await timeline.close()
            await intake.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['overlap', 'different', 'short', 'covered', 'unsettled',
                                  'open', 'neighbour', 'echo', 'quota'])
def test_uncertain_sound_does_not_block_speech_or_promote_partial_words(case):
    async def run():
        echo = object.__new__(PlaybackEcho)
        echo.render_evidence = [(t, True, True, False) for t in range(306340, 308080, 20)]
        async def empty_recognition(*args):
            return ()
        intake = RecoveryIntake(samples(), empty_recognition, None, lambda *a: None,
                                render_dominates=echo.render_dominates if case == 'echo' else None)
        try:
            tail = {'overlap': replace(TAIL, overlap=True),
                    'short': span(307632, 308062),
                    'open': span(306358, 308312),
                    'different': span(306358, 308062, 'other')}.get(case, TAIL)
            if case == 'covered':
                intake.covered.append((306358, 308062))
            if case == 'unsettled':
                intake.note_interim(Transcript('半句', 'p', 306358, 308062, False,
                    words=(TimedWord('半句', 306358, 308062),)))
            if case == 'quota':
                intake.max_recognitions_per_minute = 0
            group = (span(306180, 306355), tail) if case == 'neighbour' else (tail,)
            await intake.offer((OPEN,), 299320, 307320)
            target = await intake.offer(group, 300320, 308320)
            if case != 'quota':
                assert target is None
            if case not in {'open', 'unsettled'}:
                await intake.offer(group, 300400, 308400)
            await asyncio.sleep(0)
            assert not intake.pending_after(297924)
            assert not intake.events
        finally:
            await intake.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['retry', 'disappeared', 'main_wins', 'cancel', 'no_words'])
def test_recovery_hold_is_bounded_to_a_newer_confirmed_segment(process, monkeypatch, case):
    async def run():
        from jshi.voice import transcription_recovery
        now = [1.]
        monkeypatch.setattr(transcription_recovery, 'monotonic', lambda: now[0])
        attempts, messages, accepted = [], [], []
        start, finish, empty = asyncio.Event(), asyncio.Event(), asyncio.Event()
        def report(kind, payload):
            if kind == 'recovery_work_timing' and payload['stage'] == 'delivered':
                empty.set()
        async def recognize(pcm, start_ms):
            attempts.append(start_ms)
            start.set()
            await finish.wait()
            if len(attempts) == 1 or case == 'no_words':
                now[0] += .670
                return ()
            return (Transcript('后来补充的话。', 'p', 306362, 308050, True),)
        async def deliver(rows, **kwargs):
            accepted.extend(rows)
            c.last_input_at = monotonic()
            c.input_idle.clear()
        async def send(packet):
            messages.append(packet)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        intake = c.recovery_intake = RecoveryIntake(samples(), recognize, deliver, report)
        try:
            assert await offer_tail(intake) == 308382
            await intake.offer((TAIL,), 300400, 308400)
            await asyncio.wait_for(start.wait(), 1)
            guard = intake.pending_after(297924)
            assert guard and not intake.pending_after(308050)
            key = 'rejudged'
            c.input_records['original'] = {'transcript': Transcript('先前的话', 'a', 295782, 297924, True)}
            c.reply_input_ids[key] = ['original']
            c.voice_timings[key] = (monotonic(), {'route': 'self_reply'})
            await c._start_plan((ResponseItem('verbal', '旧答。'),), 'lux-id', c.epoch, key)
            await asyncio.sleep(0)
            assert not any(m['type'] == 'audio' for m in messages)
            if case == 'cancel':
                await c.stop('semantic_redirect')
                await intake.close()
                assert guard.resolved.is_set()
                assert not any(m['type'] == 'audio' for m in messages)
                return
            if case == 'main_wins':
                final = Transcript('主路已收到。', 'p', 306358, 308062, True)
                await intake.publish((final,), source=final)
            else:
                finish.set()
                await asyncio.wait_for(empty.wait(), 1)
                now[0] = 2.
                assert not guard.resolved.is_set()
                if case == 'disappeared':
                    await intake.offer((), 301400, 309400)
                else:
                    await intake.offer((span(306362, 308050),), 301400, 309400)
            await asyncio.wait_for(guard.resolved.wait(), 1)
            if case in {'retry', 'main_wins'}:
                assert len(accepted) == 1 and not c.input_idle.is_set()
                assert not any(m['type'] == 'audio' for m in messages)
                await c.stop('semantic_redirect')
                c.input_idle.set()
            await asyncio.wait_for(c.tts_task, 1)
            assert len(attempts) == (2 if case in {'retry', 'no_words'} else 1)
            assert [m['text'] for m in messages if m['type'] == 'audio'] == (
                ['旧答。'] if case in {'disappeared', 'no_words'} else [])
        finally:
            finish.set()
            c.input_idle.set()
            await intake.close()
            await c.close()
    asyncio.run(run())
