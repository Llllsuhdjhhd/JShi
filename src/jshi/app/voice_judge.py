"""Entry judgment for speech and text in a voice session."""
from __future__ import annotations

import asyncio
import json
import os
from time import monotonic, time
from dataclasses import asdict, dataclass, field, replace
from uuid import uuid4
from jshi.core import envelope_sources
from jshi.core.envelope import InputEnvelope, SpeakerEvidence
from jshi.core.inputpack import pack_input, packet
from jshi.voice.jev import BatchDecision, InterruptDecision, VoiceJEV
from jshi.voice.timing import input_stage, stage, report_safely
from jshi.fast.material import shared_material
from jshi.fast.record import judgment_record


@dataclass
class JudgeMaterial:
    utterances: tuple
    speaker: SpeakerEvidence
    overlap: bool
    envelope: InputEnvelope | None
    preparation_mono: float
    preparation_wall: float
    snapshot: dict = field(init=False)
    context: list = field(init=False)
    shared_revision: tuple = field(init=False)
    material: dict = field(init=False)
    names: list = field(init=False)
    state: str = field(init=False)
    delivery: dict = field(init=False)
    cutoff: float = field(init=False)
    acquaintances: object = field(init=False)
    candidates_by_sample: list = field(init=False)
    input_prepare_ms: float = field(init=False)
    read_labels: object = field(init=False)
    revision: object = field(init=False)
    visual: object = field(init=False)
    batch: list = field(init=False)
    started: float = field(init=False)
    visual_contact: object = None


@dataclass
class JudgeRun:
    result: BatchDecision
    delivery: dict
    path: str
    prompt_activity_id: str
    sent_requests: list
    stale_causes: list
    text_fallback: bool
    timed_out: bool


class VoiceJudgmentMixin:
    async def _settle_judgment(self, current, decision, record, items, *, origin, explicit_stop=False):
        """Apply semantic control before the caller handles playback and queue ownership."""
        control = record.get('control')
        if origin == 'typed' and not control and decision.action == 'stop':
            control = 'stop'
        stopped = control in {'stop', 'redirect'} and not record.get('control_applied')
        if stopped:
            await self.stop('semantic_' + control)
        if origin == 'speech':
            self._capture_jev_inputs(current, items, entry_status='rule' if explicit_stop else None,
                                     interaction=record.get('interaction'))
        else:
            self._capture_jev_inputs(current, items)
        if origin == 'typed':
            await self._publish_attribution(current, items, record)
        if record:
            self._update_jev_continuation(current, record)
        if control == 'redirect' and record.get('route') == 'wait':
            return False, stopped
        if control == 'stop' and not record.get('silent_operation'):
            if origin == 'speech':
                self.jev_pending_inputs.clear()
            return False, stopped
        if control == 'keep' and record.get('route') not in {'main', 'self_reply'}:
            if origin != 'typed':
                self._preserve_background(current)
            return False, stopped
        if origin == 'typed' and not record.get('judged') and not record.get('fallback_to_main'):
            self._preserve_background(current)
            return False, stopped
        return True, stopped

    async def _settle_playback(self, current, items, decision, calls, *, active, deferred):
        action = decision.action
        if deferred and action in {'ignore', 'resume', 'stop'}:
            self.unreported_jev.extend(calls)
        if action in {'ignore', 'resume'}:
            self._preserve_background(current)
            self._capture_jev_inputs(current, items)
            if not deferred:
                self.unreported_jev.extend(calls)
            await self.noise()
            return False, False
        record = calls[-1] if calls else {}
        interrupt = active and (not calls or
            (record.get('judged') and not record.get('timed_out') and not record.get('identity_only')))
        stopped = action == 'stop' or interrupt
        if stopped:
            await self.stop(decision.reason)
        if action == 'stop' and not deferred:
            await self.emit('notice', text='已停止播放。')
        return action != 'stop', stopped

    async def _judge(self, utterances, speaker, overlap, envelope=None, *, retry_labels=True) -> tuple[InterruptDecision, dict, tuple]:
        """A judgement invalidated only by scene bookkeeping or its own stop is judged once more."""
        decision, record, items = await self._judge_once(utterances, speaker, overlap, envelope, retry_labels)
        causes = set(record.get('stale_causes') or ())
        own_stop = record.get('control_applied') and record.get('applied_epoch') == self.epoch
        if (causes and causes <= {'generation', 'epoch', 'playback'} and ('epoch' not in causes or own_stop)
                and not self.closed):
            self.record('voice_jev_stale_retry', {'input_ids': record.get('input_ids', []),
                'causes': sorted(causes), 'first_activity_id': record.get('prompt_activity_id', '')})
            applied = record.get('applied_epoch') if record.get('control_applied') else None
            decision, record, items = await self._judge_once(utterances, speaker, overlap, envelope, retry_labels)
            record['stale_retry_of'] = sorted(causes)
            if applied is not None and not record.get('control_applied'):
                record.update(control_applied=True, applied_epoch=applied)
        return decision, record, items

    async def _judge_once(self, utterances, speaker, overlap, envelope=None, retry_labels=True):
        judgment = JudgeMaterial(utterances, speaker, overlap, envelope, monotonic(), time()*1000)
        self._warm_synthesis(utterances)
        schedule_scope = self.entry_scheduler.schedule.capture()
        entry_job = self.entry_scheduler.current
        if entry_job and tuple(u.input_id for u in utterances) != tuple(u.input_id for u in entry_job.rows):
            entry_job = None  # Standalone/legacy callers do not belong to a different in-flight voice job.
        await self.emit('flow_phase', lane='input', stage='prepare')
        await self._judge_playback(judgment)
        await self._judge_envelope(judgment)
        await self._judge_batch(judgment)
        attempt = await self._judge_call(judgment, entry_job, retry_labels)
        if attempt is None:
            return await self._judge(utterances, speaker, overlap, judgment.envelope, retry_labels=False)
        return await self._judge_record(judgment, attempt, schedule_scope)

    def _warm_synthesis(self, utterances):
        # Hide cold TTS transport setup under semantic judgment. It sends no text
        # and never authorizes speech; actual synthesis still follows JEV/control.
        warmer = getattr(self.cloud, 'prepare_synthesis', None)
        if (warmer and any(u.speaker.method != 'visual_scene' for u in utterances)
                and self.delivery.snapshot().get('state') not in {'playing','paused','queued'}
                and (getattr(self, '_tts_warming', None) is None or self._tts_warming.done())):
            async def prepare_voice():
                try:
                    await warmer()
                except Exception as exc:
                    self.record('voice_tts_prepare', {'status':'deferred','error_type':type(exc).__name__})
            self._tts_warming = asyncio.create_task(prepare_voice())
            self.background_tasks.add(self._tts_warming)
            self._tts_warming.add_done_callback(self.background_tasks.discard)

    async def _judge_playback(self, judgment: JudgeMaterial):
        judgment.snapshot = self.delivery.snapshot()
        if self.active_turn and (not judgment.snapshot or judgment.snapshot.get("state") in {"completed", "stopped", "failed"}):
            judgment.snapshot = self.active_turn
        judgment.context, spoken = self._jev_context(judgment.utterances)
        judgment.shared_revision = self._sync_scene_updates()
        judgment.material = self.jev_scene_store.material_view(
            min((u.received_at_ms for u in judgment.utterances if u.received_at_ms is not None), default=time()*1000),
            {u.input_id for u in judgment.utterances}, knowledge_cutoff_ms=time()*1000)
        # Held half-sentences may already be summarized, so retain those separately.
        held = [r for r in judgment.context if r.get('entry_status') == 'pending_continuation']
        judgment.context = list(judgment.material['events'])
        present = {r.get('input_id') for r in judgment.context}
        judgment.context.extend(r for r in held if r.get('input_id') not in present)
        judgment.names = ["匠石"]
        if hasattr(self.process.profiles, "all_terms"):
            judgment.names.extend(term for term in self.process.profiles.all_terms("calls_subject") if term not in judgment.names)
        # 还没有交付记录时，状态是空的。空状态不能当成正在播放，
        # 否则没有模型的初判会一律选择继续播放，话进不了主流程。
        judgment.state = (judgment.snapshot or {}).get("state") or "completed"
        # Terminal delivery failure does not mean the next turn is still busy.
        if judgment.state in {'failed', 'stopped'}:
            judgment.state = 'completed'
        from jshi.subject.cognition_runtime import runtime_for
        if runtime_for(self.process, self.subject_id).state != "idle" and judgment.state == "completed":
            judgment.state = "thinking"
        playing = self.delivery.current if judgment.state in {'playing', 'paused', 'queued'} else None
        targets = [self.assign_code(oid, '') for oid in playing.segment_targets()
                   if oid and oid not in {self.scene_id, self.identities.unassigned.object_id}
                   and not oid.startswith('scene:')] if playing else []
        judgment.delivery = {"state": judgment.state, "spoken": spoken[-1200:],
                    "pending": (judgment.snapshot or {}).get("pending_text", "")[:200], "names_for_jiangshi": judgment.names,
                    "attention": self.attention.hint(judgment.speaker, overlap=judgment.overlap),
                    **shared_material(judgment.material, self.code_owner, self.code_labels,
                        short_chat=self.direct_replies.context(self.subject_id,
                            [u.speaker.object_id for u in judgment.utterances],
                            allow_general=getattr(self.jev, 'mode', 'legacy') != 'legacy'), now=time()*1000)}
        if self.active_turn is not None and judgment.state == 'completed':
            judgment.delivery['state'] = 'thinking'
        judgment.cutoff = min((u.received_at_ms for u in judgment.utterances if u.received_at_ms is not None), default=time()*1000)
        from jshi.core.person_names import known_names
        with stage(self.record, 'jev_known_names', input_ids=[u.input_id for u in judgment.utterances]):
            judgment.delivery['named_people'] = known_names(self.code_owner, self.process.profiles)
        from jshi.recognition.acquaintance import acquaintance_store
        judgment.acquaintances = acquaintance_store(self.process)
        with stage(self.record, 'jev_acquaintance', input_ids=[u.input_id for u in judgment.utterances]):
            judgment.delivery['acquaintance'] = {self.assign_code(u.speaker.object_id,u.speaker.label):
                judgment.acquaintances.context(self.subject_id,u.speaker.object_id) for u in judgment.utterances
                if u.speaker.method not in {'unassigned_audio','visual_scene','voice_scene'}}

        if self.utterance_material:
            judgment.delivery['utterance_context'] = self.utterance_organizer.material()
        judgment.delivery['conversation'] = self.dialogue.recent(self.subject_id, cutoff=judgment.cutoff,
            exclude={u.input_id for u in judgment.utterances}, session=self.session_id, include_ids=True)
        judgment.delivery = self.dialogue.clean(judgment.delivery, subject=self.subject_id)
        # Historical dialogue hides unplayed plans. The control judge still
        # needs the specific expression it is deciding whether to stop.
        # Restore only a bounded live snapshot, explicitly not external proof.
        if judgment.delivery['state'] in {'thinking', 'playing', 'paused', 'queued'}:
            expression = judgment.delivery['expression_under_review'] = {
                'basis': '匠石自身当前表达，仅供判断是否继续；不证明外部接纳，不是已播事实',
                'partial': str((judgment.snapshot or {}).get('partial_text') or '')[:300],
                'pending': str((judgment.snapshot or {}).get('pending_text') or '')[:300]}
            if playing:
                if targets:
                    expression['targets'] = targets
                source_ids = self.reply_input_ids.get(self.reply_epochs.get(playing.reply_id), ())
                trigger = '\n'.join(t.text for iid in source_ids
                                    if (t := self.input_records.get(iid, {}).get('transcript')))
                if playing.started_at_ms is not None:
                    earlier = [f'I{i}' for i, u in enumerate(judgment.utterances, 1)
                               if (end := self.input_records.get(u.input_id, {}).get('asr_timing', {})
                                   .get('audio_end_received_at_ms')) is not None and end < playing.started_at_ms]
                    if earlier:
                        expression['before_playback'] = earlier
            else:
                trigger = (self.active_turn or {}).get('input') or ''
            if trigger:
                expression['trigger'] = trigger[:200]
        judgment.delivery['answer_handling'] = self._answer_handling_context()
        from jshi.voice.wait_ack import model_key
        judgment.delivery['waiting'] = self.wait_ack_timing.guidance(model_key(self.process),
            allowed=judgment.delivery['state'] in {'idle', 'completed'} and not judgment.overlap and not self.pending_voice and not self.output_disconnected,
            mode='text' if judgment.utterances and all(u.speaker.method == 'user_selected' for u in judgment.utterances) else 'voice'
                    )
        if judgment.delivery['short_chat']['allowed']:
            judgment.delivery['short_chat']['person_code'] = self.assign_code(judgment.speaker.object_id, judgment.speaker.label)

    async def _judge_envelope(self, judgment: JudgeMaterial):
        from jshi.core.person_names import known_names
        if judgment.envelope is None:
            judgment.envelope = envelope_sources.judging_envelope(
                self.session_id, judgment.utterances, judgment.speaker, self.batch_text(judgment.utterances))
        judgment.visual = getattr(self.process, 'vision', None)
        input_prepare_started = monotonic()
        judgment.read_labels = getattr(getattr(judgment.visual, 'store', None), 'annotation_revision', None)
        judgment.revision = await asyncio.to_thread(judgment.read_labels, self.subject_id) if judgment.read_labels else None

        contact = self.wakeups.pending_contact() if judgment.envelope.source == 'voice' else None
        judgment.envelope = await asyncio.to_thread(pack_input, judgment.envelope, judgment.visual, self.subject_id,
                                                     contact_snapshots=(contact.first_snapshot, contact.snapshot) if contact else ())
        judgment.candidates_by_sample = []
        if judgment.visual and getattr(getattr(judgment.visual,'config',None), 'face_enabled', False):
            samples = await asyncio.to_thread(judgment.visual.store.live_people_samples, self.subject_id,
                                             judgment.envelope.visual_snapshot_id, judgment.envelope.visual_field_anchor)
            for at, people in samples:
                candidates = []
                for owner, basis in people.items():
                    profile = self.process.profiles.get(owner)
                    if profile and profile.status != 'rejected':
                        candidates.append({'who': self.assign_code(owner, profile.label), 'names':[profile.label],
                            'source':'visual_presence', 'applicability':basis +
                            '。支持此人在场；本句发言人还须结合声音和现场交往关系判断。'})
                judgment.candidates_by_sample.append((at, candidates))
        def prepare_packet():
            from jshi.core.person_names import visual_labels
            labels = visual_labels(self.process.profiles, self.code_owner) if judgment.visual else {}
            return packet(judgment.envelope, judgment.visual, self.subject_id, label=labels.get)
        judgment.delivery['envelope'] = await asyncio.to_thread(prepare_packet)
        environment = judgment.delivery['envelope'].get('environment')
        if (contact and environment and self.wakeups.pending_contact() is contact
                and environment['id'] in (contact.first_snapshot, contact.snapshot)
                and any(frame == environment['frame'] for frame, _ in judgment.envelope.visual_frames)):
            from jshi.vision.contact_sheet import sample_time
            judgment.visual_contact = contact
            judgment.delivery['envelope']['visual_field']['待判断的视觉线索'] = {
                '引用': 'V0', '观察': environment['description'][:200], '采样时间': sample_time(environment['captured']),
                '线索': contact.description,
                '引用条件': '仅当本批话语与这条线索是同一件事且本次已一并处理，在decision_refs加入V0。独立事件或拿不准时保留线索。'}
        if environment:
            for analysis in environment.get('analysis', ()):
                for face in (analysis.get('result') or {}).get('faces', ()):
                    oid = face.get('object_id')
                    if oid:
                        profile = self.process.profiles.get(oid)
                        face['person'] = self.assign_code(oid, profile.label if profile else '')
        packed = judgment.delivery['envelope']
        judgment.envelope = self.environment_scene.freeze(judgment.envelope, packed.get('visual_field'),
                                                         sound_code=self.sound_code, code_of=self.assign_code)
        packed['environment_scene'] = judgment.envelope.environment_inputs()
        if judgment.candidates_by_sample:
            judgment.delivery['named_people'] = known_names(self.code_owner, self.process.profiles)
        judgment.input_prepare_ms = round((monotonic() - input_prepare_started) * 1000)
        judgment.cutoff = min((u.received_at_ms for u in judgment.utterances if u.received_at_ms is not None), default=float("inf"))
        feedback = self.interaction_feedback.snapshot(cutoff_ms=judgment.cutoff)
        for row in feedback['questions']:
            row['targets'] = [self.assign_code(oid, self.code_labels.get(oid, '')) for oid in row.pop('target_ids')]
        judgment.delivery['interaction_feedback'] = feedback
        metrics = self.voice_timings.get(self.reply_epochs.get((judgment.snapshot or {}).get("reply_id")), (None, {}))[1]
        if metrics.get("reply_ready_at_ms", 0) > judgment.cutoff:
            judgment.delivery["pending"] = ""

    async def _judge_batch(self, judgment: JudgeMaterial):
        judgment.batch = self._jev_batch(judgment.utterances)
        for row, u in zip(judgment.batch, judgment.utterances):
            row['source'] = ('visual_environment' if u.speaker.method == 'visual_scene' else
                             'web_text' if u.speaker.method == 'user_selected' else 'voice')
            if judgment.candidates_by_sample and row['source'] == 'voice' and not (judgment.overlap or u.overlap):
                from jshi.vision.evidence import contemporaneous_faces
                nearby = [(at, people) for at, people in judgment.candidates_by_sample if contemporaneous_faces({'captured':at}, u)]
                if nearby:
                    midpoint = (u.recorded_start_at_ms + u.recorded_end_at_ms) / 2
                    sample_time, people = min(nearby, key=lambda sample: abs(sample[0]*1000 - midpoint))
                    offset = (sample_time*1000 - midpoint)/1000
                    timing = f'采样在本句录音中点{("前" if offset < 0 else "后")}{abs(offset):.1f}秒。'
                    row['candidates'].extend({**person, 'applicability':timing + person['applicability']}
                                             for person in people)
            if row['source'] == 'web_text':
                row['speaker'] = {'method': 'user_selected'}
            if row['source'] == 'visual_environment':
                row.update(who='unknown', candidates=[], voice_evidence={'strength':'unavailable','basis':'视觉观察，无声音身份'})
        if not judgment.batch:
            judgment.batch = [{'n': 1, 'text': judgment.envelope.text, 'who': 'unknown', 'at': time()*1000, 'source': judgment.envelope.source, 'voice_evidence': {'strength':'unavailable','basis':'非声音观察'}}]
        from jshi.voice.jev_material import task_context
        with stage(self.record, 'jev_task_context', input_ids=[u.input_id for u in judgment.utterances]):
            judgment.delivery['task_context'] = await asyncio.to_thread(task_context, self.process, self.subject_id,
                [u.speaker for u in judgment.utterances], code_of=lambda oid: self.assign_code(oid, self.code_labels.get(oid, '')))
        judgment.started = monotonic()
        jev_started_at_ms = time()*1000
        report_safely(self.record, 'voice_input_stage', {'stage': 'jev_material_prepare',
            'input_ids': [u.input_id for u in judgment.utterances],
            'started_at_ms': judgment.preparation_wall, 'finished_at_ms': jev_started_at_ms,
            'elapsed_ms': round((judgment.started-judgment.preparation_mono)*1000, 3)})
        await self.emit('flow_phase', lane='input', stage='jev', input_ids=[u.input_id for u in judgment.utterances if u.input_id])
        for u in judgment.utterances:
            if u.input_id in self.input_records:
                record = self.input_records[u.input_id]
                record['jev_started_at'] = judgment.started
                record.setdefault('jev_first_started_at', judgment.started)
                record['jev_rounds'] = record.get('jev_rounds', 0) + 1
                self.stamp_pipeline(u.input_id, jev_started_at_ms=jev_started_at_ms)
        for row, utterance in zip(judgment.batch, judgment.utterances):
            row['overlap'] = utterance.overlap
            source = self.input_records.get(utterance.input_id, {}).get('transcript')
            try:
                scope = json.loads(source.identity_note).get('person_scope') if source is not None else None
            except (ValueError, TypeError, AttributeError):
                scope = None
            if scope == 'unaligned_cloud_span' and utterance.speaker.method not in {'manual_annotation', 'user_selected'}:
                row.update(who='unknown', candidates=[], joint_evidence={}, person_scope=scope,
                           voice_evidence={'strength': 'unavailable', 'basis': '云端整段尚未完成按声音分人，不确认整段人物'})
        if judgment.visual and judgment.envelope.visual_field_anchor and judgment.utterances:
            scoped = await asyncio.to_thread(judgment.visual.store._brief_scope, self.subject_id, judgment.envelope.visual_field_anchor)
            if scoped:
                from jshi.vision.evidence import contemporaneous_faces
                for row, u in zip(judgment.batch, judgment.utterances):
                    if (self.face_question and self.face_question.played and row.get('source') == 'voice'
                            and row.get('person_scope') != 'unaligned_cloud_span' and not (judgment.overlap or u.overlap)):
                        from jshi.vision.identity_question import answer_sample
                        self.face_answer_samples[u.input_id] = await asyncio.to_thread(
                            answer_sample, judgment.visual.store, self.subject_id, judgment.envelope.visual_field_anchor, u)
                        if len(self.face_answer_samples) > 8:
                            self.face_answer_samples.pop(next(iter(self.face_answer_samples)))
                    if row.get('source') != 'voice' or not contemporaneous_faces(scoped, u):
                        continue
                    judgment.names = [{'人物': c['names'][0], '来源': c['source']} for c in row['candidates']
                             if c.get('names') and c.get('source') in ('voiceprint','personal_classifier')]
                    self.recent_scene_voice = ((scoped['field_stream'], scoped['start_seq']), u.recorded_end_at_ms/1000,
                                               {'原话':u.text[:160], '声音候选':judgment.names[:6],
                                                '重叠声音':bool(judgment.overlap or u.overlap)})

    async def _judge_call(self, judgment: JudgeMaterial, entry_job, retry_labels) -> JudgeRun | None:
        delivery = judgment.delivery
        from jshi.voice.jev import BatchItem
        path, timed_out = "model", False
        prompt_activity_id = "jev-" + uuid4().hex
        sent_requests = []

        def capture_request(request):
            sent_requests.append(request)
            self.process._record_step_input(request, self.jev.model, subject_id=self.subject_id,
                                            activity_id=prompt_activity_id)

        def open_batch(reason):
            # Timeout / concurrent-busy are also JEV-unavailable: do not fail-open into respond.
            action, hold_reason = VoiceJEV._unavailable_hold(delivery, batch_reason=reason)
            items = tuple(BatchItem(int(item["n"]), "no", 0.5, reason,
                                    relevance="unrelated") for item in judgment.batch)
            return BatchDecision(action, hold_reason, items, "", False, model_error=reason)

        self.jev_running = {f for f in self.jev_running if not f.done()}
        loop = asyncio.get_running_loop()

        validity = {'epoch': self.epoch, 'generation': judgment.material['generation'], 'expired': False}
        entry_result = None

        def same_sources():
            for utterance in judgment.utterances:
                source = self.input_records.get(utterance.input_id, {})
                latest = source.get('transcript')
                from jshi.voice.transcripts import equivalent_input_revision
                if source.get('superseded_by') or (latest is not None and not equivalent_input_revision(latest.text, utterance.text)):
                    return False
            return True

        own_inputs = {u.input_id for u in judgment.utterances}
        reviewed_reply = (judgment.snapshot or {}).get('reply_id') if judgment.state in {'playing', 'paused', 'queued'} else None
        playback_changed = False

        def is_current():
            return ((entry_job is None or entry_job.valid) and same_sources() and not validity['expired'] and not self.closed
                    and self._epoch_current(validity['epoch'], own_inputs)
                    and self.jev_scene_store.state['generation'] == validity['generation']
                    and self._shared_scene_revision() == judgment.shared_revision
                    and (not judgment.read_labels or judgment.read_labels(self.subject_id) == judgment.revision))

        async def apply_entry(result):
            nonlocal entry_result, playback_changed
            if entry_job is not None and not await entry_job.permit():
                return False
            if not is_current():
                return False
            entry_result = result
            if result.control in {'stop', 'redirect'}:
                if reviewed_reply and not self.delivery.accepts(reviewed_reply):
                    playback_changed = True
                    return False
                await self.stop('semantic_' + result.control)
                validity['epoch'] = self.epoch
                entry_result = replace(result, control_applied=True, applied_epoch=self.epoch)
                return self.epoch
            return None

        def on_entry(result):
            return asyncio.run_coroutine_threadsafe(apply_entry(result), loop).result()

        from jshi.voice.jev_decision import entry_bridge
        delivery = {**delivery, '_decision_entry': entry_bridge(self.decisions),
                    'interaction_origin': getattr(self, 'jev_interaction_origin', None)}
        from copy import copy
        gate_snapshot = copy(self.jev)
        gate_snapshot._cooldown_owner = self.jev
        gate_snapshot.capability_activity = prompt_activity_id

        def run():
            if hasattr(self.jev, "decide_batch"):
                if isinstance(self.jev, VoiceJEV) and type(self.jev).decide_batch is VoiceJEV.decide_batch:
                    return gate_snapshot.decide_batch(self.subject_id, judgment.batch, judgment.context, delivery,
                                                 overlap=judgment.overlap, on_request=capture_request, on_entry=on_entry, is_current=is_current)
                return self.jev.decide_batch(self.subject_id, judgment.batch, judgment.context, delivery, overlap=judgment.overlap)
            legacy_delivery = self._single_jev_context(delivery, judgment.context, judgment.utterances, judgment.cutoff)
            decision = self.jev.decide(self.subject_id, "\n".join(item["text"] for item in judgment.batch),
                                       asdict(judgment.speaker), legacy_delivery, overlap=judgment.overlap)
            return VoiceJEV()._from_legacy(decision, judgment.batch)

        if len(self.jev_running) >= self.jev_workers:
            path = "rule"
            result = open_batch("上一次初判尚未结束")
        else:
            self.jev_future = loop.run_in_executor(self.jev_executor, run)
            self.jev_running.add(self.jev_future)
            try:
                limit = self.timeout_s * (2 if getattr(self.jev, 'mode', 'legacy') in {'split', 'serial', 'decision'} else 1)
                result = await asyncio.wait_for(asyncio.shield(self.jev_future), limit)
            except asyncio.TimeoutError:
                path, timed_out = "timeout_rule", True
                validity['expired'] = True
                if entry_result is not None:
                    result = replace(entry_result, action='stop' if entry_result.control == 'stop' else 'ignore',
                        route='background', direct_reply='', waiting_reply='', model_error='JEV1_2超时，保留入口判断')
                else:
                    result = open_batch("未能初判")
        # A correction arriving during the model call invalidates its result,
        # even if the asynchronous writer has not run yet.
        self._sync_scene_updates()
        labels_changed = bool(judgment.read_labels and await asyncio.to_thread(judgment.read_labels, self.subject_id) != judgment.revision)
        if (labels_changed and retry_labels and same_sources() and not self.closed and not timed_out
                and validity['epoch'] == self.epoch and not playback_changed
                and (not entry_job or entry_job.valid) and (not entry_result or not entry_result.control_applied)):
            validity['expired'] = True
            return None
        stale_causes = [cause for cause, failed in (
            ('source', not same_sources()), ('closed', self.closed),
            ('entry_job', entry_job is not None and not entry_job.valid),
            ('playback', playback_changed), ('visual_annotation', labels_changed),
            ('epoch', not self._epoch_current(validity['epoch'], own_inputs)),
            ('generation', self.jev_scene_store.state['generation'] != validity['generation'])) if failed]
        if set(stale_causes) - {'entry_job'}:
            result = replace(result, action='ignore', control='keep', route='background',
                             direct_reply='', waiting_reply='', items=(), judged=False,
                             routing_error=result.routing_error or 'JEV结果过期，不提交回应')
        validity['expired'] = True
        # Match the standalone text endpoint: an invalid gate must not swallow
        # explicitly submitted text. Main still judges meaning and may stay silent.
        text_fallback = bool(result.model_error and not stale_causes and result.control != 'stop'
                             and not any(s.get('error_kind') == 'stale' for s in result.stage_records)
                             and judgment.utterances and all(u.speaker.method == 'user_selected' for u in judgment.utterances))
        if text_fallback:
            result = replace(result, action='respond', route='main', control='keep',
                utterance_complete='uncertain', direct_reply='', waiting_reply='', main_prompt_hint=None,
                items=tuple(BatchItem(i + 1, 'maybe', reason='明确提交的文字，入口失败交主认知复核',
                    relevance='uncertain') for i, u in enumerate(judgment.utterances)),
                process_refs=tuple(f'I{i+1}' for i in range(len(judgment.utterances))), pending_refs=())
        return JudgeRun(result, delivery, path, prompt_activity_id, sent_requests, stale_causes, text_fallback, timed_out)

    async def _judge_record(self, judgment: JudgeMaterial, attempt: JudgeRun, schedule_scope):
        result = VoiceJEV.enforce_completeness(attempt.result)
        decision = InterruptDecision(result.action, result.reason, result.claimed_name)
        await self.emit('flow_phase', lane='input', stage='judged', input_ids=[u.input_id for u in judgment.utterances if u.input_id])
        mode = result.stage_records[0]['mode'] if result.stage_records else getattr(self.jev, 'mode', 'legacy')
        record = judgment_record(result, input_ids=[u.input_id for u in judgment.utterances], mode=mode,
            ms=round((monotonic()-judgment.started)*1000), input_prepare_ms=judgment.input_prepare_ms,
            prompt_activity_id=attempt.prompt_activity_id, timed_out=attempt.timed_out)
        record.update(action=decision.action, fallback_to_main=attempt.text_fallback, path=attempt.path,
            timed_out=attempt.timed_out, reason=decision.reason[:80], needs_main_review=result.needs_main_review,
            prompt_policy_version=6, identity_only=bool(result.items) and all(item.identity_only for item in result.items),
            prompt_requested=bool(attempt.sent_requests) if type(self.jev) is VoiceJEV else None,
            control_applied=result.control_applied, applied_epoch=result.applied_epoch, routing_error=result.routing_error)
        if record['failure_kind'] == 'stale' or set(attempt.stale_causes) - {'entry_job'}:
            record['stale_causes'] = attempt.stale_causes
        if result.interaction == 'direct' and not result.routing_error and result.judged:
            # Store only a human-originated contact that JEV actually accepted.
            # Assistant playback, inferred scene summaries and mere topic overlap
            # cannot bootstrap a conversation. This state is connection-local.
            from jshi.voice.jev_serial import voice_interaction_origin
            origin = voice_interaction_origin({
                'lines': [{'text': u.text, 'source': 'web_text' if u.speaker.method == 'user_selected'
                           else 'visual_environment' if u.speaker.method == 'visual_scene' else 'voice'} for u in judgment.utterances],
                'state': {'names': judgment.names}, 'environment': attempt.delivery.get('environment'),
                'availability': {'image_available': bool((attempt.delivery.get('environment') or {}).get('image_available'))}})
            if origin and result.control != 'stop':
                self.jev_interaction_origin = {**origin, 'at_ms': judgment.cutoff}
            for u in judgment.utterances:
                if u.speaker.method not in {'unassigned_audio','visual_scene','voice_scene'}:
                    judgment.acquaintances.record(self.subject_id, 'encounter:'+self.session_id+':'+u.speaker.object_id,
                        u.speaker.object_id, 'encounter', {'session':self.session_id,'input_id':u.input_id,
                            'text':u.text,'source':u.speaker.method})

        record['reason'] = decision.reason
        playing = self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'} or self.active_turn is not None
        from jshi.voice.jev import promote_withheld_stop
        if promote_withheld_stop(record, playing):
            record['stop_promoted'] = True
            record['control'] = 'stop'
            record['route'] = 'background'
            record['action'] = 'stop'
            decision = InterruptDecision('stop', record['decision_reason'] or 'withheld stop')
            result = replace(result, control='stop', action='stop', route='background', reason=decision.reason)
        await self.emit('jev_completeness', utterance_complete=result.utterance_complete, control=record['control'],
                        route=record.get('route') or result.route, input_ids=[u.input_id for u in judgment.utterances],
                        failed=bool(result.model_error), at_ms=time()*1000)
        record['direct_reply'] = result.direct_reply if not attempt.timed_out else ''
        record['waiting_reply'] = result.waiting_reply if not attempt.timed_out else ''
        record['front_choice'] = result.front_choice if not attempt.timed_out else 'background'
        record['route'] = record.get('route') or result.route
        record['shared_scene_revision'] = list(judgment.shared_revision)
        record['visual_snapshot_id'] = judgment.envelope.visual_snapshot_id
        record['visual_field_anchor'] = judgment.envelope.visual_field_anchor
        record['environment_scene'] = judgment.envelope.environment_scene
        record['visual_frames'] = judgment.envelope.visual_frames
        if (judgment.visual_contact and 'V0' in result.decision_refs and result.judged
                and not (result.model_error or result.routing_error or attempt.timed_out or attempt.stale_causes)
                and record['route'] in {'main', 'self_reply'}):
            record['visual_contact_covered'] = self.wakeups.cover_contact(judgment.visual_contact)
        record['input_parts'] = [asdict(p) for p in judgment.envelope.parts]
        self.record('voice_jev_diagnostics', {**record, 'model_raw': result.model_raw,
            'model_error': result.model_error})
        jev_finished_at_ms = time()*1000
        for u in judgment.utterances:
            if u.input_id in self.input_records:
                self.input_records[u.input_id]['jev_finished_at'] = monotonic()
                self.stamp_pipeline(u.input_id, jev_finished_at_ms=jev_finished_at_ms)
        await self.publish_pipeline(u.input_id for u in judgment.utterances if u.input_id)
        if (attempt.timed_out or result.model_error) and monotonic() - self._last_jev_notice >= 30:
            self._last_jev_notice = monotonic()
            categories = {'billing':'计费失败', 'authentication':'认证或权限失败', 'rate_limit':'限流',
                          'timeout':'超时', 'transport':'网络连接失败', 'provider_http':'服务请求失败',
                          'output_json':'JSON解析失败', 'output_schema':'输出格式不符合约定',
                          'routing':'路由校验失败', 'stale':'材料已过期', 'cooldown':'接口冷却中'}
            message = ('入口判断'+categories.get(record['failure_kind'], '失败')+
                       ('；已将明确提交的文字交主认知复核，诊断已保留。' if attempt.text_fallback
                        else '；本轮不开口，原话与诊断记录已保留。'))
            await self.emit('notice', text=message)
        elif result.routing_error and monotonic() - self._last_jev_notice >= 30:
            self._last_jev_notice = monotonic()
            await self.emit('notice', text=result.routing_error)
        schedule = self.entry_scheduler.schedule
        matter = schedule.current()
        if (self.decisions.config['mode'] == 'active' and matter and not matter.cancelled
                and schedule_scope.input_version == matter.input_version
                and not result.model_error and not result.routing_error and result.judged
                and result.route != 'wait'):
            attempt = matter.attempts.get(matter.current_attempt)
            if attempt:
                effect = schedule._reapprove(matter, attempt, schedule_scope)
                # New answers may start after this decision; old ones only resume on keep.
                if result.control == 'keep':
                    await self.apply_schedule_effect(effect)
        return decision, record, result.items

    @input_stage('jev_people_material')
    def _jev_batch(self, utterances):
        from jshi.voice.scene_material import audio_delivery_evidence
        utterances = tuple(utterances)
        batch = []
        ids = {r['object_id'] for u in utterances for r in (
            *self.candidate_cache.get(u.input_id, []),
            *self.input_records.get(u.input_id, {}).get('personal_classifier', {}).get('ranking', []))}
        profiles = self.process.profiles
        names = (profiles.name_material(ids) if hasattr(profiles, 'name_material') else
                 {oid:(profiles.get(oid),profiles.address_line(oid)) for oid in ids})
        for index, utterance in enumerate(utterances, start=1):
            if utterance.speaker.method == 'visual_scene':
                batch.append({'n':index,'input_id':utterance.input_id,'track':'','sound':'',
                              'who':'unknown','text':utterance.text,'seconds':0,'basis':'visual_scene',
                              'at':utterance.received_at_ms,'at_ms':utterance.start_ms,'candidates':[],
                              'short_voice_hint':{},'source':'visual_environment',
                              'voice_evidence':{'strength':'unavailable','basis':'视觉观察，无声音身份'}})
                continue
            candidates = []
            for item in self.candidate_cache.get(utterance.input_id, []):
                code = self.assign_code(item["object_id"], item.get("label") or "")
                profile, address = names.get(item['object_id'], (None, ''))
                candidates.append({"who": code, "score": item.get("score"), "source": item.get("source") or "voiceprint",
                    **{key:item[key] for key in ('reference_count', 'stddev', 'sample_limited') if key in item},
                    "names": [profile.label, *profile.aliases] if profile else [],
                    "portrait_names": address})
            personal=self.input_records.get(utterance.input_id,{}).get('personal_classifier',{})
            for item in personal.get('ranking',[]):
                code=self.assign_code(item['object_id'],item.get('label',''))
                existing=next((c for c in candidates if c['source']=='personal_classifier' and c['who']==code),None)
                if existing is not None:
                    existing.update(verified=item.get('verified',True),threshold=item.get('threshold',.8))
                    if item.get('repeated_short_audio'):
                        existing['applicability'] = '同一短句重复拼接；按同一人物声纹与MLP三档分数条件确认，原声未变长，不是独立证据'
                    continue
                profile=names.get(item['object_id'], (None, ''))[0]
                if profile is None or profile.status=='rejected':continue
                candidates.append({'who':self.assign_code(item['object_id'],profile.label),'score':item['score'],
                    'source':'personal_classifier','verified':item.get('verified',True),
                    **({'applicability':'同一短句重复拼接；按同一人物声纹与MLP三档分数条件确认，原声未变长，不是独立证据'}
                       if item.get('repeated_short_audio') else {}),
                    'threshold':item.get('threshold',.8),'names':[profile.label,*profile.aliases]})
            comparison=self.identity_comparison(utterance.input_id)
            joint={k:v for k,v in comparison.items() if k not in {'voice','mlp','confirmation'}}
            for kind in ('voice','mlp','confirmation'):
                if kind in comparison:
                    r=comparison[kind]
                    joint[kind]={'p':self.assign_code(r['object_id'],r.get('label','')),
                        **{k:round(v,3) if type(v) is float else v for k,v in r.items() if k not in {'object_id','label'}}}
            check = self.input_records.get(utterance.input_id, {})
            measured = [r for r in candidates if r.get('source') in {'voiceprint', 'voiceprint_match', 'repeated_short_audio'}
                        and type(r.get('score')) in (int, float)]
            voice = self.voice_evidence(utterance, candidates)
            voice['measurement'] = {
                'status': check.get('candidate_status', 'not_recorded'),
                'result': '已取得相似度；是否确认以本句voice结论为准' if measured else '本轮未取得可用相似度；检查status原因，不能等同未运行',
                'repeated_short_audio': bool(check.get('short_voice_hint'))}
            batch.append({"n": index, "input_id": utterance.input_id, "track": utterance.speaker.track_id,
                          "sound": self.sound_code(utterance),
                          "who": self.display_speaker(utterance.speaker), "text": utterance.text,
                          "seconds": round(max(0, utterance.end_ms - utterance.start_ms) / 1000, 2),
                          "basis": utterance.speaker.method, "at": utterance.received_at_ms, "at_ms": utterance.start_ms, "candidates": candidates,
                          "short_voice_hint": self.input_records.get(utterance.input_id, {}).get('short_voice_hint', {}),
                          "asr_previous": [s if len(s) <= 300 else s[:300]+'…（此前转写较长，此处截取）'
                                           for s in check.get('asr_previous', ())],
                          "audio_delivery": audio_delivery_evidence(check),
                          "joint_evidence":joint,"voice_evidence": voice})
        return batch

    def _jev_context(self, utterances):
        current_ids = {u.input_id for u in utterances}
        cutoff = min((u.received_at_ms for u in utterances if u.received_at_ms is not None), default=time()*1000)
        _, context = self.jev_scene_store.view(cutoff, current_ids)
        # Explicit JEV holds must survive background scene summarization. Preserve
        # original wording and attribution; do not concatenate different speakers.
        max_age_ms = float(os.getenv('JSHI_JEV_CONTEXT_IDLE_SECONDS', '300'))*1000
        self.jev_pending_inputs = {iid:u for iid,u in self.jev_pending_inputs.items()
            if u.received_at_ms is not None and cutoff-u.received_at_ms <= max_age_ms}
        present = current_ids | {r.get('input_id') for r in context}
        for iid, u in self.jev_pending_inputs.items():
            if iid not in present and u.received_at_ms <= cutoff:
                context.append({'input_id':iid, 'text':u.text, 'at':u.received_at_ms,
                    'p':self.assign_code(u.speaker.object_id,u.speaker.label)
                        if u.speaker.method != 'unassigned_audio' else 'unknown',
                    'track':u.speaker.track_id,'basis':u.speaker.method,
                    'entry_status':'pending_continuation'})
        context.sort(key=lambda r:r.get('at') or 0)
        from jshi.voice.jev_scene import recent_episode
        heard = recent_episode(list(self.played_history), cutoff)
        return context, "\n".join(r["text"] for r in heard)

    def _capture_jev_inputs(self, current, items=(), *, entry_status=None, interaction=None):
        marks = {r.n: r for r in items}
        evidence_rows = self._jev_batch(current)
        for n, u in enumerate(current, 1):
            latest = self.input_records.get(u.input_id, {}).get('transcript')
            if latest is not None:
                u = replace(u, text=latest.text)
            if self.input_records.get(u.input_id, {}).get('superseded_by'):
                continue
            self.dialogue.input(self.subject_id, u.input_id, u.text, u.speaker.label, u.received_at_ms, actor_id=u.speaker.object_id)
            if u.input_id not in self.recorded_inputs:
                if u.speaker.method == 'user_selected':
                    self.record('web_text_input', {'input_id':u.input_id, 'text':u.text,
                        'speaker':asdict(u.speaker), 'at':u.received_at_ms})
                else:
                    self.record('voice_scene_input', {**asdict(u),
                        'voice_confidence': self.voice_confidence_marker(u.input_id, u.speaker)})
                self.recorded_inputs.append(u.input_id)
            code = self.assign_code(u.speaker.object_id, u.speaker.label) if u.speaker.method not in {"unassigned_audio", "visual_scene"} else "unknown"
            row = {"p": code, "text": u.text, "at": u.received_at_ms, "basis": u.speaker.method,
                   "status": u.speaker.status, "track": u.speaker.track_id, "input_id": u.input_id,
                   "entry_status": entry_status or ('completed' if n in marks and marks[n].speaker_pick else 'failed'),
                   "voice": evidence_rows[n-1]['voice_evidence'],
                   "joint_evidence": evidence_rows[n-1].get('joint_evidence',{}),
                   "candidates": [{"p": c['who'],
                                   ('classification_score' if c.get('source')=='personal_classifier' else 'similarity'):c.get('score'),
                                   "source": c.get('source'), "verified":c.get('verified'),
                                   "names": c.get('names', [])} for c in evidence_rows[n-1]['candidates']],
                   "short_voice_hint": evidence_rows[n-1]['short_voice_hint']}
            source_record = self.input_records.get(u.input_id, {})
            if evidence_rows[n-1].get('audio_delivery'):
                row['audio_delivery'] = evidence_rows[n-1]['audio_delivery']
            item_interaction = interaction
            if item_interaction is None and n in marks and getattr(marks[n], 'to_jiangshi', None) == 'yes':
                item_interaction = 'direct'
            if item_interaction in {'direct', 'uncertain', 'none'}:
                source_record['entry_interaction'] = item_interaction
            if source_record.get('entry_interaction') in {'direct', 'uncertain', 'none'}:
                # Recapturing the same input for main must not erase its prior direction.
                row['entry_interaction'] = source_record['entry_interaction']
                if source_record['entry_interaction'] == 'direct':
                    self.human_interaction[u.speaker.object_id] = monotonic()
                    self.wakeups.note_activity()
            initial = self.source_speakers.get(u.input_id, u.speaker)
            row["voice_initial"] = {"p": self.assign_code(initial.object_id, initial.label) if initial.method not in {"unassigned_audio", "visual_scene"} else "unknown",
                "basis": initial.method, "similarity": initial.confidence}
            if n in marks:
                item = marks[n]
                row["judgment"] = {"person": item.speaker_pick, "certainty": item.speaker_level,
                                   "why": item.speaker_reason or item.reason}
                if not item.identity_only:  # Historical adapters only.
                    row['judgment']['to'] = item.to_jiangshi
            self.jev_scene_store.append(u.input_id, row, codes=self.code_owner, labels=self.code_labels)
