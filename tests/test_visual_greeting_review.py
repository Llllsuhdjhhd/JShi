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


def sample(store, at, tracks, *, previous='', ambiguous=False):
    frame = store.add_frame('stone', image('gray'), at, 'phone', capture_id='cam')
    bodies = [dict(track=i, **{'class': 'person'}) for i in tracks]
    faces = [dict(track=i, face='F11', object_id='', ambiguous=ambiguous) for i in tracks]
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
