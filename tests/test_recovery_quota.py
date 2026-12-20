"""Recovery admission with a controlled clock and no recognition service."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from jshi.voice import transcription_recovery
from jshi.voice.contracts import SpeechSegment, TimedWord, Transcript


@asynccontextmanager
async def session(monkeypatch, *, full=True):
    state = SimpleNamespace(now=159.0, calls=[], delivered=[], reports=[], reads=[])
    monkeypatch.setattr(transcription_recovery, 'monotonic', lambda: state.now)

    def segment(start, end):
        state.reads.append((start, end))
        return bytes((end - start) * 32)

    async def recognize(pcm, offset):
        end = offset + len(pcm) // 32
        state.calls.append((offset, end))
        return (Transcript('补识别', 'a', offset, end, True),)

    async def deliver(rows, **arrival):
        state.delivered.extend(rows)

    intake = transcription_recovery.RecoveryIntake(
        SimpleNamespace(segment=segment), recognize, deliver, lambda kind, data: state.reports.append((kind, data)))
    intake.max_recognitions_per_minute = 1
    if full:
        intake.recognized_at.append(100.0)
    try:
        yield intake, state
    finally:
        await intake.close()


async def offer(intake, *spans, start=0, end=8000):
    await intake.offer([SpeechSegment([], 'a', a, b) for a, b in spans], start, end)
    # All simulated work completes synchronously when the consumer wakes.
    await asyncio.sleep(0)
    assert not intake.pending and not intake.task.done()


def test_quota_denials_do_not_spend_attempts_or_starve_a_later_retry(monkeypatch):
    async def run():
        async with session(monkeypatch) as (intake, state):
            await offer(intake, (3000, 4000))
            await offer(intake, (3000, 4000))
            await offer(intake, (3020, 3980))
            assert not intake.attempted and not intake.failed_attempts and not state.calls
            assert state.reads == [(3000, 4000)]
            assert list(intake.recognized_at) == [100.0]
            state.now = 160.01
            await offer(intake, (3020, 3980))
            assert state.calls == [(3020, 3980)]
            assert [r.text for r in state.delivered] == ['补识别']
            assert list(intake.recognized_at) == [160.01]
            await offer(intake, (3020, 3980))
            assert len(state.calls) == 1
        alerts = [v for k, v in state.reports if k == 'recovery_rate_limited']
        assert len(alerts) == 1 and alerts[0]['submitted'] is False
        assert [v['count'] for _, v in state.reports if v.get('stage') == 'quota_suppressed'] == [2]
        assert [v['source'] for _, v in state.reports if v.get('stage') == 'quota_retry'] == ['asr']
    asyncio.run(run())


def test_limited_audio_can_still_use_interim_words_or_main_final(monkeypatch):
    async def run():
        async with session(monkeypatch) as (intake, state):
            await offer(intake, (1000, 1700), (2400, 3300))
            main = Transcript('主流定稿', 'a', 1000, 1700, True)
            await intake.publish((main,), source=main)
            intake.note_interim(Transcript('词时间', 'a', 2400, 3300, False,
                                           words=(TimedWord('词时间', 2400, 3300),)))
            await offer(intake, (1000, 1700), (2400, 3300))
            assert [r.text for r in state.delivered] == ['主流定稿', '词时间']
            assert [v['source'] for _, v in state.reports if v.get('stage') == 'quota_retry'] == ['interim']
            state.now = 161
            await offer(intake, (1000, 1700), (2400, 3300))
            assert not state.calls and len(state.delivered) == 2
    asyncio.run(run())


def test_distinct_nearby_short_spans_keep_separate_notices_and_close_flushes_counts(monkeypatch):
    async def run():
        async with session(monkeypatch) as (intake, state):
            await offer(intake, (100, 300), (350, 550))
            await offer(intake, (100, 300), (350, 550))
            assert not state.calls
        assert [v['start_ms'] for k, v in state.reports if k == 'recovery_rate_limited'] == [100, 350]
        assert [v['count'] for _, v in state.reports if v.get('stage') == 'quota_suppressed'] == [2]
        assert not intake._quota_holds
    asyncio.run(run())


def test_old_cache_edges_cannot_take_quota_from_a_cross_window_utterance(monkeypatch):
    async def run():
        async with session(monkeypatch, full=False) as (intake, state):
            # The segmentation history may cover 120s. Its moving left edge
            # must not consume the only available request before the live turn.
            await offer(intake, (10000, 17300), (120000, 122000), (118000, 129500),
                        start=122000, end=130000)
            assert state.reads == state.calls == [(118000, 129500)]
            assert [r.text for r in state.delivered] == ['补识别']
            assert not any(k == 'recovery_rate_limited' for k, _ in state.reports)
    asyncio.run(run())


def test_already_final_middle_does_not_resurrect_an_old_prefix(monkeypatch):
    async def run():
        async with session(monkeypatch, full=False) as (intake, state):
            main = Transcript('主流定稿', 'a', 11000, 13500, True)
            await intake.publish((main,), source=main)
            await offer(intake, (10000, 16000), start=12000, end=20000)
            assert state.reads == state.calls == [(13500, 16000)]
            assert [r.text for r in state.delivered] == ['主流定稿', '补识别']
    asyncio.run(run())
