"""Entry judgment for speech and text in a voice session."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from time import monotonic, time
from dataclasses import asdict, dataclass, field, replace
from uuid import uuid4
from jshi.core import envelope_sources
from jshi.core.envelope import InputEnvelope, SpeakerEvidence
from jshi.core.inputpack import pack_input, packet
from jshi.voice.jev import BatchDecision, EarlyReplyReceipt, InterruptDecision, VoiceJEV
from jshi.voice.cloud_alignment import attribution_scope
from jshi.voice.timing import input_stage, stage, report_safely
from jshi.fast.material import shared_material
from jshi.fast.record import judgment_record

PREPARE_STEP_TIMEOUT_S = 4.0


@dataclass
class JudgeMaterial:
    utterances: tuple
    speaker: SpeakerEvidence
    overlap: bool
    envelope: InputEnvelope | None
    preparation_mono: float
    preparation_wall: float
    source_versions: dict = field(init=False)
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
    situation: object = None
    work_ticket: dict = field(default_factory=dict)
    early_speech: dict = field(default_factory=dict)
    recall_activity: str = ""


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


def _continuing_speech(judgment, prior, last_played=None):
    """Continue a direct exchange from the last turn or its actual delivery."""
    if (not prior or judgment.overlap or len(judgment.utterances) != 1
            or judgment.state in ('playing', 'paused', 'queued')):
        return False
    line = judgment.utterances[0]
    voice = line.speaker
    owner, at = prior
    if (line.overlap or not line.text.strip() or voice.method != 'voiceprint_match'
            or voice.status != 'recognized' or not owner or voice.object_id != owner):
        return False
    # Do not count generation, another recipient's reply or a stale player.
    if (last_played and judgment.state == 'completed'
            and last_played.get('reply_id') and last_played['reply_id'] == (judgment.snapshot or {}).get('reply_id')
            and set(last_played.get('targets', ())) == {owner}
            and at < last_played['at'] < judgment.cutoff):
        at = last_played['at']
    return 0 < judgment.cutoff - at <= 15_000


class VoiceJudgmentMixin:
    def _continues_direct_exchange(self, judgment):
        prior = getattr(self, '_recent_direct_voice', None)
        if not prior:
            return False
        owner, at, iid = prior
        last = self.played_history[-1] if self.played_history else None
        if last:
            # A greeting or an interim acknowledgment cannot renew an older question.
            key = self.reply_epochs.get(last['reply_id'])
            version = self.input_records.get(iid, {}).get('revision_version', 0)
            if key not in self._completed_answers(iid, version):
                last = None
        return _continuing_speech(judgment, (owner, at), last)

    def field_handoff(self, reading=None, inputs=()):
        writers = getattr(self.process, 'field_writers', None)
        if not writers:
            return {}
        material = writers.material(self.subject_id, self.session_id, reading, inputs)
        pending = self.process.pending_scene.snapshot(self.subject_id)
        if pending:
            material['慢思考片场尚待整理事件数'] = len(pending)
        if getattr(self, 'jev_scene_writer', None) is not None:
            with self.jev_scene_store.lock:
                pending_fast = len(self.jev_scene_store.state['events'])
            if pending_fast:
                material['快思考片场尚待整理事件数'] = pending_fast
        return material

    def _playback_work(self, snapshot):
        key = self.reply_epochs.get(snapshot.get('reply_id'))
        return self.slow_work.by_key.get(self._slow_key(key))

    def _mark_playback_progress(self, snapshot, cards):
        phase = {'queued': '已生成待播', 'playing': '已开始播放', 'paused': '播放已暂停'}.get(snapshot.get('state'))
        work = self._playback_work(snapshot) if phase else None
        if work and cards.get(work.ref, {}).get('版本') == work.version:
            cards[work.ref]['进度'] = phase
            return work.ref

    def _expression_facts(self, snapshot):
        work = self._playback_work(snapshot)
        facts = {}
        if work:
            facts['对应事项'] = work.ref
            facts['原问题'] = work.question[:100]
        if current := self.delivery.current:
            if current.reply_id == snapshot.get('reply_id'):
                targets = current.segment_targets() or (current.object_id,)
                facts['受话人'] = [self.reply_target_name(oid) for oid in targets]
        if snapshot.get('played_text'):
            facts['确认已播末尾'] = snapshot['played_text'][-120:]
        if snapshot.get('partial_text'):
            facts['已开播未确认播完'] = snapshot['partial_text'][:180]
        if snapshot.get('pending_text'):
            facts['尚未开播'] = snapshot['pending_text'][:120]
        return facts

    def _recent_interruptions(self):
        return [facts for at, _, facts in self.interruptions if monotonic() - at <= 120]

    def _interruption_context(self):
        facts = self._recent_interruptions()
        return ('【近期表达中断】' + json.dumps(facts, ensure_ascii=False, separators=(',', ':'))) if facts else ''

    def _note_interruption(self, snapshot, action, ids, *, utterances=(), visual=None):
        if not snapshot.get('reply_id') or snapshot.get('state') not in {'queued', 'playing', 'paused'}:
            return
        facts = self._expression_facts(snapshot)
        # Keep unconfirmed plans out of subsequent dialogue and model history.
        if facts.pop('已开播未确认播完', None):
            facts['中断位置'] = f"第{len(snapshot['completed']) + 1}句已开播，句内进度未知"
        if facts.pop('尚未开播', None):
            facts['有待播内容'] = True
        if visual:
            facts['当时视觉依据'] = visual['quote']
            facts['当时判断'] = visual['reason']
        elif utterances:
            facts['当时收到的输入'] = [f'{u.speaker.label or "身份待定"}：{u.text[:100]}' for u in utterances[-3:]]
        elif self.interruptions and self.interruptions[-1][1] == snapshot['reply_id']:
            # A main answer taking over from a pause completes the same event.
            _, _, previous = self.interruptions.pop()
            for key in ('当时收到的输入', '当时视觉依据', '当时判断'):
                if key in previous:
                    facts[key] = previous[key]
        facts['当时处置'] = action
        self.interruptions.append((monotonic(), snapshot['reply_id'], facts))
        self.record('voice_interruption', {'reply_id': snapshot['reply_id'], 'input_ids': list(ids),
                                          'before': snapshot, 'facts': facts})

    def _mark_reply_stopped(self, reply_id):
        try:
            self.dialogue.stop(self.session_id, reply_id=reply_id)
        except OSError as exc:
            self.record('voice_dialogue_stop_failed', {'reply_id': reply_id, 'error_type': type(exc).__name__})

    async def apply_reviewed_playback(self, reply_id, choice, *, ids=(), utterances=(), visual=None):
        if not reply_id or not self.delivery.accepts(reply_id):
            return
        before = self.delivery.snapshot()
        if choice == 'pause':
            self.redirected_pause = None
            changed = self.delivery.pause(reviewed=True)
            if changed or utterances:
                # The scheduler may have paused as soon as speech was detected.
                # Its transcript becomes known only when this review completes.
                self._note_interruption(before, '暂停让话', ids, utterances=utterances, visual=visual)
            if changed:
                self.record('voice_delivery', self.delivery.snapshot())
                await self.emit('pause', reply_id=reply_id)
        elif choice == 'continue':
            if not self.speech_active() and not self.entry_scheduler.schedule.blocks_start() and self.delivery.resume():
                self.redirected_pause = None
                self.record('voice_delivery', self.delivery.snapshot())
                await self.emit('resume', reply_id=reply_id)
        elif choice == 'stop':
            if self.tts_task and not self.tts_task.done():
                self.tts_task.cancel()
            self.pending_voice = False
            self.delivery.stop('reviewed_playback')
            self._notify_fast_playback(self.delivery.current, final=True)
            self.redirected_pause = None
            self._note_interruption(before, '停止本次播放', ids, utterances=utterances, visual=visual)
            self._mark_reply_stopped(reply_id)
            self.record('voice_delivery', self.delivery.snapshot())
            self.slow_work.finish(self.reply_epochs.get(reply_id), calculation=False)
            await self.emit('stop', reply_id=reply_id, reason_id='reviewed_playback')

    def _revision_recall(self, record, line):
        """Resolve an omitted object from the exact version being revised, never from a topic guess."""
        from jshi.situation.place_read import recall_clarification, room_recall_request
        target = record['work_target']
        work = self.slow_work.current.get(target)
        hint = record.get('main_prompt_hint') or {}
        if (not work or work.closed or len(work.source_ids) != 1
                or record['reviewed_work'].get(target) != work.version
                or line.speaker.status != 'recognized' or not line.speaker.object_id
                or not recall_clarification(line.text) or hint.get('recall_query')):
            return
        prior = next((u for u in reversed(self.scene) if u.input_id == work.source_ids[0]), None)
        if (prior and not prior.overlap and prior.speaker.status == 'recognized'
                and prior.speaker.object_id == line.speaker.object_id and room_recall_request(prior.text)):
            record['main_prompt_hint'] = {**hint, 'level': hint.get('level', 1),
                                          'recall_memory': True, 'recall_query': prior.text}

    def _new_view_followup(self, record, ids, links, updates):
        """A new visual request cannot be fulfilled by a nonvisual answer already computing."""
        if (len(ids) != 1 or ids[0] not in links or record.get('work_target')
                or tuple(record.get('process_refs', ())) != ('I1',)
                or record.get('route') != 'main' or record.get('control') != 'keep'
                or record.get('interaction') != 'direct' or record.get('utterance_complete') != 'complete'
                or record.get('pending_refs') or record.get('work_playback') or record.get('waiting_reply')
                or not {'I1', 'V1'}.issubset(record.get('decision_refs', ()))
                or not any(s.get('stage') == 'split_front' and s.get('status') == 'accepted'
                           and s.get('route') == 'main' for s in record.get('stages', ()))):
            return False
        ref = links[ids[0]]
        work = self.slow_work.current.get(ref)
        if (not work or work.closed or work.calculation_done or work.coverage
                or work.disposition != 'keep' or updates.get(ref) != 'keep'
                or record['reviewed_work'].get(ref) != work.version or ids[0] in work.source_ids):
            return False
        calls = self.voice_timings.get(work.key, (None, {}))[1].get('jev_calls', ())
        source = [c for c in calls if set(work.source_ids).intersection(c.get('input_ids', ()))]
        if not source or any(not c.get('decision_refs') or 'V1' in c['decision_refs'] for c in source):
            return False

        def anchor_time(call):
            return next((at for frame, at in call.get('visual_frames', ())
                         if frame == call.get('visual_field_anchor') and frame), None)

        new = anchor_time(record)
        return bool(new and all((old := anchor_time(c)) and new > old for c in source))

    def _stalled_followup(self, record, ids, links, updates):
        """Return the single reviewed answer that cannot deliver its linked question."""
        if (record.get('route') not in ('main', 'background') or record.get('interaction') != 'direct'
                or record.get('utterance_complete') != 'complete' or record.get('pending_refs')
                or record.get('control') not in ('keep', 'redirect') or record.get('work_target')
                or record.get('work_playback') in ('continue', 'stop') or record.get('silent_operation')
                or set(ids) != links.keys() or len(set(links.values())) != 1):
            return
        ref = next(iter(links.values()))
        work = self.slow_work.current.get(ref)
        if (not work or work.closed or work.delivered or work.coverage or not work.calculation_done
                or work.disposition not in ('keep', 'hold') or updates.get(ref) != 'keep'
                or record['reviewed_work'].get(ref) != work.version):
            return
        if record['route'] == 'background':
            # Only a completed question explicitly routed to wait for this work
            # can be stranded. Genuine background speech remains background.
            if (work.output_done
                    and set(record.get('work_links', ())) <= set(record.get('decision_refs', ()))
                    and any(s.get('normalization') == 'complete_inputs_wait_on_work'
                            for s in record.get('stages', ()))):
                return ref
            return
        # A player's pause and a work's keep are separate decisions. A keeper
        # cannot satisfy this new request while the same player must stay silent.
        reply = record.get('reviewed_reply_id')
        if (record.get('work_playback') == 'pause' and self.delivery.accepts(reply)
                and self.reply_epochs.get(reply) == work.key):
            return ref
        if work.output_done or (work.disposition == 'hold' and work.needs_coverage_review
                                and (work.key, 'plan') in self.slow_candidates):
            return ref

    async def _settle_judgment(self, current, decision, record, items, *, origin):
        """Apply semantic control before the caller handles playback and queue ownership."""
        control = record.get('control')
        if origin == 'typed' and not control and decision.action == 'stop':
            control = 'stop'
        stopped = control in {'stop', 'redirect'} and not record.get('control_applied')
        ids = [u.input_id for u in current]
        valid_judgment = bool(record.get('judged') and not record.get('stale_causes')
                              and not record.get('failure_kind') and not record.get('timed_out')
                              and not record.get('work_error'))
        if (not record.get('reviewed_work') and not valid_judgment
                and any(iid in self.waiter_rechecks for iid in ids)):
            # The old work has closed. A failed recheck still owns these inputs;
            # forwarding them through the ordinary fail-open path could answer twice.
            self.unsettled_work_inputs.update((u.input_id, u) for u in self._latest_utterances(current))
            self._capture_jev_inputs(current, items)
            return False, False
        if record.get('reviewed_work'):
            valid = valid_judgment
            # ASR can correct the same input ID while the older request is still running.
            # The corrected request owns its review guard.
            if 'source' in (record.get('stale_causes') or ()):
                # Another ASR version owns the corrected word. Its unchanged batch
                # neighbours still need a decision if their original ticket is open.
                ticket = record.get('work_ticket') or {}
                for u in current:
                    serial = ticket.get(u.input_id)
                    if serial is not None and any(w.pending.get(u.input_id) == serial
                            for w in self.slow_work.current.values() if not w.closed):
                        self.unsettled_work_inputs[u.input_id] = u
                return False, False
            if not valid and not record.get('legacy_single_gate'):
                await self.settle_slow_work(ids, {}, ticket=record.get('work_ticket'), defer_flush=True)
                self.unsettled_work_inputs.update((u.input_id, u) for u in current)
                self._capture_jev_inputs(current, items)
                self.record('slow_work_handoff_pending', {'input_ids':ids, 'reason':
                            record.get('work_error') or record.get('failure_kind') or '待重新判断'})
                return False, False
            ref_ids = {f'I{n}': iid for n, iid in enumerate(record.get('input_ids', ids), 1) if iid in ids}
            links = {ref_ids[ref]: w for ref, w in (record.get('work_links') or {}).items() if ref in ref_ids}
            coverage = record.get('work_coverage') if valid and (record.get('direct_reply') or record.get('waiting_reply')) else {}
            claim = (record.get('prompt_activity_id') or 'jev-' + ids[0]) if coverage else None
            # An ungrounded request was explicitly reclassified as background.
            # Its discarded updates must not turn into an implicit hold.
            background = (valid and control == 'keep' and record.get('route') == 'background'
                          and not record.get('work_updates') and any(
                              s.get('stage') == 'interaction_grounding' and s.get('status') == 'background'
                              for s in record.get('stages', ())))
            updates = dict(record.get('work_updates', {})) if valid else {}
            if valid and not coverage and not any(u.overlap for u in current):
                if self._new_view_followup(record, ids, links, updates):
                    # Preserve the old answer and hand off the new request once.
                    # No need to wait for playback and a subsequent waiter audit.
                    record['independent_view_followup'] = links[ids[0]]
                    links = {}
                elif ref := self._stalled_followup(record, ids, links, updates):
                    # Reuse the normal revision path and playback receipts. Merely
                    # unpausing would replay stale speech, dropping the links would
                    # lose the old question and who was waiting for it.
                    updates[ref] = 'revise'
                    record['work_target'] = ref
                    record['work_updates'] = updates.copy()
                    record['linked_revision'] = 'delivery_blocked'
                    if record.get('route') == 'background':
                        record.update(route='main', action='respond', process_refs=list(ref_ids))
            # Listening for an unfinished continuation is not a release of older
            # deferred speech. Preserve explicit revisions, links and cancellations.
            from jshi.voice.slow_work import STALE_HOLD_SECONDS
            for ref, work in self.slow_work.current.items():
                if (work.disposition != 'hold' or updates.get(ref) != 'keep'
                        or ref in links.values() or ref in (coverage or {}) or work.waiters
                        or ref == record.get('work_target') or work.coverage):
                    continue
                if record.get('route') == 'wait':
                    updates[ref] = 'hold'
                elif (work.held_since is not None and monotonic() - work.held_since >= STALE_HOLD_SECONDS
                      and record.get('work_playback') != 'continue'):
                    updates[ref] = 'end'
            applied = await self.settle_slow_work(ids, updates,
                clear_missing=background,
                reason=record.get('reason', ''), defer_flush=True, ticket=record.get('work_ticket'),
                links=links if valid else {},
                inputs={u.input_id:(u.speaker.label, u.text, u.speaker.object_id) for u in current},
                utterances={u.input_id:u for u in current},
                coverage=coverage, claim_id=claim, work_target=record.get('work_target', ''))
            if not applied and (record.get('work_target') or links or coverage or record.get('independent_view_followup')):
                self._preserve_background(current)
                return False, False
            if valid and applied:
                if (len(current) == 1 and not current[0].overlap and record.get('route') == 'main'
                        and record.get('interaction') == 'direct' and record.get('work_target')
                        and links.get(ids[0]) == record['work_target']):
                    self._revision_recall(record, current[0])
                # A stop or background decision can return before the regular
                # enqueue path releases the temporary listening block.
                if (origin == 'speech' and not self.judge_pending and not self.speech_active()
                        and not self.entry_scheduler.schedule.blocks_start()):
                    self.pending_voice = False
                record['linked_input_ids'] = links
                if claim:
                    record['expression_claim'] = claim
                playback = record.get('work_playback') or ('stop' if control == 'stop' else '')
                reviewed = record.get('reviewed_reply_id')
                if background and self.delivery.accepts(reviewed) and not self.speech_active():
                    await self.noise()
                await self.apply_reviewed_playback(reviewed, playback, ids=ids, utterances=current)
                # A new, directed answer may take the paused slot only once it
                # passes all normal delivery checks. Keep unrelated queued plans out.
                if (playback == 'pause' and self.delivery.accepts(reviewed)
                        and self.delivery.current.state == 'paused'
                        and (control == 'redirect' or record.get('interaction') == 'direct')
                        and record.get('route') in {'main', 'self_reply'}):
                    self.redirected_pause = (reviewed, frozenset(ids))
            stopped = False
        elif stopped:
            self._note_interruption(self.delivery.snapshot(), '停止本次播放', ids, utterances=current)
            if control == 'redirect' and valid_judgment and record.get('mode') == 'combined':
                await self.stop('semantic_redirect', redirect_activity=record.get('prompt_activity_id'))
            else:
                await self.stop('semantic_' + control)
        if record.get('judged') and not record.get('failure_kind'):
            for iid in ids:
                self.unsettled_work_inputs.pop(iid, None)
        if valid_judgment and record.get('route') == 'main':
            rechecks = {iid: material[0] for iid in ids if (material := self.waiter_recheck_material((iid,)))}
            if rechecks:
                record['waiter_handoff'] = rechecks
        self._finish_waiter_rechecks(current, valid=valid_judgment)
        if origin == 'speech':
            self._remember_scene_participation(current, items, record, valid=valid_judgment)
        self._capture_jev_inputs(current, items)
        # Speech belongs to the input, independently of whether it leads to a
        # reply, a wait, or a revision of another answer. Feedback uses this same ID.
        organizer = getattr(getattr(self.process, 'vision', None), 'field_organizer', None)
        dialogue_understood = valid_judgment or bool(
            record.get('judged') and not record.get('stale_causes')
            and record.get('interaction') == 'direct'
        )
        if organizer is not None and dialogue_understood:
            directed = {item.n for item in items if item.to_jiangshi == 'yes'}
            spoken = tuple(u for n, u in enumerate(current, 1)
                           if u.input_id and u.speaker.method != 'visual_scene' and (
                               origin == 'typed' or n in directed or
                               (record.get('interaction') == 'direct' and (
                                   len(current) == 1 or f'I{n}' in record.get('process_refs', ())
                                   or f'I{n}' in record.get('pending_refs', ())))))
            # A side conversation can interrupt a spoken place question. Keep
            # only its timing here, never send those words to the field.
            included = {u.input_id for u in spoken}
            for u in current:
                if u.input_id not in included and u.speaker.method != 'visual_scene' and u.text.strip():
                    end = u.recorded_end_at_ms or u.received_at_ms
                    self._place_speech_breaks.append(end / 1000 if end else time())
            if spoken:
                try:
                    await asyncio.to_thread(organizer.record_dialogue_turn, self.subject_id,
                                            self.session_id, spoken[0].input_id, time(), utterances=spoken,
                                            speech_breaks=tuple(self._place_speech_breaks))
                except Exception:
                    logging.getLogger(__name__).warning('Failed to record attributed speech', exc_info=True)
        if origin == 'typed':
            await self._publish_attribution(current, items, record)
        elif record.get('judged') and not record.get('stale_causes') and not record.get('failure_kind'):
            from jshi.vision.scene import place_answer
            from jshi.subject.situation import remember_place_statement
            from jshi.voice.dialogue import dialogue_state
            addressed = {item.n for item in items if item.to_jiangshi == 'yes'}
            for n, line in enumerate(current, 1):
                accepted = n in addressed or (record.get('interaction') == 'direct' and
                                               (f'I{n}' in record.get('process_refs', ()) or
                                                (len(current) == 1 and f'I{n}' in record.get('pending_refs', ()))))
                if not accepted or line.overlap or line.speaker.method == 'visual_scene' or not place_answer(line.text):
                    continue
                await asyncio.to_thread(remember_place_statement, self.process, self.subject_id, self.session_id,
                    line, anchor=record.get('visual_field_anchor', ''), snapshot_id=record.get('visual_snapshot_id', ''),
                    named_here=record.get('place_statement_input') == line.input_id,
                    dialogue=lambda: dialogue_state(self.process))
        if record:
            self._update_jev_continuation(current, record)
        if control == 'redirect' and record.get('route') == 'wait':
            return False, stopped
        if control == 'stop' and not record.get('silent_operation') and not record.get('accepted_early_key'):
            if origin == 'speech':
                self.jev_pending_inputs.clear()
            return False, stopped
        if control == 'keep' and record.get('route') not in {'main', 'self_reply'}:
            if origin != 'typed':
                self._preserve_background([u for u in current if u.input_id not in record.get('linked_input_ids', {})])
            return False, stopped
        if origin == 'typed' and not record.get('judged') and not record.get('fallback_to_main'):
            self._preserve_background(current)
            return False, stopped
        return True, stopped

    async def _settle_playback(self, current, items, decision, calls, *, active, deferred):
        # Settlement can promote a linked waiter when its player has already
        # stopped. The original entry decision is immutable diagnostic evidence.
        record = calls[-1] if calls else {}
        action = record.get('action', decision.action)
        if deferred and action in {'ignore', 'resume', 'stop'}:
            self.unreported_jev.extend(calls)
        if action in {'ignore', 'resume'}:
            linked = calls[-1].get('linked_input_ids', {}) if calls else {}
            self._preserve_background([u for u in current if u.input_id not in linked])
            self._capture_jev_inputs(current, items)
            if not deferred:
                self.unreported_jev.extend(calls)
            if not (calls and calls[-1].get('reviewed_work')):
                await self.noise()
            return False, False
        if record.get('reviewed_work'):
            return action != 'stop', False
        interrupt = active and (not calls or
            (record.get('judged') and not record.get('timed_out') and not record.get('identity_only')))
        stopped = action == 'stop' or interrupt
        if stopped:
            self._note_interruption(self.delivery.snapshot(), '停止本次播放',
                                    [u.input_id for u in current], utterances=current)
            await self.stop(decision.reason)
        if action == 'stop' and not deferred:
            await self.emit('notice', text='已停止播放。')
        return action != 'stop', stopped

    async def _judge(self, utterances, speaker, overlap, envelope=None, *, retry_labels=True) -> tuple[InterruptDecision, dict, tuple]:
        """Give a stale snapshot or malformed active-work decision one fresh judgment."""
        self.judging = getattr(self, 'judging', 0) + 1
        try:
            generation = getattr(self, 'input_generation', None)
            decision, record, items = await self._judge_once(utterances, speaker, overlap, envelope, retry_labels)
            causes = set(record.get('stale_causes') or ())
            own_stop = record.get('control_applied') and record.get('applied_epoch') == self.epoch
            work_input = record.get('reviewed_work') or any(u.input_id in self.waiter_rechecks for u in utterances)
            invalid_handoff = (work_input and not causes and not self.judge_pending
                               and not any(s.get('status') == 'retried' for s in record.get('stages', ()))
                               and any(u.input_id not in self.unsettled_work_inputs for u in utterances)
                               and (record.get('work_error') or record.get('failure_kind') == 'output_schema'))
            if (not self.closed and generation == getattr(self, 'input_generation', None)
                    and (invalid_handoff or causes and causes <= {'generation', 'epoch', 'playback'}
                    and ('epoch' not in causes or own_stop))):
                if invalid_handoff:
                    causes.add('work_handoff')
                self.record('voice_jev_stale_retry', {'input_ids': record.get('input_ids', []),
                    'causes': sorted(causes), 'first_activity_id': record.get('prompt_activity_id', '')})
                applied = record.get('applied_epoch') if record.get('control_applied') else None
                # A stop applied by this same entry can invalidate its own snapshot.
                # Unlike a new entry this retry does not call begin_attempt().
                prior = self.entry_scheduler.schedule.current() if own_stop and utterances else None
                decision, record, items = await self._judge_once(utterances, speaker, overlap, envelope, retry_labels)
                record['stale_retry_of'] = sorted(causes)
                if (prior and prior.cancelled and not invalid_handoff and not self.closed
                        and applied == self.epoch and generation == self.input_generation
                        and not self.judge_pending and record.get('judged')
                        and decision.action == 'respond' and record.get('route') in {'main', 'self_reply'}
                        and record.get('control') == 'keep' and not record.get('stale_causes')
                        and not record.get('failure_kind') and not record.get('timed_out')
                        and not record.get('model_error') and not record.get('work_error')):
                    self.entry_scheduler.schedule.open_after_cancel(prior)
                if applied is not None and not record.get('control_applied'):
                    record.update(control_applied=True, applied_epoch=applied)
            return decision, record, items
        finally:
            self.judging -= 1

    async def _judge_once(self, utterances, speaker, overlap, envelope=None, retry_labels=True):
        judgment = JudgeMaterial(utterances, speaker, overlap, envelope, monotonic(), time()*1000)
        judgment.source_versions = {u.input_id: self.input_records.get(u.input_id, {}).get('revision_version', 0)
                                    for u in utterances}
        self._warm_synthesis(utterances)
        schedule_scope = self.entry_scheduler.schedule.capture()
        entry_job = self.entry_scheduler.current
        if entry_job and tuple(u.input_id for u in utterances) != tuple(u.input_id for u in entry_job.rows):
            entry_job = None  # Standalone/legacy callers do not belong to a different in-flight voice job.
        await self.emit('flow_phase', lane='input', stage='prepare', input_ids=[u.input_id for u in utterances if u.input_id])
        await self._judge_playback(judgment)
        await self._judge_envelope(judgment)
        await self._judge_batch(judgment)
        if getattr(self.process,'situation',None):
            from jshi.voice.situation import read_entry, audio_owners
            def read_situation():
                owners = audio_owners(judgment.batch,self.code_owner,self.process.profiles)
                return read_entry(self.process,self.subject_id,judgment.envelope,judgment.utterances,
                                  judgment.delivery['envelope'].get('environment'),owners)
            try:
                with stage(self.record, 'jev_envelope_read_situation', input_ids=[u.input_id for u in utterances]):
                    judgment.situation = await asyncio.wait_for(
                        asyncio.to_thread(read_situation), timeout=PREPARE_STEP_TIMEOUT_S)
            except asyncio.TimeoutError:
                self.record('jev_envelope_timeout', {'step': 'read_situation', 'timeout_s': PREPARE_STEP_TIMEOUT_S,
                                                     'input_ids': [u.input_id for u in utterances]})
                judgment.situation = None
            if judgment.situation:
                judgment.delivery['_situation_material'] = judgment.situation.material(four_sections=True,
                    scene_text=judgment.delivery.get('jev_scene',''),
                    inputs={row.input_id:row.text for row in utterances},
                    labels_by_id={oid:code for code,oid in self.code_owner.items()})
        judgment.delivery['field_handoff'] = self.field_handoff(judgment.situation, utterances)
        ids = [u.input_id for u in utterances]
        rechecks = self.waiter_recheck_material(ids)
        if rechecks:
            judgment.delivery['field_handoff']['仍需重新判断的原话'] = rechecks
        judgment.delivery['slow_work'] = self.slow_work.begin_review(ids)
        ref = self._mark_playback_progress(judgment.snapshot or {}, judgment.delivery['slow_work'])
        if ref and 'expression_under_review' in judgment.delivery:
            judgment.delivery['expression_under_review']['work'] = ref
        if recent := self._recent_interruptions():
            judgment.delivery['近期表达中断'] = recent
        judgment.work_ticket = self.slow_work.ticket(ids)
        from contextlib import nullcontext
        writers = getattr(self.process, 'field_writers', None)
        reading = judgment.situation
        with (writers.writing(self.subject_id, '快思考判断新输入，可提议更新环境场',
                              (u.input_id for u in utterances), ' / '.join(u.text for u in utterances),
                              base=reading.snap['revision'] if reading else None) if writers else nullcontext()):
            try:
                attempt = await self._judge_call(judgment, entry_job, retry_labels)
            except BaseException:
                if judgment.recall_activity:
                    self.combined_recall.cancel(judgment.recall_activity)
                await self._retract_early_speech()
                raise
        if attempt is None:
            if judgment.recall_activity:
                self.combined_recall.cancel(judgment.recall_activity)
            await self._retract_early_speech()
            return await self._judge(utterances, speaker, overlap, judgment.envelope, retry_labels=False)
        try:
            decision, record, items = await self._judge_record(judgment, attempt, schedule_scope)
        except BaseException:
            if judgment.recall_activity:
                self.combined_recall.cancel(judgment.recall_activity)
            raise
        if judgment.recall_activity and (
                decision.action != 'respond' or record.get('route') != 'main' or not record.get('judged')
                or record.get('model_error') or record.get('stale_causes') or record.get('timed_out')
                or not (record.get('main_prompt_hint') or {}).get('recall_memory', True)):
            self.combined_recall.cancel(judgment.recall_activity)
        return decision, record, items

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
        active = self.active_turn
        yielded = bool(active and active.get('yielded_to_user'))
        if yielded:
            active = None
        review = (active or {}).get('visual_review')
        if review is not None and judgment.utterances and not self.slow_work.active():
            # Remember the collision even if this judgment ends before the
            # visual model returns. A real player is still reviewed below.
            review['yielded'] = True
            active = None
        if active and (not judgment.snapshot or judgment.snapshot.get("state") in {"completed", "stopped", "failed"}):
            judgment.snapshot = active
        judgment.context, spoken = self._jev_context(judgment.utterances)
        judgment.shared_revision = self._sync_scene_updates()
        judgment.material = self.jev_scene_store.material_view(
            min((u.received_at_ms for u in judgment.utterances if u.received_at_ms is not None), default=time()*1000),
            {u.input_id for u in judgment.utterances}, knowledge_cutoff_ms=time()*1000)
        # Held half-sentences may already be summarized, so retain those separately.
        held = [r for r in judgment.context if r.get('entry_status') == 'pending_continuation']
        pending_ids = set(self.jev_pending_inputs)
        judgment.context = [
            ({**r, 'entry_status': 'pending_continuation'} if r.get('input_id') in pending_ids else r)
            for r in judgment.material['events']
        ]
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
            judgment.state = 'idle'
        from jshi.subject.cognition_runtime import runtime_for
        if (not yielded and runtime_for(self.process, self.subject_id).state != "idle"
                and judgment.state in {"idle", "completed"}):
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
        if active is not None and judgment.state in {'idle', 'completed'}:
            judgment.delivery['state'] = 'thinking'
        judgment.cutoff = min((u.received_at_ms for u in judgment.utterances if u.received_at_ms is not None), default=time()*1000)
        from jshi.core.person_names import known_names
        with stage(self.record, 'jev_known_names', input_ids=[u.input_id for u in judgment.utterances]):
            judgment.delivery['named_people'] = known_names(self.code_owner, self.process.profiles)
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.voice.name_spelling import acquaintance_material
        judgment.acquaintances = acquaintance_store(self.process)
        with stage(self.record, 'jev_acquaintance', input_ids=[u.input_id for u in judgment.utterances]):
            judgment.delivery['acquaintance'] = {self.assign_code(u.speaker.object_id,u.speaker.label):
                acquaintance_material(judgment.acquaintances,self.subject_id,u.speaker.object_id) for u in judgment.utterances
                if u.speaker.method not in {'unassigned_audio','visual_scene','voice_scene'}}

        if self.utterance_material:
            judgment.delivery['utterance_context'] = self.utterance_organizer.material()
        judgment.delivery['conversation'] = self.dialogue.recent(self.subject_id, cutoff=judgment.cutoff,
            exclude={u.input_id for u in judgment.utterances}, session=self.session_id, include_ids=True)
        judgment.delivery = self.dialogue.clean(judgment.delivery, subject=self.subject_id)
        if (getattr(self.jev, 'mode', '') == 'combined' and judgment.state == 'completed'
                and self.played_history and len(judgment.utterances) == 1):
            # Private evidence, never another way to establish contact.
            last = self.played_history[-1]
            u = judgment.utterances[0]
            targets = set(last.get('targets', ())) - {self.scene_id, self.identities.unassigned.object_id}
            if (last.get('reply_id') and last['reply_id'] == (judgment.snapshot or {}).get('reply_id')
                    and last.get('text', '').rstrip().endswith(('?', '？'))
                    and (not targets or targets == {u.speaker.object_id})
                    and 0 <= judgment.cutoff - last['at'] <= 15_000):
                judgment.delivery['_answered_question'] = True
        # Historical dialogue hides unplayed plans. The control judge still
        # needs the specific expression it is deciding whether to stop.
        # Restore only a bounded live snapshot, explicitly not external proof.
        if judgment.delivery['state'] in {'thinking', 'playing', 'paused', 'queued'}:
            expression = judgment.delivery['expression_under_review'] = {
                'basis': '匠石自身当前表达，仅供判断是否继续；不证明外部接纳，不是已播事实',
                'partial': str((judgment.snapshot or {}).get('partial_text') or '')[:300],
                'pending': str((judgment.snapshot or {}).get('pending_text') or '')[:300]}
            if playing:
                if confirmed := judgment.snapshot.get('played_text'):
                    expression['confirmed'] = confirmed[-180:]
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
                        metrics = self.voice_timings.get(self.reply_epochs.get(playing.reply_id), (None, {}))[1]
                        if (len(judgment.utterances) == 1 and not self.slow_work.active()
                                and any(call.get('passive_visual') for call in metrics.get('jev_calls', ()))):
                            judgment.delivery['_late_visual_playback'] = True
            else:
                trigger = (active or {}).get('input') or ''
            if trigger:
                expression['trigger'] = trigger[:200]
        judgment.delivery['_idle_review'] = bool(judgment.state == 'thinking' and judgment.snapshot
            and judgment.snapshot.get('idle_review') and judgment.snapshot is self.active_turn)
        judgment.delivery['answer_handling'] = self._answer_handling_context()
        from jshi.voice.wait_ack import model_key
        state = judgment.delivery['state']
        # An outstanding, reviewable computation can coexist with an idle player.
        # JEV still has to settle the work and select an eligible expression.
        review_while_silent = (state == 'thinking' and self.slow_work.active()
                               and getattr(self.jev, 'mode', '') in {'split', 'combined', 'decision'})
        waiting_allowed = ((state in {'idle', 'completed'} or review_while_silent)
                           and not self.pending_plans and not judgment.overlap
                           and not self.pending_voice and not self.output_disconnected)
        judgment.delivery['waiting'] = self.wait_ack_timing.guidance(model_key(self.process),
            allowed=waiting_allowed,
            mode='text' if judgment.utterances and all(u.speaker.method == 'user_selected' for u in judgment.utterances) else 'voice'
                    )
        if judgment.delivery['short_chat']['allowed']:
            judgment.delivery['short_chat']['person_code'] = self.assign_code(judgment.speaker.object_id, judgment.speaker.label)

    async def _run_prepare_step(self, step: str, input_ids: list, fn, *args, default=None, fallback=None, **kwargs):
        try:
            with stage(self.record, f'jev_envelope_{step}', input_ids=input_ids):
                return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=PREPARE_STEP_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.record('jev_envelope_timeout', {
                'step': step, 'timeout_s': PREPARE_STEP_TIMEOUT_S, 'input_ids': input_ids})
            return fallback() if callable(fallback) else default

    async def _judge_envelope(self, judgment: JudgeMaterial):
        from jshi.core.person_names import known_names
        if judgment.envelope is None:
            judgment.envelope = envelope_sources.judging_envelope(
                self.session_id, judgment.utterances, judgment.speaker, self.batch_text(judgment.utterances))
        judgment.visual = getattr(self.process, 'vision', None)
        input_prepare_started = monotonic()
        input_ids = [u.input_id for u in judgment.utterances]
        judgment.read_labels = getattr(getattr(judgment.visual, 'store', None), 'annotation_revision', None)
        judgment.revision = (
            await self._run_prepare_step('read_labels', input_ids, judgment.read_labels, self.subject_id)
            if judgment.read_labels else None
        )

        contact = self.wakeups.pending_contact() if judgment.envelope.source == 'voice' else None
        if contact and any(item.requires_confirmation for item in contact.opportunities):
            # Keep personal reminders on their own checked delivery path.
            contact = None
        judgment.envelope = await self._run_prepare_step(
            'pack_input', input_ids, pack_input, judgment.envelope, judgment.visual, self.subject_id,
            contact_snapshots=(contact.first_snapshot, contact.snapshot) if contact else (),
            default=judgment.envelope,
        )
        judgment.candidates_by_sample = []
        if judgment.visual and getattr(getattr(judgment.visual,'config',None), 'face_enabled', False):
            samples = await self._run_prepare_step(
                'speech_face_samples', input_ids, judgment.visual.store.speech_face_samples, self.subject_id,
                judgment.envelope.visual_snapshot_id, judgment.envelope.visual_field_anchor,
                include_observation=True, include_frame=True, default=(),
            )
            for at, people, lone_face, observation, frame in samples:
                judgment.candidates_by_sample.append((at, self._visible_candidates(people), lone_face, observation, frame))
        def prepare_packet():
            from jshi.core.person_names import visual_labels
            labels = visual_labels(self.process.profiles, self.code_owner) if judgment.visual else {}
            return packet(judgment.envelope, judgment.visual, self.subject_id, label=labels.get)
        judgment.delivery['envelope'] = await self._run_prepare_step(
            'prepare_packet', input_ids, prepare_packet,
            fallback=lambda: packet(judgment.envelope, None, self.subject_id),
        )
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

    def _visible_candidates(self, people):
        candidates = []
        for owner, basis in people.items():
            profile = self.process.profiles.get(owner)
            if profile and profile.status != 'rejected':
                candidates.append({'who': self.assign_code(owner, profile.label), 'names':[profile.label, *profile.aliases],
                    'source':'visual_presence', 'applicability':basis +
                    '。支持此人在场；本句发言人还须结合声音和现场交往关系判断。'})
        return candidates

    def _attach_speech_faces(self, row, utterance, samples, overlap):
        from jshi.vision.evidence import contemporaneous_faces
        record = self.input_records.get(utterance.input_id)
        if record is not None:
            record.pop('scene_face_sample', None)
        if (row['source'] != 'voice' or overlap or utterance.overlap
                or row.get('person_scope') == 'unaligned_cloud_span'):
            return
        nearby = [sample for sample in samples if contemporaneous_faces({'captured': sample[0]}, utterance)]
        if not nearby:
            return
        midpoint = (utterance.recorded_start_at_ms + utterance.recorded_end_at_ms) / 2000
        sample = min(nearby, key=lambda sample: abs(sample[0] - midpoint))
        at, people, lone_face, observation = sample[:4]
        if len(sample) > 4 and any('人体轨迹延续' in p['applicability'] for p in people):
            row['_tracked_face_frame'] = (sample[4], at)
        timing = f'采样在本句录音中点{"前" if at < midpoint else "后"}{abs(at - midpoint):.1f}秒。'
        row['candidates'].extend({**p, 'applicability': timing + p['applicability']} for p in people)
        if lone_face and record is not None:
            record['scene_face_sample'] = (lone_face, at)
        if lone_face:
            row['voice_evidence']['frame_observation'] = timing + f'一人在镜头内，面孔{lone_face[-1]}，姓名未核实。'
            for person in row['candidates']:
                if person.get('source') != 'recent_speaker':
                    continue
                previous = self.input_records.get(person.get('_previous_input'), {}).get('scene_face_sample')
                if previous and previous[0][:3] == lone_face[:3] and 0 < at - previous[1] <= 30:
                    person['visible_continuity'] = '两句采样时均只有同一条人体轨迹入镜，画外仍可能有人说话。'
        if observation:
            return timing + '同帧独立观察：' + observation[:180]

    async def _compare_face_for_name(self, row, utterance, tracked_frame, visual):
        from jshi.recognition.name_review import name_evidence_for_utterance
        def material():
            visible = [self.code_owner.get(c['who']) for c in row['candidates'] if c.get('source') == 'visual_presence']
            return name_evidence_for_utterance(self.identities, utterance, visible)

        notes = await asyncio.to_thread(material)
        if tracked_frame and notes.get('人物档案核对'):
            try:
                people = await asyncio.to_thread(visual.recheck_speech_faces, self.subject_id, *tracked_frame)
            except Exception as exc:
                self.record('spoken_name_face_recheck_failed', {'input_id':utterance.input_id, 'error':type(exc).__name__})
                people = None
            row['candidates'] = [p for p in row['candidates'] if p.get('source') != 'visual_presence'
                                 or people is None and '人体轨迹延续' not in p['applicability']]
            if people is not None:
                row['candidates'].extend(self._visible_candidates(people))
            status = ('已重新比对本句原帧，能对应已有参考照的人列在本句画面候选中。' if people else
                      '本句原帧重新比对后没有可确认姓名的面孔。' if people is not None else '这次未能用本句原帧复核面孔。')
            row['voice_evidence']['frame_observation'] = status + '本句沿轨迹带来的姓名已撤下。'
            self.record('spoken_name_face_recheck', {'input_id':utterance.input_id, 'frame':tracked_frame[0],
                        'captured':tracked_frame[1], 'owners': list(people or ()), 'completed':people is not None})
            notes = await asyncio.to_thread(material)
        row.update(notes)

    async def _judge_batch(self, judgment: JudgeMaterial):
        judgment.batch = self._jev_batch(judgment.utterances)
        for row, u in zip(judgment.batch, judgment.utterances):
            row['source'] = ('visual_environment' if u.speaker.method == 'visual_scene' else
                             'web_text' if u.speaker.method == 'user_selected' else 'voice')
            observation = self._attach_speech_faces(row, u, judgment.candidates_by_sample, judgment.overlap)
            tracked_frame = row.pop('_tracked_face_frame', None)
            if self.input_records.get(u.input_id, {}).get('has_name_claim'):
                row['_spoken_name_claim'] = row['source'] == 'voice'
                await self._compare_face_for_name(row, u, tracked_frame, judgment.visual)
                if tracked_frame:
                    from jshi.core.person_names import known_names
                    judgment.delivery['named_people'] = known_names(self.code_owner, self.process.profiles)
            evidence = [observation] if observation else []
            environment = judgment.delivery['envelope'].get('environment') or {}
            if not evidence and environment and row['source'] == 'voice' and not (u.overlap or judgment.overlap):
                from jshi.vision.evidence import contemporaneous_faces
                if (environment.get('model') not in (None,'','local') and environment.get('description')
                        and environment.get('description_frame') == environment.get('frame')
                        and environment.get('described_at') == environment.get('captured')
                        and any(frame == environment['frame'] for frame, _ in judgment.envelope.visual_frames)
                        and environment.get('captured') and contemporaneous_faces(environment, u)):
                    evidence.append('与本句对时的独立观察：' + environment['description'][:180])
            if evidence:
                row['_has_speech_observation'] = True
            for person in row['candidates']:
                previous_id = person.pop('_previous_input', None)
                previous = next((p for p in reversed(self.scene) if previous_id and p.input_id == previous_id), None)
                if previous and previous.text.strip() and len(evidence) < 3:
                    evidence.append(f'此前已归给{previous.speaker.label}的发言：' + previous.text[:140])
                    row.setdefault('_prior_speaker_refs', {})[len(evidence)] = person['who']
            if evidence:
                row['speaker_evidence'] = evidence
            if row['source'] == 'web_text':
                row['speaker'] = {'method': 'user_selected'}
            if row['source'] == 'visual_environment':
                row.update(who='unknown', candidates=[], voice_evidence={'strength':'unavailable','basis':'视觉观察，无声音身份'})
        # Use the actual per-utterance candidates after time-aligned face evidence is attached.
        candidates = {self.code_owner[c['who']]: c['who'] for row in judgment.batch
                      for c in row.get('candidates', ()) if c.get('who') in self.code_owner}
        from jshi.voice.name_spelling import acquaintance_material
        for person, code in candidates.items():
            relation = judgment.delivery['acquaintance'].get(code)
            if relation is None:
                full = acquaintance_material(judgment.acquaintances, self.subject_id, person)
                relation = {key: full[key] for key in ('reported_name', 'confirmed_name_spelling',
                            'name_spelling_question', 'possible_reported_names') if full.get(key)}
                if relation:
                    judgment.delivery['acquaintance'][code] = relation
            if relation.get('name_spelling_question'):
                options = judgment.acquaintances.spelling_options(self.subject_id, person)
                for row in judgment.batch:
                    for candidate in row.get('candidates', ()):
                        if candidate['who'] == code:
                            candidate['names'] = [name for name in candidate.get('names', ()) if name not in options]
                            if candidate.get('portrait_names'):
                                candidate['portrait_names'] = self.process.profiles.address_line(person, exclude_spellings=options)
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
        if judgment.visual and judgment.envelope.visual_field_anchor and judgment.utterances:
            scoped = await asyncio.to_thread(judgment.visual.store._brief_scope, self.subject_id, judgment.envelope.visual_field_anchor)
            if scoped:
                from jshi.vision.evidence import contemporaneous_faces
                from jshi.vision.identity_question import VisibleIntroduction, visible_introduction
                for row, u in zip(judgment.batch, judgment.utterances):
                    answers_known_face = False
                    prior = self.face_answer_samples.get(u.input_id)
                    if prior and isinstance(prior[0], VisibleIntroduction):
                        self.face_answer_samples.pop(u.input_id)
                    if (self.face_question and self.face_question.played and row.get('source') == 'voice'
                            and not row.get('person_scope') and not (judgment.overlap or u.overlap)):
                        question = self.face_question
                        from jshi.vision.identity_question import answer_samples, name_exchange
                        samples = await asyncio.to_thread(answer_samples, judgment.visual.store, self.subject_id,
                            judgment.envelope.visual_field_anchor, u, open_question=not question.owner)
                        self.face_answer_samples[u.input_id] = (question, samples)
                        answers_known_face = bool(question.owner and samples)
                        if len(judgment.utterances) == 1:
                            exchange = await asyncio.to_thread(name_exchange, judgment.visual.store, self.subject_id,
                                                               question, u, samples)
                            if exchange:
                                row['face_name_exchange'] = exchange
                    if (len(judgment.utterances) == 1 and row.get('source') == 'voice'
                            and judgment.visual.config.face_enabled and judgment.visual.config.portrait_enabled
                            and not (judgment.overlap or u.overlap or row.get('person_scope') or row.get('face_name_exchange'))
                            and not answers_known_face
                            and (u.speaker.status == 'recognized' or row.get('candidates'))):
                        result = await asyncio.to_thread(visible_introduction, judgment.visual.store, self.subject_id,
                                                        judgment.envelope.visual_field_anchor, u)
                        if result:
                            capture, row['face_name_exchange'] = result
                            self.face_answer_samples[u.input_id] = (capture, ())
                    if len(self.face_answer_samples) > 8:
                        self.face_answer_samples.pop(next(iter(self.face_answer_samples)))
                    if row.get('source') != 'voice' or not contemporaneous_faces(scoped, u):
                        continue
                    judgment.names = [{'人物': c['names'][0], '来源': c['source']} for c in row['candidates']
                             if c.get('names') and c.get('source') in ('voiceprint','personal_classifier')]
                    self.recent_scene_voice = ((scoped['field_stream'], scoped['start_seq']), u.recorded_end_at_ms/1000,
                                               {'原话':u.text[:160], '声音候选':judgment.names[:6],
                                                '重叠声音':bool(judgment.overlap or u.overlap)}, u.input_id)

    def _early_permission(self, judgment):
        return not self._early_blocker(judgment)

    def _early_blocker(self, judgment):
        """Explain the first failed permission without logging speech or identity data."""
        short = judgment.delivery.get('short_chat') or {}
        speakers = {u.speaker.object_id for u in judgment.utterances}
        if self.closed or self.output_disconnected:
            return 'disconnected'
        if judgment.overlap or any(u.overlap for u in judgment.utterances):
            return 'overlap'
        if any(u.speaker.method == 'visual_scene' for u in judgment.utterances):
            return 'visual_scene'
        if len(speakers) != 1 or not judgment.speaker.object_id or judgment.speaker.object_id not in speakers:
            return 'speaker_scope'
        if short.get('allowed') is not True:
            return 'no_permission'
        if judgment.delivery.get('state') not in {'idle', 'completed'}:
            return 'busy'
        if judgment.delivery.get('slow_work'):
            return 'slow_work'
        if short.get('scope') == 'general':
            if short.get('person') or short.get('recent') or len(judgment.utterances) != 1:
                return 'general_scope'
        elif (short.get('scope') != 'person'
              or self.code_owner.get(short.get('person_code')) != judgment.speaker.object_id
              or not self.direct_replies.context(self.subject_id, speakers)['allowed']):
            return 'person_permission'
        return ''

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
                if (source.get('superseded_by') or source.get('revision_version', 0) != judgment.source_versions[utterance.input_id]
                        or latest is not None and not equivalent_input_revision(latest.text, utterance.text)):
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
            claim = getattr(self, '_early_claim', None)
            own_reply = (claim and claim.get('activity_id') == prompt_activity_id and set(claim['ids']) == own_inputs
                         and not reviewed_reply and judgment.delivery.get('state') in {'idle', 'completed'})
            if (own_reply and result.early_reply_candidate and not judgment.delivery.get('slow_work')
                    and result.early_reply_candidate == (claim['feed'].text if claim.get('feed') else claim['text'])
                    and self._early_delivery_valid(claim)):
                reply = self.reply_records[claim['turn_key']]
                if reply.started_at_ms is not None or reply.completed:
                    entry_result = (replace(result, control_applied=True, applied_epoch=self.epoch)
                                    if result.control == 'stop' else result)
                    return EarlyReplyReceipt(self.epoch, reply.reply_id)
            if result.control in {'stop', 'redirect'} and not judgment.delivery.get('slow_work'):
                if judgment.delivery.get('_idle_review') and (judgment.snapshot is not self.active_turn
                        or (self.delivery.snapshot() or {}).get('state') in {'playing','paused','queued'}):
                    return False
                if reviewed_reply and not self.delivery.accepts(reviewed_reply):
                    playback_changed = True
                    return False
                if own_reply:
                    # A control reviewed before this entry's own playback had no
                    # previous player to stop. Report only an actual player receipt.
                    if result.control == 'redirect':
                        entry_result = replace(result, control_applied=True, applied_epoch=self.epoch)
                        return self.epoch
                    # A rejected draft must yield immediately, without sending a
                    # session-wide stop to a player this entry has never reviewed.
                    await self._retract_early_speech()
                    entry_result = replace(result, control_applied=True, applied_epoch=self.epoch)
                    return self.epoch
                self._note_interruption(self.delivery.snapshot(), '停止本次播放',
                                        [u.input_id for u in judgment.utterances], utterances=judgment.utterances)
                if result.control == 'redirect' and judgment.recall_activity:
                    await self.stop('semantic_redirect', redirect_activity=judgment.recall_activity)
                else:
                    await self.stop('semantic_' + result.control)
                validity['epoch'] = self.epoch
                entry_result = replace(result, control_applied=True, applied_epoch=self.epoch)
                return self.epoch
            entry_result = result
            return None

        def on_entry(result):
            return asyncio.run_coroutine_threadsafe(apply_entry(result), loop).result()

        from jshi.voice.jev_decision import entry_bridge
        delivery = {**delivery, '_decision_entry': entry_bridge(self.decisions),
                    'interaction_origin': getattr(self, 'jev_interaction_origin', None)}
        from copy import copy
        from jshi.voice.speech_stream import SentenceFeed
        feed = SentenceFeed(loop, quick=True)
        gate_snapshot = copy(self.jev)
        # Only a closed combined plan can replace the original query.
        # The event loop rechecks the batch before dispatch and at handoff.
        if getattr(gate_snapshot, 'mode', '') == 'combined' and hasattr(self, 'combined_recall'):
            def receive_query(query):
                if (not validity['expired'] and not self.closed and not playback_changed
                        and (entry_job is None or entry_job.valid) and same_sources()):
                    self.combined_recall.select(self, judgment, prompt_activity_id, query)
            def notify_query(query):
                if not validity['expired'] and not loop.is_closed():
                    loop.call_soon_threadsafe(receive_query, query)
            gate_snapshot._on_recall = notify_query
        gate_snapshot._sentence_feed = feed
        gate_snapshot._cooldown_owner = self.jev
        gate_snapshot.capability_activity = prompt_activity_id
        gate_snapshot.capability_session_id = self.session_id
        if judgment.situation and isinstance(gate_snapshot, VoiceJEV):
            gate_snapshot._situation_guard = judgment.situation.question_guard({oid:code for code,oid in self.code_owner.items()})

        def run():
            from jshi.models.call_log import voice_trace
            with voice_trace(self.session_id, [u.input_id for u in judgment.utterances if u.input_id],
                             activity_id=prompt_activity_id):
                return decide()

        async def start_when_quiet(claim):
            # Recheck only while this very judgment is streaming. Never hold up
            # a finished judgment or let a delayed callback start a second plan.
            diag = judgment.early_speech

            def can_start():
                # Face lookup and label checks can yield while somebody resumes speaking.
                if (validity['expired'] or claim is not self._early_claim or claim['drop']
                        or self.closed or (entry_job and not entry_job.valid)
                        or validity['epoch'] != self.epoch or not same_sources()
                        or self.jev_scene_store.state['generation'] != validity['generation']
                        or self._shared_scene_revision() != judgment.shared_revision):
                    diag['status'] = 'stale'
                elif (self.judge_pending or self.preparation.fragments or self.pending_voice
                      or self.entry_scheduler.schedule.blocks_start() or self.speech_active()):
                    diag['status'] = 'new_input'
                elif self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}:
                    diag['status'] = 'player_busy'
                elif blocker := self._early_blocker(judgment):
                    diag['status'] = blocker
                else:
                    return True
                return False

            while claim is self._early_claim and not claim['drop'] and not validity['expired']:
                if self.closed or validity['epoch'] != self.epoch or not same_sources():
                    diag['status'] = 'stale'
                    return
                if self.judge_pending or self.preparation.fragments:
                    diag['status'] = 'new_input'
                    return
                if self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}:
                    diag['status'] = 'player_busy'
                    return
                if self.speech_active():
                    diag.update(status='speech_active', waited_for_quiet=True)
                    await asyncio.sleep(.025)
                    continue
                if diag.get('waited_for_quiet') and not await asyncio.to_thread(is_current):
                    diag['status'] = 'stale'
                    return
                if not can_start():
                    return
                diag.update(status='starting', start_ms=round((monotonic()-judgment.started)*1000))
                await self._speak_early_reply(claim['text'], judgment.speaker.object_id,
                                              validity['epoch'], judgment, prompt_activity_id, can_start)
                return

        def on_spoken(text):
            import re
            sentence = (text or '').strip()
            if validity['expired']:
                return False
            diag = judgment.early_speech
            diag.update(sentence_ms=round((monotonic()-judgment.started)*1000))
            blocker = self._early_blocker(judgment)
            if not sentence or len(sentence) > 160 or re.search(r'(?<![A-Za-z0-9_])[PS]\d+(?![A-Za-z0-9_])', sentence):
                blocker = 'invalid_sentence'
            elif not blocker and not is_current():
                blocker = 'stale'
            elif self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}:
                blocker = 'player_busy'
            elif getattr(self, '_early_claim', None):
                blocker = 'already_claimed'
            if blocker:
                diag['status'] = blocker
                return False
            diag['status'] = 'scheduled'
            claim = {'text': sentence, 'feed':feed if feed.first else None, 'ids': [u.input_id for u in judgment.utterances],
                     'activity_id': prompt_activity_id, 'turn_key': prompt_activity_id + '-early',
                     'drop': False, 'reply_id': ''}
            def start():
                if (validity['expired'] or self.closed or (entry_job and not entry_job.valid)
                        or getattr(self, '_early_claim', None)):
                    diag['status'] = 'expired_or_busy'
                    return
                self._early_claim = claim
                task = asyncio.create_task(start_when_quiet(claim))
                self.background_tasks.add(task)
                task.add_done_callback(self.background_tasks.discard)
            loop.call_soon_threadsafe(start)
            return True

        async def retract_unplayed():
            # Check the player receipt and invalidate this plan on its owning loop
            # before allowing another generation for the same inputs.
            claim = getattr(self, '_early_claim', None)
            if not claim or claim.get('activity_id') != prompt_activity_id or not is_current():
                return False
            reply = self.reply_records.get(claim['turn_key'])
            if reply and (reply.started_at_ms is not None or reply.completed or reply.state == 'stopped'):
                return False
            await self._retract_early_speech()
            return True

        def decide():
            if hasattr(self.jev, "decide_batch"):
                if isinstance(self.jev, VoiceJEV) and type(self.jev).decide_batch is VoiceJEV.decide_batch:
                    return gate_snapshot.decide_batch(self.subject_id, judgment.batch, judgment.context, delivery,
                                                 overlap=judgment.overlap, on_request=capture_request, on_entry=on_entry,
                                                 is_current=is_current, on_spoken=on_spoken,
                                                 retract_unplayed=lambda: asyncio.run_coroutine_threadsafe(
                                                     retract_unplayed(), loop).result())
                return self.jev.decide_batch(self.subject_id, judgment.batch, judgment.context, delivery, overlap=judgment.overlap)
            legacy_delivery = self._single_jev_context(delivery, judgment.context, judgment.utterances, judgment.cutoff)
            decision = self.jev.decide(self.subject_id, "\n".join(item["text"] for item in judgment.batch),
                                       asdict(judgment.speaker), legacy_delivery, overlap=judgment.overlap)
            return VoiceJEV()._from_legacy(decision, judgment.batch)

        limit = self.timeout_s * (2 if getattr(self.jev, 'mode', 'legacy') in {'split', 'serial', 'decision'} else 1)
        if len(self.jev_running) >= self.jev_workers and self.replaced_jev_calls:
            # Corrections can leave synchronous provider calls finishing in the pool.
            # Preserve the latest batch if every slot is occupied by waiting for a free slot.
            deadline = loop.time() + limit
            await asyncio.wait(self.jev_running, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
            limit = max(0, deadline - loop.time())
            self.jev_running = {f for f in self.jev_running if not f.done()}
        if len(self.jev_running) >= self.jev_workers:
            path = "rule"
            result = open_batch("上一次初判尚未结束")
        else:
            self.jev_future = loop.run_in_executor(self.jev_executor, run)
            if getattr(gate_snapshot, 'mode', '') == 'combined' and hasattr(self, 'combined_recall'):
                judgment.recall_activity = prompt_activity_id
                self.combined_recall.start(self, judgment, prompt_activity_id)
            model_call = self.jev_future
            self.jev_running.add(model_call)
            if entry_job is not None:
                entry_job.model_call = model_call
            try:
                result = await asyncio.wait_for(asyncio.shield(model_call), limit)
            except asyncio.CancelledError:
                validity['expired'] = True
                # The executor still owns the request. Consume a late provider exception.
                model_call.add_done_callback(lambda call: None if call.cancelled() else call.exception())
                raise
            except asyncio.TimeoutError:
                path, timed_out = "timeout_rule", True
                validity['expired'] = True
                if entry_result is not None:
                    result = (entry_result.handoff_without_preparation()
                              if entry_result.entry_route == 'prepare' and entry_result.process_refs else entry_result)
                    result = replace(result, direct_reply='', waiting_reply='', model_error='入口判断已收到，后续处理超时')
                    if sent_requests and sent_requests[-1].purpose == 'voice_jev_handoff':
                        stage = {'stage': 'voice_jev_handoff', 'mode': 'split', 'status': 'failed',
                                 'error_kind': 'timeout', 'error': '交接超时，按已确认的范围交主认知'}
                        result = replace(result, stage_records=(*result.stage_records, stage))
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
        if set(stale_causes) - {'entry_job'} or timed_out and stale_causes:
            result = replace(result, action='ignore', control='keep', route='background',
                             direct_reply='', waiting_reply='', items=(), judged=False,
                             routing_error=result.routing_error or 'JEV结果过期，不提交回应')
        validity['expired'] = True
        # Match the standalone text endpoint: an invalid gate must not swallow
        # explicitly submitted text. Main still judges meaning and may stay silent.
        text_fallback = bool(result.model_error and not (timed_out and entry_result is not None)
                             and not stale_causes and result.control != 'stop'
                             and not any(s.get('error_kind') == 'stale' for s in result.stage_records)
                             and judgment.utterances and all(u.speaker.method == 'user_selected' for u in judgment.utterances))
        # A successful background decision (including side conversation) is final.
        # A failed, unplayed entry may be reviewed by main, never spoken directly.
        errors = {s.get('error_kind') for s in result.stage_records if s.get('status') == 'failed'}
        voice_review = (entry_result is None and not stale_causes and not result.played_early_reply_id
                        and not judgment.early_speech and result.control in ('', 'keep')
                        and result.action != 'stop' and result.utterance_complete != 'incomplete'
                        and not result.silent_operation and 'stale' not in errors
                        and (timed_out or bool(errors & {'timeout', 'routing'}) or bool(result.routing_error))
                        and self._continues_direct_exchange(judgment))
        if voice_review:
            text_fallback = True
            path = 'active_speech_review'
        if text_fallback:
            result = replace(result, action='respond', route='main', control='keep',
                utterance_complete='uncertain', direct_reply='', waiting_reply='', main_prompt_hint=None,
                items=tuple(BatchItem(i + 1, 'maybe', reason='近期直接交谈，入口失败交主认知复核' if voice_review else '明确提交的文字，入口失败交主认知复核',
                    relevance='uncertain') for i, u in enumerate(judgment.utterances)),
                process_refs=tuple(f'I{i+1}' for i in range(len(judgment.utterances))), pending_refs=())
        return JudgeRun(result, delivery, path, prompt_activity_id, sent_requests, stale_causes, text_fallback, timed_out)

    async def _judge_record(self, judgment: JudgeMaterial, attempt: JudgeRun, schedule_scope):
        result = VoiceJEV.enforce_completeness(attempt.result)
        if result.direct_reply and not result.played_early_reply_id and not judgment.overlap and judgment.utterances:
            from jshi.voice.situation import audio_owners
            from jshi.voice.name_spelling import finish_spelling_question
            owners = audio_owners(judgment.batch, self.code_owner, self.process.profiles, result.items)
            spoken_to = [owners.get(f'I{i}') if u.speaker.method != 'user_selected' else (u.speaker.object_id,)
                         for i,u in enumerate(judgment.utterances, 1)]
            if all(spoken_to) and len(set(spoken_to)) == 1 and not any(u.overlap for u in judgment.utterances):
                options = judgment.acquaintances.spelling_options(self.subject_id, spoken_to[0][0])
                text, = finish_spelling_question([result.direct_reply], options)
                result = replace(result, direct_reply=text)
        decision = InterruptDecision(result.action, result.reason, result.claimed_name)
        await self.emit('flow_phase', lane='input', stage='judged', input_ids=[u.input_id for u in judgment.utterances if u.input_id])
        mode = result.stage_records[0]['mode'] if result.stage_records else getattr(self.jev, 'mode', 'legacy')
        record = judgment_record(result, input_ids=[u.input_id for u in judgment.utterances], mode=mode,
            ms=round((monotonic()-judgment.started)*1000), input_prepare_ms=judgment.input_prepare_ms,
            prompt_activity_id=attempt.prompt_activity_id, timed_out=attempt.timed_out)
        record.update(action=decision.action, fallback_to_main=attempt.text_fallback, path=attempt.path,
            timed_out=attempt.timed_out or bool(result.model_error and record['failure_kind'] == 'timeout'),
            reason=decision.reason[:80], needs_main_review=result.needs_main_review,
            prompt_policy_version=6, identity_only=bool(result.items) and all(item.identity_only for item in result.items),
            prompt_requested=bool(attempt.sent_requests) if type(self.jev) is VoiceJEV else None,
            control_applied=result.control_applied, applied_epoch=result.applied_epoch, routing_error=result.routing_error)
        if judgment.situation:
            record['situation_read_version'] = judgment.situation.snap['revision']
        if judgment.delivery.get('slow_work'):
            record['work_ticket'] = judgment.work_ticket
            record['reviewed_work'] = {ref: card['版本'] for ref, card in judgment.delivery['slow_work'].items()}
            if not hasattr(self.jev, 'decide_batch'):
                record['legacy_single_gate'] = True
            record['work_updates'] = dict(result.work_updates)
            record['work_target'] = result.work_target
            record['work_playback'] = result.work_playback
            record['work_links'] = dict(result.work_links)
            record['work_coverage'] = dict(result.work_coverage)
            if not result.work_updates:
                record['work_error'] = next((s['work_error'] for s in result.stage_records if s.get('work_error')), '')
            if judgment.state in {'playing', 'paused', 'queued'}:
                record['reviewed_reply_id'] = (judgment.snapshot or {}).get('reply_id', '')
        if record['failure_kind'] == 'stale' or set(attempt.stale_causes) - {'entry_job'}:
            record['stale_causes'] = attempt.stale_causes
        if (result.judged and not (attempt.stale_causes or result.model_error or result.routing_error
                                    or attempt.timed_out or judgment.overlap)):
            voices = {u.speaker.object_id for u in judgment.utterances if u.speaker.method == 'voiceprint_match'
                      and u.speaker.status == 'recognized' and not u.overlap}
            self._recent_direct_voice = ((next(iter(voices)), judgment.cutoff, judgment.utterances[0].input_id)
                if len(voices) == len(judgment.utterances) == 1 and result.interaction == 'direct'
                and result.control != 'stop' else None)
        speech_refs = {}
        from jshi.situation.field_watches import speech_actions, completed_actions, return_fragment
        words = []
        continuation_owner = ''
        if (judgment.situation and result.judged
                and not (attempt.stale_causes or attempt.timed_out or attempt.text_fallback or judgment.overlap
                         or result.model_error or result.routing_error)
                and result.interaction == 'direct' and len({u.speaker.object_id for u in judgment.utterances}) == 1):
            words = [u.text for u in judgment.utterances]
            speaker = judgment.utterances[0].speaker
            pending = getattr(self, '_watch_fragment', None)
            self._watch_fragment = None
            owner = speaker.object_id if speaker.status in ('recognized','confirmed') else ''
            fragment = return_fragment(words[-1])
            if (pending or fragment) and len(judgment.utterances) == 1 and judgment.batch:
                from jshi.voice.situation import audio_owners
                attributed = audio_owners(judgment.batch, self.code_owner, self.process.profiles, result.items)
                if 'I1' in attributed:
                    owner = next(iter(attributed['I1']), '')
            if owner and not owner.startswith(('input:', 'scene:')):
                if pending and pending[0] == owner and 0 < judgment.cutoff - pending[1] <= 8000:
                    words.insert(0, pending[2])
                    continuation_owner = owner
                if fragment:
                    self._watch_fragment = (owner, judgment.cutoff, words[-1])
        elif not attempt.stale_causes:
            self._watch_fragment = None
        updates = completed_actions(result.watch_updates, result.utterance_complete, words,
                                    continuation_owner=continuation_owner)
        if judgment.situation and (result.field_feedback or updates or result.situation_update or result.question_update):
            from jshi.voice.situation import apply_entry, audio_owners
            edits, speech_refs = speech_actions(updates, judgment.situation.snap)
            for_field = replace(result, watch_updates=tuple(edits))
            def write_situation():
                owners = audio_owners(judgment.batch,self.code_owner,self.process.profiles,result.items)
                return apply_entry(judgment.situation,for_field,attempt.prompt_activity_id,owners=owners,
                            stale=bool(attempt.stale_causes or attempt.timed_out or attempt.text_fallback))
            receipt = await asyncio.to_thread(write_situation)
            if receipt and receipt.get('place_statement_input'):
                record['place_statement_input'] = receipt['place_statement_input']
        if result.interaction == 'direct' and not result.routing_error and result.judged:
            # Store only a human-originated contact that JEV actually accepted.
            # Assistant playback, inferred scene summaries and mere topic overlap
            # cannot bootstrap a conversation. This state is connection-local.
            from jshi.voice.jev_serial import voice_interaction_origin, observed_speech
            packet = attempt.delivery.get('envelope') or {}
            origin = voice_interaction_origin({
                'lines': [{'text': u.text, 'source': 'web_text' if u.speaker.method == 'user_selected'
                           else 'visual_environment' if u.speaker.method == 'visual_scene' else 'voice'} for u in judgment.utterances],
                'state': {'names': judgment.names}, 'environment': packet.get('environment') or attempt.delivery.get('environment'),
                'visual_field': packet.get('visual_field'),
                'current_image': mode == 'combined' and any(r.get('current_image') for r in result.stage_records),
                'availability': {'image_available': bool((attempt.delivery.get('environment') or {}).get('image_available'))}},
                text_only=mode in {'split', 'serial', 'combined'}, observed=observed_speech(judgment.batch,
                    set(result.process_refs + result.pending_refs).intersection(result.decision_refs)))
            if origin and result.control != 'stop':
                self.jev_interaction_origin = {**origin, 'at_ms': judgment.cutoff}
            encounters = [
                (
                    self.subject_id,
                    'encounter:' + self.session_id + ':' + u.speaker.object_id,
                    u.speaker.object_id,
                    'encounter',
                    {'session': self.session_id, 'input_id': u.input_id,
                     'text': u.text, 'source': u.speaker.method},
                )
                for u in judgment.utterances
                if u.speaker.method not in {'unassigned_audio', 'visual_scene', 'voice_scene'}
            ]
            if encounters:
                def _record_encounters(rows=encounters, store=judgment.acquaintances):
                    for args in rows:
                        store.record(*args)
                await asyncio.to_thread(_record_encounters)

        record['reason'] = decision.reason
        ids = {u.input_id for u in judgment.utterances}
        claim = getattr(self, '_early_claim', None)
        early_handled = bool(
            claim and claim.get('activity_id') == attempt.prompt_activity_id
            and set(claim['ids']) == ids and self._early_permission(judgment)
            and not attempt.stale_causes and not attempt.timed_out and not record['failure_kind']
            and not result.model_error and not result.routing_error
            and result.judged and result.route == 'self_reply'
            and (result.control != 'stop' or result.played_early_reply_id == claim['reply_id'])
            and result.direct_reply == (claim['feed'].text if claim.get('feed') else claim['text']) and self._early_delivery_valid(claim)
        )
        early_degraded = early_handled and any(
            stage.get('overlong_explanations') or stage.get('discarded_annotations')
            for stage in result.stage_records)
        if (speech_refs and result.judged and result.route == 'self_reply' and result.direct_reply
                and not (attempt.stale_causes or attempt.timed_out or attempt.text_fallback
                         or result.model_error or result.routing_error)):
            from .voice_receipts import WatchRefs
            key = claim['turn_key'] if early_handled else attempt.prompt_activity_id
            self._watch_turns[key] = WatchRefs(speech_refs, updates, late=early_handled, conversational=True,
                                               port=judgment.situation.organizer)
        if early_handled:
            self._early_claim = None
            record.update(early_speech_degraded=early_degraded, direct_reply=result.direct_reply,
                          route='self_reply', fast_expression_handled=True, accepted_early_key=claim['turn_key'])
            record['early_general'] = judgment.delivery['short_chat'].get('scope') == 'general'
        if judgment.early_speech or result.route == 'self_reply':
            early = dict(judgment.early_speech)
            if early_handled:
                early['status'] = 'accepted'
            elif early.get('status') == 'starting':
                early['status'] = 'retracted' if claim and claim.get('reply_id') else 'not_delivered'
            elif early.get('status') == 'scheduled':
                early['status'] = 'judgment_finished'
            early.setdefault('status', 'no_streamed_reply')
            record['early_speech'] = early
        self.trace_voice_stage('jev_attempt_finished', input_ids=record['input_ids'],
            activity_id=attempt.prompt_activity_id, elapsed_ms=record['ms'],
            stale_causes=attempt.stale_causes, timed_out=record['timed_out'],
            failure_kind=record['failure_kind'], degraded=early_degraded,
            early_speech=record.get('early_speech'))
        await self.emit('jev_completeness', utterance_complete=result.utterance_complete, control=record['control'],
                        route=record.get('route') or result.route, input_ids=[u.input_id for u in judgment.utterances],
                        failed=bool((result.model_error or result.routing_error or attempt.timed_out) and not early_degraded),
                        degraded=early_degraded,
                        failure_kind=record['failure_kind'], stale_causes=record.get('stale_causes', []),
                        fallback_to_main=attempt.text_fallback,
                        main_input_ids=[u.input_id for n, u in enumerate(judgment.utterances, 1)
                                        if f'I{n}' in result.process_refs], at_ms=time()*1000)
        if not early_handled:
            record['direct_reply'] = result.direct_reply if not attempt.timed_out else ''
            # Only an accepted delivery can retain the claim. A word-perfect
            # but unstarted draft must not block this or the next answer.
            if claim and claim.get('activity_id') == attempt.prompt_activity_id:
                await self._retract_early_speech()
        # A retracted stream may already have reached the loudspeaker. Never send
        # its pending tail as a delivery fact or schedule a second acknowledgement.
        early = self.reply_records.get(attempt.prompt_activity_id + '-early')
        if (not early_handled and result.route == 'main' and early
                and (early.completed or early.started_at_ms is not None)):
            record['early_interrupted'] = True
        record['waiting_reply'] = result.waiting_reply if not attempt.timed_out and not record.get('early_interrupted') else ''
        record['front_choice'] = result.front_choice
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
        # Keep the original decision context separate from the next model request.
        snapshot = judgment.snapshot or {}
        self._remember_reply_origin(attempt.prompt_activity_id, attempt.prompt_activity_id, judgment.source_versions)
        self.record('voice_jev_diagnostics', {**record, 'model_raw': result.model_raw,
            'model_error': result.model_error, 'source_versions': judgment.source_versions,
            'early_status': (record.get('early_speech') or {}).get('status'),
            'entry_playback': {key: snapshot[key] for key in ('state', 'reply_id', 'completed')
                               if key in snapshot},
            'entry_started_at_ms': judgment.preparation_wall})
        jev_finished_at_ms = time()*1000
        for u in judgment.utterances:
            if u.input_id in self.input_records:
                self.input_records[u.input_id]['jev_finished_at'] = monotonic()
                self.stamp_pipeline(u.input_id, jev_finished_at_ms=jev_finished_at_ms)
        await self.publish_pipeline(u.input_id for u in judgment.utterances if u.input_id)
        if (attempt.timed_out or result.model_error) and not early_degraded and monotonic() - self._last_jev_notice >= 30:
            self._last_jev_notice = monotonic()
            categories = {'billing':'计费失败', 'authentication':'认证或权限失败', 'rate_limit':'限流',
                          'timeout':'超时', 'transport':'网络连接失败', 'provider_http':'服务请求失败',
                          'output_json':'JSON解析失败', 'output_schema':'输出格式不符合约定',
                          'identity':'人物校验失败', 'routing':'路由校验失败', 'stale':'材料已过期', 'cooldown':'接口冷却中'}
            if record['failure_kind'] == 'billing':
                message = ('语音模型计费不可用（HTTP 402），请检查账户余额或切换服务。'
                           '已暂停向该账户重复请求。' +
                           ('已交主认知复核。' if attempt.text_fallback else '已保留本轮输入，尚未确认回复。'))
            elif attempt.timed_out and result.judged and record['route'] == 'main' and not attempt.text_fallback:
                message = '已将入口选定的原话交主认知；后续快思考处理超时。'
            else:
                message = ('入口判断'+categories.get(record['failure_kind'], '失败')+
                           ('；已将本轮原话交主认知复核，诊断已保留。' if attempt.text_fallback
                            else '；本轮不开口，原话与诊断记录已保留。'))
            await self.emit('notice', text=message)
        elif result.routing_error and monotonic() - self._last_jev_notice >= 30:
            self._last_jev_notice = monotonic()
            await self.emit('notice', text=result.routing_error)
        schedule = self.entry_scheduler.schedule
        matter = schedule.current()
        if (not record.get('reviewed_work') and self.decisions.config['mode'] == 'active' and matter and not matter.cancelled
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
                        existing['applicability'] = '同一短句重复拼接，仅作候选；确认姓名需要独立依据。'
                    continue
                profile=names.get(item['object_id'], (None, ''))[0]
                if profile is None or profile.status=='rejected':continue
                candidates.append({'who':self.assign_code(item['object_id'],profile.label),'score':item['score'],
                    'source':'personal_classifier','verified':item.get('verified',True),
                    **({'applicability':'同一短句重复拼接，仅作候选；确认姓名需要独立依据。'}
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
                'result': '已取得本句声纹相似度，人物归属结合现场判断' if measured else '本轮未取得可用相似度；检查status原因，不能等同未运行',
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
            row = batch[-1]
            row['overlap'] = utterance.overlap
            scope = attribution_scope(check.get('transcript') or utterance)
            if scope and utterance.speaker.method not in {'manual_annotation', 'user_selected'}:
                basis = ('同一段发言有部分声音未对齐；可按现场推断，人物最多暂定' if scope == 'scene_only'
                         else '云端整段尚未完成按声音分人，不确认整段人物')
                row.update(who='unknown', candidates=[], joint_evidence={}, person_scope=scope,
                           short_voice_hint={}, voice_evidence={'strength': 'unavailable', 'basis': basis})
            if row.get('person_scope') == 'scene_only':
                # These measurements cover the clip, not reliably every word in the transcript.
                from jshi.voice.identity_comparison import compare_identity
                clip = compare_identity(self.candidate_cache.get(utterance.input_id, ()), personal)
                hint = clip.get('confirmation', {})
                if (hint and clip.get('state') == 'agreement' and clip.get('mlp_high')
                        and hint['object_id'] == clip['mlp']['object_id']):
                    profile = names.get(hint['object_id'], (None, ''))[0]
                    if profile and profile.status != 'rejected':
                        row['candidates'].append({'who': self.assign_code(profile.object_id, profile.label),
                            'source': 'partial_audio', 'names': [profile.label],
                            'applicability': '本段录音的声纹与个人声音分类共同指向此人，但转写只和部分声音对齐。核对现场后最多暂定。'})
                elif clip.get('state') == 'conflict' and not personal.get('overlap'):
                    for channel, title in (('voice', '声纹相似度'), ('mlp', '个人声音分类')):
                        top = clip[channel]
                        if channel == 'mlp' and any(r.get('stale_labels') and r['object_id'] == top['object_id']
                                                    for r in personal.get('ranking', ())):
                            continue
                        profile = names.get(top['object_id'], (None, ''))[0]
                        if profile and profile.status != 'rejected':
                            row['candidates'].append({'who': self.assign_code(profile.object_id, profile.label),
                                'source': 'partial_audio_conflict', 'names': [profile.label],
                                'applicability': f'局部录音的{title}首选{profile.label}（{top["score"]:.3f}），两项比较分歧；结合本句现场至多暂定。'})
            if row.get('person_scope') != 'unaligned_cloud_span' and not utterance.overlap and utterance.speaker.method != 'user_selected':
                start = utterance.recorded_start_at_ms
                recent = {}
                for previous in reversed(self.scene):
                    end = previous.recorded_end_at_ms
                    if (previous.input_id == utterance.input_id or previous.overlap or start is None or end is None
                            or not 0 <= start - end <= 30000 or previous.speaker.status not in {'recognized', 'introduced'}):
                        continue
                    code = self.assign_code(previous.speaker.object_id, previous.speaker.label)
                    name_only = (previous.speaker.method == 'self_introduction' or
                                 previous.speaker.status == 'introduced' and previous.speaker.method == 'unidentified')
                    if code in recent and (name_only or '_previous_input' in recent[code]):
                        continue
                    recent[code] = {'who': code, 'source': 'recent_speaker', 'names': [previous.speaker.label],
                        **({} if name_only else {'_previous_input': previous.input_id}),
                        'applicability': ('此前自报过这个称呼，本句发声者还需独立核对。' if name_only else
                            f'此前{(start-end)/1000:.1f}秒的发言已有归属；核对本句与当时的交往是否连续。')}
                row['candidates'].extend(recent.values())
                row['_introduced_speakers'] = [code for code, prior in recent.items() if '_previous_input' not in prior]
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
        pending_eligible = {
            u.input_id: u for u in self._latest_utterances(self.jev_pending_inputs.values())
            if u.received_at_ms <= cutoff
        }
        context = [
            ({**r, 'text': pending_eligible[r['input_id']].text, 'entry_status': 'pending_continuation'}
             if r.get('input_id') in pending_eligible else r)
            for r in context
        ]
        present = current_ids | {r.get('input_id') for r in context}
        for iid, u in pending_eligible.items():
            if iid not in present:
                context.append({'input_id':iid, 'text':u.text, 'at':u.received_at_ms,
                    'p':self.assign_code(u.speaker.object_id,u.speaker.label)
                        if u.speaker.method != 'unassigned_audio' else 'unknown',
                    'track':u.speaker.track_id,'basis':u.speaker.method,
                    'entry_status':'pending_continuation'})
        context.sort(key=lambda r:r.get('at') or 0)
        from jshi.voice.jev_scene import recent_episode
        heard = recent_episode(list(self.played_history), cutoff)
        return context, "\n".join(f"{(cutoff-r['at'])/1000:.1f}秒前已播：{r['text']}" for r in heard)

    def _capture_jev_inputs(self, current, items=()):
        marks = {r.n: r for r in items}
        evidence_rows = self._jev_batch(current)
        for n, u in enumerate(current, 1):
            latest = self.input_records.get(u.input_id, {}).get('transcript')
            if latest is not None:
                u = replace(u, text=latest.text)
            if self.input_records.get(u.input_id, {}).get('superseded_by'):
                continue
            self.dialogue.input(self.subject_id, u.input_id, u.text, u.speaker.label, u.received_at_ms,
                                actor_id=u.speaker.object_id, session=self.session_id, speaker_status=u.speaker.status)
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
                   "recorded_end_at_ms":u.recorded_end_at_ms,
                   "entry_status": 'completed' if n in marks and marks[n].speaker_pick else 'failed',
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
            if (n in marks and not marks[n].identity_only and marks[n].to_jiangshi == 'yes'
                    and not source_record.get('scene_unaligned')):
                source_record.setdefault('entry_interaction', 'direct')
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
