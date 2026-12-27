"""Integration checks for recipient-, content-, and version-specific delivery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation, create_app
from jshi.app.voice_receipts import WatchRefs, visual_recipient_ids
from jshi.models import ModelResponse, ResponseItem
from jshi.sayhello import OpportunityState, SayHelloCoordinator
from jshi.situation import field_journal, field_watches
from jshi.situation.environment import FieldInbox
from jshi.situation.store import SituationStore
from jshi.voice.config import VoiceConfig
from jshi.voice.delivery import DeliveryTracker
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model
from tests.test_tool_notifications import failed_task
from tests.test_voice import FakeCloud, process


def test_per_segment_target_and_version_guards(tmp_path):
    coordinator = SayHelloCoordinator(tmp_path / 'sayhello.db')
    a = coordinator.register_watch_opportunity('s', watch_id=1, revision=2, goal='带伞', target_object_id='a')
    b = coordinator.register_watch_opportunity('s', watch_id=2, goal='关窗', target_object_id='b')
    other = coordinator.register_watch_opportunity('another', watch_id=2, goal='关窗')
    items = (ResponseItem('verbal', '带伞。', ('a',), (a.opportunity_id,)),
             ResponseItem('verbal', '关窗。', ('a',), (b.opportunity_id, other.opportunity_id)),
             ResponseItem('verbal', '再见。', ('b',)))
    tracker = DeliveryTracker()
    d = tracker.begin('', 'a', items=items)
    assert coordinator.bind_turn_delivery('s', 'old', items, watch_refs={1: 1}) == 0
    assert coordinator.bind_turn_delivery('s', d.reply_id, items, watch_refs={1: 2, 2: 1}) == 2
    tracker.generated(d.reply_id)
    for i in range(3):
        tracker.acknowledge(d.reply_id, i, 'completed')
    results = coordinator.settle_delivery(d.reply_id, d.receipt(), actual_target_ids=('a', 'b'))
    by_id = {item.opportunity_id: item for item in results.items}
    assert by_id[a.opportunity_id].played_text == '带伞。'
    assert by_id[b.opportunity_id].reason == 'target_mismatch'
    assert coordinator.registry.get(other.opportunity_id).state == OpportunityState.ELIGIBLE


@pytest.fixture
def watches(process, tmp_path, monkeypatch):
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    port = FieldInbox(store)
    port.sayhello = process.sayhello
    monkeypatch.setattr(process, 'vision', SimpleNamespace(field_organizer=port))
    return port


def status(port):
    with port.store._transaction() as db:
        return [tuple(row) for row in db.execute('select status,delivery_id from field_watches order by id')]


@pytest.mark.parametrize('goal, words, done', [
    ('向他问好', '欢迎回来。', True),
    ('问好', '先这样。', False),
    ('核对搬来的电脑', '欢迎回来。', False),
])
def test_return_greeting_receipt_matches_only_the_declared_watch(process, watches, goal, words, done):
    from jshi.app.voice_receipts import settle_speech
    watches.apply_watches('stone', 's', [{'操作': '新增', '要做的事': goal, '触发条件': '复见'}])
    refs = WatchRefs({1: 1}, [{'操作': '兑现', '编号': 'W1'}], port=watches)
    tracker = DeliveryTracker()
    delivery = tracker.begin(words, 'lux-id')
    rid = delivery.reply_id
    assert watches.reserve_watch_speech('stone', 's', refs, rid)
    tracker.generated(rid)
    tracker.acknowledge(rid, 0, 'completed')
    settle_speech(process, process.sayhello, 'stone', 's', delivery.receipt(), refs)
    assert status(watches) == ([(field_watches.DONE, rid)] if done else [(field_watches.OPEN, '')])


def _existing_watch(process, session):
    from time import time
    with process.situation._transaction(write=True) as db:
        field_journal.initialize(db)
    port = FieldInbox(process.situation)
    port.sayhello = process.sayhello
    port.submit('stone', session, '对话', 'unit-input', time(), {'近期过程': '已登记约定'})
    port.apply_watches('stone', session, [
        {'操作': '新增', '对象': 'lux-id', '要做的事': '提醒带伞', '触发条件': '回来'}])
    return port


@pytest.mark.parametrize('quick', [True, False])
@pytest.mark.parametrize('revised', [True, False])
def test_text_commitment_waits_for_display_with_camera_off(process, quick, revised):
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.voice.jev import BatchDecision

    async def run():
        port = _existing_watch(process, 'web-text')
        words = '别忘了带伞。'
        actions = ({'操作': '兑现', '编号': 'W1'},)
        judge = VoiceJEV(None)
        if quick:
            judge.mode = 'split'
            judge.decide_envelope = lambda *a, **kw: BatchDecision(
                judged=True, route='self_reply', direct_reply=words, control='keep',
                interaction='direct', watch_updates=actions)
        else:
            process.cognition.generate = lambda req: ModelResponse(model='test', text=words, watch_updates=actions)
        async with TestClient(TestServer(create_app(process, 'stone', VoiceConfig(''), jev=judge))) as client:
            headers = {'Origin': str(client.make_url('/')).rstrip('/')}
            result = await client.post('/text-input', json=dict(object_id='lux-id', text='你好'), headers=headers)
            data = await result.json()
            assert data['reply'] == words
            assert data['activity_id'].startswith('jev-') == quick
            assert status(port) == [(field_watches.OPEN, '')]
            if revised:
                port.apply_watches('stone', 'web-text', [
                    {'操作': '更新', '编号': 'W1', '要做的事': '提醒带钥匙'}])
            body = dict(text=words, activity_id=data['activity_id'])
            response = await client.post('/question-displayed', json=body, headers=headers)
            assert response.status == 204
            assert status(port) == ([(field_watches.OPEN, '')] if revised else [(field_watches.DONE, data['activity_id'])])
    asyncio.run(run())


@pytest.mark.parametrize('early', [True, False])
def test_main_commitment_before_or_after_audio_completion(process, early):
    from dataclasses import replace
    from jshi.core.envelope import SpeakerEvidence
    from jshi.core.envelope_sources import typed_envelope

    async def run():
        port = _existing_watch(process, 's')
        actions = ({'操作': '兑现', '编号': 'W1'},)
        process.cognition.generate = lambda req: ModelResponse(model='test', text='别忘了带伞。', watch_updates=actions)
        speaker = SpeakerEvidence('t', 'lux-id', 'lux', 'recognized', 'user_selected')
        envelope = replace(typed_envelope('s', '你好', speaker), voice_delivery=True)
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s')
        finish = voice._finish_turn

        async def after_audio(turn, result, response, selected, plan_ready):
            if not turn.emitted:
                plan_ready(response.response_plan)
            await asyncio.sleep(0)
            await voice.tts_task
            rid = voice.delivery.current.reply_id
            await voice.acknowledge(dict(reply_id=rid, segment=0, phase='completed'))
            assert status(port) == [(field_watches.OPEN, '')]
            return await finish(turn, result, response, selected, plan_ready)

        if early:
            voice._finish_turn = after_audio
        try:
            await voice._respond(envelope, voice.epoch)
            if not early:
                await voice.tts_task
                assert status(port)[0][0] == field_watches.OPEN
                await voice.acknowledge(dict(reply_id=voice.delivery.current.reply_id, segment=0, phase='completed'))
            await asyncio.gather(*voice.background_tasks)
            assert status(port) == [(field_watches.DONE, voice.delivery.current.reply_id)]
        finally:
            await voice.close()
    asyncio.run(run())


@pytest.mark.parametrize('recipient,explicit,done', [('F1', True, True), ('现场', True, False), ('F1', False, False)])
def test_visual_action_requires_both_current_recipient_and_fulfillment(process, watches, recipient, explicit, done):
    watches.apply_watches('stone', 's', [{'操作': '新增', '对象': 'lux', '要做的事': '提醒带伞', '触发条件': '回来'}])
    sample = dict(frame='frame', captured=11, analysis=[
        dict(module='face', frame='frame', observed_at=11, status='completed',
             result=dict(faces=[dict(face='F1', identity_status='confirmed', object_id='lux-id')]))])
    material = {'受话对象依据': {'F1': 'lux'}, '可用屏幕动作': [],
                '环境场与本轮依据': {'本轮可引用材料': ['V1'], '当前环境场': {'未解疑问': {}, '当前留心事项': {'W1': {}}}}}
    gate = VoiceJEV(Model([{'route': 'speak', 'recipient': recipient, 'expression': '别忘了带伞。' if explicit else '你好。',
                            '留心': [{'操作': '兑现', '编号': 'W1'}] if explicit else []}]), fallback_models=[])
    gate._scene_recipient_ids = visual_recipient_ids(sample, material)
    changes = []
    gate._review_situation = changes.append
    plan = gate.visual_response('stone', material)
    assert plan and changes
    cue = '【留心事项条件已成熟】{"留心编号":"W1","条件版本":1}'
    _, refs = field_watches.speech_actions(changes[-1][3], {}, cue)

    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s')
        try:
            voice._watch_turns['jev'] = WatchRefs(refs, changes[-1][3])
            await voice._start_plan(plan.items, 'scene:stone', voice.epoch, 'jev')
            await voice.tts_task
            rid = voice.delivery.current.reply_id
            assert status(watches) == [(field_watches.OPEN, rid)]
            await voice.acknowledge(dict(reply_id=rid, segment=0, phase='completed'))
            assert status(watches) == ([(field_watches.DONE, rid)] if done else [(field_watches.OPEN, '')])
        finally:
            await voice.close()
    asyncio.run(run())


def test_interrupted_real_speech_settles_only_the_first_watch(process, watches):
    watches.apply_watches('stone', 's', [
        {'操作': '新增', '要做的事': goal, '触发条件': '回来'} for goal in ['请拿钥匙', '请关窗']])

    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), session_id='s')
        try:
            voice._watch_turns['jev'] = WatchRefs({1: 1, 2: 1})
            await voice._start_plan((ResponseItem('verbal', '请拿钥匙。请关窗。', ('lux-id',)),),
                                    'lux-id', voice.epoch, 'jev')
            await voice.tts_task
            rid = voice.delivery.current.reply_id
            await voice.acknowledge(dict(reply_id=rid, segment=0, phase='completed'))
            await voice.acknowledge(dict(reply_id=rid, segment=1, phase='started'))
            await voice.apply_reviewed_playback(rid, 'stop')
            await asyncio.gather(*voice.background_tasks)
            assert status(watches) == [(field_watches.DONE, rid), (field_watches.OPEN, '')]
            opp = process.sayhello.registry.get('watch:stone:W2')
            assert opp.state == OpportunityState.WAITING_EVIDENCE
            assert opp.defer_reason == 'partial_playback_interrupted'
        finally:
            await voice.close()
    asyncio.run(run())


@pytest.mark.parametrize('with_evidence', [True, False])
def test_tool_page_only_confirms_the_displayed_result(process, with_evidence):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        task_id = failed_task(process)
        words = '任务超时，没有执行。' if with_evidence else '你好。'
        process.cognition.generate = lambda request: ModelResponse(model='test', text=words,
            tool_handling=({'task_id': 'T1', 'disposition': 'answered', 'evidence': '任务超时，没有执行。'},))
        def pending():
            return process.tool_service.work_index.pending_notices('stone', 'lux-id')
        async with TestClient(TestServer(create_app(process, 'stone', VoiceConfig(''), jev=VoiceJEV(None)))) as client:
            headers = {'Origin': str(client.make_url('/')).rstrip('/')}
            result = await client.post('/tool-results', json={'object_id': 'lux-id'}, headers=headers)
            data = await result.json()
            assert data['reply'] == words and pending()
            body = dict(text=words, activity_id=data['activity_id'])
            for bad in [dict(text='错了'), dict(object_id='another'), dict(activity_id='other')]:
                await client.post('/question-displayed', json={**body, **bad}, headers=headers)
                assert pending()
            for _ in range(2):
                response = await client.post('/question-displayed', json=body, headers=headers)
                assert response.status == 204 and bool(pending()) != with_evidence
            if with_evidence:
                opp = process.sayhello.registry.get('tool:stone:' + task_id)
                assert opp.state == OpportunityState.RESOLVED
    asyncio.run(run())


def test_later_tool_result_cannot_be_confirmed_by_an_earlier_model_request(process):
    from jshi.app.voice_receipts import ToolDelivery
    from jshi.core.envelope import SpeakerEvidence
    from jshi.core.envelope_sources import tool_envelope
    from jshi.models.prompt import build_user
    from jshi.tool import ToolFeedback, ToolResult

    service = process.tool_service
    store = service.hang_store
    task = store.create(subject_id='stone', object_id='lux-id', need='查询房间', command='lookup')
    task_id = task.task_id
    old = store.set_wrap(task_id, visible=True, summary='还有余房。')
    previous_version = SayHelloCoordinator.tool_result_version(old)

    def answer(request):
        assert 'tool_versions' not in build_user(request)
        assert not hasattr(request, 'tool_versions')
        service.work_index.create(task_id, 'stone', 'lux-id', task.need)
        service.work_index.bind(task_id, task_id)
        service.work_index.notice(task_id, task_id, 'result')
        assert store.append_feedback(task_id, (ToolFeedback(result=ToolResult(summary='已经订满。')),))
        store.set_wrap(task_id, visible=True, summary='已经订满。', terminal=True)
        return ModelResponse(model='test', text='还有余房。',
            tool_handling=({'task_id': 'T1', 'disposition': 'answered', 'evidence': '还有余房。'},))

    process.cognition.generate = answer
    recipient = SpeakerEvidence('recipient', 'lux-id', 'lux', 'recognized', 'tool_recipient')
    envelope = tool_envelope('voice', recipient, (task_id,), voice_delivery=True)
    result = process.experience_tool_results('stone', 'lux-id', (task_id,), envelope=envelope)
    pending = ToolDelivery.for_response('lux-id', process.last_model_response, result)
    assert pending.versions[task_id] == previous_version
    assert pending.handling[0]['task_id'] == task_id
    tracker = DeliveryTracker()
    reply = tracker.begin('还有余房。', 'lux-id')
    tracker.generated(reply.reply_id)
    tracker.acknowledge(reply.reply_id, 0, 'completed')
    pending.settle(service, process.sayhello, 'stone', reply.receipt())
    assert service.work_index.pending_notices('stone', 'lux-id')
    opp = process.sayhello.registry.get('tool:stone:' + task_id)
    assert opp.source_version > previous_version and opp.state == OpportunityState.ELIGIBLE
