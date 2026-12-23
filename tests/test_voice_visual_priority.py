"""Speech, spontaneous visual review and the actual playback receipt."""
import asyncio
from threading import Event
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice_judge import JudgeMaterial
from jshi.core.envelope import SpeakerEvidence
from jshi.models import ModelResponse
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation, run
from tests.test_visual_voice_participation import heard, session
from tests.test_voice import process


async def speech_snapshot(c, at):
    speaker = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
    line = heard(c, at, 'line', speaker, '几点钟了？')
    c.input_records['line']['asr_timing'] = {'audio_end_received_at_ms': at * 1000}
    judgment = JudgeMaterial((line,), speaker, False, None, monotonic(), time()*1000)
    await c._judge_playback(judgment)
    return judgment


@pytest.mark.parametrize('route', ['speak', 'main'])
def test_speech_takes_priority_over_uncommitted_visual_review(process, tmp_path, route):
    async def scenario():
        started, finish = Event(), Event()

        def generate(request):
            started.set()
            assert finish.wait(4)
            return ModelResponse(text='{"route":"' + route + '","recipient":"现场","expression":"现在方便吗？"}',
                                 model='test')

        c, env, _, at = session(process, tmp_path)
        c.jev = VoiceJEV(SimpleNamespace(generate=generate), fallback_models=[])
        c._direct_reply = AsyncMock()
        c.wake_batches[env.input_id] = ((), (), env.speaker.object_id)
        c.turn_queue.put_nowait((env, c.epoch))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            judgment = await speech_snapshot(c, at)
            assert judgment.delivery['state'] in {'idle', 'completed'}
            assert c._early_permission(judgment)
            # Even after the voice judgment finishes, the old visual question
            # must not regain the floor or proceed into main cognition.
            finish.set()
            await asyncio.wait_for(c.turn_queue.join(), 3)
            c._direct_reply.assert_not_awaited()
            assert not process.cognition.requests
            assert c.active_turn is None
            c.active_turn = {'state': 'thinking', 'input': '主认知'}
            assert (await speech_snapshot(c, at)).delivery['state'] == 'thinking'
        finally:
            finish.set()
            await c.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['late', 'ordinary', 'earlier', 'keep', 'unconfirmed'])
def test_only_a_confirmed_late_visual_redirect_can_reuse_the_fast_answer(process, tmp_path, case):
    async def scenario():
        c, _, _, at = session(process, tmp_path)
        try:
            d = c.delivery.begin('你现在方便吗？', 'scene')
            c.delivery.acknowledge(d.reply_id, 0, 'started')
            d.started_at_ms = at * 1000 + (-200 if case == 'earlier' else 200)
            c.reply_epochs[d.reply_id] = 'scene'
            c.voice_timings['scene'] = (monotonic(), {'jev_calls': [{'passive_visual': case != 'ordinary'}]})
            judgment = await speech_snapshot(c, at)
            assert not c._early_permission(judgment)
            assert bool(judgment.delivery.get('_late_visual_playback')) == (case not in ('ordinary', 'earlier'))
            decision = entry(control='keep' if case == 'keep' else 'redirect',
                             front=preparation(route='self_reply', level=3, reply='十点。'))
            result, model = run('split', decision, delivery=judgment.delivery,
                                on_entry=lambda result: None if case == 'unconfirmed' else 1)
            assert not result.model_error
            assert bool(result.direct_reply) == (case == 'late')
            assert len(model.requests) == (1 if case == 'late' else 2)
        finally:
            await c.close()
    asyncio.run(scenario())


def test_live_judgment_stops_only_reviewed_visual_question_then_keeps_direct_answer(process, tmp_path):
    async def scenario():
        c, env, _, at = session(process, tmp_path)
        try:
            model = Model([entry(front=preparation(route='self_reply', level=3, reply='十点。'),
                                 items=[dict(i=1, person='unknown', certainty='unknown', why='声音待定')])])
            c.jev = VoiceJEV(model, mode='split', fallback_models=[])
            await c._direct_reply('你现在方便吗？', c.scene_id, c.epoch, env, (), {
                'route': 'self_reply', 'source': 'visual_environment', 'passive_visual': True})
            d = c.delivery.current
            await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='started'))
            speaker = c.identities.unassigned
            line = heard(c, at, 'line', speaker, '几点钟了？')
            c.input_records['line']['asr_timing'] = {'audio_end_received_at_ms': d.started_at_ms - 200}
            _, record, _ = await c._judge((line,), speaker, False)
            assert record['direct_reply'] == '十点。'
            assert record['control_applied'] and d.state == 'stopped'
            assert len(model.requests) == 1 and '_late_visual_playback' not in model.requests[0].input_text
        finally:
            await c.close()
    asyncio.run(scenario())
