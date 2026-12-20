"""Exercise interruptions across actual quick, main and playback handoffs."""
import asyncio
import json

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.models.prompt import build_user
from jshi.voice.interruptions import current_observations, reviewed_intervention
from jshi.voice.jev import VoiceJEV
from jshi.voice.volc import Transcript
from tests.test_jev_split_modes import Model, entry, preparation, run as quick
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize(('disposition', 'cause'), [
    ('end', '太啰嗦了，别说了。'),
    ('hold', '匠石，先说说明天怎么安排？'),
    ('revise', '匠石，我刚才说的是另外一个意思。'),
    ('hold', '匠石，我刚才说的是另外一个意思。'),
])
@pytest.mark.parametrize('audio', [True, False], ids=['speech', 'typed'])
def test_interruption_keeps_original_question_cause_and_only_acknowledged_progress(process, disposition, cause, audio):
    async def run():
        events = []
        end = disposition == 'end'
        revise = disposition == 'revise'

        async def send(message):
            events.append(message)

        def judge(request):
            result = entry('background' if end else 'prepare', 'stop' if end else 'redirect',
                           work_updates={'W1': disposition}, work_target='W1' if revise else '',
                           work_playback='stop' if end or revise else 'pause', front=None if end else preparation())
            schema = json.loads(request.system_extra.split('JSON Schema：')[-1])['properties']['items']['items']['properties']
            if audio:
                result['items'][0].update(person='unknown', certainty='unknown', why='声音来源待核对')
            else:
                result['items'][0]['person'] = next(p for p in schema['person']['enum'] if p != 'unknown')
            return result

        model = Model([judge])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        try:
            c.turn_sequence = 1
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('能介绍这座城市吗？', 'old-input-id'))
            await c._start_plan((ResponseItem('verbal', '这里有座山。山上有座塔。塔顶有口钟。'),), 'lux-id', c.epoch, key)
            await asyncio.wait_for(asyncio.shield(c.tts_task), 3)
            rid = c.delivery.current.reply_id
            for segment, phase in [(0, 'started'), (0, 'completed'), (1, 'started')]:
                await c.acknowledge(dict(reply_id=rid, segment=segment, phase=phase))
            c.slow_work.finish(key, calculation=True, output=False)
            if audio:
                await c.pause()
                await c.accept(Transcript(cause, 'A', 0, 1800, True))
                await asyncio.wait_for(c.queue.join(), 3)
            else:
                await c.typed(cause, 'lux-id')
            await asyncio.wait_for(c.input_idle.wait(), 3)
            await asyncio.wait_for(c.turn_queue.join(), 3)
            if c.tts_task and not c.tts_task.cancelled():
                await asyncio.wait_for(asyncio.shield(c.tts_task), 3)

            first = model.requests[0]
            assert cause in first.input_text and '能介绍这座城市吗' in first.input_text
            assert 'confirmed' in first.input_text and '山上有座塔' in first.input_text
            assert ('播放已暂停' if audio else '已开始播放') in first.input_text
            assert '打断本身不产生补答义务' in first.system_extra
            recent = c._recent_interruptions()
            assert len(recent) == 1, recent
            fact = recent[0]
            assert fact['对应事项'] == 'W1' and fact['原问题'] == work.question
            assert cause in str(fact['当时收到的输入'])
            assert fact['确认已播末尾'] == '这里有座山。' and '句内进度未知' in fact['中断位置']
            assert fact['有待播内容'] and '山上有座塔' not in str(fact) and '塔顶有口钟' not in str(fact)
            assert rid not in str(fact) and 'old-input-id' not in str(fact)
            assert not c.pending_plans and not work.failed and not c.pending_voice
            if end:
                assert work.closed and c.delivery.current.state == 'stopped'
                assert not process.cognition.requests
            else:
                assert work.disposition == disposition and work.closed == revise
                if revise:
                    assert c.slow_work.current['W1'].version == 2
                else:
                    assert c.slow_work.current['W1'] is work and 'W2' in c.slow_work.current
                main = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
                assert '近期表达中断' in build_user(main) and '句内进度未知' in build_user(main)
                assert c.delivery.current.reply_id != rid
                assert [e['type'] for e in events if e.get('reply_id') == rid
                        and e['type'] in ('pause', 'stop', 'resume')] == (
                            ['stop'] if revise and not audio else ['pause', 'stop'])
            for mode in ('split', 'combined'):
                _, following = quick(mode, delivery={'state': 'idle', '近期表达中断': recent})
                packet = following.requests[0]
                assert '近期表达中断' in packet.input_text and cause in packet.input_text
                assert '打断本身不产生补答义务' in packet.system_extra
        finally:
            await c.close()

    asyncio.run(run())


@pytest.mark.parametrize('invalid', [
    None, {}, {'effect': 'gesture'}, {'effect': ['interrupt']},
    {'evidence': 'O2'}, {'evidence': '举手示意暂停'}, {'evidence': ['O1']},
    {'reason': '  '}, {'reason': 'x' * 121}, {'quote': '示意暂停'},
])
def test_visual_intervention_requires_a_structured_decision_with_a_current_reference(invalid):
    observations = {'O1': '站在后面的人举手示意暂停。'}
    valid = {'effect': 'interrupt', 'evidence': 'O1', 'reason': '当事人请求接过话轮。'}
    if invalid:
        invalid = {**valid, **invalid}
    assert reviewed_intervention(invalid, observations) is None
    assert reviewed_intervention({'reason': '已离场，要求暂停'}, observations) is None
    assert reviewed_intervention(valid, {}) is None


def test_visual_reference_identifies_the_entire_observation_without_keyword_filtering():
    facts = current_observations({'frame': 'f', 'description': '他没离开。',
                                  'field': {'contact': '他把指尖贴在唇边。'}}, {'frame': 'f'}, {})
    assert facts == {'O1': '他没离开。', 'O2': '他把指尖贴在唇边。'}
    proof = {'effect': 'interrupt', 'evidence': 'O2', 'reason': '对方按约定示意我先安静。'}
    assert reviewed_intervention(proof, facts) == {
        'effect': 'interrupt', 'quote': facts['O2'], 'reason': proof['reason']}


@pytest.mark.parametrize('already_paused', [True, False])
def test_background_speech_only_releases_its_own_temporary_pause(process, already_paused):
    async def run():
        events = []

        async def send(message):
            events.append(message)

        first = entry('prepare', 'redirect', work_updates={'W1': 'hold'}, work_target='', work_playback='pause',
                      front=preparation(), items=[dict(i=1, person='unknown', certainty='unknown', why='来声不明')])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(Model([first]), mode='split', fallback_models=[]))
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('能介绍这座城市吗？', 'original'))
            d = c.delivery.begin('第一段。', 'lux-id')
            c.reply_epochs[d.reply_id] = key
            c.delivery.acknowledge(d.reply_id, 0, 'started')
            if already_paused:
                await c.apply_reviewed_playback(d.reply_id, 'pause')
            await c.pause()
            await c.accept(Transcript('你看得到吗？', 'A', 0, 1800, True))
            await asyncio.wait_for(c.queue.join(), 3)
            await asyncio.wait_for(c.input_idle.wait(), 3)
            assert work.disposition == 'keep' and not work.pending
            assert d.state == ('paused' if already_paused else 'playing')
            assert not process.cognition.requests and not c.pending_voice
            assert sum(m['type'] == 'resume' for m in events) == int(not already_paused)
        finally:
            await c.close()

    asyncio.run(run())


def test_only_the_approved_replacement_can_take_a_paused_player_from_the_queue(process):
    async def run():
        async def send(message):
            pass

        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            d = c.delivery.begin('原问题。', 'lux-id')
            c.delivery.acknowledge(d.reply_id, 0, 'started')
            await c.apply_reviewed_playback(d.reply_id, 'pause')
            c.redirected_pause = d.reply_id, frozenset({'new'})
            for n, source in enumerate(('unrelated', 'new'), 1):
                key = (c.epoch, n)
                c.slow_work.open(key, question(source, source))
                c.reply_input_ids[key] = [source]
                c.pending_plans.append(((ResponseItem('verbal', source),), 'lux-id', c.epoch, key))
                if n == 1:
                    await c._next_plan()
                    assert c.delivery.current is d and d.state == 'paused'
            c.pending_voice = True
            await c._next_plan()
            assert c.delivery.current is d and d.state == 'paused'
            c.pending_voice = False
            await c._next_plan()
            assert d.state == 'stopped' and c.delivery.current.texts == ('new',)
            assert len(c.pending_plans) == 1 and not c.redirected_pause
        finally:
            await c.close()

    asyncio.run(run())


def test_older_visual_description_cannot_authorize_interruption():
    old = {'frame': 'old', 'description': '举手示意暂停', 'field': {'contact': '举手示意暂停'}}
    field = {'本帧所见': '桌上有水杯', '背景依据': {'范围': '包含本次最新采样'},
             '发起审视时的较早观察': '举手示意暂停'}
    assert current_observations(old, {'frame': 'new'}, field) == {'O1': '桌上有水杯'}
    assert not current_observations(dict(old, frame='new', description_frame='old'), {'frame': 'new'}, {})
