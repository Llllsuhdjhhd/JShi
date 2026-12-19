"""Continuing a conditional request and handing speech between fast and slow paths."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance
from jshi.models import ModelResponse, ResponseItem
from jshi.models.prompt import build_user
from jshi.voice.delivery import Delivery
from jshi.voice.jev import VoiceJEV
from jshi.voice.wait_ack import interrupted_context, remaining_speech
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('revision', [True, False])
def test_model_decides_whether_next_fragment_revises_a_condition(revision):
    follow = '你快速跟我打个招呼。' if revision else '另外，现在几点了？'
    first = entry(front=preparation(), work_updates={'W1': 'revise' if revision else 'keep'},
                  work_target='W1' if revision else '', work_links={}, work_coverage={})
    model = Model([first])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [dict(n=1, text=follow, who='P1', source='voice')], [],
        {'state': 'thinking', 'interaction_origin': {'basis':'明确接话'}, 'slow_work': {'W1': {'版本': 1, '问题和条件': '我先走开，回来你看一下。'}}})
    assert not result.model_error and result.route == 'main', result
    assert result.work_target == first['work_target']
    assert len(model.requests) == 1
    req = model.requests[0]
    assert '回来你看一下' in req.input_text and follow in req.input_text
    assert '先说时机再说动作' in req.system_extra and 'waiting_reply 留空' in req.system_extra


def test_revised_request_keeps_condition_in_actual_main_prompt(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            c.turn_sequence = 1
            c.slow_work.open((c.epoch, 1), question('我先走开，回来你看一下。', 'original'))
            c.slow_work.begin_review(['follow'])
            await c.settle_slow_work(['follow'], {'W1': 'revise'}, reason='补充回来时要做的事')
            await c._respond(question('你快速跟我打个招呼。', 'follow', 'W1'), c.epoch)
            request = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
            body = build_user(request)
            assert '我先走开，回来你看一下。' in body and '你快速跟我打个招呼。' in body
            assert '保留前句的执行条件，条件未到只确认约定' in body
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('prior_done', [False, True])
def test_formal_opening_uses_same_turn_playback_receipts(process, prior_done):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            e = question('重新看到我时再打招呼。', 'one')
            e = replace(e, source='voice', current_utterances=(SceneUtterance(e.text,e.speaker,0,1000,input_id='one'),))
            call = e.jev_calls[0]
            call.update(waiting_reply='明白了，走开再回来。', waiting_ack_started=True, waiting_ack_key='ack-one')
            c.reply_input_ids['ack-one'] = ['one']
            c.voice_timings['ack-one'] = (0, {'route':'waiting_ack'})
            await c._start_plan((ResponseItem('verbal', call['waiting_reply'], ('lux-id',)),),
                                'lux-id', c.epoch, 'ack-one')
            d = c.delivery.current
            if c.tts_task:
                await c.tts_task
            async def complete():
                for phase in ('started','completed'):
                    await c.acknowledge({'reply_id':d.reply_id,'segment':0,'phase':phase})
            if prior_done:
                await complete()
            model = process.cognition
            model.generate = lambda req: (model.requests.append(req) or ModelResponse(
                text='明白了。等你重新入镜我再打招呼。', model='test'))
            await c._respond(e, c.epoch)
            await asyncio.sleep(0)
            body = build_user(next(r for r in model.requests if r.purpose=='subject_activity'))
            assert '直接从下一层意思说起' in body and call['waiting_reply'] in body
            assert ('【本轮过渡语】已确认播完' in body) == prior_done
            if not prior_done:
                assert c.delivery.current is d
                await complete()
            assert c.delivery.current.texts == ('等你重新入镜我再打招呼。',)
            assert c.dialogue.state['replies'][-1]['texts'] == list(c.delivery.current.texts)
        finally:
            await c.close()
    asyncio.run(run())


def test_only_completed_segments_can_be_suppressed():
    d = Delivery('r','p',('收到。', '原句未播完。', '这一段还没播。'), completed={0}, current=1)
    note = interrupted_context(d.snapshot())
    assert '已确认播完"收到。"' in note and '未确认播完"原句未播完。"' in note
    assert '这一段还没播' not in note
    assert remaining_speech('收到。原句未播完。', d.snapshot()['played_text']) == '原句未播完。'
    assert remaining_speech('收到？新的内容。', '收到。') == '收到？新的内容。'
    assert remaining_speech('明白了。新条件。','明白了，旧条件。') == '明白了。新条件。'
    assert remaining_speech('……？！', '收到。') == '……？！'


def test_old_name_does_not_authorize_new_greeting():
    material = {'受话对象依据': {}, '在场人物证据': [], '本帧识脸':'该帧识脸结果为零张脸，未确认人物',
                '近期交谈和交付':'匠石（已播）：陆信，回来啦？', '可用屏幕动作': []}
    material['关注线索'] = '【留心事项条件已成熟】{"留心编号":"W12"}'
    model = Model([dict(route='speak', recipient='现场', expression='陆信，你回来啦！'),
                   dict(route='speak', recipient='现场', expression='你好！')])
    gate = VoiceJEV(model, fallback_models=[])
    gate._scene_address_names = {'陆信'}
    assert gate.visual_response('stone', material).mode == 'wait'
    assert '须先见离开' in model.requests[0].system_extra
    assert '【留心事项待复核】' in model.requests[0].input_text and 'W12' in model.requests[0].input_text
    assert '条件已成熟' not in model.requests[0].input_text
    assert material['关注线索'].startswith('【留心事项条件已成熟】')
    assert gate.visual_response('stone', material).verbal_text() == '你好！'


def test_visual_review_distinguishes_missing_and_returning_person(process, tmp_path):
    from time import time
    from types import SimpleNamespace
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.vision import VisionConfig, VisionStore
    from tests.test_vision import image

    async def run():
        cfg = VisionConfig()
        store = VisionStore(tmp_path / 'vision', cfg)
        process.vision = SimpleNamespace(store=store, config=cfg)
        store.set_capture('stone', 'phone')
        frame = store.add_frame('stone', image(), time(), 'phone', capture_id='phone')
        snap = store.publish('stone', frame, '室内。', model='test')
        e = InputEnvelope('s', 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=snap['id'])
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            c.visual_address_names.add('陆信')
            for change, expected in [(None, None), ('not_detected', '连续未检出人，未观察到重新入镜'),
                                     ('detected', '连续未检出人后重新检测到人，身份另核')]:
                sample = dict(snap, field={'presence_change': change})
                material, *_ = await c._scene_material(e, process.vision, sample)
                assert material.get('触发观察的人物变化') == expected
                assert not material['受话对象依据'] and '陆信' not in str(material)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('played', ['started', 'completed', 'queued'])
def test_speculative_reply_handoff_through_voice_queue(process, played):
    from threading import Event
    import json
    from jshi.voice.contracts import Transcript
    from tests.test_jev_split_modes import main_preparation

    release = Event()

    class Gate(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            yield '{"front":{"route":"self_reply","reply":"我来看看。",'
            assert release.wait(4)
            # The missing need for recall is discovered after the spoken field closes.
            prep = preparation(route='self_reply', reply='我来看看。', recall_memory=True,
                               recall_query='之前的约定')
            yield json.dumps({k:v for k,v in prep.items() if k not in ('reply','route')})[1:] + ','
            rest = entry(control='keep', items=[dict(i=1, person='unknown', certainty='unknown', why='无实名依据')])
            yield json.dumps(rest)[1:]

    async def run():
        gate = Gate([main_preparation(waiting_reply='稍等。')])
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), input_pause_s=.01,
                              jev=VoiceJEV(gate, mode='split', fallback_models=[]))
        turns = []
        c.enqueue_turn = turns.append
        c._record_direct_dialogue = AsyncMock()
        try:
            await c.accept(Transcript('匠石，之前呢？', 'A', 0, 1200, True, input_id='spec'))
            for _ in range(150):
                if c.delivery.current:
                    break
                await asyncio.sleep(.01)
            d = c.delivery.current
            assert d and d.texts == ('我来看看。',)
            if c.tts_task:
                await c.tts_task
            if played != 'queued':
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='started'))
            if played == 'completed':
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='completed'))
            release.set()
            await asyncio.wait_for(c.queue.join(), 4)
            c._record_direct_dialogue.assert_not_awaited()
            assert len(turns) == 1
            call = turns[0].jev_calls[0]
            assert call['route'] == 'main'
            assert bool(call.get('early_interrupted')) == (played != 'queued')
            if played != 'queued':
                assert not call['waiting_reply']
                await c._respond(turns[0], c.epoch)
                body = build_user(next(r for r in process.cognition.requests if r.purpose=='subject_activity'))
                assert '本轮抢播交接' in body and '本轮过渡语' not in body
                assert ('已确认播完"我来看看。"' in body) == (played=='completed')
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


def test_full_plan_supersedes_first_sentence_during_face_check(process):
    from types import SimpleNamespace

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        waiting, resume = asyncio.Event(), asyncio.Event()
        try:
            e = question('你好。', 'one')
            key = (c.epoch, 1)
            c.slow_work.open(key, e)
            turn = SimpleNamespace(envelope=e, turn_key=key, epoch=c.epoch, verbal_claim='你好。')

            async def check(spoken, *args, still_current):
                if spoken == '你好。':
                    waiting.set()
                    await resume.wait()
                    assert not still_current()

            c._prepare_spoken_face_question = check
            early = asyncio.create_task(c._begin_early_main(turn, '你好。'))
            await asyncio.wait_for(waiting.wait(), 1)
            turn.emitted = True
            full = (ResponseItem('verbal', '你好。'), ResponseItem('verbal', '怎么称呼你？'))
            await c._start_main_verbal(turn, full)
            resume.set()
            await early
            assert c.delivery.current.texts == ('你好。', '怎么称呼你？')
            assert not c.pending_plans
        finally:
            resume.set()
            await c.close()
    asyncio.run(run())


def test_finished_ack_allows_streaming_main_reply_before_plan_is_ready(process):
    from types import SimpleNamespace

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            e = question('结果呢？', 'one')
            key = (c.epoch, 1)
            c.slow_work.open(key, e)
            c.reply_input_ids[key] = ['one']
            ack = 'ack-one'
            c.reply_input_ids[ack] = ['one']
            c.slow_ack_owners[ack] = key
            c.voice_timings[ack] = (0, {'route': 'waiting_ack'})
            await c._start_plan((ResponseItem('verbal', '明白了，稍等。', ('lux-id',)),),
                                'lux-id', c.epoch, ack)
            d = c.delivery.current
            if c.tts_task:
                await c.tts_task
            for phase in ('started', 'completed'):
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase=phase))
            full = '明白了。已经查到了。'
            turn = SimpleNamespace(envelope=e, turn_key=key, epoch=c.epoch, verbal_claim=full)
            await c._begin_early_main(turn, full)
            early = c.delivery.current
            assert early is not d and early.texts == ('已经查到了。',)
            await c._start_main_verbal(turn, (ResponseItem('verbal', full, ('lux-id',)),))
            assert c.delivery.current is early and not c.pending_plans
        finally:
            await c.close()
    asyncio.run(run())
