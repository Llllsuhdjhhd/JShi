"""Visual contact material and immediate response."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from time import monotonic, time
from typing import NamedTuple
from jshi.capabilities import available_screen_actions, face_observation
from jshi.models import ResponsePlan
from jshi.voice.interruptions import current_observations, reviewed_intervention

SCENE_PREPARE_TIMEOUT_S = 5.0
_RETURN_FACE_WAIT_S = 0.45
_RETURN_FACE_POLL_S = 0.05
_CONVERSATION_SOURCES = {'microphone', 'voice', 'text', 'web_text'}


class _VisualReview(NamedTuple):
    snapshot: str
    delayed_anchor: str
    frame: str
    revision: int
    watch: tuple = ()
    public: bool = False


def _scene_cue(field, wake_context, *, initial=False):
    # A chosen question or watch may reuse a snapshot whose original initiative
    # was already handled. Drop the generic review_reason preface, if present.
    marker = ('【环境场待回应处境问题】{', '【留心事项条件已成熟】{')
    context = wake_context or ''
    question = context if context.startswith(marker) else context.partition('\n')[2]
    if question.startswith(marker):
        return question
    # The observation's free-text gesture often duplicates 'contact'. Keep
    # the measured first-encounter context even when that text is present.
    if initial:
        instant = '【即时视觉处境问题】{'
        first = context if context.startswith(instant) else question
        if first.startswith(instant):
            return first
    return field.get('initiative') or context


def _has_face_evidence(rows, target_frame):
    return any(r.get('module') == 'face' and r.get('frame') == target_frame for r in (rows or ()))


async def _await_face_result(read, ready, deadline=float('inf')):
    """Wait only for in-flight local measurements, never extend a review budget."""
    limit = min(deadline, monotonic() + _RETURN_FACE_WAIT_S)
    value = await asyncio.to_thread(read)
    while not ready(value) and (remaining := limit - monotonic()) > 0:
        await asyncio.sleep(min(remaining, _RETURN_FACE_POLL_S))
        value = await asyncio.to_thread(read)
    return value


def _ordinary_contact(batch):
    """Only opportunistic camera contact can be retired by a newer answer."""
    return bool(batch) and all(
        w.source == 'visual_contact' and not w.urgent and not w.presence_change
        and not w.return_key and not w.place_target and not w.review_anchor
        and all(o.source_kind == 'perception' for o in w.opportunities) for w in batch)


class VoiceSceneResponseMixin:
    def _answered_since_sample(self, captured):
        """The player may have answered while the observation was being reviewed."""
        if not captured or not self.played_history:
            return False
        last = self.played_history[-1]
        key = self.reply_epochs.get(last.get('reply_id'))
        return bool(key and self.reply_input_ids.get(key)
                    and self.answer_status.get(key) == 'completed'
                    and not self._is_waiting_ack(key)
                    and last['at'] >= captured * 1000)

    def _remember_scene_participation(self, current, items, record, *, valid):
        """Keep the accepted voice decision on its input, never on the latest face."""
        ids = record.get('input_ids') or [u.input_id for u in current]
        positions = {iid: n for n, iid in enumerate(ids, 1)}
        marks = {item.n: item for item in items}
        for u in current:
            source = self.input_records.get(u.input_id)
            n = positions.get(u.input_id)
            if not source or not n or source.get('superseded_by'):
                continue
            version = source.get('revision_version', 0)
            if source.get('last_judged_revision_version', version) != version:
                continue
            source.pop('scene_participation', None)
            source.pop('entry_interaction', None)
            if not valid or source.get('scene_unaligned'):
                continue
            ref = f'I{n}'
            process = ref in record.get('process_refs', ())
            waiting = ref in record.get('pending_refs', ())
            route = record.get('route')
            direction = record.get('interaction')
            # A batch may contain a question from A and side talk from B.
            # The batch's direct interaction does not extend to unselected lines.
            if len(ids) > 1 and not (process or waiting) and direction != 'none':
                direction = None
            item = marks.get(n)
            if item and not item.identity_only:
                direction = {'yes': 'direct', 'no': 'none', 'maybe': 'uncertain'}.get(item.to_jiangshi, direction)
            notes = []
            if route == 'background' or (len(ids) > 1 and not (process or waiting)):
                notes.append('留作背景')
            if route in {'main', 'self_reply'} and (process or len(ids) == 1):
                notes.append('交主认知' if route == 'main' else '交快答')
            if waiting or (len(ids) == 1 and route == 'wait'):
                notes.append('等后文')
            if direction in ('direct', 'uncertain', 'none'):
                # Speech history and visual review must refer to the same line.
                source['entry_interaction'] = direction
                notes.append({'direct': '指向匠石', 'uncertain': '指向待核', 'none': '未见指向匠石'}[direction])
            if notes:
                source['scene_participation'] = (version, u.speaker, '，'.join(notes))

    def _revise_scene_voice(self, ids, *, unaligned=False):
        for iid in ids:
            source = self.input_records[iid]
            source.pop('scene_participation', None)
            source.pop('entry_interaction', None)
            source['scene_voice_revision'] = source.get('scene_voice_revision', 0) + 1
            source['scene_unaligned'] = unaligned
        voice = self.recent_scene_voice
        if voice and len(voice) > 3 and voice[3] in ids:
            self.recent_scene_voice = None

    def _scene_voice_details(self, iid, labels, now, max_age):
        source = self.input_records.get(iid, {})
        if source.get('scene_unaligned'):
            return {'发言人': '待核', '声音归属': '修订后未对齐'}
        decision = source.get('scene_participation')
        if not decision or source.get('superseded_by'):
            return {}
        version, speaker, note = decision
        at = source.get('received_at_ms')
        if version != source.get('revision_version', 0) or not at or not 0 <= now - at/1000 <= max_age:
            return {}
        latest = self.annotations.get(iid, speaker)
        name = labels.get(latest.object_id)
        if (not name or name == latest.object_id or latest.status == 'unknown'
                or latest.method in {'unassigned_audio', 'voice_scene', 'visual_scene'}):
            details = {'发言人': '未知', '声音归属': '待核'}
        else:
            details = {'发言人': name, '声音归属': '确认' if latest.status == 'recognized' else '暂定'}
        if latest.object_id == speaker.object_id:
            details['语音当时判断'] = note
            if source.get('entry_interaction') == 'direct' and any(self._completed_answers(iid, version)):
                details['已应答'] = True
        return details

    async def _visual_review_live(self, vision, snapshot, delayed_anchor, reviewed_frame):
        if delayed_anchor:
            return await asyncio.to_thread(vision.store.delayed_review_sample,
                                           self.subject_id, snapshot, delayed_anchor)
        return await asyncio.to_thread(vision.store.contact_is_live, self.subject_id,
                                       snapshot, reviewed_frame=reviewed_frame)

    async def _review_scope(self, vision, proof, deadline=float('inf')):
        if proof.watch:
            read = partial(vision.store.greeting_scope, self.subject_id, proof.snapshot,
                           proof.frame, public=proof.public)
            return await _await_face_result(read, lambda value: value is not None, deadline)
        if await self._visual_review_live(vision, proof.snapshot, proof.delayed_anchor, proof.frame):
            return 'scene'
        return ''

    def _review_watch_open(self, ref):
        from jshi.situation.field_watches import OPEN, list_active
        organizer = getattr(self.process.vision, 'field_organizer', None)
        if not organizer:
            return False
        with organizer.store._transaction() as db:
            return any((w['id'], w['revision']) == ref and w['status'] == OPEN
                       for w in list_active(db, self.subject_id, self.session_id))

    def _public_greeting(self, plan):
        from jshi.sayhello.newcomer import public_greeting
        return bool(plan and plan.mode == 'respond' and len(plan.items) == 1
                    and not plan.items[0].target_ids and plan.items[0].channel == 'verbal'
                    and public_greeting(plan.items[0].text, self.process._subject_display_name(self.subject_id)))

    def _stage_face_question(self, question):
        if question is None:
            return
        self.unplayed_face_questions[question.turn] = question
        while len(self.unplayed_face_questions) > 32:
            self.unplayed_face_questions.pop(next(iter(self.unplayed_face_questions)))
        if not self.face_question or not self.face_question.played:
            self.face_question = question

    async def _prepare_spoken_face_question(self, spoken, turn, epoch, snapshot, anchor, *, still_current=None):
        vision = getattr(self.process, 'vision', None)
        if not snapshot or not spoken.strip() or not getattr(getattr(vision, 'config', None), 'portrait_enabled', False):
            return
        try:
            if not await asyncio.to_thread(vision.store.contact_is_live, self.subject_id, snapshot,
                                           reviewed_frame=anchor or None):
                return
            observation = await asyncio.to_thread(vision.store.snapshot, snapshot, self.subject_id)
            if observation:
                question = await self._ground_face_utterance(vision, observation['frame'],
                    anchor or observation['frame'], spoken, turn)
                if (epoch == self.epoch and not self.closed and turn not in self.retired_turns
                        and (still_current is None or still_current())):
                    self._stage_face_question(question)
        except (KeyError, ValueError, OSError, sqlite3.Error):
            logging.getLogger(__name__).exception('Could not verify the visible face for this spoken turn')

    async def _ground_face_utterance(self, vision, original_frame, anchor, spoken, turn, *, voice_names=()):
        from jshi.vision.identity_question import FaceQuestion, single_face
        prior = self.last_face_name_question
        renewal = prior and prior.renewed_by(spoken)
        if not spoken.strip():
            return
        sample = await asyncio.to_thread(single_face, vision.store, self.subject_id, anchor)
        original = (sample if anchor == original_frame else
                    await asyncio.to_thread(single_face, vision.store, self.subject_id, original_frame))
        if sample and original and sample[:2] == original[:2]:
            if renewal and (prior is not self.last_face_name_question or sample[:2] != (prior.scene, prior.face)):
                return
            owner = name = ''
            if len(voice_names) == 1:
                target, = voice_names
                matches = await asyncio.to_thread(self.process.profiles.find_by_names, target)
                eligible = [p for p in matches if p.status != 'rejected' and p.source != 'voice_scene']
                if len(eligible) == 1:
                    owner, name = eligible[0].object_id, target
            prior_check = ''
            pending = self.face_question
            if (pending and pending.clarification_pending and pending.played and time() <= pending.created + 120
                    and sample[:2] == (pending.scene, pending.face) and not (owner and pending.owner and owner != pending.owner)):
                prior_check = pending.prior_check or pending.spoken
                if not owner:
                    owner, name = pending.owner, pending.name
            return FaceQuestion(anchor, sample[1], sample[0], owner, name, turn, time(), spoken=spoken,
                                earlier_spoken=prior.name_request() if renewal else '', prior_check=prior_check)

    async def _scene_material(self, envelope, vision, observation, *, voice_versions=None):
        from jshi.core.person_names import visual_labels
        from jshi.vision.jev_field import jev_field
        labels = await asyncio.to_thread(visual_labels, self.process.profiles, self.code_owner)
        completed, newest = await asyncio.to_thread(vision.store.input_observation, self.subject_id)
        # Include newer pending samples only while the triggering observation is
        # still the latest completed scene of this capture.
        anchor = newest if completed and completed['id'] == observation['id'] else observation['frame']
        visual_field, image_parts = await asyncio.to_thread(
            jev_field, vision, self.subject_id, anchor, label=labels.get, include_familiarity=False)
        field = observation.get('field') or {}
        cue = _scene_cue(field, envelope.wake_context, initial=observation.get('reason') == 'initial')
        material = {
            '视觉观察与新采样': visual_field,
            '可用屏幕动作': list(available_screen_actions(self.process, self.screen_avatar)),
        }
        if field.get('contact') and field['contact'] != '无明确招呼':
            material['观察到的互动'] = field['contact']
        if field.get('next_check'):
            material['待视觉核对'] = field['next_check']
        repeats_check = field.get('next_check') and cue.removeprefix('待观察核对：') == field['next_check']
        if cue and cue != material.get('观察到的互动') and not repeats_check:
            material['关注线索'] = cue
        # Earlier pictures remain part of the scene. Only the reviewed sample
        # supplies the current face identities and their names.
        from jshi.vision.evidence import frame_faces
        from jshi.vision.jev_field import BRIEF_HEADINGS, current_sample_material, has_current_observation
        frame = anchor if has_current_observation(visual_field) else observation['frame']
        sample = observation
        face_enabled = getattr(vision.config, 'face_enabled', False)
        scope = await asyncio.to_thread(vision.store._brief_scope, self.subject_id, frame)
        if frame != observation['frame']:
            analysis = await asyncio.to_thread(vision.store.evidence, frame, self.subject_id) if face_enabled and scope else ()
            sample = {'id': frame, 'frame': frame, 'captured': (scope or {}).get('captured'), 'analysis': analysis}
        if (face_enabled and field.get('presence_change') == 'detected'
                and getattr(vision, 'people', None) is not None
                and callable(getattr(vision.store, 'evidence', None))
                and not _has_face_evidence(sample.get('analysis'), frame)):
            analysis = await _await_face_result(partial(vision.store.evidence, frame, self.subject_id),
                                                lambda rows: _has_face_evidence(rows, frame))
            if _has_face_evidence(analysis, frame) or (analysis and analysis != sample.get('analysis')):
                sample = {**sample, 'analysis': analysis}
        sampled_at = sample.get('captured')
        face = face_observation(sample, include_history=True)
        if face:
            material['本帧识脸'] = face
        self._sync_scene_updates()
        scene_view = self.jev_scene_store.material_view((sampled_at or observation['captured'])*1000)
        scene, events = scene_view['scene'], scene_view['events']
        if scene:
            material['交往片场'] = scene[-1200:]
            written = scene_view['scene_written_at']
            if written is not None:
                material['片场编排距今秒数'] = round(max(0, time()-written/1000), 1)
        now = time()
        dialogue = self.dialogue.recent(self.subject_id, session=self.session_id, session_only=True, include_ids=True)

        def voice_details(iid):
            if iid and voice_versions is not None:
                voice_versions[iid] = self.input_records.get(iid, {}).get('scene_voice_revision', 0)
            return self._scene_voice_details(iid, labels, now, vision.config.recent_scene_seconds)

        # Include the decision beside the exact words even outside the 2s face pairing window.
        # Keep the original basis in dialogue for the delivery/recency checks below.
        lines = []
        for row in dialogue:
            iid = row.get('input_id')
            source = self.input_records.get(iid, {})
            if source.get('superseded_by'):
                continue
            if source.get('transcript'):
                row = {**row, 'text': source['transcript'].text}
            details = voice_details(iid) if iid else {}
            if details:
                basis = row['basis'] + '，声音归属' + details['声音归属']
                if '语音当时判断' in details:
                    basis += '，语音当时判断为' + details['语音当时判断']
                if details.get('已应答'):
                    basis += '，对应答复已播完'
                row = {**row, 'who': details['发言人'], 'basis': basis}
            lines.append(row)
        material['近期交谈和交付'] = self.dialogue.format_note(lines)[-1800:]
        material['近期片场事件'] = []
        for row in events[-5:]:
            iid = row.get('input_id')
            source = self.input_records.get(iid, {})
            if not row.get('text') or source.get('superseded_by'):
                continue
            details = voice_details(iid) if iid else {}
            transcript = source.get('transcript')
            material['近期片场事件'].append({
                '人物': details.pop('发言人', None) or row.get('who') or row.get('p') or '未知',
                '内容': (transcript.text if transcript else str(row['text']))[:180],
                '依据': row.get('basis') or '片场记录', **details,
                **({'距今秒数':round(max(0,now-row['at']/1000),1)} if row.get('at') else {})})
        place = observation.get('environment_experience') or {}
        if place.get('place'):
            status = {'reported': '这次有人明确说明', 'consistent': '本次观察与已知地点相符',
                      'candidate': '旧地点与当前一些线索相似，本次位置仍待确认'}
            material['地点经验'] = {'地点': place['place'], '适用状态': status.get(place['status'], '当下位置待核对')}
            if place.get('basis'):
                material['地点经验']['判断依据'] = place['basis']
            if place['status'] == 'candidate':
                previous_feature = next((row.get('feature') for row in place.get('references', ())
                                         if row.get('place') == place['place'] and row.get('feature')), '')
                if previous_feature:
                    material['地点经验']['以前在该地点记下的特征'] = previous_feature
        elif place.get('status') in ('unknown', 'previously_reported'):
            from jshi.vision.scene import WITNESSED_LAYOUT_NOTE
            status = WITNESSED_LAYOUT_NOTE if observation.get('witnessed_place') else '本帧尚无足够依据辨认地点'
            material['地点经验'] = {'适用状态': status}
            if place.get('familiarity'):
                material['地点经验']['空间熟悉感'] = place['familiarity']

        if frame != observation['frame']:
            move_keys = ('观察到的互动', '待视觉核对', '地点经验')
            if not str(material.get('关注线索') or '').startswith('【留心事项条件已成熟】'):
                move_keys = (*move_keys, '关注线索')
            earlier = {key:material.pop(key) for key in move_keys
                       if key in material}
            if earlier:
                if sampled_at:
                    earlier['距本次采样秒数'] = round(sampled_at-observation['captured'],1)
                material['发起审视时的较早观察'] = earlier
        if face_enabled:
            from jshi.vision.evidence import visible_people
            material['在场人物证据'] = [{'人物': profile.label, '依据': basis}
                for owner, basis in visible_people(sample).items()
                if (profile := self.process.profiles.get(owner)) and profile.status != 'rejected']
        pending = self.pending_visual_question
        scene_key = (scope['field_stream'], scope['start_seq']) if scope and sampled_at else None
        previous = self.previous_visual_review
        last_turn_at = max((r['at']/1000 for r in dialogue if r['basis'] in ('收到的原话','已播')), default=0)
        if previous and last_turn_at > previous.get('read_at', previous['captured']):
            previous = None
        if pending and last_turn_at > pending.get('read_at', pending['captured']):
            if self.pending_visual_question is pending:
                self.pending_visual_question = None
            pending = None
        if previous and scene_key and previous['scope'] == scene_key:
            elapsed = sampled_at - previous['captured']
            if 0 < elapsed <= vision.config.recent_scene_seconds:
                material['上次对同一现场的理解'] = {'距本次采样秒数':round(elapsed, 1),
                    '匠石当时的判断':previous['understanding']}
        voice = self.recent_scene_voice
        if scene_key and voice and voice[0] == scene_key and abs(sampled_at - voice[1]) <= 2:
            voice_input_id = voice[3] if len(voice) > 3 else None
            claim = getattr(self, '_early_claim', None)
            already_answered = self.input_records.get(voice_input_id, {}).get('answered') is True
            processing = bool(voice_input_id and (
                (claim and not claim.get('drop') and voice_input_id in claim.get('ids', ())
                 and (not claim.get('reply_id') or self._early_delivery_valid(claim)))
                or any(voice_input_id in ids and key not in self.retired_turns
                       and not self._is_waiting_ack(key)
                       and self.answer_status.get(key) in {'running', 'ready', 'playing'}
                       and (key not in self.reply_records or self.delivery.accepts(self.reply_records[key].reply_id))
                       for key, ids in self.reply_input_ids.items())))
            relation = ('该句已由语音通道应答，仅作现场背景，不要重复回答' if already_answered
                        else '语音通道正在处理该句，暂不抢答' if processing
                        else '按采样与录音的时间配对，发声面孔和受话对象尚待判断')
            transcript = self.input_records.get(voice_input_id, {}).get('transcript')
            material['同场邻近发言'] = {**voice[2], **voice_details(voice_input_id),
                                      **({'原话': transcript.text[:160]} if transcript else {}),
                                      '录音结束相对观察秒数':round(voice[1]-sampled_at,1),
                                      '与画面的关联': relation,
                                      **({'已应答': True} if already_answered else {})}
        # Match only the known names implicated by this observation or nearby speech.
        candidate_names = {person['人物'] for person in material.get('在场人物证据', ())}
        candidate_names.update(person['人物'] for person in material.get('同场邻近发言', {}).get('声音候选', ()))
        if candidate_names:
            from jshi.recognition.acquaintance import acquaintance_store
            from jshi.voice.name_spelling import acquaintance_material

            def candidate_records():
                records = acquaintance_store(self.process)
                return {name: acquaintance_material(records, self.subject_id, owner)
                        for owner, name in labels.items() if name in candidate_names and name != owner}

            history = await asyncio.to_thread(candidate_records)
            if history:
                material['候选人物的相识记录'] = history
        faces = frame_faces(sample.get('analysis', ()), frame, sample['captured']) if face_enabled else []
        recipients = {}
        for person in faces:
            ref = person.get('face')
            name = labels.get(person.get('object_id'))
            if not ref or not name or person.get('ambiguous') or name in self.code_owner:
                continue
            if sum(other.get('object_id') == person['object_id'] for other in faces) != 1:
                continue
            record = material.get('候选人物的相识记录', {}).get(name, {})
            recipients[ref] = record.get('confirmed_name_spelling') or name
        speech = material.get('同场邻近发言') or {}
        voice_names = {c['人物'] for c in speech.get('声音候选', ())}
        if (frame == observation['frame'] and not speech.get('重叠声音') and len(voice_names) == 1
                and len(faces) == 1 and not faces[0].get('object_id')):
            from jshi.vision.identity_question import single_face
            if await asyncio.to_thread(single_face, vision.store, self.subject_id, frame):
                recipients['核对'] = voice_names.pop()
        material['受话对象依据'] = recipients
        # Past names can disqualify a literal address but never authorize one.
        # Keep them local, outside the model's current candidate list.
        self.visual_address_names.update(label for label in labels.values()
                                         if len(label) > 1 and label not in self.code_owner)
        self.visual_address_names.update(recipients.values())
        for name, record in material.get('候选人物的相识记录', {}).items():
            self.visual_address_names.add(name)
            self.visual_address_names.update(n for n in (
                record.get('confirmed_name_spelling'), record.get('reported_name'),
                *(record.get('possible_reported_names') or ())) if n)
        if field.get('presence_change') in ('detected', 'not_detected'):
            material['触发观察的人物变化'] = (
                '连续未检出人后重新检测到人，身份另核' if field['presence_change'] == 'detected'
                else '连续未检出人，未观察到重新入镜')
        if pending and pending['scope'] == scene_key and monotonic() < pending['expires']:
            material['上次仍待弄清'] = pending['question']
        questions = self.interaction_feedback.snapshot()['questions']
        if questions:
            material['近期已播问题与随后回应'] = [
                {'已播问题':q['text'], '距今秒数':round(max(0,time()-q['at_ms']/1000),1),
                 **({'随后收到的原话':q['answer_text']} if q.get('answer_text') else {})}
                for q in questions[-3:]]
            latest = questions[-1]
            if latest['state'] == 'awaiting_answer' and latest['at_ms']/1000 >= last_turn_at:
                material['正在等对方回应'] = {'已播问题': latest['text']}
                if (sample.get('captured') or 0) > latest['at_ms']/1000:
                    observed = ''
                    if frame == observation['frame'] and observation.get('description_frame', frame) == frame:
                        observed = material.get('观察到的互动') or observation.get('description', '')
                    if not observed:
                        current = current_sample_material(visual_field)
                        observed = next((current[h] for h in (*BRIEF_HEADINGS.values(), '快看结果')
                                         if current.get(h)), '')
                    if observed:
                        material['正在等对方回应']['问题播完后的现场观察'] = observed
        if self.last_visual_action:
            at, action = self.last_visual_action
            if monotonic()-at <= 120:
                material['近期发给屏幕的动作'] = {'距今秒数': round(monotonic()-at), '动作': action}
        return material, image_parts, anchor, scene_key, pending, sample

    async def _review_contact_during_work(self, batch):
        envelope = self._initiative_for_wakes(batch)
        epoch = self.epoch
        reviewed = envelope
        queued = False
        self.wake_batches[envelope.input_id] = (batch, (), envelope.speaker.object_id)
        try:
            handled, _, reviewed = await self._respond_to_scene(envelope, epoch, during_work=True)
            if not handled and not self.closed and epoch == self.epoch:
                # The main worker remains serial. Keep the original trigger for
                # one admission check when it becomes available.
                original = replace(envelope, jev_calls=reviewed.jev_calls)
                self.turn_queue.put_nowait((original, epoch))
                queued = True
        except Exception:
            logging.getLogger(__name__).exception('Visual review during slow thought failed')
            self.record('visual_review_failed', {'input_id': envelope.input_id})
        finally:
            if not queued:
                # An empty assignment map is still a completed review.
                accepted = any('reviewed_work' in c for c in reviewed.jev_calls)
                self._finish_wakeup(envelope.input_id, accepted or self.closed or epoch != self.epoch)

    def _yield_ordinary_contact(self, reason, key=None):
        """Withdraw a pending social observation before it can block a human answer."""
        if not getattr(self, '_ordinary_contacts', None):
            return
        if key is not None:
            work = self.slow_work.by_key.get(key)
            if (not work or work.closed or work.origin_source not in _CONVERSATION_SOURCES
                    or work.disposition != 'keep' or work.coverage):
                return
        for iid, (ticket, state) in tuple(self._ordinary_contacts.items()):
            if key is not None and iid not in work.pending:
                continue
            if self.slow_work.withdraw_pending(ticket):
                # The model may still finish. It no longer owns a decision,
                # playback control or a retry of this same stale observation.
                state.update(yielded=True, aborted=True, stale=True)
                self._audio_review_changed.set()
                self.record('visual_review_yielded', {'input_id': iid, 'reason': reason})
            self._ordinary_contacts.pop(iid, None)

    async def _respond_to_scene(self, envelope, epoch, *, during_work=False):
        if envelope.source != 'initiative' or not envelope.visual_snapshot_id:
            return False, None, envelope
        handoff = self.visual_handoffs.pop(envelope.input_id, None)
        if handoff is not None:
            reviewed, proof = handoff
            if await self._visual_review_still_current(proof) and self.epoch == epoch and not self.closed:
                return False, None, reviewed
            work = self.slow_work.revision_for(reviewed)
            if work and epoch == self.epoch and not self.closed:
                work.revision_paused = True
                work.held_since = work.held_since or monotonic()
                work.reason = '依据的画面已过期，等待新的现场材料核对此事'
                self._queue_remaining_work(work)
            return True, ResponsePlan('wait'), envelope
        ids = (envelope.input_id,)
        cards = self.slow_work.begin_review(ids)
        ticket = self.slow_work.ticket(ids)
        settled = False
        review_state = {'aborted': False, 'stale': False}
        if cards and during_work:
            from jshi.situation.field_watches import extract_watch_id
            batch = self.wake_batches.get(envelope.input_id, ((),))[0]
            if extract_watch_id(envelope.wake_context) is None and _ordinary_contact(batch):
                self._ordinary_contacts[envelope.input_id] = (ticket, review_state)

        async def settle(updates, reason='', *, clear_missing=False, **assignment):
            nonlocal settled
            if cards:
                applied = await self.settle_slow_work(ids, updates, clear_missing=clear_missing,
                                                      reason=reason, defer_flush=True,
                                                      ticket=ticket, **assignment)
                settled = True
                return applied
            return True
        try:
            result = await self._review_new_scene(envelope, epoch, cards, settle, during_work, review_state=review_state)
            # A late visual handoff must not become a main task after speech took over.
            if review_state.get('yielded'):
                return True, None, envelope
            return result
        finally:
            self._ordinary_contacts.pop(envelope.input_id, None)
            if self.active_turn and self.active_turn.get('visual_review') is review_state:
                self.active_turn.pop('visual_review')
            if review_state['stale']:
                # Consume the claim once, whichever worker ran the review.
                # A busy worker may retry. Obsolete evidence must leave the queue.
                self._finish_wakeup(envelope.input_id, False, stale_contact=True)
            if cards:
                if not settled:
                    if review_state['aborted']:
                        await settle({}, clear_missing=True)
                    else:
                        hold_updates = {
                            ref: 'hold'
                            for ref in cards
                            if not ((w := self.slow_work.current.get(ref)) and w.origin_source in _CONVERSATION_SOURCES)
                        }
                        await settle(hold_updates, '本次画面未形成有效交割，待新材料核对' if hold_updates else '', clear_missing=True)
                await self.flush_slow_work()

    async def _review_new_scene(self, envelope, epoch, cards, settle, during_work, *, review_state=None):
        if review_state is None:
            review_state = {'aborted': False, 'stale': False}
        async def _abort(*, stale=False, reason=''):
            review_state['aborted'] = True
            if stale:
                review_state['stale'] = True
            self.record('visual_review_aborted', {
                'input_id': envelope.input_id,
                'stale': stale,
                'reason': reason or ('stale' if stale else 'aborted'),
                'watch_id': watch_id,
            })
            if cards:
                await settle({}, clear_missing=True)
        from jshi.situation.field_watches import extract_watch_id
        from jshi.vision.jev_field import has_current_observation
        from jshi.voice.jev import JEV_GATE_BUDGET_S
        deadline = monotonic() + min(getattr(self.jev, 'budget_s', JEV_GATE_BUDGET_S), JEV_GATE_BUDGET_S)
        delayed_anchor = envelope.visual_field_anchor
        watch_id = extract_watch_id(getattr(envelope, 'wake_context', '') or '')
        # Keep ownership of the worker, but an observation alone does not own
        # the player's turn. Work reviews and promised follow-ups still do.
        passive = not cards and not during_work and watch_id is None and not self.slow_work.active()
        if passive and self.active_turn and self.active_turn.get('visual_review_id') == envelope.input_id:
            self.active_turn['visual_review'] = review_state
        while True:
            vision = getattr(self.process, 'vision', None)
            if not vision:
                await _abort(reason='no_vision')
                return True, None, envelope
            try:
                revision = await asyncio.wait_for(
                    asyncio.to_thread(vision.store.annotation_revision, self.subject_id),
                    timeout=SCENE_PREPARE_TIMEOUT_S,
                )
                if delayed_anchor:
                    observation = await asyncio.wait_for(
                        asyncio.to_thread(vision.store.delayed_review_sample,
                                          self.subject_id, envelope.visual_snapshot_id, delayed_anchor),
                        timeout=SCENE_PREPARE_TIMEOUT_S,
                    )
                else:
                    if watch_id is None and not await asyncio.wait_for(
                        asyncio.to_thread(vision.store.contact_is_live, self.subject_id, envelope.visual_snapshot_id),
                        timeout=SCENE_PREPARE_TIMEOUT_S,
                    ):
                        await _abort(stale=True, reason='contact_not_live')
                        return True, None, envelope
                    observation = await asyncio.wait_for(
                        asyncio.to_thread(vision.store.snapshot, envelope.visual_snapshot_id, self.subject_id),
                        timeout=SCENE_PREPARE_TIMEOUT_S,
                    )
                if not observation:
                    await _abort(stale=True, reason='observation_missing')
                    return True, None, envelope
                presence = (observation.get('field') or {}).get('presence_change')
                return_wake = presence in ('detected', 'recognized_again')
                if not cards and ((during_work and not return_wake) or (watch_id is None and presence == 'not_detected')):
                    return True, ResponsePlan('wait'), envelope
                read_at = time()
                voice_versions = {}
                material, image_parts, anchor, scene_key, pending, sample = await asyncio.wait_for(
                    self._scene_material(envelope, vision, observation, voice_versions=voice_versions),
                    timeout=SCENE_PREPARE_TIMEOUT_S,
                )
                ordinary = (passive and not return_wake and not delayed_anchor and
                            _ordinary_contact(self.wake_batches.get(envelope.input_id, ((),))[0]))
                if ordinary and self._answered_since_sample(sample.get('captured')):
                    await _abort(stale=True, reason='answered_since_observation')
                    return True, None, envelope
                if delayed_anchor:
                    from jshi.vision.jev_field import current_sample_material
                    current_field = current_sample_material(material.get('视觉观察与新采样') or {})
                    if not has_current_observation(current_field):
                        await _abort(stale=True, reason='delayed_observation_stale')
                        return True, None, envelope
                    material['视觉观察与新采样'] = current_field
                    if observation.get('prior_contact'):
                        material['刚才发生的互动'] = observation['prior_contact']
                envelope = self.environment_scene.freeze(replace(envelope, visual_field_anchor=sample['frame'], environment_scene={}),
                                                         material.get('视觉观察与新采样'))
                material['本轮信封现场材料'] = envelope.environment_inputs()
                from copy import copy
                from jshi.voice.jev import VoiceJEV
                from jshi.voice.situation import read, visual_ref
                reading = None
                if getattr(self.process, 'situation', None):
                    reading = await asyncio.wait_for(
                        asyncio.to_thread(lambda: read(self.process, self.subject_id, envelope.session_id,
                            visual_ref(sample, self.process, direct_faces=True), interaction_frame=sample['frame'], visual_initiative=True)),
                        timeout=SCENE_PREPARE_TIMEOUT_S,
                    )
            except asyncio.TimeoutError:
                self.record('scene_review_prepare_timeout', {'envelope_id': envelope.input_id})
                await _abort(reason='prepare_timeout')
                return True, None, envelope
            # Material assembly can outlast the start of playback. Freeze the player
            # and its associated work together, immediately before model dispatch.
            playback = self.delivery.snapshot()
            protected = set()
            if cards:
                live_cards = self.slow_work.material((envelope.input_id,))
                if {k:v['版本'] for k,v in cards.items()} != {k:v['版本'] for k,v in live_cards.items()}:
                    await _abort(stale=True, reason='work_card_version_changed')
                    return True, None, envelope
                material['slow_work'] = live_cards
                protected = {ref for ref in cards if self.slow_work.current[ref].origin_source in _CONVERSATION_SOURCES}
                if playback.get('state') in {'playing', 'paused', 'queued'}:
                    material['playback_state'] = playback['state']
                    material['当前表达'] = self._expression_facts(playback)
                    if ref := self._mark_playback_progress(playback, live_cards):
                        protected.add(ref)
                if protected or 'playback_state' in material:
                    material['可核对的当前观察'] = current_observations(
                        observation, sample, material.get('视觉观察与新采样') or {})
            if recent := self._recent_interruptions():
                material['近期表达中断'] = recent
            handoff = self.field_handoff(reading=reading)
            if handoff:
                material['field_handoff'] = handoff
            changes = []
            gate = self.jev
            if isinstance(gate, VoiceJEV):
                gate = copy(gate)
                from .voice_receipts import visual_recipient_ids
                gate._scene_recipient_ids = visual_recipient_ids(sample, material)
                gate._scene_address_names = frozenset(self.visual_address_names)
                if reading:
                    from jshi.situation.field_watches import visual_greeting
                    state = reading.snap.get('field_state') or {}
                    # A name supplied in an invitation isn't proof of the
                    # observed person's identity. Keep the neutral alternative.
                    gate._scene_address_names |= frozenset(
                        w['对象'] for w in (state.get('watches') or {}).values()
                        if len(w.get('对象') or '') > 1
                        and visual_greeting(w.get('要做的事', ''), w.get('关注信号')))
                    receipts = state.get('watch_receipts')
                    if receipts:
                        material['本场已播完的约定回应'] = receipts
                    material['环境场与本轮依据'] = reading.material(four_sections=True, scene_text=material.get('交往片场',''),
                        labels_by_id={oid:code for code,oid in self.code_owner.items()})
                    gate._review_situation = changes.append
                    gate._situation_guard = reading.question_guard()
                gate._cooldown_owner = self.jev
                gate.capability_activity = 'jev-'+envelope.input_id
                gate.capability_refs = (envelope.input_id,)
                gate.capability_session_id = envelope.session_id
            review = getattr(gate, 'visual_response', None)
            def record_request(request):
                self.process._record_step_input(request, self.jev.model, subject_id=self.subject_id,
                                                activity_id='jev-'+envelope.input_id)
            decisions = []
            assignments = []
            proofs = []
            failures = []
            options = {'on_failure': failures.append,
                       'on_work': lambda *decision: decisions.append(decision),
                       'on_assignment': lambda *value: assignments.append(value)} if isinstance(gate, VoiceJEV) else {}
            # Keep playback decisions on their existing low-latency path. The dedicated
            # reviewer opens the two crops locally, never as general conversation media.
            if (options and not cards and not during_work and watch_id is None
                    and playback.get('state') not in {'playing', 'paused', 'queued'}
                    and getattr(vision, 'people', None) and getattr(vision, 'face_review', None)):
                options['face_review'] = partial(vision.face_review.for_scene, self.subject_id, sample['frame'],
                                                 vision.people, self.process.profiles)
            if options and '可核对的当前观察' in material:
                options['on_interrupt'] = proofs.append
            writers = getattr(self.process, 'field_writers', None)
            progress = nullcontext()
            if review and reading and writers:
                refs = [iid for ref in reading.refs.values() for iid in (ref.material_id, *ref.related)]
                progress = writers.writing(self.subject_id, '视觉快思考判断新画面，可提议更新环境场', refs,
                                           material.get('观察到的互动') or material.get('关注线索') or '正在复核新画面',
                                           base=reading.snap['revision'])
            started = monotonic()
            if review_state.get('yielded'):
                return True, None, envelope
            with progress:
                plan = await asyncio.to_thread(review, self.subject_id, material, input_parts=image_parts,
                                               on_request=record_request, **options) if review else None
            model_ms = round((monotonic() - started) * 1000)
            reviewed_frame = anchor if has_current_observation(material.get('视觉观察与新采样')) else observation['frame']
            watch_only = watch_id is not None and not delayed_anchor
            batch = self.wake_batches.get(envelope.input_id, ((),))[0]
            watch = (getattr(batch[0], 'review_watch', ())
                     if passive and not delayed_anchor and len(batch) == 1 else ())
            proof = _VisualReview(envelope.visual_snapshot_id, delayed_anchor, reviewed_frame, revision,
                                  watch, bool(watch) and self._public_greeting(plan))
            scope = (await self._review_scope(vision, proof, deadline)
                     if not watch_only or '可核对的当前观察' in material else '')
            live = scope == 'scene'
            if not scope and not watch_only:
                await _abort(stale=True, reason='not_live_after_model')
                return True, None, envelope
            if batch and not await self._visual_batch_current(batch):
                await _abort(stale=True, reason='batch_stale')
                return True, None, envelope
            current_revision = await asyncio.to_thread(vision.store.annotation_revision, self.subject_id)
            speech_revised = any(self.input_records.get(iid, {}).get('scene_voice_revision', 0) != version
                                 for iid, version in voice_versions.items())
            if (review_state.get('yielded') or epoch != self.epoch or speech_revised or self.closed or self.speech_active() or self.judging
                    or not self.input_idle.is_set() or self.pending_voice
                    or (not cards and (self.entry_scheduler.schedule.blocks_start()
                        or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}))
                    or monotonic() >= deadline):
                reason = ('yielded' if review_state.get('yielded') else
                          'epoch_changed' if epoch != self.epoch else
                          'speech_revised' if speech_revised else
                          'closed' if self.closed else
                          'speech_active' if self.speech_active() else
                          'judging' if self.judging else
                          'input_busy' if not self.input_idle.is_set() else
                          'pending_voice' if self.pending_voice else
                          'deadline' if monotonic() >= deadline else
                          'delivery_busy')
                await _abort(reason=reason)
                return True, None, envelope
            if ordinary and self._answered_since_sample(sample.get('captured')):
                await _abort(stale=True, reason='answered_during_observation_review')
                return True, None, envelope
            if any(q['at_ms'] > read_at*1000 for q in self.interaction_feedback.snapshot()['questions']):
                await _abort(reason='new_interaction_question')
                return True, None, envelope
            if revision != current_revision:
                continue
            if scope == 'listener':
                # A person is still here, but we cannot commit a reading, act on
                # an old gesture or bind a face using an outdated scene.
                call = dict(route='self_reply', source='visual_environment', passive_visual=True,
                            prompt_activity_id='jev-' + envelope.input_id, visual_delivery_check=proof)
                await self._direct_reply(plan.verbal_text(), envelope.speaker.object_id, epoch, envelope, (), call)
                return True, replace(plan, reason='', unsaid=''), envelope
            # A watch can legitimately review an older snapshot. It cannot use
            # that observation to stop a player that started afterwards.
            captured = sample.get('captured')
            started_ms = self.delivery.current.started_at_ms if self.delivery.current else None
            current = (live and captured is not None
                       and (not started_ms or 'playback_state' not in material or captured * 1000 >= started_ms))
            if current and protected and 'playback_state' not in material:
                sampled_mono = monotonic() - (time() - captured)
                current = all((work := self.slow_work.current.get(ref)) and sampled_mono >= work.created_at
                              for ref in protected)
            observations = material.get('可核对的当前观察', {}) if current else {}
            if not decisions and (cards or isinstance(gate, VoiceJEV) and plan is None):
                self.record('visual_review_inconclusive', {'input_id': envelope.input_id,
                            'watch_id': watch_id,
                            'reason': failures[-1] if failures else '本次未取得可以交付的有效判断'})
                if cards:
                    # An invalid review cannot decide what happens to a conversation.
                    hold_updates = {ref: 'hold' for ref in cards if ref not in protected}
                    await settle(
                        hold_updates,
                        '本次画面未形成有效交割，待新材料核对' if hold_updates else '',
                        clear_missing=True,
                    )
                return True, ResponsePlan('wait'), envelope
            updates, target, playback_choice = decisions[-1] if decisions else ({}, '', '')
            links, coverage = assignments[-1] if assignments else ({}, {})
            intervention = reviewed_intervention(proofs[-1] if proofs else None, observations)
            unchanged = self.delivery.snapshot() == playback
            effect = intervention['effect'] if unchanged and intervention else None
            # Releasing a previous hold needs the model's explicit permission.
            held = {ref for ref in protected if (w := self.slow_work.current.get(ref))
                    and (w.disposition == 'hold' or w.revision_paused)}
            if effect != 'resume' and any(updates.get(ref) == 'keep' for ref in held):
                await _abort(reason='held_work_kept_without_resume')
                return True, ResponsePlan('wait'), envelope
            if playback_choice == 'continue' and playback.get('state') == 'paused' and effect != 'resume':
                playback_choice = ''
            if playback_choice == 'pause' and playback.get('state') == 'paused':
                playback_choice = ''
            # Maintaining an unrelated hold is not a fresh interruption. Do
            # not overwrite the reason for waiting with a visual encounter.
            unchanged_holds = {ref for ref in held if updates.get(ref) == 'hold' and ref not in coverage}
            interrupt = (playback_choice in {'pause', 'stop'} or
                         any(updates.get(ref) in {'hold', 'revise', 'end'} for ref in protected - unchanged_holds))
            if interrupt and effect != 'interrupt':
                self.record('visual_interrupt_rejected', {
                    'input_id': envelope.input_id, 'reply_id': playback.get('reply_id'),
                    'reason': '播放已变化' if not unchanged else '缺少本轮有效的打断决定或观察引用'})
                await _abort(reason='visual_interrupt_rejected')
                return True, ResponsePlan('wait'), envelope
            interrupt_proof = intervention if interrupt else None
            if (during_work and plan is not None and plan.items
                    and plan.items[0].channel == 'verbal' and watch_id is None):
                has_kept_voice_work = any(
                    updates.get(ref) == 'keep'
                    and (w := self.slow_work.current.get(ref)) is not None
                    and w.origin_source in _CONVERSATION_SOURCES
                    for ref in cards
                )
                if has_kept_voice_work and not interrupt and effect != 'respond':
                    await _abort(reason='kept_voice_work_blocks_verbal')
                    return True, ResponsePlan('wait'), envelope
            reason = (plan.reason if plan else '') or material.get('观察到的互动') or material.get('关注线索') or ''
            cue = _scene_cue(observation.get('field') or {}, envelope.wake_context)
            claim = 'jev-' + envelope.input_id if coverage and plan and plan.verbal_text() else None
            changed = {ref: action for ref, action in updates.items() if ref not in unchanged_holds}
            if not await settle(changed, reason, clear_missing=bool(unchanged_holds),
                                links={envelope.input_id: links['V1']} if 'V1' in links else {},
                                inputs={envelope.input_id: ('现场', cue)}, coverage=coverage if claim else {},
                                claim_id=claim, work_target=target, visual_interrupt=interrupt_proof):
                return True, ResponsePlan('wait'), envelope
            resume = playback_choice == 'continue' and playback.get('state') == 'paused' and effect == 'resume'
            if cards and (playback_choice in {'pause', 'stop'} or resume) and self.delivery.snapshot() == playback:
                await self.apply_reviewed_playback(playback.get('reply_id'), playback_choice,
                                                   ids=(envelope.input_id,), visual=interrupt_proof)
            if decisions:
                envelope = replace(envelope, jev_calls=(*envelope.jev_calls, {
                    'source': 'visual_environment', 'work_updates': updates, 'work_target': target,
                    'work_playback': playback_choice, 'reviewed_visual': during_work and plan is None,
                    'reviewed_work': {ref: card['版本'] for ref, card in cards.items()},
                    'work_links': links, 'work_coverage': coverage,
                    'ms': model_ms, 'prompt_activity_id': 'jev-' + envelope.input_id,
                    'situation_read_version': reading.snap['revision'] if reading else None}))
                if cards:
                    self.record('visual_work_review', {'input_id': envelope.input_id, 'snapshot': envelope.visual_snapshot_id,
                                'reviewed_frame': reviewed_frame, 'work_updates': updates, 'work_target': target,
                                'playback': playback_choice, 'mode': plan.mode if plan else 'main', 'ms': model_ms})
            from jshi.situation.field_watches import speech_actions
            actions = changes[-1][3] if changes and len(changes[-1]) > 3 else ()
            watch_actions, speech_refs = speech_actions(
                actions, getattr(reading, 'snap', None), envelope.wake_context)
            from .voice_receipts import watch_versions
            speech_refs.update(watch_versions(batch))
            if reading and changes:
                if len(changes[-1])>2 and changes[-1][2]:
                    await asyncio.to_thread(reading.register_feedback, changes[-1][2], '快思考', 'jev-'+envelope.input_id)
                if watch_actions:
                    await asyncio.to_thread(reading.register_watches, watch_actions, '视觉快思考')
                await asyncio.to_thread(reading.apply, 'quick_visual', changes[-1][0], question=changes[-1][1],
                                        spoken=plan.verbal_text() if plan else '', activity='jev-'+envelope.input_id)
            if plan is not None:
                if plan.reason and scene_key:
                    self.previous_visual_review = dict(scope=scene_key, captured=sample['captured'], read_at=read_at,
                                                       understanding=plan.reason)
                self.pending_visual_question = None
                if plan.unsaid and scene_key:
                    expires = pending['expires'] if '上次仍待弄清' in material else monotonic()+120
                    self.pending_visual_question = dict(question=plan.unsaid, scope=scene_key, read_at=read_at,
                                                       captured=sample['captured'], expires=expires)
                self.record('visual_jev', {'snapshot': envelope.visual_snapshot_id,
                                          **({'reviewed_frame': anchor} if delayed_anchor else {}),
                                          'scene': material, 'mode': plan.mode,
                                          'encounter': plan.reason,
                                          'expression': plan.verbal_text() or plan.embodied_text()})
                if plan.items:
                    item = plan.items[0]
                    if item.channel == 'embodied' and item.text not in available_screen_actions(self.process, self.screen_avatar):
                        return True, ResponsePlan('wait'), envelope
                    speech = material.get('同场邻近发言') or {}
                    if item.channel == 'verbal' and not speech.get('重叠声音') and getattr(vision.config,'portrait_enabled',False):
                        names = {c['人物'] for c in speech.get('声音候选', ())}
                        self._stage_face_question(await self._ground_face_utterance(vision, observation['frame'],
                            sample['frame'], item.text, 'jev-'+envelope.input_id, voice_names=names))
                    if review_state.get('yielded'):
                        return True, None, envelope
                    call = {'route': 'self_reply', 'source': 'visual_environment', 'basis': cue,
                            'prompt_activity_id':'jev-' + envelope.input_id, 'expression_claim': claim}
                    if passive:
                        call['passive_visual'] = True
                    if (cards or proof.watch) and item.channel == 'verbal':
                        call['visual_delivery_check'] = proof
                    recipient = envelope.speaker.object_id
                    if speech_refs and item.channel == 'verbal':
                        from .voice_receipts import WatchRefs, lone_greeting_recipient, return_greeting
                        if len(item.target_ids) == 1:
                            recipient = item.target_ids[0]
                        elif not item.target_ids and live and not delayed_anchor and return_greeting(item.text):
                            offered = getattr(gate, '_scene_recipient_ids', {})
                            recipient = lone_greeting_recipient(sample, offered) or recipient
                        refs = WatchRefs(speech_refs, actions)
                        from jshi.sayhello.newcomer import arrival_time, greeting_segment
                        from jshi.voice.delivery import sentences
                        if (refs.explicit and not item.target_ids and not delayed_anchor
                                and recipient == 'scene:' + self.subject_id
                                and any(greeting_segment(s) for s in sentences(item.text))
                                and ((live and reviewed_frame == sample['frame']) or await self._visual_review_live(
                                    vision, envelope.visual_snapshot_id, '', sample['frame']))):
                            refs.arrival_at = await asyncio.to_thread(
                                arrival_time, vision.store, self.subject_id, sample['frame'])
                        self._watch_turns[call['prompt_activity_id']] = refs
                    await self._direct_reply(item.text, recipient, epoch, envelope, (), call,
                                             channel=item.channel)
                if not target:
                    return True, plan, envelope
            if during_work and return_wake and not target and not (plan and plan.verbal_text()):
                if plan is None:
                    self.record('visual_jev', {
                        'snapshot': envelope.visual_snapshot_id,
                        'mode': 'quiet',
                        'encounter': '人物重新入镜，快思考没有开口',
                        'expression': '',
                    })
                return True, ResponsePlan('wait'), envelope
            if links and not target:
                return True, ResponsePlan('wait'), envelope
            # Main cognition continues the same encounter, even if nobody spoke
            # between the promise in the interaction scene and this observation.
            if material.get('交往片场'):
                envelope = replace(envelope, interaction_scene=material['交往片场'])
            if delayed_anchor:
                # Main cognition receives the same checked current field, without
                # reattaching the obsolete gesture snapshot as a present observation.
                envelope = replace(envelope, visual_snapshot_id='', visual_context_fixed=True)
            elif sample['frame'] != observation['frame']:
                reviewed = await asyncio.to_thread(vision.store.latest_sample, self.subject_id, frame=sample['frame'])
                envelope = replace(envelope, visual_snapshot_id=(reviewed or {}).get('id',''), visual_context_fixed=True)
            if during_work or target:
                self.visual_handoffs[envelope.input_id] = envelope, proof
            break
        return False, None, envelope

    async def _visual_review_still_current(self, proof):
        vision = getattr(self.process, 'vision', None)
        return bool(vision and await self._review_scope(vision, proof)
                    and (not proof.watch or await asyncio.to_thread(self._review_watch_open, proof.watch))
                    and proof.revision == await asyncio.to_thread(vision.store.annotation_revision, self.subject_id))
