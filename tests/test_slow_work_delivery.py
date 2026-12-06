import asyncio
from threading import Event

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
from jshi.models import ModelResponse, ResponseItem, ResponsePlan
from jshi.voice.slow_work import SlowWork
from tests.test_voice import FakeCloud, Model, process


def question(text, iid, target=''):
    return InputEnvelope('meeting', 'web_text', (InputPart('text', text),),
                         SpeakerEvidence('typed', 'lux-id', 'lux', 'recognized', 'user_selected'),
                         input_id=iid, voice_delivery=True,
                         jev_calls=({'ms':0, 'input_ids':[iid], 'work_target':target, 'situation_read_version':7},))


def test_consecutive_revisions_keep_the_original_and_bind_only_latest_version():
    registry = SlowWork()
    original = registry.open((0, 1), question('我们去哪天见的？', 'original'))
    assert original.card()['入口环境场版本'] == 7
    assert registry.begin_review(['a'])['W1']['问题和条件'] == '我们去哪天见的？'
    registry.begin_review(['b'])
    registry.settle(['a'], {'W1':'revise'})
    registry.settle(['b'], {'W1':'keep'})
    assert not registry.permits(original.key)
    registry.begin_review(['c'])
    registry.settle(['c'], {'W1':'revise'})
    assert registry.open((0,2), question('上周', 'a', 'W1')) is None
    revised = registry.open((0,3), question('再上一周', 'c', 'W1'))
    assert revised.ref == 'W1' and revised.version == 2
    assert '哪天见' in revised.question and '再上一周' in ' '.join(revised.corrections)
    assert registry.permits(revised.key)
    assert not registry.begin_review(['c'])
    assert registry.begin_review(['c'], force=True)['W1']['版本'] == 2


@pytest.mark.parametrize('decision', ['keep', 'hold', 'revise', 'end'])
@pytest.mark.parametrize('result_first', [True, False])
def test_old_result_and_review_commute_without_cancel_or_duplicate(process, decision, result_first):
    async def run():
        started, release = Event(), Event()
        class Controlled(Model):
            def generate(self, req):
                if req.purpose != 'subject_activity':
                    return super().generate(req)
                started.set()
                assert release.wait(4)
                return ModelResponse(model='test', response_plan=ResponsePlan('respond', items=(
                    ResponseItem('embodied', '点头'), ResponseItem('verbal', '这是旧答案。'))))
        process.cognition = Controlled()
        msgs = []
        async def send(message):
            msgs.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        async def result_done():
            release.set()
            await asyncio.wait_for(asyncio.shield(previous), 4)
            await asyncio.sleep(0)
        try:
            previous = asyncio.create_task(c._respond(question('上次见面做了什么？', 'first'), c.epoch))
            assert await asyncio.to_thread(started.wait, 4)
            cards = c.slow_work.begin_review(['new'])
            assert cards['W1']['为谁处理'] == 'lux'
            if result_first:
                await result_done()
                assert not any(m['type'] in ('reply','embodied','audio') for m in msgs)
            assert await c.settle_slow_work(['new'], {'W1':decision}, reason='新输入的依据')
            if not result_first:
                assert not previous.done()
                await result_done()
            if decision == 'hold':
                assert not any(m['type'] in ('reply','embodied','audio') for m in msgs)
                await c.flush_slow_work()
                resumed = c.slow_work.begin_review(['confirmed'])
                assert resumed['W1']['处置依据或接回条件'] == '新输入的依据'
                await c.settle_slow_work(['confirmed'], {'W1':'keep'})
                await c.flush_slow_work()
            expected = decision in ('keep','hold')
            assert [m['text'] for m in msgs if m['type']=='reply'] == (['这是旧答案。'] if expected else [])
            assert len([m for m in msgs if m['type']=='embodied']) == int(expected)
            assert c.epoch == 0
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


def test_revoke_only_old_playback_preserves_its_receipts_and_next_ref(process):
    async def run():
        msgs = []
        async def send(message):
            msgs.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('预约是明天吗？', 'a'))
            await c._start_plan((ResponseItem('verbal','明天。下午五点。'),), 'lux-id', c.epoch, key)
            delivery = c.delivery.current
            for segment,phase in [(0,'started'),(0,'completed'),(1,'started')]:
                await c.acknowledge({'reply_id':delivery.reply_id, 'segment':segment,'phase':phase})
            spoken = c.slow_work.begin_review(['b'])['W1']['已交付表达']
            assert spoken[0]['已播片段'] == [{'原话':'明天。', '受话人':[c._recipient_reference('lux-id')]}]
            await c.settle_slow_work(['b'], {'W1':'revise'})
            assert delivery.state == 'stopped' and work.partial == '下午五点。'
            await c.acknowledge({'reply_id':delivery.reply_id,'segment':1,'phase':'completed'})
            assert work.played == '明天。'
            await c._start_plan((ResponseItem('verbal','你说的是下周。'),), 'lux-id', c.epoch, 'jev-new')
            assert c.delivery.current.reply_id != delivery.reply_id
            assert [m['type'] for m in msgs].count('stop') == 1
            revised = c.slow_work.open((c.epoch,2), question('是下周', 'b', 'W1'))
            assert revised.played == '明天。' and revised.partial == '下午五点。'
        finally:
            await c.close()
    asyncio.run(run())


def test_retired_slow_call_finishes_without_creating_external_tool_work(process, monkeypatch):
    from jshi.models import ToolUseIntent

    async def run():
        started, release = Event(), Event()
        class ToolModel(Model):
            def generate(self, req):
                if req.purpose != 'subject_activity':
                    return super().generate(req)
                started.set()
                assert release.wait(4)
                return ModelResponse(model='test', text='我来处理。', tool_intent=ToolUseIntent(need='已被撤回的请求'))
        process.cognition = ToolModel()
        dispatched = []
        monkeypatch.setattr(process, '_intake_tool_if_requested', lambda *a, **kw: dispatched.append(a))
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            old = asyncio.create_task(c._respond(question('处理这个请求', 'first'), c.epoch))
            assert await asyncio.to_thread(started.wait, 4)
            c.slow_work.begin_review(['cancel'])
            await c.settle_slow_work(['cancel'], {'W1':'end'})
            assert not old.done()
            release.set()
            answer = await asyncio.wait_for(old, 4)
            assert answer.verbal_text() == '我来处理。'
            assert dispatched == []
            assert c.last_debug['activity_id']
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


def test_unrelated_flush_cannot_publish_before_review_owners_fast_reply(process):
    async def run():
        rows = []
        async def send(message):
            rows.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('上次在哪里？','long'))
            c.slow_work.begin_review(['new'])
            await c._start_plan((ResponseItem('verbal','旧答案'),), work.owner, c.epoch, key)
            await c.settle_slow_work(['new'], {'W1':'keep'}, defer_flush=True)
            await asyncio.create_task(c.flush_slow_work())
            assert not any(m['type']=='reply' for m in rows)
            await c._start_plan((ResponseItem('verbal','是的。'),), work.owner, c.epoch, 'jev-new')
            await c.flush_slow_work()
            assert [m['text'] for m in rows if m['type']=='reply'] == ['是的。']
            await c.tts_task
            await c.acknowledge({'reply_id':c.delivery.current.reply_id,'segment':0,'phase':'completed'})
            assert [m['text'] for m in rows if m['type']=='reply'] == ['是的。', '旧答案']
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('final_decision', ['keep','revise','end'])
def test_queued_revision_waits_for_earlier_version_reviews_without_occupying_main(process, final_decision):
    async def run():
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        c.turn_worker.cancel()
        await asyncio.gather(c.turn_worker, return_exceptions=True)
        try:
            old = c.slow_work.open((0,1), question('哪天去见面？', 'orig'))
            c.turn_sequence = 1
            c.slow_work.begin_review(['a'])
            await c.settle_slow_work(['a'], {'W1':'revise'}, reason='更改日期')
            revision = question('下周', 'a', 'W1')
            c.slow_work.begin_review(['b'])
            assert await c._respond(revision, c.epoch) is None
            assert c.waiting_revisions and c.turn_queue.empty()
            await c.settle_slow_work(['b'], {'W1':'hold'}, reason='等对方说完')
            assert c.turn_queue.empty()
            assert not process.cognition.requests
            c.slow_work.begin_review(['c'])
            await c.settle_slow_work(['c'], {'W1':final_decision})
            assert not c.waiting_revisions
            if final_decision == 'keep':
                queued, epoch = c.turn_queue.get_nowait()
                c.turn_queue.task_done()
                assert queued == revision and epoch == c.epoch
                # Running the actual replacement keeps its original audience and conditions.
                answer = await c._respond(queued, epoch)
                assert answer and not c.slow_work.permits(old.key)
                updated = c.slow_work.current['W1']
                assert updated.version == 2 and updated.owner == old.owner
                assert updated.card()['上次处置'] == 'revise'
                assert '下周' in ' '.join(updated.corrections)
            else:
                assert c.turn_queue.empty()
        finally:
            await c.close()
    asyncio.run(run())


def test_older_asr_judgment_cannot_consume_corrected_words_review():
    registry = SlowWork()
    work = registry.open((0,1), question('看的是哪一周？', 'first'))
    registry.begin_review(['same-audio'])
    old = registry.ticket(['same-audio'])
    registry.begin_review(['same-audio'], force=True)
    new = registry.ticket(['same-audio'])
    assert old != new
    assert registry.settle(['same-audio'], {'W1':'keep'}, ticket=old) == ([], False)
    assert not registry.permits(work.key)
    assert 'W1' in registry.material(['same-audio'])
    registry.settle(['same-audio'], {'W1':'revise'}, ticket=new)
    assert work.disposition == 'revise'


def test_requeued_visual_revision_keeps_exact_wake_and_frame_proof(process, monkeypatch):
    from dataclasses import replace

    async def run():
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        c.turn_worker.cancel()
        await asyncio.gather(c.turn_worker, return_exceptions=True)
        checked = []
        async def valid(proof):
            checked.append(proof)
            return True
        monkeypatch.setattr(c, '_visual_review_still_current', valid)
        try:
            c.slow_work.open((0,1), question('手里拿着什么？', 'orig'))
            c.turn_sequence = 1
            c.slow_work.begin_review(['frame-change'])
            await c.settle_slow_work(['frame-change'], {'W1':'revise'})
            visual = replace(question('镜头里的人举起物品', 'frame-change', 'W1'),
                             source='initiative', visual_snapshot_id='sample-2')
            proof = ('sample-2', 'sample-1', 'frame-2', 4)
            owned = ((), (), visual.speaker.object_id)
            c.wake_batches[visual.input_id] = owned
            c.visual_handoffs[visual.input_id] = visual, proof
            c.slow_work.begin_review(['new-speech'])
            assert await c._respond(visual, c.epoch) is None
            assert visual.input_id not in c.wake_batches
            assert visual.input_id not in c.visual_handoffs
            await c.settle_slow_work(['new-speech'], {'W1':'keep'})
            queued, epoch = c.turn_queue.get_nowait()
            c.turn_queue.task_done()
            assert c.wake_batches[visual.input_id] is owned
            handled, _, reviewed = await c._respond_to_scene(queued, epoch)
            assert not handled and reviewed is visual and checked == [proof, proof]
        finally:
            await c.close()
    asyncio.run(run())
