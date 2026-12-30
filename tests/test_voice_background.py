"""Isolated scene journals and a fake MLX writer. No models or cameras needed."""
import asyncio
from types import SimpleNamespace

import pytest

from jshi.app import voice_background as background
from jshi.app.voice import VoiceConversation
from jshi.models.base import MemoryRatings, ModelResponse, ResponsePlan
from tests.test_played_scene_batch import play, send, writer_for
from tests.test_voice import FakeCloud, process


async def waiting(c):
    async with asyncio.timeout(2):
        while not c.write_queue.empty() or not c._scene_write_active:
            await asyncio.sleep(.005)


def stage_turn(c, text):
    c.process.experience('stone', text, object_ref='lux', defer_write=True)
    c.write_queue.put_nowait(c.process.take_deferred_write())


def test_write_yields_to_camera_and_voice_then_combines_receipts_with_turn(process, monkeypatch):
    writer = writer_for(process)
    monkeypatch.setattr(background, 'POLL_S', .005)

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.speech_active = lambda: True
            stage_turn(c, '昨晚那场雨。')
            await waiting(c)
            assert '昨晚那场雨' in process.pending_scene.render('stone')
            assert background.reflection_busy(c)
            d = c.delivery.begin('我记得。雨下得很大。', 'lux-id')
            c.delivery.generated(d.reply_id)
            await play(c, d, 0)
            await play(c, d, 1)
            await waiting(c)
            pending = process.pending_scene.snapshot('stone')
            assert [r['id'] for r in pending[-2:]] == [f'played:{d.reply_id}:{n}' for n in (0, 1)]
            assert not writer.requests
            with monkeypatch.context() as patch:
                vision = SimpleNamespace(online_future=asyncio.get_running_loop().create_future())
                patch.setattr(process, 'vision', vision)
                c.speech_active = lambda: False
                await asyncio.sleep(.03)
                assert not writer.requests and background.reflection_busy(c)
                vision.online_future.set_result(None)
            await asyncio.wait_for(c.write_queue.join(), 2)
            assert len(writer.requests) == 1
            assert not process.pending_scene.snapshot('stone')
            assert not background.reflection_busy(c)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('reason', ['correction', 'watch', 'unsaid', 'person', 'close', 'deadline'])
def test_busy_writer_drains_on_priority_close_or_original_deadline(process, monkeypatch, reason):
    writer = writer_for(process)
    monkeypatch.setattr(background, 'POLL_S', .005)
    now = [100.]
    monkeypatch.setattr(background, 'monotonic', lambda: now[0])

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.speech_active = lambda: True
            stage_turn(c, '我想问件事。')
            await waiting(c)
            now[0] += background.MAX_WRITE_DELAY_S - 1
            if reason == 'close':
                await asyncio.wait_for(c.close(), 2)
            elif reason == 'person':
                process.pending_scene.append_updates('stone', 'person-revision:1', [{
                    'scope': '本句说话人', 'understanding': '说话人是小王', 'basis': '用户亲自指认'}])
                c.write_queue.put_nowait(lambda: process._flush_pending_scene('stone'))
            else:
                if reason != 'deadline':
                    response = {
                        'correction': ModelResponse(model='stub', memory_ratings=MemoryRatings(previous_correction='改在周六')),
                        'watch': ModelResponse(model='stub', watch_updates=({'action': 'add'},)),
                        'unsaid': ModelResponse(model='stub', response_plan=ResponsePlan('think', unsaid='下次接着谈')),
                    }[reason]
                    monkeypatch.setattr(process.cognition, 'generate', lambda request: response)
                stage_turn(c, '改在周六。')
                if reason == 'deadline':
                    await waiting(c)
                    assert not writer.requests
                    now[0] += 1
            await asyncio.wait_for(c.write_queue.join(), 2)
            assert len(writer.requests) == 1
            assert not process.pending_scene.snapshot('stone')
        finally:
            await c.close()
    asyncio.run(run())


def test_recent_visual_work_holds_reflection_only_until_idle(process, monkeypatch):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            now = [100.]
            monkeypatch.setattr(background, 'monotonic', lambda: now[0])
            worker = process.reflection_executor
            with monkeypatch.context() as patch:
                patch.setattr(process, 'vision', SimpleNamespace(brief_worker=SimpleNamespace(last_arrival=now[0])))
                assert worker._host_busy('stone', worker._stop)
                now[0] += background.VISION_QUIET_S + 1
                assert not worker._host_busy('stone', worker._stop)
                c.speech_active = lambda: True
                assert worker._host_busy('stone', worker._stop)
        finally:
            await c.close()
    asyncio.run(run())
