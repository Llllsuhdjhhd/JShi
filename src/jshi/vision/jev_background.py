"""Deadline-bound visual background for JEV, independent of field observation."""
from concurrent.futures import ThreadPoolExecutor
import logging
from threading import Lock
from time import monotonic, time

from .brief_sheet import prepare_brief_inputs


class BriefWorker:
    def __init__(self, store, config, model):
        self.store = store
        self.config = config
        self.model = model
        self.lock = Lock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-jev-background')
        self.future = None
        self.pending = None
        self.closed = False

    def submit(self, subject, frame, captured):
        # The camera clock is already mapped to host time at ingress. Queueing,
        # local face evidence and sheet generation all use the same allowance.
        budget = min(self.config.brief_deadline_seconds, self.config.sample_seconds)
        age = time() - captured
        if not 0 <= age < budget:
            return
        deadline = monotonic() + budget - age
        with self.lock:
            if self.closed:
                return
            self.pending = (subject, frame, deadline)
            if self.future is None:
                self.future = self.executor.submit(self._drain)

    def _drain(self):
        while True:
            with self.lock:
                job, self.pending = self.pending, None
                if self.closed or job is None:
                    self.future = None
                    return
            try:
                self._produce(*job)
            except Exception:
                logging.getLogger(__name__).debug('Fast visual background unavailable', exc_info=True)

    def _produce(self, subject, frame, deadline):
        if monotonic() >= deadline or not getattr(self.model, 'available', True):
            return
        current_names = self.store.known_visual_names()
        field = self.store.recent_field(subject, anchor_frame=frame, label=current_names.get)
        if field['as_of'] is None or monotonic() >= deadline:
            return
        context, pages = prepare_brief_inputs(self.store, subject, field, frame)
        coverage = {cell['frame']: cell['captured'] for page in pages for cell in page['source_frames']}
        if frame not in coverage:
            return
        scope = self.store._brief_scope(subject, frame)
        if not scope or scope['start_seq'] != field['scene_start_seq'] or scope['revision'] != field['label_revision']:
            return
        # Exposure identifiers are host metadata. The model sees only ordered
        # pages and their short legend. The newest anchor must actually be sent.
        images = [{'label': page['label'], 'image': page['image']} for page in pages]
        remaining = deadline - monotonic()
        if self.closed or remaining <= 0:
            return
        text = self.model.describe(context=context, images=images, timeout=remaining)
        if self.closed or monotonic() >= deadline or not isinstance(text, str) or not text.strip():
            return
        frames = sorted(coverage, key=coverage.get)
        since = min(coverage.values())
        if field['text_start'] is not None:
            since = min(since, field['text_start'])
        owners = {person['object_id'] for row in [*field['frames'],*field['pending']] for person in row['people'] if person.get('object_id')}
        names = tuple((owner, current_names.get(owner)) for owner in sorted(owners))
        self.store.save_jev_background(subject, frame, text.strip()[:self.config.brief_text_chars],
                                       frames, since, field['scene_start_seq'], deadline,
                                       revision=field['label_revision'], names=names)

    def close(self):
        with self.lock:
            self.closed = True
            self.pending = None
        self.executor.shutdown(wait=True, cancel_futures=True)
