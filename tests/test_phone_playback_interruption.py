import asyncio
from dataclasses import replace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.contracts import TimedWord, Transcript
from jshi.voice.playback_echo import PlaybackEcho
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('decision', ['stop', 'pause', 'keep'])
def test_phone_hold_waits_for_the_pending_decision(process, decision):
    async def run():
        events = []

        async def send(message):
            events.append(message['type'])

        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.entry_scheduler.schedule.asr_wait_s = .005
            reply = c.delivery.begin('原来的说明。', 'lux')
            c.delivery.acknowledge(reply.reply_id, 0, 'started')
            await c.phone_speech(True)
            c.input_idle.clear()
            await c.phone_speech(False)
            await asyncio.sleep(.04)
            assert reply.state == 'paused' and 'resume' not in events
            if decision != 'keep':
                await c.apply_reviewed_playback(reply.reply_id, decision)
            c.input_idle.set()
            await asyncio.wait_for(c._phone_pause_task, 1)
            assert events.count('resume') == int(decision == 'keep')
            assert reply.state == {'stop': 'stopped', 'pause': 'paused', 'keep': 'playing'}[decision]
        finally:
            await c.close()

    asyncio.run(run())


def rendered_opening():
    # 20:21:42 timing, relative to the played receipt. Reference/echo
    # evidence is synthetic since those PCM channels aren't archived.
    echo = PlaybackEcho()
    echo.played('a', 0, 'started', '对，我就在这台电脑里跑着。', 0)
    echo.render_evidence.extend((t, t < 1680, t < 1900, False) for t in range(0, 2240, 20))
    first = Transcript('对。', 'unknown', 96, 957, True, words=(TimedWord('对', 357, 437),))
    second = Transcript('我就在这。', 'unknown', 957, 2217, True, words=(
        TimedWord('我', 1237, 1317), TimedWord('就在', 1557, 1637), TimedWord('这', 1937, 2017)))
    return echo, first, second


def test_split_phone_echo_can_finish_after_stop_without_swallowing_corrections():
    echo, first, second = rendered_opening()
    assert not echo.confirmed_playback_echo(second)
    assert not echo.confirmed_playback_echo(first, claim=lambda start, end: False)
    assert not echo.confirmed_playback_echo(second)
    assert echo.confirmed_playback_echo(first)['split_opening']
    echo.finish_opening('a', 1680)
    assert echo.confirmed_playback_echo(second)['split_continuation']
    for changes in (dict(overlap=True), dict(voiceprint_id='lux'), dict(words=()),
                    dict(replaces_input_ids=('a',)), dict(start_ms=990),
                    dict(text='我在这啊。'), dict(final=False), dict(audio_kind='mixed')):
        assert not echo.confirmed_playback_echo(replace(second, **changes))
    echo.render_evidence[-1] = (2200, False, False, True)
    assert not echo.confirmed_playback_echo(second)


def test_short_replies_need_independent_acoustic_and_word_timing_evidence():
    echo, first, second = rendered_opening()
    for changes in (dict(words=()), dict(voiceprint_id='lux'), dict(overlap=True),
                    dict(words=(TimedWord('对', 32, 80),))):
        assert not echo.confirmed_playback_echo(replace(first, **changes))
    echo.render_evidence[21] = (420, True, True, True)
    assert not echo.confirmed_playback_echo(first)
    assert not echo.confirmed_playback_echo(second)
    echo, first, second = rendered_opening()
    echo.finish_opening('a', 1420)
    assert echo.confirmed_playback_echo(first)
    assert not echo.confirmed_playback_echo(second)
    echo.played('b', 0, 'started', '另一句。', 1600)
    assert not echo.confirmed_playback_echo(second)
    echo, first, _ = rendered_opening()
    echo.render_evidence.clear()
    assert not echo.confirmed_playback_echo(first)
