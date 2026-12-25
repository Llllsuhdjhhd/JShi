"""Deliver a completed observation to the session that owns its capture."""
import asyncio
from dataclasses import dataclass, replace
import json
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


@dataclass(frozen=True)
class FocusItem:
    """A single candidate focus entering VisualArrival's arbitration & merge pool."""
    kind: str  # 'instant' | 'initial_greeting' | 'watch' | 'question' | 'space'
    priority: int
    text: str
    fingerprint: object = ''
    urgent: bool = False
    presence_change: bool = False
    allow_observation_only: bool = False
    min_ttl: float = 0.0
    extend_stale_ttl: bool = False
    summary: str = ''
    raw: object = None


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
        self.return_face_wait = float(getattr(getattr(visual,'config',None),'return_face_wait_seconds',1.0))
        self.sayhello = getattr(process, 'sayhello', None)
        self._loop = None
        self._last_live = None
        self._greeted_sessions = set()
        self._first_person_seen = ('', 0.0)
        # Short return-greeting window: coalesce YOLO 'detected' with imminent face confirmation
        # so a single return fires fast-thinking at most once.
        self._return_window = None
        self._dispatched_returns = {}
        # Each open field question wakes a review at most once per text revision per session.
        self._woken_field_questions = ('', {})
        self._woken_ready_watches = ('', {})

    def _has_visible_person(self, environment, session_id):
        field = environment.get('field') or {}
        if field.get('presence_change') == 'not_detected':
            return False
        if (field.get('people_observation') or '').strip():
            return True
        for mod in (environment.get('analysis') or ()):
            name = mod.get('module')
            result = mod.get('result') or {}
            if name == 'face' and (result.get('faces') or ()):
                return True
            if name == 'local_detection' and (result.get('raw_person_count') or 0) > 0:
                return True
        organizer = getattr(self.visual, 'field_organizer', None)
        if organizer is not None and session_id:
            from jshi.situation.field_journal import facts as field_facts
            with organizer.store._transaction() as db:
                rows = field_facts(db, self.subject_id, session_id)
            if any(
                r.get('kind') == '人物现况'
                and json.loads(r.get('details') or '{}').get('在场') != '确认离场'
                for r in rows
            ):
                return True
        return False

    def _face_identity_state(self, environment):
        """Current frame's face identity: confirmed name, unknown, or still unstable."""
        from jshi.vision.evidence import frame_faces
        faces = frame_faces(
            environment.get('analysis', ()), environment.get('frame', ''),
            environment.get('captured'),
        )
        if not faces:
            return 'unknown', ''
        if any(
            face.get('ambiguous') or face.get('track_disagreement')
            or face.get('basis') == '人体轨迹延续'
            for face in faces
        ):
            return 'unstable', ''
        named = [
            face for face in faces
            if face.get('face') and face.get('object_id') and not face.get('ambiguous')
        ]
        if len(faces) != 1 or len(named) != 1:
            return 'unknown', ''
        profiles = getattr(self.process, 'profiles', None)
        profile = None
        if profiles is not None and callable(getattr(profiles, 'get', None)):
            try:
                profile = profiles.get(named[0]['object_id'])
            except Exception:
                profile = None
        label = profile.get('label') if isinstance(profile, dict) else getattr(profile, 'label', '')
        label = label.strip() if isinstance(label, str) else ''
        return ('confirmed', label) if label else ('unknown', '')

    def _initial_greeting_cue(self, conversation, environment):
        session_id = getattr(conversation, 'session_id', '')
        if not isinstance(session_id, str) or not session_id:
            return ('', '')
        greeted = getattr(self, '_greeted_sessions', None)
        if greeted is None:
            greeted = set()
            self._greeted_sessions = greeted
        if session_id in greeted:
            return ('', '')
        if getattr(conversation, 'scene', None):
            greeted.add(session_id)
            return ('', '')
        feedback = getattr(conversation, 'interaction_feedback', None)
        if feedback is not None:
            snap = feedback.snapshot() if callable(getattr(feedback, 'snapshot', None)) else {}
            if (snap.get('questions') or getattr(feedback, 'records', None)
                    or getattr(feedback, 'played_records', None)):
                greeted.add(session_id)
                return ('', '')
        conv_active = getattr(conversation, 'conversation_active', None)
        if callable(conv_active) and conv_active():
            greeted.add(session_id)
            return ('', '')
        if not self._has_visible_person(environment, session_id):
            self._first_person_seen = (session_id, 0.0)
            return ('', '')
        captured = float(environment.get('captured') or 0.0)
        first_sess, first_at = getattr(self, '_first_person_seen', ('', 0.0))
        if first_sess != session_id or not first_at:
            self._first_person_seen = (session_id, captured)
            return ('', '')
        if captured - first_at < 3.0:
            return ('', '')
        identity_state, label = self._face_identity_state(environment)
        greeted.add(session_id)
        seen_text = (environment.get('description') or '').strip() or '镜头前已有可见人物在场'
        if identity_state == 'confirmed':
            problem = f'眼前已经有人在场，已认出是{label}；结合画面与已有认识，现在是否适合自然打个招呼？'
            payload = {
                '触发': '初次照面·尚未打招呼',
                '眼前刚发生': seen_text[:80],
                '身份状态': '已确认',
                '人物': label,
                '当前处境问题': problem,
            }
            notice = ''
        else:
            problem = '眼前已经有人在场，而这轮我们还没打过招呼；眼前人的身份尚未确认，现在是否适合自然打个普通招呼？'
            payload = {
                '触发': '初次照面·尚未打招呼',
                '眼前刚发生': seen_text[:80],
                '身份状态': '未确认',
                '当前处境问题': problem,
            }
            notice = '当前身份尚未确认，只作普通问候；不要问以前是否见过，也不要猜姓名或称呼。'
        cue_text = (
            '【即时视觉处境问题】'
            + json.dumps(payload, ensure_ascii=False)
            + '\n环境场可能滞后5至15秒，瞬时反应请以本帧所见与待整理证据为准；'
              '时机自然就简短打招呼，不合适选 quiet。'
            + ('\n' + notice if notice else '')
        )
        return (cue_text, f'initial_greet:{session_id}')

    def _mark_ready_watch_woken(self, session_id, watch):
        if not session_id or not watch:
            return
        sess, seen = getattr(self, '_woken_ready_watches', ('', {}))
        if sess != session_id:
            seen = {}
            self._woken_ready_watches = (session_id, seen)
        prev = seen.get(watch['id'])
        ver = round(float(watch.get('updated_at') or 0.0), 3)
        count = (prev[2] + 1) if (prev and len(prev) >= 3 and prev[0] == ver) else 1
        seen[watch['id']] = (ver, monotonic(), count)

    def _next_ready_watch(self, session_id, *, mark_woken=True):
        organizer = getattr(self.visual, 'field_organizer', None)
        if organizer is None or not session_id:
            return (None, '', '')
        from jshi.situation.field_watches import ready_watches
        with organizer.store._transaction() as db:
            ready = ready_watches(db, self.subject_id, session_id)
        if not ready:
            return (None, '', '')
        sess, seen = getattr(self, '_woken_ready_watches', ('', {}))
        if sess != session_id:
            seen = {}
            self._woken_ready_watches = (session_id, seen)
        now_m = monotonic()
        watch = None
        attempt = 1
        ver = 0.0
        for cand in ready:
            prev = seen.get(cand['id'])
            ver = round(float(cand.get('updated_at') or 0.0), 3)
            if prev and prev[0] == ver and (now_m - prev[1]) < 15.0:
                continue
            attempt = (prev[2] + 1) if (prev and len(prev) >= 3 and prev[0] == ver) else 1
            watch = cand
            break
        if watch is None:
            return (None, '', '')
        if mark_woken:
            self._mark_ready_watch_woken(session_id, watch)
        notes = [p.get('note') for p in (watch.get('progress') or ()) if isinstance(p, dict) and p.get('note')]
        payload = {
            '留心编号': f'W{watch["id"]}',
            '条件版本': watch.get('revision', 1),
            '要做的事': watch['goal'],
            '触发条件': watch['condition'],
            **({'已收集进展': notes[-3:]} if notes else {}),
            **({'涉及对象': watch['owner']} if watch.get('owner') else {}),
        }
        cue_text = (
            '【留心事项条件已成熟】'
            + json.dumps(payload, ensure_ascii=False)
            + '\n先用新观察核对这个条件和已收集进展。'
              '条件未齐、进展矛盾、已经兑现或不便打断时选 quiet，仍需兑现且证据齐备时再自然接话。'
        )
        return (watch, cue_text, f'field_watch:{watch["id"]}:{ver}:{attempt}')

    def _active_watch_companions(self, session_id):
        """Return brief summaries of active '留心中' watches to surface on instant return."""
        organizer = getattr(self.visual, 'field_organizer', None)
        if organizer is None or not session_id:
            return []
        from jshi.situation.field_watches import list_active
        with organizer.store._transaction() as db:
            rows = list_active(db, self.subject_id, session_id)
        items = []
        for w in rows or ():
            if w.get('status') != '留心中':
                continue
            goal = (w.get('goal') or '').strip()
            cond = (w.get('condition') or '').strip()
            if not goal:
                continue
            summary = f"W{w['id']}：{goal}" + (f"（条件：{cond}）" if cond else '')
            items.append(FocusItem(
                kind='watch_hint', priority=75, text='',
                summary=summary, raw=None,
            ))
        return items

    def _mark_field_question_seen(self, session_id, question):
        if not session_id or not question:
            return
        q_text = (question.get('text') or '').strip()
        if not q_text:
            return
        session, seen = getattr(self, '_woken_field_questions', ('', {}))
        if session != session_id or isinstance(seen, set):
            seen = {fid: '' for fid in seen} if session == session_id and isinstance(seen, set) else {}
            self._woken_field_questions = (session_id, seen)
        seen[question['id']] = q_text

    def _next_field_question(self, session_id, *, mark_seen=True):
        organizer = getattr(self.visual, 'field_organizer', None)
        if organizer is None or not session_id:
            return (None, '', '')
        from jshi.situation.field_journal import facts as field_facts
        with organizer.store._transaction() as db:
            rows = field_facts(db, self.subject_id, session_id)
        present_people = [
            r for r in rows
            if r.get('kind') == '人物现况'
            and json.loads(r.get('details') or '{}').get('在场') != '确认离场'
        ]
        if not present_people:
            return (None, '', '')
        session, seen = getattr(self, '_woken_field_questions', ('', {}))
        if session != session_id:
            seen = {}
            self._woken_field_questions = (session_id, seen)
        elif isinstance(seen, set):
            seen = {fid: '' for fid in seen}
            self._woken_field_questions = (session_id, seen)
        fresh = [
            r for r in sorted(rows, key=lambda r: (r.get('captured') or 0, r.get('id') or 0), reverse=True)
            if r.get('kind') == '疑问' and (r.get('text') or '').strip()
            and seen.get(r['id']) != (r.get('text') or '').strip()
        ]
        if not fresh:
            return (None, '', '')
        question = fresh[0]
        q_text = (question.get('text') or '').strip()
        if mark_seen:
            seen[question['id']] = q_text
        owner = (question.get('owner') or '').strip()
        gap = (question.get('gap') or '').strip()
        payload = {
            '问题编号': f'Q{question["id"]}',
            '涉及对象': owner,
            '当前处境问题': q_text[:160],
            **({'为何在意': gap[:100]} if gap else {}),
        }
        cue_text = (
            '【环境场待回应处境问题】'
            + json.dumps(payload, ensure_ascii=False)
            + '\n请结合当前环境场、现场清晰度与近期交往，像人一样判断此刻是否适合自然开口回应、打招呼或问清；'
              '时机不合适、刚问过或对方正在旁聊时选 quiet 安静等待。'
        )
        return (question, cue_text, f'field_q:{question["id"]}:{q_text}')

    def _field_question_cue(self, session_id):
        return self._next_field_question(session_id)[1]

    def on_field_committed(self, subject, session_id):
        if subject != self.subject_id or not session_id:
            return
        loop = getattr(self, '_loop', None)
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._offer_field_question_from_latest, session_id)
        except RuntimeError:
            pass

    def _offer_field_question_from_latest(self, session_id):
        if self.busy():
            return
        session = self.captures.active
        if session is None or not session.accepting:
            return
        conversation = self.conversation()
        if getattr(conversation, 'session_id', '') != session_id:
            return
        space_wakes = getattr(conversation, 'wakeups', None)
        if space_wakes is None or space_wakes.pending_contact():
            return
        ready_watch, w_cue, w_fp = self._next_ready_watch(session_id, mark_woken=False)
        last_live = getattr(self, '_last_live', None)
        if w_cue:
            env = scope = input_id = None
            if last_live and time() - last_live[0]['captured'] <= max(VISUAL_CONTACT_SECONDS, 60):
                env, scope, input_id = last_live
            elif hasattr(self.store, 'input_observation'):
                completed, _ = self.store.input_observation(self.subject_id)
                if completed:
                    env = completed
                    scope = None
                    input_id = f'watch-{ready_watch["id"]}-{int(time() * 1000)}'
            if env is None:
                return
            if scope is None:
                brief_scope = getattr(self.store, '_brief_scope', None)
                if brief_scope:
                    scope = brief_scope(self.subject_id, env['frame'])
            space_wakes.offer(
                'visual_contact', input_id, w_cue,
                fingerprint=w_fp, snapshot=env['id'], ttl=max(float(VISUAL_CONTACT_SECONDS), 20.0),
                scene_scope=(scope['field_stream'], scope['start_seq']) if scope else (),
                urgent=True,
            )
            pending = getattr(space_wakes, 'pending', None)
            if not isinstance(pending, dict) or getattr(pending.get('visual_contact'), 'description', None) == w_cue:
                self._mark_ready_watch_woken(session_id, ready_watch)
            return
        if not last_live:
            return
        env, scope, input_id = last_live
        if time() - env['captured'] > max(VISUAL_CONTACT_SECONDS, 60):
            return
        question, q_cue, q_fp = self._next_field_question(session_id, mark_seen=False)
        if not q_cue:
            return
        if scope is None:
            brief_scope = getattr(self.store, '_brief_scope', None)
            if brief_scope:
                scope = brief_scope(self.subject_id, env['frame'])
        space_wakes.offer(
            'visual_contact', input_id, q_cue,
            fingerprint=q_fp, snapshot=env['id'], ttl=float(VISUAL_CONTACT_SECONDS),
            scene_scope=(scope['field_stream'], scope['start_seq']) if scope else (),
        )
        pending = getattr(space_wakes, 'pending', None)
        if not isinstance(pending, dict) or getattr(pending.get('visual_contact'), 'description', None) == q_cue:
            self._mark_field_question_seen(session_id, question)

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

    def _face_enabled(self):
        return bool(getattr(getattr(self.visual, 'config', None), 'face_enabled', False))

    def _return_key(self, conversation, environment):
        session_id = getattr(conversation, 'session_id', '') if conversation is not None else ''
        since = (environment.get('field') or {}).get('presence_since') or environment.get('captured') or 0.0
        return (session_id or '', round(float(since), 1))

    def _cancel_return_window(self):
        win = getattr(self, '_return_window', None)
        if win is not None:
            task = win.get('task')
            if task is not None and not task.done():
                task.cancel()
            self._return_window = None

    def _mark_return_dispatched(self, rkey):
        dispatched = getattr(self, '_dispatched_returns', None)
        if dispatched is None:
            dispatched = {}
            self._dispatched_returns = dispatched
        now_m = monotonic()
        dispatched[rkey] = now_m
        for k in [k for k, ts in dispatched.items() if now_m - ts > 60.0]:
            dispatched.pop(k, None)

    def _enrich_return_with_quick_look(self, environment):
        last_live = getattr(self, '_last_live', None)
        if not last_live:
            return environment
        live_env = last_live[0]
        live_desc = (live_env.get('description') or '').strip()
        if not live_desc or float(live_env.get('captured') or 0.0) < float(environment.get('captured') or 0.0):
            return environment
        base_desc = (environment.get('description') or '').strip()
        if live_desc in base_desc:
            return environment
        merged = f'{base_desc} 当前画面：{live_desc}' if base_desc else live_desc
        env_copy = dict(environment)
        env_copy['description'] = merged
        if isinstance(environment.get('field'), dict):
            field_copy = dict(environment['field'])
            for key in ('contact', 'initiative'):
                val = (field_copy.get(key) or '').strip()
                if val and live_desc not in val:
                    field_copy[key] = f'{val} 当前画面：{live_desc}'
            env_copy['field'] = field_copy
        return env_copy

    async def _flush_return_window(self, rkey, environment, decision):
        wait_s = max(0.0, float(getattr(self, 'return_face_wait', 1.0)))
        try:
            await asyncio.sleep(wait_s)
        except asyncio.CancelledError:
            return
        win = getattr(self, '_return_window', None)
        if not win or win.get('key') != rkey:
            return
        self._return_window = None
        enriched = self._enrich_return_with_quick_look(environment)
        fallback_decision = dict(decision or {})
        fallback_decision['observation_recorded'] = True
        fallback_decision['_return_fallback'] = True
        await self.deliver(enriched, fallback_decision)

    async def deliver(self, environment, decision):
        if environment.get('reason') in {'local_detection', 'sample'}:
            return  # These updates reuse a description that was already delivered.
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        observation_only = bool(decision and decision.get('observation_only'))
        # Persist independent views before a busy conversational turn coalesces notifications.
        if not (decision or {}).get('observation_recorded') and (args := self._observation_args(environment)):
            await asyncio.to_thread(self._record_space, *args)
        presence_change = (environment.get('field') or {}).get('presence_change')
        if presence_change == 'not_detected':
            self._cancel_return_window()
        # A person coming back is a local measurement. Waiting here used to hold the
        # greeting until the main turn finished, so the fast path keeps its own copy.
        # Only that case reads the conversation early; other deliveries keep the
        # original number of lookups.
        returning = False
        if presence_change in ('detected', 'recognized_again'):
            conversation_now = self.conversation()
            returning = bool(getattr(conversation_now, 'wakeups', None) or self.text_wakes)
            if returning:
                rkey = self._return_key(conversation_now, environment)
                is_fallback = bool((decision or {}).get('_return_fallback'))
                if presence_change == 'detected':
                    wait_s = float(getattr(self, 'return_face_wait', 1.0))
                    need_face_wait = (
                        not is_fallback
                        and self._face_enabled()
                        and wait_s > 0
                        and self._face_identity_state(environment)[0] != 'confirmed'
                    )
                    if need_face_wait:
                        self._cancel_return_window()
                        task = asyncio.create_task(self._flush_return_window(rkey, environment, decision))
                        self._return_window = {'key': rkey, 'task': task}
                        return
                    self._cancel_return_window()
                    self._mark_return_dispatched(rkey)
                elif presence_change == 'recognized_again':
                    win = getattr(self, '_return_window', None)
                    dispatched = getattr(self, '_dispatched_returns', None) or {}
                    if win is not None:
                        # Face confirmed within the return window: cancel fallback and fire immediately.
                        self._cancel_return_window()
                        self._mark_return_dispatched(rkey)
                    elif (monotonic() - dispatched.get(rkey, -1e9)) < VISUAL_CONTACT_SECONDS:
                        # Same return episode already dispatched by the fallback timer; avoid double greeting.
                        return
                    else:
                        self._mark_return_dispatched(rkey)
        if returning:
            held = environment, observation_only
        else:
            self.pending = environment, observation_only
            while self.busy() or (self.captures.active and self.conversation() is None):
                await asyncio.sleep(.1)
            held, self.pending = self.pending, None
            if held is None:
                return
        environment, observation_only = held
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
        if returning and conversation is not None and callable(getattr(conversation, 'record', None)):
            conversation.record('person_return_cue', {
                'frame': environment.get('frame'),
                'captured': environment.get('captured'),
                'evidence': environment['field']['presence_change'],
                'busy': bool(self.busy()),
            })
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
        if (returning and not independent and live_observation and environment.get('description')
                and self.offer_scene_observation and conversation is not None):
            self.offer_scene_observation(environment, conversation, observation.input_id)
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
        presence = (environment.get('field') or {}).get('presence_change')
        candidates = []
        pending_q = (
            conversation.pending_visual_question
            if (live_observation and not cue and not observation_only and conversation)
            else None
        )
        if pending_q and monotonic() < pending_q['expires'] and environment['captured'] > pending_q['captured']:
            if scope is None:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
            if scope and (scope['field_stream'], scope['start_seq']) == pending_q['scope']:
                cue = '结合新观察再看看上次的疑问'
            conversation = self.conversation()

        if cue:
            instant_text = contact_context(
                cue, presence_change=presence, initial=environment.get('reason') == 'initial',
                changed=environment.get('change_degree') == 'high',
            )
            instant_fp = (
                ('recognized_again', environment['frame'])
                if presence == 'recognized_again'
                else environment['frame']
            )
            candidates.append(FocusItem(
                kind='instant', priority=100, text=instant_text, fingerprint=instant_fp,
                urgent=bool(returning), presence_change=bool(presence),
            ))

        if independent and space_wakes is not None and self.space_review.due(
                scope, environment, dwell=self.space_dwell, horizon=self.review_interval):
            feedback = getattr(conversation, 'interaction_feedback', None)
            asked_here = [q for q in feedback.snapshot()['questions']
                          if q['at_ms'] >= self.space_review.started * 1000] if feedback else []
            if any(asks_current_place(q['text']) for q in asked_here):
                self.space_review.covered = True
            elif not space_wakes.pending_contact() and environment['captured'] <= time():
                space_cue = ('几次独立观察已接成同一处空间。本次想弄清自己身在什么地方。'
                             '把已认出的特征和地点经验对起来。若地点称呼或用途仍影响理解，'
                             '眼前的人也方便回答，顺着正在进行的交往问清。时机不合适可以安静。')
                if asked_here:
                    space_cue += '这段交往中你已有问题完整播出。结合随后确实收到的回应，决定现在是否该等对方。'
                candidates.append(FocusItem(
                    kind='space', priority=40, text=space_cue,
                    fingerprint=environment['frame'], allow_observation_only=True,
                ))

        if (live_observation and conversation and space_wakes is not None
                and presence != 'not_detected'
                and (returning or not space_wakes.pending_contact())):
            ready_watch, w_cue, w_fp = await asyncio.to_thread(
                self._next_ready_watch, getattr(conversation, 'session_id', ''), mark_woken=False
            )
            if w_cue and ready_watch is not None:
                w_summary = f"W{ready_watch['id']}：{ready_watch['goal']}"
                if ready_watch.get('condition'):
                    w_summary += f"（条件：{ready_watch['condition']}）"
                candidates.append(FocusItem(
                    kind='watch', priority=80, text=w_cue, fingerprint=w_fp,
                    urgent=True, allow_observation_only=True,
                    min_ttl=max(float(VISUAL_CONTACT_SECONDS), 20.0),
                    extend_stale_ttl=True, summary=w_summary, raw=ready_watch,
                ))
            elif returning:
                hints = await asyncio.to_thread(
                    self._active_watch_companions, getattr(conversation, 'session_id', ''),
                )
                candidates.extend(hints)

        has_high_priority = any(c.kind in ('instant', 'watch') for c in candidates)
        has_space = any(c.kind == 'space' for c in candidates)
        if (live_observation and not has_high_priority and not has_space
                and conversation and space_wakes is not None and not space_wakes.pending_contact()):
            field_question, q_cue, q_fp = await asyncio.to_thread(
                self._next_field_question, getattr(conversation, 'session_id', ''), mark_seen=False
            )
            if q_cue and field_question is not None:
                candidates.append(FocusItem(
                    kind='question', priority=50, text=q_cue, fingerprint=q_fp,
                    allow_observation_only=True, extend_stale_ttl=True, raw=field_question,
                ))

        if (live_observation and not candidates
                and conversation and space_wakes is not None and not space_wakes.pending_contact()):
            g_cue, g_fp = await asyncio.to_thread(self._initial_greeting_cue, conversation, environment)
            if g_cue:
                candidates.append(FocusItem(
                    kind='initial_greeting', priority=90, text=g_cue, fingerprint=g_fp,
                    allow_observation_only=True, extend_stale_ttl=True,
                ))

        if live_observation:
            self._last_live = (environment, scope, envelope.input_id)

        sayhello = getattr(self, 'sayhello', None) or getattr(self.process, 'sayhello', None)
        if sayhello is not None:
            primary, context, merged = await asyncio.to_thread(
                sayhello.arbitrate_visual_focus,
                self.subject_id,
                candidates,
                allow_merge=(presence != 'not_detected'),
                session_id=getattr(conversation, 'session_id', ''),
                scene_scope=(scope['field_stream'], scope['start_seq']) if scope else (),
            )
        else:
            primary, context, merged = self._arbitrate_focus(
                candidates, allow_merge=(presence != 'not_detected'),
            )
        if observation_only and (primary is None or not primary.allow_observation_only):
            return
        if primary is not None and session and session is self.captures.active and session.accepting:
            if scope is None:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
            if session is not self.captures.active or not session.accepting:
                return
            ttl = VISUAL_CONTACT_SECONDS - max(0., time() - environment['captured'])
            if primary.extend_stale_ttl and ttl <= 0 and time() - environment['captured'] <= 60:
                ttl = float(VISUAL_CONTACT_SECONDS)
            min_ttl = max([primary.min_ttl] + [m.min_ttl for m in merged])
            if min_ttl > 0:
                ttl = max(ttl, min_ttl)
            if ttl > 0:
                wakes = conversation.wakeups if conversation else self.text_wakes
                transition = {'presence_change': True} if primary.presence_change else {}
                is_urgent = primary.urgent or any(m.urgent for m in merged)
                watch_urgent = {'urgent': True} if is_urgent else {}
                wakes.offer('visual_contact', envelope.input_id, context,
                            fingerprint=primary.fingerprint, snapshot=environment['id'], ttl=ttl,
                            **transition, **watch_urgent,
                            scene_scope=(scope['field_stream'], scope['start_seq']) if scope else ())
                pending = getattr(wakes, 'pending', None)
                accepted = (
                    not isinstance(pending, dict)
                    or getattr(pending.get('visual_contact'), 'description', None) == context
                )
                if accepted:
                    sess_id = getattr(conversation, 'session_id', '')
                    for item in (primary, *merged):
                        if item.kind == 'watch' and item.raw is not None:
                            self._mark_ready_watch_woken(sess_id, item.raw)
                        elif item.kind == 'question' and item.raw is not None:
                            self._mark_field_question_seen(sess_id, item.raw)
                        elif item.kind == 'space':
                            self.space_review.covered = True
            elif independent and conversation and scope:
                current = await asyncio.to_thread(self._new_review_sample, environment['id'])
                if current and self.captures.active is session and session.accepting and self.conversation() is conversation:
                    ttl = VISUAL_CONTACT_SECONDS - (time() - current['captured'])
                    if ttl > 0:
                        fallback_ctx = primary.text if primary.kind == 'space' else '新采样已到，结合当前能核对的材料审视现场。'
                        conversation.wakeups.offer('visual_contact', envelope.input_id, fallback_ctx,
                            fingerprint=environment['frame'], snapshot=environment['id'], ttl=ttl,
                            scene_scope=(scope['field_stream'], scope['start_seq']), review_anchor=current['frame'])
                        if primary.kind == 'space':
                            self.space_review.covered = True
        # A completed structured observation may contribute only background
        # (e.g. an unchanged interaction already reviewed). Sending that frame
        # down the generic perception path would wake the subject a second time.
        field = environment.get('field') or {}
        review_evidence = field.get('initiative') is not None and (field.get('contact') or field.get('next_check'))
        if live_observation and (primary is not None or review_evidence):
            self.process.note_entry_background(self.subject_id, observation)
        elif conversation is not None:
            conversation.enqueue_turn(envelope)
        else:
            self.process.note_entry_background(self.subject_id, observation)
            self.text_wakes.offer('perception', envelope.input_id, '有效视觉观察已进入共享现场；这是观察，不是人物发言。',
                                  fingerprint=('visual', ' '.join(envelope.text.split())))

    @staticmethod
    def _arbitrate_focus(candidates, *, allow_merge=True):
        """Select the highest-priority focus and merge at most one ready watch companion."""
        if not candidates:
            return (None, '', ())
        ordered = sorted(candidates, key=lambda c: c.priority, reverse=True)
        primary = ordered[0]
        merged = []
        context = primary.text
        if allow_merge and primary.kind in ('instant', 'initial_greeting'):
            for cand in ordered[1:]:
                if cand.kind in ('watch', 'watch_hint') and cand.summary:
                    merged.append(cand)
                    label = '【顺带一并关注的留心事项】' if cand.kind == 'watch' else '【留心中待核对事项】'
                    hint_tail = (
                        '\n若时机自然，可在本次回应中顺带一起处理，不必拆成两次开口。'
                        if cand.kind == 'watch'
                        else '\n该项仍在评估中；结合本次回归与条件判断，若条件已满足可顺带一起提醒，否则只正常打招呼。'
                    )
                    context = primary.text + '\n' + label + cand.summary + hint_tail
                    break
        return (primary, context, tuple(merged))
