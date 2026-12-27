"""The camera can still see someone else when one participant walks away."""
import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from jshi.app.visual_arrival import VisualArrival
from jshi.app.voice import VoiceConversation
from jshi.models import ModelResponse
from jshi.subject.wakeups import WakeQueue
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.contact import recognized_return
from jshi.vision.web import install_vision
from jshi.voice.jev import VoiceJEV
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


def sample(store, stamp, *, track=1, identity='lux-id', source='phone', measured=True,
           conflict=False, body=None, face_ready=True):
    frame = store.add_frame('stone', image(), stamp, source, capture_id='visit')
    body = body or ([.44, .01, .98, .99] if track == 1 else [.54, .88, .65, 1])
    if measured:
        store.add_evidence('stone', frame, [
            dict(module='local_detection', frame=frame, observed_at=stamp, status='completed',
                 result={'raw_person_count': 1, 'detections': [
                     {'class': 'person', 'box': body, 'track': track}]})])
    face = dict(face='F1', track=track, box=[.65, .01, .9, .48], object_id=identity,
                identity_status='confirmed', ambiguous=conflict)
    if face_ready:
        add_face(store, frame, stamp, [face] if identity else [])
    return frame


def add_face(store, frame, stamp, faces):
    store.add_evidence('stone', frame, [
        dict(module='face', frame=frame, observed_at=stamp, status='completed', result={'faces': faces})])


@pytest.mark.parametrize('case', ['one_miss', 'turned', 'other', 'source', 'gap', 'ambiguous',
                                   'unmeasured', 'same_position', 'too_brief', 'missing_face_result'])
def test_no_return_without_distinct_confirmed_measurements(tmp_path, case):
    store = VisionStore(tmp_path / 'vision', VisionConfig())
    store.set_capture('stone', 'visit')
    base = time() - 30
    sample(store, base)
    for index in range(1, 2 if case == 'one_miss' else 3):
        sample(store, base + index * (.2 if case == 'too_brief' else 2),
               track=1 if case == 'turned' else 5, identity='', measured=case != 'unmeasured',
               face_ready=case != 'missing_face_result',
               body=[.45, .01, .97, .99] if case == 'same_position' else None)
    at = base + (20 if case == 'gap' else .6 if case == 'too_brief' else 6)
    frame = sample(store, at, identity='someone-else' if case == 'other' else 'lux-id',
                   source='other' if case == 'source' else 'phone', conflict=case == 'ambiguous')
    with store.db() as conn:
        assert recognized_return(conn, 'stone', frame, 2.5) is None


def test_urgent_measurement_overtakes_cooldown_and_survives_ordinary_refresh():
    notifications = []
    q = WakeQueue(clock=lambda: 1., notify=lambda: notifications.append(True))
    q.next_contact_allowed = 13.
    def offer(key, urgent=False):
        q.offer('visual_contact', key, key, snapshot=key, ttl=10., scene_scope=('cam', 1),
                fingerprint=key, urgent=urgent, presence_change=urgent)
    offer('earlier')
    assert not q.claim()
    offer('return', True)
    assert len(notifications) == 2
    offer('background')
    assert q.claim()[0].snapshot == 'return'
    assert not q.claim()


def test_first_recognized_frame_reaches_fast_model_once_while_normal_delivery_waits(process, tmp_path):
    async def run():
        cfg = VisionConfig(cloud_enabled=False, detector='yolo', face_enabled=True, brief_enabled=False)
        store = VisionStore(tmp_path / 'vision', cfg)
        store.set_capture('stone', 'visit')
        vision = VisionService(store, cfg, detector=SimpleNamespace(detect=lambda _: ([], False)))
        process.vision = vision
        requests = []
        class Model:
            def generate(self, request):
                requests.append(request)
                return ModelResponse(text=json.dumps(dict(route='speak', recipient='F1',
                                                          expression='{称呼}，欢迎回来！')), model='test')

        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=VoiceJEV(Model(), fallback_models=[]))
        capture = SimpleNamespace(capture_id='visit', accepting=True)
        captures = SimpleNamespace(active=capture)
        arrival = VisualArrival(process, 'stone', vision, captures, conversation=lambda: c,
                                busy=lambda: True, text_wakes=None)
        blocked, reviewed = asyncio.Event(), asyncio.Event()
        review = c._review_contact_during_work

        async def deliver(snapshot, decision):
            if snapshot.get('model') == 'ordinary':
                blocked.set()
            await arrival.deliver(snapshot, decision)

        async def observe(batch):
            await review(batch)
            reviewed.set()

        c._review_contact_during_work = observe
        c._direct_reply = AsyncMock(wraps=c._direct_reply)
        now = time()
        c.session_started_at_ms = (now-30) * 1000
        c.wakeups.next_contact_allowed = c.wakeups.clock() + 12
        app = web.Application()
        install_vision(app, process, 'stone', deliver, captures=captures, record_presence=arrival.record_presence)
        app.freeze()
        await app.startup()
        try:
            first = sample(store, now-18)
            vision.on_update(store.publish('stone', first, '较早的观察', model='ordinary'))
            await asyncio.wait_for(blocked.wait(), 2)
            for i in range(8):
                frame = sample(store, now-16+2*i, track=5, identity='')
                vision._presence_update('stone', frame)
            returned = sample(store, now, face_ready=False)
            vision._presence_update('stone', returned)
            assert not requests
            add_face(store, returned, now, [dict(face='F1', track=1, object_id='lux-id',
                                                 identity_status='confirmed', box=[.65, .01, .9, .48])])
            await asyncio.to_thread(vision._presence_update, 'stone', returned)
            await asyncio.to_thread(vision._presence_update, 'stone', returned)
            await asyncio.wait_for(reviewed.wait(), 3)
            assert len(requests) == 1
            packet = json.loads(requests[0].input_text)
            assert '连续8次采样' in packet['观察到的互动']
            assert '本帧人脸再次确认' in packet['观察到的互动']
            assert packet['受话对象依据']['F1'] == 'lux'
            assert returned not in requests[0].input_text
            assert '不必等慢看' in requests[0].system_extra
            assert c._direct_reply.await_count == 1 and not c.wakeups.pending_contact()
            assert c.delivery.current.texts == ('lux，欢迎回来！',)
            assert not c.wakeups.last_spoken_return
            await c.acknowledge(dict(reply_id=c.delivery.current.reply_id, segment=0, phase='started'))
            assert c.wakeups.last_spoken_return[0] == c.session_id
        finally:
            await c.close()
            await app.cleanup()
    asyncio.run(run())
