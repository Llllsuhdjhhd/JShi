"""Visual arrival follows the owner of a live capture; historical observations can reach text."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiohttp.test_utils import TestClient, TestServer

from jshi.app.visual_arrival import VisualArrival
from jshi.vision.contact import visual_cue
from jshi.app.voice import VoiceConversation, create_app
from jshi.vision import VisionService
from jshi.vision import web as vision_web
from jshi.voice.config import VoiceConfig
from tests.test_vision import Detector, Model, image, store
from tests.test_voice import FakeCloud, process
from tests.test_voice_transport import Local


def test_frame_handoff_through_voice_capture_and_text_page(process, store, monkeypatch):
    vision = process.vision = VisionService(store, store.config, Model(), Detector())
    install = vision_web.install_vision
    enqueue = VoiceConversation.enqueue_turn
    queued = []
    delivered = asyncio.Queue()

    def observe_install(app, process, subject, deliver, *, captures):
        async def observed(environment, decision):
            await deliver(environment, decision)
            delivered.put_nowait(environment)
        return install(app, process, subject, observed, captures=captures)

    def observe_enqueue(conversation, envelope):
        queued.append(envelope)
        return enqueue(conversation, envelope)

    monkeypatch.setattr(vision_web, 'install_vision', observe_install)
    monkeypatch.setattr(VoiceConversation, 'enqueue_turn', observe_enqueue)

    async def run():
        app = create_app(process, 'stone', VoiceConfig(''), local=Local(), local_tts=FakeCloud())
        async with TestClient(TestServer(app)) as client:
            origin = {'Origin': str(client.make_url('/')).rstrip('/')}

            async def upload(token=''):
                return await client.post('/api/vision/frame', data=image(),
                                         headers={**origin, 'X-Device-Stream': token})

            assert (await upload()).status == 409
            async with client.ws_connect('/voice', headers=origin) as ws:
                ready = await ws.receive_json(timeout=4)
                assert (await upload(ready['stream'])).status == 202
                async with asyncio.timeout(4):
                    observed = await delivered.get()
                    while not observed.get('description') or observed.get('reason') in {'sample', 'local_detection'}:
                        observed = await delivered.get()
                envelope = queued[-1]
                assert envelope.source == 'visual_environment'
                assert envelope.visual_snapshot_id == observed['id']
                assert envelope.parts[1].reference == observed['frame']
                assert '客厅' in envelope.text
                await ws.send_json({'type': 'end'})
            async with asyncio.timeout(4):
                while (await (await client.get('/status')).json())['busy']:
                    await asyncio.sleep(.01)
            assert (await upload(ready['stream'])).status == 409

            async with client.ws_connect('/voice', headers=origin) as second:
                await second.receive_json(timeout=4)
                count = len(queued)
                vision.on_update(observed)
                async with asyncio.timeout(4):
                    while (await delivered.get()) is not observed:
                        pass
                assert len(queued) == count
                await second.send_json({'type': 'end'})
            async with asyncio.timeout(4):
                while (await (await client.get('/status')).json())['busy']:
                    await asyncio.sleep(.01)

            response = await client.post('/api/vision/interpret', headers=origin,
                                         json={'frame': observed['frame'], 'question': '客厅里有什么？'})
            assert response.status == 202
            async with asyncio.timeout(4):
                recall = await delivered.get()
                while recall.get('reason') != 'recall_image':
                    recall = await delivered.get()
            assert recall['frame'] == observed['frame'] and '历史照片重新解读' in recall['description']
            assert recall['description'] in process.pending_scene.render('stone')
            reply = await client.post('/initiative-results', json={'object_id':'lux-id'}, headers=origin)
            assert reply.status == 200
            assert process.cognition.requests[-1].cognition_mode == 'initiative'
            assert '有效视觉观察' in process.cognition.requests[-1].wake_context

    asyncio.run(run())


@pytest.mark.parametrize(('field', 'reason', 'degree', 'expected'), [
    ({'initiative':'招呼'}, 'initial', 'high', '招呼'),
    ({'contact':'无明确招呼'}, 'initial', 'high', '首次观察当前现场'),
    ({'contact':'无明确招呼'}, 'refresh', 'medium', '现场出现变化'),
    ({'contact':'无明确招呼'}, 'refresh', 'low', ''),
    ({}, 'initial', 'high', ''),
])
def test_visual_cue_priority(field, reason, degree, expected):
    assert visual_cue({'field': field, 'reason': reason, 'change_degree': degree}) == expected


@pytest.mark.parametrize(('age', 'same_scope', 'background', 'wake'), [
    (3, True, True, True),
    (13, True, True, False),
    (3, False, False, False),
])
def test_followup_keeps_scope_and_original_capture_deadline(monkeypatch, age, same_scope, background, wake):
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: 100.)
    monkeypatch.setattr('jshi.app.visual_arrival.monotonic', lambda: 50.)
    stamp = 100 - age
    conversation = Mock()
    conversation.pending_visual_question = {'expires': 60., 'captured': stamp-1, 'scope': ('a', 1)}
    store = Mock()
    store.frame_is_live.return_value = True
    store._brief_scope.return_value = {'field_stream': 'a' if same_scope else 'b', 'start_seq': 1}
    process = Mock()
    session = SimpleNamespace(accepting=True, capture_id='s')
    arrival = VisualArrival(process, 'stone', SimpleNamespace(store=store), SimpleNamespace(active=session),
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=Mock())
    asyncio.run(arrival.deliver({'id':'obs', 'frame':'frame', 'description':'新观察', 'captured':stamp}, {}))
    assert process.note_entry_background.called == background
    assert conversation.enqueue_turn.called != background
    assert conversation.wakeups.offer.called == wake
    if wake:
        assert conversation.wakeups.offer.call_args.kwargs == {'snapshot':'obs', 'ttl':12-age, 'scene_scope':('a', 1)}
