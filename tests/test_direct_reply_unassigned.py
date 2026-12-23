"""An unassigned audio track can take part in a chat without becoming a person."""
import asyncio
from dataclasses import replace
import json
from threading import Event
from time import time

from jshi.app.voice import VoiceConversation
from jshi.assembly.port import AssemblyFragment
from jshi.core.envelope import InputEnvelope, InputPart, SceneUtterance
from jshi.voice.direct_reply import DirectReplyState
from jshi.voice.contracts import Transcript
from jshi.voice.identity import VoiceIdentities
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation, run
from tests.test_voice import FakeCloud, process


def test_main_turn_with_unassigned_speaker_keeps_later_short_reply_general(process):
    async def scenario():
        async def send(_):
            pass

        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(Model([]), mode='split', fallback_models=[]))
        try:
            speaker = c.identities.resolve('first', uncertain=True)
            line = SceneUtterance('请解释一下。', speaker, 0, 900, input_id='first')
            c.enqueue_turn(InputEnvelope(c.session_id, 'microphone', (InputPart('text', line.text),),
                                         speaker, current_utterances=(line,)))
            await asyncio.wait_for(c.turn_queue.join(), 5)
            assert process.cognition.requests
            second = c.identities.resolve('second', uncertain=True)
            assert second.object_id == speaker.object_id
            short = c.direct_replies.context('stone', [second.object_id], allow_general=True)
            assert short['allowed'] and short['scope'] == 'general'
            assert short['person'] is None and short['recent'] == []
            assert not c.direct_replies.context('stone', [second.object_id])['allowed']
            assert not c.direct_replies.recent

            # The final attribution can differ from the provisional speaker code.
            result, model = run('split', entry(items=[dict(i=1, person='P1', certainty='tentative',
                                                           why='承接前一句')]),
                                preparation(route='self_reply', level=3, reply='我在。你说。'),
                                delivery={'state':'completed', 'short_chat':{**short, 'person_code':'P2'}})
            assert result.direct_reply == '我在。你说。' and len(model.requests) == 1
        finally:
            await c.close()

    asyncio.run(scenario())


def test_shared_placeholders_never_store_history_but_independent_voice_profiles_still_can(process):
    ids = VoiceIdentities(process.profiles, 'stone', 'test')
    anonymous = ids.resolve('track', cluster_id='independent')
    non_people = (ids.unassigned.object_id, 'scene')
    state = DirectReplyState()
    result = process.experience('stone', '你好', object_ref='lux', objects={'lux':'lux-id'})
    current = result.current_state
    fragments = tuple(AssemblyFragment('person_portrait', oid, '肖像', 'portrait', object_id=oid)
                      for oid in (*non_people, anonymous.object_id))
    for oid in (*non_people, anonymous.object_id):
        speaker = replace(current.speaker, object_id=oid, reason='voice_unknown')
        turn = replace(result, current_state=replace(current, speaker=speaker, fragments=fragments))
        state.prime('stone', turn, non_person_ids=non_people)
        assert state.accept('stone', oid, '在吗？', '我在。', allow_general=True, non_person_ids=non_people)
    assert not state.portraits('stone', non_people)
    assert set(state.portraits('stone', [anonymous.object_id])) == {anonymous.object_id}
    assert {record['object_id'] for record in state.recent} == {anonymous.object_id}
    assert state.context('stone', [anonymous.object_id])['scope'] == 'person'
    for oid in non_people:
        assert not state.accept('stone', oid, '在吗？', '我在。', non_person_ids=non_people)
        assert state.context('stone', [oid], allow_general=True)['scope'] == 'general'


def test_two_sentences_keep_one_player_after_unassigned_voice_is_attributed(process):
    release = Event()

    class Stream(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            detail = preparation(route='self_reply', level=3, reply='我在。你说吧。')
            rest = entry(control='keep', items=[
                dict(i=1, person='lux', certainty='tentative', why='承接前一句')])
            head, tail = json.dumps({'front': detail, **rest}, ensure_ascii=False).split('你说吧。')
            yield head
            assert release.wait(4)
            yield '你说吧。' + tail

    async def scenario():
        events = []
        async def send(event):
            events.append(event)
        model = Stream([])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        task = None
        try:
            unknown = c.identities.unassigned
            first = SceneUtterance('前一句。', unknown, 0, 500, input_id='first')
            c.enqueue_turn(InputEnvelope(c.session_id, 'microphone', (InputPart('text', first.text),),
                                         unknown, current_utterances=(first,)))
            await asyncio.wait_for(c.turn_queue.join(), 5)
            old = c.delivery.current
            if old:
                await asyncio.wait_for(c.tts_task, 2)
                for n in range(len(old.texts)):
                    await c.acknowledge(dict(reply_id=old.reply_id, segment=n, phase='started'))
                    await c.acknowledge(dict(reply_id=old.reply_id, segment=n, phase='completed'))
                assert old.state == 'completed'
            events.clear()
            c.jev_interaction_origin = {'text': '匠石，你好。'}
            row = SceneUtterance('在吗？', unknown, 900, 1500, input_id='second', received_at_ms=time()*1000)
            c.input_records['second'] = {'transcript': Transcript(row.text, 'A', 900, 1500, True, input_id='second')}
            c.candidate_cache['second'] = [dict(object_id='lux-id', label='lux', score=.19, source='voiceprint')]
            c.assign_code('lux-id', 'lux')
            task = asyncio.create_task(c._judge((row,), unknown, False))
            async with asyncio.timeout(3):
                while c.delivery.current is old and not task.done():
                    await asyncio.sleep(.01)
            assert not task.done()
            reply = c.delivery.current
            assert reply.texts == ('我在。',)
            await c.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase='started'))
            release.set()
            _, record, items = await task
            await asyncio.wait_for(c.tts_task, 2)
            assert c.code_owner[items[0].speaker_pick] == 'lux-id'
            assert record['early_speech']['status'] == 'accepted'
            assert record['direct_reply'] == '我在。你说吧。'
            assert c.delivery.current is reply and reply.state == 'playing'
            assert reply.texts == ('我在。', '你说吧。')
            assert [r.purpose for r in model.requests if r.purpose != 'voice_jev_scene'] == ['voice_jev_entry']
            assert [e['reply_id'] for e in events if e['type'] == 'reply'] == [reply.reply_id]
        finally:
            release.set()
            if task:
                await asyncio.gather(task, return_exceptions=True)
            await c.close()
    asyncio.run(scenario())
