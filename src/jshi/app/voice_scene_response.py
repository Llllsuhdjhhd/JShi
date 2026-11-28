"""Visual contact material and immediate response."""
from __future__ import annotations

import asyncio
from time import monotonic, time
from jshi.capabilities import available_screen_actions, face_observation
from jshi.models import ResponsePlan


class VoiceSceneResponseMixin:
    async def _scene_material(self, envelope, vision, observation):
        from jshi.core.person_names import visual_labels
        from jshi.vision.jev_field import jev_field
        labels = await asyncio.to_thread(visual_labels, self.process.profiles, self.code_owner)
        completed, newest = await asyncio.to_thread(vision.store.input_observation, self.subject_id)
        # Include newer pending samples only while the triggering observation is
        # still the latest completed scene of this capture.
        anchor = newest if completed and completed['id'] == observation['id'] else observation['frame']
        visual_field, image_parts = await asyncio.to_thread(
            jev_field, vision, self.subject_id, anchor, label=labels.get)
        field = observation.get('field') or {}
        material = {
            '视觉场与新图': visual_field,
            '关注线索': field.get('initiative') or envelope.wake_context, '可能发展（推测）': field.get('possible_next'),
            '近期交谈和交付': self.dialogue.note(self.subject_id)[-1800:],
            '可用屏幕动作': list(available_screen_actions(self.process, self.screen_avatar)),
        }
        face = face_observation(observation)
        if face:
            material['本帧识脸'] = face
        self._sync_scene_updates()
        scene, events = self.jev_scene_store.view(observation['captured']*1000)
        if scene:
            material['交往片场'] = scene[-1200:]
        material['近期片场事件'] = [
            {'人物': row.get('who') or row.get('p') or '未知', '内容': str(row['text'])[:180],
             '依据': row.get('basis') or '片场记录'}
            for row in events[-5:] if row.get('text')]
        place = observation.get('environment_experience') or {}
        if place.get('place'):
            material['地点经验'] = {'地点': place['place'], '适用状态': place['status']}

        if getattr(vision.config, 'face_enabled', False):
            from jshi.vision.evidence import visible_people
            material['在场人物证据'] = [{'人物': profile.label, '依据': basis}
                for owner, basis in visible_people(observation).items()
                if (profile := self.process.profiles.get(owner)) and profile.status != 'rejected']
        pending = self.pending_visual_question
        scope = await asyncio.to_thread(vision.store._brief_scope, self.subject_id, observation['frame'])
        scene_key = (scope['field_stream'], scope['start_seq']) if scope else None
        voice = self.recent_scene_voice
        if voice and voice[0] == scene_key and abs(observation['captured'] - voice[1]) <= 2:
            material['同场邻近发言'] = {**voice[2], '录音结束相对观察秒数':round(voice[1]-observation['captured'],1)}
        if pending and pending['scope'] == scene_key and monotonic() < pending['expires']:
            material['上次仍待弄清'] = pending['question']
        questions = self.interaction_feedback.snapshot()['questions']
        if questions:
            material['近期已播问题与随后回应'] = [
                {'已播问题':q['text'], **({'随后收到的原话':q['answer_text']} if q.get('answer_text') else {})}
                for q in questions[-3:]]
        if self.last_visual_action:
            at, action = self.last_visual_action
            if monotonic()-at <= 120:
                material['近期发给屏幕的动作'] = {'距今秒数': round(monotonic()-at), '动作': action}
        return material, image_parts, anchor, scene_key, pending

    async def _respond_to_scene(self, envelope, epoch):
        while envelope.source == 'initiative' and envelope.visual_snapshot_id:
            vision = getattr(self.process, 'vision', None)
            if not vision or not await asyncio.to_thread(vision.store.contact_is_live, self.subject_id, envelope.visual_snapshot_id):
                return True, None, envelope
            revision = await asyncio.to_thread(vision.store.annotation_revision, self.subject_id)
            observation = await asyncio.to_thread(vision.store.snapshot, envelope.visual_snapshot_id, self.subject_id)
            if not observation:
                return True, None, envelope
            material, image_parts, anchor, scene_key, pending = await self._scene_material(envelope, vision, observation)
            from dataclasses import replace
            envelope = self.environment_scene.freeze(replace(envelope, visual_field_anchor=anchor, environment_scene={}),
                                                     material.get('视觉场与新图'))
            material['本轮环境场'] = envelope.environment_inputs()
            from copy import copy
            from jshi.voice.jev import VoiceJEV
            gate = self.jev
            if isinstance(gate, VoiceJEV):
                gate = copy(gate)
                gate._cooldown_owner = self.jev
                gate.capability_activity = 'jev-'+envelope.input_id
                gate.capability_refs = (envelope.input_id,)
            review = getattr(gate, 'visual_response', None)
            def record_request(request):
                self.process._record_step_input(request, self.jev.model, subject_id=self.subject_id,
                                                activity_id='jev-'+envelope.input_id)
            plan = await asyncio.to_thread(review, self.subject_id, material, input_parts=image_parts,
                                           on_request=record_request) if review else None
            if (epoch != self.epoch or self.closed or not self.input_idle.is_set() or self.pending_voice
                    or self.entry_scheduler.schedule.blocks_start()
                    or self.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'}
                    or not await asyncio.to_thread(vision.store.contact_is_live, self.subject_id, envelope.visual_snapshot_id)):
                return True, None, envelope
            if revision != await asyncio.to_thread(vision.store.annotation_revision, self.subject_id):
                continue
            if plan is not None:
                self.pending_visual_question = None
                if plan.unsaid and scene_key:
                    expires = pending['expires'] if '上次仍待弄清' in material else monotonic()+120
                    self.pending_visual_question = dict(question=plan.unsaid, scope=scene_key,
                                                       captured=observation['captured'], expires=expires)
                self.record('visual_jev', {'snapshot': observation['id'], 'scene': material, 'mode': plan.mode,
                                          'expression': plan.verbal_text() or plan.embodied_text()})
                if plan.items:
                    item = plan.items[0]
                    if item.channel == 'embodied' and item.text not in available_screen_actions(self.process, self.screen_avatar):
                        return True, ResponsePlan('wait'), envelope
                    self.face_question = None
                    if (item.channel == 'verbal' and material.get('同场邻近发言')
                            and not material['同场邻近发言']['重叠声音'] and getattr(vision.config,'portrait_enabled',False)):
                        from jshi.vision.identity_question import FaceQuestion, asks_identity, single_face
                        from jshi.core.person_names import visual_labels
                        names = {c['人物'] for c in material['同场邻近发言']['声音候选']}
                        owners = [(oid,name) for oid,name in visual_labels(self.process.profiles, {}).items()
                                  if name in names and asks_identity(item.text,name)]
                        if len(owners) == 1:
                            sample = await asyncio.to_thread(single_face,vision.store,self.subject_id,anchor)
                            original = (sample if anchor == observation['frame'] else
                                        await asyncio.to_thread(single_face,vision.store,self.subject_id,observation['frame']))
                            if sample and original and sample[:2] == original[:2]:
                                oid,name = owners[0]
                                self.face_question = FaceQuestion(anchor,sample[1],sample[0],oid,name,
                                                                  'jev-'+envelope.input_id,time())
                    call = {'route': 'self_reply', 'source': 'visual_environment', 'basis': material['关注线索']}
                    await self._direct_reply(item.text, envelope.speaker.object_id, epoch, envelope, (), call,
                                             channel=item.channel)
                return True, plan, envelope
            break
        return False, None, envelope
