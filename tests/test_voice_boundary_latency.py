"""Replay the timing geometry of the 18:49 greeting without a microphone or cloud."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from threading import Event

import pytest

from jshi.voice.audio_buffer import SessionAudio
from jshi.voice.contracts import SpeechSegment, TimedWord, Transcript
from jshi.voice.latency import provider_final_timing
from jshi.voice.online_turn import OnlineTurnGate
from jshi.voice.transcription_recovery import RecoveryIntake


def speaker_segment():
    return SpeechSegment([], 'local', 23767, 24897, speaker_cluster_id='acoustic-3')


def observed_window(*parts):
    return SimpleNamespace(end_ms=25220, last_bounds=(17020, 25020),
                           segments=parts or (speaker_segment(),), step_ms=1000)


def test_closed_vad_can_start_one_recovery_before_the_next_rolling_window():
    async def run():
        audio = SessionAudio()
        audio.append(bytes(25220 * 32))
        timeline = observed_window()
        reports, calls, received = [], [], []
        done = asyncio.Event()
        async def recognize(pcm, offset):
            calls.append((offset, len(pcm)//32))
            return (Transcript('跟你打个招呼。', 'cloud', 23767, 24897, True),)
        async def deliver(rows, **kwargs):
            received.extend(rows)
            done.set()
        detector = SimpleNamespace(feed=lambda _: [(range(1102 * 16), 23814)],
                                   total=25220 * 16, speech_active=lambda:False)
        gate = OnlineTurnGate(audio, None, detector, deliver)
        intake = RecoveryIntake(audio, recognize, deliver, lambda *a:reports.append(a))
        try:
            await intake.offer(timeline.segments, *timeline.last_bounds)
            assert not intake.pending  # only 123 ms of silence in the last 1 s tick
            endpoint = gate.feed(b'')
            assert endpoint == (23814, 24916)
            await intake.offer_endpoint(timeline, *endpoint)
            # No next rolling window (26.06 s) or main final (26.72 s) needed.
            await asyncio.wait_for(done.wait(), 1)
            assert calls == [(23767, 1130)]
            assert received[0].speaker_cluster_id == 'acoustic-3'
            assert any(v.get('trigger') == 'local_endpoint' for k,v in reports)
            await intake.offer_endpoint(timeline, *endpoint)
            await intake.offer(timeline.segments, 18060, 26060)
            assert not intake.pending
            # The main result revises this event, never creates a second turn.
            main = Transcript('给你打个招呼。', 'speaker', 23822, 26002, True,
                              words=(TimedWord('给你打个招呼', 24102, 24562),))
            await intake.publish((main,), source=main)
            assert len(received) == 2 and received[-1].text == main.text
            assert received[-1].replaces_input_ids == (received[0].input_id,)
        finally:
            await intake.close()
            await gate.close()
    asyncio.run(run())


def test_local_endpoint_cannot_cut_or_rename_speakers_or_promote_partial_text():
    async def run():
        intake = RecoveryIntake(None, None, None, lambda *args:None)
        s = speaker_segment()
        try:
            for window in (
                observed_window(replace(s, overlap=True)),
                observed_window(replace(s, speaker_cluster_id='')),
                observed_window(s, replace(s, start_ms=24700, speaker_cluster_id='second')),
                observed_window(replace(s, start_ms=23100, end_ms=23802, speaker_cluster_id='second'), s),
                observed_window(replace(s, start_ms=22100)),
                observed_window(replace(s, end_ms=25020)),
                replace_window(end_ms=25120),
                replace_window(last_bounds=(16000, 24020)),
            ):
                await intake.offer_endpoint(window, 23814, 24916)
                assert not intake.pending
            intake.note_interim(Transcript('请再', 'p', 23814, 24916, False,
                                           words=(TimedWord('请再', 23814, 24916),)))
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            assert not intake.pending
            intake.interim.clear()
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            assert intake.pending
            # The main stream now has partial text. Regular reconciliation
            # remains eligible; this earlier wake-up must release its claim.
            intake.note_interim(Transcript('请再', 'p', 23814, 24916, False,
                                           words=(TimedWord('请再', 23814, 24916),)))
            await asyncio.sleep(0)
            assert not intake.pending and not intake.attempted
            intake.interim.clear()
            intake.covered.append((23800, 24330))
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            assert not intake.pending
        finally:
            await intake.close()

    def replace_window(**kwargs):
        return SimpleNamespace(**{**vars(observed_window()), **kwargs})
    asyncio.run(run())


def test_early_recovery_obeys_quota_and_only_accepts_single_source_finals():
    async def run(rows, quota):
        audio = SessionAudio()
        audio.append(bytes(25220 * 32))
        completed = asyncio.Event()
        calls, delivered = [], []
        async def recognize(*args):
            calls.append(1)
            return rows
        async def deliver(parts, **kwargs):
            delivered.extend(parts)
        def report(tag, values):
            if tag == 'recovery_rate_limited' or values.get('stage') == 'ambiguous_endpoint':
                completed.set()
        intake = RecoveryIntake(audio, recognize, deliver, report)
        try:
            intake.max_recognitions_per_minute = quota
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            await asyncio.wait_for(completed.wait(), 1)
            assert len(calls) == min(quota, 1)
            assert not delivered and not intake.attempted and not intake.failed_attempts
            # A weak early cut must not impose a two-second failure cooldown.
            await intake.offer(observed_window().segments, 18060, 26060)
            assert len(intake.pending) == 1
        finally:
            await intake.close()
    row = Transcript('未定', 'p', 23767, 24897, True)
    asyncio.run(run((row,), 0))
    for result in ((replace(row, final=False),), (replace(row, overlap=True),), (row, row)):
        asyncio.run(run(result, 20))


def test_cloud_timing_separates_audio_tail_from_result_wait_by_packet_receipts():
    audio = SessionAudio()
    audio.append(bytes(24562 * 32), received_mono=11.082)
    audio.append(bytes(1440 * 32), received_mono=12.524)
    row = Transcript('给你打个招呼。', 'p', 23822, 26002, True,
                     words=(TimedWord('招呼', 24350, 24562),))
    assert provider_final_timing(audio, row, 13.232) == {
        'last_word_end_ms': 24562, 'trailing_audio_ms': 1440,
        'last_word_received_to_final_ms': 2150, 'segment_end_received_to_final_ms': 708,
    }
    assert not provider_final_timing(audio, replace(row, final=False), 13.232)
    assert provider_final_timing(audio, replace(row, words=()), 13.232) == {
        'segment_end_received_to_final_ms': 708}
    assert provider_final_timing(SessionAudio(), row, 13.232)['last_word_received_to_final_ms'] is None


@pytest.mark.parametrize('phase', ['recognition', 'identity', 'reconciliation'])
def test_extending_main_transcript_wins_while_early_request_is_in_flight(phase):
    async def run():
        audio = SessionAudio()
        audio.append(bytes(26220 * 32))
        loop = asyncio.get_running_loop()
        ready, release_asr, superseded = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release_match = Event()
        delivered = []
        async def recognize(pcm, offset):
            if phase == 'recognition':
                ready.set()
                await release_asr.wait()
            elif phase == 'reconciliation':
                await intake.lock.acquire()
                ready.set()
            return (Transcript('请把', 'cloud', 23767, 24897, True),)
        def identify(segment):
            loop.call_soon_threadsafe(ready.set)
            assert release_match.wait(2)
            return segment
        async def deliver(parts, **kwargs):
            delivered.extend(parts)
        def report(tag, values):
            if values.get('stage') == 'endpoint_superseded':
                superseded.set()
        identity = SimpleNamespace(identify=identify) if phase == 'identity' else None
        intake = RecoveryIntake(audio, recognize, deliver, report, identity=identity)
        try:
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            await asyncio.wait_for(ready.wait(), 1)
            continued = Transcript('请把书合上', 'p', 23814, 25800, False,
                                   words=(TimedWord('请把', 23900, 24562), TimedWord('书合上', 25120, 25750)))
            intake.note_interim(continued)
            release_asr.set()
            release_match.set()
            if phase == 'reconciliation':
                intake.lock.release()
            await asyncio.wait_for(superseded.wait(), 1)
            assert not delivered and not intake.covered and not intake.events
            assert not intake.attempted and not intake.failed_attempts
            main = replace(continued, final=True)
            await intake.publish((main,), source=main)
            assert [r.text for r in delivered] == ['请把书合上']
            assert not delivered[0].replaces_input_ids
        finally:
            release_match.set()
            await intake.close()
    asyncio.run(run())


@pytest.mark.parametrize('change', ['split', 'relabeled', 'overlap', 'continued'])
def test_speaker_window_revision_releases_early_request(change):
    async def run():
        audio = SessionAudio()
        audio.append(bytes(26220 * 32))
        timeline = observed_window()
        superseded, received = asyncio.Event(), []
        async def recognize(pcm, offset):
            s = speaker_segment()
            timeline.segments = {
                'split': (replace(s, end_ms=24300), replace(s, start_ms=24300, speaker_cluster_id='B')),
                'relabeled': (replace(s, speaker_cluster_id='B'),),
                'overlap': (replace(s, overlap=True),),
                'continued': (replace(s, end_ms=25600),),
            }[change]
            return (Transcript('你好', 'cloud', s.start_ms, s.end_ms, True),)
        async def deliver(rows, **kwargs):
            received.extend(rows)
        def report(tag, values):
            if values.get('stage') == 'endpoint_superseded':
                superseded.set()
        intake = RecoveryIntake(audio, recognize, deliver, report)
        try:
            await intake.offer_endpoint(timeline, 23814, 24916)
            await asyncio.wait_for(superseded.wait(), 1)
            assert not received and not intake.failed_attempts and not intake.attempted
        finally:
            await intake.close()
    asyncio.run(run())


def test_shorter_main_preview_does_not_block_independent_complete_final():
    async def run():
        audio = SessionAudio()
        audio.append(bytes(25220 * 32))
        done = asyncio.Event()
        received = []
        async def recognize(pcm, offset):
            intake.note_interim(Transcript('给你', 'p', 23822, 24642, False,
                                          words=(TimedWord('给你', 24102, 24280),)))
            return (Transcript('给你打个招呼。', 'cloud', 23767, 24897, True),)
        async def deliver(rows, **kwargs):
            received.extend(rows)
            done.set()
        intake = RecoveryIntake(audio, recognize, deliver, lambda *args:None)
        try:
            await intake.offer_endpoint(observed_window(), 23814, 24916)
            await asyncio.wait_for(done.wait(), 1)
            assert [r.text for r in received] == ['给你打个招呼。']
        finally:
            await intake.close()
    asyncio.run(run())
