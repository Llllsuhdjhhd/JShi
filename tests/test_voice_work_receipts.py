"""New typed input joins the voice conversation's actual quick / slow delivery flow."""
import asyncio
import json

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


class FirstSynthesisFails(FakeCloud):
    async def synthesize(self, text):
        if text == '你好。':
            raise RuntimeError('快答合成失败')
        async for part in super().synthesize(text):
            yield part


@pytest.mark.parametrize('outcome', ['noise', 'semantic_pause', 'replacement'])
def test_sustained_phone_interruption_only_resumes_its_own_temporary_pause(process, outcome):
    async def run():
        messages = []
        async def send(message):
            messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.entry_scheduler.schedule.asr_wait_s = .01
            old = c.delivery.begin('说到一半。', 'lux')
            c.delivery.acknowledge(old.reply_id, 0, 'started')
            await c.phone_speech(True)
            assert old.state == 'paused' and not old.reviewed_pause
            await c.phone_speech(False)
            if outcome == 'semantic_pause':
                await c.apply_reviewed_playback(old.reply_id, 'pause')
            elif outcome == 'replacement':
                c.delivery.stop()
                new = c.delivery.begin('下一句。', 'lux')
                c.delivery.pause()
            await asyncio.wait_for(c._phone_pause_task, 1)
            controls = [m['type'] for m in messages if m['type'] in {'pause', 'resume', 'stop'}]
            assert controls == (['pause', 'resume'] if outcome == 'noise' else ['pause'])
            if outcome == 'noise':
                assert old.state == 'playing' and old.current == 0
            elif outcome == 'replacement':
                assert new.state == 'paused'
            else:
                assert old.state == 'paused' and old.reviewed_pause
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['queued', 'playing', 'watch'])
def test_idle_speech_yields_to_real_answer_without_stopping_reminders(process, case):
    from jshi.subject.wakeups import WakeSignal
    from time import monotonic

    async def run():
        messages = []
        async def send(message):
            messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            batch = (WakeSignal('timer', 'timer', '交谈间隙'),)
            envelope = c._initiative_for_wakes(batch)
            c.wake_batches[envelope.input_id] = (batch, (), '')
            metrics = {}
            c._tag_initiative(envelope, metrics, passive=True)
            c.voice_timings[key] = (monotonic(), metrics)
            if case == 'watch':
                c._watch_turns[key] = {}
            if case == 'queued':
                c.last_input_at = monotonic() + .01
            await c._start_plan((ResponseItem('verbal', '接着聊吗？'),), 'lux', c.epoch, key)
            if case == 'queued':
                assert key in c.retired_turns and not c.delivery.current
                return
            old = c.delivery.current
            c.delivery.acknowledge(old.reply_id, 0, 'started')
            new = (c.epoch, 2)
            c.reply_input_ids[new] = ['new-question']
            await c._start_plan((ResponseItem('verbal', '我看到了。'),), 'lux', c.epoch, new)
            if case == 'watch':
                assert old.state == 'playing' and c.pending_plans
            else:
                assert old.state == 'stopped' and not c.pending_plans
                assert c.delivery.current.texts == ('我看到了。',)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['full', 'partial', 'failed', 'wait'])
def test_incoming_followup_and_older_answer_share_one_delivery_owner(process, outcome):
    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        def judge(request):
            wait = outcome == 'wait'
            reply = entry('background' if wait else 'prepare', 'keep', work_updates={'W1': 'keep'},
                          work_target='', front=None if wait else preparation(route='self_reply', reply='你好。', level=3))
            if wait:
                reply['work_links'] = {'I1': 'W1'}
            else:
                reply['work_coverage'] = {'W1': {'scope': 'partial', 'remaining': '核实之前是否见过'}
                                                if outcome == 'partial' else {'scope': 'full'}}
            schema = json.loads(request.system_extra.split('JSON Schema：')[-1])['properties']['items']['items']['properties']
            reply['items'][0]['person'] = next(person for person in schema['person']['enum'] if person != 'unknown')
            return reply

        gate = VoiceJEV(Model([judge]), mode='split', fallback_models=[])
        c = VoiceConversation(process, 'stone', FirstSynthesisFails() if outcome == 'failed' else FakeCloud(),
                              send, jev=gate)
        try:
            original = '请和来客打招呼' + ('并核实是否见过' if outcome == 'partial' else '')
            c.turn_sequence = 1
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question(original, 'old'))
            await c.typed('有结果了吗？' if outcome == 'wait' else '我就是那位来客。', 'lux-id')
            iid = c.scene[-1].input_id
            await c._start_plan((ResponseItem('verbal', '旧问候。'),), work.owner, c.epoch, key)
            assert not any(row['type'] == 'reply' for row in messages)
            await asyncio.wait_for(c.input_idle.wait(), 3)
            if c.tts_task:
                await asyncio.wait_for(asyncio.shield(c.tts_task), 3)
            spoken = [row['text'] for row in messages if row['type'] == 'reply']
            if outcome == 'wait':
                assert list(work.waiters) == [iid]
                assert work.waiters[iid][:2] == ('lux', '有结果了吗？')
                assert spoken == ['旧问候。'] and not process.cognition.requests
                assert iid not in c.jev_pending_inputs
                return
            if outcome == 'failed':
                assert spoken == ['你好。', '旧问候。']
                assert not work.coverage and not work.delivered
                return
            assert spoken == ['你好。'] and work.coverage and not work.closed
            assert not c.slow_work.permits(key)
            reply_id = c.delivery.current.reply_id
            # A waiting expression can both receive the main turn's ack attribution
            # and answer part of the previous work. It has one physical reply ID.
            c.slow_ack_owners[c.reply_epochs[reply_id]] = work.key
            for phase in ('started', 'completed', 'completed'):
                await c.acknowledge({'reply_id': reply_id, 'segment': 0, 'phase': phase})
                if phase == 'started':
                    assert not work.closed and not work.delivered
            await asyncio.wait_for(c.turn_queue.join(), 3)
            delivered = work.delivered_expressions(full=True)
            assert sum(part['原话'] == '你好。' for row in delivered for part in row['已播片段']) == 1
            spoken = [row['text'] for row in messages if row['type'] == 'reply']
            if outcome == 'full':
                assert work.closed and work.delivered and spoken == ['你好。']
                assert not process.cognition.requests
            else:
                revised = c.slow_work.current['W1']
                assert revised.version == 2 and revised.remaining == '核实之前是否见过'
                assert revised.question == original and '你好。' in revised.played
                assert '旧问候。' not in spoken and spoken.count('你好。') == 1
                from jshi.subject.domain import HistoryKind
                facts = process.repository.list_history('stone', HistoryKind.FACT)
                revision = next(f for f in facts if f.event_type == 'slow_revision')
                assert iid in revision.source_ids and revision.content['source'] == '匠石续办'
                assert not any(f.event_type == 'external_input' and
                               f.content['text'] == revised.remaining for f in facts)
        finally:
            await c.close()

    asyncio.run(run())


def test_redirect_self_reply_upgrades_pause_to_stop_and_delivery_keeps_first_stop_reason(process):
    from jshi.voice.delivery import DeliveryTracker
    tracker = DeliveryTracker()
    d = tracker.begin('旧位置回答。', 'lux')
    tracker.generated(d.reply_id)
    tracker.acknowledge(d.reply_id, 0, 'started')
    tracker.stop('slow_work_end')
    assert tracker.snapshot()['reason'] == 'slow_work_end'
    # Subsequent connection-closed stop must NOT overwrite the real reason:
    tracker.stop('connection closed')
    assert tracker.snapshot()['reason'] == 'slow_work_end'

    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        def judge(request):
            reply = entry(
                'prepare', 'redirect',
                work_updates={'W1': 'end'}, work_target='',
                work_playback='pause',
                work_coverage={'W1': {'scope': 'none'}},
                front=preparation(route='self_reply', reply='我在，记得你。', level=3),
            )
            schema = json.loads(request.system_extra.split('JSON Schema：')[-1])['properties']['items']['items']['properties']
            reply['items'][0]['person'] = next(person for person in schema['person']['enum'] if person != 'unknown')
            return reply

        gate = VoiceJEV(Model([judge]), mode='split', fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate)
        try:
            c.turn_sequence = 1
            key = (c.epoch, 1)
            c.slow_work.open(key, question('现在在哪里？', 'old'))
            await c._start_plan((ResponseItem('verbal', '这里是你家，在杭州。'),), 'OBJ-lux', c.epoch, key)
            old_rid = c.delivery.current.reply_id
            c.delivery.acknowledge(old_rid, 0, 'started')
            await c.typed('hello，你认得我不？', 'lux-id')
            await asyncio.wait_for(c.input_idle.wait(), 3)
            if c.tts_task:
                await asyncio.wait_for(asyncio.shield(c.tts_task), 3)
            spoken = [m['text'] for m in messages if m.get('type') == 'reply']
            assert '我在，记得你。' in spoken
            assert not c.pending_plans
        finally:
            await c.close()

    asyncio.run(run())
