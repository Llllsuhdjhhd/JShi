"""Activity signals share the authenticated call, without a copy of the turn."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip('aiohttp')
from aiohttp import WSMessage, WSMsgType

from jshi.app.peripheral import Peripheral


def test_activity_is_opt_in_and_bound_to_the_audio_stream():
    async def run():
        phone = SimpleNamespace(send_json=AsyncMock())
        controller = SimpleNamespace(send_json=AsyncMock())
        peer = Peripheral(None, phone, playback=True)
        peer.session = SimpleNamespace(token='live', accepting=True)
        peer.controller = controller
        peer.queue = asyncio.Queue()

        async def receive(kind, **fields):
            event = {'type': kind, 'stream': 'live', **fields}
            await peer.incoming(WSMessage(WSMsgType.TEXT, json.dumps(event), ''))

        thinking = {'type': 'thinking', 'source': 'private'}
        await receive('started')
        await receive('started', stream='old', display_activity=True)
        await receive('speech_start')
        await peer.deliver(thinking, controller)
        phone.send_json.assert_not_awaited()
        controller.send_json.assert_awaited_with(thinking)

        await receive('started', display_activity=True)
        await receive('speech_start', stream='old')
        await peer.deliver(thinking, SimpleNamespace(send_json=AsyncMock()))
        phone.send_json.assert_not_awaited()
        await receive('speech_start')
        await receive('speech_end')
        await peer.deliver(thinking, controller)
        await peer.deliver({'type': 'turn_complete', 'input_ids': ['private'], 'outcome': 'cancelled'}, controller)
        peer.session.accepting = False
        await peer.deliver(thinking, controller)
        assert [call.args[0] for call in phone.send_json.await_args_list] == [
            {'type': 'phone_listening', 'stream': 'live', 'active': True},
            {'type': 'phone_listening', 'stream': 'live', 'active': False},
            {'type': 'thinking', 'stream': 'live'},
            {'type': 'turn_complete', 'stream': 'live'},
        ]

    asyncio.run(run())
