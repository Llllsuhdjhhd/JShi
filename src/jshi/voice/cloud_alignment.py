"""Align timed cloud words to audio-only speaker segments, independent of provider."""
from dataclasses import replace
import json
import unicodedata
import asyncio
from time import monotonic, time
from uuid import uuid4
from .timing import collect_phases, phase, report_safely, stage


async def complete_alignment(alignment, row, executor, budget_s, on_slow, *, report=None, trace=None):
    """The identity latency budget is a progress threshold, not a discard deadline.

    Keep intake ordered until the audio result is available. In particular, never
    deliver a whole-span fallback while its real split is still being computed.
    Cancellation still propagates when the voice session closes.
    """
    submitted = monotonic()
    base = {**(trace or {}), 'alignment_id': uuid4().hex,
            'source_start_ms': getattr(row, 'start_ms', None),
            'source_end_ms': getattr(row, 'end_ms', None),
            'word_count': len(getattr(row, 'words', ()))}
    marks = {}
    def emit(state, **data):
        report_safely(report, 'cloud_alignment_timing', {**base, 'state': state, **data})
    def work():
        began = monotonic()
        emit('worker_started', executor_queue_ms=round((began-submitted)*1000, 3))
        phases = {}
        status = 'completed'
        try:
            with collect_phases(phases):
                return alignment.process(row)
        except BaseException as exc:
            status = type(exc).__name__
            raise
        finally:
            ended = monotonic()
            marks['worker_finished'] = ended
            emit('worker_finished', status=status,
                 executor_queue_ms=round((began-submitted)*1000, 3),
                 worker_ms=round((ended-began)*1000, 3),
                 worker_finished_at_ms=round(time()*1000, 3),
                 phases_ms={k: round(v, 3) for k,v in phases.items()})
    emit('submitted', budget_ms=round(budget_s*1000, 3))
    job = asyncio.get_running_loop().run_in_executor(executor, work)
    job.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
    wait_status = 'completed'
    try:
        try:
            return await asyncio.wait_for(asyncio.shield(job), budget_s)
        except asyncio.TimeoutError:
            with stage(report, 'alignment_slow_notice', **base):
                await on_slow()
            return await asyncio.shield(job)
    except BaseException as exc:
        wait_status = type(exc).__name__
        raise
    finally:
        now = monotonic()
        finished = marks.get('worker_finished')
        emit('wait_finished', status=wait_status, total_wait_ms=round((now-submitted)*1000, 3),
             worker_done=job.done(),
             loop_resume_ms=round((now-finished)*1000, 3) if finished is not None else None)


def attribution_scope(transcript):
    """Distinguish missing coverage of one voice from possible mixed speech."""
    try:
        note = json.loads(getattr(transcript, 'identity_note', '') or '{}')
    except (TypeError, ValueError):
        return ''
    if not isinstance(note, dict) or note.get('person_scope') != 'unaligned_cloud_span':
        return ''
    single_source = note.get('grouping_basis') in {
        'single_partial_segment', 'provider_single_local_uncertain_prefix', 'provider_single_local_uncertain_span'}
    # Older captures recorded the measured coverage only in this producer's diagnostic.
    if not note.get('grouping_basis'):
        single_source = str(note.get('reason', '')).startswith('单一声音段仅覆盖整句时间范围的')
    if (single_source and not getattr(transcript, 'overlap', False) and not note.get('local_overlap_ranges')
            and not (note.get('provider_evidence') or {}).get('overlap')):
        return 'scene_only'
    return 'unaligned_cloud_span'


def unknown(row, reason, **details):
    return replace(row, track_id=f'unidentified-{row.start_ms}', voiceprint_id='', confidence=None,
                   speaker_cluster_id='', identity_uncertain=True, identity_tentative=False,
                   identity_note=json.dumps({'reason': reason, 'person_scope': 'unaligned_cloud_span', **details}, ensure_ascii=False))


def _attributed(row, segment, text=None, start=None, end=None, words=None):
    return replace(row, text=row.text if text is None else text,
                   start_ms=row.start_ms if start is None else start,
                   end_ms=row.end_ms if end is None else end,
                   words=row.words if words is None else tuple(words),
                   track_id=segment.track_id, overlap=segment.overlap,
                   voiceprint_id=segment.voiceprint_id, confidence=segment.confidence,
                   speaker_cluster_id=segment.speaker_cluster_id,
                   identity_tentative=segment.identity_tentative,
                   identity_uncertain=segment.overlap, identity_note=segment.identity_note)


def _only_separators(text):
    return all(ch.isspace() or unicodedata.category(ch).startswith('P') for ch in text)


def _non_punct_len(text):
    return sum(1 for ch in (text or '') if not ch.isspace() and not unicodedata.category(ch).startswith('P'))


def _all_tiny_unaligned_single_voice(groups, segments, row):
    """True when one non-overlap local voice exists and every unaligned chunk is a short edge/tail fragment."""
    matched_indices = [g[0] for g in groups if g[0] is not None]
    if not matched_indices:
        return False
    # Adjacent words in any None group must stay close to the utterance timeline (<= 650ms step gaps)
    # and each unaligned chunk must be brief (<= 350ms).
    for g_idx, (choice, ws, _, _) in enumerate(groups):
        if choice is not None:
            continue
        if sum(max(0, w.end_ms - w.start_ms) for w in ws) > 350:
            return False
        left_end = groups[g_idx - 1][1][-1].end_ms if g_idx > 0 else ws[0].start_ms
        right_start = groups[g_idx + 1][1][0].start_ms if g_idx + 1 < len(groups) else ws[-1].end_ms
        if max(0, ws[0].start_ms - left_end) > 650 or max(0, right_start - ws[-1].end_ms) > 650:
            return False
    return True


def _weak_lead_in(groups, segments):
    """An anonymous syllable before brief overlap is weak switch evidence."""
    if (len(groups) != 3 or groups[0][0] is None or groups[1][0] is not None
            or groups[2][0] is None):
        return False
    prefix, unclear, body = (g[1] for g in groups)
    lead = segments[groups[0][0]]
    if (lead.voiceprint_id or not lead.speaker_cluster_id
            or prefix[-1].end_ms - prefix[0].start_ms > 250
            or _non_punct_len(''.join(groups[0][2])) > 2
            or body[-1].end_ms - body[0].start_ms < 1000
            or body[0].start_ms - prefix[-1].end_ms > 350):
        return False
    # A punctuation mark may be attached to the following token.
    boundary = ''.join(groups[0][2] + groups[1][2]) + groups[2][2][0]
    return (not any(ch in boundary for ch in '。！？.!?')
            and any(s.overlap and s.start_ms < unclear[-1].end_ms
                    and s.end_ms > unclear[0].start_ms for s in segments))


def align_words(row, segments):
    segments = tuple(segments)
    if not segments:
        return (unknown(row, '没有有效声音分段，不按整段确认单一人物'),)
    if len(segments) == 1 and not segments[0].overlap:
        segment = segments[0]
        covered = max(0, min(segment.end_ms, row.end_ms) - max(segment.start_ms, row.start_ms))
        if covered >= .8 * (row.end_ms - row.start_ms):
            return (_attributed(row, segment),)
    if not row.words:
        if len(segments) == 1:
            if segments[0].overlap:
                return (unknown(row, '声音段存在重叠且缺少可靠字词时间戳，不能将整段归给一个人'),)
            return (unknown(row, f'单一声音段仅覆盖整句时间范围的{covered / max(1, row.end_ms-row.start_ms):.1%}，'
                            '未达80%且缺少可靠字词时间戳，不能确认整句归属', grouping_basis='single_partial_segment'),)
        return (unknown(row, '存在多个声音段但缺少可靠字词时间戳，不能将整段归给一个人'),)
    # Locate provider tokens in the actual transcript, preserving all text and spaces.
    positioned = []
    cursor = 0
    for word in row.words:
        token = word.text.strip()
        index = row.text.find(token, cursor) if token else -1
        if index < 0 or not _only_separators(row.text[cursor:index]):
            return (unknown(row, '字词与正文无法可靠对齐，不按整段确认人物'),)
        end = index + len(token)
        positioned.append((word, row.text[cursor:end]))
        cursor = end
    if not _only_separators(row.text[cursor:]):
        return (unknown(row, '字词没有覆盖完整原话，不按整段确认人物'),)
    # Pre-roll and trailing noise are not votes for a second speaker.
    first, last = positioned[0][0].start_ms, positioned[-1][0].end_ms
    segments = tuple(s for s in segments if s.end_ms > first and s.start_ms < last)
    if not segments:
        return (unknown(row, '声音分段未覆盖实际字词'),)
    groups = []
    for word, text in positioned:
        overlaps = [(max(0, min(word.end_ms, s.end_ms) - max(word.start_ms, s.start_ms)), i)
                    for i, s in enumerate(segments)]
        overlaps.sort(reverse=True)
        duration = word.end_ms - word.start_ms
        best, choice = overlaps[0]
        if (best < .65 * duration or segments[choice].overlap
                or len(overlaps) > 1 and overlaps[1][0] > .2 * duration):
            choice = None
        # Uncertain word boundaries are evidence, not new speakers. Keep adjacent
        # unresolved words together even when the competing segment indices change.
        boundary = (choice,)
        if groups and groups[-1][3] == boundary:
            groups[-1][1].append(word); groups[-1][2].append(text)
        else:
            groups.append((choice, [word], [text], boundary))
    # Local uncertainty/overlap alone is not evidence of a speaker change. If the provider
    # explicitly grouped this utterance as one voice and local evidence contains
    # just one clear voice, keep the provider's original input.
    # Preserve ambiguity/overlap; never extend a partial named match to the whole.
    if (len(groups) == 2 and groups[0][0] is not None and groups[1][0] is None
            and len(segments) == 1 and not (row.overlap or segments[0].overlap)):
        tail = groups[1][1]
        if (0 <= tail[0].start_ms - groups[0][1][-1].end_ms <= 350
                and last - tail[0].start_ms <= 250 and _non_punct_len(''.join(groups[1][2])) <= 2
                and groups[0][1][-1].end_ms - first >= .8 * (last - first)):
            whole = _attributed(row, segments[0])
            try:
                note = json.loads(whole.identity_note or '{}')
            except ValueError:
                note = None
            if not isinstance(note, dict):
                note = {'original': whole.identity_note}
            note['unaligned_tail_ms'] = [tail[0].start_ms, last]
            return (replace(whole, identity_note=json.dumps(note, ensure_ascii=False)),)
    provider = row.track_id.strip()
    local_voices = {s.speaker_cluster_id or s.track_id for s in segments if not s.overlap}
    # Treat only this weak prefix as unassigned, never as part of a
    # recognized person's voice. Retain the original audio and overlap.
    weak_prefix = len(local_voices) == 2 and _weak_lead_in(groups, segments)
    if (provider and provider not in {'unknown', '-1'}
            and not provider.startswith(('unidentified-', 'pending-', 'overlap-'))
            and not row.overlap and (len(local_voices) == 1 or weak_prefix)
            and len(groups) >= 2 and any(g[0] is None for g in groups)):
        uncertain = ([[first, groups[1][1][-1].end_ms]] if weak_prefix else
                     [[g[1][0].start_ms, g[1][-1].end_ms] for g in groups if g[0] is None])
        prefix = weak_prefix or groups[0][0] is None
        note = {'reason': '局部字词本地归属不明，未见明确换人，沿用ASR分组保留原句；不据此确认人物',
                'person_scope': 'unaligned_cloud_span',
                'grouping_basis': ('provider_single_local_uncertain_prefix' if prefix
                                   else 'provider_single_local_uncertain_span'),
                'preserve_utterance': True,
                'local_uncertain_ranges': uncertain,
                **({'local_uncertain_prefix_ms': uncertain[0]} if prefix else {}),
                'local_overlap_ranges': [[s.start_ms, s.end_ms] for s in segments if s.overlap]}
        return (replace(row, voiceprint_id='', confidence=None, speaker_cluster_id='',
                        identity_uncertain=True, identity_tentative=False,
                        overlap=any(s.overlap for s in segments),
                        identity_note=json.dumps(note, ensure_ascii=False)),)
    # Also keep one non-overlap utterance intact when the provider gave no speaker ID and the only
    # unaligned gaps are tiny (<=350ms) VAD-edge/tail fragments near one clean local voice.
    if (not row.overlap and not any(s.overlap for s in segments)
            and len(local_voices) == 1 and len(groups) >= 2 and any(g[0] is None for g in groups)
            and _all_tiny_unaligned_single_voice(groups, segments, row)):
        word_total = sum(max(0, w.end_ms - w.start_ms) for _, ws, _, _ in groups for w in ws)
        matched_dur = sum(max(0, w.end_ms - w.start_ms) for g in groups if g[0] is not None for w in g[1])
        main_seg = segments[next(g[0] for g in groups if g[0] is not None)]
        if matched_dur >= .65 * max(1, word_total):
            return (_attributed(row, main_seg),)
        return (unknown(row, '单一声音段仅覆盖部分字词，尾部/边缘短字未完整对齐，保留整句不拆分',
                        grouping_basis='single_partial_segment'),)
    result = []
    for choice, words, texts, boundary in groups:
        text = ''.join(texts)
        base = replace(row, text=text, start_ms=words[0].start_ms, end_ms=words[-1].end_ms, words=tuple(words))
        result.append(unknown(base, '换人边界或重叠字词归属不明') if choice is None else _attributed(base, segments[choice]))
    if result:
        result[-1] = replace(result[-1], text=result[-1].text + row.text[cursor:])
    joined = []
    for part in result:
        previous = joined[-1] if joined else None
        key = part.speaker_cluster_id or part.track_id
        prev_key = (previous.speaker_cluster_id or previous.track_id) if previous else ''
        both_non_overlap = previous and not part.overlap and not previous.overlap
        same_track_join = (
            both_non_overlap and key and key == prev_key
            and not key.startswith(('unidentified-', 'overlap-'))
            and 0 <= part.start_ms - previous.end_ms <= 1500
        )
        # Never split adjacent tiny non-overlap unattributed fragments (e.g. "你" 79ms + "认识。" 81ms).
        tiny_prev = bool(previous and (previous.end_ms - previous.start_ms <= 250 or _non_punct_len(previous.text) <= 2))
        tiny_part = (part.end_ms - part.start_ms <= 250 or _non_punct_len(part.text) <= 2)
        different_clusters = (
            bool(previous and previous.speaker_cluster_id and part.speaker_cluster_id
                 and previous.speaker_cluster_id != part.speaker_cluster_id)
        )
        tiny_unattributed_join = (
            both_non_overlap
            and not previous.voiceprint_id and not part.voiceprint_id
            and not different_clusters
            and (previous.track_id.startswith('unidentified-') or part.track_id.startswith('unidentified-'))
            and (tiny_prev or tiny_part)
            and 0 <= part.start_ms - previous.end_ms <= 500
        )
        if same_track_join:
            identity_same = previous.voiceprint_id == part.voiceprint_id
            joined[-1] = replace(previous, text=previous.text+part.text,
                end_ms=part.end_ms, words=previous.words+part.words,
                voiceprint_id=previous.voiceprint_id if identity_same else '',
                confidence=previous.confidence if identity_same else None,
                identity_uncertain=previous.identity_uncertain or part.identity_uncertain or not identity_same)
        elif tiny_unattributed_join:
            joined[-1] = replace(previous, text=previous.text+part.text,
                end_ms=part.end_ms, words=previous.words+part.words,
                track_id=part.track_id if previous.track_id.startswith('unidentified-') else previous.track_id,
                speaker_cluster_id=previous.speaker_cluster_id or part.speaker_cluster_id,
                voiceprint_id='', confidence=None, identity_uncertain=True)
        else:
            joined.append(part)
    return tuple(joined)


class CloudSpeakerAlignment:
    def __init__(self, audio, analyzer, *, segments=None):
        self.audio, self.analyzer = audio, analyzer
        self.segment_source = segments
        self.children = {}

    def _with_short_edges(self, row, segments):
        """Use original edge audio for one voice, never repeat or bridge speakers."""
        segments = tuple(segments)
        if len(segments) != 1 or row.overlap or segments[0].overlap:
            return segments, False
        segment = segments[0]
        covered = max(0, min(segment.end_ms, row.end_ms)-max(segment.start_ms, row.start_ms))
        if not (covered >= 1000 and covered < .8*(row.end_ms-row.start_ms)
                and 0 <= segment.start_ms-row.start_ms <= 300
                and 0 <= row.end_ms-segment.end_ms <= 300):
            return segments, False
        pcm = self.audio.segment(row.start_ms, row.end_ms)
        if pcm is None or len(pcm) != (row.end_ms-row.start_ms)*32:
            return segments, False
        import numpy as np
        return (replace(segment, samples=np.frombuffer(pcm, dtype='<i2').astype('float32')/32768,
                        start_ms=row.start_ms, end_ms=row.end_ms, voiceprint_id='', confidence=None,
                        identity_note='', identity_tentative=False),), True

    def _short_voice_match(self, row, segments):
        """A short final can use wider evidence only for a confirmed voiceprint."""
        context = getattr(self.segment_source, 'short_voice_context', None)
        if (not context or getattr(self.analyzer, 'speakers', None) is None
                or not segments or not row.words or row.overlap or row.identity_uncertain
                or row.audio_kind != 'original' or row.end_ms - row.start_ms > 6000
                or any(s.overlap or s.voiceprint_id or s.end_ms - s.start_ms >= 1500 for s in segments)
                or len({s.track_id for s in segments}) != 1 or not segments[0].track_id):
            return None
        # Validate all words, including punctuation and any untranscribed prefix,
        # before using a single voice to represent the whole sentence.
        cursor, last = 0, row.start_ms
        for word in row.words:
            token = word.text.strip()
            index = row.text.find(token, cursor) if token else -1
            if (index < 0 or not _only_separators(row.text[cursor:index])
                    or not last <= word.start_ms < word.end_ms <= row.end_ms):
                return None
            cursor, last = index + len(token), word.end_ms
        if not _only_separators(row.text[cursor:]):
            return None
        first = row.words[0].start_ms
        fragmented = len(segments) > 1 or first < segments[0].start_ms or last > segments[0].end_ms
        if fragmented:
            # A single provider grouping is only permission to check, never
            # speaker evidence. Keep ambiguous splits and long pauses intact.
            initial = align_words(row, segments)
            if (row.end_ms - row.start_ms < 1500 or len(initial) != 1
                    or attribution_scope(initial[0]) != 'scene_only'
                    or sum(s.end_ms - s.start_ms for s in segments) < 1000
                    or any(not 0 <= b.start_ms - a.end_ms <= 300 for a, b in zip(segments, segments[1:]))):
                return None
        with phase('short_voice_context_ms'):
            sample = context(row.start_ms, row.end_ms, segments[0].track_id, fragmented=fragmented)
        if sample is None or sample.start_ms > first or sample.end_ms < last:
            return None
        if any(min(sample.end_ms, s.end_ms) - max(sample.start_ms, s.start_ms)
               < .65 * (s.end_ms - s.start_ms) for s in segments):
            return None  # the new window must still support the original clear speech
        match, = self.analyzer.identify_segments((sample,), exact_only=True)
        # The rolling worker may have observed a switch while the voiceprint ran.
        confirmed = bool(match.voiceprint_id and not match.identity_tentative and not match.overlap
                         and self.segment_source.supports_single_track(
                             min(row.start_ms, sample.start_ms), max(row.end_ms, sample.end_ms), sample.track_id))
        report_safely(getattr(self.segment_source, 'report', None), 'voice_input_stage', {
            'stage': 'short_voice_context', 'source_start_ms': row.start_ms, 'source_end_ms': row.end_ms,
            'sample_start_ms': sample.start_ms, 'sample_end_ms': sample.end_ms,
            'basis': 'contextual_segmentation' if fragmented else 'continuous_voice',
            'status': 'confirmed' if confirmed else 'unconfirmed'})
        return _attributed(row, match) if confirmed else None

    def process(self, row):
        if not row.final:
            return (row,)
        if row.replaces:
            ranges = tuple(child for source in row.replaces for child in self.children.get(source, (source,)))
            return (unknown(replace(row, replaces=ranges), '云端整体修订，沿用原分段归属或保留跨人修订缺口'),)
        if self.segment_source is not None:
            segments = self.segment_source.for_range(row.start_ms, row.end_ms)
            try:
                match = self._short_voice_match(row, segments)
                if match is not None:
                    return (match,)
            except Exception as exc:
                # The optional check must never discard the original alignment.
                report_safely(getattr(self.segment_source, 'report', None), 'voice_input_stage', {
                    'stage': 'short_voice_context', 'source_start_ms': row.start_ms,
                    'source_end_ms': row.end_ms, 'status': 'failed', 'error_type': type(exc).__name__})
            segments, padded = self._with_short_edges(row, segments)
            segments = self.analyzer.identify_segments(segments)
            with phase('word_alignment_ms'):
                return align_words(row, segments)
        with phase('audio_read_ms'):
            pcm = self.audio.segment(row.start_ms, row.end_ms)
        if pcm is None:
            return (unknown(row, '原音频未完整保留，不能确认整段为同一人'),)
        import numpy as np
        with phase('pcm_convert_ms'):
            samples = np.frombuffer(pcm, dtype='<i2').astype('float32') / 32768
        segments = self.analyzer.analyze(samples, row.start_ms)
        segments, padded = self._with_short_edges(row, segments)
        if padded:
            segments = self.analyzer.identify_segments(segments)
        with phase('word_alignment_ms'):
            return align_words(row, segments)

    def remember(self, row, result):
        # Record only parts actually delivered.
        self.children[(row.start_ms, row.end_ms)] = tuple((r.start_ms, r.end_ms) for r in result)
        while len(self.children) > 128:
            self.children.pop(next(iter(self.children)))
