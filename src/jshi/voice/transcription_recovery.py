"""Bounded independent recognition after acoustic boundaries, never a duration cutoff."""
import asyncio
from .audio_buffer import read_segment
from collections import deque
from dataclasses import dataclass, field, replace
from time import monotonic
from uuid import uuid4
from .timing import async_lock, report_safely


async def recognize_span(config, http, cloud, pcm, offset_ms, *, report=None):
    from .streaming_asr import open_stream
    started = monotonic()
    request_id = uuid4().hex
    def trace(stage, **values):
        report_safely(report, 'recovery_asr_timing', {'request_id': request_id,
            'start_ms':offset_ms, 'end_ms':offset_ms+len(pcm)//32, 'stage':stage,
            'elapsed_ms':round((monotonic()-started)*1000,3), **values})
    trace('connecting')
    try:
        session = await open_stream(replace(config, identity_mode='diarization'), http, cloud)
        if hasattr(session, 'report'):
            session.report = lambda event, payload: report_safely(report, event, {
                **payload, 'source': 'recovery', 'request_id': request_id, 'offset_ms': offset_ms})
    except BaseException as exc:
        trace('connect_failed', error_type=type(exc).__name__)
        raise
    trace('connected')
    async def sender():
        for offset in range(0, len(pcm), 6400):
            await session.send_audio(pcm[offset:offset+6400])
        await session.finish()
        trace('audio_sent')
    task = asyncio.create_task(sender())
    results = {}
    try:
        async with asyncio.timeout(15):
            first = True
            async for rows, final in session.results():
                if first:
                    trace('first_result', rows=len(rows), stream_final=final)
                    first = False
                for row in rows:
                    if row.final:
                        trace('final_text', text_chars=len(row.text))
                        results[row.start_ms, row.end_ms] = replace(row,
                            start_ms=row.start_ms+offset_ms, end_ms=row.end_ms+offset_ms,
                            words=tuple(replace(w, start_ms=w.start_ms+offset_ms,
                                               end_ms=w.end_ms+offset_ms) for w in row.words), replaces=())
                if final:
                    trace('stream_final')
                    break
            await task
        trace('finished', result_count=len(results))
        return tuple(results[k] for k in sorted(results))
    except BaseException as exc:
        trace('failed', error_type=type(exc).__name__)
        raise
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await session.close()
        trace('closed')


@dataclass
class _PendingSpeech:
    scope: tuple
    started: float = field(default_factory=monotonic)
    resolved: asyncio.Event = field(default_factory=asyncio.Event)
    retry: bool = False


class RecoveryIntake:
    ready_gap_ms = 300  # silence after a segment before it counts as ended
    # Each extra recognition is a new billed provider stream; partial words cost nothing.
    max_recognitions_per_minute = 20

    def __init__(self, audio, recognize, deliver, report, *, identity=None, phone_echo=None, render_dominates=None):
        self.audio, self.recognize, self.deliver, self.report = audio, recognize, deliver, report
        self.identity = identity
        self.phone_echo = phone_echo
        self.render_dominates = render_dominates
        self.playback_holds = deque(maxlen=64)
        self.covered = deque(maxlen=256)
        # Complete final sentences own their provider audio envelope even when
        # speaker alignment narrows the visible word bounds. Recovery alone uses
        # these scopes; they must not hide later main-stream text revisions.
        self.final_scopes = deque(maxlen=256)
        self.preliminary_spans = set()
        self.events = {}  # stable early input -> acoustic scope and later source packets
        self.attempted = deque(maxlen=256)
        self.failed_attempts = {}
        self.interim = deque(maxlen=8)
        self._partial_span = None
        self.recognized_at = deque()
        # Quota denials never used the provider, so they are not failed attempts.
        self._quota_holds = {}  # acoustic bounds -> last trigger
        self._quota_suppressed = 0
        self.pending = deque()
        self.pending_at = {}
        self._previous_tail = None
        self._pending_speech = None
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.closed = False
        self.task = asyncio.create_task(self._run())

    def covered_span(self, start, end):
        cursor = start
        for a,b in sorted(self.covered):
            # Edge tolerance may bridge jitter *inside* this span. The next
            # speaker's audio cannot own an entire short word just before it.
            if a >= end or a > cursor+100:
                break
            if b > cursor:
                cursor = b
        return end > start and cursor >= end-min(20, (end-start)*.1)

    def covered_fraction(self, start, end):
        if end <= start:
            return 0.0
        merged = []
        for a, b in sorted(self.covered):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        return sum(max(0, min(b, end)-max(a, start)) for a, b in merged) / (end-start)

    def final_owns(self, start, end):
        return end > start and any(a <= start and end <= b for a, b in self.final_scopes)

    def claim_playback_echo(self, start, end):
        """Block later speculative ASR of just this echo, never a main-stream correction."""
        if end <= start or self.covered_fraction(start, end) > 0:
            return False
        self.final_scopes.append((start, end))
        return True

    def note_interim(self, transcript):
        """Keep the latest word-timed partial text from the main stream."""
        if transcript.final:
            return
        # Timing alone can defer a speculative cut, never supply final text.
        self._partial_span = None if transcript.overlap else (transcript.start_ms, transcript.end_ms)
        if not transcript.words:
            return
        for old in list(self.interim):
            if old.start_ms == transcript.start_ms:
                self.interim.remove(old)
        self.interim.append(transcript)

    def from_interim(self, segment):
        """Words the main stream already returned for this span; no extra recognition call."""
        span = segment.end_ms - segment.start_ms
        for row in reversed(self.interim):
            words = [w for w in row.words if segment.start_ms <= (w.start_ms+w.end_ms)/2 <= segment.end_ms]
            text = ''.join(w.text for w in words)
            if (not words or not any(ch.isalnum() for ch in text)
                    or words[-1].end_ms - words[0].start_ms < .6*span):
                continue
            return (replace(row, text=text, start_ms=words[0].start_ms, end_ms=words[-1].end_ms,
                            words=tuple(words), final=True, replaces=()),)
        return ()

    def _boundary_age_ms(self, segment):
        from time import time
        receipt = (self.audio.receipt_timing(segment.start_ms, segment.end_ms)
                   if hasattr(self.audio, 'receipt_timing') else {})
        at = receipt.get('audio_end_received_at_ms')
        return round(time()*1000 - at) if at is not None else None

    async def offer_endpoint(self, timeline, start_ms, end_ms):
        """Recheck just the last closed speaker segment on a matching local pause.

        The two local detectors have different frame grids. Require both ends
        to agree, a measured quiet tail inside the speaker window, and the
        usual silence after *both* ends. Never cut a segment at a VAD edge.
        """
        if self.closed or self.pending or end_ms <= start_ms:
            return
        captured = timeline.end_ms
        analyzed = timeline.last_bounds[1]
        if captured - end_ms < self.ready_gap_ms or captured - analyzed >= timeline.step_ms:
            return
        # Keep a guard on both edges. A second speaker ending just before
        # the local start must not be stitched into a slightly longer segment.
        margin_ms = 120
        parts = [s for s in timeline.segments if s.end_ms > start_ms - margin_ms]
        if len(parts) != 1:
            return
        s = parts[0]
        if (s.overlap or not s.speaker_cluster_id
                or abs(s.start_ms - start_ms) > margin_ms or abs(s.end_ms - end_ms) > margin_ms
                or analyzed - max(s.end_ms, end_ms) < 60):
            return

        def still_single_speaker():
            # The rolling analysis can split or relabel this span during ASR.
            current = [p for p in timeline.segments
                       if p.end_ms > start_ms - margin_ms and p.start_ms < end_ms + margin_ms]
            return (len(current) == 1 and not current[0].overlap
                    and current[0].speaker_cluster_id == s.speaker_cluster_id
                    and abs(current[0].start_ms - start_ms) <= margin_ms
                    and abs(current[0].end_ms - end_ms) <= margin_ms)

        # A partial correction, an in-progress main result or a possibly
        # overlapping source belongs to normal reconciliation, never a shortcut.
        if not self._endpoint_busy(s.start_ms, s.end_ms):
            await self._offer_uncovered(s, captured, endpoint_check=still_single_speaker)

    def _endpoint_busy(self, start, end, *, result=None):
        if any(a < end and b > start
               for a, b in (*self.covered, *self.final_scopes, *(e['bounds'] for e in self.events.values()))):
            return True
        partials = [r for r in self.interim if r.start_ms < end and r.end_ms > start]
        if result is None or len(partials) != 1:
            return bool(partials)
        # A short preview may arrive while the independent final is in flight.
        # Its words are never used as the answer. Evidence of a longer or
        # overlapping utterance invalidates this early cut, even after matching.
        r = partials[0]
        return (r.overlap or r.start_ms < start or r.end_ms > end
                or r.words[0].start_ms < result.start_ms or r.words[-1].end_ms > result.end_ms)

    def _stable_tail(self, segments, end):
        """Two windows agree on the onset of an isolated, sustained speaker."""
        previous, self._previous_tail = self._previous_tail, None
        if not segments:
            return None, None
        s = segments[-1]
        gap = end - s.end_ms
        if (not s.speaker_cluster_id or s.overlap or gap < 0 or gap > 1800
                or s.end_ms - s.start_ms < 400
                or any(x.end_ms > s.start_ms - 120 for x in segments[:-1])):
            return None, None
        # Repeating the same closed span in overlapping windows is not
        # independent evidence. Follow the same onset from an active window.
        linked = (previous is not None and previous[0] == s.speaker_cluster_id
                  and abs(previous[1] - s.start_ms) <= 120 and s.end_ms >= previous[2] - 120
                  and previous[4])
        self._previous_tail = (s.speaker_cluster_id, s.start_ms, s.end_ms, gap, gap < 120 or linked)
        if (not linked or s.end_ms - s.start_ms < 800
                or self._endpoint_busy(s.start_ms, s.end_ms)
                or self.render_dominates and self.render_dominates(s.start_ms, s.end_ms)):
            return None, None
        if 120 <= gap < self.ready_gap_ms and previous[3] < 120:
            # Confirm the original quiet gap on a fresh window. Never cut or
            # shorten the speech based on the preliminary estimate.
            return None, s.end_ms + self.ready_gap_ms + 20
        return s, None

    def pending_after(self, source_end_ms):
        guard = self._pending_speech
        if (guard and not guard.resolved.is_set() and guard.scope[0] >= source_end_ms + 120
                and not self.closed and not self.final_owns(*guard.scope)):
            return guard

    def _partial_crosses_overlap(self, segment, segments, end):
        """Let the live stream finish a short, ambiguous local boundary.

        A rolling window can label both sides of a brief overlap as two
        completed speakers, even as the same timed partial keeps growing.
        Limit deferral by audio time so a stalled stream still gets recovery.
        """
        if (not self._partial_span or segment.voiceprint_id or segment.end_ms - segment.start_ms > 1000
                or not self.ready_gap_ms <= end - segment.end_ms <= 2500):
            return False
        start_ms, end_ms = self._partial_span
        if (end - end_ms > 700 or start_ms > segment.start_ms + 100
                or end_ms < segment.end_ms - 100):
            return False
        return any(s.overlap and (s.start_ms == segment.end_ms or s.end_ms == segment.start_ms)
                   and start_ms < s.start_ms and end_ms > s.end_ms for s in segments)

    async def offer(self, segments, start, end):
        if self.closed:
            return
        stable, recheck = self._stable_tail(segments, end)
        old = self._pending_speech
        if self._quota_holds:
            self._quota_holds = {k:v for k,v in self._quota_holds.items() if k[1] > start}
        for s in segments:
            # Shared segmentation retains older windows for final alignment.
            # Its moving left edge must not turn old audio into new requests.
            # A long utterance ending in this window keeps its original onset.
            if s.end_ms <= start or s.start_ms >= end:
                continue
            # Overlap detection cannot recover a second transcript without separation.
            if s.overlap or s.end_ms-s.start_ms < 160:
                continue
            if self._partial_crosses_overlap(s, segments, end):
                report_safely(self.report, 'recovery_work_timing', {
                    'stage':'partial_across_overlap', 'start_ms':s.start_ms, 'end_ms':s.end_ms})
                continue
            # A rolling window is not a new utterance. Remove already submitted
            # acoustic scopes, including their uncertain word-time edges.
            scopes = sorted([*self.covered, *self.final_scopes, *(e['bounds'] for e in self.events.values())])
            cursor = s.start_ms
            gaps = []
            for a, b in scopes:
                if b <= cursor or a >= s.end_ms:
                    continue
                if a > cursor:
                    gaps.append((cursor, min(a, s.end_ms)))
                cursor = max(cursor, b)
            if cursor < s.end_ms:
                gaps.append((cursor, s.end_ms))
            for a, b in gaps:
                if b <= start:
                    continue
                queued = await self._offer_uncovered(replace(s, start_ms=a, end_ms=b,
                    samples=s.samples[(a-s.start_ms)*16:(b-s.start_ms)*16]), end)
                if queued and stable is s and (a, b) == (s.start_ms, s.end_ms):
                    if (old and old.retry and abs(old.scope[0] - a) <= 120
                            and abs(old.scope[1] - b) <= 120):
                        old.scope = (a, b)
                        old.retry = False
                    else:
                        if old:
                            old.resolved.set()
                        self._pending_speech = _PendingSpeech((a, b))
        if old and old.retry:
            # No corroborating segment on the next scan. Don't hold a reply
            # for noise, a disappearing speaker or already covered audio.
            old.resolved.set()
        return recheck

    def _quota_full(self, now):
        while self.recognized_at and now - self.recognized_at[0] > 60:
            self.recognized_at.popleft()
        return len(self.recognized_at) >= self.max_recognitions_per_minute

    def _quota_scope(self, segment):
        start, end = segment.start_ms, segment.end_ms
        return next(((a,b) for a,b in self._quota_holds if a < end and b > start
                     and abs(a-start) <= 300 and abs(b-end) <= 300), None)

    def _report_suppressed(self):
        if self._quota_suppressed:
            report_safely(self.report, 'recovery_work_timing', {
                'stage':'quota_suppressed', 'submitted':False, 'count':self._quota_suppressed})
            self._quota_suppressed = 0

    async def _offer_uncovered(self, s, end, *, endpoint_check=None):
        if s.end_ms-s.start_ms < 160:
            return
        if (s.start_ms,s.end_ms) in self.playback_holds:
            return
        # Six seconds only prewarms identity. Ongoing speech does not create
        # an ASR request or a formal JEV input merely because time has elapsed.
        ready = end-s.end_ms >= self.ready_gap_ms
        if not ready or self.covered_span(s.start_ms, s.end_ms) or self.final_owns(s.start_ms, s.end_ms):
            return
        if any(max(0,min(s.end_ms,b)-max(s.start_ms,a)) >= .7*(s.end_ms-s.start_ms)
               for a,b in self.attempted):
            return
        # Slightly jittered endpoints are the same failed acoustic attempt,
        # not permission for a fresh cloud request every second. A substantially
        # shorter, newly closed segment is different evidence and may proceed.
        failures = [v for (a,b),v in self.failed_attempts.items()
                    if abs(a-s.start_ms) <= 300 and abs(b-s.end_ms) <= 300]
        if failures and (sum(v[1] for v in failures) >= 2
                         or any(monotonic()-v[0] < (v[2] if len(v)>2 else 2) for v in failures)):
            return
        if self._quota_holds and self._quota_full(monotonic()):
            held = self._quota_scope(s)
            # Always allow the first regular pass after an early endpoint and
            # any newly available timed words, which need no provider quota.
            if (held and (endpoint_check or self._quota_holds[held] == 'rolling')
                    and (endpoint_check or not self.from_interim(s))):
                self._quota_suppressed += 1
                return
        if len(self.pending) >= 8:
            self.report('recovery_backlog', {'start_ms': s.start_ms, 'end_ms': s.end_ms})
            return
        self.attempted.append((s.start_ms, s.end_ms))
        self.pending_at[s.start_ms,s.end_ms] = (monotonic(), endpoint_check)
        report_safely(self.report, 'recovery_work_timing', {'stage':'queued',
            'start_ms':s.start_ms,'end_ms':s.end_ms,'pending_ahead':len(self.pending),
            'trigger':'local_endpoint' if endpoint_check else 'rolling',
            'boundary_age_ms':self._boundary_age_ms(s)})
        self.pending.append(s)
        self.wake.set()
        return True

    def _reconcile_source(self, source, rows):
        """Use the original final packet before its speaker/word fragments.

        Only the same acoustic event can revise an early input. Equal words in
        later audio never suffice. Final prefix packets are retained until the
        whole early event is covered, rather than emitted as fresh utterances.
        """
        if not source.words or source.overlap:
            return rows
        candidates = [(iid, e) for iid, e in self.events.items()
                      if e['bounds'][0] < source.end_ms and e['bounds'][1] > source.start_ms]
        # Alignment has already preserved the provider's sentence. Reconciliation
        # must not split it again at individual word midpoints. The tolerance is
        # only for associating inputs, never for confirming a person's identity.
        import json
        merged, remaining, covered_words = [], [], {}
        for whole in rows:
            try:
                note = json.loads(whole.identity_note or '{}')
            except (ValueError, TypeError):
                note = {}
            matches = [(iid,e) for iid,e in candidates
                       if e['bounds'][0] < whole.end_ms and e['bounds'][1] > whole.start_ms]
            voices = {e['row'].speaker_cluster_id or e['row'].track_id for _,e in matches}
            preserve = isinstance(note,dict) and note.get('preserve_utterance')
            sound = whole.speaker_cluster_id or whole.track_id
            aligned_same_voice = bool(sound and voices == {sound} and not whole.overlap)
            if (matches and whole.words and len(voices)==1
                    and (preserve or aligned_same_voice and (len(matches)>1 or matches[0][1].get('whole_signature')))
                    and all(whole.start_ms-150 <= e['row'].start_ms
                            and e['row'].end_ms <= whole.end_ms+150 for _,e in matches)):
                matches.sort(key=lambda pair: pair[1]['bounds'][0])
                iid, first = matches[0]
                signature = (whole.text, whole.words)
                for w in whole.words:
                    covered_words[(w.start_ms,w.end_ms,w.text)] = iid
                matched_ids = {key for key,_ in matches}
                candidates = [(key,e) for key,e in candidates if key not in matched_ids]
                if first.get('whole_signature') == signature:
                    continue
                revision = replace(whole, input_id=iid,
                    replaces=tuple((e['row'].start_ms,e['row'].end_ms) for _,e in matches),
                    replaces_input_ids=tuple(key for key,_ in matches))
                for key,_ in matches:
                    self.events.pop(key, None)
                self.events[iid] = {'row':revision, 'bounds':(whole.start_ms,whole.end_ms),
                                    'finals':{}, 'whole_signature':signature}
                self.report('recovery_whole_revision', {'input_id':iid,
                    'replaced_inputs':len(matches), 'source_start_ms':source.start_ms,
                    'source_end_ms':source.end_ms, 'basis':'alignment_preserved_utterance' if preserve else 'same_acoustic_speaker'})
                merged.append(revision)
            else:
                remaining.append(whole)
        rows = tuple(remaining)
        owned = dict(covered_words)
        for word in source.words:
            middle = (word.start_ms+word.end_ms)/2
            matches = [(iid, e) for iid, e in candidates if e['bounds'][0] <= middle < e['bounds'][1]]
            if len(matches) == 1:
                owned[(word.start_ms, word.end_ms, word.text)] = matches[0][0]
        if not owned:
            return rows
        ready = list(merged)
        for iid, event in candidates:
            words = tuple(w for w in source.words if owned.get((w.start_ms,w.end_ms,w.text)) == iid)
            if not words:
                continue
            a, b = event['bounds']
            # Preserve punctuation when the whole source belongs to this event.
            text = source.text if len(words) == len(source.words) else ''.join(w.text for w in words)
            packet = replace(source, text=text, words=words,
                             start_ms=words[0].start_ms, end_ms=words[-1].end_ms)
            key = (max(a,source.start_ms), min(b,source.end_ms))
            for old in list(event['finals']):
                if key[0] <= old[0] and key[1] >= old[1]:
                    del event['finals'][old]
            event['finals'][key] = packet
            spans = sorted(event['finals'])
            gaps = sum(max(0, right[0]-left[1]) for left,right in zip(spans,spans[1:]))
            if spans[0][0] > a+80 or spans[-1][1] < b-80 or gaps > min(1200,(b-a)*.2):
                continue
            finals = [event['finals'][span] for span in spans]
            final_words = tuple(w for p in finals for w in p.words)
            final_text = ''.join(p.text for p in finals)
            signature = (final_text, final_words)
            if event.get('signature') == signature:
                continue
            event['signature'] = signature
            previous = event['row']
            if previous.text == final_text and previous.words == final_words:
                continue
            # Keep the event's prior identity. A later packet's different voice
            # label is evidence to review, not authority to rename the speaker.
            revision = replace(previous, text=final_text, words=final_words,
                start_ms=min(p.start_ms for p in finals), end_ms=max(p.end_ms for p in finals),
                final=True, replaces=((previous.start_ms,previous.end_ms),),
                replaces_input_ids=(iid,))
            event['row'] = revision
            ready.append(revision)
            self.report('recovery_event_revision', {'input_id':iid,
                'source_start_ms':source.start_ms,'source_end_ms':source.end_ms,
                'final_packets':len(finals),'text_changed':previous.text != final_text})
        # Preserve genuinely new words from the same packet (for example B after A).
        for row in rows:
            if not row.words:
                if not any(a <= row.start_ms and b >= row.end_ms for _,e in candidates for a,b in [e['bounds']]):
                    ready.append(row)
                continue
            fresh = []
            for word in (*row.words, None):
                if word is not None and (word.start_ms,word.end_ms,word.text) not in owned:
                    fresh.append(word)
                elif fresh:
                    ready.append(replace(row, text=''.join(w.text for w in fresh), words=tuple(fresh),
                        start_ms=fresh[0].start_ms,end_ms=fresh[-1].end_ms))
                    fresh=[]
        return tuple(ready)

    async def publish(self, rows, *, preliminary=False, source=None, source_span=None, endpoint_check=None, **arrival):
        """Late full-stream packets reconcile against already delivered audio."""
        async with async_lock(self.lock, self.report, 'reconcile_lock_wait', preliminary=preliminary):
            # The main stream may have advanced during recognition, speaker
            # matching or this lock wait. Recheck before claiming any audio.
            if endpoint_check and rows and (not endpoint_check() or self._endpoint_busy(*source_span, result=rows[0])):
                report_safely(self.report, 'recovery_work_timing', {
                    'stage':'endpoint_superseded', 'start_ms':source_span[0], 'end_ms':source_span[1]})
                return False
            if preliminary and source_span and self.final_owns(*source_span):
                # The final may arrive while the recovery request is in flight.
                self.report('recovery_final_owned', {'start_ms': source_span[0], 'end_ms': source_span[1]})
                return
            superseded_by_later_final = (
                preliminary and source_span and not endpoint_check
                and any(
                    span not in self.preliminary_spans and span[0] >= source_span[1]
                    for span in self.covered
                )
            )
            if superseded_by_later_final:
                rows = tuple(
                    replace(r, audio_kind='revision_context')
                    if not r.overlap and r.audio_kind == 'original' else r
                    for r in rows
                )
                self.report('recovery_superseded_by_later_final', {
                    'start_ms': source_span[0], 'end_ms': source_span[1],
                })
            complete_source = False
            if not preliminary and source is not None and source.final and not source.overlap:
                import re
                normalized = lambda text: ''.join(re.findall(r'\w', text)).casefold()
                complete_source = bool(normalized(source.text)) and (
                    normalized(''.join(r.text for r in rows)) == normalized(source.text)
                    and all(r.audio_kind != 'revision_context' and not r.overlap for r in rows))
            if not preliminary and source is not None:
                rows = self._reconcile_source(source, rows)
            previous_coverage = tuple(self.covered)
            ready = []
            for row in rows:
                if row.replaces_input_ids:
                    ready.append(row)
                    continue
                overlapping = [(a,b) for a,b in self.covered
                               if min(b,row.end_ms) > max(a,row.start_ms)]
                if preliminary and overlapping:
                    # A second short-context decode must not overwrite or crop a
                    # transcript already delivered from this audio.
                    # The main final may have narrower word times than the
                    # acoustic request. A matching decode still accounts for
                    # its full audio; otherwise its tail is decoded yet again.
                    import re
                    normalized = lambda text: ''.join(re.findall(r'\w', text)).casefold()
                    matches = [e for e in self.events.values()
                               if min(e['bounds'][1],row.end_ms) > max(e['bounds'][0],row.start_ms)]
                    if (source_span and len(matches) == 1 and normalized(row.text)
                            and normalized(row.text) == normalized(matches[0]['row'].text)
                            and not row.overlap and not matches[0]['row'].overlap):
                        event = matches[0]
                        event['bounds'] = (min(event['bounds'][0],source_span[0]),
                                           max(event['bounds'][1],source_span[1]))
                        self.report('recovery_same_audio_scope', {
                            'input_id':event['row'].input_id,
                            'start_ms':source_span[0], 'end_ms':source_span[1]})
                    continue
                contained = [(a,b) for a,b in overlapping
                             if row.start_ms <= a+80 and row.end_ms >= b-80]
                prior = [e['row'] for e in self.events.values()
                         if e['bounds'][0] < row.end_ms and e['bounds'][1] > row.start_ms]
                voices = {p.speaker_cluster_id or p.track_id for p in prior}
                if not preliminary and not row.words and len(voices) > 1 and contained:
                    # A whole packet spanning multiple early voices is only
                    # context. The host cannot align it to either person; it
                    # must not consume the unheard tail before recovery arrives.
                    ready.append(replace(row, replaces=tuple(contained), audio_kind='revision_context'))
                    self.report('recovery_cross_voice_context', {'start_ms':row.start_ms,
                        'end_ms':row.end_ms,'previous_parts':len(prior),'coverage_committed':False})
                    continue
                if (not preliminary and overlapping and len(contained) == len(overlapping)
                        and all(span in self.preliminary_spans for span in overlapping)):
                    # Final text owns the entire old span: replace text as a unit.
                    # Independent recognizers do not share identical word clocks.
                    ready.append(replace(row, replaces=tuple(contained)))
                    continue
                matches = [(a,b) for a,b in self.covered
                           if max(0,min(b,row.end_ms)-max(a,row.start_ms)) >= .8*(b-a)]
                if self.covered_span(row.start_ms, row.end_ms):
                    if matches:
                        ready.append(replace(row, replaces=tuple(matches)))
                    continue
                if overlapping and row.words:
                    # Keep novel words only; covered material is already in the same scene.
                    groups, fresh = [], []
                    for word in row.words:
                        # Recognizers disagree on word edges; a mostly covered word was already said.
                        if self.covered_fraction(word.start_ms,word.end_ms) >= .5:
                            if fresh:
                                groups.append(fresh)
                                fresh = []
                        else:
                            fresh.append(word)
                    if fresh:
                        groups.append(fresh)
                    for group in groups:
                        part = replace(row, text=''.join(w.text for w in group),
                            start_ms=group[0].start_ms,end_ms=group[-1].end_ms,words=tuple(group))
                        ready.append(part)
                        self.covered.append((part.start_ms,part.end_ms))
                    continue
                elif overlapping:
                    self.report('recovery_unaligned_revision', {'start_ms':row.start_ms,
                        'end_ms':row.end_ms, 'text':row.text})
                    # Preserve novel content without pretending it belongs to A or B.
                    # This is explicit revision context, not a second occurrence of A.
                    from .cloud_alignment import unknown
                    ready.append(replace(unknown(row,
                        '整体转写包含此前已处理音频及新增内容，缺少字词时间；作为待对齐补充，不当作再次说过'),
                        audio_kind='revision_context'))
                    continue
                ready.append(row)
                self.covered.append((row.start_ms,row.end_ms))
            if ready:
                from .utterance_organizer import coalesce_rows
                ready = coalesce_rows(ready)
                ready = [replace(r,input_id=r.input_id or uuid4().hex) for r in ready]
                self.covered = deque(previous_coverage, maxlen=256)
                for part in ready:
                    if part.audio_kind == 'revision_context':
                        continue  # Context is not a delivered, aligned transcript.
                    for old in part.replaces:
                        if old in self.covered:
                            self.covered.remove(old)
                        self.preliminary_spans.discard(old)
                    self.covered.append((part.start_ms,part.end_ms))
                    if preliminary:
                        self.preliminary_spans.add((part.start_ms,part.end_ms))
                        self.events[part.input_id] = {'row':part,
                            'bounds':source_span or (part.start_ms,part.end_ms),'finals':{}}
                    elif not part.replaces and not part.replaces_input_ids:
                        # Fresh final parts also own their audio. A repeated final
                        # packet must not re-emit the other speaker beside a merge.
                        self.events[part.input_id] = {'row':part,
                            'bounds':(part.start_ms,part.end_ms),'finals':{}}
                while len(self.events) > 128:
                    self.events.pop(next(iter(self.events)))
                self.preliminary_spans.intersection_update(self.covered)
                await self.deliver(tuple(ready), **arrival)
                if complete_source and all(r.audio_kind != 'revision_context' for r in ready):
                    self.final_scopes.append((source.start_ms, source.end_ms))
                guard = self._pending_speech
                if not preliminary and guard and (self.final_owns(*guard.scope) or self.covered_span(*guard.scope)):
                    # Publish first: only now does the entry judge own the words.
                    guard.resolved.set()

    async def _run(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            while self.pending:
                s = self.pending.popleft()
                started = monotonic()
                empty_success = False
                deferred = False
                scope = (s.start_ms, s.end_ms)
                guard = self._pending_speech
                if guard and guard.scope != scope:
                    guard = None
                queued, endpoint_check = self.pending_at.pop(scope, (started, None))
                report_safely(self.report, 'recovery_work_timing', {'stage':'started',
                    'start_ms':s.start_ms,'end_ms':s.end_ms,
                    'queue_ms':round((started-queued)*1000,3),'boundary_age_ms':self._boundary_age_ms(s)})
                # Another recovery may have been running when this was queued.
                if endpoint_check and (not endpoint_check() or self._endpoint_busy(*scope)):
                    self.attempted.remove(scope)
                    continue
                if self.covered_span(s.start_ms, s.end_ms) or self.final_owns(s.start_ms, s.end_ms):
                    if guard:
                        guard.resolved.set()
                    continue
                pcm = await read_segment(self.audio, s.start_ms, s.end_ms)
                if pcm is None:
                    if guard:
                        guard.resolved.set()
                    if endpoint_check:
                        self.attempted.remove(scope)
                    self.report('recovery_audio_missing', {'start_ms':s.start_ms,'end_ms':s.end_ms})
                    continue
                try:
                    # Accelerating a local boundary never promotes a partial
                    # main-stream transcript to a completed answer.
                    rows = () if endpoint_check else self.from_interim(s)
                    source = 'recovery_interim'
                    held = self._quota_scope(s)
                    if not rows and self._quota_full(monotonic()):
                        deferred = True
                        trigger = 'local_endpoint' if endpoint_check else 'rolling'
                        self._quota_holds[held or scope] = trigger
                        if len(self._quota_holds) > 256:
                            self._quota_holds.pop(next(iter(self._quota_holds)))
                        if held:
                            self._quota_suppressed += 1
                        else:
                            report_safely(self.report, 'recovery_rate_limited', {
                                'start_ms':s.start_ms,'end_ms':s.end_ms, 'trigger':trigger, 'submitted':False})
                        continue
                    self._report_suppressed()
                    if held:
                        self._quota_holds.pop(held)
                        report_safely(self.report, 'recovery_work_timing', {
                            'stage':'quota_retry', 'start_ms':s.start_ms, 'end_ms':s.end_ms,
                            'source':'interim' if rows else 'asr'})
                    if not rows:
                        self.recognized_at.append(monotonic())
                        rows = await self.recognize(pcm,s.start_ms)
                        if endpoint_check and rows and (len(rows) != 1 or not rows[0].final
                                or rows[0].overlap or rows[0].audio_kind != 'original'):
                            deferred = True
                            report_safely(self.report, 'recovery_work_timing', {
                                'stage':'ambiguous_endpoint', 'start_ms':s.start_ms,'end_ms':s.end_ms})
                            continue
                        source = 'recovery_recognized'
                    if rows:
                        self.report(source, {'start_ms': s.start_ms, 'end_ms': s.end_ms,
                            'boundary_to_ready_ms': self._boundary_age_ms(s),
                            'queue_ms':round((started-queued)*1000,3),
                            'work_ms':round((monotonic()-started)*1000,3)})
                    # Use the same job 06 already started. No ASR final and no
                    # successful name match are required to deliver this input.
                    empty_success = not rows
                    identified = (await asyncio.to_thread(self.identity.identify, s)
                                  if rows and self.identity is not None else s)
                    rows = tuple(replace(r, track_id=identified.track_id,
                        voiceprint_id=identified.voiceprint_id, confidence=identified.confidence,
                        speaker_cluster_id=s.speaker_cluster_id,
                        identity_note=identified.identity_note,
                        identity_tentative=not bool(identified.voiceprint_id)) for r in rows)
                    # Independent ASR can emit several packets for this one
                    # selected acoustic scope. They share one stable input.
                    single_source = all(not r.overlap and r.audio_kind == 'original' for r in rows)
                    if len(rows) > 1:
                        rows = (replace(rows[0], text=''.join(r.text for r in rows),
                            start_ms=min(r.start_ms for r in rows), end_ms=max(r.end_ms for r in rows),
                            words=tuple(w for r in rows for w in r.words)),)
                    if rows and self.phone_echo and single_source and (played := self.phone_echo(rows[0])):
                        # Do not allocate an utterance or mark audio as covered.
                        # A main-stream final may still supply genuine new words or a speaker.
                        self.playback_holds.append((s.start_ms,s.end_ms))
                        self.report('recovery_playback_candidate', {
                            **played, 'text':rows[0].text, 'start_ms':rows[0].start_ms,
                            'end_ms':rows[0].end_ms, 'source':source})
                        continue
                    if await self.publish(rows, preliminary=True, source_span=scope, endpoint_check=endpoint_check) is False:
                        deferred = True
                        continue
                    report_safely(self.report, 'recovery_work_timing', {'stage':'delivered',
                        'start_ms':s.start_ms,'end_ms':s.end_ms,'source':source,'row_count':len(rows),
                        'work_ms':round((monotonic()-started)*1000,3)})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.report('recovery_failed', {'start_ms':s.start_ms,'end_ms':s.end_ms,
                        'error_type':type(exc).__name__})
                finally:
                    # An empty long checkpoint must not permanently block the
                    # later, correctly closed short segment inside its range.
                    # Deferring an early cut is not a failed rolling attempt.
                    if deferred or not self.covered_span(*scope):
                        if scope in self.attempted:
                            self.attempted.remove(scope)
                        if not deferred and scope not in self.playback_holds:
                            old = self.failed_attempts.get(scope, (0, 0))
                            retry = (guard and empty_success and not self.closed and not self.final_owns(*scope)
                                     and not any(abs(a-s.start_ms) <= 300 and abs(b-s.end_ms) <= 300
                                                 for a,b in self.failed_attempts))
                            if retry:
                                guard.retry = True
                            # A second corroborating window can retry a successful
                            # empty decode. Count provider time toward this cooldown.
                            self.failed_attempts[scope] = (started if retry else monotonic(), old[1]+1,
                                                           .5 if empty_success else 2)
                            while len(self.failed_attempts) > 256:
                                self.failed_attempts.pop(next(iter(self.failed_attempts)))
                    if guard and not guard.retry:
                        guard.resolved.set()

    async def close(self):
        self.closed = True
        if self._pending_speech:
            self._pending_speech.resolved.set()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self._report_suppressed()
        self._quota_holds.clear()
