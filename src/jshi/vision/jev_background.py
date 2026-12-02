"""Produce a short observation within the capture's budget before field consolidation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import logging
from threading import Condition
from time import monotonic, time

from .brief_model import BriefModel, CONTACT_MARK
from .contact import ContactContinuity
from .brief_sheet import SAME_VIEW, prepare_brief_inputs


class BriefWorker:
    def __init__(self, store, config, model, *, on_contact=None):
        self.store = store
        self.config = config
        self.model = model
        self.condition = Condition()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-jev-background')
        self.future = None
        self.pending = None
        self.closed = False
        self.last_arrival = 0
        self.on_contact = on_contact
        self.contacts = ContactContinuity()

    def _deadline(self, captured):
        budget = min(self.config.brief_deadline_seconds, .75 * self.config.sample_seconds)
        age = time() - captured
        return monotonic() + budget - age if 0 <= age < budget else None

    def preparing_sample(self, captured):
        deadline = self._deadline(captured)
        if deadline is not None and isinstance(self.model, BriefModel):
            return self.model.capture_priority(until=deadline)
        return nullcontext()

    def submit(self, subject, frame, captured):
        deadline = self._deadline(captured)
        if deadline is None:
            return
        with self.condition:
            if self.closed:
                return
            self.last_arrival = monotonic()
            # Reserve priority at capture time, including image preparation and
            # the interval while this sample waits for the preceding quick look.
            with ExitStack() as priority:
                if isinstance(self.model, BriefModel):
                    # A stalled image read loses its reservation at expiry. The
                    # HTTP reader separately holds priority for a sent request.
                    priority.enter_context(self.model.capture_priority(until=deadline))
                elif hasattr(self.model, 'capture_priority'):
                    priority.enter_context(self.model.capture_priority())
                if self.future is None:
                    self.future = self.executor.submit(self._drain)
                if self.pending is not None:
                    self.pending[1].close()
                self.pending = ((subject, frame, deadline), priority.pop_all())
            self.condition.notify_all()

    def before_deep_observation(self, shared_model):
        # Keep deep work replaceable while captures are arriving. On a shared
        # endpoint, allow a quiet gap first, but preserve periodic visual triggers.
        interval = self.config.sample_seconds
        latest_start = monotonic() + 3 * interval
        with self.condition:
            while not self.closed:
                remaining = latest_start - monotonic()
                if remaining <= 0:
                    return
                if self.future is not None:
                    self.condition.wait(remaining)
                    continue
                delay = min(self.last_arrival + 1.1 * interval, latest_start) - monotonic()
                if not shared_model or delay <= 0:
                    return
                self.condition.wait(delay)

    def _drain(self):
        while True:
            with self.condition:
                job, self.pending = self.pending, None
                if self.closed or job is None:
                    self.future = None
                    self.condition.notify_all()
                    return
            try:
                args, priority = job
                with priority:
                    self._produce(*args)
            except Exception:
                logging.getLogger(__name__).debug('Fast visual description unavailable', exc_info=True)

    def _produce(self, subject, frame, deadline):
        if monotonic() >= deadline or not getattr(self.model, 'available', True):
            return
        scope = self.store._brief_scope(subject, frame)
        if not scope:
            return
        names = self.store.known_visual_names()
        prepared = prepare_brief_inputs(self.store, subject, frame, scope, names)
        remaining = deadline - monotonic()
        if prepared is None or self.closed or remaining <= 0:
            return
        if prepared.kind == 'same':
            text = SAME_VIEW
        else:
            text = self.model.describe(context=prepared.context, images=prepared.images, timeout=remaining)
        if self.closed or monotonic() >= deadline or not isinstance(text, str) or not text.strip():
            return
        timing = {key:prepared.context[key] for key in ('当前采样','距上次采样','旧场截止','距旧场截止','取景','观察间断')
                  if key in prepared.context}
        contact = text.strip().startswith(CONTACT_MARK)
        text = text.strip().removeprefix(CONTACT_MARK).removeprefix('观察：').strip()[:self.config.brief_text_chars]
        if not text:
            return
        saved = self.store.save_jev_background(subject, frame, text,
                                       prepared.frames, prepared.since, scope['start_seq'], deadline,
                                       revision=scope['revision'], names=tuple((o, names.get(o)) for o in sorted(prepared.owners)),
                                       kind=prepared.kind, history_frame=prepared.history_frame, timing=timing)
        if not saved or self.closed or not self.on_contact:
            return
        if contact:
            scope_key = (subject, scope['start_seq'], scope['field_stream'])
            cue = self.contacts.observe(scope_key, scope['captured'], interaction=text,
                                        question='', image=frame)
            if cue:
                self.on_contact(subject, frame, cue)

    def close(self):
        with self.condition:
            self.closed = True
            if self.pending is not None:
                self.pending[1].close()
            self.pending = None
            self.condition.notify_all()
        if isinstance(self.model, BriefModel):
            self.model.close()
        self.executor.shutdown(wait=True, cancel_futures=True)
