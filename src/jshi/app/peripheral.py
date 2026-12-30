"""A connected peripheral supplies media to a desktop-owned conversation."""
import asyncio
import json
import logging
from contextlib import suppress
from secrets import token_urlsafe
from time import monotonic

from aiohttp import WSMessage, WSMsgType

from .capture import CaptureSource
from jshi.voice.playback_echo import PlaybackEcho


# Give the voice consumer time to drain a burst before ending capture.
DRAIN_TIMEOUT_SECONDS = 2.5


class PhoneAudioSender:
    """One ordered ASR writer per capture, separate from the microphone reader."""

    def __init__(self, session, report, *, capacity=200):
        # A frame is 20 ms, 640 bytes. Bound both backlog and individual sends
        # to four seconds. Never discard a frame and splice later speech onto it.
        self.session = session
        self.report = report
        self.queue = asyncio.Queue(maxsize=capacity)
        self.task = asyncio.create_task(self._send())

    def feed(self, pcm):
        if self.task.done():
            self.task.result()
            raise RuntimeError('语音识别上行已结束')
        try:
            self.queue.put_nowait((monotonic(), pcm))
        except asyncio.QueueFull:
            self._report(None, True)
            raise RuntimeError('语音识别上行持续积压，已停止采集以免语音错位') from None

    def _report(self, elapsed, stalled):
        from jshi.voice.timing import report_safely
        report_safely(self.report, 'phone_consumer_delay', {
            'operation': 'asr_send_audio', 'elapsed_ms': None if elapsed is None else round(elapsed * 1000),
            'queue_size': self.queue.qsize(), 'stalled': stalled})

    async def _send(self):
        while True:
            received, pcm = await self.queue.get()
            try:
                if pcm is None:
                    return
                started = monotonic()
                try:
                    remaining = 4 - (started - received)
                    if remaining <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(remaining):
                        await self.session.send_audio(pcm)
                except TimeoutError:
                    self._report(monotonic() - received, True)
                    raise RuntimeError('语音识别上行超时，采集已停止') from None
                if monotonic() - started >= .2:
                    self._report(monotonic() - started, False)
            finally:
                self.queue.task_done()

    async def drain(self):
        # Wait for the final in-flight frame before calling ASR.finish().
        # The queue may be full and the sender may already have failed.
        if not self.task.done():
            drained = asyncio.create_task(self.queue.join())
            try:
                await asyncio.wait((self.task, drained), return_when=asyncio.FIRST_COMPLETED)
                if not self.task.done():
                    self.queue.put_nowait((monotonic(), None))
            finally:
                drained.cancel()
                await asyncio.gather(drained, return_exceptions=True)
        await self.task

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


class Peripheral:
    def __init__(self, source: CaptureSource, socket, *, playback=False):
        self.source = source
        self.socket = socket
        self.session = None
        self.controller = None
        self.queue = None
        self.pump = None
        self.audio_ready = False
        self.camera_token = ''
        self.echo = None
        self.reference_frames = 0
        self.playback = playback
        self.display_activity = False
        self.stopping = False
        self.report = None
        self.consumer_stage = ''
        self.consumer_since = None

    async def attach(self, session, controller, *, handset_control=False, report=None):
        if self.socket.closed or self.session is not None:
            raise RuntimeError('手机来源暂不可用，请重新选择')
        self.session, self.controller = session, controller
        self.report = report
        self.stopping = False
        self.reference_frames = 0
        self.queue = asyncio.Queue(maxsize=12)
        self.pump = asyncio.create_task(self.read_controller(handset_control))
        await self.socket.send_json({'type':'start', 'stream':session.token})

    async def deliver(self, event, controller):
        """Keep the transcript on the controller and render audio only on its bound phone."""
        kind = event['type']
        activity = self.display_activity and kind in {'phone_listening', 'thinking', 'turn_complete'}
        if activity or kind in {'reply','audio','segment_end','audio_end','pause','resume','stop','block_next','clear_block'}:
            if self.stopping or self.session is None or self.controller is not controller or not self.session.accepting:
                return
            if activity:
                # Do not forward turn metadata, text or participant identifiers.
                packet = {'type': kind, 'stream': self.session.token}
                if kind == 'phone_listening':
                    packet['active'] = event.get('active') is True
            else:
                payload = {k:event[k] for k in ('type','reply_id','segment','rate','pcm','paused','permit_seq','reason_id','cleared')
                           if k in event}
                packet = {'type':'playback','stream':self.session.token,'event':payload}
            await self.socket.send_json(packet)
            if kind == 'audio':
                return
        await controller.send_json(event)

    async def read_controller(self, handset_control=False):
        try:
            async for message in self.controller:
                # PCM and microphone activity may only come from the selected peripheral.
                if message.type == WSMsgType.BINARY:
                    continue
                if message.type == WSMsgType.TEXT:
                    kind = message.json().get('type')
                    if handset_control and kind != 'end':
                        continue
                    if kind in {'speech_start','speech_end','audio_clock','played'}:
                        continue
                    if kind == 'end':
                        await self.standby()
                await self.queue.put(message)
        finally:
            if self.session is not None:
                await self.standby()
                await self.queue.put(None)

    async def standby(self):
        if self.stopping:
            return
        self.stopping = True
        self.audio_ready = False
        if not self.socket.closed:
            with suppress(ConnectionError):
                await self.socket.send_json({'type':'standby'})

    async def messages(self):
        session, queue = self.session, self.queue
        while (message := await queue.get()) is not None:
            if self.session is not session:
                return
            self.consumer_since = monotonic()
            self.consumer_stage = 'pcm' if message.type == WSMsgType.BINARY else 'control'
            try:
                yield message
            finally:
                if self.session is session:
                    self._report_delay(queue, False)
                    self.consumer_since = None
                    self.consumer_stage = ''

    def _report_delay(self, queue, stalled):
        if not self.report:
            return
        elapsed = round((monotonic() - self.consumer_since) * 1000) if self.consumer_since is not None else None
        if stalled or (elapsed is not None and elapsed >= 200):
            from jshi.voice.timing import report_safely
            report_safely(self.report, 'phone_consumer_delay', {
                'operation': self.consumer_stage or 'idle', 'elapsed_ms': elapsed,
                'queue_size': queue.qsize(), 'stalled': stalled})

    async def camera(self, enabled):
        self.camera_token = token_urlsafe(24) if enabled else ''
        await self.socket.send_json({'type':'camera', 'stream':self.session.token,
                                     'camera':self.camera_token})

    async def incoming(self, message):
        session = self.session
        if self.stopping or not session or not session.accepting:
            return
        cue = None
        if message.type == WSMsgType.TEXT:
            event = message.json()
            if event.get('stream') != session.token:
                return
            kind = event.get('type')
            if kind == 'started':
                if not self.audio_ready and event.get('echo_reference') is True:
                    self.echo = PlaybackEcho()
                self.display_activity = self.playback and event.get('display_activity') is True
                self.audio_ready = True
                return
            if kind == 'viseme':
                shape, reply = event.get('shape'), event.get('reply_id')
                if (self.playback and self.audio_ready and type(shape) is int and -1 <= shape < 14
                        and isinstance(reply, str) and 0 < len(reply) <= 128):
                    await self.controller.send_json({'type': 'phone_viseme', 'shape': shape, 'reply_id': reply})
                return
            if kind == 'played':
                if (not self.audio_ready or not isinstance(event.get('reply_id'), str)
                        or type(event.get('segment')) is not int or event['segment'] < 0
                        or event.get('phase') not in {'started','completed'}):
                    return
                await self.controller.send_json({k:event[k] for k in ('reply_id','segment','phase','browser_at_ms')
                                                 if k in event} | {'type':'phone_played'})
                await self.queue.put(message)
                return
            if kind == 'preview_signal':
                if self.camera_token and event.get('camera') == self.camera_token:
                    await self.controller.send_json({'type':'preview_signal','camera':self.camera_token,
                        'id':event.get('id'),'sdp':event.get('sdp'),'candidate':event.get('candidate')})
                return
            if kind == 'device_video':
                if self.camera_token and event.get('camera') == self.camera_token:
                    await self.controller.send_json({'type':kind,'text':str(event.get('text',''))[:80],
                                                     'sending':event.get('sending') is True})
                return
            if kind == 'device_status':
                await self.controller.send_json({'type':'device_status', 'text':str(event.get('text',''))[:200],
                                                 'muted':event.get('muted') is True})
                return
            if kind not in {'speech_start','speech_end','audio_clock'}:
                return
            if kind == 'audio_clock':
                # Snapshot here so later frames waiting in the voice queue cannot
                # be counted against an earlier report from the phone.
                clock = {'reference_frames_received': self.reference_frames, 'reference_filter_active': self.echo is not None}
                sent = event.get('reference_frames_sent')
                if type(sent) is int and 0 <= sent <= 2**53-1:
                    clock['reference_frames_sent'] = sent
                settings = event.get('track_settings')
                if isinstance(settings, dict):
                    actual = {key: settings[key] for key in ('echoCancellation', 'noiseSuppression', 'autoGainControl')
                              if type(settings.get(key)) is bool}
                    if settings.get('echoCancellation') in ('all', 'remote-only'):
                        actual['echoCancellation'] = settings['echoCancellation']
                    clock['track_settings'] = actual
                event['phone_audio'] = clock
                message = WSMessage(WSMsgType.TEXT, json.dumps(event), '')
            if self.echo and kind in {'speech_start','speech_end'}:
                return
            if kind in {'speech_start','speech_end'}:
                cue = event
        elif message.type != WSMsgType.BINARY:
            return
        if not self.audio_ready:
            return
        if message.type == WSMsgType.BINARY and len(message.data) != 640:
            if len(message.data) == 644 and message.data.startswith(PlaybackEcho.tag):
                self.reference_frames += 1
                if self.echo:
                    self.echo.reference(message.data[4:])
            return
        activity = None
        if self.echo and message.type == WSMsgType.BINARY and len(message.data) == 640:
            pcm = self.echo.clean(message.data)
            activity = self.echo.activity(pcm)
            cue = activity
            message = WSMessage(WSMsgType.BINARY, pcm, '')
        queue = self.queue
        if cue:
            await self.deliver({'type': 'phone_listening', 'active': cue['type'] == 'speech_start'}, self.controller)
        pending = [message]
        if activity:
            pending.insert(0, WSMessage(WSMsgType.TEXT, json.dumps(activity), ''))
        for item in pending:
            if self.session is not session or self.stopping or not session.accepting:
                return
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                try:
                    await asyncio.wait_for(queue.put(item), DRAIN_TIMEOUT_SECONDS)
                except TimeoutError:
                    if self.session is session and session.accepting and not self.stopping:
                        self._report_delay(queue, True)
                        logging.getLogger(__name__).warning(
                            'Phone capture queue stalled: depth=%d timeout=%.2fs', queue.qsize(), DRAIN_TIMEOUT_SECONDS)
                        await self.lost('手机声音传输积压，本次采集已停止')
                    return

    async def lost(self, reason='手机来源已断开，本次采集已停止'):
        if self.session:
            self.session.accepting = False
            if not self.controller.closed:
                try:
                    await self.controller.send_json({'type':'notice','text':reason})
                finally:
                    await self.controller.close(code=1001, message=reason.encode())

    async def detach(self, session):
        if self.session is not session:
            return
        self.session = None
        self.report = None
        self.consumer_since = None
        self.consumer_stage = ''
        self.audio_ready = False
        self.display_activity = False
        self.echo = None
        self.camera_token = ''
        self.pump.cancel()
        await asyncio.gather(self.pump, return_exceptions=True)
        self.controller = self.queue = self.pump = None
        await self.standby()
