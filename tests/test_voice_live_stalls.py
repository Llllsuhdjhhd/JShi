"""Replay the scheduling edges of the long phone tour, without live providers."""
import asyncio
from time import monotonic, time
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, SpeakerEvidence
from jshi.subject.cognition_runtime import runtime_for
from jshi.voice.contracts import Transcript
from jshi.voice.jev import BatchItem, InterruptDecision
from tests.test_visual_voice_participation import heard
from tests.test_voice import FakeCloud, process
from tests.test_voice_visual_priority import speech_snapshot
from tests.test_voice_work_queue import judge_entry, session_with_running_work


def initiative(c):
    return InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'))


def test_interim_holds_only_speculative_reviews_including_already_queued_ones(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            c._respond = AsyncMock(return_value=None)
            env = initiative(c)
            c.wake_batches[env.input_id] = ((), (), env.speaker.object_id)
            c.turn_queue.put_nowait((env, c.epoch))
            await c.accept(Transcript('那我走', 'pending-1', 20, 340, False))
            assert c._autonomous_blocked(reviewing_work=True)
            assert not c.entry_scheduler.schedule.blocks_start()
            await asyncio.wait_for(c.turn_queue.join(), 2)
            c._respond.assert_not_awaited()
            assert env.input_id not in c.wake_batches
            c._autonomous_asr_until = monotonic() - 1
            assert not c._autonomous_blocked(reviewing_work=True)
        finally:
            await c.close()
    asyncio.run(run())


def test_new_final_retires_silent_review_before_work_capture_and_fast_judgment(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        runtime = runtime_for(process, 'stone')
        try:
            c.worker.cancel()
            await asyncio.gather(c.worker, return_exceptions=True)
            key = c.epoch, 19
            work = c.slow_work.open(key, initiative(c))
            c.turn_busy = True
            c.active_turn = dict(state='thinking', autonomous_review=True, turn_key=key)
            runtime.state = 'running'
            await c.accept(Transcript('再见', 'pending-1', 20, 340, False))
            assert not work.closed and not runtime.cancelled.is_set()
            await c.accept(Transcript('再见', 'pending-1', 20, 340, True, input_id='goodbye'))
            assert work.closed and not work.pending and not c.slow_work.active()
            assert runtime.cancelled.is_set() and c.retired_turns[key] == 'asr_final'
            assert not c._yield_autonomous_review('user_turn_queued')
            assert not c.entry_scheduler.work_busy()
            judgment = await speech_snapshot(c, time())
            assert judgment.delivery['state'] in {'idle', 'completed'}
            assert c._early_permission(judgment)
            c.slow_work.finish(key, failed=True)  # Late cancellation must not reopen a failed W.
            assert not c.slow_work.active()
        finally:
            runtime.state = 'idle'
            runtime.cancelled.clear()
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['respond', 'explicit_stop', 'foreign_stop', 'asr_wait', 'ignore'])
def test_semantic_stop_retry_only_frees_valid_new_answer(process, monkeypatch, outcome):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            schedule = c.entry_scheduler.schedule
            prior = schedule.open_matter()
            old = schedule.add_answer('old', 0)
            row = heard(c, time(), 'new', c.identities.unassigned, '你还记得吗？')
            calls = []

            async def once(*args):
                calls.append(True)
                if len(calls) == 1:
                    await c.stop('explicit stop' if outcome == 'explicit_stop' else 'semantic_stop')
                    return InterruptDecision('ignore'), dict(stale_causes=['generation'],
                        control_applied=True, applied_epoch=c.epoch), ()
                if outcome == 'asr_wait':
                    prior.asr_pending = True
                if outcome == 'foreign_stop':
                    await c.stop('explicit stop')
                action = 'ignore' if outcome == 'ignore' else 'respond'
                return InterruptDecision(action), dict(judged=True, route='self_reply', control='keep'), ()

            monkeypatch.setattr(c, '_judge_once', once)
            await c.entry_scheduler.run([row], lambda: c._judge([row], row.speaker, False))
            assert len(calls) == (1 if outcome == 'explicit_stop' else 2)
            assert prior.cancelled and prior.closed and not old.eligible
            if outcome == 'respond':
                assert schedule.current() is not prior and not schedule.blocks_start()
            else:
                assert schedule.current() is prior and schedule.blocks_start()
        finally:
            await c.close()
    asyncio.run(run())


def test_semantic_stop_retry_plays_one_direct_answer_without_a_new_greeting(process, monkeypatch):
    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.turn_worker.cancel()
            await asyncio.gather(c.turn_worker, return_exceptions=True)
            speaker = SpeakerEvidence('mic', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
            line = heard(c, time(), 'new', speaker, '你还记得吗？')
            c.scene.append(line)
            calls = []

            async def once(*args):
                calls.append(True)
                if len(calls) == 1:
                    await c.stop('semantic_stop')
                    return InterruptDecision('ignore'), dict(stale_causes=['generation'],
                        control_applied=True, applied_epoch=c.epoch), ()
                return InterruptDecision('respond'), dict(judged=True, route='self_reply', control='keep',
                    input_ids=['new'], ms=0, interaction='direct', utterance_complete='complete',
                    direct_reply='记得。', main_prompt_hint={'level': 3}), (BatchItem(1, 'yes'),)

            monkeypatch.setattr(c, '_judge_once', once)
            c.input_idle.clear()
            c.judge_pending.append(dict(current=[line], track_id='mic', queued=0, queued_at=monotonic(),
                                         collection_trigger='complete', expression_complete=True))
            c.judge_ready.set()
            await asyncio.wait_for(c.input_idle.wait(), 3)
            assert len(calls) == 2 and not c.pending_plans and c.turn_queue.empty()
            assert [m['text'] for m in messages if m['type'] == 'reply'] == ['记得。']
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['recover', 'repeat_timeout', 'background', 'already_started', 'entry_timeout'])
def test_handoff_timeout_retries_unanswered_request_once_without_next_speech(process, monkeypatch, outcome):
    async def run():
        c = await session_with_running_work(process)
        try:
            def script(number, cards):
                if number == 1 or outcome == 'repeat_timeout':
                    return dict(failure_kind='timeout', timed_out=False,
                        failure_stage='voice_jev_entry' if outcome == 'entry_timeout' else 'voice_jev_handoff',
                        route='background' if outcome == 'background' else 'main',
                        control='redirect', action='respond')
                return dict(route='main')

            seen = judge_entry(c, monkeypatch, script)
            line = heard(c, time(), 'question', SpeakerEvidence('mic', 'lux-id', 'lux'), '那你记住了吗？')
            if outcome == 'already_started':
                key = c.epoch, 2
                c.reply_input_ids[key] = [line.input_id]
                player = c.delivery.begin('记住了。', 'lux-id')
                c.reply_records[key] = player
                c.delivery.acknowledge(player.reply_id, 0, 'started')
            c.input_idle.clear()
            c.judge_pending.append(dict(current=[line], track_id='mic', queued=0, queued_at=monotonic(),
                                         collection_trigger='complete', expression_complete=True))
            c.judge_ready.set()
            await asyncio.wait_for(c.input_idle.wait(), 3)
            expected = 2 if outcome in {'recover', 'repeat_timeout'} else 1
            assert [words for words, _ in seen] == [[line.text]] * expected
            assert c.turn_queue.qsize() == (1 if outcome == 'recover' else 0)
            assert not c.judge_pending
            if outcome == 'recover':
                assert not c.unsettled_work_inputs
        finally:
            await c.close()
    asyncio.run(run())
