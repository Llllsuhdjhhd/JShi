"""A revised candidate is compared with the expression actually delivered on the old version."""
import asyncio
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('decision,started_only,promised', [
    ('covered',False,False),('keep',False,False),('hold',False,False),('keep',True,False),('keep',False,True)])
def test_remaining_plan_uses_actual_greeting_receipt_before_speaking(decision, started_only, promised, process, monkeypatch):
    async def run():
        sent = []
        async def send(message):
            sent.append(message)
        conversation = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            registry = conversation.slow_work
            goal = '替我问候他' if decision == 'covered' else '替我问候他，并看看以前见过没有'
            remaining = '还要打个招呼' if decision == 'covered' else '还要打个招呼，再确认见面时间'
            old = registry.open((0,1), question(goal, 'first'))
            registry.begin_review(['more'])
            registry.settle(['more'], {'W1':'keep'}, claim_id='early', coverage={'W1':{
                'scope':'partial','remaining':remaining}})
            if started_only:
                registry.coverage_receipt('early', partial='你好。')
            else:
                old.note_playback(('quick','early'), '你好。', audience=(('你好。',('lux',)),))
                registry.coverage_receipt('early', delivered=True, played='你好。')
            envelope = question(remaining, 'more', 'W1')
            work = registry.open((0,2), envelope)
            assert work.needs_coverage_review
            registry.finish(work.key, output=False)
            captured = []
            def review(subject_id, **request):
                captured.append(request)
                return {'action':decision, 'keep_segments':[2,3] if decision == 'keep' else [],
                        'receipt_refs':[] if decision == 'hold' or started_only else ['D1'],
                        'after_delivery_remaining':'等有依据后告知见面日期' if promised else '',
                        'reason':'根据已播问候和剩余事项作判断'}
            monkeypatch.setattr(conversation.jev, 'review_remaining', review)
            turn = SimpleNamespace(turn_key=work.key, epoch=conversation.epoch, envelope=envelope)
            text = '你好。我们上周见过。' if decision == 'keep' else '你好。'
            if promised:
                text = '你好。有依据后我再告诉你日期。'
            actions = ['点头'] if decision == 'keep' else []
            await conversation._present_slow_plan(turn, actions, (ResponseItem('verbal',text,('lux-id',)),))
            assert len(captured) == 1
            if started_only:
                assert not captured[0]['delivered'] and captured[0]['uncertain'] == '你好。'
                assert '你好。' not in captured[0]['remaining']
            else:
                assert '你好。' in str(captured[0]['delivered']) and 'lux' in str(captured[0]['delivered'])
            replies = [m for m in sent if m['type'] == 'reply']
            if decision == 'keep':
                assert [m['text'] for m in replies] == [text.split('。', 1)[1]]
                assert [m['actions'] for m in sent if m['type']=='embodied'] == [['点头']]
                assert not work.needs_coverage_review
                await conversation.tts_task
                await conversation.acknowledge({'reply_id':replies[0]['reply_id'], 'segment':0, 'phase':'completed'})
                if promised:
                    assert not work.closed and work.disposition == 'hold' and '见面日期' in work.remaining
                    assert conversation.turn_queue.empty()
                else:
                    assert work.closed
            elif decision == 'covered':
                assert not replies and work.closed and not work.needs_coverage_review
            else:
                assert not replies and not work.closed and work.disposition == 'hold'
                assert work.needs_coverage_review
        finally:
            await conversation.close()
    asyncio.run(run())
