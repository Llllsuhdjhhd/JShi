"""Produce a short observation within the capture's budget before field consolidation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import logging
from threading import Condition
from time import monotonic, time

from .people import single_frame_tracks
from .brief_model import BriefModel, CONTACT_MARK
from .contact import ContactContinuity
from .brief_sheet import SAME_VIEW, prepare_brief_inputs
from .five_frame import FiveFrameSchedule, Sample, prepare_window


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
        self.on_material = None
        self.on_track_review = None
        self.field_summary = None
        self.frame_tracks = None
        self.contacts = ContactContinuity()
        self.five_frame_schedules = {}
        self._last_submitted_text = {}
        self._last_idle_brief = {}

    def _deadline(self, captured, *, window=False):
        budget = self.config.five_frame_deadline_seconds if window else self.config.brief_deadline_seconds
        age = time() - captured
        return monotonic() + budget - age if 0 <= age < budget else None

    def preparing_sample(self, captured):
        if self.config.five_frame:
            return nullcontext()
        deadline = self._deadline(captured)
        if deadline is not None and isinstance(self.model, BriefModel):
            return self.model.capture_priority(until=deadline)
        return nullcontext()

    def submit(self, subject, frame, captured, *, evidence=None, idle=False):
        window, scope_key = (), None
        if self.config.five_frame and evidence is not None:
            scope = self.store._brief_scope(subject, frame)
            if not scope:
                return
            scope_key = (scope['field_stream'], scope['start_seq'])
            schedule = self.five_frame_schedules.setdefault(subject, FiveFrameSchedule())
            window = schedule.add(scope_key, Sample(frame, captured, tuple(evidence)))
            if len(schedule.samples) == 1:
                self._last_idle_brief.pop(subject, None)
            if not window:
                return
        deadline = self._deadline(captured, window=bool(window))
        if deadline is None:
            return
        with self.condition:
            if self.closed:
                return
            # Throttle completed windows only. Dropping individual samples would
            # keep resetting the five-frame schedule throughout a quiet scene.
            now = monotonic()
            if idle:
                last = self._last_idle_brief.get(subject)
                if last is not None and now - last < 15.0:
                    return
                self._last_idle_brief[subject] = now
            self.last_arrival = now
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
                args = (subject,frame,deadline,window,scope_key) if window else (subject,frame,deadline)
                self.pending = (args, priority.pop_all())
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

    def _produce(self, subject, frame, deadline, window=(), scope_key=None):
        if monotonic() >= deadline or not getattr(self.model, 'available', True):
            return
        scope = self.store._brief_scope(subject, frame)
        if not scope:
            return
        if window and scope_key != (scope['field_stream'], scope['start_seq']):
            return
        names = {} if window else self.store.known_visual_names()
        if window:
            prepared = prepare_window(self.store, subject, window, include_previous=not self.field_summary)
            if self.field_summary and prepared:
                from .slow_views import adjacent_change
                if any(adjacent_change(a['image'], b['image']) is True
                       for a, b in zip(prepared.images, prepared.images[1:])):
                    # A five-frame action clip straddled a camera cut. Keep
                    # the latest frame without the clip, even if it means
                    # forgoing a gesture comparison for this sample.
                    window = ()
        if not window and self.field_summary:
            prepared = prepare_brief_inputs(self.store, subject, frame, scope, names, current_only=True)
        elif not window:
            prepared = prepare_brief_inputs(self.store, subject, frame, scope, names)
        remaining = deadline - monotonic()
        if prepared is None or self.closed or remaining <= 0:
            return
        if prepared.kind == 'same':
            text = SAME_VIEW
        else:
            if self.frame_tracks:
                from .slow_views import _compact_tracks
                frames=[s.frame for s in window] if window else [frame]
                for page,ref in zip(prepared.images,frames):
                    if tracks:=self.frame_tracks(subject,ref):
                        if window:
                            if anchors := _compact_tracks(tracks):
                                page.setdefault('facts',{})['同期人物锚点']=anchors
                        else:
                            prepared.context['同期人体轨迹']=single_frame_tracks(tracks)
            if self.field_summary:
                prepared.context['结构化观察'] = True
            if isinstance(self.model, BriefModel) and not self.field_summary:
                place = self.store.brief_place(subject, frame)
                if place:
                    facts = prepared.images[-1]['facts'] if window else prepared.context
                    facts['本次地点线索'] = place
            text = self.model.describe(context=prepared.context, images=prepared.images, timeout=deadline-monotonic())
        if self.closed or monotonic() >= deadline or not isinstance(text, str) or not text.strip():
            return
        timing = {key:prepared.context[key] for key in ('当前采样','距上次采样','旧场截止','距旧场截止','取景','观察间断')
                  if key in prepared.context}
        from jshi.situation.field import PREFIXES, EVENTS, PEOPLE
        material = review = None
        structured = bool(isinstance(self.model, BriefModel) and (window or self.field_summary)
                          and prepared.kind != 'same')
        if structured:
            from .look_result import parse_look
            anchors = tuple(group for group in ((frame,), tuple(prepared.frames[:-1])) if group) if not window else ()
            text, material, contact_text, review = parse_look(text, window, anchors=anchors)
            if material.get('look'):
                material['look']['place_start'] = scope['place_start']
        else:
            contact = text.strip().startswith(CONTACT_MARK)
            text = text.strip().removeprefix(CONTACT_MARK).removeprefix('观察：').strip()[:self.config.brief_text_chars]
            section = PEOPLE if contact else EVENTS
            for prefix, target in PREFIXES.items():
                if text.startswith(prefix):
                    section, text = target, text[len(prefix):].strip()
                    break
            contact_text = text if contact else ''
        if not text:
            return
        saved = self.store.save_jev_background(subject, frame, text,
                                       prepared.frames, prepared.since, scope['start_seq'], deadline,
                                       revision=scope['revision'], names=tuple((o, names.get(o)) for o in sorted(prepared.owners)),
                                       kind=prepared.kind, history_frame=prepared.history_frame, timing=timing,
                                       witnesses=material.get('evidence', ()) if structured else prepared.frames)
        if saved and not self.closed:
            if review and self.on_track_review:
                self.on_track_review(subject, frame, review)
            if self.on_material and prepared.kind != 'same' and (structured or text != '未见明显变化'):
                # An old fact can suppress a duplicate, never describe the
                # image or supply a target for an unseen comparison.
                summary = (self.field_summary(subject, scope['captured'],scope['capture_id'],scope['place_start'])
                           if self.field_summary and material and material.get('suggestion') == '无' else None)
                has_field = bool(getattr(summary, 'facts', None))
                no_change = (
                    isinstance(material, dict)
                    and material.get('suggestion') == '无'
                    and not material.get('urgent')
                    and not contact_text
                    and has_field
                )
                last_sent = self._last_submitted_text.get(subject)
                same_text = bool(
                    last_sent
                    and last_sent[0] == text
                    and abs(scope['captured'] - last_sent[1]) <= 30.0
                    and last_sent[2] == scope['field_stream']
                    and not (isinstance(material, dict) and material.get('urgent'))
                    and not contact_text
                )
                if not no_change and not same_text:
                    if not structured:
                        material = {section: text, 'evidence': list(prepared.frames)}
                    if material:
                        self._last_submitted_text[subject] = (text, scope['captured'], scope['field_stream'])
                        independent = bool(
                            structured and prepared.kind == 'scene' and prepared.frames == [frame]
                            and not prepared.context.get('相邻采样的人物检测变化')
                            and not prepared.context.get('本次地点线索') and list(material['evidence']) == [frame])
                        self.on_material(subject, frame, scope['captured'], '快看', {
                            **material, 'capture_id': scope['capture_id'], 'observed_since': prepared.since,
                            'field_stream': scope['field_stream'], 'observation_frames': prepared.frames,
                            'observation_since': prepared.since,
                            'independent_view': independent})
        if not saved or self.closed or not self.on_contact:
            return
        if contact_text:
            scope_key = (subject, scope['start_seq'], scope['field_stream'])
            cue = self.contacts.observe(scope_key, scope['captured'], interaction=contact_text,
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
