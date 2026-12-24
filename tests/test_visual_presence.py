import asyncio
from time import time
from types import SimpleNamespace

from jshi.vision import VisionConfig, VisionStore, VisionService
from jshi.vision.contact import recent_presence
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


def test_presence_changes_written_before_busy_delivery(tmp_path):
    from aiohttp import web
    from jshi.app.visual_arrival import VisualArrival
    from jshi.situation import SituationStore
    from jshi.vision.brief_sheet import prepare_brief_inputs
    from jshi.vision.web import install_vision

    class Detector:
        raw_person_count = 0
        def detect(self, data):
            return [], False

    class Faces:
        count = 0
        def analyze(self, image, **kwargs):
            return {'faces':[{'box':[.1,.2,.4,.6]}] * self.count}

    async def run():
        cfg = VisionConfig(cloud_enabled=False, face_enabled=True)
        store = VisionStore(tmp_path/'vision', cfg)
        detector, faces = Detector(), Faces()
        vision = VisionService(store, cfg, detector=detector, modules={'face': faces})
        situation = SituationStore(tmp_path/'situation.sqlite3')
        proc = SimpleNamespace(vision=vision, situation=situation)
        session = SimpleNamespace(capture_id='visit', accepting=True)
        captures = SimpleNamespace(active=session)
        base = time() - 6
        conversation = SimpleNamespace(session_id='visit', session_started_at_ms=(base-1)*1000)
        arrival = VisualArrival(proc, 'stone', vision, captures, conversation=lambda:conversation,
                                busy=lambda:True, text_wakes=None)
        app = web.Application()
        install_vision(app, proc, 'stone', arrival.deliver, captures=captures, record_presence=arrival.record_presence)
        app.freeze()
        await app.startup()
        try:
            store.set_capture('stone', 'visit')
            frames = []
            for i,(body, face) in enumerate([(1,1),(1,0),(1,0),(0,0),(0,0),(0,0),(1,0),(1,1)]):
                detector.raw_person_count, faces.count = body, face
                assert await asyncio.to_thread(vision.submit, 'stone', image(), base+.6*i, 'browser',
                                               clock={'capture_id':'visit'})
                frames.append(store.latest_sample('stone')['frame'])
            events = situation.history('stone')
            assert len(events) == 2
            again, gone = events
            assert frames[4] in gone['evidence'] and '连续2次' in str(gone['changes'])
            assert frames[7] in again['evidence'] and '连续3次' in str(again['changes'])
            for event in events:
                snap = store.snapshot(event['source_id'], 'stone')
                assert bool(snap['field']['initiative']) == (event is again)
                assert snap['captured'] == event['occurred_at']
                assert snap['frame'] in event['evidence']
            frame = frames[-1]
            material = prepare_brief_inputs(store,'stone',frame,store._brief_scope('stone',frame),{})
            assert '连续3次' in material.context['相邻采样的人物检测变化']['所见']
            # A new conversation cannot claim an earlier observation from the same camera.
            conversation.session_started_at_ms = time()*1000
            assert not arrival.record_presence(store.snapshot(again['source_id'],'stone'))
            assert len(situation.history('stone')) == 2
        finally:
            await app.cleanup()
    asyncio.run(run())


def test_presence_comparisons_stop_at_missing_evidence_gaps_and_source_switches(tmp_path):
    store = VisionStore(tmp_path/'vision', VisionConfig())
    store.set_capture('stone','visit')
    base = time()-50
    def observe(offset, bodies, faces=0, source='browser'):
        at = base + offset
        frame = store.add_frame('stone',image(),at,source,capture_id='visit')
        if bodies is not None:
            store.add_evidence('stone', frame, [{'module':'local_detection','frame':frame,'status':'completed',
                               'observed_at':at, 'result':{'raw_person_count':bodies}}])
        store.add_evidence('stone', frame, [{'module':'face','frame':frame,'status':'completed',
                           'observed_at':at, 'result':{'faces':[{}] * faces}}])
        with store.db() as c:
            return recent_presence(c,'stone',frame,2)
    assert not observe(1,1,1)
    assert not observe(2,0,1)  # A directly detected face contradicts the empty body result.
    assert not observe(3,0)
    assert not observe(4,None)
    assert not observe(5,0)
    assert not observe(6,0)
    assert not observe(15,1,1)  # Unknown interval.
    assert not observe(16,0)
    assert not observe(17,0,source='other-camera')
    assert not observe(18,1,1)
    assert not observe(19,0)
    assert not observe(20,1,1)  # One missing sample is not an absence.


def test_five_frame_presence_update_tolerates_two_second_camera_frames(tmp_path):
    cfg = VisionConfig(cloud_enabled=False, detector='yolo', brief_enabled=False)
    store = VisionStore(tmp_path / 'vision', cfg)
    store.set_capture('stone', 'visit')
    service = VisionService(store, cfg, detector=SimpleNamespace(detect=lambda _: ([], False)))
    assert service.people is not None
    events = []
    service.on_update = events.append
    base = time() - 30
    try:
        def feed(offset, bodies, faces):
            at = base + offset
            frame = store.add_frame('stone', image(), at, 'browser', capture_id='visit')
            store.add_evidence('stone', frame, [
                {'module': 'local_detection', 'frame': frame, 'status': 'completed',
                 'observed_at': at, 'result': {'raw_person_count': bodies}},
                {'module': 'face', 'frame': frame, 'status': 'completed',
                 'observed_at': at, 'result': {'faces': ([{'box': [.2, .2, .4, .5]}] * faces)}},
            ])
            service._presence_update('stone', frame)

        feed(0, 1, 1)
        feed(2, 0, 0)
        feed(4, 0, 0)   # 2 consecutive absent frames at 2.0s spacing -> not_detected
        feed(6, 1, 1)   # Re-enters frame 2.0s later -> detected!
        feed(8, 1, 1)
        assert any((e.get('field') or {}).get('presence_change') == 'not_detected' for e in events)
        assert any((e.get('field') or {}).get('presence_change') == 'detected' for e in events)
    finally:
        service.close()


def test_face_arriving_after_body_emits_return_once(tmp_path):
    """Body evidence alone is one measurement. The face completing the same frame emits the return."""
    cfg = VisionConfig(cloud_enabled=False, detector='yolo', brief_enabled=False, face_enabled=False)
    store = VisionStore(tmp_path / 'vision', cfg)
    store.set_capture('stone', 'visit')
    service = VisionService(store, cfg, detector=SimpleNamespace(detect=lambda _: ([], False)))
    events = []
    service.on_update = events.append
    base = time() - 30

    def frame(offset):
        return store.add_frame('stone', image(), base + offset, 'browser', capture_id='visit')

    def evidence(fid, at, bodies=None, faces=None):
        rows = []
        if bodies is not None:
            rows.append({'module': 'local_detection', 'frame': fid, 'status': 'completed',
                         'observed_at': at, 'result': {'raw_person_count': bodies}})
        if faces is not None:
            rows.append({'module': 'face', 'frame': fid, 'status': 'completed',
                         'observed_at': at, 'result': {'faces': ([{'box': [.2, .2, .4, .5]}] * faces)}})
        store.add_evidence('stone', fid, rows)

    try:
        gone = [frame(0), frame(2)]
        for fid, offset in zip(gone, (0, 2)):
            evidence(fid, base + offset, bodies=0, faces=0)
            service._presence_update('stone', fid)
        arrived = frame(4)
        evidence(arrived, base + 4, bodies=1)
        service._presence_update('stone', arrived)
        assert not any((e.get('field') or {}).get('presence_change') == 'detected' for e in events)
        evidence(arrived, base + 4, faces=1)
        service._presence_update('stone', arrived)
        detected = [e for e in events if (e.get('field') or {}).get('presence_change') == 'detected']
        assert len(detected) == 1 and detected[0]['frame'] == arrived
        later = frame(6)
        evidence(later, base + 6, bodies=1, faces=1)
        service._presence_update('stone', later)
        assert len([e for e in events if (e.get('field') or {}).get('presence_change') == 'detected']) == 1
    finally:
        service.close()


def test_body_only_return_emits_once(tmp_path):
    cfg = VisionConfig(cloud_enabled=False, detector='yolo', brief_enabled=False, face_enabled=False)
    store = VisionStore(tmp_path / 'vision', cfg)
    store.set_capture('stone', 'visit')
    service = VisionService(store, cfg, detector=SimpleNamespace(detect=lambda _: ([], False)))
    events = []
    service.on_update = events.append
    base = time() - 30

    def feed(offset, bodies):
        fid = store.add_frame('stone', image(), base + offset, 'browser', capture_id='visit')
        store.add_evidence('stone', fid, [
            {'module': 'local_detection', 'frame': fid, 'status': 'completed',
             'observed_at': base + offset, 'result': {'raw_person_count': bodies}},
            {'module': 'face', 'frame': fid, 'status': 'completed', 'observed_at': base + offset,
             'result': {'faces': []}},
        ])
        service._presence_update('stone', fid)
        return fid

    try:
        feed(0, 0)
        feed(2, 0)
        first = feed(4, 1)   # one body measurement is not yet a return
        assert not any((e.get('field') or {}).get('presence_change') == 'detected' for e in events)
        second = feed(6, 1)
        detected = [e for e in events if (e.get('field') or {}).get('presence_change') == 'detected']
        assert len(detected) == 1 and detected[0]['frame'] == second
        assert first != second
        feed(8, 1)
        assert len([e for e in events if (e.get('field') or {}).get('presence_change') == 'detected']) == 1
    finally:
        service.close()


def test_delayed_confirmed_face_emits_recognized_again_once(tmp_path):
    cfg = VisionConfig(cloud_enabled=False, detector='yolo', brief_enabled=False, face_enabled=True)
    store = VisionStore(tmp_path / 'vision', cfg)
    store.set_capture('stone', 'visit')
    service = VisionService(store, cfg, detector=SimpleNamespace(detect=lambda _: ([], False)))
    events = []
    service.on_update = events.append
    base = time() - 10

    def feed(offset, bodies, faces):
        at = base + offset
        fid = store.add_frame('stone', image(), at, 'browser', capture_id='visit')
        store.add_evidence('stone', fid, [
            {'module': 'local_detection', 'frame': fid, 'status': 'completed',
             'observed_at': at, 'result': {'raw_person_count': bodies}},
            {'module': 'face', 'frame': fid, 'status': 'completed',
             'observed_at': at, 'result': {'faces': faces}},
        ])
        service._presence_update('stone', fid)
        return fid

    confirmed = [{
        'face': 'F1',
        'box': [.2, .2, .4, .5],
        'object_id': 'lux-id',
        'identity_status': 'confirmed',
    }]
    try:
        feed(0, 0, [])
        feed(2, 0, [])
        feed(4, 1, [])
        second = feed(6, 1, [])
        detected = [e for e in events if (e.get('field') or {}).get('presence_change') == 'detected']
        assert len(detected) == 1 and detected[0]['frame'] == second
        assert not any((e.get('field') or {}).get('presence_change') == 'recognized_again' for e in events)

        identified = feed(8, 1, confirmed)
        again = [e for e in events if (e.get('field') or {}).get('presence_change') == 'recognized_again']
        assert len(again) == 1 and again[0]['frame'] == identified

        feed(10, 1, confirmed)
        assert len([e for e in events if (e.get('field') or {}).get('presence_change') == 'recognized_again']) == 1
    finally:
        service.close()


def test_scene_material_waits_briefly_for_return_face_evidence(process, tmp_path):
    from unittest.mock import AsyncMock
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from tests.test_voice import FakeCloud

    async def run():
        cfg = VisionConfig(cloud_enabled=False, face_enabled=True)
        store = VisionStore(tmp_path / 'vision', cfg)
        process.vision = SimpleNamespace(store=store, config=cfg, people=object())
        store.set_capture('stone', 'phone')
        at = time()
        frame = store.add_frame('stone', image(), at, 'phone', capture_id='phone')
        store.add_evidence('stone', frame, [
            {'module': 'local_detection', 'frame': frame, 'status': 'completed',
             'observed_at': at, 'result': {'raw_person_count': 1}},
        ])
        snap = store.publish('stone', frame, '室内。', model='test')
        sample = dict(snap, field={'presence_change': 'detected'})
        e = InputEnvelope('s', 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=snap['id'])
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())

        async def write_face_late():
            await asyncio.sleep(0.08)
            store.add_evidence('stone', frame, [
                {'module': 'face', 'frame': frame, 'status': 'completed',
                 'observed_at': at, 'result': {'faces': [{
                     'face': 'F1',
                     'box': [.2, .2, .4, .5],
                     'object_id': 'lux-id',
                     'identity_status': 'confirmed',
                 }]}},
            ])

        task = asyncio.create_task(write_face_late())
        try:
            material, *_ = await c._scene_material(e, process.vision, sample)
            await task
            assert 'F1' in material.get('本帧识脸', '')
            assert any(p['人物'] == 'lux' for p in material.get('在场人物证据', ()))
            assert material.get('受话对象依据') == {'F1': 'lux'}
        finally:
            if not task.done():
                task.cancel()
            await c.close()

    asyncio.run(run())
