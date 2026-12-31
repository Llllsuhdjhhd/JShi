"""Dispatch a prepared voice turn, then consume its delivery and tool results."""
from __future__ import annotations

import asyncio
import json
import logging
from time import monotonic, time
from dataclasses import asdict, dataclass, field, replace
from jshi.capabilities import presentation_actions
from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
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
    def _defer_pending_revision(self, envelope, epoch, *, original=None, visual_proof=None):
        work = self.slow_work.revision_for(envelope)
        if not work or not (work.pending or work.revision_paused):
            return False
        wake = self.wake_batches.pop(envelope.input_id, None)
        handoff = self.visual_handoffs.pop(envelope.input_id, None) or visual_proof
        if original is not None:
            envelope = replace(original, jev_calls=envelope.jev_calls)
        self.waiting_revisions[envelope.input_id] = work, envelope, epoch, wake, handoff
        return True

    async def _respond(self, envelope, epoch: int) -> ResponsePlan | None:
        loop = asyncio.get_running_loop()
        original = envelope
        visual_proof = self.visual_handoffs.get(envelope.input_id)
        batch = self.wake_batches.get(envelope.input_id, ((),))[0] if envelope.source == 'initiative' else ()
        if batch and not await self._visual_batch_current(batch):
            return ResponsePlan('wait')
        direct_main = any(signal.route == 'main' for signal in batch)
        if envelope.source == 'initiative' and envelope.visual_snapshot_id and not direct_main:
            handled, plan, envelope = await self._respond_to_scene(envelope, epoch)
            if handled:
                return plan
        elif envelope.source == 'initiative':
            from .visual_arrival import prepare_scene_review
            envelope = await prepare_scene_review(envelope, getattr(self.process, 'vision', None),
                                                  self.subject_id, self.environment_scene, self.jev_scene_store)
        if (self.active_turn or {}).get('yielded_to_user'):
            return None
        if self._defer_pending_revision(envelope, epoch, original=original, visual_proof=visual_proof):
            return None
        self.visual_handoffs.pop(envelope.input_id, None)
        work = self.queued_work.pop(envelope.input_id, None)
        if work:
            if work.closed or work.disposition in ('revise', 'end'):
                return None
            turn_key = work.key
            work.phase = '慢思考进行中'
        else:
            self.turn_sequence += 1
            turn_key = (epoch, self.turn_sequence)
            work = self.slow_work.open(turn_key, envelope)
            if work is None:
                return None
        if self.active_turn is not None:
            # Make the work identifiable while preparation is still awaiting I/O.
            self.active_turn['turn_key'] = turn_key
        for ack_key, ids in self.reply_input_ids.items():
            if (set(ids) == set(work.source_ids) and ack_key not in self.slow_ack_owners
                    and self.voice_timings.get(ack_key, (None, {}))[1].get('route') == 'waiting_ack'):
                self.slow_ack_owners[ack_key] = work.key
                if receipt := self.reply_records.get(ack_key):
                    snap = receipt.snapshot()
                    work.note_playback(receipt.reply_id, snap['played_text'], snap['partial_text'],
                                       acknowledgment=True, audience=self._playback_audience(receipt))
        if work.version > 1:
            envelope = replace(envelope, delivery_context='\n'.join(filter(None, (
                envelope.delivery_context, self._revision_context(work)))))
        preparation_started = monotonic()
        try:
            prepared, preparation_route = (None, 'tool_event') if envelope.source == 'tool_event' else await self.preparation.finish(envelope)
        except BaseException:
            self.slow_work.finish(turn_key, failed=True)
            raise
        preparation_finish_ms = round((monotonic() - preparation_started) * 1000)
        if self.closed or epoch != self.epoch or (self.active_turn or {}).get('yielded_to_user'):
            self.slow_work.finish(turn_key)
            return
        from jshi.voice.transcripts import equivalent_input_revision
        if any(self.input_records.get(u.input_id, {}).get('superseded_by') or
               (self.input_records.get(u.input_id, {}).get('transcript') is not None and
                not equivalent_input_revision(u.text, self.input_records[u.input_id]['transcript'].text))
               for u in envelope.current_utterances):
            self.record('voice_answer_discarded', {'input_ids': [u.input_id for u in envelope.current_utterances],
                        'reason': 'source_changed_during_preparation'})
            self.slow_work.finish(turn_key)
            return
        preparation_context = json.dumps(prepared.model_material(include_memories=False), ensure_ascii=False) if prepared else ''
        feedback_revision = self.feedback.revision
        if envelope.tool_event_ids:
            self.tool_notice_deliveries[turn_key] = tuple(envelope.tool_event_ids)
        self.reply_input_ids[turn_key] = (list(work.source_ids) if envelope.source == 'slow_revision'
                                          else [u.input_id for u in envelope.current_utterances])
        self.answer_status[turn_key] = 'running'
        envelope = replace(envelope, screen_avatar=self.screen_avatar, delivery_context='\n'.join(filter(None,
            (envelope.delivery_context, self._answer_handling_context(), self._interruption_context()))))
        while len(self.reply_input_ids) > 32:
            old_key = next(iter(self.reply_input_ids))
            self.reply_input_ids.pop(old_key)
            self.answer_status.pop(old_key, None)
            self.slow_ack_owners.pop(old_key, None)
            self._main_speech_claims.pop(old_key, None)
        turn = VoiceTurn(envelope, epoch, turn_key, loop, feedback_revision)
        if envelope.wake_context:
            from jshi.situation.field_watches import speech_actions
            _, refs = speech_actions((), None, envelope.wake_context)
            from .voice_receipts import watch_versions
            refs.update(watch_versions(batch))
            if refs:
                from .voice_receipts import WatchRefs
                self._watch_turns[turn_key] = WatchRefs(refs)
        turn.wake_refs = self._watch_turns.get(turn_key)
        self._turn_metrics(turn, preparation_started, preparation_finish_ms)
        if batch:
            self._tag_initiative(envelope, turn.metrics, passive=not turn.wake_refs)
        plan_ready = self._make_plan_ready(turn)
        self._schedule_waiting_ack(turn, preparation_route)
        try:
            result, response, selected = await self._run_experience(turn, prepared, preparation_context, plan_ready)
            plan = await self._finish_turn(turn, result, response, selected, plan_ready)
        except BaseException:
            turn.emitted = True
            if claim := self._main_speech_claims.get(turn_key):
                claim['drop'] = True
                await self._stop_claimed_reply(claim)
            self.slow_work.finish(turn_key, failed=True)
            raise
        finally:
            if feed := getattr(turn, 'speech_feed', None):
                feed.resolve('')
                feed.guard = None
            if prior := self._prior_speech(turn_key):
                self._after_ack_previews.pop(prior.reply_id, None)
        no_output = not turn.emitted or any(c.get('silent_operation') for c in turn.envelope.jev_calls)
        self.slow_work.finish(turn_key, output=no_output)
        return plan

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
        prompts = {call['prompt_activity_id'] for call in turn.envelope.jev_calls
                   if call.get('prompt_activity_id') and turn.current_ids.intersection(call.get('input_ids', ()))}
        self._remember_reply_origin(turn.turn_key, next(iter(prompts)) if len(prompts) == 1 else None,
            {iid: self.input_records[iid].get('revision_version', 0) for iid in turn.current_ids
             if iid in self.input_records})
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
            work = self.slow_work.by_key[turn.turn_key]
            valid.add(work.owner)
            valid.update(identity[0] for _, _, *identity in work.waiters.values() if identity)
            items = tuple(ResponseItem(i.channel, i.text, tuple(t for t in (self.object_of(token) for token in i.target_ids) if t in valid))
                          for i in plan.items if i.channel == "verbal" and i.text.strip()
                          and (not i.target_ids or any(self.object_of(t) in valid for t in i.target_ids))) if plan.mode == "respond" else ()
            if feed := getattr(turn, 'speech_feed', None):
                feed.resolve('\n'.join(i.text for i in items))
            def schedule_presentation():
                task = asyncio.create_task(self._present_slow_plan(turn, actions, items))
                self.background_tasks.add(task)
                task.add_done_callback(self.background_tasks.discard)
            turn.loop.call_soon_threadsafe(schedule_presentation)
        return plan_ready

    def _slow_key(self, key):
        if key in self.slow_ack_owners:
            return self.slow_ack_owners[key]
        if isinstance(key, tuple) and len(key) == 2 and isinstance(key[1], int) and key[1] < 0:
            return (key[0], -key[1])
        return key

    def _slow_delivery_allowed(self, key):
        key = self._slow_key(key)
        return self.slow_work.permits(key) and key not in self.slow_flush_held

    def _hold_slow_delivery(self, key, kind, callback, *args):
        work = self.slow_work.by_key.get(key)
        # Waiting acknowledgments expire with the moment for which they were generated.
        if work and not work.closed and work.disposition not in ('revise', 'end'):
            self.slow_candidates[key, kind] = (callback, args)
            work.phase = '结果待交付'
            # Expose the queued verbal text on the work card so fast thinking can judge
            # whether an older held reply contradicts newer user corrections or replies.
            if args:
                work.note_candidate(args[0] if callback == self._start_plan else args[-1])
            self.answer_status[key] = 'held'

    async def _present_slow_plan(self, turn, actions, items):
        key = turn.turn_key
        if self.closed or turn.epoch != self.epoch or key in self.retired_turns:
            return
        if items:
            self._yield_ordinary_contact('answer_ready', key)
        if not self._slow_delivery_allowed(key):
            self._hold_slow_delivery(key, 'plan', self._present_slow_plan, turn, actions, items)
            return
        work = self.slow_work.by_key[key]
        if work.needs_coverage_review:
            reviewed = await self._review_remaining_plan(turn, work, actions, items)
            if reviewed is None:
                return
            actions, items = reviewed
        if not items and (claim := self._main_speech_claims.get(key)):
            claim['drop'] = True
            await self._stop_claimed_reply(claim)
        if not items and not actions:
            self.answer_status[key] = 'silent'
            self.slow_work.finish(key, calculation=False)
            return
        work.phase = '结果待交付'
        if actions:
            await self.emit('embodied', turn_key=list(key), actions=actions)
        if items:
            await self._start_main_verbal(turn, items)
        else:
            self.slow_work.finish(key, calculation=False)

    def _recipient_reference(self, oid):
        label = self.reply_target_name(oid)
        return f'{self.assign_code(oid, label)}（{label}）' if oid else '受话人未确定'

    def _playback_audience(self, delivery):
        return [(delivery.texts[i], tuple(self._recipient_reference(oid)
                        for oid in ((delivery.targets[i] if delivery.targets else ()) or (delivery.object_id,)) if oid))
                for i in sorted(delivery.completed)]

    def _revision_context(self, work):
        card = work.card(full=True, followups=self._review_followups(work, full=True))
        return ('【正在修订的同一事项】先看对方现在问什么。本人明确更正过的，按更正理解。关联发言可能只是在补充，只回答各人仍需解决的问题。'
                '后句只补全动作或速度时，保留前句的执行条件，条件未到只确认约定。'
                '逐条核对已播的原话及其实际交付对象，受话人未辨明时保留未知。'
                '若之前列出的余项已向相应的人办完，可以安静结束。已开播但未确认播完的内容保留为未知。\n'
                + json.dumps(card, ensure_ascii=False))

    def _review_followups(self, work, *, full=False):
        # ASR revisions and reviews can finish out of order. Join by source,
        # not by wording: two people may have asked exactly the same thing.
        additions = work.history.additions
        sources = dict.fromkeys((*additions, *work.waiters))
        received = {iid: self.input_records.get(iid, {}).get('received_at_ms') for iid in sources}
        if all(at is not None for at in received.values()):
            ordered = sorted(sources, key=received.get)
        else:
            ordered = sorted(sources, key=lambda iid: self.slow_work.reviewed.get(iid, 0))
        lines = []
        if not full and len(ordered) > 12:
            lines.append(f'较早{len(ordered)-12}项省略')
            ordered = ordered[-12:]
        for iid in ordered:
            if iid in work.waiters:
                label, text, *identity = work.waiters[iid]
                source = work.waiter_sources.get(iid)
                if source and source.speaker.status in {'provisional', 'unknown'}:
                    from jshi.core.scene_text import scoped_voice_label
                    recipient = scoped_voice_label(label, provisional=source.speaker.status == 'provisional')
                else:
                    recipient = self._recipient_reference(identity[0]) if identity and identity[0] else label
                role = '补充或更正' if iid in work.deferred_waiters else '关联发言'
                line = f'{role} {recipient or "身份待定"}：{text}'
            else:
                line = '补充或更正 ' + additions[iid]
            lines.append(line if full or len(line) <= 200 else line[:200] + '（后文省略）')
        return lines

    async def _review_remaining_plan(self, turn, work, actions, items):
        from jshi.voice.delivery import sentences
        segments = [ResponseItem(item.channel, s, item.target_ids) for item in items for s in sentences(item.text)]
        candidates = [s.text for s in segments] + ['动作：' + action for action in actions]
        delivered = [{'text': part['原话'], 'recipients': part['受话人']}
                     for expression in work.delivered_expressions(full=True)
                     for part in expression['已播片段']]
        review = getattr(self.jev, 'review_remaining', None)
        version = work.last_review
        work.phase = '快思考正在核对已播内容和续办候选'
        def record_request(request):
            self.process._record_step_input(request, self.jev.model, subject_id=self.subject_id,
                                            activity_id='jev-remaining-' + turn.envelope.input_id)
        decision = None
        if review:
            addresses = ['、'.join(self._recipient_reference(t) for t in (s.target_ids or (work.owner,)))
                         for s in segments]
            destination = f'委托人 {work.history.original_recipient or work.recipient}，本版受话人 {self._recipient_reference(work.owner)}'
            if addresses and len(set(addresses)) == 1:
                destination += '。候选各段均说给 ' + addresses[0]
            elif addresses:
                destination += '。候选各段依次说给 ' + ' / '.join(addresses)
            uncertain = work.card(full=True).get('已开播但未确认播完', '')
            try:
                decision = await asyncio.to_thread(review, self.subject_id, goal=work.question,
                    remaining=work.remaining, uncertain=uncertain, delivered=delivered, candidate=candidates,
                    recipient=destination, followups=self._review_followups(work), on_request=record_request)
            except Exception:
                logging.getLogger(__name__).exception('Remaining answer review failed')
        if self.closed or turn.epoch != self.epoch or work.closed or self.slow_work.current.get(work.ref) is not work:
            return None
        if version != work.last_review or not self._slow_delivery_allowed(work.key):
            self._hold_slow_delivery(work.key, 'plan', self._present_slow_plan, turn, actions, items)
            if self._slow_delivery_allowed(work.key):
                await self.flush_slow_work()
            return None
        choice = (decision or {}).get('action', 'hold')
        self.record('slow_work_remaining_review', {'work': work.ref, 'version': work.version,
                    'decision': decision, 'source_inputs': list(work.source_ids)})
        if choice == 'keep':
            work.needs_coverage_review = False
            work.after_delivery_remaining = decision.get('after_delivery_remaining', '')
            kept = set(decision['keep_segments'])
            return ([a for i, a in enumerate(actions, len(segments) + 1) if i in kept],
                    tuple(s for i, s in enumerate(segments, 1) if i in kept))
        if choice == 'covered':
            refs = [delivered[int(ref[1:])-1] for ref in decision['receipt_refs']]
            audience = set.intersection(*(set(row['recipients']) for row in refs))
            recipients = {self.code_owner[code] for label in audience
                          if (code := label.partition('（')[0]) in self.code_owner}
            work.needs_coverage_review = False
            work.reason = decision['reason']
            self._queue_remaining_work(self.slow_work.finish(work.key, calculation=False, delivered=True,
                                                             recipients=recipients, records=refs))
            self._schedule_waiter_reviews()
            return None
        work.disposition = 'hold'
        work.held_since = work.held_since or monotonic()
        work.reason = (decision or {}).get('reason') or '未取得有效的余项核对，等待新材料'
        self._hold_slow_delivery(work.key, 'plan', self._present_slow_plan, turn, actions, items)
        work.phase = '续办候选暂放，等待新材料核对'
        return None

    async def settle_slow_work(self, input_ids, updates, *, clear_missing=False, reason='', defer_flush=False,
                               ticket=None, links=None, inputs=None, coverage=None, claim_id=None, work_target=None,
                               utterances=None, visual_interrupt=None):
        """Apply a decision to the versions actually reviewed, on the conversation event loop."""
        ids = tuple(input_ids)
        evidence = ' / '.join(f'{u.speaker.label}：{u.text}' for u in self.scene if u.input_id in ids)
        applied, fresh = self.slow_work.settle(ids, updates, clear_missing=clear_missing,
            reason=reason, evidence=evidence, ticket=ticket, links=links or {}, inputs=inputs or {},
            coverage=coverage or {}, claim_id=claim_id, utterances=utterances)
        if coverage and claim_id:
            self.unbound_expressions[claim_id] = asyncio.current_task()
        for work in applied:
            if defer_flush:
                self.slow_flush_held.setdefault(work.key, set()).add(asyncio.current_task())
            if work.disposition not in ('revise', 'end'):
                continue
            for slot in tuple(self.slow_candidates):
                if slot[0] == work.key:
                    del self.slow_candidates[slot]
            remaining = [plan for plan in self.pending_plans if self._slow_key(plan[3]) != work.key]
            self.pending_plans.clear()
            self.pending_plans.extend(remaining)
            self.unplayed_face_questions.pop(work.key, None)
            current = self.delivery.current
            if current and self._slow_key(self.reply_epochs.get(current.reply_id)) == work.key and self.delivery.accepts(current.reply_id):
                before = current.snapshot()
                if self.delivery.stop('slow_work_' + work.disposition):
                    self._notify_fast_playback(current, final=True)
                self.redirected_pause = None
                if self.tts_task and not self.tts_task.done():
                    self.tts_task.cancel()
                self._note_interruption(before, '撤下原播报，重新判断' if work.disposition == 'revise' else '结束旧事项',
                                        ids, utterances=tuple((utterances or {}).values()), visual=visual_interrupt)
                self._mark_reply_stopped(current.reply_id)
                self.record('voice_delivery', current.snapshot())
                await self.emit('stop', reply_id=current.reply_id, reason_id='slow_work_' + work.disposition)
            self.answer_status[work.key] = work.disposition
            if (work.resume_after_review or fresh and work_target is not None and work.ref != work_target
                    and updates.get(work.ref) == 'revise'):
                work.resume_after_review = False
                self._queue_remaining_work(work)
        self._schedule_waiter_reviews()
        if not defer_flush:
            await self.flush_slow_work()
        return fresh

    def _resume_waiting_revisions(self):
        for iid, (previous, envelope, epoch, wake, handoff) in tuple(self.waiting_revisions.items()):
            work = self.slow_work.revision_for(envelope)
            eligible = work is previous and epoch == self.epoch and not self.closed
            if eligible and (previous.pending or previous.revision_paused
                             or getattr(self, '_trace_turn_consumer', None) == iid):
                continue
            del self.waiting_revisions[iid]
            if wake is not None:
                self.wake_batches[iid] = wake
            if eligible:
                if handoff is not None:
                    self.visual_handoffs[iid] = handoff
                self.turn_queue.put_nowait((envelope, epoch))
            elif wake is not None:
                self._finish_wakeup(iid, False)

    def _bind_expression(self, call, key):
        claim = call.get('expression_claim')
        if claim and claim in self.unbound_expressions:
            self.unbound_expressions.pop(claim)
            self.covering_expressions[key] = (claim, self.epoch)

    def _queue_remaining_work(self, work):
        if not work or work.disposition != 'revise' or self.closed:
            return
        call = {'ms': 0, 'work_target': work.ref, 'reviewed_work': {work.ref: work.version},
                'input_ids': list(work.revised_by), 'revision_review': work.revision_review}
        speaker = SpeakerEvidence('work', work.owner, work.recipient, method='work_recipient')
        if work.delivered and work.reply_waiters:
            label, _, *identity = work.waiters[work.reply_waiters[0]]
            speaker = SpeakerEvidence('work', identity[0] if identity else '', label, method='work_recipient')
        revision = InputEnvelope(self.session_id, 'slow_revision',
                                 (InputPart('text', work.remaining or work.revision_reason or work.question),),
                                 speaker, jev_calls=(call,), voice_delivery=True)
        self.turn_queue.put_nowait((revision, self.epoch))

    def _expression_receipt(self, key, *, delivered=False, played='', partial='', recipients=None):
        binding = self.covering_expressions.pop(key, None)
        if binding is None:
            return
        claim, epoch = binding
        delivery = self.reply_records.get(key)
        remaining = self.slow_work.coverage_receipt(claim, delivered=delivered, played=played,
                                                    partial=partial, recipients=recipients,
                                                    receipt_key=delivery.reply_id if delivery else None)
        if self.closed or epoch != self.epoch:
            return
        self._schedule_waiter_reviews()
        for work in remaining:
            self._queue_remaining_work(work)
        self.record('slow_work_expression_receipt', {'expression': claim, 'delivered': delivered,
                    'played': played, 'partial': partial, 'revisions': [w.ref for w in remaining]})

    async def flush_slow_work(self):
        self.slow_work.expire_stale_holds()
        self._resume_waiting_revisions()
        owner = asyncio.current_task()
        for claim, deciding in tuple(self.unbound_expressions.items()):
            if deciding is owner:
                del self.unbound_expressions[claim]
                self.slow_work.coverage_receipt(claim)
        for key in tuple(self.covering_expressions):
            delivery = self.reply_records.get(key)
            if key in self.retired_turns or delivery and delivery.state in {'stopped', 'failed'}:
                snap = delivery.snapshot() if delivery else {}
                self._expression_receipt(key, played=snap.get('played_text', ''), partial=snap.get('partial_text', ''))
        for key, owners in tuple(self.slow_flush_held.items()):
            owners.discard(owner)
            if not owners:
                del self.slow_flush_held[key]
        self._audio_review_changed.set()
        for key, args in tuple(self.waiting_expressions.items()):
            binding = self.covering_expressions.get(key)
            if not binding:
                self.waiting_expressions.pop(key, None)
            elif self.slow_work.claim_state(binding[0]) != 'waiting':
                self.waiting_expressions.pop(key, None)
                await self._start_plan(*args)
        for slot in tuple(self.slow_candidates):
            work = self.slow_work.by_key.get(slot[0])
            if work and (work.closed or work.disposition in ('revise', 'end')):
                self.slow_candidates.pop(slot, None)
                continue
            if self._slow_delivery_allowed(slot[0]) and slot in self.slow_candidates:
                callback, args = self.slow_candidates.pop(slot)
                await callback(*args)
        if self.pending_plans:
            await self._next_plan()

    async def _begin_early_main(self, turn, text):
        # The complete plan may already have arrived while this callback waited
        # on the event loop. In that case only the complete plan owns delivery.
        if getattr(turn, 'emitted', False):
            return
        prior = self._prior_speech(turn.turn_key)
        work = self.slow_work.by_key.get(turn.turn_key)
        if not work:
            return
        speaker = turn.envelope.speaker
        # A sentence preview carries no plan-level addressees. When the answer
        # grew from a scene cue or another listener's question, using that
        # generic owner as the receipt would leave the real waiters unanswered
        # and schedule the same reply all over again. Wait for explicit targets.
        uncertain_targets = (
            work.needs_coverage_review or turn.envelope.overlap
            or any(u.overlap or u.speaker.object_id != work.owner for u in turn.envelope.current_utterances)
            or speaker.method in {'unassigned_audio', 'voice_scene', 'visual_scene'}
            or not speaker.object_id or speaker.object_id != work.owner
            or any(not identity or identity[0] != work.owner for _, _, *identity in work.waiters.values()))
        # Completed acknowledgments already have stable receipts. _start_plan
        # can trim their opening now, before the rest of the plan arrives.
        can_continue = prior is None
        if prior:
            from jshi.voice.wait_ack import remaining_speech
            if (self._is_waiting_ack(self.reply_epochs.get(prior.reply_id))
                    and self.delivery.accepts(prior.reply_id) and not uncertain_targets):
                self._after_ack_previews[prior.reply_id] = (turn, text)
                return
            can_continue = (prior.state == 'completed' and self._is_waiting_ack(self.reply_epochs.get(prior.reply_id))
                            and prior.object_id == work.owner == turn.envelope.speaker.object_id
                            and remaining_speech(text, prior.snapshot()['played_text'], acknowledgment=True))
        if (self.closed or turn.epoch != self.epoch or turn.turn_key in self.retired_turns
                or uncertain_targets or not can_continue or self.entry_scheduler.schedule.blocks_start()
                or not self._slow_delivery_allowed(turn.turn_key)
                or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}):
            if getattr(turn, 'verbal_claim', None) == text:
                turn.verbal_claim = None
                turn.verbal_started = False
            return
        feed = getattr(turn, 'speech_feed', None)
        self._main_speech_claims[turn.turn_key] = {
            'turn_key': turn.turn_key, 'text': text, 'reply_id': '',
            'feed': feed if feed and feed.first == text else None}
        targets = () if speaker.method in {'unassigned_audio', 'voice_scene'} else (speaker.object_id,)
        await self._start_main_verbal(turn, (ResponseItem('verbal', text, targets),))

    def _prior_speech(self, key):
        """Only the same main turn can inherit its acknowledgment or interrupted quick reply."""
        if key not in self.slow_work.by_key:
            return None
        ids = set(self.reply_input_ids.get(key, ()))
        for ack, owner in self.slow_ack_owners.items():
            if owner == key and ids == set(self.reply_input_ids.get(ack, ())):
                return self.reply_records.get(ack)
        for call in self.voice_timings.get(key, (None, {}))[1].get('jev_calls', ()):
            if call.get('early_interrupted') and ids and ids == set(call.get('input_ids', ())):
                return self.reply_records.get(call['prompt_activity_id'] + '-early')
        return None

    async def _start_main_verbal(self, turn, items):
        spoken = '\n'.join(i.text for i in items)
        claim = self._main_speech_claims.get(turn.turn_key)
        if claim and (claim.get('drop') or (claim.get('reply_id') not in ('', 'pending')
                                           and not self._early_delivery_valid(claim))):
            # Interruptions and TTS failures settle this player. A late final
            # plan must never resurrect the interrupted text under a new ID.
            return
        if claim and claim.get('feed') and claim['feed'].text == spoken and (
                claim.get('reply_id') == 'pending' or self._early_delivery_valid(claim)):
            return
        if claim and claim['text'] == spoken and self._early_delivery_valid(claim):
            return
        if getattr(turn, 'verbal_claim', None) not in (None, spoken):
            if claim:
                self._main_speech_claims.pop(turn.turn_key, None)
                await self._stop_claimed_reply(claim)
        turn.verbal_claim = spoken
        self._yield_ordinary_contact('answer_ready', turn.turn_key)
        if not self._slow_delivery_allowed(turn.turn_key):
            self._hold_slow_delivery(turn.turn_key, 'verbal', self._start_main_verbal, turn, items)
            return
        if claim and claim.get('text') == spoken:
            if claim.get('reply_id') == 'pending':
                return
            claim['reply_id'] = 'pending'
        envelope = turn.envelope
        targets = {target for i in items for target in i.target_ids}
        if len(targets) <= 1 and not (envelope.overlap or any(u.overlap for u in envelope.current_utterances)):
            await self._prepare_spoken_face_question(spoken, turn.turn_key, turn.epoch,
                envelope.visual_snapshot_id, envelope.visual_field_anchor,
                still_current=lambda: turn.verbal_claim == spoken)
            if turn.verbal_claim != spoken:
                return
        work = self.slow_work.by_key[turn.turn_key]
        if claim and claim.get('drop'):
            return
        items = tuple(replace(item, text=self.restore_codes(item.text)) for item in items)
        await self._start_plan(items, work.owner, turn.epoch, turn.turn_key)

    def _schedule_waiting_ack(self, turn, preparation_route):
        if (getattr(turn.envelope, 'source', '') == 'initiative'
                or getattr(turn.envelope, 'cognition_mode', '') == 'initiative'):
            # Proactive turns must not emit filler waiting acknowledgments before real content is ready.
            return
        from jshi.voice.wait_ack import ack_context, interrupted_context
        notes = []
        current_ids = turn.current_ids or {turn.envelope.input_id}
        for call in turn.envelope.jev_calls:
            ids = set(call.get('input_ids', ()))
            if ids and not ids.intersection(current_ids):
                continue
            if call.get('early_interrupted'):
                receipt = self.reply_records.get(call['prompt_activity_id'] + '-early')
                if receipt:
                    notes.append(interrupted_context(receipt.snapshot()))
            elif call.get('waiting_ack_started'):
                receipt = self.reply_records.get(call.get('waiting_ack_key'))
                notes.append(ack_context(call['waiting_reply'], completed=bool(
                    receipt and len(receipt.completed) == len(receipt.texts))))
        if notes:
            turn.envelope = replace(turn.envelope, delivery_context='\n'.join(
                filter(None, (turn.envelope.delivery_context, *dict.fromkeys(notes)))))
            return
        if len(turn.envelope.jev_calls) == 1:
            call = turn.envelope.jev_calls[0]
            if call.get('waiting_ack_considered') or call.get('expression_claim'):
                # The speech handoff already used or declined this opportunity.
                return
            brief = ('我再想一下。' if preparation_route == 'restart' else call.get('waiting_reply', ''))
            if (brief and set(call.get('input_ids', ())) == turn.current_ids
                    and call.get('collection_complete') is not False
                    and not self.pending_voice and not turn.envelope.overlap
                    and not self.output_disconnected
                    and self.delivery.snapshot().get('state') not in {'playing', 'paused', 'queued'}):
                turn.envelope = replace(turn.envelope, delivery_context='\n'.join(filter(None,
                    (turn.envelope.delivery_context, ack_context(brief)))))
                ack_key = (turn.epoch, -turn.turn_key[1])
                self.slow_ack_owners[ack_key] = turn.turn_key
                self.reply_input_ids[ack_key] = [u.input_id for u in turn.envelope.current_utterances]
                self.voice_timings[ack_key] = (monotonic(), {'route':'waiting_ack'})
                async def short_feedback():
                    if (turn.emitted or self.closed or turn.epoch != self.epoch or not self._slow_delivery_allowed(turn.turn_key) or not self.input_idle.is_set() or self.preparation.fragments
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
                    if (turn.emitted or self.closed or turn.epoch != self.epoch or not self._slow_delivery_allowed(turn.turn_key) or not self.input_idle.is_set() or self.preparation.fragments
                            or not self.wait_ack_timing.claim_ack()
                            or not self.feedback.claim('reconsider_ack', turn.feedback_revision,
                                busy=self.delivery.snapshot().get('state') in {'playing','paused','queued'},
                                speaking=self.speech_active(), overlap=turn.envelope.overlap, enabled=True)):
                        return
                    ack_key = (turn.epoch, -turn.turn_key[1])
                    self.slow_ack_owners[ack_key] = turn.turn_key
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
        from jshi.voice.speech_stream import SentenceFeed, main_speech
        turn.speech_feed = SentenceFeed(turn.loop)
        from jshi.memory.early import early_search
        slot = getattr(self, 'combined_recall', None)
        search = slot.take(self, turn.envelope) if slot else None
        def experience():
            from jshi.models.call_log import voice_trace
            from jshi.subject.cancellation import generation_scope
            work = self.slow_work.by_key[turn.turn_key]
            with early_search(search), main_speech(turn.speech_feed), self.process.field_writers.for_matter(self.session_id, work.ref, work.version), voice_trace(
                    self.session_id, [u.input_id for u in turn.envelope.current_utterances if u.input_id],
                    turn_key=turn.turn_key), generation_scope(lambda: not self.closed and turn.epoch == self.epoch and turn.turn_key not in self.retired_turns):
                call = self.process.experience
                args = (self.subject_id, turn.envelope.text)
                if turn.envelope.tool_event_ids:
                    call = self.process.experience_tool_results
                    args = (self.subject_id, turn.envelope.speaker.object_id, turn.envelope.tool_event_ids)
                def early_verbal(text):
                    sentence = (text or '').strip()
                    if (not sentence or turn.speech_feed.held or getattr(turn, 'verbal_claim', None)
                            or any(c.get('silent_operation') for c in turn.envelope.jev_calls)):
                        return
                    turn.verbal_claim = sentence
                    turn.metrics['main_first_sentence_ms'] = round((monotonic() - turn.began) * 1000)
                    turn.metrics['reply_ready_at_ms'] = time() * 1000
                    def schedule():
                        task = asyncio.create_task(self._begin_early_main(turn, sentence))
                        self.background_tasks.add(task)
                        task.add_done_callback(self.background_tasks.discard)
                    turn.loop.call_soon_threadsafe(schedule)
                result = call(*args, envelope=turn.envelope,
                    objects={u.speaker.label:u.speaker.object_id for u in (*turn.envelope.utterances, *turn.envelope.current_utterances) if u.speaker.status in {"introduced", "recognized"}},
                    resolved_speaker=self.identities.candidate(turn.envelope.speaker), on_verbal=early_verbal,
                    on_voice_plan=plan_ready,
                    on_phase=phase_ready,
                    defer_write=True, code_restore=self.restore_codes,
                    preparation_context=preparation_context, light_finalize=prepared is not None,
                    action_allowed=lambda: not self.closed and turn.epoch == self.epoch
                        and turn.turn_key not in self.retired_turns and self.slow_work.permits(turn.turn_key),
                    on_conversation_review=review_ready,
                    object_codes={oid: code for code, oid in self.code_owner.items()})
            return result, self.process.last_model_response, result.selected_tool_ids

        result, response, selected = await turn.loop.run_in_executor(self.turn_executor, experience)
        if any(c.get('mode') == 'combined' for c in turn.envelope.jev_calls):
            # Starting a speculative read and actually reusing the event search
            # are different. Do not infer a hit from the formal recall latency.
            turn.metrics['combined_event_search'] = (
                'no_handoff' if search is None else
                'reused' if getattr(search, 'used', False) else 'handed_off_not_used')
            turn.metrics['combined_embedding_reused'] = bool(getattr(search, 'embedding_used', False))
        return result, response, selected

    async def _finish_turn(self, turn, result, response, selected, plan_ready):
        turn.metrics['recall_activity_id'] = result.activity.id
        if response.watch_updates and result.response_plan.verbal_text():
            from .voice_receipts import WatchRefs
            delivery = self.reply_records.get(turn.turn_key)
            refs = WatchRefs.from_main(self.process, result, response, turn.envelope,
                                       original=turn.wake_refs, late=delivery is not None)
            if refs:
                self._watch_turns[turn.turn_key] = refs
                # A short streamed answer can already have its final ACK before
                # the model reports which commitment it fulfilled.
                if delivery is not None:
                    self._settle_sayhello_delivery(delivery)
        played = self.question_playback.pop(turn.turn_key,None)
        ledger = getattr(self.process,'situation_questions',None)
        if played and ledger:
            await asyncio.to_thread(ledger.acknowledge,self.subject_id,result.activity.id,played[1],
                                    medium='audio',receipt_id=played[0])
        if turn.metrics.get('recall_delivery_status'):
            self.process.note_recall_delivery(result.activity.id, turn.metrics['recall_delivery_status'])
        with stage(self.record, 'main_reply_cache', activity_id=result.activity.id,
                   input_ids=[u.input_id for u in turn.envelope.current_utterances]):
            self.direct_replies.prime(self.subject_id, result, include_reply=False,
                                      non_person_ids=self._non_person_ids)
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
            owned = self.reply_records.get(turn.turn_key)
            self.record('voice_turn_diagnostics', {
                **self.last_debug, 'turn_reply_id': owned.reply_id if owned else None,
                'response_mode': result.response_plan.mode})
        await self.emit('debug_turn', activity_id=result.activity.id, input=turn.envelope.text[:100])
        if selected and result.response_plan.verbal_text():
            from .voice_receipts import ToolDelivery
            self.tool_handling[turn.turn_key] = ToolDelivery.for_response(turn.envelope.speaker.object_id, response, result)
            self._confirm_tool_delivery(turn.turn_key)
        if not turn.emitted and (result.action_text or self.slow_work.by_key[turn.turn_key].needs_coverage_review):
            plan_ready(response.response_plan)
        if not result.response_plan.verbal_text():
            self.tool_notice_deliveries.pop(turn.turn_key, None)
        # Only a player receipt can establish that a draft was spoken. In particular,
        # a slow_revision envelope contains internal instructions, never user speech.
        return result.response_plan
