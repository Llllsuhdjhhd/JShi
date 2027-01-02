"""Shared, bounded acoustic work for rolling recovery and final word alignment."""
from collections import Counter
from dataclasses import replace
from threading import RLock
from time import monotonic

from .speaker_evidence import TrackLinker
from .timing import report_safely, timed_lock


class SegmentationCache:
    shared_segments = True

    def __init__(self, audio, analyzer, report=None, *, retain_ms=120000):
        self.audio, self.analyzer, self.report = audio, analyzer, report
        self.retain_ms = retain_ms
        self.lock = RLock()
        self.windows = []
        self.linker = TrackLinker()
        self.computed_end_ms = 0

    def analyze(self, samples, start):
        """Called by 06; publish acoustic evidence before anyone uses its words."""
        with timed_lock(self.lock, 'shared_acoustic_lock_ms'):
            end = start + len(samples) // 16
            # Reuse an exact window even if 04 was the first requester.
            for a, b, parts in self.windows:
                if (a, b) == (start, end):
                    return self._read(start, end)[0]
            began = monotonic()
            parts = self.analyzer.analyze(samples, start)
            # A late final can request an older gap. Link against overlapping
            # cached audio, not the last window's local speaker label numbers.
            self.linker.previous = self._read(start, end)[0]
            parts = self.linker.link(parts)
            self.windows.append((start, end, parts))
            self.computed_end_ms = max(self.computed_end_ms, end)
            newest = max(b for _, b, _ in self.windows)
            self.windows = [w for w in self.windows if w[1] > newest-self.retain_ms][-160:]
            report_safely(self.report, 'voice_input_stage', {
                'stage': 'shared_acoustic_window', 'source_start_ms': start,
                'source_end_ms': end, 'elapsed_ms': round((monotonic()-began)*1000, 3)})
            return self._read(start, end)[0]

    def snapshot(self, start, end):
        """Read accumulated evidence only; never trigger work or advance cadence."""
        with self.lock:
            return self._read(start, end)[0]

    def continuous_voice(self, track, start, end):
        """Prove continuity from accumulated acoustic evidence, not a label alone.

        Allow a brief observed pause, never a new turn across a long silence.
        """
        with self.lock:
            parts, gaps = self._read(start, end)
            if gaps or not parts or end <= start:
                return False
            cursor = start
            for part in parts:
                if part.overlap or part.track_id != track or part.start_ms - cursor > 650:
                    return False
                cursor = max(cursor, part.end_ms)
            return cursor >= end

    def supports_single_track(self, start, end, track):
        """Reject conflicts even in a window superseded by the preferred one."""
        with self.lock:
            observed = False
            for left, right, parts in self.windows:
                if left >= end or right <= start:
                    continue
                for part in parts:
                    if part.start_ms < end and part.end_ms > start:
                        if part.overlap or part.track_id != track:
                            return False
                        observed = True
            return observed

    def short_voice_context(self, start, end, track, *, fragmented):
        """Find one real, uninterrupted sample for a clipped or fragmented final.

        A contextual check must not rewrite the rolling timeline or move its
        cadence. Never reconcile contradictory tracks by choosing a nicer window.
        """
        with timed_lock(self.lock, 'shared_acoustic_lock_ms'):
            if not self.supports_single_track(start, end, track):
                return None
            if fragmented:
                # Only a single contextual window may repair a split. No joining
                # samples across unevidenced gaps, waiting for audio or padding.
                with self.audio.lock:
                    available_start = self.audio.offset // 32
                    available_end = (self.audio.offset + len(self.audio.data)) // 32
                right = min(available_end, end + 1500)
                left = max(available_start, right - 8000)
                if (left > start or right < end or
                        any((a, b) == (left, right) for a, b, _ in self.windows)):
                    return None
                pcm = self.audio.segment(left, right)
                if pcm is None or len(pcm) != (right-left)*32:
                    return None
                import numpy as np
                parts = self.analyzer.analyze(np.frombuffer(pcm, dtype='<i2').astype('float32')/32768, left)
                # Context informs segmentation, but use only this utterance's
                # samples for a new match. Window-local label numbers mean nothing.
                parts = tuple(p for s in parts if (p := self._clip(s, start, end)) is not None)
            else:
                # ASR may have trimmed the word boundaries inside a longer,
                # already analysed run. Use only the enclosing segment.
                nearby, _ = self._read(max(0, start - 1500), end + 1500)
                parts = tuple(s for s in nearby if s.start_ms < end and s.end_ms > start)
            if len(parts) != 1:
                return None
            part = parts[0]
            if (part.overlap or part.end_ms - part.start_ms < 1500
                    or len(part.samples) < 24000
                    or not self.supports_single_track(part.start_ms, part.end_ms, track)):
                return None
            return replace(part, track_id=track, speaker_cluster_id=track)

    @staticmethod
    def _clip(part, start, end):
        a, b = max(start, part.start_ms), min(end, part.end_ms)
        if b <= a:
            return None
        return replace(part, start_ms=a, end_ms=b,
                       samples=part.samples[(a-part.start_ms)*16:(b-part.start_ms)*16])

    def _read(self, start, end):
        candidates = [(a, b, parts) for a, b, parts in self.windows if a < end and b > start]
        cuts = sorted({start, end, *(max(start, a) for a, _, _ in candidates),
                       *(min(end, b) for _, b, _ in candidates),
                       # Split inside edge guards, not just at window endpoints.
                       # Otherwise [1,8] ties two windows and lets 1–9 erase a
                       # boundary already observed inside 0–8.
                       *(max(start, min(end, a+500)) for a, _, _ in candidates),
                       *(max(start, min(end, b-500)) for _, b, _ in candidates),
                       *(max(start, min(end, t)) for _, _, parts in candidates
                         for p in parts for t in (p.start_ms, p.end_ms))})
        selected, gaps = [], []
        for a, b in zip(cuts, cuts[1:]):
            covers = [(i, w) for i, w in enumerate(candidates) if w[0] <= a and w[1] >= b]
            if not covers:
                if gaps and gaps[-1][1] == a:
                    gaps[-1] = (gaps[-1][0], b)
                else:
                    gaps.append((a, b))
                continue
            # Prefer the interior of a contextual window. Newest-only selection
            # splices its unreliable leading edge into previously covered words
            # (a real replay produced a false 30ms gap in the word "匠").
            _, window = max(covers, key=lambda item: (
                min(500, a-item[1][0], item[1][1]-b), item[1][1]-item[1][0], item[0]))
            selected.extend(p for part in window[2] if (p := self._clip(part, a, b)) is not None)
        # Join only adjacent pieces of the same linked, non-overlapping voice.
        result = []
        for part in sorted(selected, key=lambda s: (s.start_ms, s.end_ms, s.track_id)):
            if (result and not part.overlap and not result[-1].overlap
                    and part.track_id == result[-1].track_id and result[-1].end_ms == part.start_ms):
                import numpy as np
                previous = result[-1]
                result[-1] = replace(previous, end_ms=part.end_ms,
                                     samples=np.concatenate((previous.samples, part.samples)))
            else:
                result.append(part)
        return tuple(result), gaps

    def _whole_run(self, left, right):
        """A cache cut is not a speaker change if both windows hear through it.

        Every window must hear one clean run throughout its share of the
        interval. Require one real sample covering the union, never splice
        different tracks or infer continuity transitively.
        """
        if (left.end_ms != right.start_ms or left.overlap or right.overlap
                or left.voiceprint_id or right.voiceprint_id or left.track_id == right.track_id):
            return None
        start, cut, end = left.start_ms, left.end_ms, right.end_ms
        tracks = {left.track_id, right.track_id}
        spanning = set()
        whole = None
        for a, b, parts in self.windows:
            lo, hi = max(a, start), min(b, end)
            if lo >= hi:
                continue
            active = [p for p in parts if p.start_ms < hi and p.end_ms > lo]
            if len(active) != 1:
                return None
            run = active[0]
            if (run.overlap or run.voiceprint_id or run.track_id not in tracks
                    or run.start_ms > lo or run.end_ms < hi):
                return None
            if lo < cut < hi:
                spanning.add(run.track_id)
            if lo == start and hi == end:
                whole = run
        if whole is not None and spanning == tracks:
            return self._clip(whole, start, end)
        return None

    def _alignment_runs(self, parts):
        """Choose whole runs for word alignment only. Keep the linked timeline
        intact for future windows, short-voice checks and identity reuse.
        """
        if len(parts) < 2:
            return parts
        counts = Counter(p.track_id for p in parts)
        result = []
        i = 0
        while i < len(parts):
            run = self._whole_run(parts[i], parts[i+1]) if i+1 < len(parts) else None
            # Reusing a recurring track could join a third turn in align_words.
            if run is not None and counts[run.track_id] == 1:
                result.append(run)
                i += 2
            else:
                result.append(parts[i])
                i += 1
        return tuple(result)

    def for_range(self, start, end):
        """04 reuses covered audio and computes only missing chunks, at most 8 s."""
        with timed_lock(self.lock, 'shared_acoustic_lock_ms'):
            with self.audio.lock:
                available_start = self.audio.offset // 32
                available_end = (self.audio.offset + len(self.audio.data)) // 32
            # Providers round endpoints to a frame. Do not manufacture samples
            # or alter word timestamps for a <=20ms rounded tail.
            actual_end = min(end, available_end)
            if end > available_end+20 or actual_end <= start:
                raise ValueError('原声缺口，无法补齐声音时间线')
            parts, gaps = self._read(start, actual_end)
            missing_ms = sum(b-a for a, b in gaps)
            for a, b in gaps:
                if a < available_start:
                    raise ValueError('未缓存且原声已移出窗口，无法补齐声音时间线')
                cursor = a
                while cursor < b:
                    target_end = min(cursor+6000, b)
                    # Context is for the model only; output stays inside the
                    # requested span. No fake silence or changed word clocks.
                    # Up to two seconds of left context for a short missing tail;
                    # large missing spans still keep total model input <= 8 s.
                    right = min(available_end, target_end+1000)
                    left = max(available_start, cursor-2000, right-8000)
                    pcm = self.audio.segment(left, right)
                    if pcm is None or right <= left:
                        raise ValueError('原声缺口，无法补齐声音时间线')
                    import numpy as np
                    self.analyze(np.frombuffer(pcm, dtype='<i2').astype('float32')/32768, left)
                    cursor = target_end
            parts, remaining = self._read(start, actual_end)
            if remaining:
                raise ValueError('声音时间线未覆盖完整原声')
            report_safely(self.report, 'voice_input_stage', {
                'stage': 'shared_acoustic_reuse', 'source_start_ms': start,
                'source_end_ms': end, 'reused_ms': actual_end-start-missing_ms,
                'missing_ms': missing_ms, 'rounded_tail_ms': end-actual_end})
            return self._alignment_runs(parts)
