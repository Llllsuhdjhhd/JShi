"""A streamed reply's input, playback and final recipient must stay associated."""
import asyncio
import json
from dataclasses import replace
from threading import Event

import pytest

from jshi.app.voice import VoiceConversation
from jshi.recognition import ObjectProfile
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, main_preparation, preparation
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('case', [
    'playing', 'streaming', 'late_front', 'completed', 'manual', 'not_started', 'withdraw', 'unfinished', 'uncertain', 'recall',
    'redundant_ack', 'unplayed_ack',
])
def test_stop_cannot_retarget_a_started_answer_from_its_own_entry(process, case):
    release = Event()
    multi_sentence = case in {'streaming', 'late_front'}
    acknowledgement = case in {'redundant_ack', 'unplayed_ack'}
    process.profiles.create(ObjectProfile('guest', '访客', status='provisional'))
    process.profiles.create(ObjectProfile('manual', '手工指定', status='confirmed'))

    class Stream(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            if len(self.requests) > 1:
                yield json.dumps(entry(route='background', control='stop', interaction='none', front=None,
                                       items=[dict(i=1, person='unknown', certainty='unknown', why='尚未辨明')]))
                return
            value = preparation(route='self_reply', reply='你想继续吗？', level=3)
            if case == 'recall':
                value.update(recall_memory=True, recall_query='上周的约定')
            decision = entry(control='stop', participation={
                'verdict': 'withdraw' if case == 'withdraw' else 'continue', 'basis': '原交往判断'},
                items=[dict(i=1, person=guest, certainty='tentative', why='人物待定')])
            if case == 'unfinished':
                decision.update(utterance_complete='incomplete', route='wait', control='keep',
                                process_refs=[], pending_refs=['I1'])
            if case == 'uncertain':
                decision.update(utterance_complete='uncertain')
            if acknowledgement:
                value = {'route':'self_reply', 'reply':'我再想想。你刚说的是取名这件事。',
                         **main_preparation(level=2, waiting_reply='我再想想。')}
                decision.update(control='keep')
            if multi_sentence:
                value = {'route':'self_reply', 'reply':'我在。你想继续吗？',
                         **{k:v for k,v in value.items() if k not in ('route','reply')}}
                result = {**decision, 'front':value} if case == 'late_front' else {'front':value, **decision}
                before, after = json.dumps(result, ensure_ascii=False).split('你想继续吗？')
                yield before
                assert release.wait(4)
                yield '你想继续吗？' + after
            else:
                yield json.dumps({'front': value}, ensure_ascii=False)[:-1] + ','
                assert release.wait(4)
                yield json.dumps(decision, ensure_ascii=False)[1:]

    async def run():
        nonlocal guest
        events, turns, named = [], [], []

        async def send(message):
            events.append(message)

        model = Stream([main_preparation(level=1)])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.01,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        c.enqueue_turn = turns.append
        c.identities.name_question_played = lambda owner, text: named.append(owner)
        guest = c.assign_code('guest', '访客')
        original = c._jev_batch

        def scores():
            c.input_records['line']['personal_classifier'] = {'ranking': [
                {'object_id': 'lux-id', 'label': 'lux', 'score': .995}]}

        def batch(rows):
            c.candidate_cache['line'] = [
                {'object_id': 'lux-id', 'label': 'lux', 'score': .18, 'source': 'voiceprint'},
                {'object_id': 'guest', 'label': '访客', 'score': .10, 'source': 'voiceprint'}]
            if case != 'completed':
                scores()
            return original(rows)

        c._jev_batch = batch
        try:
            old = c.delivery.begin('上一句。', 'guest')
            c.delivery.generated(old.reply_id)
            c.delivery.acknowledge(old.reply_id, 0, 'completed')
            await c.accept(Transcript('匠石，你好', 'A', 0, 1200, True, input_id='line'))
            async with asyncio.timeout(3):
                while c.delivery.current is old:
                    await asyncio.sleep(.01)
            reply = c.delivery.current
            if case != 'completed':
                assert reply.object_id == 'lux-id'
            if case not in {'not_started', 'unplayed_ack'}:
                await c.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase='started'))
            if case in {'completed', 'manual'}:
                await c.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase='completed'))
                assert not named
                scores()
            if case == 'manual':
                c.annotations['line'] = replace(c.source_speakers['line'], object_id='manual', label='手工指定',
                                                method='manual_annotation', status='recognized')
            if multi_sentence:
                async with asyncio.timeout(2):
                    while not any(e['type']=='audio' for e in events):
                        await asyncio.sleep(.01)
                assert reply.texts == ('我在。',)
            release.set()
            await asyncio.wait_for(c.queue.join(), 5)
            if multi_sentence:
                await asyncio.wait_for(c.tts_task, 2)
                assert reply.texts == ('我在。','你想继续吗？')
            assert c.delivery.previous == old.snapshot()
            if acknowledgement:
                if case == 'unplayed_ack':
                    assert reply.state == 'stopped' and len(turns) == 1
                else:
                    assert not turns and reply.state == 'playing'
                    assert len([event for event in events if event['type'] == 'reply']) == 1
                    assert [r.purpose for r in model.requests] == ['voice_jev_entry']
                return
            if case == 'unfinished':
                assert reply.state == 'stopped' and not turns
                assert 'line' in c.jev_pending_inputs
                return
            if case in {'not_started', 'withdraw', 'uncertain', 'recall'}:
                assert reply.state == 'stopped'
                assert reply.reason == 'early_reply_retracted'
                assert len(turns) == 1 and turns[0].jev_calls[-1]['silent_operation']
                assert turns[0].jev_calls[-1]['process_refs'] == ['I1']
                return
            assert not turns and [r.purpose for r in model.requests] == ['voice_jev_entry']
            assert len([e for e in events if e['type'] == 'reply']) == 1
            result = next(e for e in events if e['type'] == 'jev_completeness')
            assert result['control'] == 'stop' and result['route'] == 'self_reply'
            assert c._early_claim is None and not c.interruptions
            expected = 'manual' if case == 'manual' else 'lux-id'
            assert c.annotations['line'].object_id == expected
            assert reply.object_id == expected and reply.targets == ((expected,),) * len(reply.texts)
            assert c.dialogue.state['replies'][-1]['owner'] == expected
            assert c.direct_replies.recent[-1]['object_id'] == expected
            if case == 'playing' or multi_sentence:
                assert reply.state == 'playing'
                await c.accept(Transcript('匠石，停一下', 'A', 2300, 3200, True, input_id='later'))
                await asyncio.wait_for(c.queue.join(), 5)
                assert reply.state == 'stopped' and c.interruptions[-1][1] == reply.reply_id
                assert c.interruptions[-1][2]['受话人'] == ['lux']
            else:
                assert reply.state == 'completed'
                assert named == [expected]
                assert c.played_history[-1]['targets'] == [expected]
                assert c.interaction_feedback.questions[-1]['target_ids'] == [expected]
        finally:
            release.set()
            await c.close()

    guest = ''
    asyncio.run(run())
