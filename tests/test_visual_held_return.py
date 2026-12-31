"""A promised greeting can coexist with a paused answer about a different scene."""
import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
from jshi.models import ModelResponse
from jshi.situation import field_watches as watches
from jshi.situation.store import SituationStore
from jshi.subject.wakeups import WakeQueue
from jshi.vision import VisionConfig, VisionStore
from jshi.voice.jev import VoiceJEV
from jshi.voice.slow_work import SlowWork
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


def question(session):
    return InputEnvelope(session_id=session, input_id='voice', source='microphone',
                         parts=(InputPart('text', '转过来是什么？'),),
                         speaker=SpeakerEvidence('t', 'p', 'lux', status='recognized'),
                         voice_delivery=True)


def decide(ledger, iid, action):
    ledger.begin_review((iid,))
    ledger.settle((iid,), {'W1': action}, reason='等看清楚')


def test_paused_revision_ages_from_first_hold_only_and_respects_pending(monkeypatch):
    now = [100.]
    monkeypatch.setattr('jshi.voice.slow_work.monotonic', lambda: now[0])
    ledger = SlowWork()
    work = ledger.open((0, 1), question('s'))
    decide(ledger, 'change', 'revise')
    now[0] += 40
    assert not ledger.expire_stale_holds()
    decide(ledger, 'defer', 'hold')
    assert work.revision_paused and work.disposition == 'revise'
    now[0] += 20
    decide(ledger, 'unrelated', 'hold')
    assert not ledger.expire_stale_holds()
    ledger.begin_review(('pending',))
    now[0] += 6
    assert not ledger.expire_stale_holds()
    ledger.settle(('pending',), {}, clear_missing=True)
    assert ledger.expire_stale_holds() == [work]
    assert not ledger.active() and not ledger.permits(work.key)


def test_failed_urgent_wake_cools_down_without_blocking_new_return():
    now = [100.]
    q = WakeQueue(clock=lambda: now[0])
    q.offer('visual_contact', 'old', '核对画面', snapshot='a', ttl=20, urgent=True, presence_change=True)
    batch = q.claim(only_contact=True)
    q.finish(batch, success=False)
    now[0] += 1
    assert not q.claim(only_contact=True) and not q.claim()
    q.offer('visual_contact', 'new', '回来了', snapshot='b', ttl=20, urgent=True)
    assert q.claim(only_contact=True)[0].key == 'new'


def test_current_pointer_expires_but_future_events_survive(tmp_path):
    store = SituationStore(tmp_path / 's.db')
    with store._transaction(write=True) as db:
        watches.initialize(db)
        pointer = dict(操作='新增', 要做的事='核对所指“这边/这里”画面侧位', 触发条件='镜头转向时',
                       关注信号=['视觉', '对话'])
        greeting = dict(操作='新增', 要做的事='主动打招呼', 触发条件='离开后回来', 关注信号=['视觉'])
        watches.apply_actions(db, 'stone', 's', [pointer, greeting, dict(pointer, 触发条件='下次镜头转向时')], now=100)
        watches.apply_actions(db, 'stone', 's', [dict(操作='更新', 编号='W1', 进展='还没看清'), pointer], now=145)
        db.execute("update field_watches set status=? where id=1", (watches.READY,))
        assert len(watches.ready_watches(db, 'stone', 's', now=159)) == 1
        assert not watches.ready_watches(db, 'stone', 's', now=161)
        assert watches.expire_stale(db, 'stone', 's', now=161) == 1
        assert {w['id'] for w in watches.list_active(db, 'stone', 's', now=161)} == {2, 3}


@pytest.mark.parametrize('initial,action,allowed', [
    ('hold', 'hold', True), ('paused_revision', 'hold', True),
    ('keep', 'hold', False), ('hold', 'end', False), ('hold', 'keep', False),
])
def test_mature_return_review_cannot_change_old_work_without_proof(process, tmp_path, initial, action, allowed):
    store = VisionStore(tmp_path / 'vision', VisionConfig())
    store.set_capture('stone', 'phone')
    process.vision = SimpleNamespace(store=store, config=store.config)
    calls = []
    class Model:
        def generate(self, request):
            calls.append(request)
            return ModelResponse(text=json.dumps(dict(
                route='speak', recipient='现场', expression='欢迎回来！',
                work_updates={'W1': action}, work_target='', work_coverage={'W1': {'scope': 'none'}},
            )), model='test')

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=VoiceJEV(Model(), fallback_models=[]))
        c._direct_reply = AsyncMock(wraps=c._direct_reply)
        try:
            work = c.slow_work.open((c.epoch, 1), question(c.session_id))
            if initial == 'paused_revision':
                decide(c.slow_work, 'change', 'revise')
            if initial != 'keep':
                decide(c.slow_work, 'defer', 'hold')
            original = work.disposition, work.revision_paused, work.reason, work.held_since
            frame = store.add_frame('stone', image(), time(), 'front', capture_id='phone')
            obs = store.publish('stone', frame, 'lux 已重新入镜。', reason='brief_contact',
                                field={'contact': 'lux 已重新入镜。', 'initiative': '较早的普通观察'},
                                model='local', make_current=False)
            c.wakeups.offer('visual_contact', 'return', '【留心事项条件已成熟】{"留心编号":"W48"}',
                            snapshot=obs['id'], ttl=20., urgent=True)
            await c._review_contact_during_work(c.wakeups.claim(only_contact=True))
            assert len(calls) == 1
            cue = json.loads(calls[0].input_text)['关注线索']
            assert cue == '【留心事项待复核】{"留心编号":"W48"}'
            assert c._direct_reply.await_count == int(allowed)
            if allowed:
                assert c.delivery.current.texts == ('欢迎回来！',)
            else:
                assert c.delivery.current is None
            assert original == (work.disposition, work.revision_paused, work.reason, work.held_since)
            assert not work.pending and not work.closed
            assert not c.wakeups.claim(only_contact=True)
        finally:
            await c.close()
    asyncio.run(run())


def test_invalid_work_diagnostic_keeps_reason_without_authorizing_delivery():
    class Model:
        def generate(self, request):
            return ModelResponse(text='{"route":"speak","expression":"你好！","work_updates":{"W1":"hold"},"work_target":""}',
                                 model='test')

    failures, decisions = [], []
    gate = VoiceJEV(Model(), fallback_models=[])
    plan = gate.visual_response('stone', {'slow_work': {'W1': {'版本': 1}}},
                                on_failure=failures.append, on_work=lambda *args: decisions.append(args))
    assert not decisions and plan is None
    assert len(failures) == 1 and '必须逐项说明' in failures[0]
