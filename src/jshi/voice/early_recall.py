"""One per-conversation, replaceable read while the combined entry is judging."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from weakref import ref

from jshi.core.params import reflection_param
from jshi.memory.early import Query


def _input_key(voice, envelope, *, formal=False):
    if (voice.closed or getattr(voice.jev, 'mode', '') != 'combined'
            or envelope.session_id != voice.session_id or not envelope.final or envelope.overlap
            or envelope.source not in {'voice', 'microphone', 'web_text'} or envelope.tool_event_ids):
        return None
    speaker, rows = envelope.speaker, envelope.current_utterances
    selected = speaker.method == 'user_selected'
    # The gate promotes a matching voiceprint to score_confirmation. Check
    # the same track, print, person and confidence on both sides of that step.
    confirmed = formal and speaker.method == 'score_confirmation'
    matched = (speaker.method == 'voiceprint_match' or confirmed) and speaker.status == 'recognized' and speaker.voiceprint_id
    if not (speaker.object_id and rows and (selected or matched)):
        return None
    revisions = []
    for row in rows:
        record = voice.input_records.get(row.input_id)
        if (not row.input_id or not row.text.strip() or row.overlap or row.speaker != speaker
                or not record or record.get('superseded_by') or record.get('scene_unaligned')):
            return None
        source = record.get('transcript')
        if source and (source.text != row.text or getattr(source, 'identity_uncertain', False)
                       or getattr(source, 'identity_tentative', False)):
            return None
        revisions.append((row.input_id, record.get('revision_version', 0), row.text))
    if confirmed:
        speaker = replace(speaker, method='voiceprint_match')
    return voice.epoch, voice.subject_id, voice.session_id, speaker, tuple(revisions)


def _read(process, subject_id, session_id, speaker, query, cancelled, selected=None):
    if speaker.method != 'user_selected':
        profile = process.profiles.get(speaker.object_id)
        if not profile or profile.status != 'confirmed':
            return None
    from jshi.situation.place_read import sight_scope
    if getattr(getattr(process, 'vision', None), 'field_organizer', None) and sight_scope(query) == 'current':
        return None
    request = Query(subject_id, session_id, speaker.object_id, selected or query,
                    process.recall_strategy.get(subject_id).default_level,
                    int(reflection_param('RECALL_CANDIDATE_LIMIT')),
                    original=query if selected is not None else '')
    if not cancelled.is_set():
        return process.memory.prepare_combined(request, cancelled=cancelled)


class CombinedRecall:
    """The event loop owns the slot. No executor queue and no wait at handoff."""

    def __init__(self):
        self.pool = None
        self._running = None
        self.current = None
        self.expiry = self.cancelled = None

    @property
    def running(self):
        return self._running() if self._running else None

    def start(self, voice, judgment, activity):
        self.cancel()
        if (judgment.overlap or getattr(voice.jev, 'mode', '') != 'combined'
                or not judgment.envelope):
            return
        key = _input_key(voice, judgment.envelope)
        if (not key or judgment.envelope.speaker != judgment.speaker
                or any(judgment.source_versions.get(i) != v for i, v, _ in key[-1])):
            return
        query = '\n'.join(text for _, _, text in key[-1])
        speaker = judgment.envelope.speaker
        if speaker.method != 'user_selected':
            names = judgment.delivery.get('names_for_jiangshi') or ['匠石']
            words = query.lstrip().lstrip('，,。！？!？')
            addressed = any(isinstance(name, str) and name and words.startswith(name) for name in names)
            if not addressed and not voice.conversation_active(speaker.object_id):
                return
        self._submit(voice.process, voice.subject_id, judgment.envelope, query, activity, key)

    def select(self, voice, judgment, activity, selected):
        """A streamed disambiguation may replace this batch's original read once."""
        if not self.current or self.current[0] != activity or self.rewritten or not selected:
            return
        key = self.current[1]
        if key != _input_key(voice, judgment.envelope) or len(selected) > 40:
            return
        original = '\n'.join(text for _, _, text in key[-1])
        if original == selected:
            return
        self.cancel(activity)
        self._submit(voice.process, voice.subject_id, judgment.envelope, original, activity, key, selected)

    def start_text(self, process, subject_id, envelope):
        self.cancel()
        if (envelope.source != 'web_text' or envelope.speaker.method != 'user_selected'
                or not envelope.speaker.object_id or not envelope.final or envelope.tool_event_ids):
            return
        key = (subject_id, envelope.session_id, envelope.input_id, envelope.speaker, envelope.text)
        self._submit(process, subject_id, envelope, envelope.text, 'jev-' + envelope.input_id, key)

    def _submit(self, process, subject_id, envelope, query, activity, key, selected=None):
        running = self.running
        if (not callable(getattr(getattr(process, 'memory', None), 'prepare_combined', None))
                or int(reflection_param('RECALL_FLOW_MODE')) != 2
                or running and not running.done()):
            return
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='combined-recall')
        self.cancelled = Event()
        future = self.pool.submit(_read, process, subject_id, envelope.session_id,
                                  envelope.speaker, query, self.cancelled, selected)
        self._running = ref(future)
        self.current = activity, key, future
        self.rewritten = selected is not None
        self.expiry = asyncio.get_running_loop().call_later(15, self.cancel, activity)

    def on_stop(self, epoch, redirect_activity=None):
        # Redirect stops the *previous* reply. A prefetch owned by the accepted
        # new entry may cross precisely that epoch change, never another one.
        if self.current and redirect_activity:
            activity, key, future = self.current
            if activity == redirect_activity and key[0] == epoch:
                self.current = activity, (epoch + 1, *key[1:]), future
                return
        self.cancel()

    def cancel(self, activity=None):
        if self.current and (activity is None or self.current[0] == activity):
            self.expiry.cancel()
            self.cancelled.set()
            self.current[2].cancel()
            self.current = self.expiry = self.cancelled = None
        if (running := self.running) and running.done():
            self._running = None

    def take(self, voice, envelope):
        if not self.current:
            return None
        return self._take(envelope, _input_key(voice, envelope, formal=True))

    def take_text(self, subject_id, envelope):
        if not self.current:
            return None
        call = envelope.jev_calls[-1]
        if (call.get('mode') != 'combined' or not call.get('judged') or call.get('route') != 'main'
                or call.get('model_error') or not (call.get('main_prompt_hint') or {}).get('recall_memory', True)):
            return None
        return self._take(envelope, (subject_id, envelope.session_id, envelope.input_id,
                                     envelope.speaker, envelope.text))

    def _take(self, envelope, expected):
        activity, key, future = self.current
        if not any(c.get('prompt_activity_id') == activity for c in envelope.jev_calls):
            return None
        self.cancel(activity)
        if not future.done() or future.cancelled() or expected != key:
            return None
        try:
            return future.result()
        except Exception:
            return None  # Formal retrieval remains authoritative.

    async def close(self):
        self.cancel()
        if self.pool:
            await asyncio.to_thread(self.pool.shutdown, wait=True, cancel_futures=True)
            self.pool = self._running = None
