"""A greeting delivered in reply to a question is distinct from taking the initiative."""
from time import time
from types import SimpleNamespace

import pytest

from jshi.app.voice_receipts import WatchRefs, settle_speech
from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
from jshi.models import ResponseItem
from jshi.sayhello import OpportunityState
from jshi.situation import field_watches as watches_db
from jshi.voice.delivery import DeliveryTracker
from tests.test_sayhello_receipts import status, watches
from tests.test_voice import process


GREETING = '来，打个招呼——你好呀，回来了。'
APOLOGY = '对不起，刚才忘了这一茬。'
GOAL = '等对方走开后回到画面，核对回来并主动打招呼'
FULFILL = [dict(操作='兑现', 编号='W1')]


def create_watch(watches, signals):
    watches.apply_watches('stone', 's', [
        dict(操作='新增', 对象='lux', 要做的事=GOAL,
             触发条件='对方离开后重新出现在画面中', 关注信号=signals)])
    with watches.store._transaction(write=True) as db:
        db.execute("update field_watches set status=? where id=1", (watches_db.READY,))


@pytest.mark.parametrize('case', [
    'prompted', 'tagged', 'visual', 'verbal_trigger', 'wrong_person',
    'interrupted', 'apology_without_greeting', 'changed_watch', 'unclaimed'])
def test_only_confirmed_prompted_return_greeting_closes_without_proactive_credit(process, watches, case):
    create_watch(watches, ['对话'] if case == 'verbal_trigger' else ['视觉'])
    refs = WatchRefs({1: 1}, [] if case == 'unclaimed' else FULFILL, port=watches,
                     conversational=case != 'visual')
    tracker = DeliveryTracker()
    target = 'someone-else' if case == 'wrong_person' else 'lux-id'
    tagged = case in {'tagged', 'apology_without_greeting'}
    words = APOLOGY if case == 'apology_without_greeting' else APOLOGY + GREETING
    d = tracker.begin('', target, items=[ResponseItem('verbal', words, (target,), ('W1',) if tagged else ())])
    rid = d.reply_id
    assert watches.reserve_watch_speech('stone', 's', refs, rid)
    tracker.generated(rid)
    tracker.acknowledge(rid, 0, 'completed')
    if case == 'changed_watch':
        watches.apply_watches('stone', 's', [dict(操作='更新', 编号='W1', 要做的事='换成提醒带伞')])
    if case == 'interrupted':
        tracker.acknowledge(rid, 1, 'started')
        tracker.stop()
    elif len(d.texts) > 1:
        tracker.acknowledge(rid, 1, 'completed')
    for _ in range(2):
        settle_speech(process, process.sayhello, 'stone', 's', d.receipt(), refs)
    opp = process.sayhello.registry.get('watch:stone:W1')
    if case in {'prompted', 'tagged'}:
        assert status(watches) == [(watches_db.PROMPTED, rid)]
        assert opp.state == OpportunityState.RESOLVED
        assert opp.resolution_reason == 'prompted:' + rid
        assert process.sayhello.explain('stone', opp.opportunity_id)['deliveries'][0]['status'] == 'prompted'
        with watches.store._transaction() as db:
            assert not watches_db.ready_watches(db, 'stone', 's')
            assert not watches_db.recent_speech(db, 'stone', 's', time())
            assert watches_db.prior_closures(db, 'stone', 's', time())[0]['结束状态'] == watches_db.PROMPTED
    elif case in {'visual', 'verbal_trigger'}:
        assert status(watches) == [(watches_db.DONE, rid)]
        assert opp.resolution_reason == 'confirmed:' + rid
    else:
        assert status(watches) == [(watches_db.OPEN if case == 'changed_watch' else watches_db.READY, '')]
        assert opp.state != OpportunityState.RESOLVED


@pytest.mark.parametrize('source', ['initiative', 'microphone', 'web_text'])
def test_main_receipt_uses_current_trigger_only(process, source):
    speaker = SpeakerEvidence('t', 'lux-id', 'lux', 'recognized')
    envelope = InputEnvelope('s', source, (InputPart('text', '为啥不打招呼呢？'),), speaker)
    snap = {'field_state': {'watch_revisions': {1: 1}}}
    result = SimpleNamespace(current_state=SimpleNamespace(situation_snapshot=snap),
                             response_plan=SimpleNamespace(verbal_text=lambda: GREETING))
    refs = WatchRefs.from_main(process, result, SimpleNamespace(watch_updates=FULFILL), envelope)
    assert refs.conversational is (source != 'initiative')


def test_unreserved_tag_cannot_confirm_a_newer_watch(process, watches):
    create_watch(watches, ['视觉'])
    tracker = DeliveryTracker()
    d = tracker.begin('', 'lux-id', items=[ResponseItem('verbal', GREETING, ('lux-id',), ('W1',))])
    tracker.generated(d.reply_id)
    tracker.acknowledge(d.reply_id, 0, 'completed')
    settle_speech(process, process.sayhello, 'stone', 's', d.receipt(), None)
    assert process.sayhello.registry.get('watch:stone:W1').state != OpportunityState.RESOLVED
    assert status(watches) == [(watches_db.READY, '')]


def test_prompted_and_ordinary_watch_in_same_reply_settle_independently(process, watches):
    create_watch(watches, ['视觉'])
    watches.apply_watches('stone', 's', [dict(操作='新增', 对象='lux', 要做的事='提醒带伞', 触发条件='回来')])
    refs = WatchRefs({1: 1, 2: 1}, port=watches, conversational=True)
    tracker = DeliveryTracker()
    d = tracker.begin('', 'lux-id', items=[ResponseItem('verbal', GREETING, ('lux-id',), ('W1',)),
                                           ResponseItem('verbal', '帮你记着，出门带伞。', ('lux-id',), ('W2',))])
    assert watches.reserve_watch_speech('stone', 's', refs, d.reply_id)
    tracker.generated(d.reply_id)
    tracker.acknowledge(d.reply_id, 0, 'completed')
    tracker.acknowledge(d.reply_id, 1, 'completed')
    settle_speech(process, process.sayhello, 'stone', 's', d.receipt(), refs)
    assert status(watches) == [(watches_db.PROMPTED, d.reply_id), (watches_db.DONE, d.reply_id)]
