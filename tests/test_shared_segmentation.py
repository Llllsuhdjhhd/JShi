import numpy as np
import pytest

from jshi.voice.audio_buffer import SessionAudio
from jshi.voice.contracts import SpeechSegment, Transcript, TimedWord
from jshi.voice.segmentation_cache import SegmentationCache
from jshi.voice.analysis import ParallelIdentity, SpeakerAnalyzer
from jshi.voice.cloud_alignment import CloudSpeakerAlignment


class Acoustic:
    def __init__(self):
        self.calls = []

    def analyze(self, samples, start):
        end = start + len(samples)//16
        self.calls.append((start, end))
        # A real speaker boundary, unchanged across overlapping windows.
        return tuple(SpeechSegment(samples[(a-start)*16:(b-start)*16], name, a, b)
                     for a, b, name in [(start, min(end, 9000), 'a'), (max(start, 9000), end, 'b')]
                     if b > a)


def test_18_seconds_are_preprocessed_and_final_reuses_all_windows():
    audio, engine = SessionAudio(), Acoustic()
    cache = SegmentationCache(audio, engine)
    for end in (6000, 12000, 18000):
        audio.append(b'\0\0' * 96000)
        start = max(0, end-8000)
        cache.analyze(np.zeros((end-start)*16), start)
    before = list(engine.calls)
    parts = cache.for_range(0, 18000)
    assert engine.calls == before
    assert [(s.start_ms, s.end_ms) for s in parts] == [(0,9000),(9000,18000)]
    assert parts[0].track_id != parts[1].track_id
    assert all(len(s.samples) == (s.end_ms-s.start_ms)*16 for s in parts)


def test_backlog_gaps_are_chunked_and_tail_rounding_does_not_create_audio():
    audio, engine = SessionAudio(), Acoustic()
    audio.append(b'\0\0'*288000)
    cache = SegmentationCache(audio, engine)
    cache.for_range(0, 18020)
    assert len(engine.calls) == 3 and all(b-a <= 8000 for a,b in engine.calls)
    assert max(p.end_ms for p in cache.for_range(0,18020)) == 18000
    with pytest.raises(ValueError):
        cache.for_range(0,18100)


def test_short_final_uses_rolling_context_without_second_segmentation():
    audio, engine = SessionAudio(), Acoustic()
    audio.append(b'\0\0'*128000)
    cache = SegmentationCache(audio, engine)
    cache.analyze(np.zeros(128000), 0)
    alignment = CloudSpeakerAlignment(audio, SpeakerAnalyzer(None,None), segments=cache)
    source = Transcript('匠石。','provider',1000,1640,True,
                        words=(TimedWord('匠',1100,1140),TimedWord('石',1420,1460)))
    rows = alignment.process(source)
    assert [r.text for r in rows] == ['匠石。']
    assert len(engine.calls) == 1
    assert rows[0].words == source.words


def test_one_provider_speaker_two_acoustic_speakers_use_words_without_new_asr():
    audio, engine = SessionAudio(), Acoustic()
    audio.append(b'\0\0'*192000)
    cache = SegmentationCache(audio, engine)
    cache.analyze(np.zeros(128000),4000)
    alignment = CloudSpeakerAlignment(audio, SpeakerAnalyzer(None,None), segments=cache)
    source = Transcript('甲说完乙继续','provider',8000,10000,True,
        words=(TimedWord('甲说完',8000,8900),TimedWord('乙继续',9100,10000)))
    rows = alignment.process(source)
    assert [r.text for r in rows] == ['甲说完','乙继续']
    assert rows[0].speaker_cluster_id != rows[1].speaker_cluster_id
    assert len(engine.calls) == 1


def test_overlapping_windows_do_not_insert_the_next_windows_leading_gap():
    class LeadingEdge:
        def analyze(self,samples,start):
            return (SpeechSegment(samples[480:],'a',start+30,start+len(samples)//16),)
    audio=SessionAudio();audio.append(b'\0\0'*144000)
    cache=SegmentationCache(audio,LeadingEdge())
    cache.analyze(np.zeros(128000),0)
    cache.analyze(np.zeros(128000),1000)
    parts=cache.for_range(900,1200)
    assert [(s.start_ms,s.end_ms) for s in parts]==[(900,1200)]
    # The same edge must remain reliable when reading the entire accumulated
    # sentence, not only a tiny interval around the artificial window start.
    parts=cache.for_range(0,9000)
    assert [(s.start_ms,s.end_ms) for s in parts]==[(30,9000)]


def test_demand_tail_resets_cadence_but_cache_reads_and_old_repairs_do_not():
    import asyncio
    from jshi.voice.audio_timeline import AudioTimeline
    async def run():
        audio,engine=SessionAudio(),Acoustic()
        audio.append(b'\0\0'*144000)
        cache=SegmentationCache(audio,engine)
        cache.analyze(np.zeros(128000),1000)
        timeline=AudioTimeline(audio,cache,lambda *a:None)
        try:
            audio.append(b'\0\0'*9600)
            cache.for_range(8000,9600)
            assert engine.calls[-1] == (7000,9600)
            timeline.feed()
            assert not timeline.wake.is_set()
            cache.for_range(0,500)  # older repair cannot reset the newest clock
            assert cache.computed_end_ms == 9600
            before=list(engine.calls)
            audio.append(b'\0\0'*14400)  # 10.5 s, only .9 s after demand work
            cache.for_range(8000,9000)  # cache read must not reset cadence
            timeline.feed()
            assert not timeline.wake.is_set() and engine.calls == before
            audio.append(b'\0\0'*1600)
            timeline.feed()
            assert timeline.wake.is_set()
        finally: await timeline.close()
    asyncio.run(run())


def test_final_before_first_rolling_tick_computes_immediately():
    import asyncio
    from jshi.voice.audio_timeline import AudioTimeline
    async def run():
        audio,engine=SessionAudio(),Acoustic()
        cache=SegmentationCache(audio,engine)
        timeline=AudioTimeline(audio,cache,lambda *a:None,step_ms=1000)
        try:
            audio.append(b'\0\0'*8000)  # only 0.5 seconds; 06 has not fired
            timeline.feed()
            assert not timeline.wake.is_set() and not engine.calls
            alignment=CloudSpeakerAlignment(audio,SpeakerAnalyzer(None,None),segments=cache)
            row=Transcript('你好','p',0,500,True,words=(TimedWord('你好',50,450),))
            result=await asyncio.wait_for(asyncio.to_thread(alignment.process,row),.5)
            assert result[0].text=='你好'
            assert engine.calls==[(0,500)] and timeline.covered_ms==0
            assert not timeline.wake.is_set()
        finally:await timeline.close()
    asyncio.run(run())


class VoiceBank:
    """Synthetic recognizer with the regular 1.5 s minimum, no external models."""
    def __init__(self, confirmed=True):
        self.confirmed = confirmed
        self.samples = []

    def identify_timed(self, audio, **kwargs):
        self.samples.append(audio)
        if self.confirmed and len(audio) >= 24000:
            return 'known', 'registered', .86
        if len(audio) >= 24000:
            self.last_match = {'candidates': [{'object_id': 'unconfirmed', 'score': .32}]}
            return 'pending-voice', '', None
        self.last_match = {}
        return 'unidentified-short', '', None


@pytest.mark.parametrize('mode', ['confirmed', 'unknown', 'changed', 'overlap', 'gap'])
@pytest.mark.parametrize('prewarm', [False, True])
def test_short_final_requires_a_single_enclosing_clean_run(mode, prewarm):
    # ASR word times for the short greeting are inside the audio-only window.
    source = Transcript('哈喽匠', '0', 7772, 8472, True, words=(
        TimedWord('哈', 7772, 7852), TimedWord('喽', 7932, 8092), TimedWord('匠', 8252, 8332)))
    audio = SessionAudio()
    audio.append(b'\1\0' * 160000)
    class Window:
        calls = 0
        def analyze(self, samples, start):
            self.calls += 1
            if mode in {'confirmed', 'unknown'}:
                return (SpeechSegment(samples[:32000], 'a', 7000, 9000),)
            end = 7544 if mode == 'gap' else 7772
            return (SpeechSegment(samples[:(end-7000)*16], 'a' if mode != 'changed' else 'b',
                                  7000, end, overlap=mode == 'overlap'),
                    SpeechSegment(samples[772*16:2000*16], 'a', 7772, 9000))
    cache, bank = SegmentationCache(audio, Window()), VoiceBank(mode != 'unknown')
    cache.analyze(np.ones(48000, dtype='float32')/32768, 7000)
    analyzer = SpeakerAnalyzer(None, bank)
    analyzer.parallel_identity = ParallelIdentity(bank, None, segments=cache)
    try:
        # A rolling 2s job can be ready before the 700ms final is aligned.
        # Only a confirmed contextual match may then name the short final.
        if prewarm:
            analyzer.parallel_identity.offer(cache.snapshot(7000, 9000), 10000)
        result, = CloudSpeakerAlignment(audio, analyzer, segments=cache).process(source)
        if mode == 'unknown':
            assert result.track_id == 'unidentified-short' and 'candidates' not in result.identity_note
    finally:
        analyzer.parallel_identity.close()
    assert result.voiceprint_id == ('registered' if mode == 'confirmed' else '')
    assert (result.start_ms, result.end_ms, result.words) == (7772, 8472, source.words)
    assert cache.analyzer.calls == 1  # no new acoustic pass or waiting for future audio
    if mode in {'changed', 'overlap', 'gap'}:
        assert all(len(sample) < 24000 for sample in bank.samples)


@pytest.mark.parametrize('mode', [
    'confirmed', 'unknown', 'changed', 'overlap', 'missing_prefix', 'not_yet_available',
    'failed', 'initial_conflict', 'late_conflict', 'provider_overlap', 'bad_word_times', 'incomplete_text',
])
def test_fragmented_short_final_rechecks_only_available_audio_and_preserves_uncertainty(mode):
    from jshi.voice.cloud_alignment import attribution_scope
    observed = [(12983, 13422, 'a', False), (13500, 14410, 'a', False)]
    if mode == 'initial_conflict':
        observed[0] = (12983, 13422, 'other', False)
    source = Transcript('呵呵，没钱。' + ('尾' if mode == 'incomplete_text' else ''),
                        '0', 12042, 14582, True, overlap=mode == 'provider_overlap', words=(
                            TimedWord('呵呵', 12482, 12482 if mode == 'bad_word_times' else 12562),
                            TimedWord('没钱', 13662, 13742)))
    pcm = np.arange(16000*16, dtype=np.int16)
    audio = SessionAudio()
    audio.append(pcm.tobytes())
    class Window:
        calls = 0
        def analyze(self, samples, start):
            self.calls += 1
            spans = observed
            if self.calls > 1:
                assert start == 8000 and len(samples) == 8000*16
                if mode == 'failed':
                    raise RuntimeError('optional segmentation failed')
                if mode in {'overlap', 'changed'}:
                    spans = [(12314, 13200, 'x', mode == 'overlap'), (13200, 14339, 'y', False)]
                elif mode != 'not_yet_available':
                    spans = [(12600 if mode == 'missing_prefix' else 12314, 14339, 'x', False)]
            return tuple(SpeechSegment(samples[(a-start)*16:(b-start)*16], label, a, b, overlap)
                         for a, b, label, overlap in spans)
    class Bank(VoiceBank):
        def identify_timed(self, audio, **kwargs):
            if mode == 'late_conflict' and len(audio) >= 24000:
                with cache.lock:
                    other = SpeechSegment(audio[:1600], 'other', 12400, 12500)
                    cache.windows.append((12400, 12500, (other,)))
            return super().identify_timed(audio, **kwargs)
    cache, bank = SegmentationCache(audio, Window()), Bank(mode != 'unknown')
    cache.analyze(pcm[12000*16:15000*16].astype('float32')/32768, 12000)
    analyzer = SpeakerAnalyzer(None, bank)
    analyzer.parallel_identity = ParallelIdentity(bank, None, segments=cache)
    try:
        result = CloudSpeakerAlignment(audio, analyzer, segments=cache).process(source)
    finally:
        analyzer.parallel_identity.close()
    assert ''.join(r.text for r in result) == source.text
    assert cache.computed_end_ms == 15000 and len(cache.windows) == (2 if mode == 'late_conflict' else 1)
    if mode == 'confirmed':
        matched, = result
        assert matched.voiceprint_id == 'registered' and not matched.identity_uncertain
        assert (matched.start_ms, matched.end_ms, matched.words) == (12042, 14582, source.words)
        np.testing.assert_array_equal(bank.samples[0], pcm[12314*16:14339*16].astype('float32')/32768)
    else:
        assert all(not r.voiceprint_id for r in result)
        if mode in {'initial_conflict', 'provider_overlap', 'bad_word_times', 'incomplete_text'}:
            assert cache.analyzer.calls == 1
        else:
            assert len(result) == 1 and attribution_scope(result[0]) == 'scene_only'
            assert result[0].identity_uncertain and cache.analyzer.calls == 2


def test_window_switch_inside_a_speech_run_is_not_a_new_speaker():
    # Two independent windows from the same capture, relative to the first.
    # The second disagrees about the earlier speaker change, not about 7500.
    timings = {
        0: [(0, 7118, 'a'), (7118, 7185, 'mixed'), (7185, 8000, 'b')],
        6000: [(6250, 6672, 'a'), (6672, 8106, 'b')],
    }

    class Windows:
        def analyze(self, samples, start):
            return tuple(SpeechSegment(samples[(a-start)*16:(b-start)*16], label, a, b,
                                       overlap=label == 'mixed')
                         for a, b, label in timings[start])

    pcm = np.arange(8540*16, dtype=np.int16)
    audio = SessionAudio()
    audio.append(pcm.tobytes())
    cache = SegmentationCache(audio, Windows())
    signal = pcm.astype('float32') / 32768
    cache.analyze(signal[:8000*16], 0)
    cache.analyze(signal[6000*16:], 6000)

    def intervals(parts):
        return [(s.start_ms, s.end_ms) for s in parts]

    raw = cache.snapshot(0, 8540)
    assert intervals(raw) == [(0, 7118), (7118, 7185), (7185, 7500), (7500, 8106)]
    assert raw[-1].track_id != raw[-2].track_id
    aligned = cache.for_range(0, 8540)
    assert intervals(aligned) == [(0, 7118), (7118, 7185), (7185, 8106)]
    assert aligned[1].overlap
    np.testing.assert_array_equal(aligned[-1].samples, signal[7185*16:8106*16])

    row = Transcript('甲乙丙', 'provider', 0, 8540, True, words=(
        TimedWord('甲', 7012, 7092), TimedWord('乙', 7412, 7492), TimedWord('丙', 7572, 7652)))
    parts = CloudSpeakerAlignment(audio, SpeakerAnalyzer(None, None), segments=cache).process(row)
    assert [(s.text, s.start_ms, s.end_ms) for s in parts] == [('甲', 7012, 7092), ('乙丙', 7412, 7652)]
    assert parts[0].speaker_cluster_id != parts[1].speaker_cluster_id
    assert all(not s.voiceprint_id for s in parts)
    # Local support for the full phrase creates no new identity evidence.
    assert intervals(cache.snapshot(0, 8540)) == intervals(raw)
    assert not cache.continuous_voice(aligned[-1].track_id, 7185, 8106)
    assert not cache.supports_single_track(7185, 8106, aligned[-1].track_id)
    assert len(cache.windows) == 2


@pytest.mark.parametrize('case', ['change', 'silence', 'overlap', 'other', 'no_cover',
                                  'one_sided', 'named', 'repeated_track'])
def test_final_keeps_boundaries_without_unambiguous_whole_run_evidence(case):
    from dataclasses import replace
    audio = SessionAudio()
    audio.append(b'\0\0' * (8540*16))
    cache = SegmentationCache(audio, None)

    def segment(track, a, b, **kwargs):
        return SpeechSegment(np.zeros((b-a)*16), track, a, b, speaker_cluster_id=track, **kwargs)

    left = segment('a', 7000, 8000)
    right = segment('b', 6900, 8300)
    extra = ()
    if case == 'change':
        # A weaker, unselected window saw two distinct speakers.
        extra = (segment('a', 7300, 7460), segment('b', 7460, 7700))
    elif case == 'silence':
        extra = (segment('a', 7300, 7480), segment('b', 7540, 7700))
    elif case == 'overlap':
        extra = (segment('a', 7300, 7700, overlap=True),)
    elif case == 'other':
        extra = (segment('other', 7300, 7700),)
    elif case == 'no_cover':
        right = segment('b', 7200, 8300)
    elif case == 'one_sided':
        left = segment('a', 7000, 7500)
    elif case == 'named':
        left = replace(left, voiceprint_id='known')
    first = (segment('b', 6200, 6850), left) if case == 'repeated_track' else (left,)
    cache.windows = [(0, 8000, first), (6000, 8540, (right,))]
    if extra:
        cache.windows.append((7300, 7700, extra))
    raw = cache.snapshot(0, 8540)
    assert [(s.track_id, s.start_ms, s.end_ms) for s in raw[-2:]] == [
        ('a', 7000, 7500), ('b', 7500, 8300)]
    final = cache.for_range(0, 8540)
    assert [(s.track_id, s.start_ms, s.end_ms) for s in final] == [
        (s.track_id, s.start_ms, s.end_ms) for s in raw]
