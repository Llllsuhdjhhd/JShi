"""Dispatch a prepared voice turn, then consume its delivery and tool results."""
from __future__ import annotations

import asyncio
import json
import logging
from time import monotonic, time
from dataclasses import asdict, dataclass, field, replace
from jshi.capabilities import presentation_actions
from jshi.core.envelope import InputEnvelope
from jshi.models import ResponseItem, ResponsePlan
from jshi.voice.timing import stage


@dataclass
class VoiceTurn:
    envelope: InputEnvelope
    epoch: int
    turn_key: tuple
    loop: asyncio.AbstractEventLoop
    feedback_revision: int
    began: float = field(init=False)
    rows: list = field(init=False)
    metrics: dict = field(init=False)
    current_ids: set = field(init=False)
    audio_end_mono: float | None = field(init=False)
    emitted: bool = False


class VoiceTurnMixin:
    async def _respond(self, envelope, epoch: int) -> ResponsePlan | None:
        loop = asyncio.get_running_loop()
        if envelope.source == 'initiative' and envelope.visual_snapshot_id:
            handled, plan, envelope = await self._respond_to_scene(envelope, epoch)
            if handled:
                return plan
        elif envelope.source == 'initiative':
            from .visual_arrival import prepare_scene_review
            envelope = await prepare_scene_review(envelope, getattr(self.process, 'vision', None),
                                                  self.subject_id, self.environment_scene, self.jev_scene_store)
        preparation_started = monotonic()
        prepared, preparation_route = (None, 'tool_event') if envelope.source == 'tool_event' else await self.preparation.finish(envelope)
        preparation_finish_ms = round((monotonic() - preparation_started) * 1000)
        if self.closed or epoch != self.epoch:
            return
        from jshi.voice.transcripts import equivalent_input_revision
        if any(self.input_records.get(u.input_id, {}).get('superseded_by') or
               (self.input_records.get(u.input_id, {}).get('transcript') is not None and
                not equivalent_input_revision(u.text, self.input_records[u.input_id]['transcript'].text))
               for u in envelope.current_utterances):
            self.record('voice_answer_discarded', {'input_ids': [u.input_id for u in envelope.current_utterances],
                        'reason': 'source_changed_during_preparation'})
            return
        preparation_context = json.dumps(prepared.model_material(include_memories=False), ensure_ascii=False) if prepared else ''
        feedback_revision = self.feedback.revision
        self.turn_sequence += 1
        turn_key = (epoch, self.turn_sequence)
        if envelope.tool_event_ids:
            self.tool_notice_deliveries[turn_key] = tuple(envelope.tool_event_ids)
        self.reply_input_ids[turn_key] = [u.input_id for u in envelope.current_utterances]
        self.answer_status[turn_key] = 'running'
        envelope = replace(envelope, screen_avatar=self.screen_avatar, delivery_context='\n'.join(filter(None,
            (envelope.delivery_context, self._answer_handling_context()))))
        while len(self.reply_input_ids) > 32:
            old_key = next(iter(self.reply_input_ids))
            self.reply_input_ids.pop(old_key)
            self.answer_status.pop(old_key, None)
        turn = VoiceTurn(envelope, epoch, turn_key, loop, feedback_revision)
        self._turn_metrics(turn, preparation_started, preparation_finish_ms)
        plan_ready = self._make_plan_ready(turn)
        self._schedule_waiting_ack(turn, preparation_route)
        result, response, selected = await self._run_experience(turn, prepared, preparation_context, plan_ready)
        return await self._finish_turn(turn, result, response, selected, plan_ready)

    def _turn_metrics(self, turn, preparation_started, preparation_finish_ms):
        turn.began = monotonic()
        main_started_at_ms = time()*1000
        for u in turn.envelope.current_utterances:
            self.stamp_pipeline(u.input_id, main_started_at_ms=main_started_at_ms)
        turn.rows = [self.input_records[u.input_id] for u in turn.envelope.current_utterances if u.input_id in self.input_records]
        self._record_stage_latency(turn.envelope, turn.began, turn.turn_key)
        calls = [*self.unreported_jev, *turn.envelope.jev_calls]
        self.unreported_jev.clear()
        turn.metrics = {'input_to_main_ms': round((turn.began - min(r['at'] for r in turn.rows)) * 1000) if turn.rows else None,
                   'queue_wait_ms': max((round((turn.began-r.get('ready_at', turn.began))*1000) for r in turn.rows), default=None),
                   'asr_lag_ms': max((r['asr_lag_ms'] for r in turn.rows if r.get('asr_lag_ms') is not None), default=None),
                   'jev_ms': sum(call['ms'] for call in calls), 'jev_calls': calls}
        turn.current_ids = {u.input_id for u in turn.envelope.current_utterances}
        turn.metrics['current_jev_ms'] = sum(call['ms'] for call in calls if turn.current_ids.intersection(call.get('input_ids', ())))
        turn.metrics['historical_jev_ms'] = turn.metrics['jev_ms'] - turn.metrics['current_jev_ms']
        if turn.rows:
            first = min(turn.rows, key=lambda r: r['at'])
            current_calls = [call for call in calls if turn.current_ids.intersection(call.get('input_ids', ()))]
            turn.envelope = replace(turn.envelope, entry_timing={
                'received_mono': first['at'], 'received_at_ms': first.get('received_at_ms'),
                'source': turn.envelope.source, 'batch_origin': 'first_current_input_received',
                'input_prepare_ms': sum(call.get('input_prepare_ms', 0) for call in current_calls),
                'jev_ms': turn.metrics['current_jev_ms'],
                'historical_jev_ms': turn.metrics['historical_jev_ms'],
                'ready_queue_wait_ms': max((round((preparation_started - r.get('ready_at', preparation_started)) * 1000)
                                            for r in turn.rows), default=None),
                'preparation_finish_ms': preparation_finish_ms,
                'audio_end_received_at_ms': max((r['pipeline']['audio_end_received_at_ms'] for r in turn.rows
                    if r.get('pipeline', {}).get('audio_end_received_at_ms') is not None), default=None),
            })
        turn.metrics['input_timings'] = [{
            'input_id': u.input_id, 'received_at_ms': r.get('received_at_ms'),
            'estimated_audio_end_at_ms': u.recorded_end_at_ms,
            'audio_end_received_at_ms': r.get('pipeline', {}).get('audio_end_received_at_ms'),
            'collection_wait_ms': round(max(0, r.get('group_ready_at', r['at']) - r['at']) * 1000),
            'identity_ms': r.get('identity_ms', 0), 'candidate_ms': r.get('candidate_ms', 0),
            'jev_ms': round(max(0, r.get('jev_finished_at', r['at']) - r.get('jev_started_at', r['at'])) * 1000),
            'ready_queue_wait_ms': round(max(0, turn.began - r.get('ready_at', turn.began)) * 1000),
        } for u in turn.envelope.current_utterances if (r := self.input_records.get(u.input_id)) is not None]
        turn.metrics['estimated_audio_end_at_ms'] = max((u.recorded_end_at_ms for u in turn.envelope.current_utterances
                                          if u.recorded_end_at_ms is not None), default=None)
        # All current inputs must have anchors for a complete batch endpoint.
        audio_ends = [r.get('asr_timing', {}).get('_audio_end_received_mono') for r in turn.rows]
        turn.audio_end_mono = (max(audio_ends) if len(turn.rows) == len(turn.envelope.current_utterances)
                          and audio_ends and all(t is not None for t in audio_ends) else None)
        turn.metrics.update({"speech_group_wait_ms": max((round((r.get("group_ready_at", r["at"]) - r["at"]) * 1000) for r in turn.rows), default=0),
            'online_identity_ms':sum(r.get('online_identity_ms',0) for r in turn.rows),
            "input_worker_wait_ms": max((round((r.get("worker_started_at", r["at"]) - r["at"]) * 1000) for r in turn.rows), default=0),
            "speech_collection_ms": max((round((r.get("group_ready_at", r["at"]) - r.get("worker_started_at", r["at"])) * 1000) for r in turn.rows), default=0),
            "identity_ms": sum(r.get("identity_ms", 0) for r in turn.rows),
            "candidate_ms": sum(r.get("candidate_ms", 0) for r in turn.rows),
            "candidate_status": [r.get("candidate_status", "") for r in turn.rows],
            "write_barrier_ms": max((r.get("write_barrier_ms", 0) for r in turn.rows), default=0),
            "ready_queue_wait_ms": max((round((turn.began - r.get("ready_at", turn.began)) * 1000) for r in turn.rows), default=0)})
        self.voice_timings[turn.turn_key] = (turn.began, turn.metrics)
        if len(self.voice_timings) > 32:
            self.voice_timings.pop(next(iter(self.voice_timings)))

    def _make_plan_ready(self, turn):
        def plan_ready(plan):
            if turn.emitted or turn.epoch != self.epoch or self.closed or turn.turn_key in self.retired_turns:
                if not turn.emitted:
                    self.record('voice_answer_discarded', {'turn_key': turn.turn_key, 'input_ids': list(turn.current_ids),
                        'reason': self.retired_turns.get(turn.turn_key, 'closed' if self.closed else 'epoch_changed')})
                return
            if any(c.get('silent_operation') for c in turn.envelope.jev_calls):
                turn.emitted = True
                return
            turn.emitted = True
            actions = presentation_actions(self.process, self.screen_avatar, plan.items)
            if actions and turn.epoch == self.epoch and not self.closed:
                turn.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.emit('embodied',
                    turn_key=list(turn.turn_key), actions=actions)))
            turn.metrics['model_to_reply_ms'] = round((monotonic() - turn.began) * 1000)
            from jshi.voice.wait_ack import model_key
            level = (turn.envelope.jev_calls[-1].get('main_prompt_hint') or {}).get('level', 1) if turn.envelope.jev_calls else 1
            try:
                self.wait_ack_timing.observe(model_key(self.process), level, turn.metrics['model_to_reply_ms']/1000)
            except OSError:
                logging.getLogger(__name__).exception('Waiting latency statistics could not be saved')
            turn.metrics['main_start_to_reply_ms'] = turn.metrics['model_to_reply_ms']
            turn.metrics['reply_ready_at_ms'] = time() * 1000
            from jshi.voice.latency import elapsed_ms
            reply_mono = monotonic()
            turn.metrics['speech_to_reaction_ms'] = None  # Acoustic speech-end time is not measured.
            turn.metrics['audio_end_received_to_reaction_ms'] = elapsed_ms(reply_mono, turn.audio_end_mono)
            turn.metrics['received_to_reaction_ms'] = elapsed_ms(reply_mono, max((r['at'] for r in turn.rows), default=None))
            # Only enqueue on the event loop. Neither synthesis nor playback
            # blocks cognition or the independent write-zone call.
            valid = {u.speaker.object_id for u in (*turn.envelope.utterances, *turn.envelope.current_utterances)} | {turn.envelope.speaker.object_id}
            items = tuple(ResponseItem(i.channel, i.text, tuple(t for t in (self.object_of(token) for token in i.target_ids) if t in valid))
                          for i in plan.items if i.channel == "verbal" and i.text.strip()
                          and (not i.target_ids or any(self.object_of(t) in valid for t in i.target_ids))) if plan.mode == "respond" else ()
            if not items:
                self.answer_status[turn.turn_key] = 'silent'
                return
            self.answer_status[turn.turn_key] = 'ready'
            from jshi.voice.delivery import sentences
            self.dialogue.plan(self.subject_id, self.session_id + ':' + str(turn.turn_key), self.session_id,
                [segment for item in items for segment in sentences(item.text)], owner=turn.envelope.speaker.object_id)
            turn.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._start_main_verbal(turn, items)))
        return plan_ready

    async def _start_main_verbal(self, turn, items):
        envelope = turn.envelope
        spoken = '\n'.join(i.text for i in items)
        targets = {target for i in items for target in i.target_ids}
        if len(targets) <= 1 and not (envelope.overlap or any(u.overlap for u in envelope.current_utterances)):
            await self._prepare_spoken_face_question(spoken, turn.turn_key, turn.epoch,
                envelope.visual_snapshot_id, envelope.visual_field_anchor)
        await self._start_plan(items, envelope.speaker.object_id, turn.epoch, turn.turn_key)

    def _schedule_waiting_ack(self, turn, preparation_route):
        if len(turn.envelope.jev_calls) == 1:
            call = turn.envelope.jev_calls[0]
            brief = ('我再想一下。' if preparation_route == 'restart' else call.get('waiting_reply', ''))
            if (brief and set(call.get('input_ids', ())) == turn.current_ids
                    and call.get('collection_complete') is not False
                    and not self.pending_voice and not turn.envelope.overlap
                    and not self.output_disconnected
                    and self.delivery.snapshot().get('state') not in {'playing', 'paused', 'queued'}):
                from jshi.voice.wait_ack import ack_context
                turn.envelope = replace(turn.envelope, delivery_context='\n'.join(filter(None,
                    (turn.envelope.delivery_context, ack_context(brief)))))
                ack_key = (turn.epoch, -self.turn_sequence)
                self.reply_input_ids[ack_key] = [u.input_id for u in turn.envelope.current_utterances]
                self.voice_timings[ack_key] = (monotonic(), {'route':'waiting_ack'})
                async def short_feedback():
                    if (turn.emitted or self.closed or turn.epoch != self.epoch or not self.input_idle.is_set() or self.preparation.fragments
                            or not self.feedback.claim('reconsider_ack' if preparation_route == 'restart' else 'waiting_ack',
                                turn.feedback_revision, busy=self.delivery.snapshot().get('state') in {'playing','paused','queued'},
                                speaking=self.speech_active(), overlap=turn.envelope.overlap, enabled=True)
                            or not self.wait_ack_timing.claim_ack()):
                        return
                    await self._start_plan((ResponseItem('verbal', brief, (turn.envelope.speaker.object_id,)),),
                                           turn.envelope.speaker.object_id, turn.epoch, ack_key)
                    await self.emit('jev_reply', text=brief, route='waiting_ack', main_called=True, memory_written=False)
                feedback_task = asyncio.create_task(short_feedback())
                self.background_tasks.add(feedback_task)
                feedback_task.add_done_callback(self.background_tasks.discard)

    async def _run_experience(self, turn, prepared, preparation_context, plan_ready):
        await self.publish_pipeline(u.input_id for u in turn.envelope.current_utterances if u.input_id)
        await self.emit("thinking", source=turn.envelope.source)
        def phase_ready(stage):
            turn.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.emit('flow_phase',
                lane='main', stage=stage, source=turn.envelope.source,
                input_ids=[u.input_id for u in turn.envelope.current_utterances if u.input_id])))
            if stage == 'reconsider':
                async def reconsider_feedback():
                    if (turn.emitted or self.closed or turn.epoch != self.epoch or not self.input_idle.is_set() or self.preparation.fragments
                            or not self.wait_ack_timing.claim_ack()
                            or not self.feedback.claim('reconsider_ack', turn.feedback_revision,
                                busy=self.delivery.snapshot().get('state') in {'playing','paused','queued'},
                                speaking=self.speech_active(), overlap=turn.envelope.overlap, enabled=True)):
                        return
                    ack_key = (turn.epoch, -self.turn_sequence)
                    self.reply_input_ids[ack_key] = [u.input_id for u in turn.envelope.current_utterances]
                    self.voice_timings[ack_key] = (monotonic(), {'route':'waiting_ack'})
                    await self._start_plan((ResponseItem('verbal','我再想一下。',(turn.envelope.speaker.object_id,)),),
                                           turn.envelope.speaker.object_id, turn.epoch, ack_key)
                def schedule_reconsider():
                    task = asyncio.create_task(reconsider_feedback())
                    self.background_tasks.add(task)
                    task.add_done_callback(self.background_tasks.discard)
                turn.loop.call_soon_threadsafe(schedule_reconsider)
        def review_ready(response, incoming):
            reviewed, turn.envelope, speaker = self.apply_main_review(response, incoming, turn.epoch)
            return reviewed, turn.envelope, speaker
        def experience():
            from jshi.models.call_log import voice_trace
            from jshi.subject.cancellation import generation_scope
            with voice_trace(self.session_id, [u.input_id for u in turn.envelope.current_utterances if u.input_id],
                             turn_key=turn.turn_key), generation_scope(lambda: not self.closed and turn.epoch == self.epoch and turn.turn_key not in self.retired_turns):
                call = self.process.experience
                args = (self.subject_id, turn.envelope.text)
                if turn.envelope.tool_event_ids:
                    call = self.process.experience_tool_results
                    args = (self.subject_id, turn.envelope.speaker.object_id, turn.envelope.tool_event_ids)
                result = call(*args, envelope=turn.envelope,
                    objects={u.speaker.label:u.speaker.object_id for u in (*turn.envelope.utterances, *turn.envelope.current_utterances) if u.speaker.status in {"introduced", "recognized"}},
                    resolved_speaker=self.identities.candidate(turn.envelope.speaker), on_voice_plan=plan_ready,
                    on_phase=phase_ready,
                    defer_write=True, code_restore=self.restore_codes,
                    preparation_context=preparation_context, light_finalize=prepared is not None,
                    action_allowed=lambda: not self.closed and turn.epoch == self.epoch and turn.turn_key not in self.retired_turns,
                    on_conversation_review=review_ready,
                    object_codes={oid: code for code, oid in self.code_owner.items()})
            return result, self.process.last_model_response, result.selected_tool_ids

        result, response, selected = await turn.loop.run_in_executor(self.turn_executor, experience)
        return result, response, selected

    async def _finish_turn(self, turn, result, response, selected, plan_ready):
        turn.metrics['recall_activity_id'] = result.activity.id
        played = self.question_playback.pop(turn.turn_key,None)
        ledger = getattr(self.process,'situation_questions',None)
        if played and ledger:
            await asyncio.to_thread(ledger.acknowledge,self.subject_id,result.activity.id,played[1],
                                    medium='audio',receipt_id=played[0])
        if turn.metrics.get('recall_delivery_status'):
            self.process.note_recall_delivery(result.activity.id, turn.metrics['recall_delivery_status'])
        with stage(self.record, 'main_reply_cache', activity_id=result.activity.id,
                   input_ids=[u.input_id for u in turn.envelope.current_utterances]):
            self.direct_replies.prime(self.subject_id, result, include_reply=False)
        job = self.process.take_deferred_write()
        if job is not None:
            # Queued requests are wakeups, not one immutable write per turn.
            self.failed_write_jobs.clear()
            while not self.write_queue.empty():
                self.write_queue.get_nowait()
                self.write_queue.task_done()
            self.write_queue.put_nowait(job)
        self.last_debug = {"activity_id": result.activity.id,
            'input': turn.envelope.to_dict(), 'scene': [asdict(u) for u in turn.envelope.utterances],
            'identity': [asdict(u.speaker) for u in turn.envelope.current_utterances],
            'delivery': self.delivery.snapshot(), 'jev': self.last_jev, 'response': asdict(response),
            "timing": {**(asdict(result.timing) if result.timing else {}), 'voice': turn.metrics},
            "tool": {"selected_tool_ids": selected, "tool_input": result.current_state.tool_input,
                     "tool_hot_state": result.current_state.tool_hot_state,
                     "intent": asdict(response.tool_intent) if response.tool_intent else None,
                     "handling": response.tool_handling, "consumed": response.tool_consumed}}
        self.debug_history.append(self.last_debug)
        with stage(self.record, 'main_debug_persist', activity_id=result.activity.id,
                   input_ids=[u.input_id for u in turn.envelope.current_utterances]):
            self.record('voice_turn_diagnostics', self.last_debug)
        await self.emit('debug_turn', activity_id=result.activity.id, input=turn.envelope.text[:100])
        handling = response.tool_handling
        if not handling and response.tool_consumed and not response.response_plan.unsaid_text():
            handling = tuple({"task_id": tid, "disposition": "answered", "evidence": response.text,
                              "work_complete": True} for tid in response.tool_consumed)
        if handling:
            ids = tuple(str(item.get('task_id')) for item in handling if item.get('task_id') in selected)
            self.tool_notice_deliveries[turn.turn_key] = tuple(dict.fromkeys((*self.tool_notice_deliveries.get(turn.turn_key, ()), *ids)))
            self.tool_handling[turn.turn_key] = (turn.envelope.speaker.object_id, handling, selected,
                                        response.tool_intent.need if response.tool_intent else "")
            self._confirm_tool_delivery(turn.turn_key)
        if not turn.emitted and result.action_text:
            plan_ready(response.response_plan)
        if not result.response_plan.verbal_text():
            self.tool_notice_deliveries.pop(turn.turn_key, None)
        return result.response_plan
