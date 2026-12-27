"""The device and desktop listeners share one production voice conversation."""
import asyncio
from io import BytesIO
import json
import os
import ssl
from types import SimpleNamespace
from time import time

import pytest
from aiohttp import ClientSession, CookieJar, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer, unused_port

from jshi.app.phone_device import PhoneListener
from jshi.app.phone_tls import local_certificate
from jshi.app.voice import create_app
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.voice.config import VoiceConfig
from tests.test_voice import FakeCloud, process
from tests.test_voice_transport import Local


def test_phone_entry_keeps_the_lan_address(tmp_path):
    with pytest.raises(SystemExit):
        PhoneListener.from_args(SimpleNamespace(phone='192.0.2.1', phone_port=8766, port=8765,
                                                phone_cert=None, phone_key=None, data_dir=tmp_path))
    with pytest.raises(SystemExit):
        PhoneListener.from_args(SimpleNamespace(phone='phone.example', phone_port=9443, port=8765,
                                                phone_cert=None, phone_key=None, data_dir=tmp_path))
    local = PhoneListener.from_args(SimpleNamespace(phone='127.0.0.1', phone_port=8766, port=8765,
                                                    phone_cert=None, phone_key=None, data_dir=tmp_path))
    assert local.bind == '127.0.0.1' and local.url == 'https://127.0.0.1:8766/'


def test_paired_device_audio_camera_reconnect_and_shutdown(process, tmp_path, monkeypatch):
    from PIL import Image
    from jshi.app import phone_device

    displays = phone_device.PhoneExpressionDisplays()
    monkeypatch.setattr(phone_device, 'PhoneExpressionDisplays', lambda: displays)

    class Vision(VisionService):
        def submit(self, subject, data, captured, source, *, clock):
            frames.append((subject, data, captured, source, clock))
            super().submit(subject,data,captured,source,clock=clock)

    class Microphone(Local):
        def feed(self, pcm, final=False):
            if pcm: recordings.append(bytes(pcm))
            return super().feed(pcm, final)

    recordings = []
    frames = []
    config = VisionConfig(enabled=True, sample_seconds=.5, cloud_enabled=False)
    process.vision = vision = Vision(VisionStore(tmp_path/'vision',config),config)
    args = SimpleNamespace(phone='127.0.0.1', phone_port=unused_port(), port=8765,
        phone_cert=None, phone_key=None, data_dir=tmp_path)
    listener = PhoneListener.from_args(args)
    cert, key, ca = local_certificate(tmp_path/'phone-tls', args.phone)
    assert sorted(p.name for p in ca.parent.iterdir()) == ['iphone-ca.cer', 'server.key', 'server.pem']
    if os.name != "nt":  # Windows protects files using ACLs.
        assert not key.stat().st_mode & 0o077
    trust = ssl.create_default_context(cadata=ca.read_bytes())
    root = listener.url.rstrip('/')
    origin = {'Origin':root}

    async def run():
        app = create_app(process,'stone',VoiceConfig(''), local=Microphone(), local_tts=FakeCloud(),
                         phone_listener=listener)
        async with TestClient(TestServer(app)) as desktop, ClientSession(cookie_jar=CookieJar(unsafe=True)) as phone:
            async def get(path):
                async with phone.get(root+path, ssl=trust) as r:
                    return r.status, await r.text()

            async def pair(code, headers):
                async with phone.post(root+'/pair', data=code, headers=headers, ssl=trust) as r:
                    return r.status

            _, home = await get('/')
            assert '启用手机设备' in home and '进入全屏表情' in home
            assert home.index('/phone_robot.js') < home.index('/phone_face.js')
            status, worker = await get('/phone_offline.js')
            assert status == 200 and '/phone_robot.js' in worker
            for path in ('/phone.css', '/phone_robot.js', '/phone_face.js', '/phone_face.css', '/phone.webmanifest'):
                assert (await get(path))[0] == 200
            assert (await get('/api/debug'))[0] == 404
            for path in ('/device-link', '/expression-link', '/expression-link?gaze=1'):
                with pytest.raises(WSServerHandshakeError) as denied:
                    await phone.ws_connect(root+path, headers=origin, ssl=trust)
                assert denied.value.status == 401
            assert await pair(listener.code, {'Origin':'https://other.invalid'}) == 403
            assert await pair('bad', origin) == 400
            wrong_code = f'{(int(listener.code)+1)%100_000_000:08d}'
            assert await pair(wrong_code, origin) == 401
            assert await pair(listener.code, origin) == 200
            data = BytesIO()
            Image.new('RGB',(24,32),'black').save(data,format='JPEG')
            captured = time() - .5
            camera_token = ""
            async def frame(stream, stamp=None, lens='environment'):
                async with phone.post(root+'/api/device/frame', data=data.getvalue(), ssl=trust,
                        headers={**origin,'Content-Type':'image/jpeg','X-Device-Lens':lens,
                                 'X-Device-Stream':stream,'X-Device-Camera':camera_token,'X-Captured-At':str(captured if stamp is None else stamp),'X-Clock-Offset':'0.5'}) as r:
                    return r.status

            local_origin = {'Origin':str(desktop.make_url('/')).rstrip('/')}
            async def expression(command, headers=local_origin):
                async with desktop.post('/api/phone-expression', json=command, headers=headers) as r:
                    return r.status, await r.text()

            assert (await expression({'expression':'nod'}))[0] == 409
            assert (await expression({'expression':'nod'}, {'Origin':'https://other.invalid'}))[0] == 403
            assert (await expression({'expression':'unknown'}))[0] == 400
            assert (await expression({'expression':'happy','duration_ms':True}))[0] == 400
            async with phone.ws_connect(root+'/expression-link', headers=origin, ssl=trust) as face:
                assert not (await (await desktop.get('/api/capture-sources')).json())['phones']
                assert not (await (await desktop.get('/status')).json())['busy']
                status, body = await expression({'expression':'屏幕点头'})
                assert status == 202
                face_id = json.loads(body)['device_id']
                assert await face.receive_json(timeout=2) == {'type':'expression','expression':'nod'}
                # An ordinary display must see its next command, never a position.
                gaze = {'type':'gaze', 'point':[.2,.6], 'at':time()}
                await displays.send_gaze(face_id, gaze)
                for name in ('wait', 'wave', 'excited'):
                    assert (await expression({'device_id':face_id, 'expression':name}))[0] == 202
                    assert await face.receive_json(timeout=2) == {'type':'expression','expression':name}
                from jshi.models import ModelResponse, ResponseItem, ResponsePlan
                from tests.test_voice import Model
                class ActionModel(Model):
                    def generate(self, request):
                        self.requests.append(request)
                        return ModelResponse(model=self.name, response_plan=ResponsePlan('respond',
                            items=(ResponseItem('embodied', '屏幕微笑'),)))
                previous = process.cognition
                process.cognition = action_model = ActionModel()
                try:
                    async with desktop.post('/text-input', headers=local_origin,
                            json={'object_id':'lux-id', 'text':'给我一个笑脸'}) as response:
                        assert response.status == 200
                        assert (await response.json())['actions'] == ['屏幕微笑']
                    expected = {'type':'expression','expression':'happy','duration_ms':2700}
                    assert await face.receive_json(timeout=2) == expected
                    async with desktop.ws_connect('/voice', headers=local_origin) as voice:
                        assert (await voice.receive_json())['type'] == 'ready'
                        await voice.send_json({'type':'text','text':'再笑一下','object_id':'lux-id'})
                        assert await face.receive_json(timeout=3) == expected
                        await voice.send_json({'type':'end'})
                        async for _ in voice:
                            pass
                    assert all(request.screen_avatar for request in action_model.requests
                               if request.purpose == 'subject_activity')
                finally:
                    process.cognition = previous
            assert (await expression({'expression':'nod'}))[0] == 409
            async with phone.ws_connect(root+'/expression-link?gaze=1', headers=origin, ssl=trust) as face:
                # Even a sole opted-in display must not receive another phone's measurements.
                await displays.send_gaze('other-device', {**gaze, 'point':[.9,.3]})
                await displays.send_gaze(face_id, gaze)
                assert await face.receive_json(timeout=2) == gaze

            async def desktop_frame(token, source='browser'):
                async with desktop.post('/api/vision/frame', data=data.getvalue(),
                        headers={**local_origin, 'X-Device-Stream':token, 'X-Visual-Source':source}) as response:
                    return response.status

            async def wait_available():
                for _ in range(200):
                    if not (await (await desktop.get('/status')).json())['busy']:
                        return
                    await asyncio.sleep(.01)
                pytest.fail('采集会话没有释放')

            async with phone.ws_connect(root+'/device-link?playback=1', headers=origin, ssl=trust) as sensor:
                available = await sensor.receive_json()
                device_id = available['device_id']
                devices = await (await desktop.get('/api/capture-sources')).json()
                assert devices['phones'] == [device_id]
                assert not (await (await desktop.get('/status')).json())['busy']
                async with desktop.ws_connect('/voice', headers=local_origin) as local_ws:
                    local_token = (await local_ws.receive_json())['stream']
                    assert await desktop_frame(local_token) == 202
                    assert await frame(local_token) == 409
                    await local_ws.send_json({'type':'end'})
                await wait_available()
                frames.clear()

                async with desktop.ws_connect('/voice?source='+device_id, headers=local_origin) as ws:
                    ready = await ws.receive_json()
                    assert ready['type']=='ready' and 'asr' in ready
                    stream = (await sensor.receive_json())['stream']
                    assert stream != ready['stream']
                    assert await frame(stream) == 409
                    assert await desktop_frame(local_token) == 409
                    assert await desktop_frame(ready['stream']) == 409
                    await ws.send_json({'type':'device_camera','enabled':True})
                    camera_token = (await sensor.receive_json())['camera']
                    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as other:
                        async with other.post(root+'/pair', data=listener.code, headers=origin, ssl=trust) as paired:
                            assert paired.status == 200
                        async with other.post(root+'/api/device/frame', data=data.getvalue(), ssl=trust,
                                headers={**origin,'X-Device-Stream':stream, 'X-Device-Camera':camera_token,
                                         'X-Device-Lens':'environment','Content-Type':'image/jpeg',
                                         'X-Captured-At':str(time())}) as refused:
                            assert refused.status == 409
                    assert await frame('stale') == 409
                    assert await frame(stream, time()-60) == 408
                    assert await frame(stream) == 202
                    assert await frame(stream) == 429
                    assert frames[0][:3] == ('stone',data.getvalue(),captured+.5)
                    assert frames[0][3] == 'phone-'+device_id+'-environment'
                    if vision.store.recent_video.capability['supported']:
                        from tests.test_video_history import recording
                        end = time()
                        async def clip(token):
                            async with phone.post(root+'/api/device/frame', ssl=trust, data=recording(),
                                    headers={**origin,'Content-Type':'video/mp4','X-Device-Lens':'environment',
                                             'X-Device-Stream':stream, 'X-Device-Camera':token, 'X-Video-Run':'active',
                                             'X-Captured-At':str(end-1),'X-Video-End':str(end)}) as r:
                                return r.status
                        assert await clip('old-camera') == 409
                        assert await clip(camera_token) == 202
                        buffered, = vision.store.recent_video.clips
                        assert buffered.source == ('stone',ready['capture_id'],frames[0][3],'active')
                    # The same phone stream and camera grant can carry a new lens.
                    assert await frame(stream, time()-.49, lens='user') == 202
                    assert frames[-1][3] == 'phone-'+device_id+'-user'
                    assert (await (await desktop.get('/status')).json())['busy']
                    await ws.send_json({'type':'device_camera','enabled':False})
                    assert not (await sensor.receive_json())['camera']
                    assert await frame(stream) == 409
                    assert await desktop_frame(ready['stream'], 'photo') == 202

                    await ws.send_bytes(bytes([1])*640)
                    await ws.send_bytes(b'JREF' + bytes([7])*640)
                    await sensor.send_bytes(bytes([2])*640)
                    await sensor.send_json({'type':'started','stream':stream,'echo_reference':True})
                    await sensor.send_json({'type':'audio_clock','stream':stream,'reference_frames_sent':0,
                        'track_settings':{'echoCancellation':False, 'deviceId':'private'}})
                    await sensor.send_bytes(b'JREF'+bytes([7])*640)
                    await sensor.send_bytes(bytes(640))
                    await sensor.send_json({'type':'audio_clock','stream':stream,'reference_frames_sent':1})
                    events = []
                    while not any(e['type']=='audio_end' for e in events):
                        events.append(await asyncio.wait_for(ws.receive_json(),5))
                    assert not any(e['type']=='audio' for e in events)
                    playback = []
                    while not playback or playback[-1]['type'] != 'audio_end':
                        packet = await asyncio.wait_for(sensor.receive_json(), 5)
                        assert packet['stream'] == stream and packet['type'] == 'playback'
                        playback.append(packet['event'])
                    assert any(e['type']=='audio' and e['pcm'] for e in playback)
                    assert all('text' not in e and 'items' not in e for e in playback)
                    assert recordings == [bytes(640)]
                    rid = next(e['reply_id'] for e in events if e['type']=='reply')
                    await ws.send_json({'type':'played','reply_id':rid,'segment':0,'phase':'completed'})
                    for phase in ('started','completed'):
                        await sensor.send_json({'type':'played','stream':stream,'reply_id':rid,'segment':0,'phase':phase})
                        while True:
                            receipt = await asyncio.wait_for(ws.receive_json(), 5)
                            if receipt['type']=='phone_played': break
                        assert receipt['reply_id']==rid and receipt['phase']==phase
                        if phase == 'started':
                            for token, shape in [('old-session', 8), (stream, 20), (stream, 3)]:
                                await sensor.send_json({'type':'viseme','stream':token,'reply_id':rid,'shape':shape})
                            while True:
                                event = await asyncio.wait_for(ws.receive_json(), 5)
                                if event['type'] == 'phone_viseme':
                                    assert event == {'type':'phone_viseme','shape':3,'reply_id':rid}
                                    break
                    await ws.send_json({'type':'end'})
                assert (await sensor.receive_json())['type']=='standby'
                await wait_available()
                clocks = [json.loads(line)['phone_audio'] for line in (tmp_path/'audio_clock.jsonl').read_text().splitlines()]
                assert clocks == [
                    {'reference_frames_received':0, 'reference_filter_active':True, 'reference_frames_sent':0,
                     'track_settings':{'echoCancellation':False}},
                    {'reference_frames_received':1, 'reference_filter_active':True, 'reference_frames_sent':1}]
                assert await frame(stream) == 409
                async with desktop.ws_connect('/voice?source='+device_id, headers=local_origin) as ws:
                    assert (await ws.receive_json())['type']=='ready'
                    assert (await sensor.receive_json())['stream'] != stream
                    await sensor.close()
                    while not ws.closed:
                        event=await asyncio.wait_for(ws.receive(),3)
                        if event.type.name in ('CLOSE','CLOSED'): break
                await wait_available()
                assert (await (await desktop.get('/api/capture-sources')).json())['phones'] == []
                with pytest.raises(WSServerHandshakeError) as offline:
                    await desktop.ws_connect('/voice?source='+device_id, headers=local_origin)
                assert offline.value.status == 409
            await desktop.close()
        assert vision.closed
        with pytest.raises(OSError):
            await asyncio.open_connection('127.0.0.1',args.phone_port)
    asyncio.run(run())


def test_optional_remote_phone_calls_alongside_lan(process, tmp_path, monkeypatch):
    from aiohttp import web
    from PIL import Image

    ip = '100.75.10.11'
    listener = PhoneListener.from_args(SimpleNamespace(phone='127.0.0.1', phone_port=unused_port(),
        port=0, phone_cert=None, phone_key=None, data_dir=tmp_path))
    remote_port = unused_port()
    lan = listener.url.rstrip('/')
    lan_ca = tmp_path/'phone-tls'/'127.0.0.1'/'iphone-ca.cer'
    original_ca = lan_ca.read_bytes()
    site = web.TCPSite
    saved = tmp_path/'phone-tls'/'remote-ip'
    saved.write_text(ip)
    tailscale_online = False

    def loopback_site(runner, host, port, **kwargs):
        if host == ip:
            if not tailscale_online:
                raise OSError('test Tailscale interface offline')
            return site(runner, '127.0.0.1', remote_port, **kwargs)
        return site(runner, host, port, **kwargs)
    monkeypatch.setattr(web, 'TCPSite', loopback_site)
    config = VisionConfig(enabled=True, sample_seconds=.5, cloud_enabled=False)
    process.vision = VisionService(VisionStore(tmp_path/'vision', config), config)

    async def run():
        nonlocal tailscale_online
        app = create_app(process,'stone',VoiceConfig(''),local=Local(),local_tts=FakeCloud(),phone_listener=listener)
        async with (
            TestClient(TestServer(app)) as desk,
            ClientSession(cookie_jar=CookieJar(unsafe=True)) as local,
            ClientSession(cookie_jar=CookieJar(unsafe=True)) as phone,
        ):
            origin = {'Origin':str(desk.make_url('/')).rstrip('/')}
            settings = await (await desk.get('/api/phone-remote')).json()
            assert settings['address'] == ip and settings['error'] and not settings['url']
            local_options = dict(ssl=ssl.create_default_context(cadata=original_ca), headers={'Origin':lan})
            assert (await local.get(lan+'/api/device', **local_options)).status == 200
            tailscale_online = True
            async with desk.post('/api/phone-remote', data=ip) as denied:
                assert denied.status == 403
            async with desk.post('/api/phone-remote', data=ip, headers=origin) as enabled:
                assert (await enabled.json())['url'] == f'https://{ip}:{listener.port}/'
            assert (tmp_path/'phone-tls'/'remote-ip').read_text() == ip
            assert lan_ca.read_bytes() == original_ca
            remote = f'https://127.0.0.1:{remote_port}'
            cert = await (await desk.get('/phone-remote-ca.cer')).read()
            remote_options = dict(server_hostname=ip, ssl=ssl.create_default_context(cadata=cert),
                                  headers={'Origin':remote})
            assert (await local.get(lan+'/device-call?mode=voice', **local_options)).status == 404
            assert (await phone.get(remote+'/device-call?mode=voice', **remote_options)).status == 401
            assert (await phone.get(remote+'/api/phone-remote', **remote_options)).status == 404
            for client, url, options in [(local, lan, local_options), (phone, remote, remote_options)]:
                async with client.post(url+'/pair', data=listener.code, **options) as paired:
                    assert paired.status == 200
            async with (
                local.ws_connect(lan+'/device-link?playback=1', **local_options) as lan_link,
                phone.ws_connect(remote+'/device-link?playback=1', **remote_options) as device,
            ):
                lan_id = (await lan_link.receive_json(timeout=2))['device_id']
                assert (await device.receive_json(timeout=2))['type'] == 'available'
                assert (await (await desk.get('/api/capture-sources')).json())['phones'] == [lan_id]
                for mode in ('voice', 'video'):
                    async with phone.ws_connect(remote+'/device-call?mode='+mode, **remote_options) as control:
                        start = await device.receive_json(timeout=3)
                        assert start['type'] == 'start'
                        assert await control.receive_json(timeout=3) == {'type':'ready'}
                        if mode == 'video':
                            camera = await device.receive_json(timeout=2)
                            image = BytesIO()
                            Image.new('RGB',(24,32),'black').save(image,format='JPEG')
                            headers = {**remote_options['headers'], 'X-Device-Stream':start['stream'],
                                'X-Device-Camera':camera['camera'], 'X-Device-Lens':'environment',
                                'X-Captured-At':str(time()), 'X-Clock-Offset':'0', 'Content-Type':'image/jpeg'}
                            async with phone.post(remote+'/api/device/frame', data=image.getvalue(),
                                    **(remote_options | {'headers':headers})) as accepted:
                                assert accepted.status == 202
                        else:
                            await device.send_json({'type':'started','stream':start['stream']})
                            await device.send_bytes(bytes(640))
                            audio = []
                            while not audio or audio[-1]['type'] != 'audio_end':
                                audio.append((await device.receive_json(timeout=5))['event'])
                            assert any(event.get('pcm') for event in audio)
                        with pytest.raises(WSServerHandshakeError) as busy:
                            await desk.ws_connect('/voice?source='+lan_id, headers=origin)
                        assert busy.value.status == 409
                        await control.send_json({'type':'end'})
                        assert (await device.receive_json(timeout=2))['type'] == 'standby'
                        async for _ in control:
                            pass
                    for _ in range(100):
                        if not (await (await desk.get('/status')).json())['busy']:
                            break
                        await asyncio.sleep(.01)
                    else:
                        pytest.fail('外出通话没有释放采集位置')
                async with desk.post('/api/phone-remote', data='', headers=origin) as disabled:
                    assert (await disabled.json())['url'] == ''
                assert not (tmp_path/'phone-tls'/'remote-ip').exists()
                assert (await (await desk.get('/api/capture-sources')).json())['phones'] == [lan_id]
                async with desk.ws_connect('/voice?source='+lan_id, headers=origin) as control:
                    assert (await lan_link.receive_json(timeout=3))['type'] == 'start'
                    assert (await control.receive_json(timeout=3))['type'] == 'ready'
                    await control.send_json({'type':'end'})
        for port in (listener.port, remote_port):
            with pytest.raises(OSError):
                await asyncio.open_connection('127.0.0.1', port)

    asyncio.run(asyncio.wait_for(run(), 30))


def test_new_source_uses_the_same_exclusive_capture_slot():
    from jshi.app.capture import CaptureSource, CaptureSources, DESKTOP

    inputs = CaptureSources()
    cameras = [CaptureSource('network_camera', 'room-a'), CaptureSource('network_camera', 'room-b')]
    first = inputs.acquire(cameras[0], 'first')
    assert inputs.resolve(first.source, first.token) is None
    first.accepting = True
    for other in [DESKTOP, *cameras]:
        with pytest.raises(RuntimeError):
            inputs.acquire(other, 'overlap')
    assert inputs.resolve(cameras[1], first.token) is None
    assert inputs.resolve(cameras[0], first.token) is first
    inputs.release(first)
    second = inputs.acquire(cameras[0], 'second')
    second.accepting = True
    inputs.release(first)
    assert inputs.resolve(cameras[0], first.token) is None
    assert inputs.resolve(cameras[0], second.token) is second


def test_phone_echo_preserves_near_speech_and_removes_delayed_phone_playback():
    np = pytest.importorskip('numpy')
    from jshi.voice.playback_echo import PlaybackEcho

    rng = np.random.default_rng(15)
    rate = 16_000
    total = rate * 7
    def speech(length):
        return np.convolve(rng.normal(0, 4400, length), np.ones(3) / 3, 'same').astype('<i2')
    reference = speech(total)
    reflected = .55 * np.roll(reference, 830) + .16 * np.roll(reference, 1050)
    near = np.zeros(total)
    near[64000:80000] = speech(rate)
    mic = (near + reflected).astype('<i2')
    echo = PlaybackEcho()
    assert echo.clean(mic[:320].tobytes()) == mic[:320].tobytes()
    cleaned = bytearray()
    sustained = []
    for i in range(0, total, 320):
        echo.reference(reference[i:i+320].tobytes())
        frame = echo.clean(mic[i:i+320].tobytes())
        cleaned.extend(frame)
        if echo.activity(frame) == {'type':'speech_start', 'level':'sustained'}:
            sustained.append(i/rate)
    assert len(sustained) == 1 and 4 <= sustained[0] < 5
    output = np.frombuffer(cleaned, '<i2').astype(float)
    def rms(x):
        return np.sqrt(np.mean(x*x))
    assert rms(output[3200:14400]) < .2 * rms(reflected[3200:14400])
    assert rms(output[40000:62000]) < .18 * rms(reflected[40000:62000])
    # With a second speaker present, their utterance remains correlated, even with DSP frame delay.
    near_only = near[66000:76000]
    candidate = output[66000:76800]
    peak = np.max(np.correlate(candidate, near_only, 'valid')) / np.dot(near_only, near_only)
    assert peak > .5


def test_native_aec_already_removed_reply_preserves_unrelated_speech():
    import numpy as np
    from jshi.voice.playback_echo import PlaybackEcho

    rng = np.random.default_rng(384)
    echo = PlaybackEcho()
    for _ in range(70):
        far = rng.normal(0, 2200, 320).astype('<i2').tobytes()
        near = rng.normal(0, 1200, 320).astype('<i2').tobytes()
        echo.reference(far)
        assert echo.clean(near) == near


def test_phone_capture_drains_bursts_and_stops_on_a_stalled_consumer(monkeypatch):
    from unittest.mock import AsyncMock
    from aiohttp import WSMessage, WSMsgType
    from jshi.app import peripheral

    async def run():
        peer = peripheral.Peripheral(None, None)
        peer.controller = SimpleNamespace(closed=False, send_json=AsyncMock(), close=AsyncMock())
        peer.session = SimpleNamespace(accepting=True)
        peer.audio_ready = True
        peer.queue = asyncio.Queue(maxsize=12)
        packets = [WSMessage(WSMsgType.BINARY, bytes([n])*640, '') for n in range(26)]

        async def burst():
            for packet in packets:
                await peer.incoming(packet)

        producer = asyncio.create_task(burst())
        await asyncio.sleep(.025)
        assert peer.queue.full() and not producer.done()
        received = [await asyncio.wait_for(peer.queue.get(), 1) for _ in packets]
        await producer
        assert received == packets and peer.session.accepting
        monkeypatch.setattr(peripheral, 'DRAIN_TIMEOUT_SECONDS', .01)
        for packet in packets[:13]:
            await peer.incoming(packet)
        assert not peer.session.accepting
        peer.controller.close.assert_awaited_once()

    asyncio.run(run())
