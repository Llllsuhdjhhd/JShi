"""Replay a single timed provider packet across two speculative acoustic windows."""
import asyncio
from dataclasses import replace
import json

import pytest

from jshi.voice.cloud_alignment import align_words, attribution_scope
from jshi.voice.contracts import SpeechSegment, TimedWord, Transcript
from jshi.voice.speaker_evidence import compare_evidence
from jshi.voice.transcription_recovery import RecoveryIntake


def span(start, end, track, overlap=False):
    return SpeechSegment([], track, start, end, overlap, speaker_cluster_id='' if overlap else track)


# 22:39:45.950 provider final and the anonymous rolling boundaries that preceded it.
words = tuple(TimedWord(c, start, start + 80) for c, start in zip(
    '我在看你看一下我在看你看一下你别废话',
    (126192, 126272, 126512, 126592, 126672, 126752, 126832, 126912, 127072,
     127232, 127312, 127392, 127472, 127552, 127792, 127872, 128192, 128412), strict=True))
source = Transcript('我在看，你看一下，我在看，你，看一下，你，别废话。', '0', 125592, 128951, True, words=words)
early = (span(125615, 126476, 'acoustic-20'), span(126476, 126729, 'mix1', True),
         span(126476, 126729, 'mix2', True), span(126729, 127438, 'acoustic-21'),
         span(127438, 127780, 'acoustic-20'))
later = (span(125755, 126345, 'acoustic-20'), span(126345, 126649, 'mix1', True),
         span(126345, 126649, 'mix2', True), span(126649, 128725, 'acoustic-21'))


def partial(end):
    tokens = tuple(w for w in words if w.end_ms <= end)
    return replace(source, words=tokens, text=''.join(w.text for w in tokens), end_ms=end, final=False)


@pytest.mark.parametrize('timed', [True, False])
def test_partial_across_brief_overlap_yields_to_timed_final_without_reordering(timed):
    async def run():
        delivered = []
        async def deliver(rows, **arrival):
            delivered.extend(rows)
        intake = RecoveryIntake(None, None, deliver, lambda *args: None)
        try:
            # Partial packet bounds were logged. Model both presence and
            # absence of partial word times without assuming their content.
            for until, inside, window_end in [(127382, early, 127780), (128342, later, 128780)]:
                packet = partial(until)
                intake.note_interim(packet if timed else replace(packet, words=()))
                await intake.offer(inside, window_end - 8000, window_end)
            assert not intake.pending and not intake.attempted
            # The long tail may match a known voice. It does not prove the prefix.
            segments = (*later[:-1], replace(later[-1], voiceprint_id='known'))
            aligned = compare_evidence(source, align_words(source, segments))
            await intake.publish(aligned, source=source)
            await intake.offer(later, 122080, 130080)
            assert not intake.pending
            row, = delivered
            assert row.text == source.text and row.words == source.words and not row.replaces
            assert row.overlap and row.identity_uncertain and not row.voiceprint_id
            assert attribution_scope(row) == 'unaligned_cloud_span'
            assert json.loads(row.identity_note)['local_overlap_ranges']
        finally:
            await intake.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['different_names', 'explicit_overlap', 'no_provider', 'pause', 'sentence_end'])
def test_provider_group_never_overrides_a_speaker_boundary(case):
    row, segments = source, later
    if case == 'different_names':
        segments = (replace(later[0], voiceprint_id='a'), *later[1:-1], replace(later[-1], voiceprint_id='b'))
    elif case == 'explicit_overlap':
        row = replace(source, overlap=True)
    elif case == 'no_provider':
        row = replace(source, track_id='unidentified-125592')
    elif case == 'pause':
        row = replace(source, words=tuple(replace(w, start_ms=w.start_ms - 400, end_ms=w.end_ms - 400)
                                          for w in words[:2]) + words[2:])
    else:
        row = replace(source, text=source.text.replace('我在看', '我在。看', 1))
    assert len(align_words(row, segments)) > 1


@pytest.mark.parametrize('case', ['stalled', 'no_partial', 'no_overlap'])
def test_recovery_still_handles_stalled_stream_and_real_turns(case):
    async def run():
        intake = RecoveryIntake(None, None, None, lambda *args: None)
        try:
            if case != 'no_partial':
                intake.note_interim(partial(127382))
            frames = early if case != 'no_overlap' else (early[0], early[3])
            await intake.offer(frames, 119780, 131000 if case == 'stalled' else 127780)
            assert len(intake.pending) >= 2
        finally:
            await intake.close()
    asyncio.run(run())


def test_adjacent_preliminary_audio_cannot_consume_an_unheard_word():
    async def run():
        delivered = []
        async def deliver(rows, **arrival):
            delivered.extend(rows)
        intake = RecoveryIntake(None, None, deliver, lambda *args: None)
        try:
            await intake.publish((Transcript('一下', 'b', 126752, 126912, True),), preliminary=True)
            prefix = Transcript('看', 'a', 126672, 126752, True, words=(words[4],))
            await intake.publish((prefix,), source=prefix)
            assert [r.text for r in sorted(delivered, key=lambda r: r.start_ms)] == ['看', '一下']
        finally:
            await intake.close()
    asyncio.run(run())
