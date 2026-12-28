"""Speech timing and receipt regressions during a guided room tour."""
import asyncio
import json
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation
from jshi.app.voice_scene_response import _scene_cue
from jshi.core.envelope import SpeakerEvidence
from jshi.models import ResponseItem
from jshi.models.routing import BillingPause, ProviderFailure
from jshi.sayhello.models import Opportunity, SourceKind
from jshi.subject.wakeups import WakeQueue
from jshi.vision.contact import contact_context
from jshi.voice.jev import VoiceJEV
from jshi.voice.slow_work import SlowWork
from tests.test_field_speaker_attribution import spoken
from tests.test_jev_split_modes import Model, entry, preparation, run
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('linked,revision', [(True, False), (True, True), (False, False)])
def test_only_a_complete_followup_waiting_for_the_same_answer_skips_handoff(linked, revision):
    old = {'W1': {'问题和条件': '我换个方向，请你再看看。'}}
    result, model = run('split', entry(
        control='keep', front=None, work_target='W1' if revision else '',
        work_links={'I1': 'W1'} if linked else {},
        work_updates={'W1': 'revise' if revision else 'keep'}),
        delivery={'state': 'thinking', 'slow_work': old, 'interaction_origin': {'text': '匠石'}})
    assert result.judged and not result.model_error and result.route == 'main'
    assert result.work_links == ({'I1': 'W1'} if linked else {})
    assert result.work_target == ('W1' if revision else '')
    assert len(model.requests) == (1 if linked and not revision else 2)
    assert not result.waiting_reply and not result.direct_reply
    assert '连续带看' in model.requests[0].system_extra


@pytest.mark.parametrize('managed', [True, False])
def test_billing_pause_does_not_disable_a_replacement_provider(managed):
    first = BillingPause('A', 55.) if managed else ProviderFailure(402, False)
    model = Model([first, entry(front=preparation())])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    batch = [{'n': 1, 'who': 'P1', 'text': '请再看看。'}]
    failed = gate.decide_batch('stone', batch, [], {})
    assert failed.stage_records[-1]['error_kind'] == 'billing'
    next_result = gate.decide_batch('stone', batch, [], {})
    if managed:
        assert next_result.judged and not next_result.model_error and len(model.requests) == 2
    else:
        assert next_result.stage_records[-1]['error_kind'] == 'cooldown' and len(model.requests) == 1


@pytest.mark.parametrize('case', ['fresh', 'old_frame', 'same_scope', 'wait_only', 'pending', 'revision'])
def test_only_explicit_main_request_with_new_visual_evidence_can_leave_wait_list(case):
    ledger = SlowWork()
    work = ledger.open((1, 1), question('我把电脑搬来了。', 'intro'))
    old = dict(input_ids=['intro'], decision_refs=['I1'], visual_field_anchor='table',
               visual_frames=[('table', 100.)])
    new = dict(input_ids=['ask'], decision_refs=['I1', 'V1'], visual_field_anchor='shelf',
               visual_frames=[('table', 100.), ('shelf', 104.)],
               route='main', control='keep', interaction='direct', utterance_complete='complete',
               process_refs=['I1'], reviewed_work={work.ref: 1},
               stages=[dict(stage='split_front', status='accepted', route='main')])
    if case == 'old_frame':
        new['visual_field_anchor'] = 'table'
    elif case == 'same_scope':
        old['decision_refs'].append('V1')
    elif case == 'wait_only':
        new['stages'] = [dict(stage='linked_answer', status='accepted')]
    elif case == 'pending':
        new['pending_refs'] = ['I2']
    elif case == 'revision':
        new['work_target'] = work.ref
    host = SimpleNamespace(slow_work=ledger, voice_timings={work.key: (0, {'jev_calls': [old]})})
    result = VoiceConversation._new_view_followup(host, new, ['ask'], {'ask': work.ref}, {work.ref: 'keep'})
    assert result == (case == 'fresh')


def test_uncertain_scene_preview_waits_for_real_recipient_and_does_not_repeat_seven_inputs(process):
    async def scenario():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            scene = SpeakerEvidence('scene', 'scene:stone', '语音现场', 'unknown', 'voice_scene')
            envelope = replace(question('看到了吗？', 'last'), speaker=scene)
            key = (c.epoch, 1)
            w = c.slow_work.open(key, envelope)
            followups = ['再看一下。', '还记得吗？', '移过来了。', '看到了吗？', '看到了吗？', '这个呢？', '看到没有？']
            w.waiters = {str(i): ('lux', words, 'lux-id') for i, words in enumerate(followups)}
            text = '你指的是刚才的屏幕，还是现在的角落？'
            turn = SimpleNamespace(envelope=envelope, turn_key=key, epoch=c.epoch, verbal_claim=text)
            await c._begin_early_main(turn, text)
            assert not c.delivery.current and not turn.verbal_claim
            await c._start_main_verbal(turn, (ResponseItem('verbal', text, ('lux-id',)),))
            await c.tts_task
            reply = c.delivery.current
            assert reply.targets == (('lux-id',),)
            c.slow_work.finish(key, output=False)
            c._schedule_waiter_reviews = lambda: None
            for phase in ('started', 'completed'):
                await c.acknowledge(dict(reply_id=reply.reply_id, segment=0, phase=phase))
            # Deliver to the listener, then ask the ordinary semantic reviewer
            # which follow-ups were covered. Do not infer all seven were answered.
            assert w.closed and not w.waiters and c.turn_queue.empty()
            assert len(c.slow_work.waiter_reviews) == 7
            assert all(r.receipts[0][0] == text for r in c.slow_work.waiter_reviews.values())
        finally:
            await c.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('quiet,instant', [(True, True), (False, True), (True, False)])
def test_fresh_gesture_after_a_quiet_look_does_not_wait_for_spoken_greeting_cooldown(quiet, instant):
    now = [100.]
    queue = WakeQueue(clock=lambda: now[0])
    cue = Opportunity('first', 'stone', SourceKind.PERCEPTION if instant else SourceKind.FIELD, 'frame')
    queue.offer('visual_contact', 'first', '首次照面', fingerprint=1, snapshot='one',
                ttl=18., route='fast', opportunities=(cue,))
    batch = queue.claim()
    now[0] += 2
    host = SimpleNamespace(wakeups=queue, visual_handoffs={}, wake_batches={'first': (batch, (), '')})
    VoiceConversation._finish_wakeup(host, 'first', True, quiet=quiet)
    queue.offer('visual_contact', 'same', '首次照面', fingerprint=1, snapshot='one', ttl=18.)
    assert not queue.pending_contact()
    now[0] += 2
    queue.offer('visual_contact', 'next', '举手示意', fingerprint=2, snapshot='two', ttl=18.)
    assert bool(queue.claim()) == (quiet and instant)


def test_initial_encounter_keeps_trigger_but_repeated_observation_only_reports_contact():
    cue = '熟人正面朝向镜头。'
    field = {'initiative': cue, 'contact': cue}
    model = Model([{'route': 'quiet', 'expression': ''}] * 2)
    gate = VoiceJEV(model, fallback_models=[])
    for initial in (True, False):
        context = '现场观察有了更新。\n' + contact_context(cue, initial=initial)
        selected = _scene_cue(field, context, initial=initial)
        material = {'观察到的互动': cue}
        if selected != cue:
            material['关注线索'] = selected
        gate.visual_response('stone', material)
        request = model.requests[-1]
        assert '持续在场或重复采样不算再次照面' in request.system_extra
        packet = json.loads(request.input_text)
        assert ('首次照面' in packet.get('关注线索', '')) == initial
        assert packet['观察到的互动'] == cue


def test_claimed_instant_expires_even_if_dispatch_was_delayed_by_a_turn():
    now = [200.]
    queue = WakeQueue(clock=lambda: now[0])
    cue = Opportunity('wave', 'stone', SourceKind.PERCEPTION, 'frame')
    queue.offer('visual_contact', 'wave', '抬手示意', snapshot='wave', ttl=3.,
                route='fast', opportunities=(cue,))
    batch = queue.claim()
    host = SimpleNamespace(wakeups=queue, sayhello=None)
    assert batch and asyncio.run(VoiceConversation._visual_batch_current(host, batch))
    now[0] += 3.
    assert not asyncio.run(VoiceConversation._visual_batch_current(host, batch))


def test_expired_passive_greeting_cannot_take_the_player_or_hold_the_next_turn(process):
    async def scenario():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            now = [200.]
            c.wakeups = WakeQueue(clock=lambda: now[0])
            cue = Opportunity('wave', 'stone', SourceKind.PERCEPTION, 'frame')
            c.wakeups.offer('visual_contact', 'wave', '抬手示意', snapshot='wave', ttl=3.,
                            route='fast', opportunities=(cue,))
            batch = c.wakeups.claim()
            envelope = c._initiative_for_wakes(batch)
            c.wake_batches[envelope.input_id] = batch, (), envelope.speaker.object_id
            key = (c.epoch, 1)
            work = c.slow_work.open(key, envelope)
            metrics = {}
            c._tag_initiative(envelope, metrics, passive=True)
            c.voice_timings[key] = monotonic(), metrics
            now[0] += 4
            await c._start_plan((ResponseItem('verbal', '你好。'),), work.owner, c.epoch, key)
            assert not c.delivery.current and not c.pending_plans and work.closed
            assert c.retired_turns[key] == 'visual_contact_expired'
        finally:
            await c.close()
    asyncio.run(scenario())


def test_quiet_recheck_includes_elapsed_intake_and_judgment_time(process):
    async def scenario():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            u = spoken(1, 'lux', '这个呢？')
            c.last_input_at = monotonic() - 2.
            c.input_records[u.input_id] = {'at': c.last_input_at}
            c._hold_jev_inputs([u])
            c.speech_active = lambda: False
            record = dict(route='wait', interaction='direct', judged=True)
            seen = []
            async def judge(lines, *args):
                seen.extend(line.text for line in lines)
                return SimpleNamespace(action='ignore'), dict(
                    record, control='keep', entry_route='wait', pending_refs=['I1'], input_ids=[u.input_id]), ()
            c._judge = judge
            c._schedule_continuation_check([u], record)
            await asyncio.wait_for(c.continuation_check, .7)
            await asyncio.wait_for(c.input_idle.wait(), 2)
            assert seen == [u.text]
        finally:
            await c.close()
    asyncio.run(scenario())
