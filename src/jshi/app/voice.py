"""Local microphone UI; speech credentials never leave the Python server."""
from __future__ import annotations

import asyncio
import hashlib
import base64
import json
import logging
import os
import re
import sqlite3
from time import monotonic, time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from pathlib import Path
from uuid import uuid4
from collections import deque

from jshi.fast.material import shared_material
from jshi.fast.record import judgment_record
from jshi.core import envelope_sources
from jshi.capabilities import available_screen_actions, presentation_actions, voice_interfaces, web_capabilities
from jshi.core.envelope import InputEnvelope, InputPart, SceneUtterance, SpeakerEvidence
from jshi.core.params import VOICE_INPUT_PAUSE_MS, VISUAL_TURN_IDLE_SECONDS
from jshi.core.inputpack import pack_input, packet
from jshi.models import ResponseItem, ResponsePlan
from jshi.models.review_budget import resource_snapshot
from jshi.recognition import ObjectProfile, new_object_id
from jshi.subject.domain import HistoryKind, HistoryRecord
from jshi.voice.cloud_alignment import attribution_scope
from jshi.voice.config import VoiceConfig
from jshi.voice.backends import ASR_BACKENDS, describe_asr
from jshi.voice.attention import ConversationAttention
from jshi.voice.audio_buffer import SessionAudio, read_segment
from jshi.voice.delivery import DeliveryTracker
from jshi.voice.identity import VoiceIdentities, attach_voiceprint
from jshi.voice.interaction import InteractionFeedback
from jshi.voice.jev import VoiceJEV
from jshi.subject.cancellation import TurnCancelled
from jshi.voice.timing import input_stage, stage, report_safely


def _due_notices(service, ids, retry):
    """Cool down the attempted tasks, not every new result for the recipient."""
    now = monotonic()
    for task in tuple(retry):
        if now >= retry[task]:
            del retry[task]
    cooling = tuple(task for task in ids if task in retry)
    if cooling:
        service.release_notices(cooling)
    return tuple(task for task in ids if task not in retry)


async def bounded_online_match(audio, transcript, speakers, executor, pending, timeout_s):
    """Cloud recognition must not queue indefinitely behind local identity work."""
    if not transcript.final:
        return transcript, pending
    if pending is not None and not pending.done():
        return replace(transcript, identity_uncertain=True, identity_note='声纹后台仍在处理，本句未取得比对结果'), pending
    pending = asyncio.get_running_loop().run_in_executor(executor, audio.match, transcript, speakers)
    pending.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    try:
        return await asyncio.wait_for(asyncio.shield(pending), timeout_s), pending
    except asyncio.TimeoutError:
        return replace(transcript, identity_uncertain=True, identity_note='声纹比对未及时返回，不延迟语音输入'), pending
    except Exception:
        logging.getLogger(__name__).exception('Online voice identity failed; transcript retained')
        return replace(transcript, identity_uncertain=True, identity_note='声纹比对失败，本句声音归属待定'), pending
from jshi.voice.contracts import Transcript
from jshi.voice.volc import VolcVoice


from jshi.core.environment_scene import EnvelopeJournal, main_scene
from .voice_judge import VoiceJudgmentMixin
from .voice_scene_response import VoiceSceneResponseMixin
from .voice_turn import VoiceTurnMixin
from .voice_waiter_review import WaiterReviewMixin

if TYPE_CHECKING:
    from jshi.subject.wakeups import WakeQueue
    from jshi.voice.direct_reply import DirectReplyState
    from jshi.voice.jev_scene import JEVSceneStore


AUTONOMOUS_POLL_SECONDS = .5
# Interim ASR can go quiet while local speaker alignment finishes. Hold only
# speculative reviews for two poll intervals, never user turns or playback.
AUTONOMOUS_ASR_GRACE_S = 2 * AUTONOMOUS_POLL_SECONDS
PLAYED_SCENE_BATCH_S = 5.0


def _instant_contact(signal):
    return signal.source == 'visual_contact' and any(
        o.source_kind == 'perception' and o.form == 'instant' for o in signal.opportunities)


class MainTurnQueue(asyncio.Queue):
    """Keep independent reviewed matters in FIFO order as ordinary speech groups coalesce."""
    @staticmethod
    def group(item):
        call = item.jev_calls[-1] if item.jev_calls else {}
        if call.get('reviewed_visual'):
            return (item.input_id, item.source)
        if call.get('reviewed_work') and not call.get('legacy_single_gate'):
            return (call.get('work_target') or item.input_id, item.source)
        return None

    def can_merge_next(self, envelope):
        return bool(self._queue) and self.group(self._queue[0][0]) == self.group(envelope)

    def all_can_merge(self, envelope):
        group = self.group(envelope)
        return all(self.group(item) == group for item, _ in self._queue)


def _note_review_input(process):
    executor = getattr(process, 'reflection_executor', None)
    if executor is not None:
        executor.note_input()


class VoiceConversation(VoiceJudgmentMixin, VoiceSceneResponseMixin, VoiceTurnMixin, WaiterReviewMixin):
    def __init__(self, process, subject_id: str, cloud, send, *, jev=None, timeout_s=3.0, local_speakers=None, input_pause_s=VOICE_INPUT_PAUSE_MS / 1000, sample_source=None, candidate_timeout_s=1.2, session_id=None, input_max_batch_s=12.0, input_batch_chars=20, scene_idle_s=15.0, scene_batch_inputs=6, scene_batch_chars=800, scene_max_wait_s=30.0, environment_idle_s=VISUAL_TURN_IDLE_SECONDS, personal_speakers=None, audio_preparer=None, utterance_material=False) -> None:
        self.process, self.subject_id, self.cloud, self.send = process, subject_id, cloud, send
        self.utterance_material = utterance_material
        self.screen_avatar = False
        self.phone_screen_available = None
        self.personal_speakers = personal_speakers
        from jshi.voice.sources import SpeakerAudioPreparer
        # accept() already retained original PCM. Only separated sources need new samples.
        self.audio_preparer = audio_preparer or SpeakerAudioPreparer(include_original_pcm=False)
        self.session_id = session_id or uuid4().hex
        if not isinstance(self.session_id, str) or not self.session_id.isalnum() or len(self.session_id) > 64:
            raise ValueError("invalid voice session identifier")
        self.identities = VoiceIdentities.for_process(process, subject_id, self.session_id)
        self.delivery = DeliveryTracker()
        from jshi.voice.dialogue import dialogue_state
        self.dialogue = dialogue_state(process)
        self.dialogue.import_history(subject_id, process.repository.list_history(subject_id, HistoryKind.FACT, 2000))
        previous = [r for r in process.repository.list_history(subject_id, HistoryKind.FACT, 100)
                    if r.event_type == "voice_delivery" and r.content.get("reply_id")]
        if previous:
            self.delivery.previous = dict(previous[-1].content)
        self.prior_session_spoken = (self.delivery.previous or {}).get("played_text") or ""
        self.jev = jev or VoiceJEV()
        if isinstance(self.jev, VoiceJEV):
            self.jev.capability_process = process
        self.face_question = None
        self.last_face_name_question = None
        self.unplayed_face_questions = {}
        self.question_playback = {}
        self.face_answer_samples = {}
        self.pending_visual_question = None
        self.previous_visual_review = None
        self.visual_address_names = set()
        self.recent_scene_voice = None
        self.environment_scene = EnvelopeJournal()
        self.last_visual_action = None
        from jshi.decision import decision_service
        from jshi.voice.entry_scheduler import EntryScheduler
        self.decisions = decision_service(process)
        self.entry_scheduler = EntryScheduler(self.decisions, self.record, self.stop)
        self.entry_scheduler.on_ready = self._release_deferred_entry
        self.entry_scheduler.work_busy = lambda: not self.slow_work.active() and (
            self._response_in_progress() or (self.turn_busy and self.active_turn is None)
            or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'})
        self.entry_scheduler.work_context = lambda: tuple(self.scene)[-12:]
        self.entry_scheduler.on_effect = self.apply_schedule_effect
        self.premise_changed = False
        from jshi.voice.provisional import PreparationManager
        from jshi.voice.feedback import FeedbackArbiter
        from jshi.voice.early_recall import CombinedRecall
        self.preparation = PreparationManager(self)
        self.combined_recall = CombinedRecall()
        self.feedback = FeedbackArbiter()
        self.speech_active = lambda: False
        self._autonomous_asr_until = 0.
        self.local_speakers = local_speakers
        self.sample_source = sample_source
        from jshi.voice.utterance_organizer import UtteranceOrganizer
        self.utterance_organizer = UtteranceOrganizer()
        self.input_records = {}
        self.asr_timings = {}
        self.jev_pending_inputs = {}
        self.continuation_check = None
        self.sample_bytes = 0
        self.annotations = {}
        self.personal_label_lock = asyncio.Lock()
        self.background_tasks = set()
        self.personal_prediction_lock = asyncio.Lock()
        self.personal_prediction_jobs = {}
        self.parallel_identity = None
        self.debug_history = deque(maxlen=12)
        self.voice_timings = {}
        self.last_jev = None
        from jshi.voice.direct_reply import reply_state
        self.direct_replies = reply_state(process)
        from jshi.memorycontrol.fast_queue import FastMemoryQueue
        from jshi.sayhello import SayHelloCoordinator
        repo_path = getattr(getattr(process, 'repository', None), 'path', None)
        self.fast_memory_queue = FastMemoryQueue(repo_path) if repo_path else None
        self.sayhello = getattr(process, 'sayhello', None) or (SayHelloCoordinator(repo_path) if repo_path else None)
        self._fast_dialogue_meta = {}
        self._fast_settled_played = {}
        self._fast_field_recorded = set()
        self._place_speech_breaks = deque(maxlen=32)
        from jshi.voice.wait_ack import wait_timing
        self.wait_ack_timing = wait_timing(process)
        self.timeout_s = timeout_s
        # Legacy constructor settings remain accepted, but no longer govern collection.
        self.input_max_batch_s = max(.01, float(input_max_batch_s))
        self.input_batch_chars = max(0, int(input_batch_chars))
        self.input_carry = None
        self.accepting_batch = asyncio.Lock()
        self._last_jev_notice = 0.0
        self.input_pause_s = input_pause_s
        self.last_input_at = 0.0
        self.environment_idle_s = max(0, environment_idle_s)
        self.pending_environment = None
        self.environment_task = None
        self.turn_busy = False
        self.speech_input_at = {}
        self.input_idle = asyncio.Event()
        self.input_idle.set()
        self.queue = asyncio.Queue(maxsize=64)
        # Displayed speech groups awaiting entry judgment, in arrival order.
        self.judge_pending = deque()
        self.judge_ready = asyncio.Event()
        self.judging = 0  # Queued batches and directly started speech judgments both own the input.
        self.turn_queue = MainTurnQueue()
        self.epoch = 0
        # Only explicit stop/close revokes incoming speech. A semantic redirect
        # can change the playback epoch while the next input is being prepared.
        self.input_generation = 0
        self.last_input_stop = None
        self._close_task = None
        self.work_epoch_inputs = {}
        self.closed = False
        self.output_disconnected = False
        self.tts_task = None
        self.pending_voice = False
        self._phone_pause_task = None
        self._phone_pause_id = None
        self.last_track = ""
        self.reply_records = {}
        self.direct_reply_ids = set()
        self.recorded_inputs = deque(maxlen=256)
        self.reply_epochs = {}
        self._watch_turns = {}
        self._receipt_tasks = {}
        self._played_write = None
        self.tool_handling = {}
        self.tool_notice_deliveries = {}
        self.turn_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jshi-voice-turn")
        # A started HTTP call cannot be cancelled: one leftover call and the work-collision
        # entry may still be finishing while a fresh batch starts.
        self.jev_workers = 3
        self.jev_executor = ThreadPoolExecutor(max_workers=self.jev_workers, thread_name_prefix="jshi-voice-jev")
        self.jev_running = set()
        self.replaced_jev_calls = set()
        self.entry_scheduler.running_calls = lambda: tuple(f for f in self.jev_running if not f.done())
        self.permit_sequence = 0
        self.write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jshi-voice-write")
        self.code_owner = {}
        self.code_labels = {}
        self.candidate_cache = {}
        self.candidate_timeout_s = max(.01, float(candidate_timeout_s))
        self.candidate_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jshi-voice-candidates")
        self.candidate_future = None
        self.sample_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jshi-voice-samples')
        self.sample_jobs = set()
        self.sound_owner = {}
        self.sound_source = {}
        self.source_speakers = {}
        self.main_reviews = deque(maxlen=2)
        self.jev_scene_calls = deque(maxlen=24)
        self.interaction_feedback = InteractionFeedback()
        self.reply_input_ids = {}
        self._reply_origins = {}
        from jshi.voice.slow_work import SlowWork
        self.slow_work = SlowWork()
        self.slow_ack_owners = {}
        self._main_speech_claims = {}
        self._after_ack_previews = {}
        self.slow_candidates = {}
        self.waiting_revisions = {}
        self.queued_work = {}
        self.unbound_expressions = {}
        self.unsettled_work_inputs = {}
        self.waiter_rechecks = {}
        self.covering_expressions = {}
        self.waiting_expressions = {}
        self.slow_flush_held = {}
        self._audio_review_changed = asyncio.Event()
        self._ordinary_contacts = {}
        self.retired_turns = {}
        self.answer_status = {}
        self.answer_handling = deque(maxlen=3)
        self.interruptions = deque(maxlen=2)
        self.redirected_pause = None
        self.answer_sound_codes = {}
        from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter, scene_model_for
        self.jev_scene_store = JEVSceneStore(process.repository.path.parent / "jev_scenes" / hashlib.sha256(subject_id.encode()).hexdigest()[:16] / (self.session_id + ".json"))
        from jshi.recognition.link_updates import retry_links
        retry_links(process,subject_id,personal=self.personal_speakers,live_scene=self.jev_scene_store,local=self.local_speakers)

        saved = self.jev_scene_store.snapshot()
        self.code_owner.update(saved["codes"])
        self.code_labels.update(saved["labels"])
        enable_jev_scene = os.getenv('JSHI_ENABLE_JEV_SCENE', '').strip() == '1' or not getattr(getattr(process, 'vision', None), 'field_organizer', None)
        review_model = scene_model_for(process, self.jev) if enable_jev_scene else None
        self.person_reviewer = JEVSceneWriter(review_model, process=process) if review_model is not None else None
        self.person_review_queue = asyncio.Queue(maxsize=1)
        self._last_main_scene_trigger = monotonic()
        self._last_scene_attempt = 0.0
        self.scene_idle_s = max(0.0, scene_idle_s)
        self.scene_batch_inputs = max(1, scene_batch_inputs)
        self.scene_batch_chars = max(1, scene_batch_chars)
        self.scene_max_wait_s = max(0.0, scene_max_wait_s)
        self.person_review_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jshi-person-review')
        self.person_review_worker = asyncio.create_task(self._person_reviews())
        self.unknown_inputs = process.unknown_inputs
        self.write_queue = asyncio.Queue()
        self._pending_played_write: tuple[str, asyncio.TimerHandle] | None = None
        self.failed_write_jobs = []
        self.write_retried = asyncio.Event()
        self.played_history = deque(maxlen=24)
        self.write_worker = asyncio.create_task(self._writes())
        self.jev_future = None
        self.active_turn = None
        self.session_started_at_ms = time() * 1000
        self.last_settled_at_ms = self.session_started_at_ms
        self.scene = deque(maxlen=24)
        self.pending_plans = deque(maxlen=32)
        self.turn_sequence = 0
        self.last_debug = None
        self.scene_id = new_object_id()
        # These IDs represent the whole scene or any unassigned voice in this session.
        self._non_person_ids = (self.scene_id, self.identities.unassigned.object_id)
        self.attention = ConversationAttention()
        self.remembered_voices = set()
        self.pending_rename = None
        self.unreported_jev = []
        self.worker = asyncio.create_task(self._work())
        self.judge_worker = asyncio.create_task(self._judge_work())
        self.turn_worker = asyncio.create_task(self._turns())
        from jshi.subject.wakeups import WakeQueue
        self.wake_signal = asyncio.Event()
        self.wakeups = WakeQueue(notify=self.wake_signal.set)
        self.human_interaction = {}
        self.tool_wake_retry = {}
        self.wake_batches = {}
        self.visual_handoffs = {}
        self.autonomous_worker = asyncio.create_task(self._autonomous_turns())
        executor = getattr(process, 'reflection_executor', None)
        from .voice_background import reflection_busy
        self._scene_write_active = False
        self._reflection_token = executor.start(subject_id, lambda: reflection_busy(self)) if executor else None

        from .tool_preflight import EstimateBridge
        service = getattr(process, 'tool_service', None)
        self.estimate_bridge = (EstimateBridge(self, service)
                                if callable(getattr(service, 'subscribe_estimates', None)) else None)

        for task in (self.worker, self.judge_worker, self.turn_worker, self.autonomous_worker,
                     self.write_worker, self.person_review_worker):
            task.add_done_callback(self._watch_worker)

    def _watch_worker(self, task):
        if task.cancelled() or self.closed:
            return
        error = task.exception()
        if error is not None:
            name = task.get_coro().__name__
            logging.getLogger(__name__).error('Voice worker %s exited', name, exc_info=error)
            self._background(self.emit('notice', device_notice=True,
                                       text=f'语音处理任务 {name} 异常退出，请重新连接。'))

    @property
    def screen_avatar(self):
        return self._desktop_screen_avatar or bool(self.phone_screen_available and self.phone_screen_available())

    @screen_avatar.setter
    def screen_avatar(self, visible):
        self._desktop_screen_avatar = visible

    async def emit(self, kind: str, **payload) -> bool:
        if kind in {'pause', 'resume', 'stop', 'block_next', 'clear_block'}:
            self.permit_sequence += 1
            payload['permit_seq'] = self.permit_sequence
        if kind == 'flow_phase':
            payload.setdefault('at_ms', time() * 1000)
        if not self.closed and not self.output_disconnected:
            try:
                await self.send({"type": kind, **payload})
                return True
            except ConnectionError:
                # The close handler still owns task/executor cleanup. Suppress
                # further browser writes during that close-handler race.
                self.output_disconnected = True
        return False

    def stamp_pipeline(self, iid, **times):
        row = self.input_records.get(iid)
        if row is None:
            return {}
        clock = row.setdefault('pipeline', {})
        for key, value in times.items():
            if value is not None:
                clock[key] = value
        return clock

    async def publish_pipeline(self, iids):
        for iid in iids:
            row = self.input_records.get(iid)
            if row and row.get('pipeline'):
                await self.emit('pipeline_clock', input_id=iid, pipeline=dict(row['pipeline']))

    def resolve_speaker(self, transcript):
        return self.identities.resolve(transcript.track_id, voiceprint_id=transcript.voiceprint_id,
            confidence=transcript.confidence, cluster_id=transcript.speaker_cluster_id,
            uncertain=transcript.identity_uncertain, tentative=transcript.identity_tentative,
            local_confirmation_threshold=getattr(self.local_speakers, 'confirmation_threshold', None))

    async def diagnostics(self, section: str, *, activity_id="", part="all", purpose="all") -> None:
        if section not in {"prompt", "timing", "tool", "input", "scene", "identity", "delivery", "jev", "jev_scene", "response"}:
            return
        if section == "jev_scene":
            await self.emit("debug", section=section, activity_id=activity_id,
                text=json.dumps(self.jev_scene_store.snapshot(), ensure_ascii=False, indent=2))
            return
        snapshot = next((r for r in self.debug_history if r['activity_id'] == activity_id), None) if activity_id else self.last_debug
        if snapshot is None:
            await self.emit("debug", section=section, text="还没有已完成的语音轮次。")
            return
        import json
        activity_id = snapshot["activity_id"]
        if section == "prompt":
            def read_prompt():
                store = getattr(self.process, "step_inputs", None)
                if store is None:
                    return "本轮没有提示词记录。", []
                rows = store._read()
                prompts = {r.get("hash"): r.get("text", "") for r in rows if r.get("kind") == "prompt"}
                jev_calls = snapshot.get('timing', {}).get('voice', {}).get('jev_calls', [])
                linked_ids = {activity_id, *(call['prompt_activity_id'] for call in jev_calls if call.get('prompt_activity_id'))}
                if purpose == "voice_jev_scene":
                    linked_ids.update(r.get("activity_id") for r in rows if r.get("purpose") == "voice_jev_scene"
                        and r.get("activity_id") in self.jev_scene_calls)
                calls = [r for r in rows if r.get("kind") == "call" and r.get("activity_id") in linked_ids
                         and r.get("subject_id") == self.subject_id]
                import re
                from jshi.app.talk_session import _extract_prompt_section, _extract_json_schema, _PROMPT_SECTION_ALIASES
                sections = []
                rendered = []
                for r in calls:
                    system, user = prompts.get(r.get('system_hash'), '记录已清理'), r.get('user_text', '')
                    sections.extend(re.findall(r'^【([^\n】]+)】\s*$', system + '\n' + user, re.M))
                    if purpose != 'all' and r.get('purpose') != purpose and not (purpose == 'voice_jev' and r.get('purpose') in {'voice_jev_entry', 'voice_jev_identity', 'voice_jev_prepare', 'voice_jev_handoff'}):
                        continue
                    if part == 'all': body = 'system\n' + system + '\nuser\n' + user
                    elif part == 'system': body = system
                    elif part == 'user': body = user
                    elif part == 'schema': body = _extract_json_schema(system) or '没有找到 JSON Schema。'
                    else:
                        name = _PROMPT_SECTION_ALIASES.get(part, part)
                        body = _extract_prompt_section(system, name) or _extract_prompt_section(user, name) or '没有找到区块：' + part
                    rendered.append(f"[{r.get('purpose')} · {r.get('model')}]\n{body}")
                empty = '本轮没有该调用的提示词记录。'
                if purpose == 'voice_jev' and not rendered:
                    if jev_calls and all(call.get('prompt_requested') is False for call in jev_calls):
                        empty = '本轮JEV未发出模型请求（规则处理或前次请求仍在运行），没有模型提示词。'
                    else:
                        empty = '这一轮没有可读取的JEV实际提示词（未保存或记录已清理），无法事后还原；新版会记录后续JEV模型请求。'
                return '\n\n'.join(rendered) or empty, list(dict.fromkeys(sections))
            value, sections = await asyncio.to_thread(read_prompt)
        else:
            value = json.dumps(snapshot[section], ensure_ascii=False, indent=2, default=str)
            sections = []
        await self.emit("debug", section=section, activity_id=activity_id, text=value, sections=sections)

    def link_selected_inputs(self, input_ids, target_id, *, basis='manual_annotation', voice_trigger=None):
        """Commit scoped identity evidence and project it to live conversation stores."""
        from jshi.recognition.acquaintance import acquaintance_store
        store = acquaintance_store(self.process)
        target = self.process.profiles.get(target_id)
        if target is None or target.status == 'rejected':
            raise ValueError('关联目标人物不存在')
        groups = {}
        voice_evidence = {}
        if basis == 'verified_voice':
            # A diarization cluster proposes what to inspect. Only the old
            # utterance's own audio and its settled attribution can support a link.
            used = {iid for link in store.links(self.subject_id, active_only=False)
                    for iid in link['inputs']}
            for iid in input_ids:
                if iid not in used and (proof := self._verified_voice_basis(iid, target_id)):
                    voice_evidence[iid] = proof
            if voice_evidence:
                from jshi.voice.personal_store import PersonalStore
                sample_path = getattr(getattr(self.personal_speakers, 'store', None), 'path', None)
                if sample_path is None:
                    sample_path = PersonalStore.subject_root(self.process.repository.path.parent, self.subject_id) / 'samples.sqlite3'
                try:
                    protected = self.unknown_inputs.bound_inputs(voice_evidence)
                    protected.update(PersonalStore.conflicting_manual_inputs(
                        sample_path, self.session_id, voice_evidence, target_id))
                except (sqlite3.Error, OSError) as exc:
                    self.record('voice_link_check_unavailable', {'error': str(exc)})
                    return []
                for iid in protected:
                    voice_evidence.pop(iid, None)
            input_ids = voice_evidence
        for iid in input_ids:
            original = self.source_speakers.get(iid)
            if original and original.object_id != target_id:
                groups.setdefault(original.object_id, []).append(iid)
            elif original and basis in {'manual_annotation', 'manual_selection'}:
                store.selected_name_witness(self.subject_id, self.session_id, iid, target_id)
        from jshi.recognition.link_updates import MODULES, apply_link
        self.assign_code(target_id,target.label)
        keys=[]
        for source, ids in groups.items():
            payload={'session':self.session_id,'codes':dict(self.code_owner),'labels':dict(self.code_labels),'source_label':self.source_speakers[ids[0]].label,
                'texts':{i:self.input_records[i]['transcript'].text for i in ids if self.input_records.get(i,{}).get('transcript')},
                'bindings':{i:self.input_records.get(i,{}).get('personal_label_before',{}).get('binding') for i in ids},
                'sample_baselines':{i:self.input_records[i]['personal_label_before'].get('sample') for i in ids
                    if 'sample' in self.input_records.get(i,{}).get('personal_label_before',{})}}
            # Capture each claim's own baseline in the transaction that first moves it.
            payload['prior_name_claims'] = None
            if self.local_speakers is not None and hasattr(self.local_speakers,'path'):
                payload['voice_bank']=os.path.relpath(self.local_speakers.path,self.process.repository.path.parent)
                payload['voice_model']=self.local_speakers.model_id
            from hashlib import sha256
            key=sha256(json.dumps([self.subject_id,self.session_id,source,target_id,sorted(ids)],ensure_ascii=False).encode()).hexdigest()
            modules = MODULES
            if basis == 'verified_voice':
                # The scene already judged these lines. This link certifies their
                # archival owner; it neither corrects the scene nor enrolls voiceprints.
                payload['preserve_utterance_attribution'] = True
                payload['verified_voice_evidence'] = {
                    'version': 1, 'trigger': voice_trigger,
                    'utterances': {iid: voice_evidence[iid] for iid in ids},
                }
                modules = tuple(m for m in MODULES if m not in ('scene', 'main_scene', 'samples', 'voiceprints'))
            key=store.link(self.subject_id,source,target_id,ids,basis=basis,modules=modules,link_id=key,facts=payload)
            apply_link(self.process,key,personal=self.personal_speakers,live_scene=self.jev_scene_store,local=self.local_speakers)
            if basis == 'verified_voice':
                # This utterance already has an independent attribution. Keep its source.
                keys.append(key)
                continue
            for iid in ids:
                original=self.source_speakers[iid]
                self.annotations[iid]=replace(original,object_id=target_id,label=target.label,
                    status='recognized',method='manual_annotation')
                self.environment_scene.feedback(iid, target.label, '已确认', basis,
                    '人工标注', self.assign_code(target_id, target.label))
            self.scene=deque((replace(u,speaker=self.annotations.get(u.input_id,u.speaker)) for u in self.scene),maxlen=24)
            keys.append(key)
        return keys

    def _verified_voice_basis(self, iid, target):
        original = self.source_speakers.get(iid)
        settled = self.annotations.get(iid)
        row = self.input_records.get(iid, {})
        utterance = row.get('transcript')
        if (not original or original.method not in ('anonymous_voice_cluster', 'voice_continuity')
                or not settled or settled.object_id != target or settled.status != 'recognized'
                or settled.method not in ('score_confirmation', 'jev_attribution')
                or not utterance or row.get('superseded_by') or utterance.overlap
                or utterance.identity_uncertain or utterance.identity_tentative or attribution_scope(utterance)):
            return None
        marker = self.voice_confidence_marker(iid, settled)
        confirmation = marker['score_confirmation']
        if confirmation.get('object_id') != target:
            return None
        judgment = row.get('utterance_judgment', {})
        supported = judgment.get('person') == target and judgment.get('certainty') == '确定'
        if judgment.get('person') != target and (judgment.get('certainty') == '确定' or judgment.get('independent_basis')):
            return None
        if settled.method == 'jev_attribution' and not supported:
            return None
        return {
            'input_id': iid, 'original_text': utterance.text, 'source_person': original.object_id,
            'target_person': target, 'attribution_method': settled.method,
            'confirmation_rule': confirmation['rule'],
            'voice_candidates': marker['voice_similarity'], 'classifier_candidates': marker['mlp_scores'],
            **({'judgment': judgment} if supported else {}),
        }

    def revoke_person_link(self, link_id):
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.recognition.link_updates import apply_link
        store=acquaintance_store(self.process)
        if link_id not in {r['id'] for r in store.links(self.subject_id,active_only=False)}:
            raise ValueError('人物关联不属于当前主体')
        link=next(r for r in store.links(self.subject_id,active_only=False) if r['id']==link_id)
        store.revoke(link_id)
        restore = () if store.facts(link_id).get('preserve_utterance_attribution') else link['inputs']
        for iid in restore:
            original=self.source_speakers.get(iid)
            current=self.annotations.get(iid)
            if original and current and current.object_id==link['target']:
                self.annotations[iid]=original
                self.environment_scene.feedback(iid, original.label, original.status, '撤销先前关联，恢复原归属', '人工标注', revoked=True)
                transcript=self.input_records.get(iid,{}).get('transcript')
                if transcript is not None:
                    for table,key in ((self.identities.tracks,transcript.track_id),
                                      (self.identities.clusters,transcript.speaker_cluster_id)):
                        existing=table.get(key)
                        if existing and existing.object_id==link['target']: table[key]=original
                    associated=self.identities.associations.get(original.object_id)
                    if associated and associated.object_id==link['target']:
                        self.identities.associations.pop(original.object_id,None)
        self.scene=deque((replace(u,speaker=self.annotations.get(u.input_id,u.speaker)) for u in self.scene),maxlen=24)
        return apply_link(self.process,link_id,personal=self.personal_speakers,live_scene=self.jev_scene_store,local=self.local_speakers)

    async def enroll_inputs(self, input_ids, name):
        try:
            if not isinstance(input_ids, list) or not 1 <= len(input_ids) <= 32:
                raise ValueError('请选择 1–32 条输入')
            name = str(name).strip()
            if not name or len(name) > 40 or any(c in name for c in '\r\n'):
                raise ValueError('请填写一个简短姓名')
            if self.local_speakers is None:
                raise ValueError('本地声纹模型尚未加载')
            selected_pairs = []
            for iid in dict.fromkeys(input_ids):
                row = self.input_records.get(str(iid))
                if row is None or not row['pcm']:
                    raise ValueError('所选声音已过期或没有音频，请选择近期发言')
                if row['transcript'].overlap:
                    raise ValueError('所选发言含重叠声音，请选择清晰、单人发言')
                selected_pairs.append((iid, row))
            selected_pairs.sort(key=lambda pair: (pair[1]['transcript'].start_ms, pair[1]['transcript'].end_ms))
            selected = [row for _, row in selected_pairs]
            previous = {}
            for iid, row in selected_pairs:
                t = row['transcript']
                old = self.source_speakers.get(iid)
                if old is None:
                    old = self.resolve_speaker(t)
                previous[iid] = old
            evidence, _ = self.identities.introduce('manual-' + uuid4().hex, name, basis='manual_selection')
            if evidence.status != 'introduced':
                raise ValueError('这个姓名对应多个对象，请使用唯一的姓名或别名')
            stats = await asyncio.to_thread(self.local_speakers.enroll_samples, [r['pcm'] for r in selected], evidence.object_id, user_labeled=True,
                                          sample_ids=[iid for iid, _ in selected_pairs], session_id=self.session_id)
            retired = set()
            for iid, row in selected_pairs:
                old = previous[iid]
                profile = self.process.profiles.get(old.object_id)
                if profile and profile.source == 'voice_anonymous' and profile.label.startswith('未命名访客') and old.object_id != evidence.object_id:
                    # A selection confirms these inputs only; keep other anonymous history isolated.
                    pass
                cluster = row['transcript'].speaker_cluster_id
                if cluster:
                    self.identities.clusters[cluster] = evidence
                    if hasattr(self.local_speakers, 'discard_pending'):
                        await asyncio.to_thread(self.local_speakers.discard_pending, cluster)
            for old_id in retired:
                await asyncio.to_thread(self.local_speakers.forget, old_id)
            for iid, row in selected_pairs:
                who = replace(evidence, track_id=row['transcript'].track_id, status='recognized', method='manual_annotation')
                self.annotations[iid] = who
            self.scene = deque((replace(u, speaker=self.identities.associated(self.annotations.get(u.input_id, u.speaker))) for u in self.scene), maxlen=24)
            self.record('voice_manual_enrollment', {'input_ids': input_ids, 'object_id': evidence.object_id, 'label': evidence.label,
                'retired_temporary_voice_ids': sorted(retired), **stats})
            self.jev_scene_store.correct(self._scene_correction(input_ids, self.assign_code(evidence.object_id, evidence.label)),
                codes=self.code_owner, labels=self.code_labels)
            self.unknown_inputs.bind(tuple(input_ids), evidence.object_id)
            self.link_selected_inputs(input_ids,evidence.object_id,basis='manual_selection')
            if self.personal_speakers is not None:
                for iid, row in selected_pairs:
                    self.personal_speakers.submit_capture(row['pcm'], evidence.object_id, self.session_id,
                        iid, self.local_speakers, source='manual')
            await self.emit('enrollment', input_ids=input_ids, object_id=evidence.object_id, label=evidence.label, **stats)
        except Exception as exc:
            ids = list(dict.fromkeys(input_ids)) if isinstance(input_ids, list) else []
            problem_ids = [ids[i] for i in getattr(exc, 'sample_indices', ()) if i < len(ids)]
            await self.emit('enrollment_error', text=str(exc), problem_input_ids=problem_ids)

    async def label_personal_inputs(self, input_ids, object_id):
        """Human labels survive short-clip voiceprint enrollment rejection."""
        async with self.personal_label_lock:
            await self._label_personal_inputs(input_ids, object_id)

    async def _publish_personal_auto(self, input_id, job):
        try:
            sid = await asyncio.wrap_future(job['future'])
            if sid is None:
                return
            async with self.personal_label_lock:
                row = self.input_records.get(input_id)
                saved = await asyncio.to_thread(self.personal_speakers.store.sample, sid)
                if (not row or not saved or saved['source'] != 'voiceprint'
                        or 'personal_label_before' in row):
                    return
                row['personal_auto_saved'] = saved['object_id']
                person = self.process.profiles.get(saved['object_id'])
                if person is None:
                    return
                await self.emit('personal_auto_labelled', input_ids=[input_id],
                    object_id=saved['object_id'], label=person.label, score=saved['score'])
        except Exception as exc:
            self.record('personal_voice_auto_failed', {'input_id': input_id, 'reason': str(exc)})

    async def _label_personal_inputs(self, input_ids, object_id):
        try:
            if self.personal_speakers is None:
                raise ValueError('个人声音学习尚未启用')
            if not isinstance(input_ids, list) or not 1 <= len(input_ids) <= 32:
                raise ValueError('请选择 1–32 条声音')
            from jshi.voice.personal_store import OTHER_VOICE
            negative_only = object_id == OTHER_VOICE
            profile = None if negative_only else self.personal_speakers._person(object_id)
            selected = []
            for iid in dict.fromkeys(input_ids):
                row = self.input_records.get(str(iid))
                if not row or not row.get('pcm') or row['transcript'].overlap:
                    raise ValueError('所选声音已过期、没有音频或包含重叠声音')
                selected.append((str(iid), row))
            saved = []
            for iid, row in selected:
                before = row.get('personal_label_before')
                if before is None:
                    prior = self.annotations.get(iid) or next((u.speaker for u in self.scene if u.input_id == iid),
                        self.source_speakers.get(iid, SpeakerEvidence(row['transcript'].track_id)))
                    unknown = self.unknown_inputs.read(iid)
                    prior_sample=self.personal_speakers.store.sample(self.personal_speakers.store.sample_id(self.session_id,iid))
                    before = {'speaker': prior, 'annotation': self.annotations.get(iid),
                              'binding': unknown.get('manual_object_id') if unknown else None, 'sample':prior_sample}
                future = self.personal_speakers.submit_capture(row['pcm'], object_id, self.session_id,
                    iid, self.local_speakers, source='manual')
                if future is None:
                    raise ValueError('个人声音采集队列已满，请稍后再试')
                saved.append(await asyncio.wrap_future(future))
                row['personal_label_before'] = before
                if negative_only:
                    if before['annotation'] is None:
                        self.annotations.pop(iid, None)
                    else:
                        self.annotations[iid] = before['annotation']
                    self.unknown_inputs.bind((iid,), before['binding'])
                    self.scene = deque((replace(u, speaker=before['speaker']) if u.input_id == iid else u
                        for u in self.scene), maxlen=24)
                else:
                    self.annotations[iid] = SpeakerEvidence(row['transcript'].track_id, object_id,
                        profile.label, 'recognized', 'manual_annotation')
                    self.unknown_inputs.bind((iid,), object_id)
            self.scene = deque((replace(u, speaker=self.annotations.get(u.input_id, u.speaker)) for u in self.scene), maxlen=24)
            if not negative_only:
                self.jev_scene_store.correct(self._scene_correction(input_ids, self.assign_code(object_id, profile.label)), codes=self.code_owner, labels=self.code_labels)
            if not negative_only:
                self.link_selected_inputs(input_ids,object_id)
            self.record('personal_voice_manual_label', {'input_ids': input_ids, 'object_id': object_id,
                                                       'sample_ids': saved})
            await self.emit('personal_labelled', input_ids=input_ids, object_id=object_id,
                            label='其他（电视／电子设备，仅反例）' if negative_only else profile.label,
                            negative_only=negative_only, samples=len(saved))
        except Exception as exc:
            await self.emit('personal_label_error', text=str(exc),
                            input_ids=input_ids if isinstance(input_ids, list) else [], object_id=object_id)

    async def unlabel_personal_inputs(self, input_ids):
        async with self.personal_label_lock:
            try:
                if self.personal_speakers is None:
                    raise ValueError('个人声音学习尚未启用')
                if not isinstance(input_ids, list) or not 1 <= len(input_ids) <= 32:
                    raise ValueError('请选择 1–32 条声音')
                selected = [(str(iid), self.input_records.get(str(iid))) for iid in dict.fromkeys(input_ids)]
                if any(not row or not ('personal_label_before' in row or 'personal_auto_saved' in row)
                       for _, row in selected):
                    raise ValueError('这条声音没有可撤销的训练收录，或已过期')
                restored = []
                manual = []
                for iid, row in selected:
                    await asyncio.wrap_future(self.personal_speakers.collector.submit(
                        self.personal_speakers.store.withdraw, self.session_id, iid))
                    before = row.pop('personal_label_before', None)
                    row.pop('personal_auto_saved', None)
                    if before is not None:
                        manual.append(iid)
                        if self.identities.acquaintance is not None:
                            self.identities.acquaintance.selected_name_witness(self.subject_id, self.session_id, iid)
                        if before['annotation'] is None:
                            self.annotations.pop(iid, None)
                        else:
                            self.annotations[iid] = before['annotation']
                        self.unknown_inputs.bind((iid,), before['binding'])
                        self.scene = deque((replace(u, speaker=before['speaker']) if u.input_id == iid else u
                                            for u in self.scene), maxlen=24)
                        speaker = before['speaker']
                    else:
                        speaker = self.annotations.get(iid) or next((u.speaker for u in self.scene if u.input_id == iid),
                            self.source_speakers.get(iid, SpeakerEvidence(row['transcript'].track_id)))
                    restored.append({'input_id': iid, 'speaker': asdict(speaker), 'identity_unchanged': before is None,
                        'identity_display':self.identity_display(iid,speaker)})
                if manual:
                    self.jev_scene_store.correct(self._scene_correction(manual, undo=True),
                        codes=self.code_owner, labels=self.code_labels)
                from jshi.recognition.acquaintance import acquaintance_store
                for link in acquaintance_store(self.process).links(self.subject_id):
                    if set(link['inputs']).issubset(input_ids):
                        self.revoke_person_link(link['id'])
                self.record('personal_voice_manual_undo', {'input_ids': input_ids})
                await self.emit('personal_unlabelled', input_ids=input_ids, restored=restored)
            except Exception as exc:
                await self.emit('personal_label_error', text=str(exc), action='undo',
                                input_ids=input_ids if isinstance(input_ids, list) else [])

    async def _run_personal_prediction(self, transcript, record):
        """Score every compatible model independently of voiceprint candidates."""
        try:
            async with self.personal_prediction_lock:
                if self.input_records.get(transcript.input_id) is not record:
                    return
                if self.parallel_identity is not None:
                    future = await asyncio.to_thread(self.parallel_identity.predict,
                        record['pcm'], transcript.start_ms, transcript.end_ms,
                        track=(transcript.speaker_cluster_id or transcript.track_id)
                            if not transcript.overlap and not transcript.identity_uncertain
                            and transcript.audio_kind != 'separated' else '')
                else:
                    future = self.personal_speakers.submit_predict(record['pcm'], self.local_speakers)
                if future is None:
                    previous = getattr(self.personal_speakers, 'predict_future', None)
                    if previous is not None and not previous.done():
                        try:
                            await asyncio.shield(asyncio.wrap_future(previous))
                        except Exception:
                            pass
                        future = self.personal_speakers.submit_predict(record['pcm'], self.local_speakers)
                if future is None:
                    record['personal_classifier'] = {'status':'busy'}
                else:
                    result = dict(await asyncio.shield(asyncio.wrap_future(future)))
                    if getattr(future, 'identity_audio_bounds', (transcript.start_ms, transcript.end_ms)) != (transcript.start_ms, transcript.end_ms):
                        result['identity_basis'] = '同一段连续清晰声音，沿用先前人物证据；不是对新增尾部重新比对'
                    features = result.pop('debug_features', None)
                    if transcript.overlap and transcript.audio_kind != 'separated':
                        result.update(matched='', overlap=True)
                    if self.input_records.get(transcript.input_id) is not record:
                        return
                    record['personal_classifier'] = result
                    await self._archive_update(transcript.input_id, classifier=result,
                        classifier_result=self.personal_prediction_view(record), features=features)
                    try:
                        self.record('personal_voice_prediction', {'input_id':transcript.input_id, **result})
                    except Exception:
                        logging.getLogger(__name__).exception('Personal prediction diagnostics could not be saved')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record['personal_classifier'] = {'status':'error', 'detail':str(exc)}
            logging.getLogger(__name__).exception('Personal speaker scoring failed')
        if self.input_records.get(transcript.input_id) is record:
            try:
                speaker = self.annotations.get(transcript.input_id) or next(
                    (u.speaker for u in reversed(self.scene) if u.input_id == transcript.input_id),
                    self.source_speakers.get(transcript.input_id))
                view = self.identity_display(transcript.input_id, speaker) if speaker is not None else None
                await self._archive_update(transcript.input_id,
                    classifier_result=self.personal_prediction_view(record), **({'identity_display':view} if view else {}))
                await self.emit('personal_prediction', input_id=transcript.input_id,
                    personal_prediction=self.personal_prediction_view(record),
                    identity_display=view,
                    identity_comparison=self.identity_comparison(transcript.input_id))
            except Exception:
                logging.getLogger(__name__).exception('Personal speaker result could not be published')

    @input_stage('personal_identity')
    async def personal_identity(self, transcript, evidence, *, wait=True):
        record = self.input_records.get(transcript.input_id, {})
        if self.personal_speakers is None:
            record['personal_classifier'] = {'status':'not_configured'}
            return self.annotations.get(transcript.input_id, evidence)
        if not record.get('pcm'):
            record['personal_classifier'] = {'status':'no_audio'}
            return self.annotations.get(transcript.input_id, evidence)
        job = self.personal_prediction_jobs.get(transcript.input_id)
        if job is None:
            record['personal_classifier'] = {'status':'queued' if self.personal_prediction_lock.locked() else 'pending'}
            job = asyncio.create_task(self._run_personal_prediction(transcript, record))
            self.personal_prediction_jobs[transcript.input_id] = job
        if wait:
            try:
                await asyncio.wait_for(asyncio.shield(job), self.candidate_timeout_s)
            except asyncio.TimeoutError:
                # The job continues and publishes its real result to this input.
                pass
        manual = self.annotations.get(transcript.input_id)
        if manual is not None and manual.method == 'manual_annotation':
            return manual
        if evidence.status in {'recognized', 'introduced'}:
            return evidence
        result = record.get('personal_classifier', {})
        if result.get('matched'):
            row = next(r for r in result['ranking'] if r['object_id'] == result['matched'])
            return SpeakerEvidence(transcript.track_id, row['object_id'], row['label'],
                                   'recognized', 'personal_classifier', row['score'])
        return evidence

    @staticmethod
    def personal_prediction_view(record):
        """Publish this utterance's actual outputs, without internal version metadata."""
        import math
        result = record.get('personal_classifier', {})
        ranking = []
        for row in result.get('ranking', ()):
            score = row.get('score')
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
                continue
            ranking.append({key: row[key] for key in ('object_id', 'label', 'score', 'threshold', 'verified', 'stale_labels', 'repeated_short_audio') if key in row})
        view = {'status': result.get('status', 'not_called'), 'matched': result.get('matched', ''),
                'ranking': ranking, 'overlap': result.get('overlap', False)}
        if result.get('short_audio_hint'):
            view['short_audio_hint'] = result['short_audio_hint']
        if result.get('status') == 'error':
            view['detail'] = str(result.get('detail', ''))[:180]
        return view

    def current_speaker(self):
        return next((u.speaker for u in reversed(self.scene)
                     if u.speaker.object_id and u.speaker.method != 'unassigned_audio'), None)

    async def typed(self, text, object_id='', *, receipt=None) -> None:
        """Text from the voice page speaks as the current person, and can correct a name."""
        if self.closed:
            return
        generation = self.input_generation
        typed_started, typed_wall = monotonic(), time()*1000
        receipt = receipt or {}
        self.feedback.changed()
        self.preparation.cancel()
        text = str(text or '').strip()
        original_text = text
        from jshi.simplified import simplify_text
        simplified = simplify_text(text)
        if simplified != text:
            self.record('original_text_evidence', {'source': 'typed', 'text': text})
            text = simplified
        if not text or len(text) > 2000 or any(ord(c) < 32 and c not in '\n\t' for c in text):
            await self.emit('typed_error' if object_id else 'notice', text='请输入 1–2000 个字。')
            return
        if object_id:
            self.last_input_at = monotonic()
            profile = self.process.profiles.get(object_id)
            if profile is None or profile.status == 'rejected' or profile.source == 'voice_scene':
                await self.emit('typed_error', text='所选人物不存在，请刷新人物列表。')
                return
            at = receipt.get('received_at_ms', typed_wall)
            iid = uuid4().hex
            _note_review_input(self.process)
            self.record('response_input', {'input_id': iid, 'channel': 'typed', 'received_at_ms': at})
            self._yield_autonomous_review('typed_input')
            self.slow_work.begin_review((iid,))
            self._schedule_waiter_reviews(retry=True)
            start = max((u.end_ms for u in self.scene), default=0)
            if self.sample_source is not None:
                with self.sample_source.lock:
                    start = max(start, (self.sample_source.offset+len(self.sample_source.data))//32)
            evidence = SpeakerEvidence('typed:'+object_id, object_id, profile.label, 'recognized', 'user_selected', 1.0)
            from jshi.voice.jev import explicit_name
            from jshi.voice.identity import typed_name_answer
            name = explicit_name(text) or (typed_name_answer(self.process, self.subject_id, evidence, text)
                                           if profile.source == 'voice_anonymous' else '')
            if name:
                evidence, _ = await asyncio.to_thread(self.identities.introduce, evidence.track_id, name, speaker=evidence,
                    input_id=iid, original_text=original_text, basis='text_self_report')
                profile = self.process.profiles.get(object_id)

            code = self.assign_code(object_id, profile.label)
            utterance = SceneUtterance(text, evidence, start, start, input_id=iid, received_at_ms=at,
                                       identity_note='文字输入；人物由用户选择，不是声纹确认')
            self.scene.append(utterance)
            self.environment_scene.observe(utterance, code_of=self.assign_code)
            self.input_records[iid] = {'pcm': None, 'received_at_ms': at, 'at': monotonic()}
            self.record('typed_input_timing', {
                'input_id':iid, **receipt, 'typed_started_at_ms':typed_wall,
                'task_queue_ms':round((typed_started-receipt.get('received_mono',typed_started))*1000,1),
                'prepare_ms':round((monotonic()-typed_started)*1000,1),
                'input_ready_at_ms':time()*1000})
            self.stamp_pipeline(iid,
                previous_settled_at_ms=self.last_settled_at_ms,
                session_started_at_ms=self.session_started_at_ms,
                server_received_at_ms=at, result_ready_at_ms=time()*1000, text_sent_at_ms=time()*1000)
            while len(self.input_records) > 128:
                old = next(iter(self.input_records))
                self.sample_bytes -= len(self.input_records.pop(old).get('pcm') or b'')
            await self.emit('typed_input', text=text, original_text=original_text, label=evidence.label, input_id=iid,
                            pipeline=dict(self.input_records[iid].get('pipeline') or {}))
            if generation != self.input_generation:
                self._save_stopped_input(utterance)
                return
            if (self.slow_work.active() or self.unsettled_work_inputs or self.waiter_rechecks
                    or self.slow_work.waiter_reviews or getattr(self.jev, 'mode', '') == 'decision'
                    and self.decisions.config['mode'] == 'active' and self.decisions.config['collision']):
                self.input_idle.clear()
                self.judge_pending.append({'current':[utterance], 'track_id':evidence.track_id,
                    'expression_complete':True, 'collection_trigger':'typed', 'queued':0, 'queued_at':monotonic()})
                self.entry_scheduler.notify((utterance,))
                self.judge_ready.set()
                return
            envelope = envelope_sources.typed_envelope(self.session_id, text, evidence,
                                                       utterance=utterance, scene=self.scene)
            if self._response_in_progress() or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}:
                try:
                    input_epoch = self.epoch
                    decision, record, items = await self._judge((utterance,), evidence, False, envelope)
                    if input_epoch != self.epoch and record.get("applied_epoch") != self.epoch:
                        return
                    current = tuple(self._apply_attribution((utterance,), items))
                    proceed, _ = await self._settle_judgment(current, decision, record, items, origin='typed')
                    if not proceed:
                        return
                    envelope = replace(envelope, current_utterances=current, deferred_interrupt=False, jev_calls=(record,))
                finally:
                    await self.flush_slow_work()
            if generation == self.input_generation:
                self.enqueue_turn(envelope)
            return
        speaker = self.current_speaker()
        if speaker is None:
            await self.emit('notice', text='还没有当前说话人。请先说一句话，或到登记页修改姓名。')
            return
        from jshi.voice.identity import INTERNAL_PREFIX, name_correction
        profile = self.process.profiles.get(speaker.object_id)
        current = profile.label if profile else speaker.label
        anonymous = bool(profile and profile.source == 'voice_anonymous' and current.startswith(INTERNAL_PREFIX))
        corrected = name_correction(text, current, anonymous=anonymous)
        if corrected:
            self.pending_rename = (speaker.object_id, current, corrected)
            await self.emit('rename_prompt', object_id=speaker.object_id, previous=current, name=corrected,
                text=f'要把「{current}」改成「{corrected}」吗？人物编号、声纹和已有对话保持关联。')
            return
        cluster = next((c for c, e in self.identities.clusters.items() if e.object_id == speaker.object_id), '')
        start = 10**12
        await self.accept(Transcript(text, speaker.track_id, start, start + 1, True,
            speaker_cluster_id=cluster, identity_tentative=speaker.method == 'voice_continuity', identity_note='文字输入，没有对应音频'),
            typed_input=True)

    async def apply_rename(self, object_id, name, accept: bool) -> None:
        pending = self.pending_rename
        self.pending_rename = None
        if not accept:
            await self.emit('notice', text='已取消改名。')
            return
        if not pending or pending[0] != object_id or pending[2] != name:
            await self.emit('notice', text='这次改名已经过期，请再发一次。')
            return
        try:
            evidence = await asyncio.to_thread(self.identities.rename, object_id, name, pending[1], basis='typed_correction')
        except (ValueError, KeyError) as exc:
            await self.emit('notice', text=str(exc))
            return
        if self.local_speakers is not None:
            await asyncio.to_thread(self.local_speakers.confirm, object_id)
        self.scene = deque((replace(u, speaker=self.identities.associated(u.speaker)) for u in self.scene), maxlen=24)
        detail = f'已按文字把「{pending[1]}」改为「{evidence.label}」。人物编号、声纹和对话记录仍属于此人。'
        if pending[1].startswith('未命名访客'):
            detail += f'「{pending[1]}」保留为内部名。'
        await self.emit('identity', **asdict(evidence), detail=detail)
        await self.emit('speaker', **asdict(evidence))
        await self.emit('renamed', object_id=object_id, previous=pending[1], label=evidence.label)

    def _remember_reply_origin(self, key, prompt_id, versions):
        # Delivery can race a later ASR correction. Keep the versions that
        # produced the decision outside the material for subsequent models.
        origin = {'source_versions': dict(versions)}
        if prompt_id:
            origin['prompt_activity_id'] = prompt_id
        self._reply_origins[key] = origin
        if len(self._reply_origins) > 64:
            self._reply_origins.pop(next(iter(self._reply_origins)))

    def record(self, event_type: str, payload: dict) -> None:
        from jshi.voice.diagnostics import DIAGNOSTIC_EVENTS, diagnostic_log
        if event_type == 'response_input':
            payload = dict(payload, resources=resource_snapshot())
        path = getattr(self.process.repository, 'path', None)
        if event_type in DIAGNOSTIC_EVENTS and path is not None:
            diagnostic_log(path.parent/'voice_diagnostics.jsonl').write({
                'at_ms': round(time()*1000), 'event_type': event_type, 'subject_id': self.subject_id,
                'session_id': self.session_id, **payload})
            return
        self.process.repository.add_history(HistoryRecord(
            subject_id=self.subject_id, kind=HistoryKind.FACT, event_type=event_type,
            content={"session_id": self.session_id, **payload}, source_ids=()))

    async def pause(self) -> None:
        self.pending_voice = True
        if self.delivery.pause():
            await self.emit("pause", reply_id=self.delivery.snapshot()["reply_id"])

    async def noise(self) -> None:
        if self.entry_scheduler.schedule.blocks_start():
            return
        self.pending_voice = False
        if self.delivery.resume(automatic=True):
            self.redirected_pause = None
            await self.emit("resume", reply_id=self.delivery.snapshot()["reply_id"])

    async def phone_speech(self, active):
        """Let sustained near speech take the floor without cancelling any work."""
        current = self.delivery.current
        previous = self._phone_pause_task
        if not current or self.closed:
            return
        if current.state == 'playing' and active:
            if not self.delivery.pause():
                return
            self.record('voice_delivery', self.delivery.snapshot())
            paused = True
        elif (current.state == 'paused' and not current.reviewed_pause and previous
              and not previous.done() and self._phone_pause_id == current.reply_id):
            paused = False
        else:
            return
        if previous:
            previous.cancel()

        async def release():
            # The end packet normally replaces the disconnect watchdog with
            # a short grace period for a final ASR packet and its decision.
            await asyncio.sleep(15 if active else self.entry_scheduler.schedule.asr_wait_s)
            # Silence releases a temporary hold only after every accepted
            # utterance has had its turn. The judge has its own deadline and
            # releases input_idle in finally, even when a decision fails.
            while not self.input_idle.is_set():
                await self.input_idle.wait()
            if (not self.closed and self.delivery.current is current and not self.pending_voice
                    and not self.entry_scheduler.schedule.blocks_start()
                    and self.delivery.resume(automatic=True)):
                self.record('voice_delivery', self.delivery.snapshot())
                await self.emit('resume', reply_id=current.reply_id)

        self._phone_pause_id = current.reply_id
        task = self._phone_pause_task = asyncio.create_task(release())
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        if paused:
            await self.emit('pause', reply_id=current.reply_id)

    def _save_stopped_input(self, row):
        try:
            label = self.display_speaker(row.speaker) if isinstance(row, SceneUtterance) else '声音归属待定'
            self.dialogue.input(self.subject_id, row.input_id, row.text, label, time()*1000, session=self.session_id)
        except Exception:
            logging.getLogger(__name__).exception('Stopped input could not be saved')

    def _discard_pending_input(self):
        # Drain synchronously before yielding to browser delivery or disk I/O.
        # New speech received while stop() awaits delivery belongs to the next turn.
        self.jev_pending_inputs.clear()
        deferred = self.entry_scheduler.deferred_group
        self.entry_scheduler.deferred_group = None
        stopped = list(deferred['current']) if deferred else []
        while not self.queue.empty():
            stopped.append(self.queue.get_nowait())
            self.queue.task_done()
        if self.input_carry is not None:
            stopped.append(self.input_carry)
            self.input_carry = None
            self.queue.task_done()
        while self.judge_pending:
            group = self.judge_pending.popleft()
            stopped.extend(group['current'])
            for _ in range(group['queued']):
                self.queue.task_done()
        self._refresh_input_idle()
        while not self.turn_queue.empty():
            discarded, _ = self.turn_queue.get_nowait()
            try:
                self._finish_wakeup(discarded.input_id, False)
            finally:
                self.turn_queue.task_done()
        return stopped

    async def stop(self, reason="explicit stop", *, redirect_activity=None) -> None:
        if self._phone_pause_task:
            self._phone_pause_task.cancel()
            self._phone_pause_task = None
        from jshi.subject.cognition_runtime import runtime_for
        runtime_for(self.process, self.subject_id).interrupt()
        self._retire_answers('替换' if reason == 'semantic_redirect' else '取消', reason=reason)
        if reason in {'explicit stop', 'connection closed', 'semantic_stop'}:
            self.face_question = None
            self.last_face_name_question = None
            self.unplayed_face_questions.clear()
            self.face_answer_samples.clear()
        effect = self.entry_scheduler.schedule.user_stop() if hasattr(self, 'entry_scheduler') else None
        if reason not in {'semantic_redirect', 'semantic_keep'} and hasattr(self, 'preparation'):
            self.preparation.cancel()
        if hasattr(self, "combined_recall"):
            self.combined_recall.on_stop(self.epoch, redirect_activity if reason == 'semantic_redirect' else None)
        self.epoch += 1
        stopping = self.delivery.current
        rid = self.delivery.stop(reason)
        if rid and stopping is not None:
            self._notify_fast_playback(stopping, final=True)
        self.redirected_pause = None
        self.pending_voice = False
        if self.tts_task and not self.tts_task.done():
            self.tts_task.cancel()
        self.pending_plans.clear()
        open_work = {w.ref: w.card() for w in self.slow_work.current.values() if not w.closed}
        if open_work or self.unsettled_work_inputs or self.slow_work.waiter_reviews or self.waiter_rechecks:
            self.record('slow_work_session_stop', {'reason': reason, 'open_work': open_work,
                        'inputs_awaiting_decision': list(self.unsettled_work_inputs),
                        'waiter_reviews': list(self.slow_work.waiter_reviews),
                        'waiter_rechecks': list(self.waiter_rechecks)})
        for work in self.slow_work.by_key.values():
            work.closed = True
            work.pending.clear()
        self.slow_candidates.clear()
        self.queued_work.clear()
        for claim in (*self.unbound_expressions, *(item[0] for item in self.covering_expressions.values())):
            self.slow_work.coverage_receipt(claim)
        self.unbound_expressions.clear()
        if reason in {'explicit stop', 'connection closed'}:
            self.unsettled_work_inputs.clear()
            self.slow_work.waiter_reviews.clear()
            self.waiter_rechecks.clear()
        self.covering_expressions.clear()
        self.waiting_expressions.clear()
        self.slow_flush_held.clear()
        self._resume_waiting_revisions()
        stopped = []
        if reason in {'explicit stop', 'connection closed'}:
            self.input_generation += 1
            self.last_input_stop = monotonic()
            stopped = self._discard_pending_input()
        await self.emit("stop", reply_id=rid, permit_seq=effect.seq if effect else 0, reason_id=effect.reason if effect else reason)
        for row in stopped:
            self._save_stopped_input(row)
        if effect:
            await self._persist_schedule(effect)
        if reason not in {'explicit stop', 'connection closed', 'semantic_stop'}:
            # Replacing an old reply must not cancel the new reply's permit.
            self.entry_scheduler.schedule.open_matter()
        try:
            self.dialogue.stop(self.session_id)
        except OSError:
            logging.getLogger(__name__).exception('Playback stopped but shared dialogue could not be saved')
        self.record("voice_delivery", self.delivery.snapshot())

        snapshot = self.delivery.snapshot()
        from jshi.voice.dialogue import delivery_brief
        if rid and snapshot.get('state') == 'stopped':
            oid = snapshot.get('object_id')
            profile = self.process.profiles.get(oid) if oid else None
            target = profile.label if profile else self.assign_code(oid, '') if oid else ''
            self.jev_scene_store.append(f"stopped:{rid}", {"p": "匠石", "at": time()*1000,
                "basis": "播放中断", "text": "播放已中断；曾开始的句子未确认完整播出，未播放内容不算已说。"})
            self.process.note_scene_delivery(self.subject_id, f"stopped:{rid}",
                delivery_brief(
                    self.dialogue.clean(snapshot, subject=self.subject_id), target=target))

    async def accept(self, transcript, *, asr_received_mono=None, asr_received_at_ms=None, online_identity_ms=0, typed_input=False) -> None:
        if self.closed:
            return
        generation = self.input_generation
        # Capture before any emit, queue backpressure or archive I/O.
        accepted_mono, accepted_wall = monotonic(), time() * 1000
        receipt = (self.sample_source.receipt_timing(transcript.start_ms, transcript.end_ms)
                   if transcript.final and self.sample_source and hasattr(self.sample_source, 'receipt_timing') else {})
        clock_drift = (self.sample_source.clock_drift_ms(now=accepted_mono)
                       if self.sample_source and hasattr(self.sample_source, 'clock_drift_ms') else None)
        if (self.last_input_stop is not None and asr_received_mono is not None
                and asr_received_mono < self.last_input_stop
                and not (transcript.replaces or transcript.replaces_input_ids)):
            # The cloud reader may already have received the old batch before
            # local speaker alignment or acoustic analysis yielded to stop().
            if transcript.final:
                self._save_stopped_input(replace(transcript, input_id=transcript.input_id or uuid4().hex))
            return
        self.feedback.changed()
        from jshi.simplified import simplify_text
        simplified = simplify_text(transcript.text)
        if simplified != transcript.text:
            self.record('original_text_evidence', {'source': 'asr', 'input_id': transcript.input_id,
                        'start_ms': transcript.start_ms, 'end_ms': transcript.end_ms, 'text': transcript.text})
            transcript = replace(transcript, text=simplified)
        if transcript.replaces or transcript.replaces_input_ids:
            await self._revise_transcript(transcript)
            return
        from jshi.voice.transcripts import equivalent_regrouping
        repeated = equivalent_regrouping(transcript, self.input_records)
        if repeated:
            self.record('voice_asr_regrouping_ignored', {'covered_input_ids': list(repeated),
                'transcript': asdict(transcript), 'reason': '同一连续音频的相同字词重新分段，不新增发言或改变人物归属'})
            return
        if not any(ch.isalnum() for ch in transcript.text):
            await self.emit('transcript', **asdict(transcript))
            return  # No text: do not start or extend the conversational timer.
        speech_key = self.speech_group_key(transcript)
        received = asr_received_mono if asr_received_mono is not None else accepted_mono
        received_wall = asr_received_at_ms if asr_received_at_ms is not None else accepted_wall
        previous = self.speech_input_at.get(speech_key, self.last_input_at)
        gap_before = max(0, received - previous) if previous else 0
        self.last_input_at = received
        self._autonomous_asr_until = monotonic() + AUTONOMOUS_ASR_GRACE_S
        if self.continuation_check:
            self.continuation_check.cancel()
            self.continuation_check = None
        _note_review_input(self.process)
        self.speech_input_at.pop(speech_key, None)
        self.speech_input_at[speech_key] = self.last_input_at
        while len(self.speech_input_at) > 128:
            self.speech_input_at.pop(next(iter(self.speech_input_at)))
        if transcript.final:
            iid = transcript.input_id or uuid4().hex
            if iid not in self.input_records:
                # Retire the silent initiative before this input captures pending
                # work. An ASR revision or regrouping must never do this twice.
                self._yield_autonomous_review('typed_input' if typed_input else 'asr_final')
                self.record('response_input', {'input_id': iid,
                    'channel': 'typed' if typed_input else 'voice', 'received_at_ms': received_wall,
                    **({} if typed_input else {'start_ms': transcript.start_ms, 'end_ms': transcript.end_ms})})
                self.slow_work.begin_review((iid,))
                self._schedule_waiter_reviews(retry=True)
                transcript = replace(transcript, input_id=iid)
        await self.emit("transcript", **asdict(transcript))
        if not transcript.final:
            if not transcript.track_id.startswith("pending-"):
                evidence = self.resolve_speaker(transcript)
                await self.emit("speaker", **asdict(evidence), jev_status="pending")
            return
        # Bound queue growth without discarding an already accepted input.
        # Waiting here only needs a free display slot; do not drop finished speech.
        noticed_backpressure = False
        while self.queue.full() and generation == self.input_generation:
            if not noticed_backpressure:
                noticed_backpressure = True
                await self.emit("notice", text="待处理的发言较多，正在赶上，请稍候。")
            await asyncio.sleep(0.05)
        iid = transcript.input_id or uuid4().hex
        if generation != self.input_generation:
            self._save_stopped_input(transcript)
            return
        if iid in self.input_records:
            await self._revise_transcript(replace(transcript, replaces_input_ids=(iid,)))
            return
        transcript = replace(transcript, input_id=iid)
        report_safely(self.record, 'voice_input_stage', {'stage': 'input_accepted',
            'input_ids': [iid], 'source_start_ms': transcript.start_ms,
            'source_end_ms': transcript.end_ms, 'result_ready_at_ms': accepted_wall,
            'asr_received_at_ms': received_wall})
        pcm = await read_segment(self.sample_source, transcript.start_ms, transcript.end_ms) if self.sample_source else None
        if generation != self.input_generation:
            self._save_stopped_input(transcript)
            return
        if pcm and len(pcm) > 30 * 32000:
            pcm = None
        lag = None
        if self.sample_source:
            lag = max(0, (self.sample_source.offset + len(self.sample_source.data)) / 32 - transcript.end_ms)
        self.input_records[iid] = {'transcript': transcript, 'pcm': pcm, 'at': received,
            'input_generation': generation,
            'online_identity_ms':online_identity_ms,
            'gap_before':gap_before, 'asr_lag_ms': lag,
            'received_at_ms':received_wall}
        timing = self.asr_timings.pop((transcript.start_ms, transcript.end_ms, transcript.track_id), {})
        timing.update({k: v for k, v in receipt.items() if v is not None})
        timing['_result_ready_mono'] = accepted_mono
        timing.setdefault('_asr_return_mono', received)
        self.input_records[iid]['asr_timing'] = timing
        self.stamp_pipeline(iid,
            timing_version=2,
            previous_settled_at_ms=self.last_settled_at_ms,
            session_started_at_ms=self.session_started_at_ms,
            asr_returned_at_ms=self.input_records[iid]['received_at_ms'],
            result_ready_at_ms=accepted_wall,
            audio_start_received_at_ms=receipt.get('audio_start_received_at_ms'),
            audio_end_received_at_ms=receipt.get('audio_end_received_at_ms'),
            speech_audio_duration_ms=transcript.end_ms-transcript.start_ms,
            audio_clock_drift_ms=clock_drift)
        # Disk logging must not yield before enqueue, or the next sentence starts a new batch.
        self.schedule_voice_latency(iid, 'asr_returned')
        self.sample_bytes += len(pcm or b'')
        while len(self.input_records) > 128 or self.sample_bytes > 16 * 1024 * 1024:
            old = next(iter(self.input_records))
            self.sample_bytes -= len(self.input_records.pop(old)['pcm'] or b'')
            job = self.personal_prediction_jobs.pop(old, None)
            if job is not None and not job.done():
                job.cancel()
            self.annotations.pop(old, None)
            self.source_speakers.pop(old, None)
            self.candidate_cache.pop(old, None)
        self.input_idle.clear()
        if self.sample_source and getattr(self.sample_source,'archive',None):
            try:
                with stage(self.record, 'input_audio_archive', input_ids=[iid]):
                    await asyncio.to_thread(self.sample_source.archive.save_input,iid,
                        self.sample_source.capture_id,asdict(transcript),pcm=pcm,
                        received_at_ms=self.input_records[iid]['received_at_ms'])
                self.input_records[iid]['audio_saved'] = not self.sample_source.archive_error
                self._background(self._archive_update(iid, pipeline=dict(self.input_records[iid].get('pipeline') or {})))
            except Exception:
                logging.getLogger(__name__).exception('Recent input audio indexing failed')
                await self.emit('notice',text='本句录音保存失败；当前对话继续。')
        with stage(self.record, 'input_queue_put', input_ids=[iid]):
            # Archive I/O can yield to stop() or another producer.
            while self.queue.full() and generation == self.input_generation:
                await asyncio.sleep(.05)
            if generation != self.input_generation:
                self._save_stopped_input(transcript)
                return
            self.input_idle.clear()
            self.queue.put_nowait(transcript)

    @input_stage('input_batch_delivery')
    async def accept_batch(self, transcripts, **arrival):
        """Record one already-returned ASR batch before the worker drains it."""
        from jshi.voice.utterance_organizer import coalesce_rows
        generation = getattr(self, 'input_generation', 0)
        states = arrival.pop('turn_states', {})
        transcripts = coalesce_rows(tuple(transcripts))
        updates = self.utterance_organizer.observe(transcripts, incremental=True)
        for row in transcripts:
            uid = self.utterance_organizer.sources.get((row.start_ms,row.end_ms))
            record = self.utterance_organizer.records.get(uid)
            state = states.get((row.start_ms,row.end_ms))
            if record and state in {'complete','incomplete'}:
                record.state = 'complete' if state == 'complete' else 'paused'
        for update in updates:
            update['state'] = self.utterance_organizer.records[update['utterance_id']].state
        size = self.queue.maxsize or max(1,len(transcripts))
        for offset in range(0,len(transcripts),size):
            chunk = transcripts[offset:offset+size]
            # Deferred turns may release more rows than a single ASR window.
            # Apply backpressure before taking the drain lock; never drop rows
            # or deadlock the worker by waiting for space while holding it.
            # Wait only until the display worker frees slots. queue.join() also waits
            # for entry judgment, which blocked continuous speech for tens of seconds.
            while (self.queue.maxsize and self.queue.qsize()+len(chunk) > self.queue.maxsize
                   and generation == self.input_generation):
                await asyncio.sleep(0.05)
            async with self.accepting_batch:
                for transcript in chunk:
                    if generation != getattr(self, 'input_generation', 0):
                        if transcript.final and not transcript.replaces and not transcript.replaces_input_ids:
                            self._save_stopped_input(replace(transcript, input_id=transcript.input_id or uuid4().hex))
                        continue
                    await self.accept(transcript, **arrival)
        if updates:
            by_span = {(t.start_ms, t.end_ms): iid for iid, row in self.input_records.items()
                       if (t := row.get('transcript')) is not None and not row.get('superseded_by')}
            for update in updates:
                for part in update['parts']:
                    part['input_id'] = by_span.get((part['start_ms'], part['end_ms']), '')
            self.record('utterance_organization', {'updates': updates})
            await self.emit('utterance_updates', updates=updates)

    def note_asr_timings(self, transcripts, timings):
        for transcript, timing in zip(transcripts, timings):
            if transcript.final:
                self.asr_timings[(transcript.start_ms, transcript.end_ms, transcript.track_id)] = timing
        while len(self.asr_timings) > 128:
            self.asr_timings.pop(next(iter(self.asr_timings)))

    async def turn_analysis(self, previews, decisions, timings=()):
        from jshi.voice.latency import append_latency
        payload = {'stage':'turn_analysis','session_id':self.session_id,
            'at_ms':time()*1000,'decisions':decisions,
            'ranges':[[t.start_ms,t.end_ms] for t in previews],
            'preview_timings':[{'audio_to_preview_ms':round((monotonic()-t['_detected_mono'])*1000,1)
                if t.get('_detected_mono') is not None else None,
                'analysis_batch_ms':t.get('analysis_batch_ms'),
                'transcription_batch_ms':t.get('transcription_batch_ms')} for t in timings]}
        try:
            await asyncio.to_thread(append_latency, self.process.repository.path.parent/'voice_latency.jsonl', payload)
        except OSError:
            logging.getLogger(__name__).exception('Turn analysis log could not be saved')
        await self.emit('turn_analysis', text='\n'.join(t.text for t in previews), decisions=decisions)

    def _background(self, coro):
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    def _latency_row(self, iid, stage, **values):
        from jshi.voice.latency import public_timing
        row = self.input_records.get(iid)
        if row is None:
            return None
        timing = row.setdefault('asr_timing', {})
        timing.update(values)
        result = public_timing(timing)
        result.update(stage=stage, input_id=iid, session_id=self.session_id,
            subject_id=self.subject_id, at_ms=time()*1000)
        return result

    async def _write_voice_latency(self, result):
        from jshi.voice.latency import append_latency
        try:
            await asyncio.to_thread(append_latency, self.process.repository.path.parent/'voice_latency.jsonl', result)
        except OSError:
            logging.getLogger(__name__).exception('Voice latency log could not be saved')

    def schedule_voice_latency(self, iid, stage, **values):
        result = self._latency_row(iid, stage, **values)
        if result is not None:
            self._background(self._write_voice_latency(result))
        return result

    def trace_voice_stage(self, stage, **ids_and_clocks):
        # Write outside the event loop and keep transcript, audio and images out.
        self._background(self._write_voice_latency(dict(
            stage=stage, at_ms=time()*1000, session_id=self.session_id,
            subject_id=self.subject_id, **ids_and_clocks)))

    def _record_stage_latency(self, envelope, main_started, turn_key=None):
        from jshi.voice.latency import elapsed_ms
        for u in envelope.current_utterances:
            r = self.input_records.get(u.input_id)
            if r is None or r.get('stage_latency_recorded'):
                continue
            r['stage_latency_recorded'] = True
            first = r.get('jev_first_started_at')
            finished = r.get('jev_finished_at')
            self.schedule_voice_latency(u.input_id, 'main_started',
                envelope_id=envelope.input_id, turn_key=turn_key,
                audio_end_to_text_ms=elapsed_ms(r['at'], r.get('asr_timing', {}).get('_audio_end_received_mono')),
                text_to_jev_start_ms=elapsed_ms(first, r['at']),
                jev_span_ms=elapsed_ms(finished, first),
                jev_rounds=r.get('jev_rounds', 0),
                jev_to_main_ms=elapsed_ms(main_started, finished),
                text_to_main_ms=elapsed_ms(main_started, r['at']),
                speech_ms=(r['transcript'].end_ms-r['transcript'].start_ms) if r.get('transcript') else None)

    async def save_voice_latency(self, iid, stage, **values):
        result = self._latency_row(iid, stage, **values)
        if result is None:
            return
        await self._write_voice_latency(result)
        return result

    async def transcript_displayed(self, iid, render_ms=None):
        from jshi.voice.latency import elapsed_ms
        row = self.input_records.get(iid)
        if not row or 'text_sent_mono' not in row or row.get('display_acknowledged'):
            return
        row['display_acknowledged'] = True
        timing = row.get('asr_timing', {})
        result = await self.save_voice_latency(iid, 'browser_display_ack',
            text_send_to_display_ack_upper_ms=elapsed_ms(monotonic(), row['text_sent_mono']),
            detected_to_display_ack_upper_ms=elapsed_ms(monotonic(), timing.get('_detected_mono')),
            audio_end_received_to_display_ack_upper_ms=elapsed_ms(monotonic(), timing.get('_audio_end_received_mono')),
            browser_render_ms=round(render_ms, 1) if isinstance(render_ms, (int, float)) and not isinstance(render_ms, bool) and 0 <= render_ms <= 60000 else None)
        self.stamp_pipeline(iid, display_ack_at_ms=time()*1000)
        await self._archive_update(iid, voice_latency=result, pipeline=row.get('pipeline'))
        await self.emit('voice_latency', input_id=iid, timing=result, pipeline=dict(row.get('pipeline') or {}))

    @input_stage('input_archive_update')
    async def _archive_update(self,iid,**values):
        if self.sample_source and getattr(self.sample_source,'archive',None):
            try:
                if {'speaker', 'classifier', 'classifier_result', 'voiceprint_candidates', 'identity_display'} & values.keys():
                    from jshi.voice.identity_comparison import voice_confidence_marker
                    speaker = values.get('speaker')
                    if not isinstance(speaker, dict):
                        current = self.annotations.get(iid) or self.source_speakers.get(iid)
                        speaker = asdict(current) if current is not None else {}
                    values['voice_confidence'] = voice_confidence_marker(speaker,
                        self.candidate_cache.get(iid, []), self.input_records.get(iid, {}).get('personal_classifier', {}),
                        self.identity_comparison(iid))
                await asyncio.to_thread(self.sample_source.archive.update,iid,**values)
            except Exception:
                logging.getLogger(__name__).exception('Recent audio diagnostics update failed')

    async def _revise_transcript(self, transcript):
        rows = sorted(((iid, row) for iid, row in self.input_records.items()
            if row.get('transcript') is not None and
            row.get('audio_kind') != 'separated' and
            (iid in transcript.replaces_input_ids or
             (row['transcript'].start_ms, row['transcript'].end_ms) in transcript.replaces)),
            key=lambda item: item[1]['transcript'].start_ms)
        if not rows:
            return  # old audio outside the retained session window is not new input
        if all(isinstance(row.get('superseded_by'), list) for _, row in rows):
            # A mixed-stream correction cannot replace independent source texts.
            for iid, row in rows:
                row['transcript'] = replace(row['transcript'], text=transcript.text)
                await self._archive_update(iid, transcript=asdict(row['transcript']))
            self.record('voice_asr_source_parent_revision', {'input_ids':[iid for iid,_ in rows],
                'text':transcript.text})
            return
        ids = [iid for iid, _ in rows]
        old = [row['transcript'].text for _, row in rows]
        if (transcript.audio_kind == 'revision_context' or
                len({row['transcript'].speaker_cluster_id or row['transcript'].track_id for _, row in rows}) > 1):
            self._revise_scene_voice(ids, unaligned=True)
            self.environment_scene.revise_transcript(ids, transcript.text, unaligned=True)
            correction = '【跨声音转写修订】原多段声音收到整体修订：“' + transcript.text + '”；字词与各人物尚未重新对齐，不把修订全文归给某一人。'
            self.record('voice_asr_cross_speaker_revision', {'input_ids': ids, 'text': transcript.text,
                'start_ms': transcript.start_ms, 'end_ms': transcript.end_ms})
            self.process.note_scene_delivery(self.subject_id, 'asr-cross-revision:' + uuid4().hex, correction)
            self.jev_scene_store.append('asr-cross-revision:' + uuid4().hex,
                {'text': correction, 'at': time()*1000, 'basis': 'asr_revision'},
                codes=self.code_owner, labels=self.code_labels)
            await self.emit('transcript_revision_pending', input_ids=ids, text=transcript.text)
            return
        first_id, first = rows[0]
        generation = first.get('input_generation', self.input_generation)
        from jshi.voice.transcripts import equivalent_input_revision
        # The tail rows will never be judged on their own after this merge.
        # Reissue a single guard even for a punctuation-only regrouping. An
        # older ticket must not release speech on behalf of the combined text.
        regrouped = (len(ids) > 1 and generation == self.input_generation
                     and self.slow_work.withdraw_pending(self.slow_work.ticket(ids)))
        source = first['transcript']
        delivered = (len(ids) == 1 and transcript.start_ms < transcript.end_ms
                     and (source.start_ms, source.end_ms) == (transcript.start_ms, transcript.end_ms)
                     and next(self._completed_answers(first_id, first.get('revision_version', 0)), None) is not None)
        cosmetic = not regrouped and equivalent_input_revision(''.join(old), transcript.text, delivered=delivered)
        # Freeze ownership with the text change, before archive I/O can
        # let the initial worker submit this very version.
        needs_rejudge = not cosmetic and any(row.get('processing_started') for _, row in rows)
        if not cosmetic:
            first['revision_version'] = first.get('revision_version', 0) + 1
            previous = list(first.get('asr_previous', ()))
            old_text = ' / '.join(old)
            if old_text and old_text != transcript.text and old_text not in previous:
                previous.append(old_text)
            first['asr_previous'] = previous[-2:]
        try:
            preserve_sentence = json.loads(transcript.identity_note or '{}').get('preserve_utterance') is True
        except (ValueError, TypeError, AttributeError):
            preserve_sentence = False
        first['transcript'] = replace(first['transcript'], text=transcript.text,
            start_ms=transcript.start_ms, end_ms=transcript.end_ms, words=transcript.words,
            **({'identity_note':transcript.identity_note, 'identity_uncertain':True}
               if preserve_sentence else {}))
        if self.sample_source and hasattr(self.sample_source, 'receipt_timing'):
            receipt = self.sample_source.receipt_timing(transcript.start_ms, transcript.end_ms)
            first.setdefault('asr_timing', {}).update({k:v for k,v in receipt.items() if v is not None})
            self.stamp_pipeline(first_id, speech_audio_duration_ms=transcript.end_ms-transcript.start_ms,
                **{k:v for k,v in receipt.items() if k in {'audio_start_received_at_ms','audio_end_received_at_ms'} and v is not None})
        if not cosmetic and generation == self.input_generation:
            _note_review_input(self.process)
            self.slow_work.begin_review((first_id,), force=True)
        # Publish the merged text and retire its component rows before yielding to archive I/O.
        for _, row in rows[1:]:
            row['superseded_by'] = first_id
        if not cosmetic or len(ids) > 1 or preserve_sentence or first.get('scene_unaligned'):
            self._revise_scene_voice(ids, unaligned=preserve_sentence)
        await self._archive_update(first_id,transcript=asdict(first['transcript']))
        self.environment_scene.revise_transcript(ids, transcript.text)
        self.dialogue.revise_input(self.subject_id, ids, transcript.text)
        correction = '【语音识别修订】此前转写“' + ' / '.join(old) + '”应为“' + transcript.text + '”；同一段声音的文字修正，不是新发言，不据此改变人物归属。'
        self.record('voice_asr_revision', {'input_ids': ids, 'previous': old,
            'revision_version': first.get('revision_version', 0),
            'text': transcript.text, 'start_ms': transcript.start_ms, 'end_ms': transcript.end_ms})
        states = {self.answer_status.get(key) for key, owned in self.reply_input_ids.items()
                  if set(ids).intersection(owned) and key not in self.retired_turns}
        if states.intersection({'running', 'ready', 'playing'}):
            action = '保留' if cosmetic else '替换未播部分'
            reason = ('称呼或格式修正，沿用原回应' if cosmetic else
                      '按修订文字重新判断；已播部分保留为已发生事实，不能撤回')
        elif 'completed' in states:
            action, reason = '已播完', '旧回答已发生，不撤回、不自动重播；按修订内容判断是否需要补充纠正'
        else:
            action, reason = '尚无待播回答', '更新原输入，不当作再次发言'
        self._note_answer_handling(action, ids, transcript.text, reason)
        correction += f'旧回答：{action}；{reason}。'
        if not cosmetic:
            # A later correction can turn a suppressed repeat into a distinct request.
            first.pop('answer_reused_from', None)
            retired = set() if self.slow_work.material((first_id,)) else self._retire_answers('替换', ids, reason='asr_revision')
            stopping = self.delivery.current
            live = stopping.reply_id if stopping is not None else None
            if self.reply_epochs.get(live) in retired:
                if self.tts_task and not self.tts_task.done():
                    self.tts_task.cancel()
                if self.delivery.stop('asr_revision') and stopping is not None:
                    self._notify_fast_playback(stopping, final=True)
                await self.emit('stop', reply_id=live, reason_id='asr_revision')
        if needs_rejudge:
            self.process.note_scene_delivery(self.subject_id, 'asr-revision:'+uuid4().hex, correction)
            self.jev_scene_store.append('asr-revision:'+uuid4().hex,
                {'text': correction, 'at': time()*1000, 'basis': 'asr_revision'},
                codes=self.code_owner, labels=self.code_labels)
        await self.emit('transcript_revision', input_ids=ids, text=transcript.text, previous=old)
        changed = tuple(self._latest_utterances([u for u in self.scene if u.input_id == first_id]))
        if changed:
            self.scene = deque((changed[0] if u.input_id == first_id else u
                for u in self.scene if u.input_id not in ids[1:]), maxlen=self.scene.maxlen)
            if generation != self.input_generation:
                return
            # A streamed answer can finish before its entry job is released.
            if delivered and cosmetic:
                return
            replaced = self.entry_scheduler.replace_source(changed[0], ids[1:])
            if replaced and replaced.model_call is not None and not replaced.model_call.done():
                self.replaced_jev_calls.add(replaced.model_call)
                replaced.model_call.add_done_callback(self.replaced_jev_calls.discard)
            if replaced or needs_rejudge:
                self.input_idle.clear()
                if not replaced:
                    self.entry_scheduler.notify(changed)
                else:
                    self.trace_voice_stage('jev_source_replaced', input_ids=ids)
                self.judge_pending.append({'current':list(changed), 'track_id':changed[0].speaker.track_id,
                    'expression_complete':None, 'collection_trigger':'revision', 'queued':0, 'queued_at':monotonic()})
                for u in changed:
                    report_safely(self.record, 'voice_input_stage', {
                        'stage': 'jev_input_queued', 'input_ids': [u.input_id], 'reason': 'revision'})
                self.judge_ready.set()

    def _latest_utterances(self, current):
        result = []
        seen = set()
        for u in current:
            if u.input_id in seen:
                continue
            seen.add(u.input_id)
            row = self.input_records.get(u.input_id, {})
            if row.get('superseded_by') or row.get('answer_reused_from'):
                continue
            latest = row.get('transcript')
            result.append(replace(u, text=latest.text, start_ms=latest.start_ms, end_ms=latest.end_ms,
                recorded_start_at_ms=(u.recorded_start_at_ms+latest.start_ms-u.start_ms
                                      if u.recorded_start_at_ms is not None else None),
                recorded_end_at_ms=(u.recorded_end_at_ms+latest.end_ms-u.end_ms
                                    if u.recorded_end_at_ms is not None else None)) if latest is not None else u)
        return result

    def _note_answer_handling(self, action, input_ids, text, reason):
        sources = []
        for iid in input_ids:
            source = self.input_records.get(iid, {}).get('transcript')
            track = source.track_id if source is not None else ''
            if not track or track.startswith(('unidentified-', 'pending-', 'overlap-')):
                continue
            code = self.answer_sound_codes.setdefault(track, f'答源{len(self.answer_sound_codes)+1}')
            if code not in sources:
                sources.append(code)
        who = '、'.join(sources) or '来源未定'
        note = f'{who}原话“{text[:80]}”：{action}。{reason}。'
        self.answer_handling.append((monotonic(), note))
        self.record('voice_answer_handling', {'action': action, 'input_ids': list(input_ids),
                    'text': text, 'reason': reason})

    def _answer_handling_context(self):
        notes = [note for at, note in getattr(self, 'answer_handling', ()) if monotonic()-at <= 120]
        return ('【回应处理】按发生顺序，后项可更新前项；答源仅关联声音，不确认身份。已播以回执为准。\n'
                + '\n'.join(notes)) if notes else ''

    def _retire_answers(self, action, input_ids=None, *, reason):
        """Invalidate only matching unplayed work; an ASR edit is not a global stop."""
        retired = set()
        for key, ids in getattr(self, 'reply_input_ids', {}).items():
            if input_ids is not None and not set(input_ids).intersection(ids):
                continue
            if key in self.retired_turns or self.answer_status.get(key) in {'completed', 'silent', 'failed'}:
                continue
            self.retired_turns[key] = reason
            retired.add(key)
            if reason != 'asr_revision':
                text = ' / '.join(self.input_records[i]['transcript'].text for i in ids
                                if self.input_records.get(i, {}).get('transcript'))
                self._note_answer_handling(action, ids, text, '旧回应未播部分已作废')
        self.pending_plans = deque((p for p in self.pending_plans if p[3] not in retired), maxlen=32)
        for key in retired:
            question = self.unplayed_face_questions.pop(key, None)
            if question and question is self.face_question:
                self.face_question = None
        while len(self.retired_turns) > 64:
            self.retired_turns.pop(next(iter(self.retired_turns)))
        return retired

    def _retain_repeated_requests(self, current):
        """Exact repeats from the same sound retain a still-pending response, never a played one."""
        from jshi.voice.transcripts import same_request_wording
        kept = []
        for u in current:
            if self.slow_work.material((u.input_id,)) and hasattr(self.jev, 'decide_batch'):
                kept.append(u)
                continue
            found = None
            for key, ids in reversed(list(self.reply_input_ids.items())):
                if key in self.retired_turns or self.answer_status.get(key) not in {'running', 'ready', 'playing'}:
                    continue
                for iid in ids:
                    old = self.input_records.get(iid, {}).get('transcript')
                    # Acoustic continuity only; no deduplication across uncertain/overlapping voices.
                    latest = self.input_records.get(u.input_id, {}).get('transcript')
                    if old is None or iid == u.input_id or old.overlap or u.overlap or old.identity_uncertain or attribution_scope(old):
                        continue
                    if latest and (latest.overlap or latest.identity_uncertain or attribution_scope(latest)):
                        continue
                    same_track = (old.track_id == u.speaker.track_id and old.track_id
                                  and not old.track_id.startswith(('unidentified-', 'pending-', 'overlap-')))
                    group = self.speech_group_key(old)
                    same_group = (latest and group and group[0] in {'cluster', 'voiceprint'}
                                  and group == self.speech_group_key(latest))
                    if ((same_track or same_group)
                            and 0 <= u.start_ms - old.end_ms <= 30000
                            and same_request_wording(old.text, u.text)):
                        found = iid
                        break
                if found:
                    break
            if found:
                self.input_records[u.input_id]['answer_reused_from'] = found
                self._note_answer_handling('保留', (u.input_id, found), u.text, '同一声音重问，原回应仍在生成或待播，不另生成一份')
            else:
                kept.append(u)
        return kept

    async def request_emergency_interrupt(self, reason: str, *, expected_epoch=None) -> bool:
        """预留给明确紧急事件的入口；调用方负责判定，不做危险检测。"""
        if self.closed or (expected_epoch is not None and expected_epoch != self.epoch):
            return False
        self.record("voice_emergency_interrupt", {"reason": str(reason), "epoch": self.epoch})
        await self.stop("explicit stop")
        return True

    @staticmethod
    def speech_group_key(transcript):
        # Only supplied acoustic continuity is used; this does not assign a name.
        if not transcript.overlap and not transcript.identity_uncertain:
            if transcript.voiceprint_id:
                return ('voiceprint', transcript.voiceprint_id)
            if transcript.speaker_cluster_id:
                return ('cluster', transcript.speaker_cluster_id)
            if transcript.track_id and not transcript.track_id.startswith(('pending-', 'unidentified-', 'overlap-')):
                return ('track', transcript.track_id)
        # A provisional track only isolates its text-activity clock. It does
        # not establish same-person identity, a name, or trusted voice evidence.
        if not transcript.overlap and transcript.track_id and not transcript.track_id.startswith('overlap-'):
            return ('provisional', transcript.track_id)
        return None

    def assign_code(self, object_id: str, label: str) -> str:
        if not object_id:
            return ""
        code = next((item for item, oid in self.code_owner.items() if oid == object_id), "")
        if code:
            self.code_labels[object_id] = label or self.code_labels.get(object_id, "")
            return code
        code = f"P{len(self.code_owner) + 1}"
        self.code_owner[code] = object_id
        self.code_labels[object_id] = label or code
        return code

    def reply_target_name(self, object_id: str) -> str:
        """Name shown after 匠石 →. Never the internal object id."""
        profile = self.process.profiles.get(object_id) if object_id else None
        label = getattr(profile, 'label', '') or ''
        source = getattr(profile, 'source', '')
        if not object_id or source == 'voice_scene' or label == '语音现场':
            return '现场'
        remembered = self.code_labels.get(object_id, '') if hasattr(self, 'code_labels') else ''
        for candidate in (label, remembered):
            if candidate and candidate != object_id and not str(candidate).startswith('OBJ-'):
                return candidate
        return '对方'

    def display_speaker(self, speaker, hint: str = "") -> str:
        if speaker.method == "unassigned_audio" or speaker.label == "声音归属待定":
            return "待定声音" + (f"（{hint}）" if hint else "")
        code = self.assign_code(speaker.object_id, speaker.label)
        if speaker.method in {"context_attribution", "main_context_attribution"} or (speaker.method == "jev_attribution" and speaker.status != "recognized"):
            tag = "，上下文推测"
        elif speaker.method == "self_introduction" or speaker.status == "introduced":
            tag = "，自我介绍"
        else:
            tag = ""
        return f"{code}（{speaker.label}{tag}）"

    def render_input(self, utterances, items=(), facts=()) -> str:
        kept = []
        marks = {item.n: item for item in items}
        for index, utterance in enumerate(utterances, start=1):
            item = marks.get(index)
            if item is not None and not item.keep:
                continue
            hint = ""
            if item is not None and item.speaker_level == "可能" and item.speaker_pick.startswith("P"):
                hint = f"可能是 {item.speaker_pick}"
            elif item is not None and item.speaker_pick == "new":
                hint = "可能是新来者"
            kept.append(f"{index}. {self.display_speaker(utterance.speaker, hint)}：{utterance.text}")
        lines = list(kept)
        if any(item.identity_only for item in items):
            lines.append('JEV 初判：人物归属见标注；主认知结合交往材料决定是否及如何回应。')
        if items:
            yes = [str(item.n) for item in items if item.to_jiangshi == "yes"]
            maybe = [str(item.n) for item in items if item.to_jiangshi == "maybe"]
            no = [str(item.n) for item in items if item.to_jiangshi == "no" and item.keep]
            if items and all(item.reason == "未能初判" for item in items):
                lines.append("JEV 初判：未能初判。")
            else:
                bits = []
                if yes:
                    bits.append("第 " + "、".join(yes) + " 条在对匠石说")
                if maybe:
                    bits.append("第 " + "、".join(maybe) + " 条可能在对匠石说")
                if no:
                    bits.append("第 " + "、".join(no) + " 条保留作背景，不直接对匠石说")
                if bits:
                    lines.append("JEV 初判：" + "；".join(bits) + "。")
        lines.extend("（程序说明）" + fact for fact in facts if fact)
        return "\n".join(lines)

    def restore_codes(self, text: str) -> str:
        import re
        for code, object_id in sorted(self.code_owner.items(), key=lambda item: len(item[0]), reverse=True):
            label = self.code_labels.get(object_id) or code
            text = re.sub(rf"{re.escape(code)}（[^）]*）",
                          lambda match: label + ("（上下文推测）" if "上下文推测" in match.group(0) else ""), text)
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(code)}(?!\d)", label, text)
        return text

    def object_of(self, token: str) -> str:
        return self.code_owner.get(token, self.sound_owner.get(token, token))

    def sound_code(self, utterance):
        source = self.source_speakers.get(utterance.input_id, utterance.speaker)
        if source.method != "anonymous_voice_cluster" or not source.object_id:
            return ""
        code = next((key for key, oid in self.sound_source.items() if oid == source.object_id), "")
        if not code:
            code = f"S{len(self.sound_owner) + 1}"
            self.sound_owner[code] = source.object_id
            self.sound_source[code] = source.object_id
        return code

    def recent_main_reviews(self, utterances=()):
        cutoff = min((u.received_at_ms for u in utterances if u.received_at_ms is not None), default=float("inf"))
        current_ids = {u.input_id for u in utterances}
        return [row["public"] for row in self.main_reviews
                if time() - row["at"] < 120 and not current_ids.intersection(row["input_ids"])
                and row["basis_at_ms"] <= cutoff and row.get('completed_at_ms', row['basis_at_ms']) <= cutoff]

    def _scene_correction(self, input_ids, person='', *, undo=False):
        corrected = []
        for iid in input_ids:
            record = self.input_records.get(iid, {})
            utterance = next((u for u in self.scene if u.input_id == iid), None)
            original = self.source_speakers.get(iid)
            transcript = record.get('transcript')
            if transcript is None:
                continue
            speaker = self.annotations.get(iid) or (utterance.speaker if utterance else original)
            code = person or (self.assign_code(speaker.object_id, speaker.label)
                if speaker and speaker.status == 'recognized' else 'unknown')
            if speaker:
                self.environment_scene.feedback(iid, speaker.label, speaker.status,
                    '撤销本句人工关联，恢复原归属' if undo else '用户选择本句并标注发言人', '人工标注',
                    code if code != 'unknown' else '', revoked=undo)
            corrected.append({'ref': iid, 'text': transcript.text,
                'at': utterance.received_at_ms if utterance else record.get('asr_returned_at_ms'),
                'old_person': self.assign_code(original.object_id, original.label)
                    if original and original.object_id and original.method != 'unassigned_audio' else 'unknown',
                'person': code})
        return {'basis': 'manual_annotation_undo' if undo else 'manual_annotation',
            'p': person or 'unknown', 'scope': 'selected_events_only',
            'text': '用户撤销所列发言的人工身份依据' if undo else '用户仅确认所列发言属于' + person,
            'corrected_events': corrected, 'at': time()*1000}

    def _preserve_background(self, utterances):
        # A held fragment or a background acknowledgement already has a
        # disposition. Do not turn it into an independent initiative.
        if utterances and getattr(self.jev, 'mode', '') != 'combined':
            self.wakeups.offer("perception", "scene", "现场新增背景观察；只作理解环境的材料，没有因此形成对匠石的请求。")
        for u in utterances:
            self.process.note_entry_background(self.subject_id, u)

    def schedule_person_review(self, current, items, *, requested=False):
        # Events were captured with original batch indices before entry filtering.
        # This is only a coalesced notification, never a re-numbering of judgments.
        self._last_main_scene_trigger = monotonic()
        if self.person_reviewer is not None and not self.closed and self.person_review_queue.empty():
            self.person_review_queue.put_nowait('main')  # coalesced notification; events live on disk

    async def _person_reviews(self):
        loop = asyncio.get_running_loop()
        failures = 0
        while True:
            notified = False
            try:
                await asyncio.wait_for(self.person_review_queue.get(), timeout=1.0)
                notified, trigger = True, 'main'
            except asyncio.TimeoutError:
                if self.closed:
                    return
                if self.person_reviewer is None or monotonic() - self._last_scene_attempt < 10:
                    continue
                from jshi.voice.jev_scene import scene_refresh_reason
                pending = self.jev_scene_store.snapshot()
                oldest = min((r.get('queued_at') or r['payload'].get('at') or time()*1000 for r in pending['events']), default=time()*1000)
                trigger = scene_refresh_reason(pending, idle_seconds=monotonic()-self._last_main_scene_trigger,
                    pending_seconds=max(0, (time()*1000-oldest)/1000), idle_threshold=self.scene_idle_s,
                    input_count=self.scene_batch_inputs, input_chars=self.scene_batch_chars, max_pending_seconds=self.scene_max_wait_s)
                if not trigger:
                    continue
            try:
                passes = 0
                while not self.closed:
                    self._sync_scene_updates()
                    snapshot = self.jev_scene_store.snapshot()
                    if not snapshot["events"] or self.person_reviewer is None:
                        break
                    # Writer selects a recent bounded window. The entire snapshot
                    # is retired atomically; omitted backlog is explicitly archived.
                    review_id = "jev-scene-" + uuid4().hex
                    self.jev_scene_calls.append(review_id)
                    def run():
                        from datetime import datetime
                        with self.process._write_lock:
                            main_scene = self.process.zone_store.render(self.subject_id, now=datetime.now().astimezone())
                        model_snapshot = self.dialogue.clean(snapshot, subject=self.subject_id)
                        from jshi.core.person_names import known_names
                        model_snapshot['situation_session'] = self.session_id
                        model_snapshot['named_people'] = known_names(self.code_owner, self.process.profiles)
                        from jshi.voice.jev_material import scene_task_context
                        try:
                            result = self.person_reviewer.run(self.subject_id, model_snapshot, self.dialogue.filter_text(main_scene, subject=self.subject_id),
                                task_lookup=lambda events: scene_task_context(self.process, self.subject_id, events, model_snapshot['codes']),
                                on_request=lambda req: self.process._record_step_input(req, self.person_reviewer.model,
                                    subject_id=self.subject_id, activity_id=review_id))
                        except Exception:
                            snapshot['model_raw'] = model_snapshot.get('model_raw', '')
                            raise
                        snapshot['_situation_write'] = model_snapshot.get('_situation_write')
                        snapshot['material_window'] = model_snapshot.get('material_window', {})
                        snapshot['discard_history'] = model_snapshot.get('discard_history', [])
                        snapshot['ignored_output_fields'] = model_snapshot.get('ignored_output_fields', {})
                        return result
                    started = monotonic()
                    self._last_scene_attempt = started
                    scene, raw = await loop.run_in_executor(self.person_review_executor, run)
                    self._sync_scene_updates()
                    accepted = not self.closed and self.jev_scene_store.commit(snapshot, scene)
                    if accepted:
                        from jshi.voice.jev_scene import apply_scene_situation
                        await asyncio.to_thread(apply_scene_situation,snapshot,review_id)
                    self.record("voice_jev_scene", {"review_id": review_id, "accepted": accepted,
                        "trigger": trigger,
                        "model_raw": raw, "scene": scene, "chars": len(scene),
                        "ignored_output_fields": snapshot.get('ignored_output_fields', {}),
                        "version": self.jev_scene_store.snapshot()["version"],
                        "covered_input_ids": snapshot.get("material_window", {}).get("model_input_ids", []) if accepted else [],
                        "material_window": snapshot.get("material_window", {}),
                        "elapsed_ms": round((monotonic()-started)*1000)})
                    failures = 0
                    passes += 1
                    if accepted and passes < 2 and snapshot.get('material_window', {}).get('deferred_input_ids'):
                        continue  # Read the next chronological prefix; never skip unread dialogue.
                    break  # new input is coalesced by the next main/fallback trigger
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                self.record("jev_scene_failed", {"error": f"{type(exc).__name__}: {exc}",
                    "model_raw": snapshot.get("model_raw", ""),
                    "pending_count": len(self.jev_scene_store.snapshot()["events"]), "attempt": failures})
                # No progress is committed. Retry on the next main turn, not a tight loop.
                await asyncio.sleep(min(2 ** min(failures, 4), 16))
            finally:
                if notified:
                    self.person_review_queue.task_done()

    def review_material(self, current, items, *, needs_main_review=False):
        # Evidence belongs to the independent review, never to main cognition.
        rows, public = [], []
        marks = {item.n: item for item in items}
        for index, u in enumerate(current, 1):
            item = marks.get(index)
            candidates, profiles = [], []
            for candidate in self.candidate_cache.get(u.input_id, ()):
                oid = candidate["object_id"]
                profile = self.process.profiles.get(oid)
                if profile is None or profile.status == "rejected":
                    continue
                code = self.assign_code(oid, profile.label)
                candidates.append({"who": code, "names": [profile.label, *profile.aliases],
                                   "score": (round(candidate['score'], 3)
                                             if candidate.get('source') == 'personal_classifier' and isinstance(candidate.get('score'), (int, float))
                                             else candidate.get("score")), "source": candidate.get("source", "voiceprint"),
                                   **{key:candidate[key] for key in ('reference_count', 'stddev', 'sample_limited') if key in candidate}})
                profiles.append({"who": code, "candidate_only": True, "portrait_names": self.process.profiles.address_line(oid)})
            sound = self.sound_code(u)
            n = f"N{index}"
            voice = self.voice_evidence(u, candidates)
            rows.append({"n": n, "input_id": u.input_id, "allowed": [row["object_id"] for row in self.candidate_cache.get(u.input_id, ())], "sound": sound, "voice_evidence": voice})
            public.append({"n": n, "input_id": u.input_id, "text": u.text,
                "who": self.display_speaker(u.speaker), "sound": sound,
                "identity_confirmation": ("用户已手动将本句声音关联为 " + self.display_speaker(u.speaker) + "；旧临时声纹不再作为不同人物竞争，不因旧初判否认此次关联") if u.speaker.method == "manual_annotation" else "",
                "source": self.source_speakers.get(u.input_id, u.speaker).method,
                "seconds": round((u.end_ms - u.start_ms) / 1000, 2), "overlap": u.overlap,
                "short_voice_hint": {k:v for k,v in self.input_records.get(u.input_id, {}).get('short_voice_hint', {}).items() if k != 'candidates'},
                "candidates": [{k:v for k,v in candidate.items() if k != "score"} for candidate in candidates],
                "candidate_portraits": profiles, "voice_evidence": {k:v for k,v in voice.items() if k in {"pick", "strength", "basis"}},
                "jev": {k:v for k,v in asdict(item).items() if "score" not in k} if item else {"reason": "未能初判"}})
        text = json.dumps({"本批复判请求（非逐条开关）": bool(needs_main_review),
            "本批证据（N编号对应本批序号）": public}, ensure_ascii=False)
        return text, tuple(rows)

    def accept_person_review(self, result, snapshot):
        """Publish bounded advice for future JEV; never rewrite attribution here."""
        if self.closed or time() - snapshot['queued_at'] > 120:
            return
        from jshi.core.conversation_review import parse_review, parse_evidence_support
        judgments = parse_review(result)
        sources = {row['n']: row for row in snapshot['rows']}
        utterances = {u.input_id: u for u in snapshot['current']}
        accepted = []
        codes = snapshot['candidate_codes']
        owners = {code: oid for oid, code in codes.items()}
        for item in judgments['speaker_judgments']:
            row = sources.get(item['n'])
            if row is None or row['input_id'] not in utterances:
                continue
            if item.get('input_id') and item['input_id'] != row['input_id']:
                continue
            u = utterances[row['input_id']]
            oid = owners.get(item['speaker_pick'])
            if item['speaker_pick'] not in {'unknown', 'new'} and oid not in row['allowed']:
                continue
            # A manual association made after the snapshot supersedes old advice.
            latest = self.annotations.get(u.input_id, u.speaker)
            if latest.method == 'manual_annotation' and latest != u.speaker:
                continue
            item = {**item, **parse_evidence_support(item, voice=row.get('voice_evidence') or {},
                allowed={code for code, owner in owners.items() if owner in row['allowed']})}
            if item['evidence_relation'] == 'conflict' and item['level'] == '确定':
                item['level'] = '可能'
            elif item['evidence_relation'] == 'insufficient':
                item['level'], item['speaker_pick'] = '不确定', 'unknown'
                oid = None
            protected = latest.status in {'recognized', 'introduced'} or latest.method in {
                'voiceprint_match', 'self_introduction', 'manual_annotation'}
            if protected and oid and oid != latest.object_id:
                continue
            item = {**item, 'input_id': u.input_id}
            accepted.append(item)
            if oid and (candidate := self.process.profiles.get(oid)):
                self.environment_scene.feedback(u.input_id, candidate.label, '复核建议（'+item['level']+'）',
                    item.get('evidence') or '独立人物复核未提供进一步依据', '人物复核', item['speaker_pick'])
            self.record('voice_identity_suggestion', {'input_id': u.input_id, **item,
                'source': '独立人物判断建议，交给下一次JEV评估，不改本轮与档案'})
        # An unvalidated free-text conclusion cannot bypass rejected judgments.
        # Free text may assign a valid P code to the wrong utterance even when
        # every structured judgment is valid. Only forward structured advice.
        note = ''
        if not accepted:
            return
        public = {'judgments': accepted, 'next_jev_note': note,
            'source': '独立人物判断建议，非人物原话、非声纹确认；JEV结合新证据决定',
            'basis': [{'n': row['n'], 'input_id': row['input_id'],
                'actor_id': utterances[row['input_id']].speaker.object_id,
                'sound': row['sound'], 'text': utterances[row['input_id']].text}
                for row in sources.values() if row['n'] in {item['n'] for item in accepted}]}
        self.main_reviews.append({'public': public, 'at': time(), 'input_ids': list(utterances),
            'basis_at_ms': snapshot['basis_at_ms'], 'completed_at_ms': int(time()*1000)})
        self.record('voice_person_review', {'review_id': snapshot['review_id'], **public,
            'model_next_jev_note': judgments['next_jev_note']})

    def apply_main_review(self, response, envelope, epoch):
        """Compatibility callback: resolve reply targets only, no identity judgment."""
        response = replace(response, speaker_judgments=(), next_jev_note='', object_assessment=None)
        if self.closed or epoch != self.epoch:
            return response, envelope, None
        current = envelope.current_utterances
        self.interaction_feedback.main([u.input_id for u in current], '')
        allowed_targets = {self.assign_code(u.speaker.object_id, u.speaker.label): u.speaker.object_id
            for u in current if u.speaker.method != 'unassigned_audio'}
        for u in current:
            sound = self.sound_code(u)
            if sound:
                allowed_targets[sound] = u.speaker.object_id
                self.sound_owner[sound] = u.speaker.object_id
        plan_items = []
        valid_ids = set(allowed_targets.values())
        for item in response.response_plan.items:
            resolved = tuple(dict.fromkeys(allowed_targets.get(token, token) for token in item.target_ids
                if allowed_targets.get(token, token) in valid_ids))
            plan_items.append(replace(item, target_ids=resolved))
        response = replace(response, response_plan=replace(response.response_plan, items=tuple(plan_items)))
        return response, envelope, self.identities.candidate(envelope.speaker)

    @input_stage('voice_candidates')
    async def rank_candidates(self, transcript, speaker, *, existing_only=False):
        record = self.input_records.get(transcript.input_id, {})
        if speaker.status in {"introduced", "recognized"}:
            try:
                matched = json.loads(transcript.identity_note or '{}')
            except ValueError:
                matched = {}
            stats = next((row for row in matched.get('candidates', ()) if row.get('object_id') == speaker.object_id), {})
            return [{**{key:stats[key] for key in ('reference_count', 'stddev', 'sample_limited') if key in stats},
                     "object_id": speaker.object_id, "label": speaker.label,
                     "score": speaker.confidence if speaker.method == 'personal_classifier' else transcript.confidence,
                     "source": speaker.method}], "already_identified"
        try:
            matched = json.loads(transcript.identity_note or "{}")
        except (ValueError, TypeError):
            matched = {}
        if isinstance(matched, dict) and isinstance(matched.get("candidates"), list) and matched["candidates"]:
            import math
            reused = []
            for candidate in matched["candidates"][:3]:
                if not isinstance(candidate, dict):
                    continue
                profile = self.process.profiles.get(candidate.get("object_id", ""))
                try:
                    score = float(candidate.get("score"))
                except (ValueError, TypeError):
                    continue
                if profile and profile.status != "rejected" and math.isfinite(score):
                    repeated = candidate.get('repeated_short_audio') or candidate.get('source') == 'repeated_short_audio'
                    reused.append({"object_id": profile.object_id, "label": profile.label, "score": score,
                                   "source": "repeated_short_audio" if repeated else "voiceprint"})
            return reused, "reused_voiceprint_candidates"
        if existing_only:
            return [], "控制判断未取得已有声纹，不等待额外声音模型"
        pcm = record.get("pcm")
        if not self.local_speakers or not pcm:
            return [], "no_audio_or_model"
        short = len(pcm) < 48000
        if short and ((transcript.overlap and transcript.audio_kind != 'separated') or len(pcm) < 6400):
            return [], "short_audio"
        if self.candidate_future is not None and not self.candidate_future.done():
            return [], "previous_candidate_still_running"
        def rank():
            if short:
                return self.local_speakers.rank_short_hint(pcm)
            import numpy as np
            samples = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768
            return self.local_speakers.rank_known(samples)
        self.candidate_future = asyncio.get_running_loop().run_in_executor(self.candidate_executor, rank)
        self.candidate_future.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
        try:
            result = await asyncio.wait_for(asyncio.shield(self.candidate_future), self.candidate_timeout_s)
            if short:
                record['short_voice_hint'] = result
                return [{**row, 'source': 'repeated_short_audio'} for row in result.get('candidates', [])], "short_repeat_hint"
            return result, "ranked"
        except asyncio.TimeoutError:
            return [], "candidate_timeout"
        except Exception:
            return [], "candidate_error"

    def note_address(self, speaker, text: str, input_id: str, *, addressed=False) -> None:
        import re
        profiles = self.process.profiles
        if speaker.method in {"unassigned_audio", "context_attribution", "main_context_attribution", "voice_scene"}:
            return
        if speaker.status not in {"recognized", "introduced"} and speaker.method not in {"voiceprint_match", "anonymous_voice_cluster"}:
            return
        if not hasattr(profiles, "note_term"):
            return
        found = set(re.findall(r"匠石|匠大哥|将大哥|将士|匠哥", text))
        if addressed:
            for match in re.finditer(r"(?:我(?:以后)?(?:就)?叫你|我(?:可以|能不能)叫你|以后(?:就)?叫你)\s*([^，。！？?!\s]{1,12}?)(?=可不可以|好不好|可以吗|行不行|吗|[，。！？?!\s]|$)", text):
                found.add(match.group(1))
        leading = re.match(r"^(?:(?:hello|hi|你好|您好)[，,！!。\s]*)*(匠|将|姜|jiang)(?=[，,。！？!?\s]|$)", text.strip(), re.I) if addressed else None
        if leading:
            found.add(leading.group(1))
        for term in found:
            if term in text:
                profiles.note_term(speaker.object_id, "calls_subject", term, input_id)

    def _note_input_names(self, speaker, text, input_id):
        # Both can wait for a SQLite writer. Run in order on the same worker.
        self.note_address(speaker, text, input_id)
        self.note_person_names(speaker, text, input_id)

    def note_person_names(self, speaker, text, input_id):
        import re
        if speaker.status not in {"introduced", "recognized"}:
            return
        from jshi.voice.identity import normalize_reported_name
        for match in re.finditer(r"(?:我也叫|也可以叫我|我的(?:昵称|别名)是|大家(?:都)?叫我)\s*([^，。！？?!\s]{1,30})(?=[，。！？?!\s]|$)", text):
            name = normalize_reported_name(match.group(1))
            if not name:
                continue
            claim_id = f'{input_id}:nickname:{match.start()}'
            state = self.identities.acquaintance
            held = self.identities.review_name(self.process.profiles.get(speaker.object_id), name, claim_id, nickname=True)
            state.record_name_claim(self.subject_id,self.session_id,claim_id,name,text,'spoken_nickname',
                                    person=speaker.object_id,certainty='possible' if held else 'confirmed')
            if input_id in self.input_records:
                self.input_records[input_id]['has_name_claim'] = True

    def _flush_played_write(self, reply_id=None):
        pending = self._pending_played_write
        if pending is None or (reply_id is not None and pending[0] != reply_id):
            return
        pending[1].cancel()
        self._pending_played_write = None
        self.write_queue.put_nowait(lambda: self.process._flush_pending_scene(self.subject_id))

    def _schedule_played_write(self, reply_id, *, finished):
        # Each ACK is already a pending scene event. Batch only the extra MLX
        # wakeups, never the transcript, ledger, or playback confirmation.
        from .voice_background import local_writer
        local = local_writer(self.process)
        pending = self._pending_played_write
        if pending is not None:
            if finished or not local or pending[0] != reply_id:
                self._flush_played_write()
            return  # Do not extend the first segment's deadline.
        if finished or not local:
            self.write_queue.put_nowait(lambda: self.process._flush_pending_scene(self.subject_id))
            return
        timer = asyncio.get_running_loop().call_later(PLAYED_SCENE_BATCH_S, self._flush_played_write, reply_id)
        self._pending_played_write = (reply_id, timer)

    async def _writes(self) -> None:
        from .voice_background import coalesce_local_writes
        while True:
            job = await self.write_queue.get()
            self._scene_write_active = True
            try:
                job = await coalesce_local_writes(self, job)
                await self.emit('write_started')
                write_ids = list(self.input_records)[-8:]
                at = time()*1000
                for iid in write_ids:
                    self.stamp_pipeline(iid, write_started_at_ms=at)
                await self.publish_pipeline(write_ids)
                wrote = await asyncio.get_running_loop().run_in_executor(self.write_executor, job)
                if wrote is False:
                    self.failed_write_jobs.append(job)
                    await self.emit("notice", text="写场未完成，输入与回应已保留；主流程继续，下一批合并重写。")
                    await self.emit("write_failed")
                elif wrote is True:
                    self.failed_write_jobs.clear()
                    done = time()*1000
                    for iid in write_ids:
                        self.stamp_pipeline(iid, write_completed_at_ms=done)
                    await self.publish_pipeline(write_ids)
                    await self.emit("write_completed")
            except Exception:
                self.failed_write_jobs.append(job)
                logging.getLogger(__name__).exception("写场队列失败")
                await self.emit("write_failed")
            finally:
                self._scene_write_active = False
                self.write_queue.task_done()

    async def retry_failed_writes(self) -> None:
        jobs, self.failed_write_jobs = self.failed_write_jobs, []
        if jobs:
            self.write_queue.put_nowait(jobs[-1])
        self.write_retried.set()

    @staticmethod
    def batch_text(utterances) -> str:
        from jshi.core.scene_text import scoped_voice_label
        return "\n".join(f"{scoped_voice_label(u.speaker.label, provisional=u.speaker.status == 'provisional')}：{u.text}"
                         for u in utterances)

    def merge_envelopes(self, envelopes):
        envelope = envelopes[-1]
        pending = [u for previous in envelopes[:-1] for u in previous.current_utterances]
        if pending:
            current = tuple(sorted((*pending, *envelope.current_utterances), key=lambda u:
                (u.recorded_start_at_ms if u.recorded_start_at_ms is not None else
                 u.received_at_ms if u.received_at_ms is not None else u.start_ms, u.end_ms)))
            speakers = {u.speaker.object_id for u in current}
            evidence = envelope.speaker
            if len(speakers) > 1 or any(u.speaker.status == 'unknown' for u in current):
                if self.process.profiles.get(self.scene_id) is None:
                    self.process.profiles.create(ObjectProfile(self.scene_id, '语音现场', status='provisional', source='voice_scene'))
                evidence = SpeakerEvidence('scene', self.scene_id, '语音现场', 'unknown', 'voice_scene')
            start, end = min(u.start_ms for u in current), max(u.end_ms for u in current)
            envelope = replace(envelope, speaker=evidence, start_ms=start, end_ms=end,
                current_utterances=current, overlap=any(u.overlap for u in current),
                deferred_interrupt=any(e.deferred_interrupt for e in envelopes),
                jev_calls=tuple(call for item in envelopes for call in item.jev_calls),
                source=envelope.source if len({e.source for e in envelopes}) == 1 else 'mixed',
                parts=(InputPart('text', '\n'.join(e.text for e in envelopes)),
                       *tuple({(p.kind,p.reference):p for e in envelopes for p in e.parts if p.kind != 'text'}.values())))
        return envelope

    @staticmethod
    def envelope_items(envelope):
        """Reindex already judged batches by input ID after coalescing turns."""
        from jshi.voice.jev import BatchItem
        by_id = {}
        for call in envelope.jev_calls:
            ids = call.get('input_ids', ())
            for row in call.get('items', ()):
                n = row.get('n', 0)
                if type(n) is int and 1 <= n <= len(ids):
                    by_id[ids[n - 1]] = row
        return tuple(BatchItem(**{**by_id[u.input_id], 'n': n})
                     for n, u in enumerate(envelope.current_utterances, 1) if u.input_id in by_id)

    def conversation_active(self, owner=None):
        # Recent human-side direct interaction is continuity evidence, not presence proof.
        now = monotonic()
        return any(now - at < self.attention.ttl_s and (owner is None or owner == who)
                   for who, at in self.human_interaction.items())

    def _autonomous_blocked(self, *, reviewing_work=False):
        from jshi.subject.cognition_runtime import runtime_for
        if (self.closed or self.speech_active() or monotonic() < self._autonomous_asr_until
                or not self.input_idle.is_set() or not self.queue.empty()
                or self.judging or self.output_disconnected or self.judge_pending or self.pending_voice):
            return True
        if reviewing_work:
            return False
        return (self.turn_busy or self.active_turn or not self.turn_queue.empty()
                or runtime_for(self.process, self.subject_id).state != 'idle'
                or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'})

    def _initiative_for_wakes(self, batch):
        from jshi.subject.wakeups import review_reason
        contact = next((x for x in batch if x.source == 'visual_contact'), None)
        return envelope_sources.initiative_envelope(
            self.session_id, self.subject_id, contact=contact, voice_delivery=True,
            **self.dialogue.delivery_fields(self.subject_id, session=self.session_id, session_only=bool(contact)),
            wake_context=review_reason(batch, conversation_active=self.conversation_active()))

    def _current_audience(self, *, visual_only=False):
        from jshi.core.media import VISUAL_CONTACT_SECONDS
        from jshi.sayhello import AudienceContext

        now = time()
        scene = self.wakeups.audience
        if scene is None or not 0 <= now - self.wakeups.audience_at <= VISUAL_CONTACT_SECONDS:
            scene = AudienceContext(session_id=self.session_id)
        scene = replace(scene, user_speaking=self.speech_active())
        # Only fresh speaker evidence may add a voice recipient. A profile
        # selected on a text page never identifies a listener in the room.
        if not visual_only and self.scene:
            last = self.scene[-1]
            stamp = last.recorded_end_at_ms or last.received_at_ms
            if (stamp and 0 <= now - stamp / 1000 <= VISUAL_CONTACT_SECONDS
                    and stamp / 1000 >= self.wakeups.audience_at and not last.overlap
                    and last.speaker.method != 'user_selected'
                    and last.speaker.status in {'recognized', 'introduced'} and last.speaker.object_id):
                owners = tuple(dict.fromkeys((last.speaker.object_id, *scene.identified_object_ids)))
                scene = replace(scene, identified_object_ids=owners, identity_confirmed=True)
        return scene

    def _notice_recipients(self):
        speakers = {}
        for line in reversed(self.scene):
            if line.speaker.status in {'recognized', 'introduced'}:
                speakers.setdefault(line.speaker.object_id, line.speaker)
        if not self.sayhello or self.sayhello.shadow_mode:
            return tuple(speakers.values())
        audience = self._current_audience()
        return tuple(speakers.get(owner) or SpeakerEvidence('tool-recipient', owner, status='recognized')
                     for owner in audience.identified_object_ids if audience.identity_confirmed)

    async def _visual_batch_current(self, batch):
        if any(getattr(signal, 'return_key', ()) and signal.return_key == self.wakeups.last_spoken_return
               for signal in batch):
            return False
        # A claim can sit in the serial main queue or cross its deadline
        # during inference. Its permission is independent of frame retention.
        if any(signal.expires and self.wakeups.clock() >= signal.expires
               for signal in batch if _instant_contact(signal)):
            return False
        for signal in batch:
            ref = getattr(signal, 'review_watch', ())
            if ref and not await asyncio.to_thread(self._review_watch_open, ref):
                return False
        items = tuple(item for signal in batch for item in signal.opportunities)
        from jshi.sayhello.visual import question_link
        if not self.sayhello or not any(o.requires_confirmation or question_link(o) for o in items):
            return True
        scene = self._current_audience(visual_only=True)
        current = await asyncio.to_thread(self.sayhello.visual_current, self.subject_id, items, scene)
        return current and scene == self._current_audience(visual_only=True)

    async def _current_contact(self):
        contact = self.wakeups.pending_contact()
        if not contact:
            return None
        if not await self._visual_batch_current((contact,)):
            self.wakeups.cover_contact(contact)
            return None
        return contact if self.wakeups.pending_contact() is contact else None

    async def _autonomous_turns(self):
        from jshi.subject.wakeups import tool_mode
        loop = asyncio.get_running_loop()
        next_poll = loop.time() + AUTONOMOUS_POLL_SECONDS
        while not self.closed:
            try:
                async with asyncio.timeout_at(next_poll):
                    await self.wake_signal.wait()
            except TimeoutError:
                pass
            self.wake_signal.clear()
            periodic = loop.time() >= next_poll
            if periodic:
                next_poll = loop.time() + AUTONOMOUS_POLL_SECONDS
            if self._autonomous_blocked(reviewing_work=True):
                continue
            if periodic and self.slow_work.expire_stale_holds():
                await self.flush_slow_work()
            pending_contact = await self._current_contact()
            return_now = bool(pending_contact and pending_contact.presence_change)
            if (pending_contact and pending_contact.route != 'main' and (self.slow_work.active() or return_now)
                    and not self._autonomous_blocked(reviewing_work=True)):
                batch = self.wakeups.claim(only_contact=True)
                if batch:
                    await self._review_contact_during_work(batch)
                    continue
            if self._autonomous_blocked():
                continue
            service = getattr(self.process, 'tool_service', None)
            claim = getattr(service, 'claim_notices', None)
            tool_entry = getattr(self.process, 'experience_tool_results', None)
            ids, batch = (), ()
            poll_invalid = False
            envelope = None
            # Tool branch owns the notice store. No second result database here.
            if callable(claim) and callable(tool_entry):
                for person in self._notice_recipients():
                    if self.conversation_active() and not self.conversation_active(person.object_id):
                        continue
                    profile = self.process.profiles.get(person.object_id)
                    if profile is None or profile.status == 'rejected':
                        continue
                    if person.track_id == 'tool-recipient':
                        person = replace(person, label=profile.label)
                    epoch = self.epoch
                    ids = await self._claim_tool_notices(service, person.object_id)
                    if ids:
                        ids = _due_notices(service, ids, self.tool_wake_retry)
                    if ids and self.sayhello:
                        contact = self.wakeups.pending_contact()
                        visual = contact.opportunities if contact and self.wakeups.enabled and (
                            contact.urgent or self.wakeups.clock() >= self.wakeups.next_contact_allowed) else ()
                        claimed, ids = ids, ()
                        try:
                            ids = await asyncio.to_thread(
                                self.sayhello.choose_notices, self.subject_id, self._current_audience(),
                                person.object_id, claimed, contact=visual,
                            )
                        finally:
                            service.release_notices(tuple(t for t in claimed if t not in ids))
                    if (self.epoch != epoch or self._autonomous_blocked()
                            or (ids and self.sayhello and not self.sayhello.shadow_mode
                                and person.object_id not in self._current_audience().identified_object_ids)
                            or (self.conversation_active() and not self.conversation_active(person.object_id))):
                        service.release_notices(ids)
                        ids = ()
                        poll_invalid = True
                        break
                    if ids:
                        mode = tool_mode(self.conversation_active(person.object_id))
                        envelope = envelope_sources.tool_envelope(
                            self.session_id, replace(person, method='tool_recipient'), ids,
                            voice_delivery=True, **self.dialogue.delivery_fields(self.subject_id),
                            mode=mode, wake_context='沿当前交谈交代结果。' if mode == 'conversation' else
                            '内部事项变化；上次交谈对象不证明当前在场，结合现场决定告知或暂缓。')
                        break
            if poll_invalid:
                continue
            if envelope is None:
                if self._autonomous_blocked() or self.entry_scheduler.schedule.blocks_start():
                    continue
                # Polling tools may have yielded while the frame or the watch changed.
                current = await self._current_contact()
                if current is not self.wakeups.pending_contact() or self._autonomous_blocked():
                    continue
                batch = self.wakeups.claim(allow_timer=periodic and not self.conversation_active())
                if not batch:
                    continue
                envelope = self._initiative_for_wakes(batch)
            self.wake_batches[envelope.input_id] = (batch, ids, envelope.speaker.object_id)
            self.turn_queue.put_nowait((envelope, self.epoch))

    async def _claim_tool_notices(self, service, owner):
        # Shield the worker so cancellation cannot strand claimed notices.
        pending = asyncio.create_task(asyncio.to_thread(service.claim_notices, self.subject_id, owner))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            try:
                ids = await pending
                service.release_notices(ids)
            finally:
                raise

    def _finish_wakeup(self, input_id, success, *, quiet=False, stale_contact=False):
        self.visual_handoffs.pop(input_id, None)
        value = self.wake_batches.pop(input_id, None)
        if value is None:
            return
        batch, ids, owner = value
        if ids:
            self.process.tool_service.release_notices(ids)
            self.tool_wake_retry.update(dict.fromkeys(ids, monotonic() + 30))
            if success:
                self.wakeups.note_activity()
        if batch:
            self.wakeups.finish(batch, success=success, quiet=quiet, stale_contact=stale_contact)
            # A silent look at a person does not occupy the floor. A subsequent
            # gesture still needs its own review while it is current. Same-frame
            # deduplication, expiry, busy checks and speech cooldown stay intact.
            if success and quiet and any(_instant_contact(s) and s.route == 'fast' for s in batch):
                self.wakeups.next_contact_allowed = min(
                    self.wakeups.next_contact_allowed, self.wakeups.clock() + 1.5)

    def enqueue_turn(self, envelope) -> None:
        if self.closed:
            return
        if envelope.source == 'visual_environment':
            self.defer_environment(envelope)
            return
        call = envelope.jev_calls[-1] if envelope.jev_calls else {}
        # A later input can already be judging this same work. Keep the
        # revision with its version until that judgment releases or replaces
        # it. Avoid preparing an obsolete turn for every spoken fragment.
        if call.get('work_target') and self._defer_pending_revision(envelope, self.epoch):
            return
        if (call.get('judged') and call.get('route') == 'main' and call.get('reviewed_work')
                and not call.get('work_target') and not call.get('legacy_single_gate')
                and envelope.input_id not in self.queued_work):
            dropped = {item.n for item in self.envelope_items(envelope) if not item.keep}
            rows = tuple(u for n, u in enumerate(envelope.current_utterances, 1)
                         if n not in dropped and u.input_id not in call.get('linked_input_ids', {}))
            if rows:
                speaker = rows[0].speaker if all(u.speaker.object_id == rows[0].speaker.object_id for u in rows) else envelope.speaker
                self.turn_sequence += 1
                work = self.slow_work.open((self.epoch, self.turn_sequence),
                                           replace(envelope, current_utterances=rows, speaker=speaker))
                work.phase = '已排队，等待慢思考'
                self.queued_work[envelope.input_id] = work
        pending = []
        drained = 0
        merge_backlog = self.turn_queue.all_can_merge(envelope)
        while merge_backlog and not self.turn_queue.empty():
            previous, _ = self.turn_queue.get_nowait()
            drained += 1
            if previous.input_id in self.wake_batches:
                self._finish_wakeup(previous.input_id, False)
            elif previous.source == 'visual_environment':
                self.defer_environment(previous)
            elif previous.source == 'tool_event':
                self.process.tool_service.release_notices(previous.tool_event_ids)
            else:
                pending.append(previous)
        self.turn_queue.put_nowait((self.merge_envelopes([*pending, envelope]), self.epoch))
        if (
            envelope.input_id not in self.wake_batches
            and envelope.source not in ('visual_environment', 'tool_event')
            and envelope.current_utterances
        ):
            self._yield_autonomous_review('user_turn_queued')
        queued_at_ms = time()*1000
        input_ids = [u.input_id for u in envelope.current_utterances if u.input_id]
        if input_ids:
            self.trace_voice_stage('main_queue_enter', input_ids=input_ids, envelope_id=envelope.input_id,
                active_consumer_id=getattr(self, '_trace_turn_consumer', None), queued_at_ms=queued_at_ms)
        for u in envelope.current_utterances:
            self.stamp_pipeline(u.input_id, queued_at_ms=queued_at_ms)
        self._background(self.emit('flow_phase', lane='input', stage='queued',
                                   input_ids=[u.input_id for u in envelope.current_utterances if u.input_id]))
        self._background(self.publish_pipeline(u.input_id for u in envelope.current_utterances if u.input_id))
        for _ in range(drained):
            self.turn_queue.task_done()

    def _response_in_progress(self):
        # A cancelled worker can still be unwinding. Its remaining I/O does not
        # constitute an answer that the next speech needs to interrupt.
        return self.active_turn is not None and not self.active_turn.get('yielded_to_user')

    def _yield_autonomous_review(self, reason: str) -> bool:
        """Yield an unspoken initiative as soon as a new utterance is accepted."""
        self._yield_ordinary_contact(reason)
        active = self.active_turn
        if (
            not active
            or not active.get('autonomous_review')
            or active.get('yielded_to_user')
            or active.get('state') != 'thinking'
            or (self.delivery.snapshot() or {}).get('state') in {'playing', 'paused', 'queued'}
        ):
            return False
        turn_key = active.get('turn_key')
        ledger = getattr(self, 'slow_work', None)
        work = ledger.by_key.get(turn_key) if ledger else None
        if work and (work.origin_source != 'initiative' or work.version != 1 or work.waiters
                     or work.pending or work.coverage or turn_key in self._watch_turns):
            return False
        active['yielded_to_user'] = True
        review = active.get('visual_review')
        if isinstance(review, dict):
            review['yielded'] = True
            review['aborted'] = True
        if work:
            # No question or listener is waiting on this work. Mark it finished
            # before the interrupted worker can leave a failed W for the next JEV.
            ledger.finish(turn_key)
        if turn_key is not None and turn_key not in self.retired_turns:
            self.retired_turns[turn_key] = reason
            while len(self.retired_turns) > 64:
                self.retired_turns.pop(next(iter(self.retired_turns)))
        from jshi.subject.cognition_runtime import runtime_for
        runtime_for(self.process, self.subject_id).interrupt()
        self.record('autonomous_review_yielded', {
            'reason': reason,
            'turn_key': list(turn_key) if turn_key is not None else None,
        })
        return True

    def defer_environment(self, envelope):
        for observation in envelope.current_utterances:
            self.process.note_entry_background(self.subject_id, observation)
        self.pending_environment = envelope
        if self.environment_task is None or self.environment_task.done():
            self.environment_task = asyncio.create_task(self._environment_turns())

    async def _environment_turns(self):
        while self.pending_environment is not None and not self.closed:
            await asyncio.sleep(.05)
            if (self.turn_busy or self.active_turn or not self.input_idle.is_set()
                    or not self.queue.empty() or not self.turn_queue.empty()
                    or (self.jev_future is not None and not self.jev_future.done())
                    or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}
                    or monotonic()-self.last_input_at < self.environment_idle_s):
                continue
            envelope, self.pending_environment = self.pending_environment, None
            self.wakeups.offer("perception", envelope.input_id, "有效视觉观察已更新，结合当前现场自主审视。",
                               fingerprint=('visual', ' '.join(envelope.text.split())))

    def voice_evidence(self, utterance, candidates):
        evidence = self._voice_evidence(utterance, candidates)
        if utterance.speaker.method == 'manual_annotation':
            return evidence
        try:
            note = json.loads(utterance.identity_note or '{}')
        except (ValueError, TypeError):
            note = {}
        personal = self.input_records.get(utterance.input_id, {}).get('personal_classifier', {})
        if (isinstance(note, dict) and note.get('identity_basis')) or personal.get('identity_basis'):
            evidence['basis'] += '；同一连续声音沿用前段人物证据，未重新比对新增尾部'
        return evidence

    def _voice_evidence(self, utterance, candidates):
        """Physical support uses original measurements, never a previous model guess."""
        import math
        if utterance.speaker.method == 'manual_annotation':
            return {'pick': self.assign_code(utterance.speaker.object_id, utterance.speaker.label),
                    'strength': 'clear', 'basis': '用户人工确认本句归属'}
        original = self.source_speakers.get(utterance.input_id, utterance.speaker)
        if original.method == "voiceprint_match":
            evidence = {"pick": self.assign_code(original.object_id, original.label), "strength": "clear", "basis": "声纹已匹配"}
            threshold = getattr(self.local_speakers, "confirmation_threshold", None)
            confidence = getattr(original, 'confidence', None)
            if type(confidence) in (int, float) and math.isfinite(confidence):
                evidence["score"] = confidence
                if type(threshold) in (int, float) and str(getattr(original, 'voiceprint_id', '') or '').startswith('local:'):
                    evidence["threshold"] = threshold
            return evidence
        personal = self.input_records.get(utterance.input_id, {}).get('personal_classifier', {})
        if personal.get('matched'):
            row = next((r for r in personal.get('ranking', ()) if r['object_id'] == personal['matched']), None)
            if row:
                return {'pick': self.assign_code(row['object_id'], row['label']), 'strength': 'clear',
                        'score': round(row['score'], 3), 'threshold': round(row['threshold'], 3),
                        'basis': '个人二分类模型通过独立验证后的门槛；分类分数不是原声纹相似度或身份概率'}
        if original.method in {"anonymous_voice_cluster", "voice_continuity"}:
            return {"pick": self.assign_code(original.object_id, original.label),
                    "strength": "clear" if original.method == "anonymous_voice_cluster" and utterance.speaker.status != "introduced" else "weak",
                    "basis": "临时声音连续性；只认出同一个声音，未确认真实姓名"}
        physical = []
        for row in candidates:
            if row.get("source") != "voiceprint":
                continue
            try:
                score = float(row.get("score"))
            except (ValueError, TypeError):
                continue
            if math.isfinite(score):
                physical.append((score, row["who"]))
        physical.sort(reverse=True)
        if not physical:
            return {"pick": "", "strength": "unavailable", "basis": "没有本句有效的声纹比较；近期人物和自我介绍另作语义参考"}
        threshold = getattr(self.local_speakers, "confirmation_threshold", getattr(self.local_speakers, "threshold", None))
        margin = getattr(self.local_speakers, "margin", None)
        score, code = physical[0]
        gap = score - physical[1][0] if len(physical) > 1 else None
        clear = threshold is not None and margin is not None and score >= threshold and (gap is None or gap >= margin)
        return {"pick": code, "strength": "clear" if clear else "weak", "score": score,
                "gap": gap, "threshold": threshold, "margin": margin,
                "basis": "本句声纹比较；相似度不是概率"}

    def identity_comparison(self,input_id):
        from jshi.voice.identity_comparison import compare_identity
        if attribution_scope(self.input_records.get(input_id, {}).get('transcript')):
            return {'state': 'unavailable'}
        comparison = compare_identity(self.candidate_cache.get(input_id,[]),
            self.input_records.get(input_id,{}).get('personal_classifier',{}),
            voice_threshold=getattr(self.local_speakers,'confirmation_threshold',getattr(self.local_speakers,'threshold',.33)),
            voice_margin=getattr(self.local_speakers,'margin',.08))
        if self.input_records.get(input_id,{}).get('personal_classifier',{}).get('overlap'):
            comparison.update(mlp_high=False, mlp_priority=False)
        winner = comparison.get('mlp',{}).get('object_id')
        if any(r.get('object_id') == winner and r.get('stale_labels')
               for r in self.input_records.get(input_id,{}).get('personal_classifier',{}).get('ranking',[])):
            comparison.update(mlp_high=False, mlp_priority=False)
        return comparison

    def voice_confidence_marker(self, input_id, speaker):
        from jshi.voice.identity_comparison import voice_confidence_marker
        return voice_confidence_marker(asdict(speaker), self.candidate_cache.get(input_id, []),
            self.input_records.get(input_id, {}).get('personal_classifier', {}), self.identity_comparison(input_id))

    def identity_display(self,input_id,speaker,certainty=''):
        from jshi.voice.identity_comparison import identity_display
        return identity_display(asdict(speaker),self.identity_comparison(input_id),certainty=certainty,
            classifier=self.input_records.get(input_id,{}).get('personal_classifier',{}),
            original=asdict(self.source_speakers.get(input_id,speaker)))

    def _hold_jev_inputs(self, utterances):
        for u in utterances:
            self.jev_pending_inputs[u.input_id] = u
        while len(self.jev_pending_inputs) > 32 or sum(len(u.text) for u in self.jev_pending_inputs.values()) > 8000:
            self.jev_pending_inputs.pop(next(iter(self.jev_pending_inputs)))

    def _update_jev_continuation(self, utterances, record):
        """Completeness owns retention; control owns actions. Old responses stay compatible."""
        from jshi.voice.entry_queue import remember_fragment
        status = record.get('utterance_complete', 'uncertain')
        linked = record.get('linked_input_ids', {})
        for iid in linked:
            self.jev_pending_inputs.pop(iid, None)
        if record.get('entry_route'):
            pending = set(record.get('pending_refs', []))
            process = set(record.get('process_refs', []))
            if record.get('control') == 'stop':
                self.jev_pending_inputs.clear()
            for n, u in enumerate(utterances, 1):
                if record.get('mode') == 'combined':
                    state = self.input_records.get(u.input_id)
                    if state is not None:
                        # A re-presented fragment has its own ID even while its
                        # person is unknown. Retain it only on an explicit hold.
                        if 'asr_fragment' in state and f'I{n}' not in pending:
                            self.jev_pending_inputs.pop(u.input_id, None)
                        remember_fragment(u, state, record, pending=f'I{n}' in pending, single=len(utterances) == 1)
                if u.input_id in linked:
                    continue
                if f'I{n}' not in pending and f'I{n}' in process:
                    self._consume_jev_inputs((u,))
                elif f'I{n}' not in pending and record.get('route') == 'background':
                    self.jev_pending_inputs.pop(u.input_id, None)
            self._hold_jev_inputs(tuple(u for n, u in enumerate(utterances, 1)
                                        if f'I{n}' in pending and u.input_id not in linked))
            return
        utterances = tuple(u for u in utterances if u.input_id not in linked)
        if record.get('control') == 'stop':
            self.jev_pending_inputs.clear()
        elif record.get('route') == 'wait':
            self._hold_jev_inputs(utterances)
        elif record.get('route') == 'background' or status == 'complete':
            self._consume_jev_inputs(utterances)
        elif status in {'incomplete', 'uncertain'}:
            self._hold_jev_inputs(utterances)

    def _consume_jev_inputs(self, utterances):
        owners = {u.speaker.object_id for u in utterances if u.speaker.method != 'unassigned_audio'}
        self.jev_pending_inputs = {iid:u for iid,u in self.jev_pending_inputs.items()
            if u.speaker.object_id not in owners}

    def _apply_attribution(self, utterances, items, *, persist=True):
        updated = []
        for index, utterance in enumerate(utterances, start=1):
            item = next((it for it in items if it.n == index), None)
            annotated = self.annotations.get(utterance.input_id)
            speaker = annotated if annotated and annotated.method in {'manual_annotation', 'context_score_override'} else utterance.speaker
            if speaker.method == 'visual_scene':
                updated.append(utterance)
                self.annotations[utterance.input_id] = speaker
                continue
            source = self.input_records.get(utterance.input_id, {}).get('transcript') or utterance
            scope = attribution_scope(source)
            if scope and speaker.method not in {'manual_annotation', 'context_score_override', 'user_selected'}:
                if not (scope == 'scene_only' and speaker.method == 'jev_attribution' and speaker.status == 'provisional'
                        and item is None):
                    speaker = replace(self.identities.unassigned, track_id=speaker.track_id)
            score_identity = None if scope else self.identity_comparison(utterance.input_id).get('confirmation')
            score_override = bool(item and item.evidence_relation in {'score_override', 'media_playback'})
            revision = bool(item and item.evidence_relation == 'attribution_revision' and item.attribution_basis)
            prior_speaker = speaker
            if score_identity and not score_override and speaker.method not in {'manual_annotation', 'user_selected', 'self_introduction', 'context_score_override'}:
                profile = self.process.profiles.get(score_identity['object_id'])
                if profile is not None and profile.status != 'rejected':
                    speaker = replace(speaker, object_id=profile.object_id, label=profile.label,
                                      method='score_confirmation', status='recognized')
                    self.environment_scene.feedback(utterance.input_id, speaker.label, speaker.status,
                        '同人三档分数确认：' + score_identity['rule'], '分数确认',
                        self.assign_code(profile.object_id, profile.label))
                    if persist:
                        self.record('voice_attribution', {'input_id': utterance.input_id,
                            'voice_initial': asdict(self.source_speakers.get(utterance.input_id, utterance.speaker)),
                            'final': asdict(speaker), 'pick': self.assign_code(profile.object_id, profile.label),
                            'level': '确定', 'reason': '同人三档分数确认：' + score_identity['rule'],
                            'evidence_relation': 'score_confirmation'})
            if self.local_speakers is not None and hasattr(self.local_speakers, 'review_candidate'):
                code = self.assign_code(speaker.object_id, speaker.label)
                agreement = bool(item and speaker.status == 'recognized' and speaker.method == 'voiceprint_match'
                                 and item.evidence_relation == 'agree' and item.voice_pick == code
                                 and item.semantic_pick == code and item.semantic_reason)
                if agreement:
                    self._sample_job(utterance.input_id, 'voice_candidate_review',
                        lambda iid=utterance.input_id, oid=speaker.object_id:
                        self.local_speakers.review_candidate(iid, oid, agreement=True))
            if (item and item.speaker_pick and speaker.method != "user_selected"
                    and (speaker.method != "manual_annotation" or revision)
                    and (speaker.method != "context_score_override" or revision or score_override and item.attribution_basis)
                    and (speaker.method != 'score_confirmation' or score_override)):
                initial = self.source_speakers.get(utterance.input_id, speaker)
                oid = self.code_owner.get(item.speaker_pick)
                allowed = {r["object_id"] for r in self.candidate_cache.get(utterance.input_id, ())
                    if r.get("source") != "repeated_short_audio" or
                    (item.semantic_pick == item.speaker_pick and item.semantic_reason)}
                validated_pick = item.evidence_relation == 'scene_attribution' or ((score_override or revision) and item.identity_only)
                if validated_pick and item.speaker_reason and oid:
                    allowed.add(oid)  # Entry already validated this pick against this utterance’s candidates.
                allowed.add(speaker.object_id)
                allowed.update(r['object_id'] for r in self.input_records.get(utterance.input_id,{}).get('personal_classifier',{}).get('ranking',[]))
                if (oid in allowed and item.speaker_level in {"确定", "可能"} and
                        (not scope or scope == 'scene_only' and item.speaker_level == '可能')):
                    profile = self.process.profiles.get(oid)
                    if profile is not None and profile.status != 'rejected':
                        repeated = (any(r.get('source') == 'repeated_short_audio' or r.get('repeated_short_audio')
                                        for r in self.candidate_cache.get(utterance.input_id, ()))
                                    or any(r.get('repeated_short_audio') for r in self.input_records.get(
                                        utterance.input_id, {}).get('personal_classifier', {}).get('ranking', ())))
                        confirmed = item.speaker_level == "确定" and (not repeated or bool(item.attribution_basis) or bool(score_identity))
                        speaker = replace(speaker, object_id=oid, label=profile.label,
                            method="jev_attribution", status="recognized" if confirmed else "provisional")
                        if item.speaker_reason:
                            self.environment_scene.feedback(utterance.input_id, speaker.label, speaker.status,
                                item.speaker_reason, '入口判断', item.speaker_pick)
                elif (item.speaker_pick in {"unknown", "new"} and item.speaker_reason
                      and (initial.method == "voiceprint_match" or speaker.method == 'personal_classifier' or score_override or revision)):
                    speaker = replace(speaker, object_id="input:" + utterance.input_id, label="声音归属待定",
                        method="unassigned_audio", status="unknown", confidence=None, voiceprint_id="")
                    self.environment_scene.feedback(utterance.input_id, speaker.label, speaker.status,
                        item.speaker_reason, '入口判断')
                if score_override or revision:
                    speaker = replace(speaker, method='context_score_override')
                if revision and persist:
                    self.process.pending_scene.append_updates(self.subject_id, f'person-revision:{utterance.input_id}:{speaker.object_id}',
                        [{'scope': '本句“' + utterance.text[:70] + '”的发言人',
                          'understanding': '本句人物现判为' + speaker.label + '，程度：' + item.speaker_level,
                          'basis': ('这句先前的归属指向' + prior_speaker.label + '。' + item.speaker_reason +
                                    '。本次引据：' + item.attribution_basis)[:180]}],
                        source='input_attribution',input_ids=(utterance.input_id,),session_id=self.session_id)
                if persist:
                    self.record("voice_attribution", {"input_id": utterance.input_id,
                        "voice_initial": asdict(initial), "final": asdict(speaker),
                        "pick": item.speaker_pick, "level": item.speaker_level,
                        "reason": item.speaker_reason, "voice_pick": item.voice_pick,
                        "evidence_relation": item.evidence_relation, "independent_basis":item.attribution_basis})
            updated.append(replace(utterance, speaker=speaker))
            self.annotations[utterance.input_id] = speaker
            if persist and item and utterance.input_id in self.input_records:
                self.input_records[utterance.input_id]['utterance_judgment'] = {
                    'person': self.code_owner.get(item.speaker_pick), 'certainty': item.speaker_level,
                    'relation': item.evidence_relation, 'reason': item.speaker_reason,
                    'independent_basis': item.attribution_basis,
                }
            if item and item.to_jiangshi == "yes":
                self.interaction_feedback.incoming(utterance.input_id, speaker.object_id, utterance.text,
                    directed=True, received_at_ms=utterance.received_at_ms)
        by_id = {u.input_id: u for u in updated if u.input_id}
        self.scene = deque((by_id.get(u.input_id, u) for u in self.scene), maxlen=24)
        return updated

    def _owner_of_spoken_name(self, utterance, name, confirmed):
        """Attach the name to its own speaker. A matching name never selects a profile."""
        from jshi.recognition.name_sound import similar_spoken_name, spoken_letters
        from jshi.voice.identity import save_reported_name
        source = self.source_speakers.get(utterance.input_id, utterance.speaker)
        if source.status == 'recognized' and source.method in ('voiceprint_match', 'manual_annotation', 'user_selected'):
            if confirmed and source.object_id != confirmed:
                return ''
            confirmed = source.object_id
        if confirmed:
            profile = self.process.profiles.get(confirmed)
            if profile and profile.status != 'rejected':
                if any(similar_spoken_name(spoken_letters(name), spoken_letters(known))
                       for known in (profile.label, *profile.aliases)):
                    return profile.object_id
            return ''
        if self.identities.could_repeat_known_name(name):
            self.identities.acquaintance.record_name_claim(
                self.subject_id, self.session_id, utterance.input_id, name, utterance.text, 'spoken_face_name')
            return ''
        profile = self.process.profiles.get(source.object_id)
        if profile and profile.source == 'voice_anonymous' and profile.status != 'rejected':
            previous = self.identities.acquaintance.context(self.subject_id, profile.object_id).get('reported_name')
            if previous and previous.casefold() != name.casefold():
                return ''
            owner = profile.object_id
        elif not profile and source.method != 'unassigned_audio' and source.object_id.startswith('OBJ-'):
            owner = source.object_id
        else:
            owner = new_object_id()
        save_reported_name(self.process.profiles, self.identities.acquaintance, self.subject_id, owner, name,
                           event_id='face-name:'+utterance.input_id, basis='spoken_face_name',
                           session=self.session_id, input_id=utterance.input_id)
        return owner

    async def _finish_face_question(self, utterance, item, record):
        from jshi.vision.identity_question import VisibleIntroduction
        question = self.face_question
        evidence = self.face_answer_samples.pop(utterance.input_id, None)
        if evidence and isinstance(evidence[0], VisibleIntroduction):
            await self._finish_visible_introduction(evidence[0], utterance, item, record)
            return
        if evidence and evidence[0] is not question:
            return
        samples = evidence[1] if evidence else ()
        start = utterance.recorded_start_at_ms
        if question and time() > question.created + 120:
            self.face_question = None
            self.unplayed_face_questions.pop(question.turn, None)
            return
        if not question or not question.played or not start or start < question.played*1000:
            return
        status = 'unconfirmed' if question.owner or (item and item.face_name_answer) else 'not_requested'
        check = {'face_ref': question.face, 'status': status, 'input_id': utterance.input_id}
        record['spoken_face_check'] = check
        if not samples or not item or item.evidence_relation == 'score_override':
            return
        comparison = self.identity_comparison(utterance.input_id)
        owner = (comparison.get('confirmation') or {}).get('object_id')
        if comparison.get('confirmation_conflict') or comparison.get('state') == 'conflict':
            return
        if (not owner and item.evidence_relation == 'scene_attribution' and item.speaker_level == '确定'
                and item.attribution_basis and utterance.speaker.status == 'recognized'
                and self.code_owner.get(item.speaker_pick) == utterance.speaker.object_id):
            owner = utterance.speaker.object_id
        addressed = item.to_jiangshi == 'yes' or (record.get('interaction') == 'direct'
                    and f'I{item.n}' in record.get('process_refs', ()))
        if not addressed or not all(question.same_encounter(utterance, sample) for _, sample in samples):
            return
        answer = item.face_name_answer
        if not isinstance(answer, dict):
            return
        decision = answer.get('decision')
        if decision:
            check['binding_decision'] = decision
        if decision == 'ask':
            check['question'] = answer['question']
            question.clarification_pending = True
            return
        if decision == 'decline':
            self.face_question = None
            self.last_face_name_question = None
            return
        if decision != 'bind' or not answer.get('name') or not answer.get('basis'):
            return
        if question.owner and owner != question.owner:
            return
        if answer.get('name_source') == 'question':
            # The model interpreted the exchange. Resolve only the person independently
            # attributed to this utterance, and retain the model's cited observation.
            if not owner or utterance.speaker.object_id != owner:
                return
            profile = self.process.profiles.get(owner)
            if not profile or profile.status == 'rejected' or answer['name'].casefold() not in {
                    n.casefold() for n in (profile.label, *profile.aliases)}:
                return
            options = {'resolve_owner': lambda: owner, 'reason': f"{answer['reason']}。{answer['basis']}"}
        else:
            options = {'resolve_owner': lambda: self._owner_of_spoken_name(utterance, answer['name'], owner),
                       'reason': f'当场自报称呼“{answer["name"]}”。{answer["basis"]}。{answer["reason"]}'}
        # Claim the answer before the asynchronous face verification so a retry
        # or another audio item cannot commit the same question twice.
        self.face_question = None
        self.last_face_name_question = None
        try:
            revision = await asyncio.to_thread(self.process.vision.confirm_spoken_face, self.subject_id, question,
                                               *(frame for frame, _ in samples), **options)
            if revision is not None:
                check.update(status='confirmed', name=answer['name'])
                self.record('spoken_face_confirmed', {**check, 'revision': revision, 'frame': question.frame})
        except (ValueError, KeyError) as exc:
            self.process.vision.store.error(self.subject_id, str(exc))

    async def _finish_visible_introduction(self, capture, utterance, item, record):
        """Only the self-reporter's independently attributed utterance may name this face."""
        check = {'face_ref': capture.face, 'input_id': utterance.input_id, 'status': 'unconfirmed'}
        record['spoken_face_check'] = check
        if not item or not isinstance(item.face_name_answer, dict) or utterance.overlap:
            return
        answer = item.face_name_answer
        decision = answer.get('decision')
        if not decision:
            return
        check['binding_decision'] = decision
        if decision == 'ask':
            check['question'] = answer['question']
        if decision != 'bind' or answer.get('name_source') != 'answer':
            return
        if not (item.to_jiangshi == 'yes' or record.get('interaction') == 'direct'
                and f'I{item.n}' in record.get('process_refs', ())):
            return
        speaker = utterance.speaker
        comparison = self.identity_comparison(utterance.input_id)
        if speaker.status != 'recognized' or comparison.get('confirmation_conflict') or comparison.get('state') == 'conflict':
            return
        original = self.source_speakers.get(utterance.input_id, speaker)
        acoustic = (comparison.get('confirmation') or {}).get('object_id')
        if not acoustic and original.status == 'recognized' and original.method in {'voiceprint_match','personal_classifier','manual_annotation'}:
            acoustic = original.object_id
        independent_dialogue = (item.speaker_level == '确定' and item.attribution_basis
                                and item.evidence_relation == 'scene_attribution'
                                and self.code_owner.get(item.speaker_pick) == speaker.object_id)
        if (acoustic and acoustic != speaker.object_id) or not (acoustic or independent_dialogue):
            return
        profile = self.process.profiles.get(speaker.object_id)
        if not profile or profile.status == 'rejected' or profile.source == 'voice_scene':
            return
        try:
            revision = await asyncio.to_thread(self.process.vision.confirm_spoken_face, self.subject_id, capture,
                *capture.frames, resolve_owner=lambda: self._owner_of_spoken_name(utterance, answer['name'], speaker.object_id),
                reason=f'本句主动自报“{answer["name"]}”，同句发言人已归属{profile.label}。{answer["basis"]}。{answer["reason"]}')
        except (ValueError, KeyError) as exc:
            self.process.vision.store.error(self.subject_id, str(exc))
            return
        if revision is not None:
            check.update(status='confirmed', name=answer['name'])
            self.record('spoken_face_confirmed', {**check, 'revision': revision, 'frame': capture.frame,
                                                  'basis': 'visible_self_introduction'})

    async def _introduce_voice_name(self, transcript, evidence, claimed, answer=''):
        evidence, binding_note = await asyncio.to_thread(self.identities.introduce, transcript.track_id, claimed,
            basis='name_answer' if answer else 'explicit_self_introduction',
            cluster_id=transcript.speaker_cluster_id, uncertain=transcript.identity_uncertain,
            input_id=transcript.input_id, original_text=transcript.text, speaker=evidence)
        claim = self.identities.acquaintance.name_claim(self.subject_id, self.session_id, transcript.input_id)
        accept_voice_name = not claim or claim['certainty'] == 'confirmed'
        if accept_voice_name and evidence.status == "introduced" and self.local_speakers is not None:
            learned = self.local_speakers.bind(transcript.track_id, evidence.object_id)
            if not learned and transcript.speaker_cluster_id and not transcript.identity_uncertain:
                learned = self.local_speakers.bind(transcript.speaker_cluster_id, evidence.object_id)
            if not learned and answer:
                cluster = next((c for c, e in self.identities.clusters.items() if e.object_id == evidence.object_id), '')
                if cluster:
                    learned = self.local_speakers.bind(cluster, evidence.object_id)
            binding_note += (" 声纹特征已保存。" if learned else " 样本不足，声纹尚未保存。")
        if accept_voice_name and evidence.status == 'introduced' and self.local_speakers is not None:
            for old_id, linked in list(self.identities.associations.items()):
                old = self.process.profiles.get(old_id)
                if linked.object_id == evidence.object_id and old_id != evidence.object_id and old and old.label.startswith('未命名访客'):
                    self.local_speakers.forget(old_id)
            self.local_speakers.confirm(evidence.object_id)
        if (accept_voice_name and self.local_speakers is not None and evidence.method != 'unassigned_audio'
                and self.process.profiles.get(evidence.object_id) is not None):
            # Retain the already associated voice; naming does not add
            # unverified audio or merge any same-named registration.
            self.local_speakers.confirm(evidence.object_id)
        if evidence.status == "introduced":
            self.attention.engage((evidence.object_id,))
        await self.emit("identity", **asdict(evidence), detail=binding_note)
        return evidence

    async def _publish_attribution(self, utterances, items, record):
        """Update existing input rows after final entry attribution, including failures."""
        self._settle_early_recipient(utterances, record)
        marks = {item.n: item for item in items}
        for n, u in enumerate(utterances, 1):
            item = marks.get(n)
            if item and item.to_jiangshi == 'yes' and u.speaker.method != 'visual_scene':
                await asyncio.to_thread(self.note_address, u.speaker, u.text, u.input_id, addressed=True)
            completed = bool(record.get("judged") and item and item.speaker_pick)
            row = self.input_records.get(u.input_id, {})
            pending = row.pop('pending_voice_name', None)
            if (pending and completed and item.evidence_relation != 'media_playback'
                    and not (record.get('stale_causes') or record.get('model_error') or record.get('routing_error')
                             or record.get('timed_out') or row.get('superseded_by') or self.closed)
                    and row['input_generation'] == self.input_generation):
                transcript, original, name = pending
                if (row.get('transcript') == transcript and u.text == transcript.text
                        and self.annotations.get(u.input_id) == u.speaker == original):
                    named = await self._introduce_voice_name(transcript, original, name)
                    if self.annotations.get(u.input_id) == original:
                        self.annotations[u.input_id] = named
                        u = replace(u, speaker=named)
                        self.scene = deque((u if v.input_id == u.input_id else v for v in self.scene), maxlen=24)
            if row.get('has_name_claim') and (
                    completed or u.speaker.method in {'score_confirmation', 'manual_annotation', 'user_selected'}):
                witness = ''
                if u.speaker.method == 'score_confirmation' and not u.overlap:
                    confirmation = self.identity_comparison(u.input_id).get('confirmation') or {}
                    if confirmation.get('object_id') == u.speaker.object_id:
                        witness = confirmation.get('rule', '')
                elif (completed and not u.overlap and item.speaker_level == '确定' and item.attribution_basis
                      and self.code_owner.get(item.speaker_pick) == u.speaker.object_id):
                    witness = item.attribution_basis
                await asyncio.to_thread(self.identities.attribute_name_claim, u.input_id, u.speaker, independent_basis=witness)
            if '的' in u.text and not u.overlap and u.speaker.status == 'recognized':
                from jshi.voice.name_spelling import confirm_spelling
                direct = bool(completed and (item.to_jiangshi == 'yes' or record.get('interaction') == 'direct'
                                             and f'I{n}' in record.get('process_refs', ())))
                confirmed = await asyncio.to_thread(confirm_spelling, self.identities.acquaintance, self.subject_id, self.session_id,
                                             u.input_id, u.speaker.object_id, u.text, direct=direct,
                                             label=u.speaker.label, review_name=lambda name:
                                                 self.identities.review_name(self.process.profiles.get(u.speaker.object_id), name, u.input_id))
                if confirmed and u.input_id in self.input_records:
                    self.input_records[u.input_id]['has_name_claim'] = True
            await self._finish_face_question(u, item if completed else None, record)
            display=self.identity_display(u.input_id,u.speaker,item.speaker_level if completed else '')
            await self._archive_update(u.input_id,identity_display=display,jev_final={
                'speaker':asdict(u.speaker),'certainty':item.speaker_level if completed else '',
                'reason':item.speaker_reason if completed else record.get('reason','')})
            await self.emit("identity_final", input_id=u.input_id, speaker=asdict(u.speaker),
                identity_display=display,
                voice_initial=asdict(self.source_speakers.get(u.input_id, u.speaker)),
                jev_status="completed" if completed else "failed",
                certainty=item.speaker_level if completed else "",
                reason=(item.speaker_reason or item.reason) if completed else record.get("model_error") or record.get("reason", "未能初判"))

    def _sample_job(self, input_id, event_type, work):
        """A bounded serial worker keeps sampling and review outside entry latency."""
        if self.closed or len(self.sample_jobs) >= 32:
            return 'queue_limit'
        future = asyncio.get_running_loop().run_in_executor(self.sample_executor, work)
        self.sample_jobs.add(future)
        def completed(done):
            self.sample_jobs.discard(done)
            try:
                status = done.result()
                if not self.closed:
                    row = self.input_records.get(input_id)
                    if row is not None:
                        row['voice_candidate_status'] = status
                    self.record(event_type, {'input_id': input_id, 'status': status})
            except BaseException as exc:
                if not self.closed:
                    self.record('voice_candidate_error', {'input_id': input_id, 'error': str(exc)[:160]})
        future.add_done_callback(completed)
        return 'queued'

    def _single_jev_context(self, delivery, context, utterances, cutoff):
        """Already available scene and portraits for the legacy fallback only."""
        result = {**{k:v for k,v in delivery.items() if k != 'jev_scene'}, 'scene':context}
        scene, budget = [], 2000
        for block in reversed(self.process.zone_store.blocks(self.subject_id)):
            if block.at and block.at.timestamp() * 1000 > cutoff:
                continue
            if len(block.text) > budget:
                continue
            scene.append({'text':block.text, 'at':block.at.timestamp()*1000 if block.at else None,
                          'origin':block.origin})
            budget -= len(block.text)
            if len(scene) == 8:
                break
        result['main_scene'] = list(reversed(scene))
        ids = tuple(u.speaker.object_id for u in utterances)
        portraits = self.direct_replies.portraits(self.subject_id, ids, cutoff_ms=cutoff)
        result['person_portraits'] = [{'p':self.assign_code(oid, self.code_labels.get(oid, '')),
            'candidate_only':True, **row} for oid,row in portraits.items()]
        trigger = self.input_records.get(utterances[-1].input_id, {}).get('collection_trigger', '') if utterances else ''
        result['collection'] = {'trigger':trigger,
            'expression_complete':None if trigger in {'', 'ready'} else trigger == 'pause',
            'chars':sum(ch.isalnum() for u in utterances for ch in u.text)}
        return result

    def _shared_scene_revision(self):
        return self.process.pending_scene.shared_revision(self.subject_id,
            since_ms=self.session_started_at_ms - 300000)

    def _sync_scene_updates(self):
        # Only a recent window is loaded when a connection starts. Subsequent
        # updates remain available for its lifetime, even after main writes.
        events = self.process.pending_scene.shared_events(
            self.subject_id, since_ms=self.session_started_at_ms - 300000)
        self.jev_scene_store.sync_shared_events(events)
        return tuple(event['id'] for event in events)

    @input_stage('speaker_audio_prepare')
    async def _prepare_speaker_audio(self, batch):
        """Replace a mixed batch only after all independent sources are ready."""
        if self.sample_source is None or any(t.input_id in self.annotations for t in batch):
            return batch
        try:
            prepared = await self.audio_preparer.prepare(batch, self.sample_source)
        except Exception as exc:
            self.record('voice_source_preparation', {'status':'fallback', 'detail':str(exc),
                'input_ids':[t.input_id for t in batch]})
            await self.emit('notice', text='声音分离未完成，保留原始发言：'+str(exc))
            from jshi.voice.sources import original_sources
            prepared = original_sources(batch)
        if all(kind != 'separated' for _, _, kind in prepared):
            output = []
            for t, pcm, kind in prepared:
                t = replace(t, audio_kind=kind)
                row = self.input_records.get(t.input_id)
                if row is not None:
                    row.update(transcript=t, audio_kind=kind)
                output.append(t)
            return output
        parents = [t.input_id for t in batch]
        base = dict(self.input_records.get(parents[0], {}))
        output = []
        for t, pcm, kind in prepared:
            iid = uuid4().hex
            t = replace(t, input_id=iid, audio_kind=kind)
            if self.local_speakers is not None:
                if self.candidate_future is None or self.candidate_future.done():
                    from functools import partial
                    self.candidate_future = asyncio.get_running_loop().run_in_executor(
                        self.candidate_executor, partial(self.sample_source.match, t, self.local_speakers, pcm=pcm))
                    self.candidate_future.add_done_callback(lambda f:f.exception() if not f.cancelled() else None)
                    try:
                        t = await asyncio.wait_for(asyncio.shield(self.candidate_future), self.candidate_timeout_s)
                    except Exception:
                        t = replace(t, identity_uncertain=True)
            self.input_records[iid] = {**{k:base[k] for k in ('at','received_at_ms','gap_before','asr_lag_ms') if k in base},
                'transcript':t, 'pcm':pcm, 'audio_kind':kind, 'source_inputs':parents}
            self.sample_bytes += len(pcm)
            archive = getattr(self.sample_source, 'archive', None)
            if archive:
                try:
                    capture = 'source-'+iid
                    await asyncio.to_thread(archive.append, capture, t.start_ms*32, pcm)
                    await asyncio.to_thread(archive.save_input, iid, capture, asdict(t), pcm=pcm,
                        received_at_ms=base.get('received_at_ms'))
                    await self._archive_update(iid, source_inputs=parents, audio_kind=kind,
                        original_capture=self.sample_source.capture_id)
                    self.input_records[iid]['audio_saved'] = True
                except Exception:
                    logging.getLogger(__name__).exception('Extracted source archive failed')
            output.append(t)
        for t in batch:
            row = self.input_records.get(t.input_id)
            if row is not None:
                row['superseded_by'] = [u.input_id for u in output]
                await self._archive_update(t.input_id, separated_inputs=row['superseded_by'])
        self.record('voice_source_preparation', {'status':'separated', 'input_ids':parents,
            'outputs':[t.input_id for t in output], 'speakers':len({t.track_id for t in output})})
        return output

    async def _work(self) -> None:
        while True:
            transcript = self.input_carry if self.input_carry is not None else await self.queue.get()
            self.input_carry = None
            collect_at_ms = time()*1000
            generation = self.input_generation
            if getattr(transcript, 'input_id', None):
                self.stamp_pipeline(transcript.input_id, collect_at_ms=collect_at_ms)
            worker_started = monotonic()
            batch = [transcript]
            queued_count = None
            collection_trigger = 'capacity'
            try:
                await self.emit('flow_phase', lane='input', stage='collect')
                # Drain only material already available. Never wait for a later
                # transcript, punctuation, character count or a text-idle timer.
                # An in-flight accept_batch only finishes recording an ASR batch
                # whose complete results have already arrived.
                async with self.accepting_batch:
                    if generation != self.input_generation:
                        continue
                    while not self.queue.empty() and len(batch) < 64:
                        batch.append(self.queue.get_nowait())
                active_control = self._response_in_progress() or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}
                collection_trigger = 'active_control' if active_control else 'ready'
                expression_complete = False if active_control else None
                queued_count = len(batch)
                for item in batch:
                    self.stamp_pipeline(item.input_id, collect_at_ms=collect_at_ms)
                batch.sort(key=lambda t: (t.start_ms, t.end_ms))
                if collection_trigger != 'active_control':
                    batch = await self._prepare_speaker_audio(batch)
                group_ready = monotonic()
                current = []
                from jshi.voice.jev import explicit_name
                for transcript in batch:
                    if generation != self.input_generation:
                        break
                    input_record = self.input_records.get(transcript.input_id, {})
                    if input_record.get('superseded_by'):
                        continue
                    transcript = input_record.get('transcript', transcript)
                    report_safely(self.record, 'voice_input_stage', {'stage': 'input_worker_started',
                        'input_ids': [transcript.input_id],
                        'received_to_worker_ms': round((monotonic()-input_record['at'])*1000, 3)})
                    input_record["group_ready_at"] = group_ready
                    input_record['collection_trigger'] = collection_trigger
                    input_record["worker_started_at"] = max(worker_started, input_record.get("at", worker_started))
                    identity_started = monotonic()
                    prior_cluster = self.identities.clusters.get(transcript.speaker_cluster_id) if transcript.speaker_cluster_id else None
                    with stage(self.record, 'resolve_speaker', input_ids=[transcript.input_id]):
                        evidence = self.resolve_speaker(transcript)
                    self.source_speakers[transcript.input_id] = evidence
                    if (prior_cluster and prior_cluster.object_id != evidence.object_id
                            and evidence.method == 'voiceprint_match' and evidence.status == 'recognized'
                            and transcript.voiceprint_id and transcript.voiceprint_id == evidence.voiceprint_id
                            and not transcript.overlap and not transcript.identity_uncertain):
                        old_profile=self.process.profiles.get(prior_cluster.object_id)
                        if old_profile and old_profile.source=='voice_anonymous':
                            related=[iid for iid,src in self.source_speakers.items()
                                if src.object_id==prior_cluster.object_id
                                and self.input_records.get(iid,{}).get('transcript') is not None
                                and self.input_records[iid]['transcript'].speaker_cluster_id==transcript.speaker_cluster_id
                                and not self.input_records[iid]['transcript'].overlap]
                            if related:
                                self.link_selected_inputs(related,evidence.object_id,basis='verified_voice',
                                    voice_trigger={'input_id':transcript.input_id, 'target_person':evidence.object_id,
                                                   'method':evidence.method, 'confidence':evidence.confidence})

                    # Start personal classifier without blocking the first on-screen text.
                    evidence = await self.personal_identity(transcript, evidence, wait=False)
                    received = self.input_records.get(transcript.input_id, {}).get('received_at_ms')
                    origin = self.sample_source.started_at_ms if self.sample_source else None
                    utterance = SceneUtterance(transcript.text, evidence, transcript.start_ms, transcript.end_ms, transcript.overlap, transcript.input_id,
                        origin + transcript.start_ms if origin is not None else None,
                        origin + transcript.end_ms if origin is not None else None, received, transcript.identity_note)
                    from jshi.voice.latency import public_timing
                    input_record['text_sent_mono'] = monotonic()
                    input_record.setdefault('asr_timing', {})['_text_sent_mono'] = input_record['text_sent_mono']
                    input_record['asr_timing'].setdefault('_asr_return_mono', input_record['at'])
                    self.stamp_pipeline(transcript.input_id, text_sent_at_ms=time()*1000)
                    # Show text first; identity and candidates refine the same row afterwards.
                    await self.emit("timeline", **asdict(utterance), voiceprint_candidates=[],
                                    voice_latency=public_timing(input_record['asr_timing']),
                                    pipeline=dict(input_record.get('pipeline') or {}),
                                    identity_display=self.identity_display(transcript.input_id,evidence),
                                    audio_saved=input_record.get('audio_saved',False),
                                    identity_comparison=self.identity_comparison(transcript.input_id),
                                    personal_prediction=self.personal_prediction_view(input_record))
                    latency = await self.save_voice_latency(transcript.input_id, 'text_sent')
                    if not input_record.get('display_acknowledged'):
                        await self._archive_update(transcript.input_id, voice_latency=latency)
                    # Both evidence lanes begin before either is awaited. Keep
                    # voiceprint results even when MLP later recognizes someone.
                    candidate_started = monotonic()
                    if collection_trigger == 'active_control':
                        found, candidate_status = await self.rank_candidates(transcript, evidence, existing_only=True)
                        evidence = await self.personal_identity(transcript, evidence, wait=False)
                    else:
                        evidence, candidate_result = await asyncio.gather(
                            self.personal_identity(transcript, evidence),
                            self.rank_candidates(transcript, evidence))
                        found, candidate_status = candidate_result
                    input_record['candidate_ms'] = round((monotonic()-candidate_started)*1000)
                    answer = self.identities.name_answer(evidence, transcript.text) if not transcript.overlap else ''
                    claimed = (explicit_name(transcript.text) or answer) if not transcript.overlap else ""
                    if self.identities.acquaintance is not None and evidence.method not in {'unassigned_audio','visual_scene','voice_scene'}:
                        with stage(self.record, 'acquaintance_observe', input_ids=[transcript.input_id]):
                            self.identities.acquaintance.observe_text(self.subject_id,evidence.object_id,transcript.input_id,
                                transcript.text,session=self.session_id,encounter=False)

                    remembered = False
                    if self.local_speakers is not None and evidence.method == 'anonymous_voice_cluster':
                        remembered = await asyncio.to_thread(self.local_speakers.remember_anonymous,
                            transcript.speaker_cluster_id or transcript.track_id, evidence.object_id)
                    if claimed:
                        input_record['has_name_claim'] = True
                        if (not answer and evidence.status == 'unknown'
                                and evidence.method in {'anonymous_voice_cluster', 'unidentified'}
                                and evidence.label.startswith(('未命名访客', '未命名的说话人'))
                                and isinstance(self.jev, VoiceJEV) and self.jev.model is not None
                                and self.jev.mode in {'split', 'combined'}):
                            # Keep the original utterance for JEV. A TV presenter
                            # can introduce themselves without being a local guest.
                            input_record['pending_voice_name'] = (transcript, evidence, claimed)
                        else:
                            evidence = await self._introduce_voice_name(transcript, evidence, claimed, answer)
                    if remembered and evidence.label.startswith('未命名访客') and evidence.object_id not in self.remembered_voices:
                        self.remembered_voices.add(evidence.object_id)
                        await self.emit('notice', text=f'{evidence.label} 是内部名，还不知道姓名。声音已暂存；得知称呼后，会记在同一个人下面。')
                    utterance = replace(utterance, speaker=evidence)
                    await asyncio.to_thread(self._note_input_names, evidence, transcript.text, transcript.input_id)
                    input_record["identity_ms"] = round((monotonic() - identity_started) * 1000)
                    pcm = (self.input_records.get(transcript.input_id) or {}).get("pcm")
                    if self.local_speakers is not None and hasattr(self.local_speakers, 'collect_candidate'):
                        actor = evidence.object_id if evidence.method != 'unassigned_audio' else 'input:' + transcript.input_id
                        input_record['voice_candidate_status'] = self._sample_job(transcript.input_id, 'voice_candidate_collected',
                            lambda pcm=pcm, t=transcript, actor=actor: self.local_speakers.collect_candidate(pcm, t.input_id,
                                actor, self.session_id, overlap=t.overlap, start_ms=t.start_ms, end_ms=t.end_ms))
                    personal = input_record.get('personal_classifier', {})
                    if personal.get('ranking') and not personal.get('matched'):
                        # Preserve both sources; their scores are not ranked against one another.
                        found = [*found, *[{key: row[key] for key in ('object_id', 'label', 'score', 'source')}
                                          for row in personal['ranking'][:3]
                                          if row.get('verified') is not False
                                          and row['object_id'] not in {r['object_id'] for r in found}]]
                    input_record["candidate_status"] = candidate_status
                    if input_record.get('short_voice_hint'):
                        try:
                            note = json.loads(utterance.identity_note or '{}')
                        except ValueError:
                            note = {'reason': utterance.identity_note}
                        utterance = replace(utterance, identity_note=json.dumps(
                            {**note, 'short_voice_hint': input_record['short_voice_hint']}, ensure_ascii=False))
                    if not found and transcript.end_ms - transcript.start_ms < 1500:
                        seen = []
                        for old in reversed(self.scene):
                            if old.speaker.method in {"unassigned_audio", "voice_scene"} or not old.speaker.object_id:
                                continue
                            if old.speaker.object_id not in {oid for oid, _ in seen}:
                                seen.append((old.speaker.object_id, old.speaker.label))
                            if len(seen) >= 3:
                                break
                        found = [{"object_id": oid, "label": label, "score": None, "source": "recent"} for oid, label in seen]
                    self.candidate_cache[transcript.input_id] = found
                    profile = self.process.profiles.get(evidence.object_id)
                    if profile and profile.source == 'voice_anonymous' and evidence.method in {'anonymous_voice_cluster', 'voice_continuity'}:
                        self.candidate_cache[transcript.input_id] = [{"object_id": evidence.object_id, "label": evidence.label,
                            "score": None, "source": "temporary_voice"}, *[row for row in found if row["object_id"] != evidence.object_id]]
                    self.scene.append(utterance)
                    self.environment_scene.observe(utterance, self.sound_code(utterance), self.assign_code)
                    if evidence.status == "unknown":
                        saved = self.unknown_inputs.append(utterance.input_id,
                            "input:" + utterance.input_id if evidence.method == "unassigned_audio" else evidence.object_id,
                            transcript.text, self.session_id, transcript.start_ms, transcript.end_ms)
                        if not saved:
                            await self.emit("notice", text="未知人物暂存已达到500MB上限；本轮交往仍继续保留，暂不增加独立历史。")
                    utterance = self._latest_utterances([utterance])
                    if not utterance:
                        continue
                    utterance = utterance[0]
                    current.append(utterance)
                    self.last_track = transcript.track_id
                    # Publish separately from identity: even a very weak first place can
                    # preselect a training label, without confirming the speaker.
                    ui_candidates = [{**row, 'source': row.get('source', 'voiceprint')} for row in found if row.get('source', 'voiceprint') in
                                     {'voiceprint', 'voiceprint_match', 'repeated_short_audio'}
                                     and isinstance(row.get('score'), (int, float))]
                    await self._archive_update(transcript.input_id,speaker=asdict(evidence),
                        identity_display=self.identity_display(transcript.input_id,evidence),
                        voiceprint_candidates=ui_candidates,identity_note=utterance.identity_note,
                        identity_comparison=self.identity_comparison(transcript.input_id),
                        classifier_result=self.personal_prediction_view(input_record),
                        voiceprint_check={'status': candidate_status, 'elapsed_ms': input_record['candidate_ms'],
                            'short_repeat': {k:v for k,v in input_record.get('short_voice_hint', {}).items() if k != 'candidates'}})
                    await self.emit("voiceprint_candidates", input_id=transcript.input_id,
                                    candidates=ui_candidates, identity_note=utterance.identity_note,
                                    voiceprint_check={'status': candidate_status, 'elapsed_ms': input_record['candidate_ms']})
                    if self.personal_speakers is not None:
                        job = self.personal_speakers.collect_original(input_record.get('pcm'), transcript,
                            self.source_speakers[transcript.input_id], self.session_id, self.local_speakers,
                            candidates=ui_candidates)
                        if job:
                            task = asyncio.create_task(self._publish_personal_auto(transcript.input_id, job))
                            self.background_tasks.add(task)
                            task.add_done_callback(self.background_tasks.discard)
                    await self.emit("speaker", **asdict(evidence), jev_status="pending")
                if generation != self.input_generation:
                    continue
                # Until publication finishes, this worker owns the first judgment.
                # A revision during archive/UI I/O updates the source in place.
                current = self._latest_utterances(current)
                if current:
                    kept = self._retain_repeated_requests(current)
                    repeated = [u.input_id for u in current if u not in kept]
                    if repeated:
                        for iid in repeated:
                            self.input_records[iid]['processing_started'] = True
                        await self.settle_slow_work(repeated, {}, clear_missing=True)
                    current = self._latest_utterances(kept) if repeated else kept
                if current and generation == self.input_generation:
                    # Display never waits for the previous group's entry judgment.
                    # Queue unfinished-task accounting still completes after judgment
                    # so existing tests can await queue.join(); accept backpressure
                    # only waits for free display slots, not for that join.
                    for u in current:
                        self.input_records[u.input_id]['processing_started'] = True
                        report_safely(self.record, 'voice_input_stage', {
                            'stage': 'jev_input_queued', 'input_ids': [u.input_id]})
                    self.judge_pending.append({'current':current, 'track_id':transcript.track_id,
                        'expression_complete':expression_complete, 'collection_trigger':collection_trigger,
                        'queued':queued_count, 'queued_at':monotonic()})
                    queued_count = 0
                    self.judge_ready.set()
                    self.entry_scheduler.notify(current)
            except Exception as exc:
                await self.emit("notice", input_ids=[t.input_id for t in batch], device_notice=True, text=f"语音轮次失败：{type(exc).__name__}：{exc}")
            finally:
                if generation != self.input_generation and queued_count != 0:
                    for row in batch:
                        self._save_stopped_input(row)
                for _ in range(queued_count if queued_count is not None else len(batch)):
                    self.queue.task_done()
                self._refresh_input_idle()

    def _refresh_input_idle(self):
        if (self.queue.empty() and self.input_carry is None
                and not self.judge_pending and not self.judging):
            self.input_idle.set()

    def _take_judge_group(self):
        from jshi.voice.entry_queue import take_group
        names = ['匠石']
        if hasattr(self.process.profiles, 'all_terms'):
            try:
                names.extend(self.process.profiles.all_terms('calls_subject'))
            except (sqlite3.Error, OSError):
                logging.getLogger(__name__).warning('Optional address lookup failed', exc_info=True)
        # Commit the dequeue only after grouping succeeds. On failure the worker
        # can still process the oldest original group without losing task counts.
        pending = self.judge_pending.copy()
        group = take_group(pending, names=names)
        # Keep unanswered handoffs with their original words. Once an answer
        # starts playing it must not be added to the next group for a replay.
        current_ids = {u.input_id for u in group['current']}
        starts = [u.recorded_start_at_ms for u in group['current'] if u.recorded_start_at_ms]
        unresolved = [u for iid, u in self.unsettled_work_inputs.items() if iid not in current_ids
                      and not self._handoff_already_handled(iid)
                      and not (starts and u.recorded_end_at_ms and min(starts) - u.recorded_end_at_ms > 30000)]
        retry = unresolved[:max(0, 6 - len(group['current']))]
        if retry:
            self.slow_work.begin_review([u.input_id for u in retry], force=True)
            group['current'] = [*retry, *group['current']]
        report_safely(self.record, 'voice_entry_queue', {'input_ids': [u.input_id for u in group['current']],
            'queued_groups': len(pending), 'wait_ms': round((monotonic()-group.get('queued_at', monotonic()))*1000)})
        for u in group['current']:
            queued = group['queued_at_by_input'].get(u.input_id)
            report_safely(self.record, 'voice_input_stage', {'stage': 'jev_input_dequeued',
                'input_ids': [u.input_id],
                'queue_wait_ms': round((monotonic()-queued)*1000, 3) if queued is not None else None})
        self.judge_pending.clear()
        self.judge_pending.extend(pending)
        return group

    def _handoff_already_handled(self, iid):
        state = self.input_records.get(iid, {})
        if state.get('answered') or state.get('superseded_by') or state.get('answer_reused_from'):
            return True
        return any(iid in ids and (reply := self.reply_records.get(key))
                   and (reply.started_at_ms is not None or reply.completed) and not self._is_waiting_ack(key)
                   for key, ids in getattr(self, 'reply_input_ids', {}).items())

    def _requeue_unsettled_speech(self, current, group, record, input_epoch):
        # A handoff can time out *after* the entry chose to answer. In this case
        # timed_out is false and failure_stage identifies the failed sub-request.
        timeout = (record.get('failure_kind') == 'timeout' and record.get('failure_stage') == 'voice_jev_handoff'
                   and record.get('reviewed_work') and record.get('judged')
                   and record.get('interaction') == 'direct' and record.get('action') == 'respond'
                   and record.get('route') == 'main' and record.get('control') in {'keep', 'redirect'})
        if (self.closed or input_epoch != self.epoch or self.judge_pending
                or record.get('stale_causes') or record.get('fast_expression_handled')
                or record.get('played_early_reply_id') or record.get('control') == 'stop'
                or not (timeout or 'work_handoff' in record.get('stale_retry_of', ()))):
            return
        retry = []
        for u in current:
            state = self.input_records.get(u.input_id)
            if (state is None or not u.recorded_end_at_ms or u.input_id not in self.unsettled_work_inputs
                    or self._handoff_already_handled(u.input_id)):
                continue
            version = state.get('revision_version', 0)
            if state.get('handoff_recovery_version') != version:
                state['handoff_recovery_version'] = version
                retry.append(u)
        if retry:
            self.slow_work.begin_review([u.input_id for u in retry], force=True)
            self.judge_pending.append({**group, 'current':retry, 'queued':0, 'queued_at':monotonic(),
                'queued_at_by_input':{}, 'collection_trigger':'handoff_recheck'})
            self.judge_ready.set()

    def _schedule_continuation_check(self, current, record, *, delay=None):
        """One quiet-gap review of the same ASR evidence, never a synthetic user turn."""
        if (record.get('route') != 'wait' or record.get('interaction') != 'direct'
                or not record.get('judged') or record.get('timed_out') or record.get('failure_kind')
                or record.get('work_error') or record.get('stale_causes')
                or record.get('collection_trigger') == 'silence_recheck'):
            return
        last = current[-1]
        if (last.input_id not in self.jev_pending_inputs or last.overlap
                or last.input_id not in self.input_records or last.speaker.method == 'user_selected'):
            return
        if delay is None:
            # Count the quiet interval already spent collecting and judging
            # this input. Use the latest revision's local clock, not the
            # timestamp on an earlier ASR fragment or a remote device.
            received = max(self.last_input_at, self.input_records[last.input_id].get('at') or 0.)
            elapsed = max(0., monotonic() - received) if received else 0.
            delay = max(.08, 1.2 - elapsed)
        version = (self.input_generation, self.epoch, self.last_input_at)
        if self.continuation_check:
            self.continuation_check.cancel()

        async def check():
            await asyncio.sleep(delay)
            # With no extra grace the just-completed batch may still be
            # flushing its playback receipts. A new input cancels this task.
            if not self.input_idle.is_set() and self.judging and not self.judge_pending:
                try:
                    await asyncio.wait_for(self.input_idle.wait(), timeout=1.2)
                except TimeoutError:
                    return
            if (self.closed or self.output_disconnected or self.speech_active()
                    or not self.input_idle.is_set() or self.judge_pending or self.judging
                    or version != (self.input_generation, self.epoch, self.last_input_at)
                    or last.input_id not in self.jev_pending_inputs):
                return
            # Preserve individual timestamps and attribution. Only contiguous speech
            # of this speaker may re-enter the active batch with the final clause.
            batch = [last]
            for u in reversed(tuple(self.jev_pending_inputs.values())):
                if u.input_id == last.input_id:
                    continue
                if (len(batch) >= 6 or u.overlap or not last.speaker.object_id
                        or u.speaker.object_id != last.speaker.object_id
                        or not 0 <= batch[0].start_ms - u.end_ms <= 2000
                        or sum(len(line.text) for line in batch) + len(u.text) > 1200):
                    break
                batch.insert(0, u)
            batch = self._latest_utterances(batch)
            if not batch or batch[-1].input_id != last.input_id:
                return
            ids = [u.input_id for u in batch]
            if any(self.input_records.get(i, {}).get('answered') for i in ids):
                return
            self.slow_work.begin_review(ids, force=True)
            self.input_records[last.input_id]['collection_trigger'] = 'pause'
            self.input_idle.clear()
            self.judge_pending.append({'current':batch, 'track_id':last.speaker.track_id,
                'queued':0, 'queued_at':monotonic(), 'expression_complete':True,
                'collection_trigger':'silence_recheck'})
            self.record('voice_continuation_recheck', {'input_ids':ids, 'wait_s':delay,
                'silence_s':max(0., monotonic() - self.last_input_at) if self.last_input_at else None})
            self.judge_ready.set()

        self.continuation_check = self._background(check())

    async def _flush_after_batch(self):
        try:
            await self.flush_slow_work()
        except Exception:
            logging.getLogger(__name__).exception('Could not flush pending voice work')

    async def _judge_work(self) -> None:
        while True:
            await self.judge_ready.wait()
            if not self.judge_pending:
                self.judge_ready.clear()
                continue
            self.judging += 1
            generation = self.input_generation
            group, current = None, ()
            try:
                try:
                    group = self._take_judge_group()
                except Exception:
                    logging.getLogger(__name__).exception('Voice grouping failed, processing oldest batch')
                    group = self.judge_pending.popleft()
                current = group['current']
                expression_complete = group['expression_complete']
                collection_trigger = group['collection_trigger']
                feedback_revision = self.feedback.revision
                input_epoch = self.epoch
                current = self._latest_utterances(current)
                if collection_trigger == 'revision':
                    from jshi.voice.transcripts import equivalent_input_revision
                    duplicate = [u for u in current
                        if (previous := self.input_records.get(u.input_id, {}).get('last_judged_revision_text')) is not None
                        and self.input_records[u.input_id].get('last_judged_revision_version')
                            == self.input_records[u.input_id].get('revision_version', 0)
                        and equivalent_input_revision(previous, u.text)]
                    if duplicate:
                        self.record('voice_revision_already_judged', {
                            'input_ids': [u.input_id for u in duplicate],
                            'reason': 'earlier_entry_used_current_revision'})
                        current = [u for u in current if u not in duplicate]
                if not current:
                    continue
                prefix = []
                if (collection_trigger == 'ready' and getattr(self.jev, 'mode', '') == 'combined'
                        and current[0].input_id not in self.unsettled_work_inputs):
                    from jshi.voice.entry_queue import continuation_prefix, compatible_speakers
                    prefix = continuation_prefix(current, self.scene, self.input_records,
                        self._handoff_already_handled, self.played_history[-1].get('at') if self.played_history else None)
                    if prefix:
                        current = [*prefix, *current]
                evidence = current[-1].speaker
                busy = self._response_in_progress()
                active = busy or self.delivery.snapshot().get("state") in {"playing", "paused", "queued"}
                judged_sources = tuple(current)
                judged_versions = {u.input_id: self.input_records.get(u.input_id, {}).get('revision_version', 0)
                                   for u in current}
                # Keep original text, independent identities and audio references
                # when reading an ASR fragment without its premature full stop.
                continuation_ids = {u.input_id for u in prefix}
                reading = [replace(u, text=u.text.removesuffix('。')) if u.input_id in continuation_ids else u
                           for u in current] if prefix else current
                judged = await self.entry_scheduler.run(current,
                    lambda: self._judge(reading, evidence, any(u.overlap for u in current)))
                work_task = self.entry_scheduler.work_task
                if work_task and not work_task.done() and self.entry_scheduler.applies():
                    # Its effect on old work must land before this batch is queued.
                    await asyncio.shield(work_task)
                if self._epoch_current(input_epoch, {u.input_id for u in current}):
                    input_epoch = self.epoch
                effect = self.entry_scheduler.take_effect()
                if generation != self.input_generation:
                    continue
                if effect and effect.grade == 'restart':
                    self.premise_changed = True
                elif effect and effect.kind == 'reapprove':
                    self.premise_changed = False
                if effect and effect.kind == 'cancel':
                    await self.apply_schedule_effect(effect)
                    continue
                if effect and effect.kind == 'capped':
                    self.entry_scheduler.deferred_group = {**group, 'queued': 0}
                    continue
                if effect and effect.resume:
                    await self.apply_schedule_effect(effect)
                if generation != self.input_generation:
                    continue
                if judged is None:
                    # Transfer queue accounting along with the original speech.
                    # The latest input may supersede some rows; existing source checks remove those.
                    self.judge_pending.appendleft(group)
                    group = {**group, 'queued': 0}
                    self.judge_ready.set()
                    continue
                decision, record, items = judged
                if input_epoch != self.epoch and record.get("applied_epoch") != self.epoch:
                    continue  # A newer control invalidated this batch.
                if record.get('judged') and not record.get('stale_causes') and not record.get('model_error'):
                    for u in judged_sources:
                        if u.input_id in self.input_records:
                            self.input_records[u.input_id]['last_judged_revision_text'] = u.text
                            self.input_records[u.input_id]['last_judged_revision_version'] = judged_versions[u.input_id]
                record['collection_complete'] = expression_complete
                record['collection_trigger'] = collection_trigger
                record['collected_chars'] = sum(ch.isalnum() for u in current for ch in u.text)
                current = self._apply_attribution(current, items, persist=not bool(record.get('direct_reply')))
                current = self._latest_utterances(current)
                if not current:
                    continue
                if (prefix and record.get('judged') and not record.get('stale_causes')
                        and len(current) == len(judged_sources) and compatible_speakers(current[:len(prefix) + 1])
                        and all(self.input_records.get(u.input_id, {}).get('revision_version', 0) == judged_versions[u.input_id]
                                for u in judged_sources)):
                    joined = reading[:len(prefix) + 1]
                    ids = [u.input_id for u in joined]
                    report_safely(self.record, 'voice_continuation_join', {'input_ids': ids})
                    await self.emit('voice_continuation_join', input_ids=ids, text=''.join(u.text for u in joined))
                await self._publish_attribution(current, items, record)
                jev_calls = (record,)
                # Background snapshots must not race ahead of this batch's entry judgment.
                if collection_trigger not in {'silence_recheck', 'handoff_recheck'}:
                    fresh = [u for u in current if u.input_id not in continuation_ids] if prefix else current
                    await asyncio.to_thread(self.process.tool_service.observe_utterances, self.subject_id, fresh)
                if generation != self.input_generation:
                    continue
                proceed, stopped = await self._settle_judgment(current, decision, record, items, origin='speech')
                if generation != self.input_generation:
                    continue
                if not proceed:
                    self._schedule_continuation_check(current, record)
                    self._requeue_unsettled_speech(current, group, record, input_epoch)
                    continue
                if stopped or record.get('control_applied'):
                    input_epoch = self.epoch
                    active = busy = False
                self.pending_voice = False
                if busy:
                    await self.emit('input_pending', count=len(current))
                else:
                    self.last_jev = asdict(decision)
                    self.record("voice_jev", {"input": self.render_input(current, items), "track_id": group['track_id'], **asdict(decision)})
                    await self.emit("jev", **asdict(decision))
                if generation != self.input_generation:
                    continue
                proceed, _ = await self._settle_playback(current, items, decision, jev_calls,
                                                         active=active and not busy, deferred=False)
                if not proceed or generation != self.input_generation:
                    continue
                text = self.render_input(current, items)
                if len(text) > 8000:
                    raise ValueError("语音发言过长，请分段说")
                if evidence.status == "unknown" or len({u.speaker.track_id for u in current}) > 1:
                    if self.process.profiles.get(self.scene_id) is None:
                        self.process.profiles.create(ObjectProfile(self.scene_id, "语音现场", status="provisional", source="voice_scene"))
                    evidence = SpeakerEvidence("scene", self.scene_id, "语音现场", "unknown", "voice_scene")
                envelope = envelope_sources.speech_envelope(
                    self.session_id, current, self.scene, evidence, text, jev_calls)
                ready_at = monotonic()
                for u in current:
                    if u.input_id in self.input_records:
                        self.input_records[u.input_id]["ready_at"] = ready_at
                reviewed = record.get('reviewed_work')
                # The main worker can be occupied after JEV has already finished a direct answer.
                # Unreviewed input may bypass it only while the judged speech still owns the floor.
                fresh = (input_epoch == self.epoch and feedback_revision == self.feedback.revision
                         and not self.closed and not self.output_disconnected and not self.judge_pending
                         and not self.pending_voice and not self.pending_plans
                         and not self.preparation.fragments and not self.speech_active()
                         and not envelope.overlap and not self.entry_scheduler.schedule.blocks_start()
                         and self.delivery.snapshot().get('state') not in {'playing', 'paused', 'queued'}
                         and self._latest_utterances(current) == list(current))
                if (reviewed or fresh or record.get('fast_expression_handled')) and await self._try_quick_reply(envelope, current, input_epoch):
                    continue
                if record.get('route') == 'main' and record.get('waiting_reply'):
                    record['waiting_ack_considered'] = True
                    if (fresh and record.get('collection_complete') is not False
                            and set(record.get('input_ids', ())) == {u.input_id for u in current}):
                        await self._start_entry_ack(envelope, record, input_epoch, feedback_revision)
                if (reviewed and not record.get('work_target') and
                        all(u.input_id in record.get('linked_input_ids', {}) for u in current)):
                    continue
                if generation == self.input_generation:
                    self.enqueue_turn(envelope)
            except Exception as exc:
                await self.emit("notice", input_ids=[u.input_id for u in current], device_notice=True, text=f"语音轮次失败：{type(exc).__name__}：{exc}")
            finally:
                self.judging -= 1
                try:
                    await self._flush_after_batch()
                finally:
                    if generation != self.input_generation:
                        for row in current:
                            self._save_stopped_input(row)
                    if not self.judge_pending:
                        self.judge_ready.clear()
                    if group is not None:
                        for _ in range(group['queued']):
                            self.queue.task_done()
                    self._refresh_input_idle()

    async def _start_entry_ack(self, envelope, call, epoch, revision):
        brief = call['waiting_reply']
        refs = call.get('process_refs')
        selected_ids = {iid for n, iid in enumerate(call['input_ids'], 1) if refs is None or f'I{n}' in refs}
        selected = [u for u in envelope.current_utterances if u.input_id in selected_ids]
        recipients = {u.speaker.object_id for u in selected}
        if len(recipients) != 1 or '' in recipients:
            return
        if not self.feedback.claim('waiting_ack', revision, speaking=self.speech_active(),
                                   overlap=envelope.overlap, enabled=True) or not self.wait_ack_timing.claim_ack():
            return
        recipient = selected[0].speaker.object_id
        key = 'ack-' + envelope.input_id
        self.reply_input_ids[key] = [u.input_id for u in selected]
        prompt_id = call.get('prompt_activity_id')
        if prompt_id in self._reply_origins:
            self._remember_reply_origin(key, prompt_id, self._reply_origins[prompt_id]['source_versions'])
        self.voice_timings[key] = (monotonic(), {'route': 'waiting_ack'})
        self._bind_expression(call, key)
        call['waiting_ack_started'] = True
        call['waiting_ack_key'] = key
        await self._start_plan((ResponseItem('verbal', brief, (recipient,)),), recipient, epoch, key)
        await self.emit('jev_reply', text=brief, route='waiting_ack', main_called=False,
                        input_ids=self.reply_input_ids[key], memory_written=False)

    async def _try_quick_reply(self, envelope, current, epoch):
        if len(envelope.jev_calls) == 1:
            call = envelope.jev_calls[0]
            if call.get('fast_expression_handled'):
                # The speculative plan had no final attribution or permission yet.
                if call.get('accepted_early_key'):
                    await self._record_direct_dialogue(call.pop('accepted_early_key'), envelope, current,
                                                       current[-1].speaker.object_id, call['direct_reply'])
                return not call.get('work_target')
            if call.get('expression_claim') and call['expression_claim'] not in self.unbound_expressions:
                return False
            direct = call.get('direct_reply', '')
            oid = current[0].speaker.object_id if current else ''
            claim = getattr(self, '_early_claim', None)
            same_early = bool(claim and not claim.get('drop') and claim.get('text') == direct
                              and set(claim.get('ids') or ()) == {u.input_id for u in current})
            if (direct and current and all(u.speaker.object_id == oid for u in current)
                    and set(call.get('input_ids', ())) == {u.input_id for u in current}
                    and (call.get('collection_complete') is not False
                         or call.get('utterance_complete') == 'complete' and not call.get('pending_refs'))
                    and self.direct_replies.accept(self.subject_id, oid, '\n'.join(u.text for u in current), direct,
                                                   include_reply=False, non_person_ids=self._non_person_ids,
                                                   allow_general=getattr(self.jev, 'mode', 'legacy') != 'legacy')):
                already = same_early and self._early_delivery_valid(claim)
                if already:
                    self._early_claim = None
                    await self._record_direct_dialogue(claim['turn_key'], envelope, current, oid, direct)
                else:
                    if same_early:
                        await self._retract_early_speech()
                    await self._direct_reply(direct, oid, epoch, envelope, current, call)
                call['fast_expression_handled'] = True
                return not call.get('work_target')
            if same_early:
                await self._retract_early_speech()
        return False

    async def _turns(self) -> None:
        while True:
            # Each queued envelope is already a completed speech group. New
            # speech must not hold ready groups hostage via a global idle flag.
            envelope, epoch = await self.turn_queue.get()
            if envelope.source == 'tool_event':
                self.wake_batches.setdefault(envelope.input_id, ((), envelope.tool_event_ids, envelope.speaker.object_id))
            # Writing is independent; cognition sees committed scene + pending events.
            write_wait_ms = 0
            if epoch != self.epoch:
                self._finish_wakeup(envelope.input_id, False)
            pending = [envelope] if epoch == self.epoch else []
            while self.turn_queue.can_merge_next(envelope):
                newer, newer_epoch = self.turn_queue.get_nowait()
                if newer.source == 'tool_event':
                    self.wake_batches.setdefault(newer.input_id, ((), newer.tool_event_ids, newer.speaker.object_id))
                if newer_epoch == self.epoch:
                    pending.append(newer)
                else:
                    self._finish_wakeup(newer.input_id, False)
                self.turn_queue.task_done()
            if not pending:
                self.turn_queue.task_done()
                continue
            epoch = self.epoch
            internal = [e for e in pending if e.input_id in self.wake_batches]
            ordinary = [e for e in pending if e.input_id not in self.wake_batches]
            if ordinary:
                for event in internal:
                    self._finish_wakeup(event.input_id, False)
                envelope = self.merge_envelopes(ordinary)
            else:
                envelope = internal[0]
                for event in internal[1:]:
                    self._finish_wakeup(event.input_id, False)
            wake_success = False
            wake_quiet = False
            outcome = 'skipped'
            self.turn_busy = True
            consumer_id = envelope.input_id
            self._trace_turn_consumer = consumer_id
            queued_inputs = [u.input_id for u in envelope.current_utterances if u.input_id]
            self.trace_voice_stage('main_queue_claim', input_ids=queued_inputs, envelope_id=consumer_id)
            current = ()
            try:
                if epoch != self.epoch:
                    continue
                if envelope.input_id in self.wake_batches:
                    autonomous_review = (
                        envelope.source == 'initiative'
                        and not envelope.current_utterances
                        and not envelope.tool_event_ids
                    )
                    if autonomous_review and self._autonomous_blocked(reviewing_work=True):
                        continue  # The queue may have been claimed just before ASR arrived.
                    self.active_turn = {"state": "thinking", "input": "自主审视或内部事项", "pending_text": "尚未生成回应",
                                        "idle_review": envelope.source == 'initiative' and not envelope.visual_snapshot_id,
                                        "autonomous_review": autonomous_review}
                    if envelope.source == 'initiative' and envelope.visual_snapshot_id:
                        self.active_turn['visual_review_id'] = envelope.input_id
                    plan = await self._respond(envelope, epoch)
                    wake_success = plan is not None
                    outcome = 'completed' if wake_success else 'cancelled'
                    wake_quiet = bool(plan is not None and not plan.verbal_text() and not plan.has_embodied()
                        and not getattr(self.process.last_model_response, 'tool_intent', None))
                    continue
                if envelope.source == 'visual_environment' and not self.input_idle.is_set():
                    self.defer_environment(envelope)
                    continue
                def annotated(u): return replace(u, speaker=self.identities.associated(self.annotations.get(u.input_id, u.speaker)))
                current = tuple(annotated(u) for u in self._latest_utterances(envelope.current_utterances))
                if envelope.current_utterances and not current:
                    continue
                from jshi.voice.jev import BatchItem
                items = ()
                if envelope.deferred_interrupt:
                    decision, record, items = await self._judge(current, envelope.speaker, envelope.overlap, envelope)
                    if record.get('applied_epoch') is not None:
                        if record['applied_epoch'] != self.epoch:
                            continue
                        epoch = self.epoch
                    current = tuple(self._apply_attribution(list(current), items, persist=not bool(record.get('direct_reply'))))
                    await asyncio.to_thread(self.process.tool_service.observe_utterances, self.subject_id, current)
                    await self._publish_attribution(current, items, record)
                    envelope = replace(envelope, jev_calls=(*envelope.jev_calls, record),
                        visual_snapshot_id=record.get('visual_snapshot_id', ''),
                        parts=tuple(InputPart(**p) for p in record.get('input_parts', ())))
                    await self.emit('jev', **asdict(decision))
                    self.last_jev = asdict(decision)
                    self.record('voice_jev', {'input': self.render_input(current, items), **asdict(decision)})
                    proceed, stopped = await self._settle_judgment(current, decision, record, items, origin='deferred')
                    if stopped:
                        epoch = self.epoch
                    if not proceed:
                        continue
                    playing = self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}
                    proceed, stopped = await self._settle_playback(current, items, decision, envelope.jev_calls,
                                                                  active=playing, deferred=True)
                    if stopped:
                        epoch = self.epoch
                    if not proceed:
                        continue
                elif envelope.jev_calls and envelope.jev_calls[-1].get('items'):
                    items = self.envelope_items(envelope)
                if await self._try_quick_reply(envelope, current, epoch):
                    continue
                linked = {iid for call in envelope.jev_calls for iid, ref in call.get('linked_input_ids', {}).items()
                          if ref != call.get('work_target')}
                if linked:
                    # Items refer to positions in the original batch. Remap them with the
                    # sources before assembling a slow request for the independent questions.
                    keep = [(index, u) for index, u in enumerate(current, 1) if u.input_id not in linked]
                    if not keep:
                        continue
                    positions = {old: new for new, (old, _) in enumerate(keep, 1)}
                    items = tuple(replace(item, n=positions[item.n]) for item in items if item.n in positions)
                    current = tuple(u for _, u in keep)
                facts = []
                if (envelope.jev_calls and envelope.jev_calls[-1].get('collection_complete') is False
                        and envelope.jev_calls[-1].get('utterance_complete') != 'complete'):
                    facts.append('本轮只是分批处理；尚未观察到发言人的足够停顿，不能据此认为表达已经结束。')
                delivery = self.delivery.snapshot()
                previous = self.voice_timings.get(self.reply_epochs.get(delivery.get('reply_id')))
                ready_at = previous[1].get('reply_ready_at_ms', 0) if previous else 0
                # A held answer can have finished thinking without ever owning a player.
                for call in envelope.jev_calls:
                    versions = call.get('reviewed_work') or {}
                    for work in self.slow_work.by_key.values():
                        if isinstance(versions, dict) and versions.get(work.ref) == work.version:
                            timing = self.voice_timings.get(work.key)
                            if timing:
                                ready_at = max(ready_at or 0, timing[1].get('reply_ready_at_ms') or 0)
                if ready_at and any(u.received_at_ms is not None and u.received_at_ms <= ready_at for u in current):
                    facts.append('有的话在匠石上一轮回应生成之前就已说出。')
                if delivery.get('state') in {'playing', 'paused'} and delivery.get('partial_text'):
                    facts.append('匠石上一轮回应有一句已开播，未确认播完。')
                self._capture_jev_inputs(current, items)
                text = self.render_input(current, items, facts)
                if any(p.kind == 'image' for p in envelope.parts) and envelope.source == 'visual_environment':
                    text = envelope.text
                marks = {item.n: item for item in items}
                annotations = tuple({'input_id': u.input_id, 'n': f'N{n}',
                    'direction': marks[n].to_jiangshi if n in marks else '',
                    'speaker_level': marks[n].speaker_level if n in marks else '',
                    'relevance': marks[n].relevance if n in marks else ''}
                    for n, u in enumerate(current, 1))
                cutoff = min((u.received_at_ms for u in current if u.received_at_ms is not None), default=time()*1000)
                interaction_scene, _ = self.jev_scene_store.view(cutoff, {u.input_id for u in current})
                envelope = replace(envelope, review_context='', review_candidates=(), input_annotations=annotations,
                                   interaction_scene=interaction_scene)
                for u in current:
                    if u.input_id in self.input_records:
                        self.input_records[u.input_id]["write_barrier_ms"] = write_wait_ms
                if items:
                    dropped = {item.n for item in items if not item.keep}
                    for index, utterance in enumerate(current, 1):
                        if index in dropped:
                            self._preserve_background((utterance,))
                    for index, utterance in enumerate(current, start=1):
                        if index in dropped and utterance.input_id:
                            await self.emit('input_route', input_id=utterance.input_id, kept=False)
                    current = tuple(utterance for index, utterance in enumerate(current, start=1) if index not in dropped)
                    if not current:
                        await self.noise()
                        continue
                delivery_rows = ()
                if current:
                    speaker = current[-1].speaker if len({u.speaker.object_id for u in current}) == 1 else envelope.speaker
                    if speaker.method in {"context_attribution", "jev_attribution"} and speaker.status != "recognized":
                        if self.process.profiles.get(self.scene_id) is None:
                            self.process.profiles.create(ObjectProfile(self.scene_id, "语音现场", status="provisional", source="voice_scene"))
                        speaker = SpeakerEvidence("scene", self.scene_id, "语音现场", "unknown", "voice_scene")
                    delivery_fields, delivery_rows = self.dialogue.delivery_snapshot(self.subject_id,
                        cutoff=min((u.received_at_ms for u in current if u.received_at_ms is not None), default=time()*1000),
                        exclude={u.input_id for u in current} | self.process.pending_scene.input_ids(self.subject_id))
                    envelope = replace(envelope, current_utterances=current,
                        utterances=current, speaker=speaker, **delivery_fields,
                        voice_delivery=True,
                        parts=(InputPart('text', text), *envelope.parts[1:]))
                scene, call = main_scene(envelope.jev_calls, current)
                if scene:
                    envelope = replace(envelope, environment_scene=scene)
                if call is None and envelope.jev_calls:
                    call = envelope.jev_calls[-1]  # Older gate records have no frozen field.
                if call and (scene or not envelope.visual_snapshot_id):
                    envelope = replace(envelope, visual_snapshot_id=call.get('visual_snapshot_id', ''),
                                       visual_field_anchor=call.get('visual_field_anchor', ''),
                                       visual_frames=tuple(call.get('visual_frames', ())),
                                       visual_context_fixed='visual_snapshot_id' in call)
                    images = tuple(InputPart(**p) for p in call.get('input_parts', ()) if p['kind'] == 'image')
                    envelope = replace(envelope, parts=tuple(p for p in envelope.parts if p.kind != 'image') + images)
                self.entry_scheduler.schedule.set_task('cognition', 'running')
                rechecks = {}
                for call in envelope.jev_calls:
                    rechecks.update(call.get('waiter_handoff', {}))
                if owed := [rechecks[u.input_id] for u in current if u.input_id in rechecks]:
                    task = ('【快思考交回的未答事项】按当前交往处理每条原话仍需办的事。'
                            '旧答的效力限于当时的请求和受话人。结合随后发生的事判断现在如何回应。')
                    envelope = replace(envelope, delivery_context='\n'.join(filter(None, (
                        envelope.delivery_context, task, json.dumps(owed, ensure_ascii=False)))))
                organized = self.utterance_organizer.material() if self.utterance_material else None
                if organized:
                    envelope = replace(envelope, delivery_context=(envelope.delivery_context or '') +
                        '\n【发言接续记录】以下为声音发言的接续与插话记录，状态是分析证据；未知人物不据此确认身份。\n' +
                        json.dumps(organized, ensure_ascii=False))
                fast_handoff_versions = []
                if self.fast_memory_queue is not None and envelope.session_id:
                    try:
                        pending_fast = await asyncio.to_thread(
                            self.fast_memory_queue.pending_handoff,
                            self.subject_id,
                            session_id=envelope.session_id,
                        )
                        if pending_fast:
                            fast_handoff_versions = [
                                (item.input_id, item.playback_version) for item in pending_fast
                            ]
                            # Keep all versions for handoff and ledger ingestion, even when
                            # the shared dialogue already carries the complete exchange.
                            unseen = [item for item in pending_fast
                                      if not self.dialogue.covers_fast_exchange(delivery_rows, item)]
                            fast_block = self.fast_memory_queue.render_for_slow_thinking(unseen)
                            if fast_block:
                                envelope = replace(envelope, delivery_context='\n'.join(filter(None, (envelope.delivery_context, fast_block))))
                        ledger = getattr(self.process, 'activity_ledger', None)
                        if ledger is not None:
                            await asyncio.to_thread(
                                self.fast_memory_queue.ingest_pending_to_ledger,
                                self.subject_id,
                                ledger,
                                session_id=envelope.session_id,
                                filter_trivial=False,
                                settled_only=True,
                            )
                    except Exception:
                        logging.getLogger(__name__).warning('Failed to hand off pending fast replies to slow thinking', exc_info=True)
                self.active_turn = {"state": "thinking", "object_id": envelope.speaker.object_id,
                                    "input": envelope.text, "pending_text": "尚未生成回应"}
                self.schedule_person_review(current, items)
                plan = await self._respond(envelope, epoch)
                if plan is None:
                    outcome = 'deferred' if consumer_id in self.waiting_revisions else 'cancelled'
                    continue
                if fast_handoff_versions and self.fast_memory_queue is not None:
                    try:
                        await asyncio.to_thread(
                            self.fast_memory_queue.mark_handed_off,
                            fast_handoff_versions,
                        )
                    except Exception:
                        logging.getLogger(__name__).warning('Failed to mark fast replies handed off', exc_info=True)
                outcome = 'completed'
                await self.emit('turn_outcome', source=envelope.source, mode=plan.mode,
                                replied=bool(plan.verbal_text()), reason=plan.reason[:200])
            except TurnCancelled:
                outcome = 'cancelled'
                if not (self.active_turn or {}).get('yielded_to_user'):
                    await self.emit('notice', text='上一轮认知已中断，旧回复已作废。')
            except Exception as exc:
                outcome = 'failed'
                await self.emit("notice", input_ids=[u.input_id for u in current], text=f"主流程调用失败：{exc}")
            finally:
                try:
                    queued = self.queued_work.pop(consumer_id, None)
                    if queued:
                        self.slow_work.finish(queued.key, failed=True)
                    await self._flush_after_batch()
                    self._finish_wakeup(envelope.input_id, wake_success, quiet=wake_quiet)
                    self.turn_busy = False
                    self.active_turn = None
                    self.entry_scheduler.schedule.set_task('cognition', 'done')
                    self.last_settled_at_ms = time()*1000
                    complete_ids = [u.input_id for u in (current or ()) if getattr(u, 'input_id', None)]
                    for key, ids in self.reply_input_ids.items():
                        if set(complete_ids).intersection(ids) and self.answer_status.get(key) == 'running':
                            self.answer_status[key] = 'silent'
                    if outcome == 'completed':
                        for iid in complete_ids:
                            self.stamp_pipeline(iid, turn_complete_at_ms=self.last_settled_at_ms)
                    await self.publish_pipeline(complete_ids)
                    await self.emit('turn_complete', input_ids=complete_ids, outcome=outcome, at_ms=self.last_settled_at_ms)
                    self._trace_turn_consumer = None
                    self._resume_waiting_revisions()
                    self.trace_voice_stage('main_queue_release', input_ids=queued_inputs,
                        envelope_id=consumer_id, outcome=outcome)
                except Exception:
                    logging.getLogger(__name__).exception('Voice turn finalization failed')
                finally:
                    self.turn_busy = False
                    self.active_turn = None
                    self._trace_turn_consumer = None
                    self.turn_queue.task_done()

    async def _start_reply(self, text: str, object_id: str, epoch: int) -> None:
        await self._start_plan((ResponseItem("verbal", text, (object_id,)),), object_id, epoch, epoch)

    async def _speak_early_reply(self, text, object_id, epoch, judgment, activity_id, can_start):
        claim = getattr(self, '_early_claim', None)
        if not claim or claim.get('activity_id') != activity_id or claim.get('text') != text:
            return
        # The incoming speaker may predate a score confirmation already present
        # in the frozen entry. A general answer can use that same attribution.
        if judgment.delivery['short_chat'].get('scope') == 'general':
            from jshi.voice.situation import audio_owners
            owners = audio_owners(judgment.batch, self.code_owner, self.process.profiles)
            if owners.get('I1'):
                object_id, = owners['I1']
        call = {
            'prompt_activity_id': claim['turn_key'], 'provisional': True,
            'input_ids': [u.input_id for u in judgment.utterances],
            'visual_snapshot_id': judgment.envelope.visual_snapshot_id,
            'visual_field_anchor': judgment.envelope.visual_field_anchor,
            'route': 'self_reply',
        }
        self._remember_reply_origin(claim['turn_key'], claim['activity_id'], judgment.source_versions)
        await self._direct_reply(text, object_id, epoch, judgment.envelope, tuple(judgment.utterances), call,
                                 still_current=can_start)

    def _settle_early_recipient(self, current, record):
        """Resolve a speculative delivery by its own turn and exact input set."""
        key = (record.get('prompt_activity_id') or '') + '-early'
        reply = self.reply_records.get(key)
        if (not reply or not reply.recipient_pending or self.reply_epochs.get(reply.reply_id) != key or not current
                or self.reply_input_ids.get(key) != [u.input_id for u in current]
                or record.get('stale_causes') or any(u.overlap for u in current)):
            return
        owners = {self.annotations.get(u.input_id, u.speaker).object_id for u in current}
        if len(owners) != 1 or not all(owners):
            return
        owner, = owners
        previous = reply.object_id
        with self.delivery.lock:
            reply.recipient_pending = False
            if owner != previous:
                reply.object_id = owner
                reply.targets = tuple((owner,) for _ in reply.texts)
                if (self.delivery.previous or {}).get('reply_id') == reply.reply_id:
                    self.delivery.previous = reply.snapshot()
        if key in self._watch_turns:
            self._settle_sayhello_delivery(reply)
        if owner != previous:
            for row in self.played_history:
                if row.get('reply_id') == reply.reply_id:
                    row['targets'] = [owner]
            with self.interaction_feedback.lock:
                for question in self.interaction_feedback.questions:
                    if question['reply_id'] == reply.reply_id:
                        question['target_ids'] = [owner]
            for _, rid, facts in self.interruptions:
                if rid == reply.reply_id:
                    facts['受话人'] = [self.reply_target_name(owner)]
            self.record('voice_delivery', reply.snapshot())
        self.dialogue.confirm_early_owner(self.subject_id, self.session_id, reply.reply_id, owner)
        for n in sorted(reply.completed):
            self._note_name_question(reply, n, owner)
        if record.get('accepted_early_key') == key:
            self.direct_replies.accept(self.subject_id, owner, '\n'.join(u.text for u in current),
                                       record['direct_reply'], include_reply=False, non_person_ids=self._non_person_ids,
                                       allow_general=record.get('early_general', False))

    def _early_delivery_valid(self, claim):
        key = claim.get('turn_key')
        reply = self.reply_records.get(key)
        return bool(not claim.get('drop') and key not in self.retired_turns and reply
                    and reply.reply_id == claim.get('reply_id')
                    and (reply.state == 'completed' or self.delivery.accepts(reply.reply_id)))

    async def _retract_early_speech(self):
        claim = getattr(self, '_early_claim', None)
        self._early_claim = None
        if not claim:
            return
        claim['drop'] = True
        key = claim.get('turn_key')
        if key and self.answer_status.get(key) != 'completed':
            # Invalidate even a plan still preparing its face binding or queued
            # behind another reply. The next _start_plan checks retired_turns.
            self.retired_turns[key] = 'early_reply_retracted'
            self.answer_status[key] = 'failed'
            self.pending_plans = deque((plan for plan in self.pending_plans if plan[3] != key), maxlen=32)
            while len(self.retired_turns) > 64:
                self.retired_turns.pop(next(iter(self.retired_turns)))
        await self._stop_claimed_reply(claim)

    async def _stop_claimed_reply(self, claim):
        rid = claim.get('reply_id')
        if not rid or rid == 'pending' or not self.delivery.accepts(rid):
            return
        stopping = self.delivery.current
        stopped = self.delivery.stop('early_reply_retracted')
        if self.tts_task and not self.tts_task.done():
            self.tts_task.cancel()
        if stopped:
            if stopping is not None:
                self._notify_fast_playback(stopping, final=True)
            self._mark_reply_stopped(stopped)
            self.record('voice_delivery', self.delivery.snapshot())
            await self.emit('stop', reply_id=stopped, reason_id='early_reply_retracted')

    async def _direct_reply(self, text, object_id, epoch, envelope, current, call, *, channel='verbal', still_current=None):
        if ('shared_scene_revision' in call and
                tuple(call['shared_scene_revision']) != self._shared_scene_revision()):
            self.record('jev_reply_withheld', {'reason': '主认知认识更新已到达，旧直接回答不再交付'})
            return
        from jshi.core.contracts import utc_now
        from jshi.effectiveness.timings import append_timing
        from jshi.subject.process import ActivityTiming
        text = self.restore_codes(text)
        ready = time()*1000
        received = min((u.received_at_ms for u in current if u.received_at_ms is not None), default=None)
        elapsed = round(max(0, ready-received), 1) if received is not None else None
        activity_id = call.get('prompt_activity_id') or 'jev-'+(current[0].input_id if current else envelope.input_id)
        end = {'route':'self_reply', 'reply_ready_ms':elapsed, 'complete_ms':elapsed,
               'entry_total_ms':elapsed, 'jev_ms':call.get('ms'),
               'input_prepare_ms':call.get('input_prepare_ms'), 'main_process_ms':0,
               'main_cognition_ms':0, 'main_called':False, 'memory_written':False,
               'scope':'server_received_to_reply', 'background_write_included':False}
        timing = ActivityTiming(activity_id, utc_now().isoformat(), (), 0, end)
        append_timing(self.process._timings_path, subject_id=self.subject_id, **asdict(timing))
        metrics = {'reply_ready_at_ms':ready, 'received_to_reaction_ms':elapsed,
                   'current_jev_ms':call.get('ms'), 'jev_calls':[call], 'route':'self_reply'}
        if call.get('source') == 'visual_environment':
            self._tag_initiative(envelope, metrics, passive=call.get('passive_visual'))
        self.voice_timings[activity_id] = (monotonic(), metrics)
        if len(self.voice_timings) > 32:
            self.voice_timings.pop(next(iter(self.voice_timings)))
        self.last_debug = {'activity_id':activity_id, 'input':envelope.to_dict(),
            'jev':call, 'timing':{**asdict(timing), 'voice':metrics},
            'response':{'route':'self_reply', 'action' if channel == 'embodied' else 'reply':text}, 'tool':{'selected_tool_ids':[]}}
        self.debug_history.append(self.last_debug)
        self.reply_input_ids[activity_id] = [u.input_id for u in current]
        self._bind_expression(call, activity_id)
        if channel == 'embodied':
            status = '服务端未确认发出'
            try:
                if text not in available_screen_actions(self.process, self.screen_avatar):
                    status = '当前接口不可用，未发出动作指令'
                elif await self.emit('embodied', turn_key=[activity_id], actions=[text]):
                    status = '服务端已发出动作指令'
                    self.last_visual_action = monotonic(), text
            finally:
                self.process.note_scene_delivery(self.subject_id, 'screen:'+envelope.input_id,
                    f"现场线索「{call['basis']}」。快思考选择屏幕动作「{text}」"
                    f"（{status}，页面展示未确认）。")
        else:
            if (current and getattr(envelope, 'source', '') in ('microphone','voice')
                    and not (envelope.overlap or any(u.overlap for u in current))):
                snap_id = call.get('visual_snapshot_id', envelope.visual_snapshot_id)
                await self._prepare_spoken_face_question(text, activity_id, epoch,
                    snap_id, call.get('visual_field_anchor', envelope.visual_field_anchor), still_current=still_current)
                if still_current and not still_current():
                    self._expression_receipt(activity_id)
                    return
            await self._start_plan((ResponseItem('verbal', text, (object_id,)),), object_id, epoch, activity_id)
            if (call.get('passive_visual') or call.get('visual_delivery_check')) and activity_id in self.retired_turns:
                return
            if not call.get('provisional'):
                await self._record_direct_dialogue(activity_id, envelope, current, object_id, text)
        await self.emit('jev_reply', text=text if channel == 'verbal' else '', route='self_reply',
                        input_ids=[u.input_id for u in current if u.input_id], main_called=False, memory_written=False)

    async def _record_direct_dialogue(self, activity_id, envelope, current, object_id, text):
        # Wait for the final attribution, even when audio started speculatively.
        # Never let the single-face shortcut answer its own clarification.
        question = self.face_question
        if (current and envelope.source in ('microphone', 'voice') and not envelope.overlap
                and not any(u.overlap for u in current)
                and not (question and (question.clarification_pending or question.prior_check))):
            vision = getattr(self.process, 'vision', None)
            binder = getattr(self.process, 'maybe_auto_bind_face', None)
            if vision is not None and callable(binder):
                call = envelope.jev_calls[0] if len(envelope.jev_calls) == 1 else {}
                snap_id = call.get('visual_snapshot_id', envelope.visual_snapshot_id)
                def bind_direct():
                    store = getattr(vision, 'store', None)
                    if snap_id and callable(getattr(store, 'snapshot', None)):
                        snap = store.snapshot(snap_id, self.subject_id)
                    elif callable(getattr(store, 'latest_sample', None)):
                        snap = store.latest_sample(self.subject_id, read_only=True)
                    else:
                        return
                    if isinstance(snap, dict):
                        binder(self.subject_id, snap, envelope, reply_text=text, utterances=current)
                try:
                    await asyncio.to_thread(bind_direct)
                except (ValueError, KeyError, OSError, sqlite3.Error):
                    logging.getLogger(__name__).warning('Could not check the face for a direct reply', exc_info=True)
        user_text = self.batch_text(current) if current else envelope.text
        speaker_label = current[-1].speaker.label if current else envelope.speaker.label
        speaker_id = object_id or (current[-1].speaker.object_id if current else envelope.speaker.object_id)
        speaker_status = (current[-1].speaker.status if current else envelope.speaker.status)
        organizer = getattr(getattr(self.process, 'vision', None), 'field_organizer', None)
        if organizer is not None and text:
            try:
                settled_played = self._fast_settled_played.pop(activity_id, '')
                if settled_played:
                    self._fast_field_recorded.add(activity_id)
                else:
                    self._fast_dialogue_meta[activity_id] = (
                        envelope.session_id, speaker_label, speaker_id, speaker_status
                    )
                    while len(self._fast_dialogue_meta) > 64:
                        self._fast_dialogue_meta.pop(next(iter(self._fast_dialogue_meta)))
                if settled_played:
                    played_at, played_text, place_target, field_question = settled_played
                    await asyncio.to_thread(organizer.record_dialogue_turn, self.subject_id,
                                            envelope.session_id, activity_id, played_at, reply_text=played_text,
                                            playback_confirmed=True, place_target=place_target, field_question=field_question)
            except Exception:
                logging.getLogger(__name__).warning('Failed to record direct reply into field organizer', exc_info=True)
        if self.fast_memory_queue is not None and text:
            try:
                input_id = (current[-1].input_id if current and current[-1].input_id else activity_id)
                await asyncio.to_thread(
                    self.fast_memory_queue.record_fast_reply,
                    subject_id=self.subject_id,
                    session_id=envelope.session_id or self.session_id,
                    input_id=input_id,
                    reply_id=activity_id,
                    speaker_object_id=speaker_id or '',
                    speaker_label=speaker_label or '',
                    user_text=user_text or '',
                    reply_text=text,
                )
            except Exception:
                logging.getLogger(__name__).warning('Failed to record direct reply into fast memory queue', exc_info=True)

    def _settle_sayhello_delivery(self, delivery) -> None:
        """Freeze the true final segments, then bind and settle in order off the audio path."""
        if delivery is None or delivery.state not in {'stopped', 'failed', 'completed'}:
            return
        key = self.reply_epochs.get(delivery.reply_id)
        if key in getattr(self, 'tool_handling', {}):
            self._confirm_tool_delivery(key)
        if getattr(delivery, 'recipient_pending', False):
            return  # A speculative reply must wait for its final recipient attribution.
        refs = getattr(self, '_watch_turns', {}).pop(key, None)
        if not refs and not any(getattr(delivery, 'segment_matters', ())):
            return
        from .voice_receipts import settle_speech
        self._receipt_worker(delivery.reply_id, settle_speech, self.process, self.sayhello,
                             self.subject_id, self.session_id, delivery.receipt(), refs)

    def _receipt_worker(self, reply_id, callback, *args, **kwargs):
        """Serialize a reply's reservations, playback receipt and any unsent release."""
        previous = self._receipt_tasks.get(reply_id)
        async def write():
            try:
                if previous:
                    await previous
                return await asyncio.to_thread(callback, *args, **kwargs)
            except Exception:
                logging.getLogger(__name__).exception('Failed to write delivery receipt %s', reply_id)
            finally:
                if self._receipt_tasks.get(reply_id) is asyncio.current_task():
                    self._receipt_tasks.pop(reply_id, None)
        self._receipt_tasks[reply_id] = self._background(write())
        return self._receipt_tasks[reply_id]

    def _record_main_playback(self, delivery):
        played = delivery.snapshot().get('played_text', '').strip()
        organizer = getattr(getattr(self.process, 'vision', None), 'field_organizer', None)
        if not played or organizer is None:
            return
        at = time()
        key = self.reply_epochs.get(delivery.reply_id)
        measured = self.voice_timings.get(key)
        anchor = {'place_target': measured[1].get('place_target', ())} if measured else {}
        if measured and measured[1].get('field_question'):
            anchor['field_question'] = measured[1]['field_question']
        async def write():
            try:
                await asyncio.to_thread(organizer.record_dialogue_turn, self.subject_id,
                                        self.session_id, delivery.reply_id, at, reply_text=played,
                                        playback_confirmed=True, **anchor)
            except Exception:
                logging.getLogger(__name__).warning('Failed to record main playback', exc_info=True)
        self._background(write())

    def _notify_fast_playback(self, delivery, *, final: bool, state: str | None = None) -> None:
        if final and delivery is not None:
            self._settle_sayhello_delivery(delivery)
            if delivery.reply_id not in self.direct_reply_ids:
                self._record_main_playback(delivery)
                if getattr(self, '_pending_played_write', None):
                    self._flush_played_write(delivery.reply_id)
        if delivery is None or delivery.reply_id not in self.direct_reply_ids:
            return
        turn_key = self.reply_epochs.get(delivery.reply_id)
        if not isinstance(turn_key, str):
            return
        measured = self.voice_timings.get(turn_key)
        if not measured or measured[1].get('route') != 'self_reply':
            return
        from jshi.memorycontrol.fast_queue import (
            PLAYBACK_ABORTED_EMPTY,
            PLAYBACK_COMPLETED,
            PLAYBACK_PARTIAL,
            PLAYBACK_PLAYING,
        )
        played = (delivery.snapshot().get('played_text') or '').strip()
        if state is None:
            if final:
                if delivery.state == 'completed':
                    state = PLAYBACK_COMPLETED
                else:
                    state = PLAYBACK_PARTIAL if played else PLAYBACK_ABORTED_EMPTY
            else:
                state = PLAYBACK_PLAYING
        if self.fast_memory_queue is not None:
            async def _confirm():
                try:
                    await asyncio.to_thread(
                        self.fast_memory_queue.confirm_played,
                        self.subject_id,
                        turn_key,
                        played,
                        final=final,
                        state=state,
                    )
                except Exception:
                    logging.getLogger(__name__).warning('Failed to update fast reply playback state', exc_info=True)
            self._background(_confirm())
        if final:
            if played and turn_key not in self._fast_field_recorded:
                played_at = time()
                target = measured[1].get('place_target', ())
                field_question = measured[1].get('field_question')
                meta = self._fast_dialogue_meta.pop(turn_key, None)
                if meta is not None:
                    self._fast_field_recorded.add(turn_key)
                    while len(self._fast_field_recorded) > 128:
                        self._fast_field_recorded.pop()
                    organizer = getattr(getattr(self.process, 'vision', None), 'field_organizer', None)
                    if organizer is not None:
                        async def _record_field():
                            try:
                                await asyncio.to_thread(
                                    organizer.record_dialogue_turn,
                                    self.subject_id,
                                    meta[0],
                                    turn_key,
                                    played_at,
                                    speaker_label=meta[1],
                                    speaker_id=meta[2],
                                    speaker_status=meta[3],
                                    user_text='',
                                    utterances=(),
                                    reply_text=played, playback_confirmed=True, place_target=target,
                                    field_question=field_question,
                                )
                            except Exception:
                                logging.getLogger(__name__).warning('Failed to record confirmed fast reply into field organizer', exc_info=True)
                        self._background(_record_field())
                else:
                    self._fast_settled_played[turn_key] = played_at, played, target, field_question
                    while len(self._fast_settled_played) > 64:
                        self._fast_settled_played.pop(next(iter(self._fast_settled_played)))
            elif not played:
                self._fast_dialogue_meta.pop(turn_key, None)

    async def _release_deferred_entry(self) -> None:
        group = self.entry_scheduler.deferred_group
        self.entry_scheduler.deferred_group = None
        if group:
            self.judge_pending.appendleft(group)
            self.judge_ready.set()

    async def apply_schedule_effect(self, effect) -> None:
        if effect is None or effect.kind in {'none', 'ignored', 'observe', 'normal_entry', 'text',
                'hold_submission', 'diagnostic', 'stale', 'replace_entry', 'capped', 'ack', 'await_asr'}:
            return
        snap = self.delivery.snapshot()
        reply_id = snap.get('reply_id', '')
        if effect.kind == 'block_next':
            await self.emit('block_next', reply_id=reply_id, reason_id=effect.reason)
        elif effect.kind == 'pause':
            self.pending_voice = True
            if self.delivery.pause():
                await self.emit('pause', reply_id=reply_id, permit_seq=effect.seq, reason_id=effect.reason)
        elif effect.kind in {'clear_block', 'reapprove'}:
            await self.emit('clear_block', reply_id=reply_id, cleared=list(effect.cleared))
            if effect.resume:
                self.pending_voice = False
                if (self.delivery.current and self.delivery.current.state == 'paused'
                        and self.delivery.current.reviewed_pause):
                    return
                self.redirected_pause = None
                self.delivery.resume(automatic=True)
                await self.emit('resume', reply_id=reply_id, cleared=list(effect.cleared))
                await self._next_plan()
        elif effect.kind == 'unclear':
            self.pending_voice = True
            if self.delivery.pause():
                await self.emit('pause', reply_id=reply_id, permit_seq=effect.seq, reason_id='unclear')
        elif effect.kind == 'invalidate_work':
            self._retire_answers('替换', reason='premise_changed')
            self._bump_work_epoch(effect)
            self.preparation.cancel()
            self.pending_plans.clear()
            if self.tts_task and not self.tts_task.done():
                self.tts_task.cancel()
            stopping = self.delivery.current
            rid = self.delivery.stop('premise_changed')
            if rid and stopping is not None:
                self._notify_fast_playback(stopping, final=True)
            await self.emit('stop', reply_id=rid, reason_id='premise_changed')
        elif effect.kind == 'cancel':
            self._retire_answers('取消', reason=effect.reason or 'schedule_cancel')
            self._bump_work_epoch(effect)
            self.preparation.cancel()
            stopping = self.delivery.current
            rid = self.delivery.stop(effect.reason or 'schedule_cancel')
            if rid and stopping is not None:
                self._notify_fast_playback(stopping, final=True)
            if self.tts_task and not self.tts_task.done():
                self.tts_task.cancel()
            self.pending_plans.clear()
            await self.emit('stop', reply_id=rid, permit_seq=effect.seq, reason_id=effect.reason or 'cancel')
            await self._persist_schedule(effect)

    def _bump_work_epoch(self, effect) -> None:
        self.epoch += 1
        if effect.covered:
            self.work_epoch_inputs[self.epoch] = set(effect.covered)
            while len(self.work_epoch_inputs) > 16:
                self.work_epoch_inputs.pop(next(iter(self.work_epoch_inputs)))

    def _epoch_current(self, epoch, input_ids) -> bool:
        """Old work invalidated because of these very inputs does not invalidate them."""
        if epoch == self.epoch:
            return True
        ids = set(input_ids)
        return bool(ids) and epoch < self.epoch and all(
            ids & self.work_epoch_inputs.get(e, set()) for e in range(epoch + 1, self.epoch + 1))

    async def _persist_schedule(self, effect) -> None:
        if not effect.persist:
            return
        try:
            await asyncio.to_thread(self.jev_scene_store.note_control, effect.matter_id, effect.persist[-1])
        except OSError:
            self.entry_scheduler.schedule.persist_failed(effect.matter_id)
            self.record('schedule_persist_failed', {'matter_id': effect.matter_id})

    async def _confirm_transient(self, token, matter_id=None) -> None:
        await asyncio.sleep(self.entry_scheduler.schedule.transient_confirm_s)
        schedule = self.entry_scheduler.schedule
        matter = schedule.current()
        if matter is not None and matter.matter_id == matter_id and matter.asr_pending:
            await self._expire_asr_wait(token, matter_id)
            return
        effect = schedule.confirm_transient(token, matter_id)
        if effect.kind != 'none':
            await self.apply_schedule_effect(effect)

    async def _expire_asr_wait(self, token, matter_id=None) -> None:
        await asyncio.sleep(self.entry_scheduler.schedule.asr_wait_s)
        effect = self.entry_scheduler.schedule.expire_asr_wait(token, matter_id)
        if effect.kind != 'none':
            self.record('voice_asr_wait_expired', {'matter_id': effect.matter_id, 'cleared': list(effect.cleared),
                                                   'wait_s': self.entry_scheduler.schedule.asr_wait_s})
            await self.apply_schedule_effect(effect)

    def _redirected_player(self, turn_key, object_id=''):
        if (not self.redirected_pause or self.pending_voice or self._is_waiting_ack(turn_key)
                or (turn_key not in self.slow_work.by_key
                    and self.voice_timings.get(turn_key, (None, {}))[1].get('route') != 'self_reply')):
            return None
        paused_id, sources = self.redirected_pause
        if (self.delivery.accepts(paused_id) and self.delivery.current.state == 'paused'
                and self.reply_epochs.get(paused_id) != turn_key
                and (sources.intersection(self.reply_input_ids.get(turn_key, ()))
                     or (object_id and object_id == self.delivery.current.object_id
                         and not object_id.startswith(('scene:', 'input:'))
                         and self.reply_input_ids.get(turn_key)
                         and self.voice_timings.get(turn_key, (None, {}))[1].get('route') == 'self_reply'
                         and any(call.get('interaction') == 'direct' and call.get('judged')
                                 and not call.get('failure_kind') for call in
                                 self.voice_timings[turn_key][1].get('jev_calls', ()))))):
            return paused_id

    def _tag_initiative(self, envelope, metrics, *, passive):
        batch = self.wake_batches.get(envelope.input_id, ((),))[0]
        from jshi.sayhello.visual import question_link
        for signal in batch:
            for item in signal.opportunities:
                if link := question_link(item):
                    metrics['field_question'] = link
        if target := next((w.place_target for w in batch if getattr(w, 'place_target', None)), None):
            metrics['place_target'] = target
        if key := next((w.return_key for w in batch if getattr(w, 'return_key', None)), None):
            metrics['return_key'] = key
        if (passive and batch and not envelope.tool_event_ids and not envelope.current_utterances
                and all(o.source_kind in {'perception', 'field'} for w in batch for o in w.opportunities)
                and all(w.source in {'timer', 'perception', 'visual_contact'} for w in batch)):
            metrics['passive_review'] = True
            if expiry := min((s.expires for s in batch if _instant_contact(s) and s.expires), default=None):
                metrics['contact_expires'] = expiry

    def _passive_review(self, key):
        return (self.voice_timings.get(key, (None, {}))[1].get('passive_review')
                and key not in self._watch_turns and key not in self.covering_expressions
                and key not in self.tool_notice_deliveries and not self.reply_input_ids.get(key))

    async def _field_question_can_play(self, link):
        scene = self._current_audience(visual_only=True)
        current = await asyncio.to_thread(self.sayhello.field_question_current, self.subject_id, link, scene)
        organizer = getattr(getattr(self.process, 'vision', None), 'field_organizer', None)
        if current and callable(getattr(organizer, 'field_question_current', None)):
            current = await asyncio.to_thread(organizer.field_question_current, self.subject_id, link, time())
        return current and scene == self._current_audience(visual_only=True)

    async def _start_plan(self, items, object_id, epoch, turn_key) -> None:
        origin = self._reply_origins.get(turn_key, {})
        binding = self.covering_expressions.get(turn_key)
        metrics = self.voice_timings.get(turn_key, (None, {}))[1]
        if (link := metrics.get('field_question')) and not await self._field_question_can_play(link):
            self.retired_turns[turn_key] = 'field_question_no_longer_current'
            self.slow_work.finish(turn_key, failed=False)
            self._expression_receipt(turn_key)
            return
        if metrics.get('route') == 'self_reply':
            call = next(iter(metrics.get('jev_calls', ())), {})
            if call.get('visual_delivery_check') and not await self._visual_review_still_current(call['visual_delivery_check']):
                self.retired_turns[turn_key] = 'visual_evidence_stale'
                self.record('jev_reply_withheld', {'reason': '准备起播时已无法核对当时的画面', 'turn_key': turn_key})
                self._expression_receipt(turn_key)
                return
            if ('shared_scene_revision' in call and
                    tuple(call['shared_scene_revision']) != self._shared_scene_revision()):
                self.record('jev_reply_withheld', {'reason': '排队期间认识已更新，旧直接回答不再交付'})
                self._expression_receipt(turn_key)
                return
        # The final camera check can yield while local measurements arrive.
        # Check user priority and expiry after it, immediately before admission.
        if self._passive_review(turn_key):
            expired = metrics.get('contact_expires') and self.wakeups.clock() >= metrics['contact_expires']
            if (expired or self.last_input_at > self.voice_timings[turn_key][0] or self.speech_active()
                    or not self.input_idle.is_set()):
                self.retired_turns[turn_key] = 'visual_contact_expired' if expired else 'user_spoke_during_review'
                # An expired observation owes no answer. Do not leave it in
                # the failed-work retry queue as an unanswered human request.
                self.slow_work.finish(turn_key, failed=not expired)
        if self.closed or epoch != self.epoch or turn_key in self.retired_turns:
            self.record('voice_answer_discarded', {'turn_key': turn_key,
                'input_ids': self.reply_input_ids.get(turn_key, []),
                'reason': self.retired_turns.get(turn_key, 'closed' if self.closed else 'epoch_changed')})
            self._expression_receipt(turn_key)
            return
        if binding:
            state = (self.slow_work.claim_state(binding[0])
                     if self.covering_expressions.get(turn_key) == binding else 'stale')
            if state == 'waiting':
                self.waiting_expressions[turn_key] = (items, object_id, epoch, turn_key)
                return
            if state == 'stale':
                self._expression_receipt(turn_key)
                return
        self._yield_ordinary_contact('answer_ready', turn_key)
        if not self._slow_delivery_allowed(turn_key):
            self._hold_slow_delivery(turn_key, 'verbal', self._start_plan, items, object_id, epoch, turn_key)
            return
        self.answer_status[turn_key] = 'ready'
        if work := self.slow_work.by_key.get(turn_key):
            work.note_candidate(items)
        if self.entry_scheduler.schedule.blocks_start():
            matter = self.entry_scheduler.schedule.current()
            self.record('voice_answer_deferred', {'reason': 'schedule_block', 'turn_key': turn_key,
                'input_ids': self.reply_input_ids.get(turn_key, []),
                'pending_inputs': list(matter.pending) if matter else [],
                'unclear': bool(matter and matter.unclear),
                'cancelled': bool(matter and matter.cancelled),
                'asr_pending': bool(matter and matter.asr_pending),
                'reasons': list(matter.reasons) if matter else []})
            if len(self.pending_plans) == self.pending_plans.maxlen:
                self._expression_receipt(turn_key)
                await self.emit("notice", text="待播回应较多，暂不增加新语音。")
                return
            self.pending_plans.append((items, object_id, epoch, turn_key))
            return
        # A redirected answer can only take the floor from the exact player
        # it was asked to replace, after its own delivery checks have passed.
        current = self.delivery.current
        if (current and self.delivery.accepts(current.reply_id) and self.reply_input_ids.get(turn_key)
                and self._passive_review(self.reply_epochs.get(current.reply_id))
                and not self._is_waiting_ack(turn_key) and not self.pending_voice):
            await self.apply_reviewed_playback(current.reply_id, 'stop', ids=self.reply_input_ids[turn_key])
            return await self._start_plan(items, object_id, epoch, turn_key)
        if paused_id := self._redirected_player(turn_key, object_id):
            await self.apply_reviewed_playback(paused_id, 'stop', ids=self.reply_input_ids[turn_key])
            # Sending stop yields to the socket. Recheck the epoch and all permits.
            return await self._start_plan(items, object_id, epoch, turn_key)
        # If an earlier reply is still paused when a fresh reply for a newer user
        # turn is ready to speak, settle the paused reply as stopped (preserving
        # played/partial/pending text for the model) instead of resuming a stale tail.
        if (current and self.delivery.accepts(current.reply_id)
                and self.delivery.snapshot().get("state") == "paused"
                and self.reply_input_ids.get(turn_key)
                and self.reply_epochs.get(current.reply_id) != turn_key
                and not self._is_waiting_ack(turn_key)):
            await self.apply_reviewed_playback(current.reply_id, 'stop', ids=self.reply_input_ids[turn_key])
            return await self._start_plan(items, object_id, epoch, turn_key)
        from jshi.voice.delivery import sentences
        key = self.session_id + ':' + str(turn_key)
        # Waiting acknowledgements are already scheduled by the host. Keep their wording
        # visible to main cognition without waiting for player playback receipts.
        hide = self.voice_timings.get(turn_key, (None, {}))[1].get('route') != 'waiting_ack'
        prior = self._prior_speech(turn_key)
        busy = self.delivery.snapshot().get("state") in {"queued", "playing", "paused"}
        if prior and not busy and prior.completed and len(items) == 1:
            from jshi.voice.wait_ack import remaining_speech
            item = items[0]
            if set(item.target_ids or (object_id,)) == {prior.object_id} and prior.object_id:
                rest = remaining_speech(item.text, prior.snapshot()['played_text'],
                                        acknowledgment=self._is_waiting_ack(self.reply_epochs.get(prior.reply_id)))
                if not rest:
                    self.answer_status[turn_key] = 'silent'
                    self.slow_work.finish(turn_key, calculation=False)
                    return
                if rest != item.text:
                    items = (replace(item, text=rest),)
        # Wait for the acknowledgment receipt before fixing the formal segment numbers.
        claim = getattr(self, '_early_claim', None)
        provisional = bool(claim and claim.get('turn_key') == turn_key)
        if not (busy and prior):
            self.dialogue.plan(self.subject_id, key, self.session_id,
                               [segment for item in items for segment in sentences(item.text)],
                               input_ids=self.reply_input_ids.get(turn_key, ()),
                               hide_until_played=hide, owner='' if provisional else object_id)
        if busy:
            self.record('voice_answer_deferred', {'reason': 'player_busy', 'turn_key': turn_key,
                'input_ids': self.reply_input_ids.get(turn_key, []),
                'playing_reply_id': self.delivery.snapshot().get('reply_id')})
            if len(self.pending_plans) == self.pending_plans.maxlen:
                self._expression_receipt(turn_key)
                await self.emit("notice", text="待播回应较多，暂不增加新语音。")
                return
            self.pending_plans.append((items, object_id, epoch, turn_key))
            return
        main_claim = self._main_speech_claims.get(turn_key)
        if main_claim and main_claim.get('reply_id') not in ('', 'pending'):
            # A delayed plan cannot create another player for the same stream.
            return
        text = "\n".join(i.text for i in items)
        d = self.delivery.begin(text, object_id, items=items)
        if work := self.slow_work.by_key.get(turn_key):
            work.candidate_reply = ''
        self.redirected_pause = None
        schedule = self.entry_scheduler.schedule
        schedule.add_answer(d.reply_id, schedule.capture().input_version)
        self.dialogue.bind(key, d.reply_id)
        if self.voice_timings.get(turn_key, (None, {}))[1].get('route') in {'self_reply', 'waiting_ack'}:
            self.direct_reply_ids.add(d.reply_id)
        self.reply_records[turn_key] = d
        if provisional:
            d.recipient_pending = True
            claim['reply_id'] = d.reply_id
        if main_claim:
            main_claim['reply_id'] = d.reply_id
        self.reply_epochs[d.reply_id] = turn_key
        # A long-running voice session should not retain every synthesized reply.
        if len(self.reply_records) > 32:
            for old in list(self.reply_records)[:-32]:
                old_reply = self.reply_records.pop(old)
                self._watch_turns.pop(old, None)
                self.direct_reply_ids.discard(old_reply.reply_id)
                self.reply_epochs.pop(old_reply.reply_id, None)
                self.slow_ack_owners.pop(old, None)
                self.tool_handling.pop(old, None)
        if self.pending_voice:
            self.delivery.pause()
        reply_sent_at_ms = time()*1000
        reply_kind = ('waiting_ack' if self.voice_timings.get(turn_key, (None, {}))[1].get('route') == 'waiting_ack'
                      else 'answer')
        for iid in self.reply_input_ids.get(turn_key, ()):
            if reply_kind == 'waiting_ack':
                self.stamp_pipeline(iid, waiting_reply_sent_at_ms=reply_sent_at_ms)
            else:
                self.stamp_pipeline(iid, reply_sent_at_ms=reply_sent_at_ms)
        reply_items = []
        for item in items:
            row = asdict(item)
            row['target_labels'] = [self.reply_target_name(target) for target in item.target_ids]
            reply_items.append(row)
        inputs = list(self.reply_input_ids.get(turn_key, ()))
        sent = await self.emit("reply", reply_id=d.reply_id, text=text, paused=self.pending_voice,
                        reply_kind=reply_kind, sent_at_ms=reply_sent_at_ms,
                        input_ids=inputs,
                        turn_key=list(turn_key),
                        generated_at_ms=self.voice_timings.get(turn_key, (None, {}))[1].get('reply_ready_at_ms'),
                        items=reply_items)
        if inputs:
            self.record('response_delivery', {
                **origin,
                'input_ids': inputs, 'reply_id': d.reply_id, 'medium': 'audio',
                'segments': len(d.texts), 'state': 'sent' if sent else 'unsent',
                'kind': ('early_reply' if provisional else 'waiting_ack' if reply_kind == 'waiting_ack'
                         else 'self_reply' if metrics.get('route') == 'self_reply' else 'main')})
        if self.closed or self.output_disconnected or not self.delivery.accepts(d.reply_id):
            self._expression_receipt(turn_key)
            return
        # The player now knows the validated plan and its reply ID. Start TTS
        # while publishing timing data instead of waiting for diagnostic I/O.
        owner = claim if provisional else main_claim
        feed = owner.get('feed') if owner and owner['turn_key'] == turn_key else None
        self.tts_task = asyncio.create_task(self._synthesize(d, feed) if feed else self._synthesize(d))
        self.attention.engage(t for item in items for t in item.target_ids)
        self.record("voice_delivery", self.delivery.snapshot())
        await self.publish_pipeline(self.reply_input_ids.get(turn_key, ()))

    async def _next_plan(self):
        if self.entry_scheduler.schedule.blocks_start():
            return
        if self.redirected_pause:
            for index, plan in enumerate(self.pending_plans):
                if self._redirected_player(plan[3], plan[1]):
                    del self.pending_plans[index]
                    await self._start_plan(*plan)
                    return
        snap = self.delivery.snapshot()
        if snap.get("state") == "completed" and snap.get("reply_id"):
            done_key = self.reply_epochs.get(snap["reply_id"])
            if preview := self._after_ack_previews.pop(snap['reply_id'], None):
                # The formal answer may already have won while this ack played.
                # _begin_early_main rechecks that, the recipient and the turn.
                await self._begin_early_main(*preview)
            done_started = self.voice_timings.get(done_key, (None, {}))[0] if done_key is not None else None
            # A transition is part of its own answer, not a newer answer that
            # can supersede a queued main plan.
            if (done_started is not None and self.reply_input_ids.get(done_key)
                    and not self._is_waiting_ack(done_key)):
                prev_done = getattr(self, '_last_completed_reply_started', None)
                if prev_done is None or done_started > prev_done:
                    self._last_completed_reply_started = done_started
                    ticket = self.slow_work.ticket(self.reply_input_ids[done_key])
                    self._last_completed_reply_review = max(ticket.values(), default=None)
        while self.pending_plans and self.delivery.snapshot().get("state") in {None, "completed", "failed", "stopped"}:
            plan = self.pending_plans.popleft()
            plan_key = plan[3]
            plan_started = self.voice_timings.get(plan_key, (None, {}))[0]
            last_done = getattr(self, '_last_completed_reply_started', None)
            # A quick answer can finish first while explicitly preserving an
            # independent request. Only its own review can override the clock.
            work = self.slow_work.by_key.get(plan_key)
            kept = (work and not work.closed and not work.needs_coverage_review
                    and work.disposition == 'keep' and work.last_review
                    and work.last_review == getattr(self, '_last_completed_reply_review', None))
            if (plan_started is not None and last_done is not None
                    and plan_started < last_done and not kept
                    and self.reply_input_ids.get(plan_key)):
                self.record('voice_answer_discarded', {
                    'turn_key': plan_key,
                    'input_ids': self.reply_input_ids.get(plan_key, []),
                    'reason': 'superseded_by_newer_reply',
                })
                self.answer_status[plan_key] = 'superseded'
                self._expression_receipt(plan_key)
                continue
            await self._start_plan(*plan)
            if self.entry_scheduler.schedule.blocks_start():
                break

    async def _wait_first_audio_review(self, d, key, measured):
        """Don't let the TTS round trip race a newer input's playback decision."""
        owner = self._slow_key(key)
        work = self.slow_work.by_key.get(owner)
        started = None
        intake = getattr(self, 'recovery_intake', None) if measured and not d.started_at_ms else None
        source_end = max((row.end_ms for iid in self.reply_input_ids.get(key, ())
                          if (row := self.input_records.get(iid, {}).get('transcript'))), default=0)
        while self.delivery.accepts(d.reply_id) and not self.closed:
            self._yield_ordinary_contact('first_packet', owner)
            if work and (work.pending or owner in self.slow_flush_held):
                # The reviewing task applies stop/pause/continue before releasing
                # its hold. An unrelated flush must not release this packet.
                self._audio_review_changed.clear()
                ready = self._audio_review_changed
            elif (not work and measured and measured[1].get('route') in {'self_reply', 'waiting_ack'}
                  and self.last_input_at > measured[0] and not self.input_idle.is_set()):
                # Direct replies have no W ticket. Only newer speech can block
                # them, never their own still-finishing entry judgment.
                ready = self.input_idle
            elif intake and source_end and (guard := intake.pending_after(source_end)):
                # Rejudging an older turn can start *after* new speech. Compare
                # audio spans, not generation timestamps. This budget applies
                # only to unconfirmed sound, never an accepted input's review.
                remaining = self.entry_scheduler.schedule.asr_wait_s - (monotonic() - guard.started)
                if remaining <= 0:
                    break
                started = started or monotonic()
                self.record('voice_first_audio_recovery', {'reply_id': d.reply_id,
                    'source_end_ms': source_end, 'candidate_ms': guard.scope})
                try:
                    await asyncio.wait_for(guard.resolved.wait(), remaining)
                except TimeoutError:
                    intake = None
                continue
            else:
                break
            if started is None:
                started = monotonic()
                self.record('voice_first_audio_deferred', {'reply_id': d.reply_id, 'turn_key': key,
                    'pending_inputs': list(work.pending) if work else []})
            await ready.wait()
        if started is not None and measured:
            measured[1]['first_audio_review_wait_ms'] = round((monotonic() - started) * 1000)
        return not self.closed and self.delivery.accepts(d.reply_id)

    async def _synthesize(self, d, feed=None) -> None:
        synthesis_started = monotonic()
        key = self.reply_epochs.get(d.reply_id)
        refs = self._watch_turns.get(key)
        question = self.voice_timings.get(key, (None, {}))[1].get('field_question')
        organizer = None
        audio_sent = False
        try:
            segment = 0
            while segment < len(d.texts):
                if self.closed or not self.delivery.accepts(d.reply_id):
                    return
                text = d.texts[segment]
                check_watch = bool(refs)
                check_question = bool(question)
                from jshi.voice.tts_retry import sentence_audio
                stream = sentence_audio(self.cloud, text,
                    is_current=lambda: self.delivery.accepts(d.reply_id) and not self.closed,
                    on_retry=lambda error: self.record('voice_tts_retry',
                        {'reply_id': d.reply_id, 'segment': segment, 'error_type': error, 'audio_sent': False}))
                try:
                    async for pcm in stream:
                        if not self.delivery.accepts(d.reply_id):
                            return
                        measured = self.voice_timings.get(key)
                        if not audio_sent:
                            packet_received = monotonic()
                            if not await self._wait_first_audio_review(d, key, measured):
                                return
                        if check_watch:
                            organizer = getattr(refs, 'port', None) or getattr(
                                getattr(self.process, 'vision', None), 'field_organizer', None)
                            # Cancelling synthesis cannot cancel an in-flight database write.
                            # Queue the final receipt behind it, even when playback stops now.
                            reserved = organizer and await asyncio.shield(self._receipt_worker(
                                d.reply_id, organizer.reserve_watch_speech,
                                self.subject_id, self.session_id, refs, d.reply_id))
                            if not self.delivery.accepts(d.reply_id):
                                return
                            if not reserved:
                                if self.delivery.stop('watch_changed'):
                                    self._notify_fast_playback(d, final=True)
                                self.answer_status[key] = 'failed'
                                self._expression_receipt(key)
                                await self.emit('stop', reply_id=d.reply_id, reason_id='watch_changed')
                                await self._next_plan()
                                return
                            check_watch = False
                        if check_question:
                            # TTS may stall or retry. Recheck before the first packet
                            # of each sentence, including a question after a greeting.
                            allowed = await self._field_question_can_play(question)
                            if self.closed or not self.delivery.accepts(d.reply_id):
                                return
                            if not allowed:
                                reason = 'field_question_no_longer_current'
                                self.retired_turns[key] = reason
                                self.delivery.stop(reason)
                                self._notify_fast_playback(d, final=True)
                                self.answer_status[key] = 'superseded'
                                self.slow_work.finish(key, calculation=False)
                                receipt = d.snapshot()
                                self._expression_receipt(key, played=receipt['played_text'], partial=receipt['partial_text'])
                                await self.emit('stop', reply_id=d.reply_id, reason_id=reason)
                                await self._next_plan()
                                return
                            check_question = False
                        first_packet = bool(not audio_sent and measured and 'first_audio_ms' not in measured[1])
                        if first_packet:
                            measured[1]['first_audio_ms'] = round((monotonic() - measured[0]) * 1000)
                            measured[1]['synthesis_first_packet_ms'] = round((packet_received - synthesis_started) * 1000)
                            self.record('voice_tts_first_packet', {
                                'reply_id':d.reply_id, 'segment':segment, 'at_ms':time()*1000,
                                'synthesis_first_packet_ms':measured[1]['synthesis_first_packet_ms'],
                                'reply_ready_at_ms':measured[1].get('reply_ready_at_ms'),
                                'transport':{k:v for k,v in getattr(getattr(self.cloud,'_tts',None),'last_metrics',{}).items() if k.endswith('_ms')}})
                        packet_at_ms = time()*1000 if first_packet else None
                        sent = await self.emit("audio", reply_id=d.reply_id, segment=segment,
                                        text=text, pcm=base64.b64encode(pcm).decode(), rate=self.cloud.config.template.sample_rate)
                        if refs and not sent:
                            return
                        audio_sent = True
                        if first_packet:
                            turn_key = self.reply_epochs.get(d.reply_id)
                            self.trace_voice_stage('audio_first_emit_complete', reply_id=d.reply_id, turn_key=turn_key,
                                input_ids=self.reply_input_ids.get(turn_key, []), tts_packet_at_ms=packet_at_ms,
                                synthesis_first_packet_ms=measured[1]['synthesis_first_packet_ms'])
                finally:
                    await stream.aclose()
                if not self.delivery.accepts(d.reply_id):
                    return
                # PCM is already playing. Publish the next segment before permitting
                # a final ACK, so a pause in generation cannot complete this reply.
                while feed and segment + 1 == len(d.texts):
                    tail = await feed.more.get()
                    if self.closed or not self.delivery.accepts(d.reply_id):
                        return
                    if tail is None:
                        feed = None
                        break
                    if not feed.quick and not await self._wait_first_audio_review(d, key, None):
                        return
                    from jshi.voice.delivery import sentences
                    tail = self.restore_codes(tail)
                    extra = sentences(tail, continuation=True)
                    if extra:
                        with self.delivery.lock:
                            d.texts += extra
                            d.segment_matters += ((),) * len(extra)
                            if d.targets:
                                d.targets += (d.targets[-1],) * len(extra)
                        self.dialogue.extend_reply(d.reply_id, extra)
                        await self.emit('reply_append', reply_id=d.reply_id, text=tail)
                await self.emit("segment_end", reply_id=d.reply_id, segment=segment)
                segment += 1
            self.delivery.generated(d.reply_id)
            if d.state == 'completed':
                self._notify_fast_playback(d, final=True)
            self.record("voice_delivery", self.delivery.snapshot())
            self._confirm_tool_delivery(self.reply_epochs.get(d.reply_id))
            await self.emit("audio_end", reply_id=d.reply_id)
            await self._next_plan()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logging.getLogger(__name__).exception("Voice synthesis failed")
            self.delivery.fail(d.reply_id, str(exc))
            self._notify_fast_playback(d, final=True)
            notices = self.tool_notice_deliveries.pop(self.reply_epochs.get(d.reply_id), ())
            if notices:
                self.process.tool_service.work_index.retry_interrupted_notices(notices)
            key = self.reply_epochs.get(d.reply_id)
            self.answer_status[key] = 'failed'
            self.slow_work.finish(key, calculation=False, failed=True)
            self._expression_receipt(key, played=d.snapshot()['played_text'], partial=d.snapshot()['partial_text'])
            self.record("voice_delivery", self.delivery.snapshot())
            if d.reply_id not in self.direct_reply_ids:
                self.process.note_scene_delivery(self.subject_id, f"failed:{d.reply_id}",
                    "（播放器交付失败）" + json.dumps(self.delivery.snapshot(), ensure_ascii=False)
                    + "；partial_text未确认整句播完，pending_text尚未播放。")
            await self.emit("stop", reply_id=d.reply_id)
            await self.emit("notice", device_notice=True, text=f"语音合成失败，文字回应已保留：{exc}")
            await self.flush_slow_work()
            await self._next_plan()
        finally:
            # After even one packet, missing receipts are ambiguous. Never blindly replay it.
            if organizer and not audio_sent:
                await asyncio.shield(self._receipt_worker(
                    d.reply_id, organizer.release_unsent_watch_speech,
                    self.subject_id, self.session_id, d.reply_id))

    def _completed_answers(self, iid, version):
        """Only a final reply to this single input and ASR revision proves delivery."""
        source = self.input_records.get(iid, {})
        if (not source.get('answered') or source.get('superseded_by')
                or source.get('revision_version', 0) != version):
            return
        for key, ids in self.reply_input_ids.items():
            if (ids == [iid] and self.answer_status.get(key) == 'completed'
                    and key not in self.retired_turns and not self._is_waiting_ack(key)
                    and self._reply_origins.get(key, {}).get('source_versions', {}).get(iid) == version):
                yield key

    def _is_waiting_ack(self, key):
        return (key in self.slow_ack_owners or isinstance(key, str) and key.startswith('ack-')
                or self.voice_timings.get(key, (None, {}))[1].get('route') == 'waiting_ack')

    def _note_name_question(self, reply, n, recipient):
        from jshi.voice.name_spelling import note_spelling_question
        self.identities.name_question_played(recipient, reply.texts[n])
        note_spelling_question(self.identities.acquaintance, self.subject_id, recipient,
                               f'{reply.reply_id}:{n}', reply.texts[n], 'audio')

    def _save_played_segment(self, ledger, reply_id, segment, targets, at_ms):
        """Preserve ACK order even across replies, independently of the slow scene writer."""
        previous = self._played_write
        subject, targets = self.subject_id, tuple(targets)

        async def persist():
            try:
                if previous is not None:
                    await previous
                await asyncio.to_thread(
                    ledger.append_subject_reply, subject, text_raw=segment,
                    occurred_at=datetime.fromtimestamp(at_ms / 1000, timezone.utc),
                    mentioned_object_ids=targets, objects={t: t for t in targets},
                    response_statuses=('verbal',), state_delta={'voice_reply_id': reply_id, 'delivery': 'played'})
            except Exception:
                logging.getLogger(__name__).exception('Failed to persist played segment for %s', reply_id)
            finally:
                if self._played_write is asyncio.current_task():
                    self._played_write = None

        # close() drains these tasks before closing the activity ledger.
        self._played_write = self._background(persist())
        return self._played_write

    async def acknowledge(self, payload: dict, *, phone_echo=None, wait_for_ledger=True) -> None:
        playback_ack_received_at_ms = time()*1000
        n = int(payload.get('segment', -1))
        phase = payload.get('phase', '')
        if self.delivery.acknowledge(str(payload.get('reply_id', '')), n, phase):
            # The final ACK releases the player. Publish all playback facts for
            # this reply before awaiting I/O that may let a new reply take over.
            d = self.delivery.current
            snap = d.snapshot()
            key = self.reply_epochs.get(d.reply_id)
            measured = self.voice_timings.get(key)
            if measured and phase in {'started', 'completed'}:
                self.wakeups.return_started(measured[1].get('return_key'))
            direct = d.reply_id in self.direct_reply_ids
            finished = len(d.completed) == len(d.texts)
            segment = d.texts[n]
            if phone_echo is not None:
                phone_echo.played(d.reply_id, n, phase, segment, self.sample_source.receipt_wall.samples // 16)
            self.record('voice_playback_clock', {'reply_id': d.reply_id, 'segment': n, 'phase': phase,
                'browser_at_ms':payload.get('browser_at_ms'), 'received_at_ms': playback_ack_received_at_ms,
                'audio_received_at_ms':payload.get('audio_received_at_ms'),
                'audio_wait_ms':payload.get('audio_wait_ms')})
            self.answer_status[key] = 'completed' if finished else 'playing'
            if finished and key not in self.retired_turns and not self._is_waiting_ack(key):
                for iid in self.reply_input_ids.get(key, ()):
                    if iid in self.input_records:
                        self.input_records[iid]['answered'] = True
            targets_by_segment = [set(targets or (d.object_id,)) for targets in d.targets]
            recipients = set.intersection(*targets_by_segment) if targets_by_segment else {d.object_id}
            if binding := self.covering_expressions.get(key):
                for target in self.slow_work.claim_works(binding[0]):
                    target.note_playback(d.reply_id, snap['played_text'], snap['partial_text'],
                                         audience=self._playback_audience(d))
            if key in self.slow_ack_owners:
                acknowledgment_owner = self.slow_work.by_key.get(self.slow_ack_owners[key])
                if acknowledgment_owner:
                    acknowledgment_owner.note_playback(d.reply_id, snap['played_text'], snap['partial_text'],
                                                       acknowledgment=True, audience=self._playback_audience(d))
            work = self.slow_work.by_key.get(key)
            if work:
                work.note_playback(d.reply_id, snap['played_text'], snap['partial_text'], audience=self._playback_audience(d))
                work.phase = '正在交付'
                if finished:
                    remainder = self.slow_work.finish(key, calculation=False, delivered=True, recipients=recipients,
                                                      receipt_key=d.reply_id)
                    self._queue_remaining_work(remainder)
                    self._schedule_waiter_reviews()
            if measured and phase == 'started' and 'playback_start_ms' not in measured[1]:
                measured[1]['playback_start_ms'] = round((monotonic() - measured[0]) * 1000)
                self.trace_voice_stage('browser_playback_started', reply_id=payload.get('reply_id'), turn_key=key,
                    input_ids=self.reply_input_ids.get(key, []), browser_at_ms=payload.get('browser_at_ms'),
                    browser_audio_received_at_ms=payload.get('audio_received_at_ms'),
                    browser_ack_received_at_ms=playback_ack_received_at_ms)
            self.record('voice_delivery', snap)
            if phase != 'completed':
                return

            self.dialogue.played(d.reply_id, n)
            targets = d.targets[n] if d.targets else (d.object_id,)
            audience = targets or (d.object_id,)
            self.interaction_feedback.played(d.reply_id, n, segment, audience, self.reply_input_ids.get(key, ()))
            if len(audience) == 1 and not d.recipient_pending:
                self._note_name_question(d, n, audience[0])
            self.entry_scheduler.schedule.ack(d.reply_id, n, final=n == len(d.texts)-1, quick=direct)
            if self.face_question or self.unplayed_face_questions:
                candidate = self.unplayed_face_questions.get(key)
                if candidate:
                    candidate.acknowledge(key, segment, finished=finished)
                    if candidate.played:
                        self.face_question = self.unplayed_face_questions.pop(key)
                        if candidate.name_request():
                            self.last_face_name_question = candidate
                elif self.face_question and key != self.face_question.turn and ('？' in segment or '?' in segment):
                    self.face_question = None

            event_id = f'played:{d.reply_id}:{n}'
            self.played_history.append({'who': '匠石', 'basis': '已播出', 'text': segment, 'reply_id': d.reply_id,
                                        'targets': list(targets), 'at': playback_ack_received_at_ms})
            covered = direct and finished and key in self.covering_expressions
            played_write = None
            if direct:
                if measured:
                    self.jev_scene_store.append(event_id, {'p': '匠石', 'text': segment,
                        'basis': '等待接话已播出' if measured[1].get('route') == 'waiting_ack' else 'JEV回复已播出',
                        'at': playback_ack_received_at_ms})
                    self.process.note_scene_delivery(self.subject_id, event_id, '已播｜匠石：' + segment)
                self._notify_fast_playback(d, final=(d.state == 'completed'))
                if covered:
                    self._expression_receipt(key, delivered=True, played=snap['played_text'], recipients=recipients)
            else:
                if d.state == 'completed':
                    self._record_main_playback(d)
                recall_metrics = measured[1] if measured else {}
                status = 'played' if d.state == 'completed' else 'partially_played'
                recall_metrics['recall_delivery_status'] = status
                if recall_metrics.get('recall_activity_id'):
                    self.process.note_recall_delivery(recall_metrics['recall_activity_id'], status)
                self.process.note_scene_delivery(self.subject_id, event_id, '已播｜匠石：' + segment)
                self._schedule_played_write(d.reply_id, finished=finished)
                self.jev_scene_store.append(event_id,
                    {'p': '匠石', 'text': segment, 'basis': '已播出', 'at': playback_ack_received_at_ms,
                     'targets': [self.assign_code(oid, self.code_labels.get(oid, '')) for oid in targets]})
                ledger = getattr(self.process, 'activity_ledger', None)
                if ledger is not None:
                    played_write = self._save_played_segment(ledger, d.reply_id, segment, targets,
                                                             playback_ack_received_at_ms)
                self._confirm_tool_delivery(key)
                if d.state == 'completed':
                    self._settle_sayhello_delivery(d)

            if wait_for_ledger and finished and (job := self._receipt_tasks.get(d.reply_id)):
                await asyncio.shield(job)
            questions = getattr(self.process, 'situation_questions', None)
            if finished and key is not None and questions:
                # Main cognition can finish persisting its question after short audio has already played.
                activity = key if isinstance(key, str) else (measured[1].get('recall_activity_id') if measured else None)
                words = ''.join(d.texts)
                if activity:
                    # Phone PCM and playback ACKs share a reader. A SQLite
                    # write lock can outlast the entire capture drain budget.
                    if wait_for_ledger:
                        await asyncio.to_thread(questions.acknowledge, self.subject_id, activity, words,
                                                medium='audio', receipt_id=d.reply_id)
                    else:
                        self._receipt_worker(d.reply_id, questions.acknowledge, self.subject_id,
                                             activity, words, medium='audio', receipt_id=d.reply_id)
                else:
                    self.question_playback[key] = (d.reply_id, words)
                    if len(self.question_playback) > 32:
                        self.question_playback.pop(next(iter(self.question_playback)))
            if covered:
                await self.flush_slow_work()
            await self._next_plan()
            if wait_for_ledger and played_write is not None:
                await asyncio.shield(played_write)

    def _confirm_tool_delivery(self, epoch) -> None:
        d = self.reply_records.get(epoch)
        if d is None or d.state not in {'completed', 'failed', 'stopped'}:
            return
        pending = self.tool_handling.pop(epoch, None)
        if pending is None:
            return  # Fast playback can finish before the final model actions arrive.
        notices = self.tool_notice_deliveries.pop(epoch, ())
        snapshot = d.receipt()
        service = self.process.tool_service
        def settle():
            pending.settle(service, self.sayhello, self.subject_id, snapshot)
            if notices and snapshot['state'] != 'completed':
                service.work_index.retry_interrupted_notices(notices)
        self._receipt_worker(d.reply_id, settle)

    async def close(self, *, on_progress=None) -> None:
        if self._close_task is None:
            self.closed = True
            if self.continuation_check:
                self.continuation_check.cancel()
            self._close_task = asyncio.create_task(self._close_session(on_progress))
        elif self._close_task.done():
            return
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            # A cancelled request must not release the capture slot mid-cleanup.
            await asyncio.shield(self._close_task)
            raise

    async def _close_session(self, on_progress):
        from contextlib import contextmanager

        failures = []

        @contextmanager
        def stage(name):
            try:
                yield
            except Exception as exc:
                failures.append(exc)
                logging.getLogger(__name__).exception('Voice session cleanup failed: %s', name)

        def progress(name):
            if on_progress is not None:
                with stage('报告关闭进度'):
                    on_progress(name)

        progress('停止播放与入口')
        with stage('停止播放并保存中断记录'):
            await self.stop('connection closed')
        if self.estimate_bridge is not None:
            with stage('撤回工具预估订阅'):
                await self.estimate_bridge.close()
        with stage('停止预处理'):
            await self.preparation.close()
            await self.combined_recall.close()
        with stage('停止入口调度'):
            await self.entry_scheduler.close()
        self.pending_environment = None
        executor = getattr(self.process, 'reflection_executor', None)
        if executor and self._reflection_token:
            with stage('停止自省'):
                executor.detach(self._reflection_token)

        workers = [self.worker, self.judge_worker, self.autonomous_worker, self.turn_worker,
                   self.person_review_worker, *self.personal_prediction_jobs.values()]
        workers.extend(task for task in (self.environment_task, self.tts_task) if task is not None)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self.personal_prediction_jobs.clear()
        if self.background_tasks:
            progress('等待登记或诊断任务结束')
            await asyncio.gather(*self.background_tasks, return_exceptions=True)
        # stop() may have failed before draining the queues. Producers have now exited.
        with stage('结算待处理发言'):
            for row in self._discard_pending_input():
                self._save_stopped_input(row)
        for input_id in tuple(self.wake_batches):
            with stage('退还待处理事项'):
                self._finish_wakeup(input_id, False)
        if self.parallel_identity is not None:
            with stage('结束声音身份处理'):
                await asyncio.to_thread(self.parallel_identity.close)
        self.input_records.clear()
        self.annotations.clear()
        with stage('停止人物复核'):
            self.person_review_executor.shutdown(wait=False, cancel_futures=True)
        with stage('停止音源准备'):
            self.audio_preparer.close()
        progress('等待已启动的主认知结束并保存')
        with stage('等待主认知'):
            await asyncio.to_thread(self.turn_executor.shutdown, wait=True, cancel_futures=True)
        if self.fast_memory_queue is not None and self.session_id:
            with stage('结算待入库快思考对话'):
                await asyncio.to_thread(
                    self.fast_memory_queue.settle_unconfirmed,
                    self.subject_id,
                    session_id=self.session_id,
                )
                ledger = getattr(self.process, 'activity_ledger', None)
                if ledger is not None:
                    await asyncio.to_thread(
                        self.fast_memory_queue.ingest_pending_to_ledger,
                        self.subject_id,
                        ledger,
                        session_id=self.session_id,
                        filter_trivial=True,
                        settled_only=False,
                    )
        notices = tuple(tid for ids in self.tool_notice_deliveries.values() for tid in ids)
        if notices:
            with stage('重新安排中断的工具通知'):
                self.process.tool_service.work_index.retry_interrupted_notices(notices)
        self.tool_notice_deliveries.clear()
        progress('保存待写片场')
        self._flush_played_write()
        try:
            await asyncio.wait_for(self.write_queue.join(), 60)
        except asyncio.TimeoutError:
            logging.getLogger(__name__).warning("写场在关闭时尚未完成")
        self.write_worker.cancel()
        await asyncio.gather(self.write_worker, return_exceptions=True)
        with stage('结束片场写入'):
            await asyncio.to_thread(self.write_executor.shutdown, wait=True, cancel_futures=True)
        # A timed-out JEV request only produces a discarded judgment. It does
        # not commit cognition/scene state, so reconnection need not await it.
        with stage('停止入口判断'):
            self.jev_executor.shutdown(wait=False, cancel_futures=True)
        progress('等待声音参考任务结束')
        for pool in (self.candidate_executor, self.sample_executor):
            with stage('结束声音参考任务'):
                await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)
        if self.sample_jobs:
            await asyncio.gather(*self.sample_jobs, return_exceptions=True)
        if failures:
            raise failures[0]


@dataclass
class TextPageState:
    scene_store: JEVSceneStore
    wakes: WakeQueue
    direct_replies: DirectReplyState
    interactions: dict = field(default_factory=dict)
    tool_retry: dict = field(default_factory=dict)
    pending_displays: dict = field(default_factory=dict)


def create_app(process, subject_id: str, config: VoiceConfig, jev=None, local=None, local_tts=None, online_speakers=None, *, speaker_models=None, trial_root=None, personal_speakers=None, phone_listener=None):
    from aiohttp import web, ClientSession, ClientTimeout, WSMsgType

    process.voice_config = config
    interfaces = process.voice_interfaces = voice_interfaces(config, local, local_tts)
    process.entry_model = getattr(jev, 'model', None)
    visual = getattr(process, 'vision', None)
    from jshi.voice.direct_reply import reply_state
    from jshi.voice.dialogue import dialogue_state
    dialogue = dialogue_state(process)
    from jshi.voice.recent_audio import RecentAudio
    recent_audio = RecentAudio(process.repository.path.parent/'recent_audio'/
        hashlib.sha256(subject_id.encode()).hexdigest()[:16])
    dialogue.import_history(subject_id, process.repository.list_history(subject_id, HistoryKind.FACT, 2000))
    app = web.Application(client_max_size=max(8 * 1024 * 1024, visual.config.max_image_bytes if visual else 0))
    from .capture import CaptureSources, DESKTOP
    captures = CaptureSources()
    process.capture_sources = captures
    devices = {}
    from .phone_device import PhoneExpressionDisplays
    phone_displays = PhoneExpressionDisplays()

    async def text_screen_actions(envelope, plan):
        actions = presentation_actions(process, envelope.screen_avatar, plan.items)
        await phone_displays.present(actions)
        return actions

    if visual:
        async def reset_live_capture(app):
            await asyncio.to_thread(visual.store.set_capture, subject_id, '')
        app.on_startup.append(reset_live_capture)
    cleanup_stage = ""
    registry_busy = False
    text_write_task = None
    pending_text_write = None
    text_write_error = ''
    from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter, scene_model_for
    scene_store = JEVSceneStore(process.repository.path.parent / 'jev_scenes' /
        hashlib.sha256(subject_id.encode()).hexdigest()[:16] / 'text-entry.json')
    text_jev_task = None
    text_jev_error = ''
    text_jev_writer = None
    active_conversation = None
    executor = getattr(process, 'reflection_executor', None)
    if executor is not None:
        async def host_reviews(app):
            # A pure text page has no VoiceConversation. A connected voice
            # session adds its own finer-grained busy callback to this worker.
            token = executor.start(subject_id, lambda: registry_busy or (
                captures.active is not None and active_conversation is None))
            try:
                yield
            finally:
                await asyncio.to_thread(executor.detach, token, wait=True)

        app.cleanup_ctx.append(host_reviews)
    model_notice_sink = None
    model_status_sink = None
    if personal_speakers is None:
        try:
            from jshi.voice.personal import PersonalSpeakers
            from jshi.voice.personal_store import PersonalStore
            personal_speakers = PersonalSpeakers(PersonalStore.subject_root(process.repository.path.parent, subject_id),
                                                process.profiles)
        except ImportError:
            logging.getLogger(__name__).info('Personal classifiers unavailable: install voice-personal extra')

    async def close_personal(app):
        if personal_speakers is not None:
            await asyncio.to_thread(personal_speakers.close)
    app.on_cleanup.append(close_personal)
    async def close_local_pipeline(app):
        if local is not None and hasattr(local, 'close'):
            await asyncio.to_thread(local.close)
    app.on_cleanup.append(close_local_pipeline)
    async def close_recent_audio(app):
        await asyncio.to_thread(recent_audio.close)
    app.on_cleanup.append(close_recent_audio)

    from jshi.subject.wakeups import WakeQueue, review_reason, tool_mode
    text_page = TextPageState(scene_store, WakeQueue(), reply_state(process))
    initiative_processing = False

    from jshi.voice.early_recall import CombinedRecall
    from jshi.memory.early import early_search
    text_recall = CombinedRecall()
    text_environment = EnvelopeJournal()

    async def judge_standalone(envelope, *, waiting_allowed=False):
        from jshi.voice.jev_scene import JEVSceneStore
        import hashlib
        scene_store = text_page.scene_store
        shared = process.pending_scene.shared_events(subject_id)
        shared_revision = tuple(row['id'] for row in shared)
        scene_store.sync_shared_events([row for row in shared if row['at'] >= time()*1000 - 300000])
        saved = scene_store.snapshot()
        codes, labels = dict(saved['codes']), dict(saved['labels'])
        selected_code = next((p for p, oid in codes.items() if oid == envelope.speaker.object_id), '')
        if not selected_code and envelope.speaker.method == 'user_selected':
            selected_code = f'P{max([int(p[1:]) for p in codes if p[1:].isdigit()] or [0])+1}'
            codes[selected_code] = envelope.speaker.object_id
            labels[envelope.speaker.object_id] = envelope.speaker.label
        material = scene_store.material_view(time()*1000)
        unwritten = material['events']
        prepare_started = monotonic()
        envelope = await asyncio.to_thread(pack_input, envelope, visual, subject_id)
        judge = jev or VoiceJEV()
        def capture(request):
            process._record_step_input(request, judge.model, subject_id=subject_id, activity_id='jev-'+envelope.input_id)
        from jshi.voice.wait_ack import wait_timing, model_key
        from jshi.voice.jev_material import task_context
        tasks = await asyncio.to_thread(task_context, process, subject_id, [envelope.speaker])
        generation = material['generation']
        from jshi.voice.jev_decision import entry_bridge
        from jshi.decision import decision_service
        from copy import copy
        original_judge = judge
        judge = copy(judge)
        judge._cooldown_owner = original_judge
        if isinstance(judge, VoiceJEV):
            judge.capability_process = process
            judge.capability_activity = 'jev-'+envelope.input_id
            judge.capability_refs = (envelope.input_id,)
            judge.capability_session_id = envelope.session_id
        from jshi.core.person_names import known_names, visual_labels
        field_labels = visual_labels(process.profiles, codes) if visual else {}
        packed = await asyncio.to_thread(packet, envelope, visual, subject_id, label=field_labels.get)
        envelope = text_environment.freeze(envelope, packed.get('visual_field'), code_of=lambda oid, name: selected_code if oid == envelope.speaker.object_id else '')
        packed['environment_scene'] = envelope.environment_inputs()
        from jshi.voice.situation import read_entry, apply_entry
        reading = await asyncio.to_thread(read_entry, process, subject_id, envelope, envelope.current_utterances,
                                          packed.get('environment'))
        if reading and isinstance(judge, VoiceJEV):
            judge._situation_guard = reading.question_guard({oid:code for code,oid in codes.items()})
        jev_started = monotonic()
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.voice.name_spelling import acquaintance_material
        relation = ({selected_code: acquaintance_material(acquaintance_store(process), subject_id, envelope.speaker.object_id)}
                    if selected_code and envelope.speaker.method == 'user_selected' else {})
        if getattr(judge, 'mode', '') == 'combined':
            text_recall.start_text(process, subject_id, envelope)
        result = await asyncio.to_thread(judge.decide_envelope, subject_id, envelope,
            {'_decision_entry': entry_bridge(decision_service(process)),
             '_situation_material': reading.material(four_sections=True, scene_text=material['scene'],
                 inputs={envelope.input_id:envelope.text, **{row.input_id:row.text for row in envelope.current_utterances}},
                 labels_by_id={oid:code for code,oid in codes.items()}) if reading else None,
             'state':'completed', 'unwritten':unwritten,
             **shared_material(material, codes, labels, now=time()*1000,
                 short_chat={**text_page.direct_replies.context(subject_id, [envelope.speaker.object_id],
                             allow_general=judge.mode != 'legacy'), 'person_code':selected_code or 'unknown'}),
             'conversation':dialogue.recent(subject_id, exclude={envelope.input_id}, include_ids=True),
             'task_context':tasks, 'selected_person_code':selected_code or 'P1',
             '_input_packet': packed,
             'named_people': known_names(codes, process.profiles),
             'acquaintance': relation,
             'waiting':wait_timing(process).guidance(model_key(process), allowed=waiting_allowed, mode='text')}, vision=visual, on_request=capture,
            is_current=lambda: scene_store.state['generation'] == generation
                and process.pending_scene.shared_revision(subject_id) == shared_revision)
        jev_finished = monotonic()
        if result.direct_reply and envelope.speaker.method == 'user_selected':
            from jshi.voice.name_spelling import finish_spelling_question
            options = acquaintance_store(process).spelling_options(subject_id, envelope.speaker.object_id)
            text, = finish_spelling_question([result.direct_reply], options)
            result = replace(result, direct_reply=text)
        from .voice_receipts import WatchRefs
        from jshi.situation.field_watches import speech_actions
        stale = scene_store.state['generation'] != generation or process.pending_scene.shared_revision(subject_id) != shared_revision
        if stale:
            text_recall.cancel('jev-' + envelope.input_id)
        entry, watch_refs = result, None
        if actions := getattr(result, 'watch_updates', ()):
            from jshi.situation.field_watches import completed_actions
            actions = completed_actions(actions, result.utterance_complete, [envelope.text])
            edits, versions = speech_actions(actions, getattr(reading, 'snap', None))
            entry = replace(result, watch_updates=tuple(edits))
            if (not stale and result.judged and not result.model_error and not result.routing_error
                    and result.route == 'self_reply' and result.direct_reply):
                watch_refs = WatchRefs(versions, actions, port=getattr(reading, 'organizer', None), conversational=True)
        await asyncio.to_thread(apply_entry, reading, entry, 'jev-'+envelope.input_id, stale=stale)
        record = judgment_record(result, input_ids=[envelope.input_id], mode=getattr(judge, 'mode', 'legacy'),
            ms=round((jev_finished-jev_started)*1000, 1), input_prepare_ms=round((jev_started-prepare_started)*1000, 1),
            prompt_activity_id='jev-'+envelope.input_id)
        record.update(direct_reply=result.direct_reply, waiting_reply=result.waiting_reply,
                      front_choice=result.front_choice, route=result.route)
        # An explicitly attributed text is a direct request even if the gate fails.
        # Preserve a valid stop and reject stale evidence rather than overriding it.
        fallback = bool(result.model_error and envelope.speaker.method == 'user_selected'
                        and result.control != 'stop' and record['failure_kind'] != 'stale')
        record['fallback_to_main'] = fallback
        record['gate_route'] = result.route
        if fallback:
            record.update(route='main', direct_reply='', waiting_reply='',
                          main_prompt_hint=None, control='keep')
        process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
            event_type='text_jev_diagnostics', content={'input': envelope.text, 'session_id': envelope.session_id,
                'input_id': envelope.input_id, **record}, source_ids=()))
        if result.model_error and not fallback:
            # Failure is never reported as a successful background/control decision.
            raise RuntimeError('入口判断失败（'+record['failure_kind']+'）：'+result.model_error)
        from jshi.recognition.acquaintance import acquaintance_store
        acquaintances=acquaintance_store(process)
        acquaintances.observe_text(subject_id,envelope.speaker.object_id,envelope.input_id,envelope.text,session=envelope.session_id)
        dialogue.input(subject_id, envelope.input_id, envelope.text, envelope.speaker.label,
                       actor_id=envelope.speaker.object_id, session=envelope.session_id)
        judgment = result.items[0] if result.items else None
        scene_store.append(envelope.input_id, {'text':envelope.text, 'at':time()*1000,
            'p': selected_code or 'unknown', 'source':envelope.source, 'basis':'统一输入信封',
            'entry_status':'completed' if result.judged else 'failed',
            'entry_interaction':result.interaction,
            'judgment': {'person':judgment.speaker_pick,'certainty':judgment.speaker_level,
                         'why':judgment.speaker_reason} if judgment else {}}, codes=codes, labels=labels)
        schedule_text_jev()
        utterance = SceneUtterance(envelope.text, envelope.speaker, 0, 0, input_id=envelope.input_id,
                                    received_at_ms=time()*1000, identity_note='统一信封来源：'+envelope.source)
        entry = dict(envelope.entry_timing)
        entry.update(input_prepare_ms=record['input_prepare_ms'], jev_ms=record['ms'],
                     jev_fallback=fallback, jev_failure_kind=record['failure_kind'])
        judged = replace(envelope, jev_calls=(record,), current_utterances=(utterance,), entry_timing=entry,
                         **dialogue.delivery_fields(subject_id, exclude={envelope.input_id} | process.pending_scene.input_ids(subject_id)))
        return judged, watch_refs

    async def flush_text_jev():
        nonlocal text_jev_error, text_jev_writer
        model = scene_model_for(process, jev)
        if text_jev_writer is None:
            text_jev_writer = JEVSceneWriter(model, process=process)
        text_jev_writer.model = model
        writer = text_jev_writer
        for _ in range(4):
            text_page.scene_store.sync_shared_events(process.pending_scene.shared_events(subject_id,
                since_ms=time()*1000 - 300000))
            snapshot = text_page.scene_store.snapshot()
            if not snapshot['events']:
                return
            prompt_activity_id = 'jev-scene-text-'+uuid4().hex
            try:
                main_reference = await asyncio.to_thread(process.person_review_scene, subject_id)
                main_scene = main_reference.get('committed_scene', '')
                from jshi.core.person_names import known_names
                snapshot['situation_session'] = 'web-text'
                snapshot['named_people'] = known_names(snapshot['codes'], process.profiles)
                from jshi.voice.jev_material import scene_task_context
                scene, _ = await asyncio.to_thread(writer.run, subject_id, snapshot, main_scene,
                    task_lookup=lambda events: scene_task_context(process, subject_id, events, snapshot['codes']),
                    on_request=lambda request: process._record_step_input(request, model,
                        subject_id=subject_id, activity_id=prompt_activity_id))
                text_page.scene_store.sync_shared_events(process.pending_scene.shared_events(subject_id,
                    since_ms=time()*1000 - 300000))
                accepted = await asyncio.to_thread(text_page.scene_store.commit, snapshot, scene)
                if accepted:
                    from jshi.voice.jev_scene import apply_scene_situation
                    await asyncio.to_thread(apply_scene_situation,snapshot,prompt_activity_id)
                text_jev_error = '' if accepted else '片场结果过期，事件保留'
            except Exception as exc:
                text_jev_error = str(exc)
                from jshi.voice.jev_errors import failure_details
                failure = snapshot.get('failure') or failure_details(exc, 'output_schema' if isinstance(exc, ValueError) else 'internal')
                process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                    event_type='text_jev_scene_failure', content={**failure,
                        'prompt_activity_id': prompt_activity_id,
                        'model_raw_chars': len(snapshot.get('model_raw', '')),
                        'model_raw': snapshot.get('model_raw', '')[:16000],
                        'snapshot_version': snapshot['version'], 'generation': snapshot['generation']}, source_ids=()))
                logging.getLogger(__name__).exception('Text JEV2 scene update failed; events retained')
                return

    def schedule_text_jev():
        nonlocal text_jev_task
        model = scene_model_for(process, jev)
        if model is not None and getattr(jev, 'mode', 'split') != 'legacy' and (text_jev_task is None or text_jev_task.done()):
            text_jev_task = asyncio.create_task(flush_text_jev())

    def record_text_jev_delivery(text, incoming, *, text_basis=''):
        if text.strip():
            dialogue.plan(subject_id, 'text:'+incoming.input_id, 'web-text', [text],
                          shown=not text_basis, text_basis=text_basis, owner=incoming.speaker.object_id)
        from jshi.recognition.acquaintance import acquaintance_store
        state = acquaintance_store(process)
        state.reply_delivered(subject_id,incoming.speaker.object_id,
            'text-question:'+incoming.input_id,text,medium='text')
        from jshi.voice.name_spelling import note_spelling_question
        note_spelling_question(state, subject_id, incoming.speaker.object_id, incoming.input_id, text, 'text')

        if getattr(jev, 'mode', 'split') == 'legacy' or not text.strip():
            return
        text_page.scene_store.append('text-response:'+incoming.input_id,
            {'p':'匠石', 'text':text, 'at':time()*1000,
             'basis':text_basis or '文字回应已安排发送，未确认页面显示或阅读'})
        schedule_text_jev()

    async def flush_text_scene():
        nonlocal pending_text_write, text_write_error
        while pending_text_write is not None:
            write = pending_text_write
            pending_text_write = None
            try:
                ok = await asyncio.to_thread(write)
                text_write_error = '' if ok is not False else '写场未完成，材料仍保留待重试'
            except Exception as exc:
                text_write_error = str(exc)
                logging.getLogger(__name__).exception('Background text scene write failed')

    def schedule_text_scene():
        nonlocal pending_text_write, text_write_task
        write = process.take_deferred_write()
        if write is None:
            return
        # A flush reads all pending turns, so coalesce wakeups while one is running.
        pending_text_write = write
        if text_write_task is None or text_write_task.done():
            text_write_task = asyncio.create_task(flush_text_scene())

    async def finish_text_writes(app):
        await text_recall.close()
        if text_jev_task is not None:
            await asyncio.shield(text_jev_task)
        if text_write_task is not None:
            await asyncio.shield(text_write_task)

    app.on_cleanup.append(finish_text_writes)
    async def close_memory(app):
        settle = getattr(getattr(process, "memory_control", None), "close", None)
        try:
            if callable(settle):
                await asyncio.to_thread(settle)
        finally:
            backend = getattr(process.memory, '_backend', process.memory)
            close = getattr(backend, 'close', None)
            if callable(close):
                await asyncio.to_thread(close)
    app.on_cleanup.append(close_memory)
    self_tests = {}
    trial = None
    if speaker_models and trial_root:
        from jshi.voice.comparison import SpeakerTrial
        trial = SpeakerTrial(trial_root, speaker_models)

    async def page(request):
        return web.FileResponse(Path(__file__).with_name("voice_ui.html"), headers={"Cache-Control": "no-cache"})

    async def current_situation(request):
        conversation = active_conversation
        organizer = getattr(getattr(process,'vision',None),'field_organizer',None)
        def load_display():
            sid = conversation.session_id if conversation else ''
            if not sid and organizer is not None:
                try:
                    with process.situation._transaction() as db:
                        row = db.execute(
                            "select session from field_versions where subject=? and session!='' "
                            "order by created desc, version desc limit 1",
                            (subject_id,),
                        ).fetchone()
                        if row:
                            sid = row[0]
                except Exception:
                    pass
            return process.situation.display(subject_id, sid or 'web-text',
                                             questions=process.situation_questions, organizer=organizer)
        snapshot = await asyncio.to_thread(load_display)
        if conversation is not None and conversation is active_conversation:
            snapshot['handoff'] = conversation.field_handoff()
            snapshot['slow_work'] = {work.ref: work.card() for work in conversation.slow_work.current.values()
                                     if not work.closed}
            snapshot['unsettled_work_inputs'] = [{'input_id': u.input_id, 'speaker': u.speaker.label, 'text': u.text}
                                                 for u in conversation.unsettled_work_inputs.values()]
            snapshot['waiter_reviews'] = [{'input_id': r.iid, 'work': r.work.ref, 'version': r.work.version,
                                           'text': r.text, 'recipient': r.label, 'status': r.status}
                                          for r in conversation.slow_work.waiter_reviews.values()]
            snapshot['waiter_rechecks'] = conversation.waiter_recheck_material(conversation.waiter_rechecks)
        return web.json_response(snapshot, headers={'Cache-Control': 'no-store'})

    async def experience_image(request):
        from jshi.situation.place_recall import image
        def read():
            with process.situation._transaction() as db:
                if db.execute("select 1 from sqlite_master where name='field_frames'").fetchone():
                    return image(db,subject_id,request.match_info['frame'])
        pixels=await asyncio.to_thread(read)
        if not pixels:
            raise web.HTTPNotFound()
        return web.Response(body=pixels,content_type='image/jpeg',headers={'Cache-Control':'no-store'})

    async def experiences(request):
        from . import experience_panel
        session = active_conversation.session_id if active_conversation else 'web-text'
        owner = captures.active
        capture = owner.capture_id if owner and owner.accepting else ''
        if request.method == 'POST':
            if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
                raise web.HTTPForbidden(text='请选择同一页面中的环境')
            try:
                value = await request.json()
                if not isinstance(value, dict) or (value.get('session'), value.get('capture')) != (session, capture):
                    raise ValueError('当前会话已变化，请刷新后重新选择')
                key = await asyncio.to_thread(experience_panel.set_place, process, subject_id, session, capture,
                                              value.get('place', ''), value.get('name', ''))
            except (KeyError, ValueError, TypeError) as exc:
                raise web.HTTPBadRequest(text=str(exc)) from exc
            return web.json_response({'place': key})
        data = await asyncio.to_thread(experience_panel.inspect, process, subject_id, session, capture,
                                       request.query.get('place', ''), request.query.get('person', ''),
                                       request.query.get('level', 'L0'))
        return web.json_response(data, headers={'Cache-Control': 'no-store'})

    async def recent_audio_page(request):
        return web.FileResponse(Path(__file__).with_name('recent_audio.html'))

    async def recent_audio_index(request):
        return web.json_response({'hours':recent_audio.hours,'max_bytes':recent_audio.max_bytes,
            'inputs':await asyncio.to_thread(recent_audio.recent),
            'recordings':await asyncio.to_thread(recent_audio.continuous)},headers={'Cache-Control':'no-store'})

    async def recent_audio_stream(request):
        try:start=int(request.match_info['start'])
        except ValueError:raise web.HTTPBadRequest(text='音频位置无效')
        body=await asyncio.to_thread(recent_audio.stream_wav,request.match_info['capture'],start)
        if body is None:raise web.HTTPNotFound(text='连续录音不存在或已清理')
        return web.Response(body=body,content_type='audio/wav',headers={'Cache-Control':'no-store'})

    async def recent_audio_item(request):
        iid=request.match_info['iid']
        if request.path.endswith('.wav'):
            try:
                padding=int(request.query.get('padding_ms','0'))
            except ValueError:
                raise web.HTTPBadRequest(text='音频边界参数无效')
            if not 0 <= padding <= 2000:
                raise web.HTTPBadRequest(text='前后音频最多各两秒')
            body=await asyncio.to_thread(recent_audio.wav,iid,padding_ms=padding)
            if body is None:raise web.HTTPNotFound(text='录音尚未保存或已超出保留范围')
            return web.Response(body=body,content_type='audio/wav',headers={'Cache-Control':'no-store'})
        value=await asyncio.to_thread(recent_audio.get,iid)
        if value is None:raise web.HTTPNotFound(text='录音记录不存在或已过期')
        return web.json_response(value,headers={'Cache-Control':'no-store'})

    async def voice_context_settings(request):
        if request.method == 'POST':
            if request.headers.get('Origin', '') != f'http://{request.host}':
                raise web.HTTPForbidden(text='上下文设置需要同源请求')
            try:
                payload = await request.json()
                await asyncio.to_thread(dialogue.configure, payload['include_unplayed'])
            except (ValueError, TypeError, KeyError) as exc:
                raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({'include_unplayed':dialogue.include_unplayed}, headers={'Cache-Control':'no-store'})

    async def worklet(request):
        return web.FileResponse(Path(__file__).with_name("voice_capture.js"))

    async def vision_chat_script(request):
        return web.FileResponse(Path(__file__).with_name('vision_chat.js'), headers={'Cache-Control': 'no-cache'})

    async def enrollment_page(request):
        return web.FileResponse(Path(__file__).with_name('voice_enroll.html'))

    async def registry(request):
        nonlocal registry_busy
        if request.method == 'GET':
            try:
                speakers, _ = await registry_speakers(request.query.get('model', ''))
                counter = getattr(speakers, 'saved_reference_counts', None)
                counts = {r['object_id']: r['reference_count'] for r in counter()} if callable(counter) else None
            except ValueError:
                counts = None
            return web.json_response({'models': list(speaker_models or {}), 'people': [
                {'object_id': p.object_id, 'label': p.label, 'voiceprints': len([c for c in p.carriers if c.kind == 'voiceprint']),
                 'reference_count': counts.get(p.object_id, 0) if counts is not None else None}
                for p in process.profiles.list() if p.status != 'rejected' and
                (p.source.startswith('voice_') or any(c.kind == 'voiceprint' for c in p.carriers))]},
                headers={'Cache-Control': 'no-store'})
        if request.headers.get('Origin', '') != f'http://{request.host}':
            raise web.HTTPForbidden(text='登记操作需要同源请求')
        if captures.active or registry_busy:
            raise web.HTTPConflict(text='请先结束语音对话，再登记或修改姓名')
        registry_busy = True
        try:
            payload = await request.json()
            action = payload.get('action')
            if action in {'try', 'summary', 'clear_trials', 'threshold'}:
                return web.json_response(await self_test(action, payload))
            name = str(payload.get('name', '')).strip()
            if not name or len(name) > 40 or any(ord(c) < 32 for c in name):
                raise ValueError('请填写 1–40 字的姓名')
            object_id = str(payload.get('object_id', ''))
            if action == 'rename':
                ids = VoiceIdentities.for_process(process, subject_id, 'profile-editor')
                await asyncio.to_thread(ids.review_name, process.profiles.get(object_id), name, uuid4().hex, explicit=True)
                profile = process.profiles.rename(object_id, name, expected_label=str(payload.get('previous_name', '')),
                                                  spelling_subject=subject_id)
                process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                    event_type='voice_identity_rename', content={'object_id': object_id,
                    'previous_name': payload.get('previous_name'), 'name': name, 'basis': 'manual_text_correction'}, source_ids=()))
                return web.json_response({'object_id': object_id, 'label': profile.label})
            if action != 'enroll':
                raise ValueError('未知登记操作')
            clips = payload.get('clips')
            if not isinstance(clips, list) or not 1 <= len(clips) <= 8:
                raise ValueError('请选择 1–8 段录音')
            pcm = [base64.b64decode(c, validate=True) for c in clips]
            if any(len(c) % 2 or not 96000 <= len(c) <= 960000 for c in pcm) or sum(map(len, pcm)) > 1200000:
                raise ValueError('每段须为 3–30 秒的单声道 16k PCM；总录音不超过 37 秒')
            speakers, _ = await registry_speakers(str(payload.get('model', '')))
            if object_id:
                profile = process.profiles.get(object_id)
                if profile is None or profile.status == 'rejected' or profile.label != name:
                    raise ValueError('所选对象已变化，请刷新；修改姓名请用更名功能')
            else:
                ids = VoiceIdentities(process.profiles, subject_id, 'standalone-enrollment')
                evidence, _ = ids.introduce('manual-'+uuid4().hex, name, basis='manual_selection')
                if evidence.status != 'introduced':
                    raise ValueError('存在多个同名对象，请选择具体对象')
                object_id = evidence.object_id
            stats = await asyncio.to_thread(speakers.enroll_samples, pcm, object_id, user_labeled=True)
            if personal_speakers is not None:
                recording = 'enrollment-' + hashlib.sha256(b''.join(pcm)).hexdigest()[:32]
                for clip in pcm:
                    personal_speakers.submit_capture(clip, object_id, recording,
                        hashlib.sha256(clip).hexdigest(), speakers, source='manual')
            return web.json_response({'object_id': object_id, 'label': name, **stats})
        except (ValueError, KeyError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        finally:
            registry_busy = False

    async def registry_speakers(model):
        if model:
            if not speaker_models or model not in speaker_models:
                raise ValueError('未知声纹模型')
            speakers = await asyncio.to_thread(speaker_models[model])
        else:
            speakers = online_speakers or (local.speakers if local else None)
        if speakers is None:
            raise ValueError('本地声纹模型尚未加载')
        from jshi.voice.selftest import SelfTest
        path = speakers.path.with_name(speakers.path.stem + '.selftest.json')
        if path not in self_tests:
            self_tests[path] = SelfTest(path)
        return speakers, self_tests[path]

    async def self_test(action, payload):
        speakers, trials = await registry_speakers(str(payload.get('model', '')))
        if action == 'threshold':
            await asyncio.to_thread(speakers.set_threshold, payload.get('value'))
        elif action == 'clear_trials':
            trials.clear()
        result = {}
        if action == 'try':
            pcm = base64.b64decode(str(payload.get('clip', '')), validate=True)
            if len(pcm) % 2 or not 48000 <= len(pcm) <= 960000:
                raise ValueError('试听录音须为 1.5–30 秒')
            import numpy as np
            samples = np.frombuffer(pcm, dtype='<i2').astype('float32') / 32768
            vector = await asyncio.to_thread(speakers.embedding, samples)
            if vector is None:
                raise ValueError('这段录音提取不到声纹，请靠近麦克风再说一次')
            ranking = speakers.rank_vector(vector)
            from jshi.voice.selftest import decide
            matched = decide(ranking, speakers.confirmation_threshold, speakers.margin)
            expected = str(payload.get('expected', ''))
            if expected and process.profiles.get(expected) is None:
                raise ValueError('所选人物不存在，请刷新')
            trials.record(expected, vector)
            def label(object_id):
                profile = process.profiles.get(object_id)
                return profile.label if profile else object_id
            result = {'expected': expected, 'matched': matched, 'matched_label': label(matched) if matched else '',
                      'ranking': [{'object_id': o, 'label': label(o), 'score': round(s, 3)} for s, o in ranking[:3]]}
        return {**result, 'summary': await asyncio.to_thread(trials.summary, speakers)}


    async def status(request):
        from importlib.util import find_spec
        from jshi.voice.mlx import audio_ready
        mlx_ready = await audio_ready()
        from jshi.voice.segmentation import segment_settings
        memory_backend = getattr(process.memory, '_backend', process.memory)
        memory_info = getattr(memory_backend, 'runtime_info', None)
        return web.json_response({**interfaces, 'capabilities': web_capabilities(process),
            "phones":online_devices(), "busy": captures.active is not None, "cleanup_stage": cleanup_stage,
            'memory': memory_info() if callable(memory_info) else None,
            'text_scene_writing': text_write_task is not None and not text_write_task.done(),
            'text_scene_write_error': text_write_error,
            'text_jev_writing': text_jev_task is not None and not text_jev_task.done(),
            'text_jev_error': text_jev_error,
            'asr_backends': {name: asdict(spec) for name, spec in ASR_BACKENDS.items()},
            'tts_backends': {'local': local_tts is not None, 'online': bool(config.api_key), 'mlx': mlx_ready},
            'mlx_available': mlx_ready and find_spec('webrtcvad') is not None,
            'speech_policies': {'segment':config.segment_strategy,
                'silence_ms':segment_settings(config).silence_ms,
                'max_window_ms':round(config.max_window_s*1000), 'turn':config.turn_strategy,
                'turn_threshold':config.turn_threshold,
                'semantic':config.semantic_turn_strategy,
                'semantic_threshold':config.semantic_turn_threshold,
                'semantic_timeout_ms':round(config.semantic_turn_timeout_s*1000),
                'scope':'qwen_local_pipeline'},
            'speaker_models': list(speaker_models or {}),
            'speaker_model_default': os.getenv('JSHI_VOICE_SPEAKER_MODEL', 'cam++'),
            "vision_available": visual is not None, "voice_active": active_conversation is not None},
            headers={"Cache-Control": "no-store"})

    async def person_links(request):
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.recognition.link_updates import apply_link
        store=acquaintance_store(process)
        if request.method=='POST':
            if request.headers.get('Origin','')!=f'http://{request.host}':
                raise web.HTTPForbidden(text='人物更正需要同源请求')
            payload=await request.json()
            key=str(payload.get('link_id',''))
            if key not in {r['id'] for r in store.links(subject_id,active_only=False)}:
                raise web.HTTPBadRequest(text='找不到本主体的关联记录')
            if payload.get('action')=='revoke':
                if active_conversation is not None:
                    active_conversation.revoke_person_link(key)
                else:
                    store.revoke(key)
                    await asyncio.to_thread(apply_link,process,key,personal=personal_speakers)
            elif payload.get('action')=='retry':
                await asyncio.to_thread(apply_link,process,key,personal=personal_speakers,
                    live_scene=active_conversation.jev_scene_store if active_conversation else None)
            else: raise web.HTTPBadRequest(text='无效操作')
        rows=[]
        for row in store.links(subject_id,active_only=False)[-50:]:
            source=process.profiles.get(row['source']);target=process.profiles.get(row['target'])
            rows.append({'id':row['id'],'source':source.label if source else '临时人物',
                'target':target.label if target else '已确认人物','inputs':len(row['inputs']),
                'active':bool(row['active']),'jobs':store.jobs(row['id'])})
        return web.json_response({'links':list(reversed(rows))},headers={'Cache-Control':'no-store'})

    async def resume_person_links(app):
        from jshi.recognition.link_updates import retry_links
        await asyncio.to_thread(retry_links,process,subject_id,personal=personal_speakers)
    app.on_startup.append(resume_person_links)

    async def text_people(request):
        return web.json_response({'people': [{'object_id': p.object_id, 'label': p.label, 'source': p.source}
            for p in process.profiles.list() if p.status != 'rejected' and p.source != 'voice_scene']},
            headers={'Cache-Control': 'no-store'})

    initiative_cancelled = False

    def offer_display(result, envelope, owner, words):
        from .voice_receipts import PageDelivery
        activity = str(getattr(result, 'activity_id', '') or getattr(getattr(result, 'activity', None), 'id', ''))
        if activity and words:
            pending = text_page.pending_displays
            pending[activity] = PageDelivery.prepare(process, result, envelope, owner, words)
            while len(pending) > 128:
                pending.pop(next(iter(pending)))

    async def initiative_results(request):
        nonlocal registry_busy, initiative_processing, initiative_cancelled
        from jshi.subject.cognition_runtime import runtime_for
        if request.headers.get('Origin', '') != f'http://{request.host}':
            raise web.HTTPForbidden(text='需要同源请求')
        if captures.active or registry_busy or active_conversation is not None:
            return web.json_response({'reply': ''})
        payload = await request.json()
        if captures.active or registry_busy or active_conversation is not None:
            return web.json_response({'reply': ''})
        owner = str(payload.get('object_id') or '')
        person = process.profiles.get(owner)
        if (person is None or person.status == 'rejected' or person.source == 'voice_scene'
                or runtime_for(process, subject_id).state != 'idle'):
            return web.json_response({'reply': ''})
        active = monotonic() - text_page.interactions.get(owner, float('-inf')) < 90
        service = process.tool_service
        claim = getattr(service, 'claim_notices', None)
        tool_entry = getattr(process, 'experience_tool_results', None)
        ids = claim(subject_id, owner) if callable(claim) and callable(tool_entry) else ()
        if ids:
            ids = _due_notices(service, ids, text_page.tool_retry)
        coordinator = getattr(process, 'sayhello', None)
        if coordinator and ids:
            from jshi.sayhello import AudienceContext
            audience = AudienceContext(channel='web_text', session_id='web-initiative',
                                       identified_object_ids=(owner,), identity_confirmed=True)
            claimed, ids = ids, ()
            registry_busy = True
            try:
                contact = text_page.wakes.pending_contact() if request.path != '/tool-results' else None
                selected = await asyncio.to_thread(
                    coordinator.choose_notices, subject_id, audience, owner, claimed,
                    contact=contact.opportunities if contact else (),
                )
                if not captures.active and active_conversation is None and runtime_for(process, subject_id).state == 'idle':
                    ids = selected
            finally:
                registry_busy = False
                service.release_notices(tuple(t for t in claimed if t not in ids))
            if captures.active or active_conversation is not None:
                return web.json_response({'reply': ''})
        batch = () if ids or request.path == '/tool-results' else text_page.wakes.claim(allow_timer=not active)
        if not ids and not batch:
            return web.json_response({'reply': ''})
        contact = next((x for x in batch if x.source == 'visual_contact'), None)
        if contact and (not visual or not await asyncio.to_thread(visual.store.contact_is_live, subject_id, contact.snapshot)):
            text_page.wakes.finish(batch, success=True, quiet=True)
            return web.json_response({'reply': ''})
        page_context = '当前页面可交付文字；人物选择不证明仍在场，结合现场决定是否发起。'
        delivery = dialogue.delivery_fields(subject_id, session='web-text', session_only=bool(contact))
        screen_avatar = payload.get('screen_avatar') is True or bool(phone_displays.target())
        if ids:
            recipient = SpeakerEvidence('tool-recipient', owner, person.label, 'recognized', 'tool_recipient')
            envelope = envelope_sources.tool_envelope(
                'web-initiative', recipient, ids, mode=tool_mode(active),
                wake_context=('沿当前交谈交代结果。' if active else page_context) + '\n',
                **delivery, screen_avatar=screen_avatar)
        else:
            envelope = envelope_sources.initiative_envelope(
                'web-initiative', subject_id, contact=contact,
                wake_context=review_reason(batch, conversation_active=active) + '\n' + page_context,
                **delivery, screen_avatar=screen_avatar)
        registry_busy = initiative_processing = True
        initiative_cancelled = False
        success = False
        quiet = False
        try:
            if not ids:
                from .visual_arrival import prepare_scene_review
                envelope = await prepare_scene_review(envelope, visual, subject_id, text_environment, scene_store)
            def run():
                from jshi.subject.cancellation import generation_scope, check
                with generation_scope(lambda: not initiative_cancelled):
                    check()
                    if ids:
                        return tool_entry(subject_id, owner, ids, envelope=envelope, defer_write=True)
                    return process.experience(subject_id, '', envelope=envelope, defer_write=True)
            result = await asyncio.to_thread(run)
            success = True
            quiet = (not result.response_plan.verbal_text() and not result.response_plan.has_embodied()
                     and not getattr(process.last_model_response, 'tool_intent', None))
            schedule_text_scene()
            reply = result.response_plan.verbal_text()
            if reply:
                offer_display(result, envelope, owner, reply)
                dialogue.plan(subject_id, result.activity.id, 'web-text', [reply], shown=True, hide_until_played=False, owner=owner)
            actions = await text_screen_actions(envelope, result.response_plan)
            return web.json_response({'reply': reply, 'label': person.label, 'activity_id': result.activity.id,
                                      'actions': actions})
        except TurnCancelled:
            return web.json_response({'reply': ''})
        except Exception:
            logging.getLogger(__name__).exception('Initiative notification failed')
            return web.json_response({'reply': ''})
        finally:
            if ids:
                service.release_notices(ids)
                text_page.tool_retry.update(dict.fromkeys(ids, monotonic() + 30))
                if success:
                    text_page.wakes.note_activity()
            if batch:
                text_page.wakes.finish(batch, success=success, quiet=quiet)
            registry_busy = initiative_processing = False

    async def question_displayed(request):
        if request.headers.get('Origin','') != f'http://{request.host}':
            raise web.HTTPForbidden()
        data = await request.json()
        activity, words = data.get('activity_id'), data.get('text')
        if not isinstance(activity,str) or not isinstance(words,str) or len(activity)>200 or len(words)>20000:
            raise web.HTTPBadRequest()
        offered = text_page.pending_displays.get(activity)
        if not offered or words != offered.words or data.get('object_id', offered.owner) != offered.owner:
            return web.Response(status=204)
        text_page.pending_displays.pop(activity)
        await asyncio.to_thread(offered.confirm, process, subject_id, activity)
        ledger = getattr(process,'situation_questions',None)
        if ledger:
            await asyncio.to_thread(ledger.acknowledge,subject_id,activity,words,medium='display',receipt_id=activity)
        return web.Response(status=204)

    async def text_input(request):
        nonlocal registry_busy, model_notice_sink, model_status_sink, initiative_cancelled
        received_mono, received_at_ms = monotonic(), time()*1000
        if request.headers.get('Origin', '') != f'http://{request.host}':
            raise web.HTTPForbidden(text='文字输入需要同源请求')
        if initiative_processing:
            from jshi.subject.cognition_runtime import runtime_for
            initiative_cancelled = True
            runtime_for(process, subject_id).interrupt()
            while initiative_processing:
                await asyncio.sleep(.025)
        if captures.active or registry_busy:
            raise web.HTTPConflict(text='正在处理其他会话。语音连接时请在当前页面发送文字；或结束语音后再试。')
        try:
            payload = await request.json()
            text = payload.get('text', '').strip()
            from jshi.simplified import simplify_text
            simplified = simplify_text(text)
            if simplified != text:
                process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                    event_type='original_text_evidence', content={'source':'web_text','text':text}, source_ids=()))
                text = simplified
            profile = process.profiles.get(payload.get('object_id', ''))
        except (ValueError, AttributeError, TypeError):
            raise web.HTTPBadRequest(text='文字输入格式有误')
        if not text or len(text) > 2000 or any(ord(c)<32 and c not in '\n\t' for c in text):
            raise web.HTTPBadRequest(text='请输入1–2000个字')
        if profile is None or profile.status == 'rejected' or profile.source == 'voice_scene':
            raise web.HTTPBadRequest(text='请先选择一个有效人物')
        if captures.active or registry_busy:
            raise web.HTTPConflict(text='正在处理其他会话，请稍后再发送')
        registry_busy = True
        _note_review_input(process)
        text_page.interactions[profile.object_id] = monotonic()
        text_page.wakes.note_activity()
        quick_reply = ''
        delivery = '服务端未确认发出'
        try:
            evidence = SpeakerEvidence('typed:'+profile.object_id, profile.object_id, profile.label,
                                       'recognized', 'user_selected', 1.0)
            from jshi.voice.jev import explicit_name
            from jshi.recognition.acquaintance import acquaintance_store
            from jshi.voice.identity import typed_name_answer
            state=acquaintance_store(process)
            name = explicit_name(text) or (typed_name_answer(process,subject_id,evidence,text)
                                           if profile.source == 'voice_anonymous' else '')
            envelope = envelope_sources.typed_envelope(
                'web-text', text, evidence,
                screen_avatar=payload.get('screen_avatar') is True or bool(phone_displays.target()),
                entry_timing={'received_mono':received_mono, 'received_at_ms':received_at_ms,
                              'source':'web_text'})
            process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                event_type='response_input', content={'session_id': envelope.session_id,
                    'resources': resource_snapshot(),
                    'input_id': envelope.input_id, 'channel': 'web_text', 'received_at_ms': received_at_ms}))
            def delivery_receipt(state, *, ack=False, mode=''):
                process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                    event_type='response_delivery', source_ids=(envelope.input_id,),
                    content={'session_id': envelope.session_id, 'input_ids': [envelope.input_id],
                             'source_versions': {envelope.input_id: 0},
                             'prompt_activity_id': 'jev-'+envelope.input_id,
                             'medium': 'text', 'state': state, 'response_mode': mode,
                             'kind': 'waiting_ack' if ack else 'self_reply' if quick_reply else 'main'}))
            from jshi.voice.name_spelling import confirm_spelling
            ids = VoiceIdentities.for_process(process, subject_id, envelope.session_id)
            clarified = await asyncio.to_thread(confirm_spelling, state, subject_id, envelope.session_id,
                envelope.input_id, profile.object_id, text, written=True,
                review_name=lambda value: ids.review_name(profile, value, envelope.input_id))
            if name and not clarified:
                evidence, _ = await asyncio.to_thread(ids.introduce, evidence.track_id, name, speaker=evidence,
                    input_id=envelope.input_id, original_text=text, basis='text_self_report')
                envelope = replace(envelope, speaker=evidence)
            await asyncio.to_thread(process.tool_service.observe_envelope, subject_id, envelope)
            streaming = 'application/x-ndjson' in request.headers.get('Accept', '')
            events = asyncio.Queue()
            loop = asyncio.get_running_loop()
            def text_model_status(event):
                if envelope.input_id in event.get('input_ids', ()):
                    loop.call_soon_threadsafe(events.put_nowait, dict(event, type='model_status'))
            model_status_sink = text_model_status
            model_notice_sink = lambda text: loop.call_soon_threadsafe(events.put_nowait, {'type':'model_notice','text':text})
            main_started = None
            main_measured = False
            main_level = 1
            def measure_main_wait():
                nonlocal main_measured
                if main_started is not None and not main_measured:
                    main_measured = True
                    from jshi.voice.wait_ack import wait_timing, model_key
                    try:
                        wait_timing(process).observe(model_key(process), main_level, monotonic()-main_started)
                    except OSError:
                        logging.getLogger(__name__).exception('Text waiting latency statistics could not be saved')
            def plan_ready(plan):
                measure_main_wait()
                loop.call_soon_threadsafe(events.put_nowait, {'type': 'reply',
                    'reply': plan.verbal_text(), 'mode': plan.mode, 'label': profile.label})
            def phase_ready(stage):
                if streaming:
                    loop.call_soon_threadsafe(events.put_nowait, {'type':'flow_phase', 'stage':stage})
            response = None
            if streaming:
                response = web.StreamResponse(headers={'Content-Type': 'application/x-ndjson; charset=utf-8',
                    'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})
                await response.prepare(request)
                await response.write((json.dumps({'type':'accepted','label':profile.label},ensure_ascii=False)+'\n').encode())
            async def run_turn():
                nonlocal main_started, main_level, quick_reply
                main_called = False
                try:
                    phase_ready('jev')
                    judged_envelope, watch_refs = await judge_standalone(envelope,
                        waiting_allowed=streaming)
                    entry = dict(judged_envelope.entry_timing)
                    entry['entry_total_ms'] = round((monotonic()-received_mono)*1000, 1)
                    judged_envelope = replace(judged_envelope, entry_timing=entry)
                    control = judged_envelope.jev_calls[-1].get('control')
                    call = judged_envelope.jev_calls[-1]
                    if call.get('fallback_to_main') and streaming:
                        events.put_nowait({'type':'jev_fallback', 'failure_kind':call['failure_kind'],
                                           'failure_stage':call['failure_stage']})
                    if (judged_envelope.jev_calls[-1].get('route') in {'background', 'wait'}
                            or (control == 'stop' and not judged_envelope.jev_calls[-1].get('silent_operation'))
                            or (control == 'keep' and judged_envelope.jev_calls[-1].get('route') not in {'main', 'self_reply'})):
                        from types import SimpleNamespace
                        from jshi.subject.process import ActivityTiming
                        from jshi.core.contracts import utc_now
                        elapsed = round((monotonic()-received_mono)*1000, 1)
                        timing = ActivityTiming('jev-'+envelope.input_id, utc_now().isoformat(), (), 0,
                            {'route':'control','control':control,'reply_ready_ms':elapsed,'complete_ms':elapsed,
                             'main_called':False,'memory_written':False})
                        process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                            event_type='jev_control',content={'input':text,'control':control},source_ids=()))
                        return SimpleNamespace(response_plan=ResponsePlan('ignore'),action_text='',timing=timing,
                                               activity_id=timing.activity_id,route='control',scene_write='none')
                    direct = judged_envelope.jev_calls[-1].get('direct_reply', '')
                    if direct and text_page.direct_replies.accept(subject_id, profile.object_id, text, direct, allow_general=judged_envelope.jev_calls[-1].get("mode", "legacy") != "legacy"):
                        from types import SimpleNamespace
                        from jshi.subject.process import ActivityTiming
                        plan = ResponsePlan('respond', items=(ResponseItem('verbal', direct, (profile.object_id,)),))
                        quick_reply = direct
                        plan_ready(plan) if streaming else None
                        elapsed = round((monotonic()-received_mono)*1000, 1)
                        from jshi.core.contracts import utc_now
                        timing = ActivityTiming('jev-'+envelope.input_id, utc_now().isoformat(), (), 0,
                            {'route':'self_reply', 'reply_ready_ms':elapsed, 'complete_ms':elapsed,
                             'entry_total_ms':elapsed, 'input_prepare_ms':entry['input_prepare_ms'],
                             'jev_ms':entry['jev_ms'], 'main_process_ms':0, 'main_cognition_ms':0,
                             'main_called':False, 'memory_written':False,
                             'scope':'server_received_to_reply', 'background_write_included':False})
                        from jshi.effectiveness.timings import append_timing
                        append_timing(process._timings_path, subject_id=subject_id, **asdict(timing))
                        return SimpleNamespace(response_plan=plan, action_text=direct, timing=timing,
                                               activity_id=timing.activity_id, route='self_reply', scene_write='pending', watch_refs=watch_refs)
                    main_called = True
                    call = judged_envelope.jev_calls[-1]
                    main_level = (call.get('main_prompt_hint') or {}).get('level', 1)
                    brief = call.get('waiting_reply', '')
                    from jshi.voice.wait_ack import wait_timing, ack_context
                    if brief and streaming and wait_timing(process).claim_ack():
                        events.put_nowait({'type':'waiting_ack', 'text':brief, 'label':profile.label})
                        # Sent to the stream, not a claim that it was heard or read.
                        judged_envelope = replace(judged_envelope,
                            delivery_context='\n'.join(filter(None,
                                (judged_envelope.delivery_context, ack_context(brief, channel='text')))))
                    main_started = monotonic()
                    with early_search(text_recall.take_text(subject_id, judged_envelope)):
                        result = await asyncio.to_thread(process.experience, subject_id, text, envelope=judged_envelope,
                            objects={profile.label:profile.object_id}, on_voice_plan=plan_ready if streaming else None,
                            on_phase=phase_ready,
                            defer_write=True)
                    measure_main_wait()
                    text_page.direct_replies.prime(subject_id, result)
                    return result
                finally:
                    text_recall.cancel('jev-' + envelope.input_id)
                    if main_called:
                        schedule_text_scene()
            job = asyncio.create_task(run_turn())
            if streaming:
                job.add_done_callback(lambda _: events.put_nowait({'type':'finished'}))
                answer_sent = False
                try:
                    while True:
                        event = await events.get()
                        if event['type']=='finished':
                            break
                        await response.write((json.dumps(event,ensure_ascii=False)+'\n').encode())
                        if event['type'] == 'waiting_ack':
                            delivery_receipt('sent', ack=True)
                        elif event['type'] == 'reply' and event.get('reply'):
                            delivery_receipt('sent', mode=event['mode'])
                            answer_sent = True
                        if quick_reply and event['type'] == 'reply':
                            delivery = '服务端已写入响应流'
                    result = await asyncio.shield(job)
                    if not quick_reply:
                        record_text_jev_delivery(result.response_plan.verbal_text(), envelope)
                    actions = await text_screen_actions(envelope, result.response_plan)
                    event = {'type':'complete','reply':result.response_plan.verbal_text(),
                        'actions':actions,
                        'mode':result.response_plan.mode,'label':profile.label,
                        'scene_write':getattr(result, 'scene_write', 'background'),
                        'route':getattr(result,'route','main'),
                        'jev_fallback':bool(result.timing and result.timing.end_to_end.get('jev_fallback')),
                        'activity_id':str(getattr(result,'activity_id','') or getattr(getattr(result,'activity',None),'id','')),
                        'timing':asdict(result.timing) if result.timing else None}
                    offer_display(result, envelope, profile.object_id, event['reply'])
                    await response.write((json.dumps(event,ensure_ascii=False,default=str)+'\n').encode())
                    if not answer_sent and getattr(result, 'route', '') != 'control':
                        delivery_receipt('sent' if event['reply'] else 'no_text', mode=event['mode'])
                    delivery = '服务端已写入响应流'
                    await response.write_eof()
                except (ConnectionError, asyncio.CancelledError):
                    await job  # Losing the page must not abandon this turn's writes.
                    raise
                except Exception as exc:
                    logging.getLogger(__name__).exception('Web text processing failed')
                    await response.write((json.dumps({'type':'error','message':str(exc)},ensure_ascii=False)+'\n').encode())
                    await response.write_eof()
                return response
            try:
                result = await asyncio.shield(job)
            except asyncio.CancelledError:
                await job  # Keep the shared process reserved until its writes finish.
                raise
            if not quick_reply:
                record_text_jev_delivery(result.response_plan.verbal_text(), envelope)
            reply = result.action_text or ''
            offer_display(result, envelope, profile.object_id, reply)
            actions = await text_screen_actions(envelope, result.response_plan)
            response = web.json_response({'reply': reply, 'mode': result.response_plan.mode,
                'actions': actions,
                'scene_write': getattr(result, 'scene_write', 'background'),
                'route':getattr(result,'route','main'),
                'jev_fallback':bool(result.timing and result.timing.end_to_end.get('jev_fallback')),
                'timing': asdict(result.timing) if result.timing else None,
                'label': profile.label, 'activity_id': str(getattr(result,'activity_id','') or getattr(getattr(result,'activity',None),'id',''))},
                headers={'Cache-Control': 'no-store'})
            delivery = '文字已安排随网页响应发送'
            if getattr(result, 'route', '') != 'control':
                delivery_receipt('queued' if reply else 'no_text', mode=result.response_plan.mode)
            return response
        finally:
            model_notice_sink = None
            model_status_sink = None
            registry_busy = False
            if quick_reply:
                from jshi.core.scene_text import scoped_voice_label
                who = scoped_voice_label(evidence.label, evidence.object_id)
                process.note_scene_delivery(subject_id, 'text:'+envelope.input_id,
                    f"{who}写道「{text}」。快思考答「{quick_reply}」"
                    f"（{delivery}，页面显示和阅读未确认）。")
                process.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                    event_type='jev_direct_reply', content={'input':text, 'reply':quick_reply, 'delivery':delivery},
                    source_ids=(envelope.input_id,)))
                if delivery != '服务端未确认发出':
                    record_text_jev_delivery(quick_reply, envelope, text_basis=delivery+'，页面显示和阅读未确认')

    async def connection(request, *, phone_peer=None, video=False):
        nonlocal cleanup_stage, active_conversation
        origin = request.headers.get("Origin", "")
        if origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden(text="voice connection requires same origin")
        if captures.active or registry_busy:
            raise web.HTTPConflict(text="已有一个语音会话，请先结束它。")
        options = {} if phone_peer is not None else request.query
        device_id = phone_peer.source.device_id if phone_peer is not None else options.get('source', '')
        peer = phone_peer if phone_peer is not None else devices.get(device_id)
        if device_id and (not peer or not peer.socket.prepared or peer.socket.closed):
            raise web.HTTPConflict(text='所选手机尚未连接，请先在手机上启用设备')
        if peer and not peer.playback:
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            reason = '请刷新 iPhone 采集页并重新启用设备，以在手机上播报'
            await socket.close(code=1008, message=reason.encode())
            return socket
        source = peer.source if peer else DESKTOP
        backend = options.get('asr', interfaces['asr'])
        if backend not in ASR_BACKENDS:
            raise web.HTTPBadRequest(text="未知语音识别后端")
        tts_backend = options.get('tts') or interfaces['tts_backend']
        if tts_backend not in {'local', 'online', 'mlx'}:
            raise web.HTTPBadRequest(text='未知语音播报后端')
        if options.get('tts') == 'local' and local_tts is None:
            raise web.HTTPBadRequest(text='本地播报尚未加载')
        if options.get('tts') == 'online' and not config.api_key:
            raise web.HTTPBadRequest(text='火山播报缺少语音密钥')
        use_local = local if local is not None and backend == getattr(local, 'backend', 'local') else None
        if backend == 'mlx' and (config.separation_backend != 'off' or config.identity_mode == 'voiceprint'):
            raise web.HTTPBadRequest(text='本机 MLX 识别使用匿名输入，请关闭音源分离并使用 diarization 模式')
        if backend in {'local', 'qwen'} and use_local is None:
            raise web.HTTPBadRequest(text=f"识别未加载，请用 --asr {backend} 启动")
        if backend == "online" and not config.api_key:
            raise web.HTTPBadRequest(text="线上识别缺少 JSHI_VOICE_API_KEY，配置后重启服务")
        if backend == 'deepgram' and not config.deepgram_api_key:
            raise web.HTTPBadRequest(text='Deepgram识别缺少JSHI_DEEPGRAM_API_KEY，配置后重启服务')
        if backend == 'bailian' and not config.bailian_asr_api_key:
            raise web.HTTPBadRequest(text='百炼识别缺少JSHI_BAILIAN_ASR_API_KEY或DASHSCOPE_API_KEY，配置后重启服务')
        if backend == 'bailian' and config.identity_mode == 'voiceprint':
            raise web.HTTPBadRequest(text='百炼识别请使用diarization模式；云端voiceprint仅用于火山')
        if backend == 'deepgram' and config.identity_mode == 'voiceprint':
            raise web.HTTPBadRequest(text='Deepgram请使用diarization模式；云端voiceprint仅用于火山')
        if backend == 'qwen' and config.identity_mode == 'voiceprint':
            raise web.HTTPBadRequest(text='Qwen请使用diarization模式；云端voiceprint仅用于火山')
        if config.separation_backend != 'off' and backend != 'qwen' and not config.api_key:
            raise web.HTTPBadRequest(text='当前后端分离音轨转写需要JSHI_VOICE_API_KEY')
        cleanup_stage = ""
        if phone_peer is not None:
            from .phone_device import PhoneCallSocket
            ws = PhoneCallSocket(max_msg_size=1024, heartbeat=20)
        else:
            ws = web.WebSocketResponse(max_msg_size=128 * 1024, heartbeat=20)
        conversation = None
        receiver = None
        loop_watch = None
        asr = None
        phone_sender = None
        local_executor = None
        local_pump = None
        online_turn = None
        online_turn_error = ''
        cloud_alignment = None
        audio_timeline = None
        recovery_intake = None
        speaker_split_error = ''
        cloud = None
        from jshi.voice.capture import PcmCapture
        capture_source = PcmCapture()
        audio = SessionAudio(archive=recent_audio)
        capture = captures.acquire(source, audio.capture_id)
        if source == DESKTOP:
            capture.microphone_id = request.query.get('mic', '')[:256]
        start_visual = None
        try:
            await ws.prepare(request)
            if visual:
                start_visual = asyncio.create_task(asyncio.to_thread(visual.store.set_capture, subject_id, capture.capture_id))
                await asyncio.shield(start_visual)
            async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=15, sock_read=60)) as http:
                if 'mlx' in {backend, tts_backend}:
                    from jshi.voice.mlx import audio_ready
                    if not await audio_ready():
                        raise ValueError('请先运行 tools/start_mlx_audio.sh 启动本机 MLX 语音服务')
                cloud = VolcVoice(replace(config, asr_backend=backend), http)
                speakers = use_local.speakers if use_local else (online_speakers or (local.speakers if local else None))
                if backend == 'mlx':
                    speakers = None
                selected_model = options.get('speaker_model', '')
                if selected_model:
                    if not speaker_models or selected_model not in speaker_models:
                        raise ValueError('所选声纹模型不可用')
                    speakers = await asyncio.to_thread(speaker_models[selected_model])
                    if speakers is None:
                        raise ValueError('所选声纹模型尚未准备')
                    if use_local:
                        use_local.speakers = speakers
                        if getattr(use_local, 'diarizer', None):
                            await asyncio.to_thread(use_local.diarizer.use, selected_model, speakers)
                if speakers is not None:
                    speakers.tracks.clear()
                    getattr(speakers, 'track_samples', {}).clear()
                    getattr(speakers, 'pending_tracks', []).clear()
                    speakers.last_embedding.clear()
                    speakers.binding.clear()
                    if hasattr(speakers, 'reset_session'):
                        speakers.reset_session()
                from jshi.voice.sources import SpeakerAudioPreparer, PyannoteSeparator
                preparer = SpeakerAudioPreparer(
                    PyannoteSeparator(device=config.separation_device) if config.separation_backend == 'pyannote' else None,
                    (use_local.refiner.transcribe_source if backend == 'qwen' else cloud.transcribe_source) if config.separation_backend == 'pyannote' else None,
                    timeout_s=config.separation_timeout_s, include_original_pcm=False,
                    transcribe_many=use_local.refiner.transcribe_sources if backend == 'qwen' and config.separation_backend == 'pyannote' else None)
                speech = local_tts if tts_backend == 'local' else cloud
                if tts_backend == 'mlx':
                    from jshi.voice.mlx import MlxTTS
                    speech = MlxTTS(config, http)
                async def send_event(event):
                    if peer:
                        if peer.echo is not None and event['type'] in {'pause', 'stop'}:
                            peer.echo.finish_opening(event.get('reply_id'), audio.receipt_wall.samples // 16)
                        await peer.deliver(event, ws)
                    else:
                        await ws.send_json(event)
                    if event['type'] == 'embodied' and phone_displays.target(device_id):
                        job = asyncio.create_task(phone_displays.present(event['actions'], device_id))
                        conversation.background_tasks.add(job)
                        job.add_done_callback(conversation.background_tasks.discard)
                conversation = VoiceConversation(process, subject_id, speech, send_event, jev=jev,
                    timeout_s=config.jev_timeout_s, local_speakers=speakers, input_pause_s=config.input_pause_s, sample_source=audio,
                    candidate_timeout_s=config.candidate_timeout_s, input_max_batch_s=config.input_max_batch_s,
                    input_batch_chars=config.input_batch_chars,
                    environment_idle_s=config.environment_idle_s,
                    personal_speakers=personal_speakers, audio_preparer=preparer,
                    utterance_material=config.utterance_material,
                    session_id=options.get("session") or None)
                conversation.phone_screen_available = lambda: phone_displays.target(device_id)
                active_conversation = conversation
                conversation.record('capture_device', {'source': source.kind, 'device_id': source.device_id,
                    'session_id': conversation.session_id, 'capture_id': capture.capture_id})
                if use_local is not None:
                    use_local.reset_session()
                    conversation.speech_active = getattr(getattr(use_local, 'detector', None), 'speech_active', lambda: False)
                    local_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jshi-local-asr")
                    from jshi.voice.local_input import LocalAudioPump
                    async def local_error(exc):
                        if not ws.closed:
                            await conversation.emit('notice', device_notice=True, text=f'本地识别失败：{exc}')
                            await ws.close()
                    local_pump = LocalAudioPump(use_local, local_executor, conversation.accept, local_error,
                        accept_batch=conversation.accept_batch, on_timings=conversation.note_asr_timings,
                        on_turn_state=conversation.turn_analysis,
                        on_provisional=conversation.preparation.preview)
                else:
                    from jshi.voice.streaming_asr import open_stream
                    if speakers is not None:
                        local_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jshi-cloud-identity")
                    if backend in {'bailian', 'online'}:
                        from jshi.voice.cloud_alignment import CloudSpeakerAlignment
                        try:
                            from jshi.voice.runtime import build_cloud_analyzer
                            model_root = Path(os.getenv('JSHI_VOICE_LOCAL_DIR', str(process.repository.path.parent/'voice_models')))
                            acoustic_analyzer = await asyncio.to_thread(build_cloud_analyzer, model_root, None,
                                selected_model or os.getenv('JSHI_VOICE_SPEAKER_MODEL', 'cam++'))
                            from jshi.voice.segmentation_cache import SegmentationCache
                            from jshi.voice.analysis import SpeakerAnalyzer, ParallelIdentity
                            shared_segments = SegmentationCache(audio, acoustic_analyzer, conversation.record)
                            identity_analyzer = SpeakerAnalyzer(None, speakers)
                            conversation.parallel_identity = ParallelIdentity(speakers, conversation.personal_speakers,
                                conversation.record, budget_s=config.candidate_timeout_s, segments=shared_segments)
                            identity_analyzer.parallel_identity = conversation.parallel_identity
                            shared_segments.identity = conversation.parallel_identity
                            cloud_alignment = CloudSpeakerAlignment(audio, identity_analyzer,
                                                                   segments=shared_segments)
                            from jshi.voice.audio_timeline import AudioTimeline
                            # 06 and 04 share one acoustic model and its cached windows.
                            # With recovery disabled, 04 still precomputes every 6 s.
                            audio_timeline = AudioTimeline(audio, shared_segments, conversation.record,
                                step_ms=6000 if config.continuous_analysis == 'off' else 1000)
                            if local_executor is None:
                                local_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jshi-cloud-speakers')
                        except Exception as exc:
                            speaker_split_error = '本地多人分段不可用：' + type(exc).__name__
                    if backend == 'online' and config.turn_strategy != 'eager':
                        from jshi.voice.online_turn import build_online_turn_gate
                        model_root = Path(os.getenv('JSHI_VOICE_LOCAL_DIR', str(process.repository.path.parent/'voice_models')))
                        try:
                            from jshi.voice.turns import build_turn_policy
                            policy = await asyncio.to_thread(build_turn_policy, config, model_root)
                            online_turn = build_online_turn_gate(config, audio, conversation.accept, model_root,
                                policy=policy, report=conversation.record,
                                urgent=lambda: conversation.turn_busy or conversation.judging or conversation.delivery.snapshot().get('state') in
                                    {'playing','thinking','paused','queued'})
                            conversation.speech_active = online_turn.speech_active
                        except Exception as exc:
                            logging.getLogger(__name__).exception('Online acoustic completion unavailable')
                            online_turn_error = '本地声音整句判断不可用，沿用火山输入：'+type(exc).__name__
                    # The provider starts its audio-packet deadline on connect.
                    # Finish local cold starts before opening that connection.
                    asr = await open_stream(replace(config, asr_backend=backend), http, cloud)
                    if hasattr(asr, 'report'):
                        asr.report = conversation.record
                from jshi.voice.transcription_recovery import RecoveryIntake, recognize_span
                turn_assessment_job = None
                async def deliver_voice_batch(rows, **arrival):
                    nonlocal turn_assessment_job
                    if online_turn is not None and not hasattr(online_turn, 'coordinator'):
                        for row in rows:
                            await online_turn.submit(row, **arrival)
                        return
                    from jshi.voice.utterance_organizer import coalesce_rows
                    rows = coalesce_rows(rows)
                    states = {}
                    # One budget for the whole batch, not one budget per tiny
                    # speaker fragment. Never stack unfinished model calls.
                    # States only annotate utterance continuation material.
                    if (config.utterance_material and online_turn is not None
                            and (turn_assessment_job is None or turn_assessment_job.done())):
                        samples_by_row = []
                        import numpy as np
                        for row in rows:
                            if row.replaces or row.overlap:
                                continue
                            pcm = await read_segment(audio, max(row.start_ms, row.end_ms-8000), row.end_ms)
                            if pcm:
                                samples_by_row.append((row, np.frombuffer(pcm,dtype='<i2').astype('float32')/32768))
                        def assess_batch():
                            policy = online_turn.coordinator.policy
                            deadline = monotonic()+config.turn_timeout_s+config.semantic_turn_timeout_s
                            result = {}
                            for row,samples in samples_by_row:
                                if monotonic() >= deadline:
                                    break
                                result[(row.start_ms,row.end_ms)] = policy.decide((row,),policy.analyze_audio(samples)).state
                            return result
                        if samples_by_row:
                            turn_assessment_job = asyncio.get_running_loop().run_in_executor(local_executor, assess_batch)
                            turn_assessment_job.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                            try:
                                states = await asyncio.wait_for(asyncio.shield(turn_assessment_job),
                                    config.turn_timeout_s+config.semantic_turn_timeout_s+.1)
                            except asyncio.TimeoutError:
                                conversation.record('organized_turn_budget', {'parts':len(rows),'state':'unknown'})
                            except Exception as exc:
                                conversation.record('organized_turn_failed', {'error_type':type(exc).__name__})
                    for (start,end),state in states.items():
                        conversation.record('organized_turn_evidence', {'start_ms':start,'end_ms':end,'state':state})
                    with stage(conversation.record, 'voice_batch_delivery',
                               source_ranges=[[r.start_ms, r.end_ms] for r in rows]):
                        await conversation.accept_batch(rows, turn_states=states, **arrival)
                async def recognize_boundary(pcm, offset):
                    return await recognize_span(replace(config,asr_backend=backend),http,cloud,pcm,offset,
                                                report=conversation.record)
                if audio_timeline is not None and config.continuous_analysis == 'active':
                    def phone_echo_for(row):
                        if peer is not None and peer.session is capture and peer.echo is not None:
                            return peer.echo.possible_recovered_echo(row)
                    def render_dominates(start, end):
                        return (peer.session is capture and peer.echo is not None
                                and peer.echo.render_dominates(start, end))
                    recovery_intake = RecoveryIntake(audio,recognize_boundary,deliver_voice_batch,conversation.record,
                        identity=conversation.parallel_identity, phone_echo=phone_echo_for if peer else None,
                        render_dominates=render_dominates if peer else None)
                    audio_timeline.on_window = recovery_intake.offer
                    conversation.recovery_intake = recovery_intake
                async def receive():
                    failed = False
                    identity_pending = None
                    final_received = False
                    def closed_reason():
                        detail = asr.exception() if hasattr(asr, 'exception') else None
                        detail_text = f'{type(detail).__name__}: {detail}' if detail is not None else '远端未提供关闭详情'
                        return f"ASR connection closed (code={getattr(asr, 'close_code', None)}, detail={detail_text})"
                    try:
                        from jshi.voice.streaming_asr import buffered_results
                        from jshi.voice.latency import provider_final_timing
                        async for transcripts, final, received_mono, received_at_ms in buffered_results(asr, report=conversation.record):
                            for transcript in transcripts:
                                if (not transcript.replaces and not transcript.replaces_input_ids
                                        and any(ch.isalnum() for ch in transcript.text)):
                                    conversation._autonomous_asr_until = monotonic() + AUTONOMOUS_ASR_GRACE_S
                                report_safely(conversation.record, 'voice_input_stage', {
                                    'stage': 'asr_row_consumed', 'backend': backend,
                                    'source_start_ms': transcript.start_ms, 'source_end_ms': transcript.end_ms,
                                    'asr_received_at_ms': received_at_ms,
                                    'received_to_row_ms': round((monotonic()-received_mono)*1000, 3),
                                    'final': transcript.final,
                                    **provider_final_timing(audio, transcript, received_mono)})
                                aligned = (transcript,)
                                if transcript.final and (backend == 'bailian' or cloud_alignment is not None):
                                    from jshi.voice.cloud_alignment import unknown, complete_alignment
                                    if cloud_alignment is not None and transcript.replaces:
                                        aligned = cloud_alignment.process(transcript)  # remap existing ranges without audio analysis
                                    elif cloud_alignment is None:
                                        aligned = (unknown(transcript, '多人分段未就绪，不按整段确认人物'),)
                                    else:
                                        async def alignment_slow():
                                            conversation.record('cloud_speaker_alignment_pending', {
                                                'source_start_ms': transcript.start_ms,
                                                'source_end_ms': transcript.end_ms})
                                            await conversation.emit('notice', text='正在区分这段话里的不同声音，完成后再判断接话。')
                                        try:
                                            aligned = await complete_alignment(cloud_alignment, transcript,
                                                local_executor, config.candidate_timeout_s, alignment_slow,
                                                report=conversation.record, trace={'backend': backend,
                                                    'asr_received_at_ms': received_at_ms,
                                                    'received_to_submit_ms': round((monotonic()-received_mono)*1000, 3)})
                                        except Exception as exc:
                                            logging.getLogger(__name__).exception('Cloud speaker alignment failed')
                                            conversation.record('cloud_speaker_alignment_failed', {
                                                'source_start_ms': transcript.start_ms,
                                                'source_end_ms': transcript.end_ms,
                                                'error_type': type(exc).__name__})
                                            aligned = (unknown(transcript, '多人分段失败，不把整段挂到一个人名下'),)
                                    if cloud_alignment is not None and not transcript.replaces:
                                        cloud_alignment.remember(transcript, aligned)
                                    conversation.record('cloud_speaker_alignment', {'backend': backend,
                                        'source_start_ms': transcript.start_ms, 'source_end_ms': transcript.end_ms,
                                        'word_count': len(transcript.words), 'parts': [
                                            {'start_ms': part.start_ms, 'end_ms': part.end_ms,
                                             'track': part.track_id, 'uncertain': part.identity_uncertain}
                                            for part in aligned]})
                                elif backend != 'mlx' and speakers is not None and not transcript.replaces:
                                    transcript, identity_pending = await bounded_online_match(audio, transcript, speakers,
                                        local_executor, identity_pending, config.candidate_timeout_s)
                                    aligned = (transcript,)
                                if transcript.final:
                                    from jshi.voice.speaker_evidence import compare_evidence
                                    if backend != 'mlx':
                                        aligned = compare_evidence(transcript, aligned)
                                    if (peer is not None and peer.session is capture and peer.echo is not None
                                            and len(aligned) == 1 and not transcript.overlap
                                            and not transcript.voiceprint_id and not transcript.replaces
                                            and not transcript.replaces_input_ids
                                            # ASR finals may arrive after stop. Match the actual
                                            # render interval, not permission to play new audio.
                                            and (hit := peer.echo.confirmed_playback_echo(aligned[0],
                                                claim=recovery_intake.claim_playback_echo if recovery_intake else None))):
                                        conversation.record('voice_playback_echo', {**hit,
                                            'start_ms':aligned[0].start_ms, 'end_ms':aligned[0].end_ms})
                                        await conversation.emit('transcript', text='', final=True)
                                        if (conversation.delivery.accepts(hit['reply_id'])
                                                and conversation.input_idle.is_set() and not conversation.speech_active()):
                                            await conversation.noise()
                                    elif recovery_intake is not None:
                                        with stage(conversation.record, 'main_reconcile_delivery',
                                                   source_start_ms=transcript.start_ms, source_end_ms=transcript.end_ms,
                                                   asr_received_at_ms=received_at_ms):
                                            await recovery_intake.publish(aligned, source=transcript, asr_received_mono=received_mono,
                                                asr_received_at_ms=received_at_ms,
                                                online_identity_ms=round((monotonic()-received_mono)*1000,1))
                                    else:
                                        await deliver_voice_batch(aligned, asr_received_mono=received_mono,
                                            asr_received_at_ms=received_at_ms)
                                else:
                                    if recovery_intake is not None:
                                        recovery_intake.note_interim(transcript)
                                    await conversation.accept(transcript, asr_received_mono=received_mono,
                                        asr_received_at_ms=received_at_ms)
                            if final:
                                if online_turn:
                                    await online_turn.flush()
                                final_received = True
                                break
                        if not final_received and not ws.closed:
                            raise RuntimeError(closed_reason())
                    except Exception as exc:
                        failed = True
                        logging.getLogger(__name__).exception("Voice ASR receive failed")
                        conversation.record('voice_asr_failure', {'error': str(exc),
                            'error_type': type(exc).__name__, 'close_code': getattr(asr, 'close_code', None)})
                        await conversation.emit("notice", device_notice=True, text=f"语音识别失败：{exc}")
                        if conversation.decisions.config.get('speech_hold'):
                            await conversation.apply_schedule_effect(conversation.entry_scheduler.schedule.asr_failed())
                    finally:
                        if not ws.closed:
                            await ws.close(code=1011 if failed else 1000,
                                           message=b'ASR upstream disconnected' if failed else b'')

                if asr is not None:
                    receiver = asyncio.create_task(receive())
                    if peer and backend in {'online', 'deepgram', 'bailian'}:
                        from .peripheral import PhoneAudioSender
                        phone_sender = PhoneAudioSender(asr, conversation.record)
                from jshi.voice.diagnostics import watch_event_loop
                loop_watch = asyncio.create_task(watch_event_loop(conversation.record))
                capture.accepting = True
                if peer:
                    await peer.attach(capture, ws, handset_control=phone_peer is not None,
                                      report=conversation.record)
                    if video:
                        await peer.camera(True)
                await conversation.emit("ready", output_device="phone" if peer else "desktop", stream=capture.controller_token if peer else capture.token, capture_id=capture.capture_id, session_id=conversation.session_id, identity_mode="local" if use_local or backend == "mlx" else config.identity_mode,
                    continuous_speaker_analysis=('disabled' if config.continuous_analysis == 'off' else
                        ('shadow' if config.continuous_analysis == 'shadow' else 'enabled') if audio_timeline else 'unavailable'),
                    independent_transcription='enabled' if recovery_intake else
                        'disabled' if config.continuous_analysis != 'active' else 'unavailable',
                    acoustic_turn='enabled' if online_turn else 'unavailable' if online_turn_error else 'disabled',
                    acoustic_turn_error=online_turn_error,
                    speaker_split='enabled' if cloud_alignment else 'unavailable' if backend == 'bailian' else 'unavailable' if backend == 'mlx' else 'provider',
                    speaker_split_error=speaker_split_error,
                    voiceprint_available=speakers is not None,
                    voiceprint_count=len(getattr(speakers, 'known', {})) if speakers else 0,
                    saved_references=getattr(speakers, 'saved_reference_counts', lambda: [])() if speakers else [],
                    match_threshold=getattr(speakers, 'threshold', None),
                    single_confirmation_threshold=getattr(speakers, 'confirmation_threshold', None),
                    match_margin=getattr(speakers, 'margin', None),
                    comparison_available=trial is not None,
                    names=[p.label for p in process.profiles.list() if p.status != 'rejected' and p.source != 'voice_scene'][:100],
                    asr=describe_asr(backend, config, use_local),
                    tts="本机 MLX Vivian" if tts_backend == "mlx" else "本地固定音色" if tts_backend == 'local' else ("火山双向流式合成" if config.tts_transport == 'websocket' else "在线 SSE 合成"))
                intake_lag_reported = False
                async for message in (peer.messages() if peer else ws):
                    if message.type == WSMsgType.BINARY:
                        if len(message.data) > 32000 or len(message.data) % 2:
                            raise ValueError("invalid microphone PCM frame")
                        frame = capture_source.accept(message.data)
                        audio.append(frame.pcm)
                        if audio_timeline is not None:
                            audio_timeline.feed()
                        if online_turn:
                            endpoint = online_turn.feed(frame.pcm)
                            if endpoint and recovery_intake is not None:
                                if peer:
                                    peer.consumer_stage = 'endpoint'
                                await recovery_intake.offer_endpoint(audio_timeline, *endpoint)
                        intake_lag_ms = audio.clock_drift_ms()
                        if intake_lag_ms is not None and intake_lag_ms > 3000 and not intake_lag_reported:
                            intake_lag_reported = True
                            logging.getLogger(__name__).warning('cumulative audio clock drift: %.1f s', intake_lag_ms/1000)
                            await conversation.emit('notice', text=f'音频累计时钟偏差约 {intake_lag_ms/1000:.0f} 秒，可能包含采集暂停或传输停顿；不代表本句等待时间，出字耗时按实际收包记录计算。')
                        elif intake_lag_ms is not None and intake_lag_ms < 1000:
                            intake_lag_reported = False
                        if audio.archive_error and not getattr(audio,'archive_error_reported',False):
                            await conversation.emit('notice',text='录音保存失败：'+audio.archive_error)
                            audio.archive_error_reported=True
                        if use_local is not None:
                            local_pump.feed(frame.pcm)
                        elif phone_sender is not None:
                            phone_sender.feed(frame.pcm)
                        else:
                            if peer:
                                peer.consumer_stage = 'asr_send_audio'
                            await asr.send_audio(frame.pcm)
                    elif message.type == WSMsgType.TEXT:
                        payload = message.json()
                        kind = payload.get("type")
                        if kind == 'preview_signal' and peer:
                            if peer.camera_token and payload.get('camera') == peer.camera_token:
                                await peer.socket.send_json({'type':'preview_signal','camera':peer.camera_token,
                                    'id':payload.get('id'),'sdp':payload.get('sdp'),'candidate':payload.get('candidate')})
                            continue
                        if kind == 'device_camera' and peer:
                            await peer.camera(payload.get('enabled') is True)
                            continue
                        if kind == 'audio_clock':
                            row = {'at_ms': round(time()*1000), 'session_id': conversation.session_id,
                                   'page_lag_ms': payload.get('page_lag_ms'), 'context_lag_ms': payload.get('context_lag_ms'),
                                   'browser_buffered': payload.get('buffered'),
                                   'audio_clock_drift_ms': audio.clock_drift_ms()}
                            if peer and 'phone_audio' in payload:
                                row['phone_audio'] = payload['phone_audio']
                            try:
                                from jshi.core.diagnostics import append_diagnostic
                                append_diagnostic(process.repository.path.parent/'audio_clock.jsonl', row,
                                                  subject_id=conversation.subject_id)
                            except OSError:
                                logging.getLogger(__name__).exception('Audio clock could not be saved')
                        elif kind == 'tool_estimate_approve':
                            if conversation.estimate_bridge is not None:
                                task = asyncio.create_task(conversation.estimate_bridge.approve(str(payload.get('task_id', ''))))
                                conversation.background_tasks.add(task)
                                task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == 'transcript_displayed':
                            displayed = conversation.transcript_displayed(
                                str(payload.get('input_id', '')), payload.get('render_ms'))
                            if peer:
                                conversation._background(displayed)
                            else:
                                await displayed
                        elif kind == 'reply_displayed':
                            conversation.dialogue.displayed(str(payload.get('reply_id', '')))
                            conversation.record('voice_reply_displayed', {'reply_id':str(payload.get('reply_id','')),
                                'browser_at_ms':payload.get('browser_at_ms'), 'received_at_ms':time()*1000})
                        elif kind == 'avatar_display':
                            conversation.screen_avatar = payload.get('visible') is True
                        elif kind == "speech_start":
                            settings = getattr(process, 'model_settings', None)
                            if settings is not None:
                                settings.prewarm()
                            # Energy is only a temporary hold. Sustained speech is a separate signal.
                            conversation.entry_scheduler.schedule.speech_hold = bool(conversation.decisions.config.get('speech_hold'))
                            level = payload.get('level')
                            if (level == 'sustained' and peer and peer.echo is not None
                                    and not conversation.entry_scheduler.schedule.speech_hold):
                                await conversation.phone_speech(True)
                            effect = (conversation.entry_scheduler.schedule.sustained_voice() if level == 'sustained'
                                      else conversation.entry_scheduler.schedule.short_voice())
                            await conversation.apply_schedule_effect(effect)
                        elif kind == "speech_end":
                            schedule = conversation.entry_scheduler.schedule
                            if payload.get('level') == 'sustained':
                                if peer and peer.echo is not None:
                                    await conversation.phone_speech(False)
                                effect = schedule.note_sustained_end()
                                matter = schedule.current()
                                if effect.kind == 'await_asr' and matter is not None:
                                    task = asyncio.create_task(conversation._expire_asr_wait(matter.transient_token, effect.matter_id))
                                    conversation.background_tasks.add(task)
                                    task.add_done_callback(conversation.background_tasks.discard)
                                await conversation.apply_schedule_effect(effect)
                            else:
                                token = schedule.note_short_end()
                                if token is not None:
                                    task = asyncio.create_task(conversation._confirm_transient(token, schedule.current_id))
                                    conversation.background_tasks.add(task)
                                    task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == "noise":
                            await conversation.noise()
                        elif kind == "stop":
                            await conversation.stop()
                        elif kind == "retry_write":
                            await conversation.retry_failed_writes()
                        elif kind == "debug":
                            task = asyncio.create_task(conversation.diagnostics(str(payload.get("section", "")), activity_id=str(payload.get('activity_id','')),
                                part=str(payload.get('part','all')), purpose=str(payload.get('purpose','all'))))
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind in {'compare_add', 'compare_run', 'compare_new'}:
                            async def compare(payload=payload):
                                try:
                                    if trial is None: raise ValueError('当前服务未配置声纹对照')
                                    if payload['type'] == 'compare_add':
                                        ids = payload.get('input_ids')
                                        if not isinstance(ids, list) or not 1 <= len(ids) <= 32: raise ValueError('请选择 1–32 段声音')
                                        rows = [conversation.input_records.get(str(i)) for i in dict.fromkeys(ids)]
                                        if any(r is None for r in rows): raise ValueError('部分声音已过期')
                                        summary = await asyncio.to_thread(trial.add, payload.get('name', ''), payload.get('role'), rows, conversation.session_id)
                                        await conversation.emit('comparison_samples', input_ids=ids, **summary)
                                    elif payload['type'] == 'compare_new':
                                        summary = await asyncio.to_thread(trial.new_group)
                                        await conversation.emit('comparison_samples', **summary)
                                    else:
                                        await conversation.emit('comparison_pending')
                                        report = await asyncio.to_thread(trial.run)
                                        await conversation.emit('comparison_report', report=report, path=str(trial.root.resolve()))
                                except Exception as exc:
                                    await conversation.emit('comparison_error', text=str(exc))
                            task = asyncio.create_task(compare())
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == 'voice_settings':
                            try:
                                if speakers is None: raise ValueError('本地声纹模型尚未加载')
                                threshold = await asyncio.to_thread(speakers.set_threshold, payload.get('match_threshold'))
                                await conversation.emit('voice_settings', match_threshold=threshold,
                                    single_confirmation_threshold=speakers.confirmation_threshold, match_margin=speakers.margin)
                            except Exception as exc:
                                await conversation.emit('voice_settings_error', text=str(exc), match_threshold=getattr(speakers, 'threshold', None),
                                    single_confirmation_threshold=getattr(speakers, 'confirmation_threshold', None))
                        elif kind == 'text':
                            receipt = {'received_at_ms':time()*1000, 'received_mono':monotonic()}
                            for key in ('client_submitted_at_ms','client_sent_at_ms','client_prepare_ms','client_buffered_bytes'):
                                value = payload.get(key)
                                if type(value) in (int,float) and 0 <= value < 1e15:
                                    receipt[key] = value
                            async def submit_text(text=payload.get('text', ''), oid=payload.get('object_id', ''), receipt=receipt):
                                try:
                                    await conversation.typed(text, oid, receipt=receipt)
                                except Exception as exc:
                                    await conversation.emit('typed_error', text=str(exc))
                            task = asyncio.create_task(submit_text())
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == 'person_link_revoke':
                            try:
                                jobs=conversation.revoke_person_link(str(payload.get('link_id','')))
                                await conversation.emit('person_link_updated',jobs=jobs)
                            except ValueError as exc:
                                await conversation.emit('notice',text=str(exc))
                        elif kind == 'rename_confirm':
                            await conversation.apply_rename(str(payload.get('object_id', '')), str(payload.get('name', '')), bool(payload.get('accept')))
                        elif kind == 'personal_label':
                            task = asyncio.create_task(conversation.label_personal_inputs(payload.get('input_ids'), payload.get('object_id', '')))
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == 'personal_unlabel':
                            task = asyncio.create_task(conversation.unlabel_personal_inputs(payload.get('input_ids')))
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == 'enroll_inputs':
                            task = asyncio.create_task(conversation.enroll_inputs(payload.get('input_ids'), payload.get('name', '')))
                            conversation.background_tasks.add(task)
                            task.add_done_callback(conversation.background_tasks.discard)
                        elif kind == "played":
                            # This coroutine also receives microphone and interrupt messages.
                            if peer:
                                peer.consumer_stage = 'playback_ack'
                            await conversation.acknowledge(payload, phone_echo=peer.echo if peer else None,
                                                           wait_for_ledger=False)
                        elif kind == "end":
                            capture.accepting = False
                            if asr is not None:
                                if phone_sender is not None:
                                    await phone_sender.drain()
                                await asr.finish()
                                if asr.wait_for_final:
                                    try:
                                        await asyncio.wait_for(asyncio.shield(receiver), timeout=60 if backend == 'mlx' else 3)
                                    except asyncio.TimeoutError:
                                        pass
                            break
                    elif message.type == WSMsgType.ERROR:
                        raise RuntimeError(f"browser connection: {ws.exception()}")
        except Exception as exc:
            logging.getLogger(__name__).exception("Voice connection failed")
            if not ws.closed:
                await ws.send_json({"type": "device_status", "text": f"语音连接失败：{type(exc).__name__}: {exc}"})
        finally:
            capture.accepting = False
            def closing(stage):
                nonlocal cleanup_stage
                cleanup_stage = stage
            async def cleanup():
                if loop_watch:
                    loop_watch.cancel()
                    await asyncio.gather(loop_watch, return_exceptions=True)
                if receiver:
                    receiver.cancel()
                    await asyncio.gather(receiver, return_exceptions=True)
                actions = []
                if phone_sender is not None:
                    actions.append(('停止手机识别上行', phone_sender.close))
                if recovery_intake is not None:
                    actions.append(('关闭独立分段识别', recovery_intake.close))
                if audio_timeline is not None:
                    actions.append(('关闭连续声音分析', audio_timeline.close))
                if online_turn is not None:
                    actions.append(('关闭在线声音整句判断', online_turn.close))
                if asr:
                    actions.append(('关闭语音识别连接', asr.close))
                if local_pump:
                    actions.append(('收尾本地语音识别', local_pump.finish))
                if conversation:
                    actions.append(('保存本轮状态', lambda: conversation.close(on_progress=closing)))
                if cloud is not None and hasattr(cloud, 'close'):
                    actions.append(('关闭声音服务', cloud.close))
                if local_executor:
                    actions.append(('等待本地声音处理结束', lambda: asyncio.to_thread(local_executor.shutdown, wait=True, cancel_futures=True)))
                actions.append(('关闭浏览器连接', ws.close))
                for stage, action in actions:
                    closing(stage)
                    try:
                        await action()
                    except Exception:
                        logging.getLogger(__name__).exception('Voice cleanup failed: %s', stage)
            async def finish_session():
                nonlocal active_conversation
                try:
                    try:
                        if peer:
                            await peer.detach(capture)
                    finally:
                        await cleanup()
                finally:
                    try:
                        if start_visual is not None:
                            # A disconnected HTTP handler may have stopped awaiting this worker.
                            await start_visual
                            await asyncio.to_thread(visual.store.set_capture, subject_id, '')
                    finally:
                        active_conversation = None
                        captures.release(capture)
                        closing("")

            # Closing the WebSocket can cancel its request handler. The source slot
            # stays occupied until the visual transaction and all audio cleanup finish.
            finish = asyncio.create_task(finish_session())
            try:
                await asyncio.shield(finish)
            except asyncio.CancelledError:
                await asyncio.shield(finish)
                raise
        return ws

    async def avatar_model(request):
        return web.FileResponse(Path(__file__).with_name('avatar') / 'vendor' / 'mpfb.glb.gz',
                                headers={'Content-Type': 'model/gltf-binary', 'Content-Encoding': 'gzip'})

    app.router.add_get('/avatar/mpfb.glb', avatar_model)
    app.router.add_static('/avatar/', Path(__file__).with_name('avatar'))
    app.router.add_static('/voice-ui/', Path(__file__).with_name('voice_ui'))
    app.router.add_get("/", page)
    from .entry_tests import register as register_entry_tests
    register_entry_tests(app, process.repository.path.parent/'entry_test_assets', recent_audio)
    app.router.add_get('/recent-audio',recent_audio_page)
    app.router.add_get('/api/recent-audio',recent_audio_index)
    app.router.add_get('/api/recent-audio-stream/{capture}/{start}.wav',recent_audio_stream)
    app.router.add_get('/api/recent-audio/{iid}.wav',recent_audio_item)
    app.router.add_get('/api/recent-audio/{iid}',recent_audio_item)
    app.router.add_get('/api/voice-context', voice_context_settings)
    app.router.add_post('/api/voice-context', voice_context_settings)
    app.router.add_get("/voice_capture.js", worklet)
    app.router.add_get("/status", status)
    app.router.add_get('/api/situation', current_situation)
    app.router.add_get('/api/experiences', experiences)
    app.router.add_get('/api/experiences/image/{frame}',experience_image)
    app.router.add_post('/api/experiences', experiences)
    async def recent_video_script(request):
        return web.FileResponse(Path(__file__).with_name('recent_video.js'), headers={'Cache-Control':'no-cache'})
    app.router.add_get('/recent_video.js', recent_video_script)
    app.router.add_get('/vision_chat.js', vision_chat_script)
    async def preview_script(request):
        return web.FileResponse(Path(__file__).with_name('device_preview.js'))
    app.router.add_get('/device_preview.js', preview_script)
    app.router.add_get('/text-people', text_people)
    app.router.add_post('/tool-results', initiative_results)
    app.router.add_get('/person-links',person_links)
    app.router.add_post('/person-links',person_links)
    from jshi.app.model_settings import install_model_settings
    def paid_notice(label, model):
        text = (f'{label}：正在调用可能计费的百炼模型（{model}）' if model.startswith('qwen') else
                f'{label}：正在调用付费DeepSeek（{model}）')
        if model_notice_sink is not None:
            model_notice_sink(text)
        if active_conversation is not None:
            asyncio.run_coroutine_threadsafe(active_conversation.emit('model_notice', text=text), active_conversation.worker.get_loop())
    def model_status(event):
        if model_status_sink is not None:
            model_status_sink(event)
        if active_conversation is not None:
            asyncio.run_coroutine_threadsafe(active_conversation.emit('model_status', **event), active_conversation.worker.get_loop())
    install_model_settings(app, process, jev, paid_notice, model_status)
    app.router.add_post('/question-displayed',question_displayed)
    app.router.add_post('/text-input', text_input)
    app.router.add_post('/initiative-results', initiative_results)
    from jshi.app.web_data import register_data_routes
    register_data_routes(app, process, subject_id)
    def online_devices():
        return [peer.source.device_id for peer in devices.values() if peer.socket.prepared and not peer.socket.closed]

    async def capture_sources(request):
        phones = online_devices()
        return web.json_response({'enabled':phone_listener is not None, 'phones':phones},
                                 headers={'Cache-Control':'no-store'})
    app.router.add_get('/api/capture-sources', capture_sources)

    async def sayhello_opportunities(request):
        sayhello = getattr(process, 'sayhello', None)
        if sayhello is None:
            return web.json_response({'enabled': False, 'opportunities': []}, headers={'Cache-Control': 'no-store'})
        state = request.query.get('state') or None
        try:
            limit = max(1, min(200, int(request.query.get('limit', '50'))))
        except ValueError:
            limit = 50
        opps = await asyncio.to_thread(sayhello.registry.list_opportunities, subject_id, state=state, limit=limit)
        return web.json_response(
            {'enabled': True, 'shadow_mode': sayhello.shadow_mode, 'opportunities': [asdict(o) for o in opps]},
            headers={'Cache-Control': 'no-store'},
        )

    async def sayhello_traces(request):
        sayhello = getattr(process, 'sayhello', None)
        if sayhello is None:
            return web.json_response({'enabled': False, 'traces': []}, headers={'Cache-Control': 'no-store'})
        try:
            limit = max(1, min(200, int(request.query.get('limit', '30'))))
        except ValueError:
            limit = 30
        traces = await asyncio.to_thread(sayhello.registry.recent_traces, subject_id, limit=limit)
        return web.json_response(
            {'enabled': True, 'shadow_mode': sayhello.shadow_mode, 'traces': traces},
            headers={'Cache-Control': 'no-store'},
        )

    async def sayhello_explain(request):
        sayhello = getattr(process, 'sayhello', None)
        if sayhello is None:
            return web.json_response({'enabled': False}, status=404, headers={'Cache-Control': 'no-store'})
        opp_id = request.match_info.get('opportunity_id', '').strip()
        data = await asyncio.to_thread(sayhello.explain, subject_id, opp_id or None)
        return web.json_response(data, headers={'Cache-Control': 'no-store'})

    app.router.add_get('/api/sayhello/opportunities', sayhello_opportunities)
    app.router.add_get('/api/sayhello/traces', sayhello_traces)
    app.router.add_get('/api/sayhello/explain/{opportunity_id}', sayhello_explain)
    app.router.add_get("/voice", connection)
    app.router.add_get('/voice-enroll', enrollment_page)
    app.router.add_get('/voice-registry', registry)
    app.router.add_post('/voice-registry', registry)
    from jshi.app.personal_speakers import install_personal_routes
    async def personal_features(model):
        if model:
            if not speaker_models or model not in speaker_models:
                raise ValueError('未知声音特征模型')
            return await asyncio.to_thread(speaker_models[model])
        if active_conversation is not None:
            return active_conversation.local_speakers
        return online_speakers or (local.speakers if local else None)
    install_personal_routes(app, personal_speakers, process.profiles, personal_features)
    submit_frame = None
    if getattr(process, 'vision', None):
        from jshi.vision.web import install_vision
        def wants_followup(captured):
            pending = active_conversation.pending_visual_question if active_conversation else None
            return bool(pending and monotonic() < pending['expires'] and captured >= pending['captured'] + 5)
        process.vision.wants_scene_followup = wants_followup
        from .visual_arrival import VisualArrival
        def offer_scene_observation(observation, conversation, input_id):
            from jshi.voice.situation import visual_ref
            from jshi.voice.scene_material import place_clue, spatial_comparison
            ref = visual_ref(observation,process).get('V1')
            if not ref:
                return
            store = conversation.jev_scene_store if conversation else text_page.scene_store
            comparison = spatial_comparison(observation)
            familiarity, place_sources = place_clue(observation)
            sources = (*ref.related,input_id,*place_sources)
            if comparison:
                sources += (observation['field']['previous_frame'],)
            store.append(ref.material_id,{'text':observation['description'],'at':ref.at*1000,
                'source':'visual_environment','kind':'visual_observation','basis':'当时该帧上的独立观察',
                **({'取景比较':comparison} if comparison else {}),
                **({'空间熟悉线索':familiarity} if familiarity else {}),
                '_observed_people':ref.people,'_observed_place':ref.place,'_observed_sources':sources})
            if not conversation:
                schedule_text_jev()

        def visual_field_session(at):
            conversation = active_conversation
            if conversation and at * 1000 >= conversation.session_started_at_ms:
                return conversation.session_id
            return '' if conversation else 'web-text'
        process.visual_field_session = visual_field_session
        if getattr(process, 'sayhello', None) is not None:
            if getattr(visual, 'sayhello', None) is None:
                visual.sayhello = process.sayhello
            if getattr(visual, 'field_organizer', None) is not None and getattr(visual.field_organizer, 'sayhello', None) is None:
                visual.field_organizer.sayhello = process.sayhello
        arrival = VisualArrival(process, subject_id, visual, captures, text_wakes=text_page.wakes,
                                conversation=lambda: active_conversation, busy=lambda: registry_busy,
                                offer_scene_observation=offer_scene_observation)
        if getattr(visual, 'field_organizer', None) is not None:
            visual.field_organizer.on_commit = arrival.on_field_committed
        submit_frame = install_vision(app, process, subject_id, arrival.deliver, captures=captures,
                                     send_gaze=phone_displays.send_gaze if phone_listener else None,
                                     record_presence=arrival.record_presence)
    if phone_listener is not None:
        from .phone_device import install_listener
        install_listener(app, phone_listener, devices, submit_frame, visual.config if visual else None,
                         captures=captures, displays=phone_displays, start_call=connection,
                         certificate_root=process.repository.path.parent/'phone-tls')
    return app


def run_voice(process, identities, args) -> None:
    from jshi.app.cli import _interactive_subject_id
    subject_id = _interactive_subject_id(args.data_dir, args.subject_id, identities)
    try:
        from aiohttp import web
    except ImportError:
        raise SystemExit('语音入口需要安装：python -m pip install -e ".[voice]"')
    from .phone_device import PhoneListener
    phone_listener = PhoneListener.from_args(args)
    config = VoiceConfig.from_env(asr=args.asr, tts=args.tts)
    from jshi.core.skillconfig import SkillConfigStore, build_model_port
    from jshi.app.cli import _skills_config_path
    store = SkillConfigStore()
    path = _skills_config_path()
    if path:
        store.load_file(path)
    jev = VoiceJEV(build_model_port(store.profile("voice_jev")))
    local = None
    if config.asr_backend == "local":
        from jshi.voice.runtime import build_local
        local = build_local(args.data_dir, process.profiles)
    elif config.asr_backend == 'qwen':
        from jshi.voice.runtime import build_qwen
        local = build_qwen(args.data_dir, process.profiles, config)
    local_tts = None
    if config.tts_backend == "local":
        from jshi.voice.local_tts import build_local_tts
        local_tts = build_local_tts(args.data_dir, config)
    online_speakers = None
    if local is None:
        from jshi.voice.runtime import build_speakers
        online_speakers = build_speakers(args.data_dir, process.profiles)
    from jshi.voice.runtime import build_speakers
    model_cache = {}
    primary = online_speakers or (local.speakers if local else None)
    if primary:
        model_cache['eres2netv2' if primary.path.name == 'voiceprints-eres2netv2.json' else 'cam++'] = primary
    def speaker_factory(name):
        def load():
            if name not in model_cache:
                model_cache[name] = build_speakers(args.data_dir, process.profiles, model=name)
            return model_cache[name]
        return load
    models = {name: speaker_factory(name) for name in ('cam++', 'eres2netv2')}
    backend = getattr(process.memory, '_backend', process.memory)
    prepare = getattr(backend, 'prepare_local_recall', None)
    if prepare:
        print('正在准备本地记忆检索模型，准备完成后开放对话入口…')
        prepare()
    print(f"语音入口：http://127.0.0.1:{args.port}（请在页面选择音频来源）")
    # A Windows launcher can request the same graceful exit as console Ctrl+C.
    import signal
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    web.run_app(create_app(process, subject_id, config, jev, local, local_tts, online_speakers,
        speaker_models=models, trial_root=args.data_dir/'voice_trials'/'current', phone_listener=phone_listener), host="127.0.0.1", port=args.port)


def enroll_voice(process, args) -> None:
    async def enroll():
        from aiohttp import ClientSession, ClientTimeout
        config = VoiceConfig.from_env()
        if not config.api_key:
            raise ValueError("在线声纹注册需要 JSHI_VOICE_API_KEY")
        profile = process.profiles.get(args.object_id)
        if profile is None:
            raise ValueError("对象不存在，请使用已有 lux 等对象的 id")
        async with ClientSession(timeout=ClientTimeout(total=60)) as http:
            vpid = await VolcVoice(config, http).register(profile.object_id, args.audio_url)
        attach_voiceprint(process.profiles, profile.object_id, vpid)
        print(f"声纹已关联：{profile.label}（{profile.object_id}）")
    asyncio.run(enroll())
