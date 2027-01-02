"""Review a promised greeting when the new listener appears before the field batch."""
import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.visual_arrival import VisualArrival
from jshi.app.voice import VoiceConversation
from jshi.models import ModelResponse
from jshi.situation import field_journal, field_watches
from jshi.situation.environment import FieldInbox
from jshi.vision import VisionConfig, VisionStore
from jshi.voice.jev import VoiceJEV
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


ACTION = dict(操作='新增', 对象='小周', 要做的事='看到镜头前的人后向小周打招呼',
              触发条件='对方入镜', 关注信号=['视觉'], 进展='等待对方入镜')


def sample(store, at, tracks, *, previous='', ambiguous=False, color='gray', face='F11'):
    frame = store.add_frame('stone', image(color), at, 'phone', capture_id='cam')
    bodies = [dict(track=i, **{'class': 'person'}) for i in tracks]
    faces = [dict(track=i, face=face, object_id='', ambiguous=ambiguous) for i in tracks]
    store.add_evidence('stone', frame, [
        dict(module='local_detection', frame=frame, observed_at=at, status='completed',
             result=dict(raw_person_count=len(tracks), detections=bodies)),
        dict(module='face', frame=frame, observed_at=at, status='completed', result=dict(faces=faces))])
    text = '一人在沙发边看向镜头。' if tracks else '只有桌面。'
    return store.publish('stone', frame, text, reason='scene_change', model='test',
                         field=dict(people_observation=text, previous_frame=previous))


@pytest.mark.parametrize('case', ['empty_then_one', 'other_track', 'unchanged', 'empty', 'done',
                                  'before_request', 'delayed', 'talking', 'mixed_condition', 'different_goal',
                                  'incomplete', 'many', 'different_stream', 'old_baseline'])
def test_person_change_only_offers_a_current_watch_for_visual_review(process, tmp_path, case):
    store = VisionStore(tmp_path / 'vision', VisionConfig(face_enabled=True))
    store.set_capture('stone', 'cam')
    port = FieldInbox(process.situation)
    port.sayhello = process.sayhello
    process.vision = SimpleNamespace(store=store, config=store.config, field_organizer=port)
    at = time() - (16 if case == 'delayed' else 3)
    action = dict(ACTION)
    if case == 'mixed_condition':
        action['关注信号'] = ['视觉', '对话']
    if case == 'different_goal':
        action['要做的事'] = '核对桌上有几本书'
    with process.situation._transaction(write=True) as db:
        field_journal.initialize(db)
        field_watches.apply_actions(db, 'stone', 's', [action], now=at + 1 if case == 'before_request' else at - 5)
        if case == 'done':
            assert field_watches.resolve_watch(db, 'stone', 's', 1, now=at - 1)
    port.submit('stone', 's', '对话', 'appointment', at - 5, {'近期过程': '约好入镜时问候'})
    calls = []
    class Model:
        def generate(self, request):
            calls.append(request)
            return ModelResponse(text=json.dumps(dict(route='speak', recipient='现场', expression='小周，你好。',
                                                      neutral_expression='你好，我是匠石。')), model='test')

    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s',
                                  jev=VoiceJEV(Model(), fallback_models=[]))
        voice.speech_active = lambda: case == 'talking'
        voice._direct_reply = AsyncMock()
        arrival = VisualArrival(process, 'stone', process.vision,
                                SimpleNamespace(active=SimpleNamespace(capture_id='cam', accepting=True)),
                                conversation=lambda: voice, busy=lambda: False, text_wakes=None)
        arrival._greeted_sessions.add('s')
        try:
            first = sample(store, at - (16 if case == 'old_baseline' else 2),
                           [] if case == 'empty_then_one' else [45])
            scope = store._brief_scope('stone', first['frame'])
            if case == 'different_stream':
                scope = dict(scope, field_stream='other')
            if case == 'incomplete':
                first['analysis'] = []
            arrival._last_live = first, scope, 'earlier'
            voice.wakeups.next_contact_allowed = voice.wakeups.clock() + 12
            tracks = {'empty': [], 'unchanged': [45], 'many': [54, 55]}.get(case, [54])
            now = sample(store, at, tracks, previous=first['frame'], ambiguous=True)
            await arrival.deliver(now, dict(observation_recorded=True, observation_only=True))
            batch = voice.wakeups.claim(only_contact=True)
            if case not in {'empty_then_one', 'other_track'}:
                assert not batch and not voice.wakeups.pending_contact()
                return
            assert len(batch) == 1 and batch[0].urgent
            assert '条件已成熟' not in batch[0].description
            assert '小周' not in batch[0].description
            envelope = voice._initiative_for_wakes(batch)
            voice.wake_batches[envelope.input_id] = (batch, (), envelope.speaker.object_id)
            await voice._respond_to_scene(envelope, voice.epoch)
            assert len(calls) == 1 and 'W1' in calls[0].input_text
            assert voice._direct_reply.await_args.args[:2] == ('你好，我是匠石。', 'scene:stone')
            assert not voice._watch_turns
            with process.situation._transaction() as db:
                watch, = field_watches.list_active(db, 'stone', 's')
                assert watch['status'] == field_watches.OPEN
            again = sample(store, at + 1, [54], previous=now['frame'])
            await arrival.deliver(again, dict(observation_recorded=True, observation_only=True))
            assert not voice.wakeups.pending_contact()
        finally:
            await voice.close()
    asyncio.run(run())


def test_repeated_note_does_not_hide_an_unseen_image_but_changed_terms_do(process):
    store = process.situation
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
        field_watches.apply_actions(db, 'stone', 's', [ACTION], now=100)
        field_watches.apply_actions(db, 'stone', 's', [
            dict(操作='更新', 编号='W1', 进展=ACTION['进展']), ACTION], now=104)
    calls = []
    def ask(prompt, *, material, response_schema):
        calls.append(material)
        return {'评估': [{'编号': 'W1', '状态': '继续留心', '进展': '', '原因': ''}]}
    def evaluate():
        field_watches.evaluate_watches(store, 'stone', 's', ask, field_summary={}, metas={}, now=106,
            batch={'E1': dict(source='慢看', text='有人入镜', captured=102)})
    evaluate()
    assert len(calls) == 1
    with store._transaction(write=True) as db:
        field_watches.apply_actions(db, 'stone', 's', [dict(操作='更新', 编号='W1', 触发条件='等对方先开口')], now=105)
    evaluate()
    assert len(calls) == 1


@pytest.mark.parametrize('case', [
    'same', 'pending', 'other_body', 'other_face', 'ambiguous', 'left', 'two',
    'gap', 'gesture', 'cancelled', 'cancel_at_play', 'left_at_play', 'unrelated', 'gesture_at_play',
    'same_image_new_person',
])
def test_only_public_greeting_survives_a_changed_view_with_the_same_listener(process, tmp_path, case):
    store = VisionStore(tmp_path / 'vision', VisionConfig(face_enabled=True))
    store.set_capture('stone', 'cam')
    port = FieldInbox(process.situation)
    port.sayhello = process.sayhello
    process.vision = SimpleNamespace(store=store, config=store.config, field_organizer=port)
    at = time() - 5
    with process.situation._transaction(write=True) as db:
        field_journal.initialize(db)
        field_watches.apply_actions(db, 'stone', 's', [ACTION], now=at - 5)
    port.submit('stone', 's', '对话', 'appointment', at - 5, {'近期过程': '约好入镜时问候'})
    first = sample(store, at - 1, [])
    view = sample(store, at, [54], previous=first['frame'])
    pending = []
    calls = []

    def cancel():
        with process.situation._transaction(write=True) as db:
            assert field_watches.resolve_watch(db, 'stone', 's', 1, now=at + 2)

    class Model:
        def generate(self, request):
            calls.append(request)
            if case == 'cancelled':
                cancel()
            if case in ('gap', 'pending'):
                frame = store.add_frame('stone', image('blue'), at + 1, 'phone', capture_id='cam')
                pending.append(frame)
            if case not in ('pending', 'gesture_at_play'):
                tracks = {'other_body': [80], 'left': [], 'two': [54, 55], 'same_image_new_person': [80]}.get(case, [54])
                sample(store, at + 2, tracks, previous=view['frame'],
                       color='gray' if case == 'same_image_new_person' else 'green',
                       face='F12' if case == 'other_face' else 'F11', ambiguous=case == 'ambiguous')
            words = '你好，你在挥手。' if case.startswith('gesture') else '你好，我是匠石。'
            return ModelResponse(text=json.dumps(dict(route='speak', recipient='现场', expression=words)),
                                 model='test')

    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s',
                                  jev=VoiceJEV(Model(), fallback_models=[]))
        voice.autonomous_worker.cancel()
        await asyncio.gather(voice.autonomous_worker, return_exceptions=True)
        voice._direct_reply = AsyncMock()
        arrival = VisualArrival(process, 'stone', process.vision,
                                SimpleNamespace(active=SimpleNamespace(capture_id='cam', accepting=True)),
                                conversation=lambda: voice, busy=lambda: False, text_wakes=None)
        arrival._greeted_sessions.add('s')
        arrival._last_live = first, store._brief_scope('stone', first['frame']), 'earlier'
        try:
            if case == 'unrelated':
                voice.wakeups.offer('visual_contact', 'other', '看向镜头', snapshot=view['id'], ttl=12)
            else:
                await arrival.deliver(view, dict(observation_recorded=True, observation_only=True))
            batch = voice.wakeups.claim(only_contact=True)
            assert batch and bool(batch[0].review_watch) == (case != 'unrelated')
            envelope = voice._initiative_for_wakes(batch)
            voice.wake_batches[envelope.input_id] = (batch, (), envelope.speaker.object_id)
            voice.turn_queue.put_nowait((envelope, voice.epoch))
            if case == 'pending':
                async with asyncio.timeout(3):
                    while not pending:
                        await asyncio.sleep(.01)
                frame, = pending
                await asyncio.sleep(.06)
                rows = [dict(row, frame=frame, observed_at=at + 1) for row in view['analysis']]
                store.add_evidence('stone', frame, rows)
            await asyncio.wait_for(voice.turn_queue.join(), 5)
            assert len(calls) == 1
            assert not voice.wakeups.pending_contact() and not voice.wake_batches
            if case == 'gesture_at_play':
                proof = voice._direct_reply.await_args.args[5]['visual_delivery_check']
                assert await voice._visual_review_still_current(proof)
                sample(store, at + 2, [54], color='green')
                assert not await voice._visual_review_still_current(proof)
                return
            assert not voice._watch_turns and not voice.previous_visual_review
            if case not in ('same', 'pending', 'cancel_at_play', 'left_at_play'):
                voice._direct_reply.assert_not_awaited()
                return
            args = voice._direct_reply.await_args.args
            assert args[:2] == ('你好，我是匠石。', 'scene:stone')
            proof = args[5]['visual_delivery_check']
            assert await voice._visual_review_still_current(proof)
            if case == 'cancel_at_play':
                cancel()
            elif case == 'left_at_play':
                sample(store, at + 3, [], color='red')
            assert bool(await voice._visual_review_still_current(proof)) == (case in ('same', 'pending'))
        finally:
            await voice.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['spoke', 'expired', 'stale'])
def test_final_visual_check_yields_to_the_user_and_records_no_undelivered_reply(process, case):
    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s')
        voice._record_direct_dialogue = AsyncMock()
        voice.emit = AsyncMock()
        clock = [0.]
        voice.wakeups.clock = lambda: clock[0]
        voice.wakeups.next_contact_allowed = 0
        opportunity = SimpleNamespace(source_kind='perception', form='instant')
        voice.wakeups.offer('visual_contact', 'new', '入镜', snapshot='a', ttl=10, opportunities=(opportunity,))
        batch = voice.wakeups.claim(only_contact=True)
        envelope = voice._initiative_for_wakes(batch)
        voice.wake_batches[envelope.input_id] = (batch, (), envelope.speaker.object_id)
        key = 'jev-' + envelope.input_id
        async def review(proof):
            if case == 'spoke':
                voice.speech_active = lambda: True
            if case == 'expired':
                clock[0] = 11.
            return case != 'stale'
        voice._visual_review_still_current = review
        try:
            call = dict(route='self_reply', source='visual_environment', passive_visual=True,
                        prompt_activity_id=key, visual_delivery_check=('test',))
            await voice._direct_reply('你好。', envelope.speaker.object_id, voice.epoch, envelope, (), call)
            assert voice.retired_turns[key] == dict(spoke='user_spoke_during_review',
                expired='visual_contact_expired', stale='visual_evidence_stale')[case]
            voice._record_direct_dialogue.assert_not_awaited()
            assert not any(call.args[0] == 'jev_reply' for call in voice.emit.await_args_list)
        finally:
            await voice.close()
    asyncio.run(run())
