"""An accepted JEV result has a delivery opportunity before the serial main worker."""
import asyncio
from time import monotonic

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.voice.jev import VoiceJEV
from tests.test_voice import FakeCloud, process
from tests.test_voice_work_queue import judge_entry
from tests.test_slow_work_delivery import question


@pytest.mark.parametrize('route,old_work,speaking', [
    ('self_reply', False, False),
    ('main', False, False),
    ('main', True, False),
    ('main', False, True),
])
def test_judged_speech_with_serial_main_worker_unavailable(process, monkeypatch, route, old_work, speaking):
    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        session = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(mode='split'))
        # Stop only the test consumer. The entry, handoff and player use the normal session.
        session.turn_worker.cancel()
        await asyncio.gather(session.turn_worker, return_exceptions=True)
        try:
            if old_work:
                session.turn_sequence = 1
                work = session.slow_work.open((session.epoch, 1), question('还有哪些安排？', 'prior'))
            reply = '在。' if route == 'self_reply' else '嗯。'
            decision = {'route': route, 'ms': 0, 'main_prompt_hint': {'level': 3},
                        'direct_reply' if route == 'self_reply' else 'waiting_reply': reply}
            if old_work:
                decision['work_coverage'] = {'W1': {'scope': 'partial', 'remaining': '待核实安排'}}
            judge_entry(session, monkeypatch, lambda number, cards: decision)
            session.speech_active = lambda: speaking
            speaker = SpeakerEvidence('mic', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
            utterance = SceneUtterance('匠石，在吗？', speaker, 0, 900, input_id='current')
            session.scene.append(utterance)
            session.input_idle.clear()
            session.judge_pending.append({'current': [utterance], 'track_id': 'mic', 'queued': 0,
                                         'expression_complete': True, 'collection_trigger': 'pause',
                                         'queued_at': monotonic()})
            session.judge_ready.set()
            await asyncio.wait_for(session.input_idle.wait(), 3)
            assert [m['text'] for m in messages if m['type'] == 'reply'] == ([] if speaking else [reply])
            assert session.turn_queue.qsize() == int(route == 'main')
            assert not process.cognition.requests
            if old_work:
                assert work.coverage and not work.delivered
            if speaking:
                session.speech_active = lambda: False
            session.turn_worker = asyncio.create_task(session._turns())
            await asyncio.wait_for(session.turn_queue.join(), 3)
            if route == 'main':
                assert process.cognition.requests
                assert sum(m['type'] == 'reply' and m['text'] == reply for m in messages) == int(not speaking)
                if not speaking:
                    ack = session.delivery.current
                    if session.tts_task:
                        await session.tts_task
                    for phase in ('started', 'completed'):
                        await session.acknowledge({'reply_id': ack.reply_id, 'segment': 0, 'phase': phase})
                    assert any(m['type'] == 'reply' and m['text'] != reply for m in messages)
            else:
                assert not process.cognition.requests
        finally:
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize('player,work,expected', [
    ('idle', True, True), ('queued', True, False), ('playing', True, False),
    ('paused', True, False), ('idle', False, False),
])
def test_ack_permission_during_review_depends_on_the_player(process, player, work, expected):
    from jshi.app.voice_judge import JudgeMaterial

    async def run():
        async def send(message):
            pass

        session = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(mode='split'))
        try:
            session.active_turn = {'state': 'thinking', 'input': '上一轮的问题'}
            if work:
                session.slow_work.open((session.epoch, 1), question('上一轮的问题', 'prior'))
            if player != 'idle':
                delivery = session.delivery.begin('上一轮的答复。', 'lux-id')
                if player in ('playing', 'paused'):
                    session.delivery.acknowledge(delivery.reply_id, 0, 'started')
                if player == 'paused':
                    session.delivery.pause()
            speaker = SpeakerEvidence('mic', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
            utterance = SceneUtterance('要想一想吗？', speaker, 0, 900, input_id='current')
            judged = JudgeMaterial((utterance,), speaker, False, None, monotonic(), 0)
            await session._judge_playback(judged)
            assert judged.delivery['state'] == ('thinking' if player == 'idle' else player)
            assert judged.delivery['waiting']['allowed'] is expected
        finally:
            await session.close()

    asyncio.run(run())


def test_waiting_ack_targets_selected_input_in_mixed_batch(process):
    from dataclasses import replace
    from tests.test_voice import envelope

    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        session = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            scene, _ = envelope(process, '同一批有两个人说话')
            a = SceneUtterance('匠石，你帮我想想。', SpeakerEvidence('a', 'alice'), 0, 800, input_id='a')
            b = SceneUtterance('我先走了。', SpeakerEvidence('b', 'bob'), 820, 1200, input_id='b')
            scene = replace(scene, current_utterances=(a, b))
            call = {'input_ids': ['a', 'b'], 'process_refs': ['I1'], 'waiting_reply': '嗯。'}
            await session._start_entry_ack(scene, call, session.epoch, session.feedback.revision)
            assert session.delivery.current.targets == (('alice',),)
            event = next(m for m in messages if m['type'] == 'jev_reply')
            assert event['input_ids'] == ['a']
        finally:
            await session.close()

    asyncio.run(run())
