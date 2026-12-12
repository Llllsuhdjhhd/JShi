"""Deliver a completed observation to the session that owns its capture."""
import asyncio
from dataclasses import dataclass, replace
from time import monotonic, time

from jshi.core.envelope_sources import visual_envelope
from jshi.core.inputpack import pack_input, packet
from jshi.core.media import VISUAL_CONTACT_SECONDS
from jshi.vision.contact import contact_context, visual_cue
from jshi.vision.scene import asks_current_place, interaction_observation, recognized_place, spatial_observation


@dataclass
class SpaceReview:
    scope: tuple = ()
    started: float = 0.
    first: float = 0.
    last: float = 0.
    covered: bool = False

    def due(self, scope, observation, *, dwell, horizon):
        stamp = observation['captured']
        if not scope or stamp <= self.last:
            return False
        key = (scope['field_stream'], scope.get('place_start',scope['start_seq']))
        field = observation.get('field') or {}
        continuous = field.get('place_relation',field.get('scene_relation')) == 'same' and bool(field.get('previous_frame'))
        if key != self.scope:
            self.scope, self.started, self.first, self.covered = key, stamp, 0., False
        if not continuous or stamp - self.last > horizon:
            self.first = 0.
        self.last = stamp
        if self.covered or not spatial_observation(observation):
            return False
        if not self.first:
            self.first = stamp
        known = (observation.get('environment_experience') or {}).get('status') in ('reported','consistent')
        return continuous and not known and stamp - self.first >= dwell


async def prepare_scene_review(envelope, vision, subject_id, environment_scene, interaction_store):
    """Give an autonomous turn the scene available when the host takes the turn."""
    envelope = await asyncio.to_thread(pack_input, envelope, vision, subject_id)
    packed = await asyncio.to_thread(packet, envelope, vision, subject_id)
    envelope = environment_scene.freeze(envelope, packed.get('visual_field'))
    interaction, _ = interaction_store.view(time() * 1000)
    return replace(envelope, interaction_scene=interaction)


class VisualArrival:
    def __init__(self, process, subject_id, visual, captures, *, conversation, busy, text_wakes, offer_scene_observation=None):
        self.process = process
        self.subject_id = subject_id
        self.visual = visual
        self.store = visual.store
        self.captures = captures
        self.conversation = conversation
        self.busy = busy
        self.text_wakes = text_wakes
        self.pending = None
        self.offer_scene_observation = offer_scene_observation
        self.observed_field = None
        self.space_review = SpaceReview()
        self.space_dwell = getattr(getattr(visual,'config',None),'main_scene_seconds',30)
        self.review_interval = getattr(getattr(visual,'config',None),'recent_scene_seconds',90)
        # Each open field question wakes a review at most once per session.
        self._woken_field_questions = ('', set())

    def _field_question_cue(self, session_id):
        organizer = getattr(self.visual, 'field_organizer', None)
        if organizer is None or not session_id:
            return ''
        from jshi.situation.field_journal import facts as field_facts
        with organizer.store._transaction() as db:
            rows = field_facts(db, self.subject_id, session_id)
        if not any(r.get('kind') == '人物现况' for r in rows):
            return ''
        session, seen = self._woken_field_questions
        if session != session_id:
            seen = set()
            self._woken_field_questions = (session_id, seen)
        fresh = [r for r in rows if r.get('kind') == '疑问' and (r.get('text') or '').strip() and r['id'] not in seen]
        if not fresh:
            return ''
        question = fresh[0]
        seen.add(question['id'])
        return f'环境场出现新的未解疑问（{question["text"].strip()[:40]}），结合现场清晰度和在场人物判断现在是否适合自然打招呼或问清；时机不合适可以安静。'

    def _new_review_sample(self, snapshot):
        from jshi.vision.jev_field import current_sample_material, has_current_observation, jev_field
        sample = self.store.delayed_review_sample(self.subject_id,snapshot)
        if sample:
            field, _ = jev_field(self.visual,self.subject_id,sample['frame'])
            if has_current_observation(current_sample_material(field)):
                return sample

    def _record_space(self, snapshot, session, session_id, text, interaction):
        from jshi.capabilities import deployment
        from jshi.vision.scene import current_place_id
        scene = self.store.live_spatial_scope(self.subject_id, snapshot['frame'], session.capture_id)
        if not scene:
            # The first quick observation can precede formation of the first spatial field.
            if (not interaction or not self.store.frame_is_live(self.subject_id, snapshot['frame'], session.capture_id)
                    or not self.store.contact_is_live(self.subject_id, snapshot['id'])):
                return
            text = ''
        if (self.captures.active is not session or not session.accepting
                or getattr(self.conversation(), 'session_id', None) != session_id):
            return
        field = snapshot.get('field') or {}
        experience = snapshot.get('environment_experience') or {}
        refs = experience.get('references') or ()
        label = experience['place'] if recognized_place(snapshot) else ''
        witnesses = {}
        if label:
            from jshi.vision.evidence import frame_faces
            from collections import Counter
            faces = frame_faces(snapshot.get('analysis', ()), snapshot['frame'], snapshot['captured'])
            counts = Counter(f.get('object_id') for f in faces)
            profiles = getattr(self.process, 'profiles', None)
            for face in faces:
                person = face.get('object_id')
                if (not person or not face.get('face') or counts[person] != 1 or face.get('ambiguous')
                        or face.get('basis') == '人体轨迹延续'
                        or (face.get('association_at') or 0) > snapshot['captured']):
                    continue
                profile = profiles.get(person) if profiles else None
                if profile and profile.status == 'confirmed':
                    witnesses[face['face']] = person
        data_dir = getattr(getattr(self.visual, 'model', None), 'data_dir', None)
        self.process.situation.observe_space(self.subject_id, session_id, scene=scene,
            frame=snapshot['frame'], snapshot=snapshot['id'], at=snapshot['captured'], text=text,
            interaction=interaction, perspective=deployment(data_dir)['camera_relation'] if interaction else '',
            brief=snapshot.get('reason') == 'brief_contact',
            place_relation=field.get('place_relation', 'same' if field.get('scene_relation')=='same' else 'unknown'),
            compared_frame=field.get('previous_frame', '') if field.get('place_relation',field.get('scene_relation'))=='same' else '',
            label=label, place_id=current_place_id(snapshot),
            references=refs if label else (), label_refs=[ref.get('observation_source') for ref in refs],
            face_witnesses=witnesses)
        return True

    def _observation_args(self, environment):
        owner = self.captures.active
        text = spatial_observation(environment)
        interaction = interaction_observation(environment)
        if owner and owner.accepting and (text or interaction or recognized_place(environment)):
            conversation = self.conversation()
            session_id = getattr(conversation, 'session_id', None)
            field = environment.get('field') or {}
            if field.get('presence_change') and field['presence_since'] * 1000 < getattr(conversation, 'session_started_at_ms', 0):
                return None
            if isinstance(session_id, str) and session_id:
                return environment, owner, session_id, text, interaction

    def record_presence(self, environment):
        args = self._observation_args(environment)
        return bool(args and self._record_space(*args))

    async def deliver(self, environment, decision):
        if environment.get('reason') in {'local_detection', 'sample'}:
            return  # These updates reuse a description that was already delivered.
        self.pending = environment, bool(decision and decision.get('observation_only'))
        # Persist independent views before a busy conversational turn coalesces notifications.
        if not (decision or {}).get('observation_recorded') and (args := self._observation_args(environment)):
            await asyncio.to_thread(self._record_space, *args)
        while self.busy() or (self.captures.active and self.conversation() is None):
            await asyncio.sleep(.1)
        pending, self.pending = self.pending, None
        if pending is None:
            return
        environment, observation_only = pending
        session = self.captures.active
        if environment.get('reason') != 'recall_image':
            if session is None or not session.accepting:
                return
            live = await asyncio.to_thread(self.store.frame_is_live, self.subject_id,
                                           environment['frame'], session.capture_id)
            if not live or self.captures.active is not session or not session.accepting:
                return

        envelope = visual_envelope(environment, received_at_ms=time() * 1000)
        observation, = envelope.current_utterances
        live_observation = environment.get('reason') not in {'recall_image', 'observation_result'}
        cue = visual_cue(environment) if live_observation else ''
        scope = None
        conversation = self.conversation()
        # Loss of a visible person can invalidate an answer being prepared.
        # The original measurement has already entered the recognition field.
        if (environment.get('field') or {}).get('presence_change') == 'not_detected':
            work = getattr(conversation, 'slow_work', None)
            if not work or not work.active():
                return
            cue = environment['field']['contact']
            observation_only = False
        independent = (live_observation and environment.get('field') and environment.get('description')
                       and environment.get('model') not in (None, '', 'local')
                       and environment.get('description_frame',environment['frame']) == environment['frame'])
        space_wakes = getattr(conversation, 'wakeups', None)
        if independent and (self.offer_scene_observation or space_wakes is not None):
            scope = await asyncio.to_thread(self.store._brief_scope,self.subject_id,environment['frame'])
            if session is not self.captures.active or not session.accepting:
                return
            if scope and self.offer_scene_observation:
                coordinate = (scope['field_stream'],scope['start_seq'])
                stamp, content = environment['captured'],environment['description'].strip()
                field = environment['field']
                compared = field.get('scene_relation') == 'same' and bool(field.get('previous_frame'))
                last = self.observed_field
                if not last or (stamp>last[1] and (coordinate!=last[0] or compared and not last[3]
                        or stamp-last[1]>=self.review_interval and (content!=last[2] or compared))):
                    self.offer_scene_observation(environment,conversation,observation.input_id)
                    self.observed_field = coordinate, stamp, content, compared or bool(last and last[0]==coordinate and last[3])
        space_cue = ''
        if independent and space_wakes is not None and self.space_review.due(
                scope, environment, dwell=self.space_dwell, horizon=self.review_interval):
            feedback = getattr(conversation, 'interaction_feedback', None)
            asked_here = [q for q in feedback.snapshot()['questions']
                          if q['at_ms'] >= self.space_review.started * 1000] if feedback else []
            if any(asks_current_place(q['text']) for q in asked_here):
                self.space_review.covered = True
            elif not cue and not space_wakes.pending_contact() and environment['captured'] <= time():
                space_cue = ('几次独立观察已接成同一处空间。本次想弄清自己身在什么地方。'
                             '把已认出的特征和地点经验对起来。若地点称呼或用途仍影响理解，'
                             '眼前的人也方便回答，顺着正在进行的交往问清。时机不合适可以安静。')
                if asked_here:
                    space_cue += '这段交往中你已有问题完整播出。结合随后确实收到的回应，决定现在是否该等对方。'
        if observation_only and not space_cue:
            return
        if live_observation and not cue and conversation:
            pending = conversation.pending_visual_question
            if pending and monotonic() < pending['expires'] and environment['captured'] > pending['captured']:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
                if scope and (scope['field_stream'], scope['start_seq']) == pending['scope']:
                    cue = '结合新观察再看看上次的疑问'
                conversation = self.conversation()

        if (live_observation and not cue and not space_cue and conversation and space_wakes is not None
                and not space_wakes.pending_contact()):
            cue = await asyncio.to_thread(self._field_question_cue, getattr(conversation, 'session_id', ''))
        cue = cue or space_cue
        if cue and session and session is self.captures.active and session.accepting:
            if scope is None:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
            if session is not self.captures.active or not session.accepting:
                return
            ttl = VISUAL_CONTACT_SECONDS - max(0., time() - environment['captured'])
            spatial_turn = space_cue and cue == space_cue
            context = space_cue if spatial_turn else contact_context(cue)
            if ttl > 0:
                wakes = conversation.wakeups if conversation else self.text_wakes
                transition = {'presence_change': True} if (environment.get('field') or {}).get('presence_change') else {}
                wakes.offer('visual_contact', envelope.input_id, context,
                            fingerprint=environment['frame'], snapshot=environment['id'], ttl=ttl, **transition,
                            scene_scope=(scope['field_stream'], scope['start_seq']) if scope else ())
                if spatial_turn:
                    self.space_review.covered = True
            elif independent and conversation and scope:
                current = await asyncio.to_thread(self._new_review_sample, environment['id'])
                if current and self.captures.active is session and session.accepting and self.conversation() is conversation:
                    ttl = VISUAL_CONTACT_SECONDS - (time() - current['captured'])
                    if ttl > 0:
                        context = space_cue if spatial_turn else '新采样已到，结合当前能核对的材料审视现场。'
                        conversation.wakeups.offer('visual_contact', envelope.input_id, context,
                            fingerprint=environment['frame'], snapshot=environment['id'], ttl=ttl,
                            scene_scope=(scope['field_stream'], scope['start_seq']), review_anchor=current['frame'])
                        if spatial_turn:
                            self.space_review.covered = True
        # A completed structured observation may contribute only background
        # (e.g. an unchanged interaction already reviewed). Sending that frame
        # down the generic perception path would wake the subject a second time.
        field = environment.get('field') or {}
        review_evidence = field.get('initiative') is not None and (field.get('contact') or field.get('next_check'))
        if live_observation and (cue or review_evidence):
            self.process.note_entry_background(self.subject_id, observation)
        elif conversation is not None:
            conversation.enqueue_turn(envelope)
        else:
            self.process.note_entry_background(self.subject_id, observation)
            self.text_wakes.offer('perception', envelope.input_id, '有效视觉观察已进入共享现场；这是观察，不是人物发言。',
                                  fingerprint=('visual', ' '.join(envelope.text.split())))
