import asyncio
from time import time
from types import SimpleNamespace

import pytest

from jshi.app.capture import CaptureSource, CaptureSources
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.service import _gaze_point
from jshi.vision.web import install_vision

web = pytest.importorskip('aiohttp.web')
from tests.test_vision import image


@pytest.mark.parametrize('box', [None, [], [0, 0, 0, 1], [-1, 0, .5, .5], [0, 0, float('nan'), 1],
                                 [0, 0, 1, '1'], [0, 0, True, 1]])
def test_invalid_gaze_box(box):
    assert _gaze_point([{'box': box}], body=True) is None


def phone_app(vision, send):
    captures = CaptureSources()
    session = captures.acquire(CaptureSource('phone', 'paired'), 'capture')
    session.accepting = True
    vision.store.set_capture('stone', session.capture_id)
    app = web.Application()

    async def deliver(*args):
        pass

    accept = install_vision(app, SimpleNamespace(vision=vision), 'stone', deliver, captures=captures, send_gaze=send)
    app.freeze()

    async def upload(source='phone-paired-user', *, active=lambda: True, age=0):
        async def read():
            return image()
        # Send a phone clock far enough from the host clock to distinguish them.
        at = time() - age - 120
        request = SimpleNamespace(content_type='image/jpeg', read=read,
                                  headers={'X-Captured-At': str(at), 'X-Clock-Offset': '120'})
        response = await accept(request, session=session, source=source, channel_active=active)
        assert response.status == 202
        return at

    return app, captures, upload


@pytest.mark.parametrize('mode,count,raw,expected', [
    ('standard', 1, None, [.3, .5]), ('standard', 2, None, None), ('standard', 0, None, None),
    ('yolo', 1, 1, [.3, .26]), ('yolo', 1, 2, None), ('five_frame', 1, 1, [.3, .26]),
])
def test_gaze_from_the_current_local_measurement(tmp_path, mode, count, raw, expected):
    target = {'box': [.1, .1, .5, .9], 'track': 7, 'object_id': 'private', 'face': 'private-face'}
    detector = SimpleNamespace(raw_person_count=raw, detect=lambda _: (
        [{'class': 'person', **target}] * count if raw is not None else [], True))
    faces = SimpleNamespace(analyze=lambda *a, **kw: {'faces': [target] * count})
    cfg = VisionConfig(cloud_enabled=False, face_enabled=mode == 'standard',
                       processing_mode='five_frame' if mode == 'five_frame' else 'standard',
                       detector='yolo' if mode == 'yolo' else 'change',
                       face_detector_model='unused', face_recognizer_model='unused')
    vision = VisionService(VisionStore(tmp_path/'vision', cfg), cfg, detector=detector, modules={'face': faces})

    async def run():
        sent = asyncio.Queue()

        async def send(device, event):
            sent.put_nowait((device, event))

        app, _, upload = phone_app(vision, send)
        await app.startup()
        try:
            at = await upload()
            assert await asyncio.wait_for(sent.get(), 2) == ('paired', {'type': 'gaze', 'at': at, 'point': expected})
        finally:
            await app.cleanup()
        assert vision.closed and sent.empty()
    asyncio.run(run())


def test_late_detection_never_crosses_lenses_grants_or_sessions(tmp_path):
    cfg = VisionConfig(cloud_enabled=False, face_enabled=True, sample_seconds=.000001)
    reports = []
    vision = SimpleNamespace(config=cfg, store=VisionStore(tmp_path/'vision', cfg), close=lambda: None,
                             submit=lambda *a, **kw: reports.append(kw.get('on_gaze')))

    async def run():
        events = []
        delivered = asyncio.Event()

        async def send(device, event):
            events.append(event)
            delivered.set()
            raise ConnectionError('display disconnected')

        app, captures, upload = phone_app(vision, send)
        await app.startup()
        try:
            await upload()
            await upload('phone-paired-environment')
            await upload('phone-other-user')
            await upload('photo')
            assert reports[1:] == [None, None, None]
            await upload(age=3)
            await upload(age=-10)
            allowed = True
            await upload(active=lambda: allowed)
            allowed = False
            for callback in filter(None, reports):
                await asyncio.to_thread(callback, [.1, .1])
            for _ in range(2):
                at = await upload()
                reports[-1]([.4, .6])
                await asyncio.wait_for(delivered.wait(), 1)
                delivered.clear()
                assert events == [{'type': 'gaze', 'at': at, 'point': [.4, .6]}]
                events.clear()
            await upload()
            captures.release(captures.active)
            captures.acquire(CaptureSource('phone', 'paired'), 'other').accepting = True
            await asyncio.to_thread(reports[-1], [.8, .8])
            assert not events
        finally:
            await app.cleanup()
    asyncio.run(run())
    reports[-1]([.9, .9])  # A detector finishing after loop shutdown is harmless.


def test_slow_display_keeps_only_the_latest_target_and_stops_on_cleanup(tmp_path):
    cfg = VisionConfig(cloud_enabled=False, face_enabled=True, sample_seconds=.000001)
    reports = []
    vision = SimpleNamespace(config=cfg, store=VisionStore(tmp_path/'vision', cfg), close=lambda: None,
                             submit=lambda *a, **kw: reports.append(kw['on_gaze']))

    async def run():
        started, resume, stopped = asyncio.Queue(), asyncio.Event(), asyncio.Event()

        async def send(device, event):
            started.put_nowait(event['at'])
            if not resume.is_set():
                await resume.wait()
            else:
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

        app, _, upload = phone_app(vision, send)
        await app.startup()
        try:
            first = await upload()
            reports[-1]([.2, .2])
            assert await asyncio.wait_for(started.get(), 1) == first
            await upload()
            reports[-1]([.5, .5])
            last = await upload()
            reports[-1](None)
            await asyncio.sleep(0)
            resume.set()
            assert await asyncio.wait_for(started.get(), 1) == last
        finally:
            await app.cleanup()
        assert stopped.is_set() and started.empty()
    asyncio.run(run())
