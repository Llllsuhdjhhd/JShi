"""Playback facts stay synchronous while local scene rewrites can share one wakeup."""
import asyncio
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ModelResponse
from tests.test_voice import FakeCloud, Model, process


async def send(message):
    pass


def writer_for(process, protocol='mlx'):
    class Writer(Model):
        _skill = SimpleNamespace(_model=SimpleNamespace(chain=(SimpleNamespace(service={'protocol': protocol}),)))

        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(model='test', rewritten_context='本次已记录。')

    process.write_zone = writer = Writer()
    process.style_packs.set('stone', 'wood')
    process.experience('stone', '你知道我在哪吗？', object_ref='lux')
    assert len(writer.requests) == 1
    writer.requests.clear()
    return writer


async def play(c, d, n):
    for phase in ('started', 'completed'):
        await c.acknowledge({'reply_id': d.reply_id, 'segment': n, 'phase': phase})


def test_local_writer_batches_only_ack_wakeups_and_keeps_every_fact(process):
    writer = writer_for(process)

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            d = c.delivery.begin('第一句。第二句。第三句。', 'lux-id')
            c.delivery.generated(d.reply_id)
            await play(c, d, 0)
            first = c._pending_played_write
            await play(c, d, 1)
            assert c._pending_played_write is first and not writer.requests
            assert [r['text'] for r in c.played_history] == list(d.texts[:2])
            pending = process.pending_scene.snapshot('stone')
            assert [row['id'] for row in pending] == [f'played:{d.reply_id}:{n}' for n in (0, 1)]
            recorded = process.activity_ledger.list_experiences('stone')
            assert [r.text_raw for r in recorded if (r.state_delta or {}).get('voice_reply_id') == d.reply_id] == list(d.texts[:2])
            await play(c, d, 2)
            await asyncio.wait_for(c.write_queue.join(), 2)
            assert c._pending_played_write is None and first[1].cancelled()
            assert len(writer.requests) == 1 and not process.pending_scene.snapshot('stone')
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('boundary', ['stop', 'failure', 'close', 'timeout', 'remote'])
def test_interrupted_or_unfinished_ack_batch_is_drained(process, monkeypatch, boundary):
    writer = writer_for(process, 'chat' if boundary == 'remote' else 'mlx')
    if boundary == 'timeout':
        monkeypatch.setattr('jshi.app.voice.PLAYED_SCENE_BATCH_S', 0.02)

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            d = c.delivery.begin('我看到电脑。还有一扇窗。', 'lux-id')
            c.delivery.generated(d.reply_id)
            await play(c, d, 0)
            if boundary == 'stop':
                await c.stop()
            elif boundary == 'failure':
                c.delivery.fail(d.reply_id, '模拟合成中断')
                c._notify_fast_playback(d, final=True)
            elif boundary == 'close':
                await c.close()
            elif boundary == 'timeout':
                async with asyncio.timeout(1):
                    while c._pending_played_write:
                        await asyncio.sleep(0.005)
            await asyncio.wait_for(c.write_queue.join(), 2)
            assert c._pending_played_write is None and len(writer.requests) == 1
            assert [r['text'] for r in c.played_history] == [d.texts[0]]
            assert not any(row['id'].startswith('played:') for row in process.pending_scene.snapshot('stone'))
        finally:
            await c.close()
    asyncio.run(run())
