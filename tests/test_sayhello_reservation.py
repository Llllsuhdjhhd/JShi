"""Stopping speech must not allow a pending reservation to outlive its receipt."""
import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation
from jshi.app.voice_receipts import WatchRefs
from jshi.models import ResponseItem
from jshi.situation import field_journal, field_watches
from jshi.situation.environment import FieldInbox
from jshi.situation.store import SituationStore
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize("blocked_segment", [0, 1])
def test_stop_waits_for_pending_watch_reservation_before_settling(
    process, tmp_path, monkeypatch, blocked_segment,
):
    store = SituationStore(tmp_path / "field.db")
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    port = FieldInbox(store)
    port.sayhello = process.sayhello
    monkeypatch.setattr(process, "vision", SimpleNamespace(field_organizer=port))
    port.apply_watches("stone", "s", [
        {"操作": "新增", "要做的事": goal, "触发条件": "出门"} for goal in ("请拿钥匙", "请带伞")
    ])
    reserve = port.reserve_watch_speech
    settle = port.settle_watch_speech
    entered, resume, settled, reserved = Event(), Event(), Event(), Event()
    sequence = iter((0, 1))

    def delayed_reserve(*args):
        if next(sequence) != blocked_segment:
            return reserve(*args)
        entered.set()
        assert resume.wait(5)
        try:
            return reserve(*args)
        finally:
            reserved.set()

    def observe_settlement(*args):
        try:
            return settle(*args)
        finally:
            settled.set()

    monkeypatch.setattr(port, "reserve_watch_speech", delayed_reserve)
    monkeypatch.setattr(port, "settle_watch_speech", observe_settlement)

    async def run():
        voice = VoiceConversation(process, "stone", FakeCloud(), AsyncMock(), session_id="s")
        try:
            voice._watch_turns["jev"] = WatchRefs({1: 1, 2: 1})
            items = (ResponseItem("verbal", "请拿钥匙。请带伞。", ("lux-id",)),)
            await voice._start_plan(items, "lux-id", voice.epoch, "jev")
            assert await asyncio.to_thread(entered.wait, 3)
            reply = voice.delivery.current
            if blocked_segment:
                await voice.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase="completed"))
            await voice.apply_reviewed_playback(reply.reply_id, "stop")
            assert reply.state == "stopped"
            settled_before_reservation = await asyncio.to_thread(settled.wait, 0.1)
            resume.set()
            assert await asyncio.to_thread(reserved.wait, 3)
            await voice.tts_task
            await asyncio.gather(*voice.background_tasks)
            assert settled.is_set() and not settled_before_reservation
            with store._transaction() as db:
                rows = [tuple(r) for r in db.execute("select status,delivery_id from field_watches order by id")]
            pending = (field_watches.OPEN, "")
            assert rows == [(field_watches.DONE, reply.reply_id) if blocked_segment else pending, pending]
        finally:
            resume.set()
            await voice.close()

    asyncio.run(run())
