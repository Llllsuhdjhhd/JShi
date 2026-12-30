import json
import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic, time
from typing import NamedTuple

from jshi.models.mlx_scheduler import BackgroundSuperseded, LocalQueueBusy, background_scope

from .people import current_tracks, single_frame_tracks
from .local import ChangeDetector, YoloDetector
from .model import VisionModel
from .sampling import CaptureClock, ENVIRONMENT_INTERVAL, PERSON_INTERVAL


class _Sample(NamedTuple):
    subject: str
    image: bytes
    captured: float
    source: str
    clock: dict | None
    view_witness: bool
    pixel_change: bool | None
    on_gaze: Callable[[list[float] | None], None] | None
    frame: str


def _gaze_point(people, *, body):
    """Use only a single current box. Body boxes approximate the head near the top."""
    if len(people) != 1:
        return None
    box = people[0].get('box')
    if not isinstance(box, (list, tuple)) or len(box) != 4 or not all(
            type(n) in (int, float) and 0 <= n <= 1 for n in box):
        return None
    left, top, right, bottom = box
    if left >= right or top >= bottom:
        return None
    return [round((left + right) / 2, 3), round(top + (bottom - top) * (.2 if body else .5), 3)]


class _Observation(NamedTuple):
    subject: str
    frame: str
    detections: list
    key: tuple
    reason: str
    retrying: bool = False


class VisionService:
    """Record accepted samples immediately. Each worker coalesces its own inference queue."""
    def __init__(self, store, config, model=None, detector=None, modules=(), *, brief_model=None):
        self.store, self.config = store, config
        self.model = model or VisionModel(config, data_dir=store.root.parent)
        self.brief_worker = None
        production_vision = isinstance(self.model,VisionModel) and self.model.transport == self.model._send
        if config.brief_enabled and (brief_model is not None or (production_vision and config.cloud_enabled)):
            from .brief_model import BriefModel
            from .jev_background import BriefWorker
            self.brief_worker = BriefWorker(store,config,brief_model if brief_model is not None
                                           else BriefModel(config,vision_model=self.model), on_contact=self._brief_contact)
        from .contact import ContactContinuity
        self.contacts = ContactContinuity()
        self.detector = detector
        from .evidence import EvidenceModules
        from .faces import LocalFaces
        from .face_review import FaceReview
        self.faces = LocalFaces(store.root.parent, config, important_person=store.important_person)
        self.face_review = FaceReview(store, config, self.model, self.faces)
        self.faces.review_candidates = self.face_review.submit
        self.modules = EvidenceModules({**({'face':self.faces} if config.face_enabled else {}), **dict(modules)})
        self.people = None
        self.room_review = None
        self.field_organizer = None
        if config.cloud_enabled and getattr(config, 'fixed_room_review', False) and hasattr(self.model, 'background_json'):
            from .fixed_room import FixedRoomReview
            self.room_review = FixedRoomReview(store, self.model.background_json, self._room_material)
        if config.five_frame or config.detector=='yolo':
            from .people import PeopleWorker
            face_module = self.modules.modules.get('face',self.faces)
            self.people = PeopleWorker(store, face_module, self._people_material,
                                        collect_unknown=lambda: bool(self.field_organizer and config.portrait_enabled and config.face_enabled))
            self.tracking_modules = EvidenceModules({name: module for name, module in self.modules.modules.items()
                                                     if name != 'face'})
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision')
        self.model_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-model')
        self.lock = Lock()
        self.ingress_lock = Lock()
        self._inspection_lock = Lock()
        self._last_inspection = None
        self.sample_clocks = {}
        from .archive import ArchiveExperience
        self.archive_experience = ArchiveExperience(self)
        self.pending = OrderedDict()
        self.future = None
        self.closed = False
        self.last_online = {}
        self.last_archive = {}
        self.last_frame = {}
        self.previous = {}
        self.submitted_views = {}
        self.wants_scene_followup = None
        self.on_update = None
        self.on_quiet_observation = None
        self.on_field_material = None
        if self.brief_worker:
            self.brief_worker.on_material = self._field_material
            if self.people:
                self.brief_worker.on_track_review = self._track_review
                self.brief_worker.frame_tracks = self.people.at_frame
        self.action_future = None
        self.dirty = {}
        self.online_future = None
        self.online_pending = OrderedDict()
        self.online_active = None
        self.local_timing = {}
        self.completed_actions = set()
        self.person_state = {}
        self.person_delivery_lock = Lock()
        self.person_delivery = {}
        self._last_visual_change = {}
        self._yolo_state = {}
        # (subject, stream, change frame, present): a return and a departure are separate.
        self._presence_sent = set()
        self._presence_identified = set()
        if self.people is not None:
            self.people.on_face_evidence = self._face_observation

    @property
    def local_model(self):
        route = getattr(self.model, 'route', None)
        if route is None:
            return self.config.local_mlx
        # A chain with a cloud fallback keeps the cloud budget and cadence.
        return all(getattr(model, 'service', {}).get('protocol') == 'mlx' for model in route.chain)

    def _field_material(self, subject, frame, captured, source, material, *, place=''):
        if self.on_field_material:
            self.on_field_material(subject,frame,captured,source,material,place=place)

    def read_person_trajectory(self, subject, frame, since=None):
        from .trajectory import read
        return read(self.store, subject, frame, since) if self.people else None

    def _track_review(self, subject, frame, review):
        sample = self.store.frame(frame, subject)
        first, last, box = review
        self.people.review(subject, sample['source'], sample['capture_id'], first, last, box)

    def _people_material(self, item, snapshot, stage):
        with self.person_delivery_lock:
            self._publish_people(item, snapshot, stage)

    def _publish_people(self, item, snapshot, stage):
        from . import trajectory
        from jshi.situation.field import PEOPLE
        persons = sorted(snapshot['result'], key=lambda p: (
            p['identity_status'] != 'conflict', p['presence'] != 'present', not p['object_id']))
        key = (item.subject, item.source, (item.clock or {}).get('capture_id', ''))
        from jshi.situation import field_tracks
        run = snapshot.get('run') or key
        delivery_scope = (*key, run)
        with self.lock:
            if self.closed or (previous := self.person_state.get(item.subject)) and previous[1] > item.captured:
                return
            if previous and previous[0] == key and previous[3] == item.frame and previous[4] == persons:
                return
            self.person_state[item.subject] = (key,item.captured,run,item.frame,persons)
        trajectory.record(self.store, item, snapshot.get('run') or item.frame, persons)
        if not self.field_organizer:
            return
        persons = current_tracks(persons, item.captured)
        anonymous = field_tracks.anonymous({'tracks': persons})
        last = self.person_delivery.get(item.subject)
        # Only treat identity transitions involving a real named person (confirmed/candidate/object_id)
        # as urgent; unbound anonymous faces flickering familiar<->conflict stay on regular cadence.
        named_identity = tuple((p['track'],p['identity_status'],p['object_id'],p.get('withheld_object_id',''))
                               for p in persons if p['object_id'] or p.get('withheld_object_id'))
        identity = tuple((p['track'],p['identity_status'],p['object_id'],p.get('withheld_object_id',''))
                         for p in persons if p['identity_status'] in ('confirmed','candidate')
                         or p['object_id'] or p.get('withheld_object_id'))
        track_sig = tuple(
            (
                p['track'],
                p['presence'],
                p['identity_status'],
                p['object_id'],
                round((p['box'][0] + p['box'][2]) * 5),
                round((p['box'][1] + p['box'][3]) * 5),
            )
            for p in persons[:8]
        )
        last_sig = last[3] if last and len(last) > 3 else None
        stationary = bool(last and last[0] == delivery_scope and last_sig == track_sig)
        interval = 30.0 if stationary else trajectory.DELIVERY_INTERVAL
        due = not last or last[0] != delivery_scope or item.captured >= last[1] + interval - 1e-6
        identity_changed = bool(identity or last and last[2]) and (not last or last[2]!=identity)
        confirmed_owners = tuple(sorted({
            p['object_id'] for p in persons
            if p['object_id'] and p['identity_status'] == 'confirmed' and p['presence'] == 'present'
        }))
        last_confirmed = last[4] if last and len(last) > 4 else ()
        # Only escalate urgently to DeepSeek field organizer when the set of confirmed present
        # named people actually changes; transient status flicker stays on local quick-look cadence.
        urgent_identity = bool(confirmed_owners != last_confirmed and (confirmed_owners or last_confirmed))
        # Publish a detection/disappearance immediately, even inside the motion
        # throttle. A last empty snapshot is a visibility measurement, too.
        visibility_changed = bool(last and
            {(p[0], p[1]) for p in last_sig or ()} != {(p[0], p[1]) for p in track_sig})
        if not (identity_changed or visibility_changed or due and persons):
            return
        path = trajectory.read(self.store, item.subject, item.frame, last[1] if last and last[0]==delivery_scope else None)
        if not path:
            return
        names = self.store.known_visual_names()
        conflicts = tuple(dict.fromkeys(key for person in persons if person['identity_status'] == 'conflict'
                          for key in (f"T{person['track']}", names.get(person['withheld_object_id'])) if key))
        marks = {'confirmed':'已确认','candidate':'候选','familiar':'熟悉但未认准','unknown':'未知','conflict':'冲突'}
        text = '；'.join(f"T{p['track']} {'现在在场' if p['presence']=='present' else '暂未看见'}，"
                        f"最后所见距采样{item.captured-p['last_seen']:.1f}秒，"
                        f"位置{[round(v*100) for v in p['box']]}，"
                        f"身份{marks[p['identity_status']]} {names.get(p['object_id'],'')}".strip() for p in persons[:8])
        text = path['text'] if anonymous else path['text'] + (' 身份线索：' + text if text else '')
        face_frame = snapshot.get('face_frame', '')
        evidence = list(dict.fromkeys(ref for ref in (item.frame,face_frame,*path['evidence']) if ref))
        self._field_material(item.subject,item.frame,item.captured,'人物',{PEOPLE:text,'evidence':evidence,'capture_id':key[2],
            'owners':{p['object_id']:names.get(p['object_id'],'已确认人物') for p in persons
                      if p['object_id'] and p['identity_status']=='confirmed' and p['presence']=='present'},
            'segments':path['segments'], 'tracks':persons,'trajectory':True,'urgent':bool(urgent_identity),'suggestion':'更新轨迹', 'material_id':f'{item.frame}:{stage}:{face_frame}', 'conflicts':conflicts})
        self.person_delivery[item.subject] = (delivery_scope,item.captured if due else last[1],identity,track_sig,confirmed_owners)

    def _room_material(self, subject, frame, captured, review):
        from jshi.situation.field import PLACE
        location = ('相机所在房间已确认：' + review['place'] if review['status'] == 'confirmed' else
                    '已到达新的空间，地点名称待确认' if review['status'] == 'new' else '所在位置待确认')
        self._field_material(subject, frame, captured, '固定场景', {
            '原描述': review['seen'],
            PLACE:location + '。复核依据：' + '；'.join(review['basis']) + '。画面看到：' + review['seen'],
            'suggestion':'刷新' if review.get('change') == '无新增' else '新增',
            'evidence':[view['frame'] for view in review['views']], 'capture_id':review.get('capture_id',''),'place_name':review.get('place','')
        }, place=review['place_id'])

    def _brief_contact(self, subject, frame, text, *, presence=None):
        if not self.on_update or self.closed:
            return
        # Keep the quick interaction separately from the consolidated view.
        field = {'contact':text, 'initiative':text, 'spatial_observation':''}
        if presence and presence.recognized_again:
            field.update(presence_change='recognized_again', presence_since=presence.since)
        elif presence:
            field.update(presence_change='detected' if presence.present else 'not_detected',
                         presence_since=presence.since, initiative=text if presence.present else '')
        event = self.store.publish(subject,frame,text,reason='brief_contact',model='local',
                                   make_current=False,field=field)
        # A presence return or re-identification should wake fast-thinking directly
        # without waiting on an urgent field_organizer round-trip. Ordinary track
        # evidence already goes to the organizer through the people worker.
        if self.field_organizer and text and not presence:
            from time import time as _now
            from jshi.situation.field import EVENTS
            try:
                capture_id = (self.store.frame(frame, subject) or {}).get('capture_id', '')
            except KeyError:
                capture_id = ''
            captured = event['captured'] if event else _now()
            self._field_material(
                subject, frame, captured, '快看',
                {
                    EVENTS: text, 'evidence': [frame], 'urgent': True,
                    'trigger': '对匠石示意',
                    **({'capture_id': capture_id} if capture_id else {}),
                },
            )
        if event and self.on_update:
            self.on_update(event)

    def _face_observation(self, subject, frame):
        """Use the completed face measurement without scheduling a semantic look."""
        self._presence_update(subject, frame)
        sayhello = getattr(self, 'sayhello', None)
        if sayhello is None:
            return
        demands = [r for r in sayhello.observations.active_requests(subject)
                   if r.evidence_kind == 'presence']
        if not demands:
            return
        try:
            from .evidence import confirmed_object_ids
            view = self.store.frame(frame, subject)
            if view['source'] == 'photo':
                return
            captured = view['captured']
            analysis = self.store.evidence(frame, subject)
            sayhello.record_vision_observation(
                subject, frame_id=frame, captured_at=captured, description='', requests=demands,
                confirmed_object_ids=confirmed_object_ids(analysis, frame, captured),
            )
        except Exception:
            logging.getLogger(__name__).warning('Failed to process SayHello face evidence', exc_info=True)

    def _presence_update(self, subject, frame):
        if not self.on_update:
            return
        from .contact import PresenceChange, recent_presence, recognized_return
        interval = max(PERSON_INTERVAL if self.people else self.config.sample_seconds, 2.5)
        confirmed_face = False
        frame_at = None
        with self.store.db() as conn:
            change = recent_presence(conn, subject, frame, interval)
            if not change and self.people and self.config.face_enabled:
                change = recognized_return(conn, subject, frame, interval)
            stream = ''
            if change:
                row = conn.execute(
                    'select field_stream from frames where id=? and subject=?', (change.frame, subject),
                ).fetchone()
                stream = row[0] if row else ''
            if change and change.present and not change.recognized_again and self.config.face_enabled:
                frame_row = conn.execute(
                    'select captured from frames where id=? and subject=?', (frame, subject),
                ).fetchone()
                frame_at = frame_row[0] if frame_row else change.captured
                face_rows = conn.execute(
                    "select data from evidence where frame=? and module='face' and json_extract(data,'$.status')='completed'",
                    (frame,),
                ).fetchall()
                for (raw,) in face_rows:
                    try:
                        payload = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    faces = (payload.get('result') or {}).get('faces', ())
                    if any(
                        f.get('object_id')
                        and f.get('identity_status') == 'confirmed'
                        and not f.get('ambiguous')
                        and not f.get('track_disagreement')
                        for f in faces
                    ):
                        confirmed_face = True
                        break
        if not change:
            return
        # The change belongs to the frame where presence flipped, which can be
        # earlier than the frame that completed the evidence (face arriving late).
        key = (subject, stream, change.frame, bool(change.present))
        emit = None
        with self.lock:
            if key not in self._presence_sent:
                self._presence_sent.add(key)
                if len(self._presence_sent) > 64:
                    self._presence_sent = set(list(self._presence_sent)[-32:])
                if confirmed_face and frame == change.frame:
                    self._presence_identified.add(key)
                    if len(self._presence_identified) > 64:
                        self._presence_identified = set(list(self._presence_identified)[-32:])
                emit = change
            elif (change.present and not change.recognized_again and confirmed_face
                  and key not in self._presence_identified
                  and (frame != change.frame or time() - change.captured > 0.5)):
                self._presence_identified.add(key)
                if len(self._presence_identified) > 64:
                    self._presence_identified = set(list(self._presence_identified)[-32:])
                emit = PresenceChange(
                    frame,
                    frame_at if frame_at is not None else change.captured,
                    change.text,
                    True,
                    change.since,
                    recognized_again=True,
                )
            else:
                return
        self._brief_contact(subject, emit.frame, emit.text, presence=emit)

    @property
    def model_name(self):
        return getattr(getattr(self.model, 'route', None), 'name', self.config.model)

    def _local_reason(self, key, changed, capture_id, *, has_person=None):
        with self.lock:
            timing = self.local_timing.get(key)
            group = (*key, capture_id)
            if changed:
                return 'initial' if timing is None and self.online_future is None else 'scene_change'
            if group in self.online_pending:
                return self.online_pending[group].reason
            if timing is None:
                if group == self.online_active:
                    return None
                pending = [job for t, job in self.online_pending.items() if t[:3] == group]
                return None if pending and all(job.reason == 'initial' for job in pending) else 'initial'
            if group == self.online_active:
                return None
            started, elapsed = timing
            if has_person is None:
                yolo = self._yolo_state.get(key)
                if yolo and (monotonic() - yolo.get('mono', 0.0)) <= 30.0:
                    has_person = bool(yolo.get('has_person'))
            sayhello = getattr(self, 'sayhello', None)
            if (sayhello is not None and not sayhello.shadow_mode and key[1] != 'photo'
                    and monotonic() >= started + max(self.config.local_refresh_seconds, 2.5 * elapsed)
                    and sayhello.has_due_observation(key[0], include_presence=getattr(self, 'people', None) is None)):
                return 'observation_demand'
            if has_person is True:
                interval = max(self.config.local_refresh_seconds, self.config.static_person_refresh_seconds, 2.5 * elapsed)
            elif has_person is False:
                interval = max(self.config.local_refresh_seconds, self.config.static_empty_refresh_seconds, 5.0 * elapsed)
            else:
                interval = max(self.config.local_refresh_seconds, 1.5 * elapsed)
            return 'periodic_refresh' if monotonic() >= started + interval else None

    def _shared_vision(self):
        return bool(self.brief_worker and getattr(self.brief_worker.model, 'shares_field_endpoint', self.local_model))

    def _submitted_view_change(self, subject, source, capture_id, view, semantic):
        # Compare accepted images before coalescing. Keeping one reference until
        # a measurable change also lets individually tiny shifts accumulate.
        if view is None:
            self.submitted_views.pop(subject, None)
            return False, False, None
        previous = self.submitted_views.get(subject)
        if previous is None or previous[:2] != (source, capture_id):
            self.submitted_views[subject] = (source, capture_id, view)
            return True, False, True  # Keep the first view as a comparison point.
        broad, local, changed = ChangeDetector.view_changes(previous[2], view)
        if broad or changed or (local and semantic):
            self.submitted_views[subject] = (source, capture_id, view)
        return broad, local, changed

    def submit(self, subject, data, captured, source='visual', *, clock=None, on_gaze=None):
        independent = self.people is not None and source != 'photo'
        capture_id = (clock or {}).get('capture_id', '')
        scope = (source, capture_id)
        superseded = None
        view = None
        if (self.config.face_enabled or self._shared_vision()) and source != 'photo':
            normalized, view = self.store.prepare_image(data, with_preview=True)
        else:
            normalized = self.store.prepare_image(data)
        with self.ingress_lock:
            with self.lock:
                if self.closed:
                    raise RuntimeError('vision closed')
                if independent:
                    if subject not in self.sample_clocks:
                        self.sample_clocks[subject] = (CaptureClock(PERSON_INTERVAL), CaptureClock(ENVIRONMENT_INTERVAL))
                    person_clock, environment_clock = self.sample_clocks[subject]
                person_due = not independent or person_clock.due(scope, captured)
                environment_due = not independent or environment_clock.due(scope, captured)
                frame = self.store.add_prepared_frame(subject, normalized, captured, source, live_sample=True,
                                                      environment_sample=environment_due, person_sample=person_due,
                                                      defer_current=self.config.face_enabled and not independent, **(clock or {}))
                if frame is None:
                    return False
                if independent and person_due:
                    person_clock.accept(scope, captured)
                if independent and environment_due:
                    if environment_clock.scope != scope:
                        self.local_timing.pop((subject,source), None)
                        self.last_online.pop((subject,source), None)
                    environment_clock.accept(scope, captured)
                semantic = bool(self.modules.modules or self.config.detector == 'yolo'
                                or hasattr(self.detector, 'raw_classes'))
                witness, local_change, pixel_change = (self._submitted_view_change(subject, source, capture_id, view, semantic)
                                                       if environment_due else (False, False, None))
                now_mono = monotonic()
                if self.brief_worker and (not self.config.face_enabled or independent):
                    idle = False
                    if independent and view is not None:
                        # A camera tick between environment samples is not a change.
                        last = self._last_visual_change.setdefault(subject, now_mono)
                        idle = now_mono - last >= 30.0
                        changed = witness or pixel_change or local_change
                        if idle and not environment_due:
                            # Catch brief gestures without advancing the slow observer's reference.
                            previous = self.submitted_views.get(subject)
                            changed = not previous or previous[:2] != scope or any(
                                ChangeDetector.view_changes(previous[2], view))
                        if changed:
                            self._last_visual_change[subject] = now_mono
                            idle = False
                    self.brief_worker.submit(subject, frame, captured, evidence=() if independent else None, idle=idle)
                item = _Sample(subject, normalized, captured, source, clock, witness, pixel_change, on_gaze, frame)
                if person_due and (self.people or not self.config.face_enabled):
                    group = (subject, source, frame if source == 'photo' else capture_id)
                    retain = not independent and (witness or (local_change and semantic))
                    superseded = self.pending.pop(group, None) if retain else self.pending.get(group)
                    if superseded and pixel_change is False and superseded.pixel_change:
                        # The new sample inherits an ordinary refresh already
                        # measured on the frame it replaces in the local queue.
                        item = item._replace(pixel_change=True)
                    self.pending[(*group, frame) if retain else group] = item
                    if self.future is None or self.future.done():
                        self.future = self.executor.submit(self._drain)
            if independent and environment_due and self.config.cloud_enabled:
                key = (subject, source)
                with self.lock:
                    yolo = self._yolo_state.get(key)
                    yolo_fresh = bool(yolo and (monotonic() - yolo.get('mono', 0.0)) <= 30.0)
                    has_person = bool(yolo.get('has_person')) if yolo_fresh else None
                    yolo_changed = bool(yolo.get('changed')) if yolo_fresh else False
                    timing = self.local_timing.get(key)
                    # Gate subtle person local_change to >=6s so camera noise doesn't spam 4B VL every 3s.
                    person_local_due = bool(
                        has_person and local_change
                        and (timing is None or monotonic() >= timing[0] + 6.0)
                    )
                    effective_changed = bool(witness or pixel_change or yolo_changed or person_local_due)
                    if yolo_fresh and yolo_changed:
                        yolo['changed'] = False
                if effective_changed and time() - self.last_archive.get(key, 0) >= self.config.archive_seconds:
                    self.store.archive(frame)
                    self.last_archive[key] = time()
                if self.local_model and self.config.refresh_strategy == 'auto':
                    reason = self._local_reason(key, effective_changed, capture_id, has_person=has_person)
                else:
                    elapsed = time() - self.last_online.get(key, 0)
                    reason = 'change_or_refresh' if elapsed >= self.config.refresh_seconds or (
                        (effective_changed or local_change) and elapsed >= self.config.cooldown_seconds) else None
                if reason:
                    self.last_online[key] = time()
                    self._schedule_online(subject, frame, [], key, reason, capture_id=capture_id)
            if independent and not person_due:
                self.store.protect(frame, False)
            if self.config.face_enabled and not self.people:
                # Every accepted image gets its own local face attempt before
                # it becomes visible to JEV. Only semantic inference coalesces.
                # Reserve the shared endpoint until the ready frame is handed
                # to the brief worker, bounded by the original capture deadline.
                if self.brief_worker:
                    with self.brief_worker.preparing_sample(captured):
                        self._process_sample(item)
                else:
                    self._process_sample(item)
            elif superseded:
                self.store.protect(superseded.frame, False)
                self.store.cleanup(scheduled=True)
            return True

    def _process_sample(self, item):
        try:
            capture_id = (item.clock or {}).get('capture_id', '')
            if (item.source == 'photo' and not self.config.face_enabled
                    and not self.store.frame_is_live(item.subject, item.frame, capture_id)):
                # Interpret the accepted attachment without rewinding the live detector.
                if self.config.cloud_enabled:
                    self._schedule_online(item.subject, item.frame, [], (item.subject, item.source), 'initial',
                                          capture_id=capture_id, independent=True)
                return
            result = self.process(item.subject, item.image, item.captured, item.source, item.clock,
                                  background=True, accepted_frame=item.frame,
                                  view_witness=item.view_witness, pixel_change=item.pixel_change, on_gaze=item.on_gaze)
            if result and self.on_update:
                self.on_update(result)
        finally:
            self.store.protect(item.frame, False)
            self.store.cleanup(scheduled=True)

    def _drain(self):
        while True:
            with self.lock:
                if not self.pending:
                    self.future = None
                    return
                _, item = self.pending.popitem(last=False)
            try:
                self._process_sample(item)
            except Exception as exc:
                self.store.error(item.subject, exc)

    def process(self, subject, data, captured, source='visual', clock=None, *, background=False, accepted_frame=None,
                view_witness=False, pixel_change=None, on_gaze=None):
        normalized = data if accepted_frame else self.store.prepare_image(data)
        # Detector state must not cross subjects or physical input sources.
        key = (subject, source)
        independent = self.people is not None and accepted_frame is not None and source != 'photo'
        capture_id = (clock or {}).get('capture_id', '')
        local = self.local_model
        adaptive = local and self.config.cloud_enabled and self.config.refresh_strategy == 'auto'
        last_sample = self.previous.get(('last_sample', subject))
        same_capture = last_sample is not None and last_sample[2] == capture_id
        if adaptive and same_capture and captured <= last_sample[0]:
            return None
        self.previous[('last_sample', subject)] = (captured, source, capture_id)
        detector_key = (key, capture_id)
        comparable = bool(capture_id and source != 'photo' and same_capture and last_sample[1] == source
                          and last_sample[0] < captured and self.previous.get('_detector_key') == detector_key)
        if self.detector is None or self.previous.get('_detector_key') != detector_key:
            if self.people:
                self.people.reset()
            if self.previous.get(('capture', key)) != capture_id:
                if not independent:
                    with self.lock:
                        self.local_timing.pop(key, None)
                    self.last_online.pop(key, None)
                    self.last_archive.pop(key, None)
                self.previous.pop(('image', key), None)
                self.previous.pop(('modules', key), None)
                self.previous[('capture', key)] = capture_id
            if self.detector is None or '_detector_key' in self.previous:
                self.detector = YoloDetector(self.config.weights) if self.config.detector == 'yolo' else ChangeDetector()
            self.previous['_detector_key'] = detector_key
        prior_classes = getattr(self.detector, 'raw_classes', None)
        if pixel_change is not None and type(self.detector) is ChangeDetector:
            detections, changed = [], pixel_change
        else:
            detections, changed = self.detector.detect(normalized)
        classes_changed = (prior_classes is not None and self._shared_vision()
                           and prior_classes != self.detector.raw_classes)
        raw_person_count = getattr(self.detector, 'raw_person_count', None)
        person_returned = False
        if isinstance(self.detector, YoloDetector) or raw_person_count is not None:
            has_person = bool((raw_person_count or 0) > 0 or any(d.get('class') == 'person' for d in detections))
            with self.lock:
                prev_yolo = self._yolo_state.get(key)
                person_returned = bool(prev_yolo is not None and not prev_yolo.get('has_person') and has_person)
                self._yolo_state[key] = {
                    'mono': monotonic(),
                    'changed': bool(changed or classes_changed or (prev_yolo and prev_yolo.get('has_person') != has_person)),
                    'has_person': has_person,
                }
        field_witness = view_witness or classes_changed
        if (accepted_frame and source != 'photo' and (independent or not self.config.face_enabled)
                and not self.store.frame_is_live(subject, accepted_frame, capture_id)):
            return None
        if independent and on_gaze:
            people = [d for d in detections if d.get('class') == 'person']
            # The tracker can temporarily withhold a second person detected in this frame.
            on_gaze(_gaze_point(people, body=True) if raw_person_count in (None, 1) else None)
        from dataclasses import asdict
        from .evidence import VisualEvidence
        if isinstance(self.detector, ChangeDetector):
            detector_kind = 'pixels'
        elif isinstance(self.detector, YoloDetector):
            detector_kind = 'yolo'
        else:
            detector_kind = 'local'
        def local_evidence(frame):
            rows = [asdict(VisualEvidence('local_detection', frame, captured, 'completed',
                    {'detections':detections, 'changed':bool(changed), 'detector':detector_kind,
                     'comparable':comparable, **({'raw_person_count':raw_person_count} if raw_person_count is not None else {})}, time()))]
            if not self.config.face_enabled:
                rows.append(asdict(VisualEvidence('face',frame,captured,'not_run',{'reason':'disabled','faces':[]},time())))
            return rows
        recorded = bool(accepted_frame and (independent or not self.config.face_enabled))
        if recorded:
            # Stable samples can bypass semantic refresh and still have useful
            # local measurements for a text-only JEV request.
            if self.store.add_evidence(subject, accepted_frame, local_evidence(accepted_frame)) and raw_person_count is not None:
                self._presence_update(subject, accepted_frame)
            if independent:
                self.people.tracked(_Sample(subject, normalized, captured, source, clock, view_witness,
                                            pixel_change, None, accepted_frame), detections, raw_person_count)
                if person_returned and self.brief_worker:
                    self._last_visual_change[subject] = monotonic()
                    self.brief_worker.submit(subject, accepted_frame, captured, evidence=(), idle=False)
                # The environment sample has already been admitted on its own clock.
                extra = self.tracking_modules.analyze(normalized, accepted_frame, captured, subject=subject,
                        detections=detections, track_view=(source, capture_id), raw_person_count=raw_person_count)
                if extra:
                    self.store.add_evidence(subject, accepted_frame, extra)
                return None
        current = self.store.latest(subject)
        source_changed = current and current.get('envelope', {}).get('source') != source
        if adaptive and last_sample:
            source_changed = not same_capture or source != last_sample[1]
        if accepted_frame and source == 'photo':
            source_changed = True  # Each attachment starts its own view.
        if changed or source_changed or field_witness:
            with self.lock:
                self.dirty[key] = captured
        refresh_due = time()-self.last_online.get(key, 0) >= self.config.cooldown_seconds and (
            not current or key in self.dirty)
        extra_modules = bool(self.modules.modules)
        if adaptive:
            refresh_due = self._local_reason(key, changed or source_changed or field_witness, capture_id)
            if not refresh_due and not extra_modules:
                return None
        from hashlib import sha256
        image_signature = sha256(normalized).hexdigest()
        if (not adaptive and not current and not extra_modules and not changed and not source_changed
                and self.previous.get(('image',key)) == image_signature
                and time()-self.last_online.get(key,0) < self.config.cooldown_seconds):
            # While the first cloud observation is pending, identical frames add
            # no evidence. Keep the pending photo instead of churning the database.
            return None
        if current and not source_changed and not changed and not refresh_due and not extra_modules:
            # Sampling continues, but an unchanged scene creates no saved image,
            # archive or snapshot, even when the periodic archive timer expires.
            return None
        frame = accepted_frame or self.store.add_prepared_frame(subject, normalized, captured, source,
                                                             defer_current=self.config.face_enabled, **(clock or {}))
        if frame is None:  # The capture ended while this worker was processing the image.
            return None
        if source_changed:
            current = None
        self.previous[('image',key)] = image_signature
        track_view = (source, capture_id) if capture_id and source != 'photo' else None
        try:
            modules = self.tracking_modules if independent else self.modules
            evidence = modules.analyze(normalized, frame, captured, subject=subject,
                                            detections=detections, track_view=track_view,
                                            raw_person_count=raw_person_count, view_changed=view_witness)
            if not recorded:
                evidence = [*local_evidence(frame), *evidence]
            if evidence and not self.store.add_evidence(subject, frame, evidence, publish_sample=self.config.face_enabled):
                return None
            if on_gaze and self.config.face_enabled and not independent:
                faces = [face for row in evidence if row['module'] == 'face' and row['status'] == 'completed'
                         for face in (row['result'] or {}).get('faces', ())]
                on_gaze(_gaze_point(faces, body=False))
            if accepted_frame and self.config.face_enabled and not independent and self.brief_worker:
                if self.config.five_frame and source != 'photo':
                    self.brief_worker.submit(subject,frame,captured,evidence=evidence)
                else:
                    self.brief_worker.submit(subject,frame,captured)
            if not recorded and capture_id and source != 'photo' and (raw_person_count is not None or self.config.face_enabled):
                self._presence_update(subject, frame)
        finally:
            if not accepted_frame and self.config.face_enabled:
                self.store.protect(frame,False)
        import json
        summary = []
        for row in evidence:
            if row['module'] == 'local_detection' or (row['module'] == 'face' and not self.config.face_enabled):
                continue
            value = row['result']
            if row['module'] == 'face' and isinstance(value, dict):
                value = [(f.get('face'), f.get('object_id')) for f in value.get('faces', ())]
            summary.append((row['module'], row['status'], value))
        signature = json.dumps(summary, ensure_ascii=False, sort_keys=True)
        previous_signature = self.previous.get(('modules',key))
        module_changed = previous_signature is not None and signature != previous_signature
        self.previous[('modules',key)] = signature
        if module_changed:
            changed = True
            with self.lock:
                self.dirty[key] = captured
        old_frame = self.last_frame.get(subject)
        self.last_frame[subject] = frame
        if old_frame and not accepted_frame:
            self.store.discard_frame(subject, old_frame)
        identity = lambda rows: sorted((d.get('class', ''), d.get('track') or 0) for d in rows)
        if source_changed or (changed and (not detections or any(d.get('confidence', 0) < .5 for d in detections)
                        or not current or identity(detections) != identity(current['detections']))):
            with self.lock:
                self.dirty[key] = captured
        online = time() - self.last_online.get(key, 0) >= self.config.cooldown_seconds and (
            not current or key in self.dirty or time() - self.last_online.get(key, 0) >= self.config.refresh_seconds)
        online = online and self.config.cloud_enabled
        reason = 'initial' if not current else 'change_or_refresh'
        if adaptive:
            reason = self._local_reason(key, changed or source_changed or field_witness, capture_id)
            online = bool(reason)
        elif accepted_frame and source == 'photo':
            online = self.config.cloud_enabled  # Explicit attachments still use the route's hourly budget.
        archive = (changed or source_changed or not current) and time() - self.last_archive.get(key, 0) >= self.config.archive_seconds
        if not online and not archive and not changed:
            if not accepted_frame:
                self.store.discard_frame(subject, frame)
            return None
        if archive:
            self.last_archive[key] = time()
            self.store.archive(frame)
        prior_detections = self.previous.get(key)
        targets_changed = (prior_detections is not None and identity(detections) != identity(prior_detections))
        self.previous[key] = detections
        if online:
            self.last_online[key] = time()  # Also limits repeated API failures.
            if background:
                self._schedule_online(subject, frame, detections, key, reason, capture_id=capture_id,
                                      independent=module_changed or targets_changed or field_witness or source == 'photo')
                if not accepted_frame:
                    self.store.cleanup(scheduled=True)
                return None
            if not local and not self.store.claim_call(subject):
                self.store.cleanup(scheduled=True)
                self.store.error(subject, '视觉模型达到每小时调用上限，保留已有环境信息')
                return None
            result = self._observe_and_publish(subject, frame, detections, key, reason)
        elif not adaptive and ((current and changed) or (not current and not self.config.cloud_enabled)):
            result = self.store.publish(subject, frame, current['description'] if current else '仅有本地视觉检测，尚未完成语义观察。', detections, 'local_detection', 'local',
                                        described_at=current['described_at'] if current else 0, change_degree='low' if current else 'unknown', change_reason='本地检测更新，环境描述未更新')
        else:
            result = None
        if not accepted_frame and not archive and not result:
            self.store.discard_frame(subject, frame)
        if not accepted_frame:
            self.store.cleanup(scheduled=True)
        return result

    def _clear_dirty(self, key, captured):
        with self.lock:
            if self.dirty.get(key, 0) <= captured:
                self.dirty.pop(key, None)

    def _observe(self, subject, frame, current):
        if hasattr(self.model, 'observe'):
            value = self.model.observe(self.store.image(frame, subject))
            return value['description'], 'unknown', '未提供历史比较材料，仅完成当前观察。'
        # Older/custom providers may supply text only: no inferred retention grade.
        return self.model.describe(self.store.image(frame, subject)), 'unknown', ''

    def _observe_and_publish(self, subject, frame, detections, key, reason, *, segmented=False):
        started = monotonic()
        self.store.set_observation_status(frame, 'observing')
        try:
            return self._run_observation(subject, frame, detections, key, reason, segmented=segmented)
        finally:
            self.store.set_observation_status(frame, 'sampled')
            if self.local_model:
                with self.lock:
                    self.local_timing[key] = (started, monotonic() - started)

    def _run_observation(self, subject, frame, detections, key, reason, *, segmented=False):
        from . import slow_views
        from .contact_sheet import sample_time
        group = None
        field = None
        if isinstance(self.model, VisionModel):
            view = self.store.frame(frame, subject)
            captured = view['captured']
            recent = self.store.recent_field(subject, anchor_frame=frame, include_anchor=False)
            current_view = dict(recent['anchor_context'],frame=frame)
            if self.field_organizer:
                summarize = getattr(self.field_organizer, 'vision_summary', self.field_organizer.summary)
                current_view['field_summary'] = summarize(subject,captured,view['capture_id'],recent.get('place_start',0))
            if view['source'] == 'photo':
                pages = [{'frame':frame, 'captured':captured, 'description':'', 'image':self.store.image(frame,subject)}]
            else:
                segment_since = getattr(current_view.get('field_summary'), 'segment_since', None)
                group = slow_views.prepare_group(self.store, subject, view, live_field=bool(self.field_organizer),
                                                 segment_since=segment_since)
                if group is None:
                    return None
                pages = group.views
            if self.people:
                for page in pages:
                    if page['frame'].startswith('video-'):
                        continue
                    try:
                        tracks = self.people.at_frame(subject, page['frame'])
                    except KeyError:
                        continue  # Saved group pixels can outlive the tracker sample.
                    page['aligned_tracks'] = tracks if len(pages) > 1 else single_frame_tracks(tracks)
                current_view['aligned_tracks'] = pages[-1].get('aligned_tracks', [])
                from . import trajectory
                since = pages[0]['captured'] if len(pages) > 1 else None
                if summary := trajectory.compact_summary(self.store, subject, frame, since=since):
                    current_view['trajectory_summary'] = summary
            def still_current():
                return not self.closed and (view['source'] == 'photo' or
                                            self.store.frame_is_live(subject, frame, view['capture_id']))
            brief_scope = self.store._brief_scope(subject, frame) if group else None
            quick = slow_views.window_notes(self.store, subject, frame, group.previous, scope=brief_scope,
                                            since=pages[0]['captured'] if self.field_organizer else None) if brief_scope else []
            if group and self.field_organizer:
                observed = slow_views.observe_live(self.model, group, current_view, quick=quick,
                                                    shared=segmented, still_current=still_current,
                                                    local=self.local_model)
            else:
                observed = self.model.observe_group(pages, current_view, quick=quick,
                                                    shared=segmented, still_current=still_current)
            if not still_current():
                return None
            if group and len(pages) == slow_views.CAPACITY:
                group.retire = pages[observed['retire_image']-1]['frame']
            compared = pages[observed['reference_image']-1]['frame'] if len(pages) > 1 and observed.get('reference_image') else ''
            description = observed['description']
            relation = observed['scene_relation']
            change_reason = observed['change_reason']
            within_scene = observed['change_degree'] if relation == 'same' else 'unknown'
            # Existing snapshot readers, change notifications and historical selections
            # use high for a confirmed cut. Keep both independent judgments in the field.
            degree = 'high' if relation == 'new' else within_scene
            from .model import OBSERVER_MOTIONS
            contact = observed.get('contact')
            contact = contact.strip()[:240] if isinstance(contact, str) else ''
            if contact.rstrip('。') in ('无','无明确招呼'):
                contact = ''
            check = observed.get('next_check')
            check = check.strip()[:240] if isinstance(check, str) else ''
            field = {'contact': contact,
                     'independent_view': observed.get('independent_view') is True,
                     'scene_relation': relation, 'change_degree': within_scene,
                     'previous_frame':compared,
                     'next_check': '' if check.rstrip('。') == '无' else check}
            place_relation = observed.get('place_relation', 'same' if relation == 'same' else 'unknown')
            if not compared or place_relation not in ('same', 'changed'):
                place_relation = 'unknown'
            if self.room_review and place_relation == 'changed' and observed.get('arrival_kind') != '穿过空间边界':
                place_relation = 'unknown'
            field['place_relation'] = place_relation
            if place_relation == 'changed':
                field.update(arrival_kind=observed.get('arrival_kind',''), arrival_detail=observed.get('arrival_detail',''))
            people = observed.get('people_observation')
            if isinstance(people,str) and people.strip():
                field['people_observation'] = people.strip()
            spatial = observed.get('spatial_observation')
            if isinstance(spatial,str) and len(spatial.strip())<=160:
                field['spatial_observation'] = spatial.strip()
            motion = observed.get('observer_motion')
            basis = observed.get('observer_basis')
            if motion in OBSERVER_MOTIONS and isinstance(basis, str):
                field.update(observer_motion=motion, observer_basis=basis[:200])
            if compared and (relation == 'uncertain' or place_relation == 'unknown'):
                field['comparison_anchor'] = compared
            field.update(slow_views.change_record(observed.get('changes',()), pages, self.config.field_text_chars, quick))
            for review in ('visual_correction', 'visual_recheck'):
                if review in observed:
                    field[review] = observed[review]
            if brief_scope:
                field['notes_revision'] = brief_scope['revision']
            if view['source'] != 'photo':
                scope = (subject, view['source'], view['capture_id'])
                field['initiative'] = self.contacts.observe(scope, captured, interaction=contact,
                    question=field['next_check'], image=view['asset'])
        else:
            description, degree, change_reason = self._observe(subject, frame, None)
        model = getattr(getattr(self.model, 'response', None), 'model', self.model_name)
        if self.people and not detections:
            measured = next((row for row in self.store.evidence(frame, subject)
                             if row['module'] == 'local_detection' and row['status'] == 'completed'), {})
            detections = (measured.get('result') or {}).get('detections', [])
        result = self.store.publish(subject, frame, description, detections, reason, model,
                                    change_degree=degree, change_reason=change_reason, field=field, slow_group=group)
        if result is None and key[1] == 'photo':
            # A manual attachment still needs its own description after another
            # attachment or the camera becomes current. Never signal a live update.
            self.store.publish(subject, frame, description, detections, reason, model,
                               change_degree=degree, change_reason=change_reason, field=field, make_current=False)
        if result:
            view = self.store.frame(frame, subject)
            captured = view['captured']
            sayhello = getattr(self, 'sayhello', None)
            requests = (sayhello.observations.active_requests(subject)
                        if sayhello is not None and view['source'] != 'photo' else ())
            if self.people is not None:
                requests = [r for r in requests if r.evidence_kind != 'presence']
            # A newly observed static frame can still be relevant to an open
            # watch. Share this one sample across all due visual watches.
            watch_due = any(r.evidence_kind == 'field_watch' and r.created_at <= captured
                            and r.is_due(captured) and not sayhello.shadow_mode for r in requests)
            if field and view['source'] != 'photo':
                from jshi.situation.field import PLACE, PEOPLE, EVENTS, QUESTIONS
                material = {PLACE:field.get('spatial_observation'), PEOPLE:field.get('people_observation') or field.get('contact'),
                            EVENTS:field.get('scene_account'), QUESTIONS:field.get('next_check')}
                from .scene import current_place_id
                if self.room_review:
                    self.room_review.submit(subject, result)
                if self.room_review or self.field_organizer:
                    material.pop(QUESTIONS)
                    material['capture_id'] = view['capture_id']
                    from .look_result import look_decision
                    material.update(look_decision(observed,current_view.get('field_summary')))
                    material.setdefault('suggestion',observed.get('field_suggestion','无'))
                    if look := material.get('look'):
                        if field.get('place_relation')=='changed':
                            look.update(place_start=recent['anchor_seq'],target=None)
                            material['suggestion'] = '新增' if look['delta'] else '无'
                        material[look['section']] = material.get(look['section']) or observed['description']
                if field.get('place_relation') == 'changed':
                    # Routine camera pan / view change stays on local quick-look + regular
                    # cadence instead of urgently triggering DeepSeek on every turn.
                    material.update(trigger='突然换场')
                material['evidence'] = list(dict.fromkeys([frame, *(r['frame'] for r in field.get('scene_account_sources', ()))]))
                material['evidence_by_part'] = {PLACE:[frame], PEOPLE:[frame], EVENTS:material['evidence']}
                if 'visual_recheck' in field:
                    material['visual_recheck'] = field['visual_recheck']
                if correction := field.get('visual_correction'):
                    proof = [source['frame'] for source in correction['sources']]
                    material.update(visual_correction=correction, urgent=True, trigger='归属纠正')
                    material['evidence'] = list(dict.fromkeys([*material['evidence'], *proof]))
                    material['evidence_by_part'].update({PLACE: proof, PEOPLE: proof})
                material['observed_since'] = pages[0]['captured'] if group else captured
                if field.get('scene_since') is not None:
                    material['observed_since'] = min(material['observed_since'],field['scene_since'])
                material['原描述'] = description
                material['independent_view'] = field['independent_view']
                material['observation_frames'] = [page['frame'] for page in pages]
                # The ongoing scene can predate every image and note actually
                # used to produce this observation. Keep both clocks.
                material['observation_since'] = min(
                    [pages[0]['captured'], *(note['since'] for note in quick if note.get('since'))])
                if field['independent_view']:
                    if field.get('scene_account'):
                        material['_process_window'] = {
                            'observation_frames': material['observation_frames'],
                            'observation_since': material['observation_since'],
                            'observed_since': material['observed_since'],
                            'independent_view': False,
                        }
                    material.update(observation_frames=[frame], observation_since=captured, observed_since=captured)
                material['scene_relation'] = relation
                material['place_relation'] = place_relation
                material['field_stream'] = view.get('field_stream', '')
                has_field = bool(getattr(current_view.get('field_summary'), 'facts', None))
                stale_refresh = bool(
                    has_field
                    and self.field_organizer
                    and callable(getattr(self.field_organizer, 'stale_for_refresh', None))
                    and self.field_organizer.stale_for_refresh(subject, captured)
                )
                slow_no_change = (
                    has_field
                    and not stale_refresh
                    and field.get('scene_relation') == 'same'
                    and field.get('change_degree') == 'none'
                    and description == (recent.get('formed_through') or {}).get('description')
                    and field.get('place_relation') != 'changed'
                    and not field.get('scene_changes')
                    and not field.get('visual_recheck')
                    and not field.get('contact')
                    and not material.get('urgent')
                )
                if watch_due and not any(material.get(part) for part in (PLACE, PEOPLE, EVENTS)):
                    material[EVENTS] = description
                if watch_due or not slow_no_change:
                    self._field_material(subject,frame,captured,'慢看',material,place=current_place_id(result))
                else:
                    requests = [r for r in requests if r.evidence_kind != 'field_watch']
            elif watch_due:
                from jshi.situation.field import EVENTS
                self._field_material(subject, frame, captured, '慢看',
                                     {EVENTS: description, 'capture_id': view['capture_id'], 'evidence': [frame]})
            if self.faces.references is not None:
                self.faces.references.note_frame(subject, frame, description)
                from jshi.recognition.photos import PersonPhotos
                PersonPhotos(self.store.root.parent).note_frame(subject,frame,description)
            self._clear_dirty(key, captured)
            if requests:
                try:
                    from .evidence import confirmed_object_ids, observation_verdicts
                    analysis = (self.store.evidence(frame, subject)
                                if any(r.evidence_kind != 'field_watch' for r in requests) else ())
                    sayhello.record_vision_observation(
                        subject,
                        frame_id=frame,
                        captured_at=captured,
                        description=description,
                        detections=detections,
                        scene_relation=(field.get('scene_relation', 'unknown') if isinstance(field, dict) else 'unknown'),
                        confirmed_object_ids=confirmed_object_ids(analysis, frame, captured),
                        structured_verdicts=observation_verdicts(analysis, frame, captured, requests),
                        requests=requests,
                    )
                except Exception:
                    logging.getLogger(__name__).warning('Failed to process SayHello observation', exc_info=True)
        return result

    def _schedule_online(self, subject, frame, detections, key, reason, *, capture_id=None, independent=False):
        if capture_id is None:
            capture_id = self.store.frame(frame, subject)['capture_id']
        with self.lock:
            if self.closed:
                return
            self.store.protect(frame)
            group = (*key, capture_id)
            # Replace an ordinary refresh from this capture. A change in who or
            # what is present gets its own turn, as does each submitted photo.
            replaced = self.online_pending.pop(group, None) if independent else self.online_pending.get(group)
            if replaced:
                self.store.set_observation_status(replaced.frame, 'sampled')
                self.store.protect(replaced.frame, False)
                if replaced.reason == 'scene_change':
                    reason = 'scene_change'
            # Keep the opening frame even if a change arrives while it is
            # waiting for a shared endpoint. Later refreshes still coalesce.
            opening = (reason == 'initial' and self._shared_vision() and group != self.online_active
                       and not any(t[:3] == group for t in self.online_pending))
            ticket = (*group, frame) if independent or opening else group
            self.online_pending[ticket] = _Observation(subject, frame, detections, key, reason)
            self.store.set_observation_status(frame, 'queued')
            if self.online_future is None or self.online_future.done():
                self.online_future = self.model_executor.submit(self._online_one)

    def _online_one(self):
        # Keep the pending image replaceable until the model worker actually starts.
        brief = self.brief_worker
        with self.lock:
            ticket, first = next(iter(self.online_pending.items()))
            subject, frame, _, key, _, retrying = first
            wait_for_brief = brief and not retrying and not self.closed and (
                key[1] == 'photo' or self.store.frame_is_live(subject, frame, ticket[2]))
        if wait_for_brief:
            brief.before_deep_observation(self._shared_vision())
        with self.lock:
            ticket, job = self.online_pending.popitem(last=False)
            subject, frame, detections, key, reason, retrying = job
            self.online_active = ticket[:3]
        requeued = False
        shared = self._shared_vision()
        try:
            if self.closed or (key[1] != 'photo' and not self.store.frame_is_live(subject, frame, ticket[2])):
                return
            if retrying and not shared:
                return  # A deferred local request must not resume on a newly selected cloud route.
            if not self.local_model and not retrying and not self.store.claim_call(subject):
                raise RuntimeError('视觉模型达到每小时调用上限')
            def still_needed():
                with self.lock:
                    return not self.closed and not any(t[:3] == ticket for t in self.online_pending)

            # Recheck replaceable work when MLX grants its slot, not after
            # inference. A completed observation still belongs to its frame.
            replaceable = (shared or self.local_model) and len(ticket) == 3 and reason in (
                'periodic_refresh', 'change_or_refresh', 'observation_demand')
            with background_scope(still_needed if replaceable else None):
                result = self._observe_and_publish(subject, frame, detections, key, reason,
                                                   segmented=bool(shared))
            if result and result['frame'] != frame:
                result = self.store.prior_observation(subject, frame)
            if result:
                notify = (reason not in ('periodic_refresh', 'observation_demand') or result.get('change_degree') in ('medium','high')
                          or (result.get('field') or {}).get('initiative')
                          or (self.wants_scene_followup and self.wants_scene_followup(result['captured'])))
                callback = self.on_update if notify else self.on_quiet_observation
                if callback:
                    callback(result)
        except BackgroundSuperseded:
            pass
        except LocalQueueBusy as exc:
            if shared:
                # The first segment never reached MLX. Retain its protection
                # and queue position until a slot opens or new input replaces it.
                with self.lock:
                    replaced = len(ticket) == 3 and any(t[:3] == ticket for t in self.online_pending)
                    if not self.closed and not replaced:
                        self.online_pending[ticket] = job._replace(retrying=True)
                        self.online_pending.move_to_end(ticket, last=False)
                        self.store.set_observation_status(frame, 'queued')
                        requeued = True
            else:
                self.store.error(subject, exc)
        except Exception as exc:
            self.store.error(subject, exc)
        finally:
            with self.lock:
                if not requeued:
                    self.store.set_observation_status(frame, 'sampled')
                    self.store.protect(frame, False)
                self.online_active = None
                if self.online_pending and not self.closed:
                    self.online_future = self.model_executor.submit(self._online_one)
                else:
                    for pending in self.online_pending.values():
                        self.store.set_observation_status(pending.frame, 'sampled')
                        self.store.protect(pending.frame, False)
                    self.online_pending.clear()
                    self.online_future = None
            self.store.cleanup(scheduled=True)

    def recall_image(self, subject, frame, question):
        from .recall import focus_match
        crop = focus_match(self.store.focus_targets(subject, frame), question)
        if crop:
            target,box = crop
            image = self.store.memory_view(subject,frame,target,box)
        else:
            image = self.store.image(frame, subject)
        return self.describe_pixels(subject, image, question)

    def describe_pixels(self, subject, image, question):
        if not self.config.cloud_enabled:
            raise RuntimeError('视觉大模型调用已关闭')
        if not self.local_model and not self.store.claim_call(subject):
            raise RuntimeError('视觉模型达到每小时调用上限')
        return self.model.describe(image, question=question)

    def inspect_sample(self, subject, frame, question):
        """Reuse just one exact, live inspection. Never publish it as a new camera event."""
        from .store import image_current
        with self._inspection_lock:
            sample = self.store.frame(frame, subject)
            if (self.closed or not self.config.cloud_enabled or not image_current(sample, time())
                    or not self.store.frame_is_live(subject, frame, sample['capture_id'])):
                return ''
            key = (subject, frame, sample['asset'], question[:1000])
            if self._last_inspection and self._last_inspection[0] == key:
                return self._last_inspection[1]
            with background_scope(lambda: not self.closed and image_current(sample, time())
                                  and self.store.frame_is_live(subject, frame, sample['capture_id']), queue_wait=1.0):
                result = self.describe_pixels(subject, self.store.image(frame, subject), key[-1])
            if (not isinstance(result, str) or not result.strip() or self.closed
                    or not image_current(sample, time())
                    or not self.store.frame_is_live(subject, frame, sample['capture_id'])):
                return ''
            self._last_inspection = (key, result.strip()[:240])
            return self._last_inspection[1]

    def compare_images(self, subject, previous_frame, current_frame):
        if not self.config.cloud_enabled:
            raise RuntimeError('视觉大模型调用已关闭')
        old = self.store.frame(previous_frame, subject)
        new = self.store.frame(current_frame, subject)
        if old['captured'] > new['captured']:
            raise ValueError('comparison frames are in reverse time order')
        old_image = self.store.image(previous_frame, subject)
        new_image = self.store.image(current_frame, subject)
        if not hasattr(self.model, 'observe'):
            raise ValueError('视觉提供者不支持结构化比较')
        if not self.local_model and not self.store.claim_call(subject):
            raise RuntimeError('视觉模型达到每小时调用上限')
        return self.model.observe(new_image, previous_image=old_image,
                                  comparison_time=f'历史图在当前图前{round(new["captured"]-old["captured"])}秒。')

    def recheck_speech_faces(self, subject, frame, captured):
        """Verify the selected speech frame without training or disturbing live tracks."""
        from dataclasses import replace
        from .faces import LocalFaces
        from .evidence import visible_people
        if not self.config.face_enabled:
            return None
        image = self.store.image(frame, subject)
        with self.faces.track_lock:
            if self.faces.references is None:
                return None
            verifier = LocalFaces(self.faces.root, replace(self.config, portrait_enabled=False), extractor=self.faces.extractor)
            verifier.references = self.faces.references
            verifier.detector, verifier.recognizer = self.faces.detector, self.faces.recognizer
            measurement = verifier.analyze(image, subject=subject)
        if measurement.get('_status') == 'not_run':
            return None
        sample = {'frame': frame, 'captured': captured, 'analysis': [
            {'module': 'face', 'frame': frame, 'observed_at': captured, 'status': 'completed', 'result': measurement}]}
        return visible_people(sample)

    def confirm_spoken_face(self, subject, question, answer_frame, *additional_frames, resolve_owner=None, reason=''):
        from dataclasses import replace
        from .faces import LocalFaces
        from .identity_question import single_face
        # Track continuity is good enough for conversation. A permanent link
        # rechecks both original images without enrolling another face or using tracking.
        if not self.config.face_enabled or not self.config.portrait_enabled:
            return
        verifier = LocalFaces(self.store.root.parent, replace(self.config, portrait_enabled=False),
                              extractor=self.faces.extractor)
        for frame in dict.fromkeys((question.frame, answer_frame, *additional_frames)):
            original = single_face(self.store, subject, frame)
            if not original or original[:2] != (question.scene, question.face):
                return
            faces = verifier.analyze(self.store.image(frame, subject), subject=subject).get('faces', [])
            if (len(faces) != 1 or faces[0].get('ambiguous') or faces[0].get('object_id')
                    or faces[0].get('face') != question.face):
                return
        owner = resolve_owner() if resolve_owner is not None else question.owner
        if owner:
            return self.faces.bind(subject, question.face, owner, basis='spoken_identity_confirmation',
                                   frame=question.frame, reason=reason)

    def associate_face(self, subject, frame, face, object_id, *, basis='main_visual_association', reason='', current=False):
        from .labels import associable_faces
        evidence = self.store.evidence(frame, subject)
        measured = [f for r in evidence if r['module'] == 'face' and r['status'] == 'completed'
                    for f in (r.get('result') or {}).get('faces', ())]
        if face not in associable_faces(measured):
            raise ValueError('face is missing or ambiguous in the referenced observation')
        if basis != 'manual' and any(f.get('face') != face and f.get('object_id') == object_id
                                     and not f.get('ambiguous') for f in measured):
            raise ValueError('another face in this frame already matches the specified person')
        other_faces = {f['face'] for f in measured if f.get('face') and f['face'] != face and not f.get('ambiguous')}
        if current and (basis != 'manual' or not self.config.face_enabled or not self.config.portrait_enabled
                        or not self.store.current_association(subject, frame=frame, face=face)['faces']):
            raise ValueError('画面或面孔归属已更新，请核对最新画面')
        return self.faces.bind(subject, face, object_id, basis=basis, frame=frame, reason=reason,
                               other_faces=other_faces, **({'require_unbound': True} if current else {}))

    @staticmethod
    def _place_speaker(lines):
        if len(lines) != 1 or lines[0].overlap:
            return ''
        speaker = lines[0].speaker
        from jshi.voice.identity import INTERNAL_PREFIX
        if (speaker.object_id and speaker.object_id != 'unknown' and speaker.label != '未命名的说话人'
                and not speaker.label.startswith(INTERNAL_PREFIX)
                and (speaker.status == 'confirmed' or speaker.method in ('manual_annotation', 'user_selected')
                     or speaker.status == 'recognized' and speaker.method in
                     ('voiceprint_match','score_confirmation','jev_attribution','personal_classifier'))):
            return speaker.label
        return ''

    def remember_scene_action(self, subject, snapshot, action, sources, utterance, *, presented_prior=False, envelope=None):
        """Bind the action to the decision's own frame, even if another frame arrived."""
        frame = snapshot['frame']
        if not sources or snapshot.get('reason') in ('recall_image','observation_result'):
            return False
        if action.startswith(('保留视觉焦点 ', '保留前帧焦点 ')):
            fields = action.split(maxsplit=5)
            if len(fields)!=6:
                return False
            if not presented_prior and not self.store.was_presented(subject, sources, frame):
                return False
            try:
                box = [float(v) for v in fields[1:5]]
                saved = self.store.save_focus(subject, snapshot['id'], fields[5], box, sources[0])
                if not saved:
                    self.store.error(subject, '未保留视觉焦点：清晰像素、存储配额或目标不可用')
                return saved
            except (KeyError, ValueError):
                return False
        if not action.startswith('记录地点 '):
            return False
        fields = action.removeprefix('记录地点 ').split('｜')
        if len(fields)!=3 or any(not f.strip() or len(f)>160 for f in fields):
            return False
        place, feature, quote = (f.strip() for f in fields)
        from .scene import attributed_place, names_current_place, repeats_place_name
        if place not in quote or repeats_place_name(feature, place, quote):
            return False
        if envelope and envelope.source in ('initiative', 'visual_environment', 'tool_event'):
            return False
        spoken = [u for u in envelope.current_utterances if u.speaker.method != 'visual_scene' and quote in u.text] if envelope else []
        if not spoken and (envelope and envelope.current_utterances or quote not in utterance):
            return False
        speaker = self._place_speaker(spoken)
        place_name = attributed_place(place, quote, speaker)
        if len(spoken) == 1 and spoken[0].input_id:
            prior = self.store.place_report(subject, spoken[0].input_id)
            if prior and prior['place'] == place_name and prior['observation'] == quote:
                return True
        if feature in quote:
            line = spoken[0] if len(spoken) == 1 else None
            start = line.recorded_start_at_ms if line else None
            self.store.record_place(subject, frame, place_name, feature, quote, line.input_id if line and line.input_id else sources[0],
                snapshot.get('detections', ()), speaker_label=speaker,
                spoken_at=start / 1000 if type(start) in (int,float) and 0 < start < float('inf') else None)
            return True
        if (not envelope or not envelope.visual_context_fixed or envelope.visual_snapshot_id != snapshot['id']
                or not envelope.visual_field_anchor or len(spoken) != 1):
            return False
        line = spoken[0]
        if not line.input_id or not names_current_place(line.text, quote, place):
            return False
        start, end = line.recorded_start_at_ms, line.recorded_end_at_ms
        if not start or not end or end < start:
            return False
        saved = self.store.record_place(subject, frame, place_name, feature, quote, line.input_id,
            snapshot.get('detections', ()), feature_snapshot=snapshot['id'], anchor=envelope.visual_field_anchor,
            speech_window=(start / 1000, end / 1000), speaker_label=speaker)
        return saved is not None

    def complete_spoken_place(self, subject, snapshot, envelope, response, dialogue, *, named_here=False):
        """A person's location statement can precede both speech playback and visual interpretation."""
        if (not envelope.visual_context_fixed or not envelope.visual_field_anchor
                or len(envelope.current_utterances) != 1):
            return
        line = envelope.current_utterances[0]
        label = self.spoken_place_name(subject, envelope.session_id, line, dialogue, response, named_here=named_here)
        if not label:
            return
        prior = self.store.place_report(subject, line.input_id)
        if prior and prior['observation'] == line.text and prior['place'] == label:
            return True
        from .scene import visual_details
        speaker = self._place_speaker([line])
        window = (line.recorded_start_at_ms/1000, line.recorded_end_at_ms/1000)
        if snapshot and envelope.visual_snapshot_id == snapshot['id']:
            feature = next(iter(visual_details(snapshot.get('description', ''))), '')
            saved = self.store.record_place(subject, snapshot['frame'], label, feature, line.text, line.input_id,
                snapshot.get('detections', ()), feature_snapshot=snapshot['id'], anchor=envelope.visual_field_anchor,
                speech_window=window, speaker_label=speaker)
            if saved:
                return saved
        # Preserve what was said on the frame at speech time. Later observations of
        # the same scene can supply landmarks without borrowing an old description.
        return self.store.record_place(subject, envelope.visual_field_anchor, label, '', line.text, line.input_id,
            anchor=envelope.visual_field_anchor, speech_window=window, speaker_label=speaker)

    @classmethod
    def spoken_place_name(cls, subject, session, line, dialogue, response=None, *, named_here=False):
        from .scene import asks_current_place, attributed_place, explicitly_locates, place_answer, relative_place, reply_locates
        answer = place_answer(line.text)
        if (not answer or line.overlap or not line.input_id or line.speaker.method == 'visual_scene'
                or not line.recorded_start_at_ms or not line.recorded_end_at_ms):
            return ''
        place, needs_question = answer
        if explicitly_locates(line.text) or named_here:
            return attributed_place(place, line.text, cls._place_speaker([line]))
        recent = dialogue().recent(subject, session=session, session_only=True, group_replies=True,
                                   cutoff=line.recorded_start_at_ms, exclude=(line.input_id,))
        last = recent[-1] if recent else {}
        # Displayed fragments can share a delivery timestamp. A question may
        # precede a second sentence describing the still unnamed place.
        delivered = {'已播', '页面已显示，未确认阅读或播出', '文字回复已发送，未确认阅读'}
        topic = []
        for row in reversed(recent):
            if (row.get('who') != '匠石' or row.get('scope') or row.get('basis') not in delivered
                    or row.get('reply_group', row['at']) != last.get('reply_group', last['at'])
                    or not 0 <= line.recorded_start_at_ms - row['at'] <= 120000):
                break
            topic.append(row['text'])
        place_subject = line.text.strip().startswith(('这里是','这儿是','这个地方是','此处是','此地是'))
        if (place_subject or relative_place(place) == '家') and any(map(asks_current_place, topic)):
            return attributed_place(place, line.text, cls._place_speaker([line]))
        # The human may have asked us first. A delivered admission that we
        # cannot place the scene leaves that question open for their answer.
        if topic and (place_subject or relative_place(place) == '家'):
            unanswered = any(re.search(r'(?:说不上来|不知道|不清楚|认不出)(?:具体)?(?:是|在)?哪[里儿]'
                                       r'|(?:具体)?(?:是|在)哪[里儿](?:我)?(?:说不上来|不知道|不清楚)', text)
                             for text in topic)
            for row in reversed(recent):
                if row.get('who') == '匠石':
                    continue
                if row.get('scope') or not 0 <= line.recorded_start_at_ms - row['at'] <= 120000:
                    break
                if re.fullmatch(r'[嗯哦噢好的是对啊呀，,。！!\s]+', row['text']):
                    continue
                if unanswered and asks_current_place(row['text']):
                    return attributed_place(place, line.text, cls._place_speaker([line]))
                break
        question = ''
        if (last.get('who') == '匠石' and last.get('basis') == '已播' and not last.get('scope')
                and 0 <= line.recorded_start_at_ms - last['at'] <= 120000):
            question = last['text']
        asked = asks_current_place(question)
        understood = bool(response and reply_locates(place, response.response_plan.verbal_text() or ''))
        if (needs_question and not (asked and understood)) or not (asked or understood):
            return ''
        return attributed_place(place, line.text, cls._place_speaker([line]))

    def request_action(self, subject, action):
        import re
        action = action.strip()
        historical = '回看照片' in action
        match = re.fullmatch(r'回看照片\s+([0-9a-f]{32})(?:[：:]\s*(.*))?', action) if historical else None
        if historical and not match:
            self.store.error(subject, '历史照片不可用：未能解析回看引用。')
            return False
        # Physical aiming is intentionally unsupported by this portable input adapter.
        if not historical and (not re.search(r'观察|查看|仔细看', action)
                               or re.search(r'转头|转向|转动|看向|朝.{0,20}看', action)):
            return False
        with self.lock:
            if self.closed or (self.action_future is not None and not self.action_future.done()):
                return False
            if match:
                frame = match[1]
            else:
                current = self.store.latest_sample(subject)
                frame = current['frame'] if current else ''
            if not frame:
                return False
            action_key = (subject, frame, action)
            if action_key in self.completed_actions:
                return False
            try:
                self.store.frame(frame, subject)
            except KeyError:
                if historical:
                    self.store.error(subject, '历史照片不可用：该主体的画面已无法读取。')
                return False
            self.store.protect(frame)
            self.completed_actions.add(action_key)
            if len(self.completed_actions) > 256:
                self.completed_actions = {action_key}
            self.action_future = self.model_executor.submit(self._action, subject, frame, (match[2] or '') if match else action,
                                                      'recall_image' if match else 'observation_result', action_key)
        return True

    def _action(self, subject, frame, question, reason, action_key=None):
        try:
            description = self.recall_image(subject, frame, question)
            if reason == 'recall_image':
                description = '【历史照片重新解读，不是当前现场】\n' + description
            model = getattr(getattr(self.model, 'response', None), 'model', self.model_name)
            result = self.store.publish(subject, frame, description, reason=reason, model=model, make_current=False)
            if result and self.on_update:
                self.on_update(result)
            return result
        except Exception as exc:
            self.store.error(subject, exc)
            # Deduplicate successful observations, not failed attempts.
            with self.lock:
                self.completed_actions.discard(action_key)
            return None
        finally:
            self.store.protect(frame, False)

    def close(self):
        with self.ingress_lock, self.lock:
            self.closed = True
            self._last_inspection = None
            self.submitted_views.clear()
            for item in self.pending.values():
                self.store.protect(item.frame, False)
            self.pending.clear()
        if self.brief_worker:
            self.brief_worker.close()
        self.archive_experience.close()
        self.face_review.close()
        self.executor.shutdown(wait=True, cancel_futures=True)
        if self.people:
            self.people.close()
        self.model_executor.shutdown(wait=True, cancel_futures=False)
        if self.room_review:
            self.room_review.close()
        if self.field_organizer:
            self.field_organizer.close()
        self.store.release_references()
