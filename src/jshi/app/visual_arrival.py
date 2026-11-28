"""Deliver a completed observation to the session that owns its capture."""
import asyncio
from time import monotonic, time

from jshi.core.envelope_sources import visual_envelope
from jshi.vision.contact import contact_context, visual_cue


class VisualArrival:
    def __init__(self, process, subject_id, visual, captures, *, conversation, busy, text_wakes):
        self.process = process
        self.subject_id = subject_id
        self.store = visual.store
        self.captures = captures
        self.conversation = conversation
        self.busy = busy
        self.text_wakes = text_wakes
        self.pending = None

    async def deliver(self, environment, decision):
        if environment.get('reason') in {'local_detection', 'sample'}:
            return  # These updates reuse a description that was already delivered.
        self.pending = environment
        while self.busy() or (self.captures.active and self.conversation() is None):
            await asyncio.sleep(.1)
        environment, self.pending = self.pending, None
        if environment is None:
            return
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
        cue = visual_cue(environment)
        scope = None
        conversation = self.conversation()
        if not cue and conversation:
            pending = conversation.pending_visual_question
            if pending and monotonic() < pending['expires'] and environment['captured'] > pending['captured']:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
                if scope and (scope['field_stream'], scope['start_seq']) == pending['scope']:
                    cue = '结合新观察再看看上次的疑问'
                conversation = self.conversation()

        if cue and session and session is self.captures.active and session.accepting:
            if scope is None:
                scope = await asyncio.to_thread(self.store._brief_scope, self.subject_id, environment['frame'])
            if session is not self.captures.active or not session.accepting:
                return
            ttl = 12 - max(0., time() - environment['captured'])
            if ttl > 0:
                wakes = conversation.wakeups if conversation else self.text_wakes
                wakes.offer('visual_contact', envelope.input_id, contact_context(cue),
                            snapshot=environment['id'], ttl=ttl,
                            scene_scope=(scope['field_stream'], scope['start_seq']) if scope else ())
        if cue and conversation is not None:
            self.process.note_entry_background(self.subject_id, observation)
        elif conversation is not None:
            conversation.enqueue_turn(envelope)
        else:
            self.process.note_entry_background(self.subject_id, observation)
            self.text_wakes.offer('perception', envelope.input_id, '有效视觉观察已进入共享现场；这是观察，不是人物发言。',
                                  fingerprint=('visual', ' '.join(envelope.text.split())))
