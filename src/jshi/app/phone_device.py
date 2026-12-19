"""HTTPS device listener. The desktop application owns recognition and playback state."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import socket
import ssl
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time
from contextlib import suppress

from aiohttp import web

from .capture import CaptureSource
from .peripheral import Peripheral


PHONE_EXPRESSIONS = frozenset({
    'wait', 'idle', 'listen', 'think', 'speak', 'happy', 'curious', 'concerned', 'surprised', 'sleep',
    'excited', 'shy', 'proud', 'sad', 'skeptical', 'focused', 'sleepy', 'amused',
    'blink', 'wink', 'nod', 'shake', 'tilt', 'wave', 'bow', 'bounce',
})
SCREEN_EXPRESSIONS = {
    '屏幕微笑': 'happy', '屏幕点头': 'nod', '屏幕注视': 'listen', '屏幕平静': 'idle',
    '屏幕摇头': 'shake', '屏幕疑惑': 'curious', '屏幕关切': 'concerned',
}


class PhoneExpressionSocket(web.WebSocketResponse):
    def __init__(self, *, gaze):
        super().__init__(max_msg_size=1024, heartbeat=15)
        self.gaze = gaze


class PhoneExpressionDisplays:
    def __init__(self):
        self.sockets = {}

    def online(self):
        return {key: ws for key, ws in self.sockets.copy().items() if ws.prepared and not ws.closed}

    def target(self, device_id=''):
        available = self.online()
        if device_id:
            return device_id if device_id in available else ''
        return next(iter(available)) if len(available) == 1 else ''

    async def send_gaze(self, device_id, event):
        # A position belongs only to the phone whose camera measured it.
        ws = self.sockets.get(device_id)
        if ws is not None and ws.prepared and not ws.closed and ws.gaze:
            await ws.send_json(event)

    async def present(self, actions, device_id=''):
        ws = self.sockets.get(self.target(device_id))
        if ws is None:
            return
        for action in actions:
            expression = SCREEN_EXPRESSIONS.get(action)
            if expression is None:
                continue
            event = {'type':'expression', 'expression':expression}
            if expression in {'happy', 'curious', 'concerned', 'listen'}:
                event['duration_ms'] = 800 if expression == 'listen' else 2700
            with suppress(ConnectionError, TimeoutError):
                await asyncio.wait_for(ws.send_json(event), .25)


def _can_bind(ip):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        probe.bind((ip, 0))
    except OSError:
        return False
    else:
        return True
    finally:
        probe.close()


@dataclass
class PhoneListener:
    host: str
    port: int
    tls: ssl.SSLContext
    code: str
    bind: str = ''

    @classmethod
    def from_args(cls, args):
        if not getattr(args, 'phone', None):
            return None
        if bool(args.phone_cert) != bool(args.phone_key):
            raise SystemExit('--phone-cert 与 --phone-key 需要同时指定。')
        if not 1 <= args.phone_port <= 65535 or args.phone_port == args.port:
            raise SystemExit('手机端口应在 1–65535 之间，并与桌面端口不同。')
        raw = str(args.phone).strip()
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            address = None
        # The certificate name is the address the phone opens. A public address is
        # not on this machine, so using it replaces the LAN certificate and the
        # phone can no longer open the Wi-Fi address either.
        if address is None or address.is_unspecified or address.is_multicast or not (
                address.is_loopback or _can_bind(str(address))):
            raise SystemExit('--phone 请填写本机当前的局域网地址。')
        host = str(address)
        bind = host
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        cert, key = args.phone_cert, args.phone_key
        if not cert:
            from .phone_tls import local_certificate
            try:
                cert, key, ca = local_certificate(args.data_dir/'phone-tls', host)
            except (OSError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
            print(f'首次连接请将公开证书 {ca} 传到 iPhone，安装并开启完全信任。')
        tls.load_cert_chain(cert, key)
        return cls(host, args.phone_port, tls, f'{secrets.randbelow(10**8):08d}', bind)

    @property
    def url(self):
        host = f'[{self.host}]' if ':' in self.host else self.host
        return f'https://{host}:{self.port}/'


class PhoneCallSocket(web.WebSocketResponse):
    """The handset needs call status only. Media is on its paired device link."""
    async def send_json(self, event, **kwargs):
        if event['type'] == 'ready':
            await super().send_json({'type':'ready'})
        elif event['type'] in {'notice', 'device_status'}:
            await super().send_json({'type':event['type'], 'text':event.get('text', '')})


def create_device_app(code, devices, submit_frame, vision_config, *, captures, expressions=None, start_call=None):
    cookie_name = 'jshi_phone'
    signing_key = secrets.token_bytes(32)
    attempts = deque()
    uploading = set()
    sockets = set()
    if expressions is None:
        expressions = {}
    max_bytes = vision_config.max_image_bytes if vision_config else 1024
    app = web.Application(client_max_size=max(max_bytes + 1, 4096))

    def signature(value):
        return hmac.digest(signing_key, value.encode(), hashlib.sha256).hex()

    def paired(request):
        value, _, mac = request.cookies.get(cookie_name, '').partition('.')
        return len(value) == 32 and hmac.compare_digest(signature(value).encode(), mac.encode())

    def authorize(request):
        if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
            raise web.HTTPForbidden(text='设备连接需要同源请求')
        if not paired(request):
            raise web.HTTPUnauthorized(text='请先输入主机上的配对码')

    async def pair(request):
        if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
            raise web.HTTPForbidden()
        if request.content_length is not None and request.content_length != 8:
            raise web.HTTPBadRequest(text='配对码为八位数字')
        supplied = await request.read()
        now = monotonic()
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= 10:
            raise web.HTTPTooManyRequests(text='请在一分钟后重试')
        if not hmac.compare_digest(supplied, code.encode()):
            attempts.append(now)
            raise web.HTTPUnauthorized(text='配对码有误')
        value = secrets.token_hex(16)
        response = web.json_response({'paired': True})
        response.set_cookie(cookie_name, f'{value}.{signature(value)}', secure=True,
                            httponly=True, samesite='Strict', path='/')
        return response

    def source(request):
        owner = request.cookies[cookie_name]
        return CaptureSource('phone', hashlib.sha256(owner.encode()).hexdigest()[:16])

    async def info(request):
        from jshi.capabilities import video_review_capability
        is_paired = paired(request)
        state = 'available'
        if is_paired and captures.active:
            state = 'this_device' if captures.active and captures.active.source == source(request) else 'in_use'
        return web.json_response({'paired': is_paired, 'server_time': time(), 'voice_state': state,
            'mobile_calls': start_call is not None,
            'gaze_supported': bool(vision_config and (vision_config.face_enabled or vision_config.detector == 'yolo')),
            'min_interval': vision_config.sample_seconds if vision_config else None,
            'fixed_interval': vision_config.sample_seconds if vision_config and vision_config.five_frame else None,
            'video_review':video_review_capability(vision_config)},
            headers={'Cache-Control': 'no-store'})

    async def peripheral(request):
        authorize(request)
        device = source(request)
        if device.device_id in devices:
            raise web.HTTPConflict(text='该手机已有设备页面在线')
        ws = web.WebSocketResponse(max_msg_size=32768, heartbeat=15)
        peer = Peripheral(device, ws, playback=request.query.get('playback') == '1')
        devices[device.device_id] = peer
        sockets.add(ws)
        try:
            await ws.prepare(request)
            await ws.send_json({'type':'available', 'device_id':device.device_id})
            async for message in ws:
                await peer.incoming(message)
        finally:
            sockets.discard(ws)
            devices.pop(device.device_id, None)
            with suppress(ConnectionError):
                await peer.lost()
        return ws

    async def call(request):
        authorize(request)
        mode = request.query.get('mode')
        if mode not in ('voice', 'video') or set(request.query) != {'mode'}:
            raise web.HTTPBadRequest(text='请选择语音或视频')
        if mode == 'video' and vision_config is None:
            raise web.HTTPConflict(text='主机没有开启视觉')
        peer = devices.get(source(request).device_id)
        if peer is None or not peer.socket.prepared or peer.socket.closed:
            raise web.HTTPConflict(text='请先启用手机设备')
        return await start_call(request, phone_peer=peer, video=mode == 'video')

    async def expression_link(request):
        authorize(request)
        device_id = source(request).device_id
        previous = expressions.get(device_id)
        if previous is not None and not previous.closed:
            raise web.HTTPConflict(text='该手机的表情页已经在线')
        ws = PhoneExpressionSocket(gaze=request.query.get('gaze') == '1')
        expressions[device_id] = ws
        sockets.add(ws)
        try:
            await ws.prepare(request)
            async for _ in ws:
                # This link receives display commands and carries no capture data.
                pass
        finally:
            sockets.discard(ws)
            if expressions.get(device_id) is ws:
                del expressions[device_id]
        return ws

    async def frame(request):
        authorize(request)
        device = source(request)
        session = captures.resolve(device, request.headers.get('X-Device-Stream'))
        peer = devices.get(device.device_id)
        camera_token = request.headers.get('X-Device-Camera', '')
        def camera_active():
            return bool(peer and camera_token and peer.camera_token == camera_token and peer.session is session)
        if session is None or not camera_active():
            raise web.HTTPConflict(text='本次设备连接已结束')
        if submit_frame is None:
            raise web.HTTPServiceUnavailable(text='主机没有开启视觉')
        lens = request.headers.get('X-Device-Lens')
        if lens not in ('user', 'environment') or request.content_type not in ('image/jpeg','video/webm','video/mp4'):
            raise web.HTTPBadRequest(text='需要镜头来源与有效画面格式')
        if 'X-Captured-At' not in request.headers:
            raise web.HTTPBadRequest(text='缺少画面采集时间')
        upload = (session, request.content_type.startswith('video/'))
        if upload in uploading:
            raise web.HTTPTooManyRequests(text='上一帧仍在接收')
        uploading.add(upload)
        try:
            return await submit_frame(request, source=f'phone-{device.device_id}-{lens}',
                                      session=session, max_age=5, channel_active=camera_active)
        finally:
            uploading.discard(upload)

    assets = {'/': 'phone.html', **{'/' + name: name for name in (
        'phone.js', 'recent_video.js', 'device_preview.js', 'phone_camera.js', 'voice_capture.js',
        'phone_playback.js', 'phone_robot.js', 'phone_face.js', 'phone.css', 'phone_face.css', 'phone_offline.js', 'phone.webmanifest',
    )}}
    async def asset(request):
        return web.FileResponse(Path(__file__).with_name(assets[request.path]),
            headers={'Cache-Control': 'no-cache', 'Referrer-Policy': 'no-referrer',
                     'X-Content-Type-Options': 'nosniff'})
    app.router.add_static('/avatar/audio/', Path(__file__).with_name('avatar') / 'audio')
    for path in assets:
        app.router.add_get(path, asset)
    app.router.add_post('/pair', pair)
    app.router.add_get('/api/device', info)
    app.router.add_get('/device-link', peripheral)
    if start_call is not None:
        app.router.add_get('/device-call', call)
    app.router.add_get('/expression-link', expression_link)
    app.router.add_post('/api/device/frame', frame)

    async def shutdown(app):
        await asyncio.gather(*(socket.close(code=1001) for socket in sockets))
    app.on_shutdown.append(shutdown)
    return app


def install_listener(desktop, config, devices, submit_frame, vision_config, *, captures, displays, start_call, certificate_root):
    device = create_device_app(config.code, devices, submit_frame, vision_config, captures=captures,
                               expressions=displays.sockets)

    async def show_expression(request):
        origin = f'{request.scheme}://{request.host}'
        browser_origin = request.headers.get('Origin')
        if browser_origin is not None and browser_origin != origin:
            raise web.HTTPForbidden(text='表情指令需要同源请求')
        if request.content_type != 'application/json' or request.content_length is None or request.content_length > 1024:
            raise web.HTTPBadRequest(text='请提交 1 KB 以内的 JSON 表情指令')
        try:
            command = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text='无效的 JSON 表情指令') from None
        if not isinstance(command, dict) or command.keys() - {'expression', 'duration_ms', 'device_id'}:
            raise web.HTTPBadRequest(text='无效的表情指令字段')
        name = command.get('expression')
        expression = SCREEN_EXPRESSIONS.get(name, name) if isinstance(name, str) else ''
        if expression not in PHONE_EXPRESSIONS:
            raise web.HTTPBadRequest(text='未知表情动作')
        event = {'type': 'expression', 'expression': expression}
        if 'duration_ms' in command:
            duration = command['duration_ms']
            if type(duration) is not int or not 100 <= duration <= 120000:
                raise web.HTTPBadRequest(text='duration_ms 应为 100–120000 的整数')
            event['duration_ms'] = duration
        target = command.get('device_id')
        if target is not None and (not isinstance(target, str) or not target):
            raise web.HTTPBadRequest(text='device_id 应为设备编号')
        available = displays.online()
        if target is None:
            if len(available) != 1:
                return web.json_response({'devices': list(available)}, status=409)
            target = next(iter(available))
        ws = available.get(target)
        if ws is None:
            raise web.HTTPConflict(text='指定手机的表情页未在线')
        try:
            await asyncio.wait_for(ws.send_json(event), 1)
        except (ConnectionError, TimeoutError):
            raise web.HTTPConflict(text='手机表情指令发送失败') from None
        return web.json_response({'device_id': target, 'expression': expression}, status=202)

    desktop.router.add_post('/api/phone-expression', show_expression)
    async def serve(app):
        runner = web.AppRunner(device, shutdown_timeout=5)
        await runner.setup()
        try:
            site = web.TCPSite(runner, config.bind or config.host, config.port, ssl_context=config.tls)
            await site.start()
            print(f'手机设备入口 {config.url}   配对码 {config.code}', flush=True)
            yield
        finally:
            await runner.cleanup()
    desktop.cleanup_ctx.append(serve)

    from .phone_remote import install_remote_phone
    install_remote_phone(desktop, config, certificate_root, lambda: create_device_app(config.code, {}, submit_frame,
                         vision_config, captures=captures, expressions=displays.sockets, start_call=start_call))
