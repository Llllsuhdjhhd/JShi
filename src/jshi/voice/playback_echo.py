"""Remove rendered reply audio from a paired phone microphone."""
from array import array
from collections import deque
from dataclasses import dataclass
from time import monotonic


def _words(text):
    return ''.join(c for c in text.casefold() if c.isalnum())


@dataclass
class PlayedOpening:
    reply_id: str
    segment: int
    text: str
    start_ms: int
    end_ms: int | None = None
    confirmed_prefix: str = ''
    prefix_end_ms: int | None = None

    @staticmethod
    def matches_word_times(row, words):
        """A provider split must still account for every word on the capture clock."""
        return (bool(row.words) and _words(''.join(w.text for w in row.words)) == words
                and all(row.start_ms <= w.start_ms < w.end_ms <= row.end_ms for w in row.words))

    def matches_short_clause(self, row, words):
        # A lone short answer is ambiguous. Only consider a timed first clause
        # separated from the rest of the segment by a comma.
        head, _, tail = self.text.replace('，', ',').partition(',')
        return (bool(_words(tail)) and _words(head) == words and row.end_ms - row.start_ms >= 400
                and self.matches_word_times(row, words))


class PlaybackEcho:
    # The paired microphone and playback inputs use mono, little-endian 16 kHz PCM in 20 ms frames.
    tag = b'JREF'
    samples = 320
    silence = bytes(samples * 2)

    def __init__(self):
        try:
            from pyaec import Aec
            from .acoustic_path import AcousticPath
        except (ImportError, OSError, AttributeError) as exc:
            raise RuntimeError('手机播报回声处理未就绪，请在主机安装当前版本的 jshi[vision]') from exc
        self.filter = Aec(self.samples, 6400, 16000, True)
        self.path = AcousticPath(self.samples, 6400)
        self.frames = deque(maxlen=4)
        self.last_reference = None
        self.tail = 0
        self.speech = ''
        self.loud = self.quiet = 0
        self.capture_ms = 0
        self.openings = deque(maxlen=32)
        self.render_evidence = deque(maxlen=6000)  # two minutes of active 20 ms frames

    def played(self, reply_id, segment, phase, text, capture_ms):
        if phase == 'completed':
            if self.openings and (self.openings[-1].reply_id, self.openings[-1].segment) == (reply_id,segment):
                self.finish_opening(reply_id, capture_ms)
        elif phase == 'started' and not any(
                (old.reply_id, old.segment) == (reply_id,segment) for old in self.openings):
            if self.openings:
                self.finish_opening(self.openings[-1].reply_id, capture_ms)
            self.openings.append(PlayedOpening(reply_id,segment,text,capture_ms))

    def finish_opening(self, reply_id, capture_ms):
        if self.openings and self.openings[-1].reply_id == reply_id and self.openings[-1].end_ms is None:
            self.openings[-1].end_ms = capture_ms

    def render_dominates(self, start_ms, end_ms):
        """Do not reserve the floor for a speaker-like reflection of our own TTS."""
        rendered = coherent = 0
        for at, reference, echo, near in reversed(self.render_evidence):
            if at + 20 <= start_ms:
                break
            if at < end_ms:
                if near:
                    return False
                rendered += 20 if reference else 0
                coherent += 20 if echo else 0
        span = end_ms - start_ms
        return span > 0 and rendered >= .6 * span and coherent >= .8 * span

    def confirmed_playback_echo(self, row, *, claim=None):
        # Independent finals are stronger than speculative fragments. Require
        # continuous render coverage with no unexplained near-end speech.
        if (row.replaces or row.replaces_input_ids or not row.final or not self.openings
                or not 0 < row.end_ms - row.start_ms <= 1500):
            return
        opening = self.openings[-1]
        words = _words(row.text)
        continuation = row.start_ms == opening.prefix_end_ms
        short_clause = len(words) < 4
        if short_clause and (continuation or not opening.matches_short_clause(row, words)):
            return
        if continuation and not opening.matches_word_times(row, words):
            return
        match = self.possible_recovered_echo(row, final=True)
        if not match:
            return
        span = match.get('verified_span_ms', row.end_ms - row.start_ms)
        if (not match['unexplained_mic_ms']
                and match['echo_evidence_ms'] >= .8 * span
                and match['reference_ms'] >= .6 * span
                and (claim is None or claim(row.start_ms, row.end_ms))):
            if short_clause:
                match['split_opening'] = True
                opening.confirmed_prefix = words
                opening.prefix_end_ms = row.end_ms
            return match

    def possible_recovered_echo(self, row, *, final=False):
        if row.overlap or row.voiceprint_id or row.audio_kind != 'original':
            return
        words = _words(row.text)
        if not words or (not final and len(words) < 2) or row.end_ms <= row.start_ms:
            return
        short_fragment = len(words) < 4
        for index in range(len(self.openings)-1, -1, -1):
            opening = self.openings[index]
            if final and index != len(self.openings)-1:
                break
            continuation = final and row.start_ms == opening.prefix_end_ms
            end_ms = row.end_ms
            if continuation and opening.end_ms is not None:
                # A stop can land before the provider flushes trailing silence.
                # Keep checking the entire envelope for independent speech below.
                end_ms = max(w.end_ms for w in row.words)
            # The room filter covers up to 400 ms. Match the opening itself,
            # never arbitrary earlier text or a phrase later in an unplayed segment.
            onset = row.start_ms - opening.start_ms
            max_onset = 600 if short_fragment or final else 400
            if (not continuation and not -20 <= onset <= max_onset) or row.end_ms - opening.start_ms > 3000:
                continue  # Only short opening fragments are ambiguous enough to defer.
            if opening.end_ms is not None and end_ms > opening.end_ms + 400:
                continue
            if index+1 < len(self.openings) and self.openings[index+1].start_ms < row.end_ms:
                continue  # A different segment's loudspeaker signal would contaminate this comparison.
            prefix = opening.confirmed_prefix if continuation else ''
            if not _words(opening.text).startswith(prefix + words):
                continue
            frames = [f for f in self.render_evidence if opening.start_ms <= f[0] < row.end_ms
                      and f[0] >= row.start_ms - 400]
            if final and short_fragment and not all(
                    any(at < word.end_ms and at + 20 > word.start_ms and echo for at, _, echo, _ in frames)
                    for word in row.words):
                continue
            rendered = sum(f[1] for f in frames if (not final or f[0]+20 > row.start_ms) and f[0] < end_ms
                           and (opening.end_ms is None or f[0] < opening.end_ms))
            coherent = sum(f[2] for f in frames if f[0]+20 > row.start_ms and f[0] < end_ms)
            near = sum(f[3] for f in frames if f[0]+20 > row.start_ms)
            max_near = 3 if short_fragment else 5
            if rendered >= 3 and coherent >= 3 and near < max_near:
                return {'reply_id':opening.reply_id, 'segment':opening.segment,
                        **({'split_continuation': True, 'verified_span_ms':end_ms-row.start_ms} if continuation else {}),
                        'playback_start_ms':opening.start_ms, 'onset_delta_ms':onset,
                        'reference_ms':rendered*20, 'echo_evidence_ms':coherent*20, 'unexplained_mic_ms':near*20}

    def reference(self, pcm):
        if len(pcm) != len(self.silence):
            return
        now = monotonic()
        if self.last_reference is not None and now - self.last_reference > .12:
            self.frames.clear()
        self.frames.append(pcm)
        self.last_reference = now

    def clean(self, pcm):
        if len(pcm) != len(self.silence):
            return pcm
        at = self.capture_ms
        self.capture_ms += 20
        if self.last_reference is not None and monotonic() - self.last_reference > .12:
            self.frames.clear()
        reference = self.frames.popleft() if self.frames else self.silence
        if reference != self.silence:
            self.tail = 22  # 400 ms room response plus the 40 ms observation window
        elif self.tail:
            self.tail -= 1
        else:
            return pcm
        samples = self.filter.cancel_echo(array('h', pcm), array('h', reference))
        direct = self.path.clean(pcm, reference)
        self.render_evidence.append((at, reference != self.silence,
                                    self.path.echo_evidence > 0, self.path.unexplained_mic))
        if pcm == self.silence:
            return pcm
        return direct if direct is not None else array('h', samples).tobytes()

    def activity(self, pcm):
        """Use the cleaned phone signal for the same short/sustained speech controls."""
        samples = array('h', pcm)
        if not samples:
            return None
        # A loud residual coherent with the rendered speaker is not a
        # second speaker. Preserve double-talk and native-AEC near speech.
        echo_only = self.tail and self.path.echo_evidence > 0 and not self.path.unexplained_mic
        if not echo_only and sum(v*v for v in samples) >= (.02 * 32768)**2 * len(samples):
            self.quiet = 0
            self.loud += len(samples)
            if not self.speech or (self.speech == 'short' and self.loud >= 6400):
                self.speech = 'sustained' if self.speech else 'short'
                return {'type': 'speech_start', 'level': self.speech}
        elif self.speech:
            self.quiet += len(samples)
            if self.quiet >= 3200:
                old = self.speech
                self.speech = ''
                self.quiet = self.loud = 0
                return {'type': 'speech_end', 'level': old}
        return None
