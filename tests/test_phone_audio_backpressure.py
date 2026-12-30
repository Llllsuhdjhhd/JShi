"""Playback persistence and a slow upstream must not occupy the phone reader."""
import asyncio
from contextlib import closing
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMessage, WSMsgType
import pytest

from jshi.app.peripheral import Peripheral, PhoneAudioSender
from jshi.app.voice import VoiceConversation
from tests.test_voice import FakeCloud, process


def test_live_receipt_publishes_before_database_and_still_drains_in_order(process, monkeypatch):
    async def run():
        voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        pending, release, writes = Event(), Event(), []
        def prior():
            pending.set()
            assert release.wait(4)
            writes.append('first')
        def persist(subject, activity, words, *, medium, receipt_id):
            writes.append((activity, words, receipt_id))
        monkeypatch.setattr(process.situation_questions, 'acknowledge', persist)
        d = voice.delivery.begin('听到了。', 'lux-id')
        voice.delivery.generated(d.reply_id)
        voice.reply_epochs[d.reply_id] = 'jev-reply'
        voice.direct_reply_ids.add(d.reply_id)
        try:
            voice._receipt_worker(d.reply_id, prior)
            assert await asyncio.to_thread(pending.wait, 1)
            await asyncio.wait_for(voice.acknowledge(dict(reply_id=d.reply_id, phase='completed', segment=0),
                                                      wait_for_ledger=False), 1)
            assert d.state == 'completed' and voice.played_history[-1]['text'] == '听到了。'
            assert not writes
        finally:
            release.set()
            await voice.close()
        assert writes == ['first', ('jev-reply', '听到了。', d.reply_id)]
        assert not voice._receipt_tasks
    asyncio.run(run())


def test_ordinary_reply_does_not_take_question_write_lock(process):
    ledger = process.situation_questions
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute('begin immediate')
        assert not ledger.acknowledge('stone', 'no-question', '普通答复。', medium='audio', receipt_id='r')


def test_phone_sender_can_absorb_a_burst_and_drain_before_final():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        received = []
        async def send(frame):
            entered.set()
            await release.wait()
            received.append(frame)
        sender = PhoneAudioSender(SimpleNamespace(send_audio=send), None)
        frames = [bytes([i])*640 for i in range(150)]
        try:
            sender.feed(frames[0])
            await asyncio.wait_for(entered.wait(), 1)
            for frame in frames[1:]:
                sender.feed(frame)
            draining = asyncio.create_task(sender.drain())
            await asyncio.sleep(0)
            assert not received and not draining.done()
            release.set()
            await asyncio.wait_for(draining, 1)
            assert received == frames
        finally:
            await sender.close()
        assert sender.task.done()
    asyncio.run(run())


def test_asr_failure_cannot_hang_drain_or_silently_splice_audio():
    async def run():
        async def fail(_):
            raise OSError('ASR disconnected')
        sender = PhoneAudioSender(SimpleNamespace(send_audio=fail), None)
        try:
            sender.feed(b'first')
            sender.feed(b'second')
            with pytest.raises(OSError, match='ASR disconnected'):
                await asyncio.wait_for(sender.drain(), 1)
            with pytest.raises(OSError):
                sender.feed(b'late')
        finally:
            await sender.close()
    asyncio.run(run())


def test_phone_asr_backlog_bounded_and_reported():
    async def run():
        rows = []
        sender = PhoneAudioSender(SimpleNamespace(), lambda kind, row: rows.append(row), capacity=1)
        try:
            sender.feed(b'first')
            with pytest.raises(RuntimeError, match='上行持续积压'):
                sender.feed(b'overflow')
            assert rows[0]['stalled'] and rows[0]['operation'] == 'asr_send_audio'
            assert rows[0]['elapsed_ms'] is None
        finally:
            await sender.close()
    asyncio.run(run())


def test_phone_sender_never_submits_an_already_stale_frame(monkeypatch):
    from jshi.app import peripheral
    async def run():
        clock = [100.]
        monkeypatch.setattr(peripheral, 'monotonic', lambda: clock[0])
        session = SimpleNamespace(send_audio=AsyncMock())
        rows = []
        sender = PhoneAudioSender(session, lambda kind, row: rows.append(row))
        try:
            sender.feed(b'old')
            clock[0] += 5
            with pytest.raises(RuntimeError, match='上行超时'):
                await sender.drain()
            session.send_audio.assert_not_awaited()
            assert rows[0]['stalled'] and rows[0]['elapsed_ms'] == 5000
        finally:
            await sender.close()
    asyncio.run(run())


def test_phone_capture_timeout_reports_which_operation_blocked(monkeypatch):
    from jshi.app import peripheral
    monkeypatch.setattr(peripheral, 'DRAIN_TIMEOUT_SECONDS', .02)
    async def run():
        peer = Peripheral(None, None)
        records = []
        peer.report = lambda kind, row: records.append((kind, row))
        peer.controller = SimpleNamespace(closed=False, send_json=AsyncMock(), close=AsyncMock())
        peer.session = SimpleNamespace(accepting=True)
        peer.queue = asyncio.Queue(maxsize=1)
        peer.audio_ready = True
        m = WSMessage(WSMsgType.BINARY, bytes(640), '')
        messages = peer.messages()
        try:
            await peer.incoming(m)
            assert await anext(messages) == m
            peer.consumer_stage = 'playback_ack'
            await peer.incoming(m)
            await peer.incoming(m)
            assert not peer.session.accepting
            kind, data = records[0]
            assert kind == 'phone_consumer_delay' and data['operation'] == 'playback_ack'
            assert data['queue_size'] == 1 and data['stalled']
        finally:
            await messages.aclose()
    asyncio.run(run())
