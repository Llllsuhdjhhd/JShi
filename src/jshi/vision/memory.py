"""Sidecar media associations work with both in-process and REMS backends."""
from dataclasses import replace
from threading import Lock, Timer, get_ident
from time import perf_counter
from datetime import datetime, timezone
import logging
import sys
import traceback

from jshi.memory.prose import description, visual_sentence


class VisualMemory:
    def __init__(self, backend, store, archive_experience=None):
        self.backend, self.store = backend, store
        self.lock = Lock()
        self.archive_experience = archive_experience

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def ingest_batch(self, batch):
        timings = {'started_at': datetime.now(timezone.utc).isoformat(), 'operation': 'ingest', 'subject_id': batch.subject_id}
        started = perf_counter()
        try:
            with self.lock:
                timings['lock_wait_ms'] = round((perf_counter() - started) * 1000, 3)
                return self._ingest_batch(batch, timings)
        finally:
            self._record_timings(timings, started)

    def prepare_batch(self, batch):
        """Attach the currently available evidence without emitting delivery receipts."""
        from jshi.memory.ambient import is_sensor_boilerplate
        seen = set()
        associations = {}
        experiences = []
        for e in batch.experiences:
            ss = self.store.associated(batch.subject_id, e.source_ids)
            associations[e.segment_id] = ss
            additions = []
            for s in ss:
                # Static unchanged frames or sensor boilerplate only repeat room noise; keep photo media linked.
                if s.get('change_degree') == 'none':
                    continue
                # Same semantic description is included once across local updates.
                key = s['description']
                cleaned = description(key)
                if not cleaned or is_sensor_boilerplate(cleaned):
                    continue
                sentence = visual_sentence(s)
                if (not sentence or cleaned in seen
                        or self.store.description_delivered(batch.subject_id, key, s['described_at'])):
                    continue
                seen.add(cleaned)
                # The ledger can itself be a visual observation. Keep its source only once.
                if cleaned not in e.text.splitlines():
                    additions.append(sentence)
            media = tuple({'reference':s['description_frame'], 'snapshot':s['id'],
                           'captured_at':s['captured'] if s['frame']==s['description_frame'] else s['described_at'],
                           'description':description(s['description']) if s['described_at'] else '',
                           'description_at':s['described_at'], 'kind':'image'}
                          for s in ss if s['image_available'])
            experiences.append(replace(e, text='\n'.join(filter(None, (e.text, *additions))),
                                       media=tuple(getattr(e, 'media', ())) + media))
        return replace(batch, experiences=tuple(experiences)), associations

    def _ingest_batch(self, batch, timings):
        prepared = perf_counter()
        enriched, associations = self.prepare_batch(batch)
        timings['visual_prepare_ms'] = round((perf_counter() - prepared) * 1000, 3)
        backend_started = perf_counter()
        result = self.backend.ingest_batch(enriched)
        timings['backend_ms'] = round((perf_counter() - backend_started) * 1000, 3)
        delivery_started = perf_counter()
        self.store.record_delivery(batch.subject_id, associations, result.stored_marks,
                                   getattr(result, 'media_marks', None),
                                   finished=not result.errors and result.unclosed_count == 0,
                                   interlocutors={e.segment_id: e.interlocutor for e in batch.experiences},
                                   segment_sources={e.segment_id: e.source_ids for e in batch.experiences})
        if self.archive_experience:
            for experience in batch.experiences:
                if not associations[experience.segment_id]:
                    continue
                for event in result.stored_marks.get(experience.segment_id, ()):
                    self.archive_experience.read(batch.subject_id,'event',event)
                if experience.interlocutor:
                    self.archive_experience.read(batch.subject_id,'person',experience.interlocutor)
        timings['visual_delivery_ms'] = round((perf_counter() - delivery_started) * 1000, 3)
        timings['status'] = 'succeeded'
        return result

    def recall(self, subject_id, query, **kwargs):
        timings = {'started_at': datetime.now(timezone.utc).isoformat(), 'operation': 'recall', 'subject_id': subject_id,
                   'query_chars': len(query), 'limit': kwargs.get('limit')}
        started = perf_counter()
        watcher = self._watch_slow_call(timings, started)
        try:
            return self._recall(subject_id, query, timings, **kwargs)
        finally:
            watcher.cancel()
            self._record_timings(timings, started)

    def recall_with_lanes(self, subject_id, query, **kwargs):
        lanes = {}
        fragments = self.recall(subject_id, query, _lanes=lanes, **kwargs)
        return fragments, lanes

    def _watch_slow_call(self, timings, started):
        thread_id = get_ident()
        def sample():
            frame = sys._current_frames().get(thread_id)
            if frame is None:
                return
            # Stack locations only: no query, image, credentials or frame locals.
            stack = [{'file': f.filename, 'line': f.lineno, 'function': f.name}
                     for f in traceback.extract_stack(frame)[-24:]]
            self._record_timings({**timings, 'status': 'running_slow', 'stack': stack}, started)
        watcher = Timer(5.0, sample)
        watcher.daemon = True
        watcher.start()
        return watcher

    def _recall(self, subject_id, query, timings, **kwargs):
        backend_started = perf_counter()
        lanes = kwargs.pop('_lanes', None)
        trace = getattr(self.backend, 'recall_with_lanes', None)
        if lanes is not None and callable(trace):
            fragments, returned = trace(subject_id, query, **kwargs)
            lanes.update(returned)
        else:
            fragments = self.backend.recall(subject_id, query, **kwargs)
        timings['backend_ms'] = round((perf_counter() - backend_started) * 1000, 3)
        timings['returned_count'] = len(fragments)
        # RAG returns only text. Media is attached after the working-set selection.
        timings['visual_associations_ms'] = 0
        timings['status'] = 'succeeded'
        return tuple(fragments)

    def _record_timings(self, timings, started):
        timings.setdefault('status', 'failed')
        timings['total_ms'] = round((perf_counter() - started) * 1000, 3)
        timings['finished_at'] = datetime.now(timezone.utc).isoformat()
        try:
            path = self.store.root.parent / 'memory_phase_timings.jsonl'
            from jshi.core.diagnostics import append_diagnostic
            append_diagnostic(path, timings)
        except Exception:
            logging.getLogger(__name__).warning('Memory phase timing could not be saved', exc_info=True)
