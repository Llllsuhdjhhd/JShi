"""Voice entry replays for the combined turn and delivery boundaries."""
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, run
from tests.test_voice import process

PERMISSION = {'allowed': True, 'scope': 'person', 'person_code': 'P1'}


def decide(text, answer, *, mode='combined', **delivery):
    batch = [{'n': 1, 'source': 'voice', 'who': 'P1', 'text': text, '_has_speech_observation': True,
              'candidates': [{'who': 'P1', 'source': 'personal_classifier', 'score': 1.}]}]
    model = Model([answer])
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', batch, [], {'state': 'completed', 'short_chat': PERMISSION, **delivery})
    assert not result.model_error and len(model.requests) == 1, result.stage_records
    return result


def test_deferral_answers_recent_completed_question_only():
    answer = entry('background', 'keep', preparation=None)
    result = decide('下次再跟你说。', answer, _answered_question=True)
    assert result.route == 'self_reply' and result.direct_reply == '好，下次再聊。'
    assert result.process_refs == ('I1',) and not result.pending_refs
    assert result.stage_records[0]['deferred_question_ack']
    assert not decide('下次再跟你说。', answer).direct_reply


@pytest.mark.parametrize('words,change,delivery', [
    ('下次再跟你说。', {}, {'short_chat': {'allowed': False}}),
    ('下次再跟你说。', {}, {'short_chat': {**PERMISSION, 'person_code': 'P2'}}),
    ('下次再跟你说。', {'interaction': 'uncertain'}, {}),
    ('下次再跟你说。', {}, {'state': 'playing'}),
    ('下次再跟你说。', {'control': 'stop'}, {}),
    ('下次再跟你说。', {'utterance_complete': 'uncertain'}, {}),
    ('下次再说？', {}, {}), ('下次再跟你说，别回答。', {}, {}),
    ('嗯，对的。', {}, {}), ('他说明天下次再跟你说。', {}, {}),
    ('替我提醒他下次再说。', {}, {}),
])
def test_deferral_does_not_invent_contact_or_override_control(words, change, delivery):
    answer = entry('background', change.pop('control', 'keep'), preparation=None, **change)
    result = decide(words, answer, _answered_question=True, **delivery)
    assert result.route == 'background' and not result.direct_reply


def test_unfinished_revision_only_holds_existing_work():
    first = entry('prepare', 'redirect', utterance_complete='incomplete', pending_refs=['I1'],
                  work_updates={'W8': 'revise'}, work_target='W8', work_links={'I1': 'W8'},
                  work_coverage={'W8': {'scope': 'none', 'remaining': '等讲完再处理'}},
                  preparation={'route': 'main', 'level': 2, 'waiting_reply': '好，我先看电脑。'})
    result, model = run('combined', first, delivery={'state': 'thinking', 'slow_work': {'W8': {}}})
    assert not result.model_error and len(model.requests) == 1, result.stage_records
    assert result.route == 'wait' and result.pending_refs == ('I1',) and not result.process_refs
    assert result.work_updates == {'W8': 'hold'} and not result.work_target
    assert not result.work_links and not result.waiting_reply


@pytest.mark.parametrize('words,route', [
    ('你想再了解一下这个房间吗？', 'self_reply'),
    ('你想听我介绍一下这个房间吗？', 'self_reply'),
    ('你看看这个房间里有什么？', 'main'),
    ('你想听我介绍一下这个房间吗？你看得见门口吗？', 'main'),
])
def test_willingness_to_listen_does_not_force_a_visual_inspection(words, route):
    result = decide(words, entry(preparation={'route': 'self_reply', 'reply': '好啊，你说。'}))
    assert result.route == route


def test_place_in_followup_preserves_recall_without_auto_joining_other_speakers():
    item = entry()['items'][0]
    first = entry(items=[item, dict(item, i=2)], process_refs=['I1', 'I2'], decision_refs=['I1', 'I2'],
                  preparation={'route': 'self_reply', 'reply': '你在门口。'})
    batch = [dict(n=i, who='P1', text=text, source='voice', _has_speech_observation=True)
             for i, text in enumerate(['你知道', '我现在在哪里吗？'], 1)]
    gate = VoiceJEV(Model([first]), mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', batch, [], {'state': 'completed', 'short_chat': PERMISSION})
    assert result.route == 'main' and result.main_prompt_hint['recall_memory']
    assert not result.direct_reply and not result.model_error


def test_combined_background_does_not_enqueue_unsolicited_scene_response():
    calls, notes = [], []
    voice = SimpleNamespace(subject_id='stone', jev=SimpleNamespace(mode='combined'),
                            wakeups=SimpleNamespace(offer=lambda *args: calls.append(args)),
                            process=SimpleNamespace(note_entry_background=lambda *args: notes.append(args)))
    VoiceConversation._preserve_background(voice, ('嗯，对的。',))
    assert not calls and notes == [('stone', '嗯，对的。')]
    voice.jev.mode = 'split'
    VoiceConversation._preserve_background(voice, ('嗯。',))
    assert len(calls) == 1


def test_combined_waiting_permission_trace_distinguishes_silent_choice():
    result, model = run('combined', entry(preparation={'route': 'main', 'level': 2}),
        delivery={'state': 'completed', 'waiting': {'allowed': True, 'levels': {
                  'L2': {'expected_seconds': 2.2, 'max_chars': 4}}}})
    assert result.stage_records[0]['waiting_offer'] == {
        'allowed': True, 'expected_seconds': 2.2, 'level': 2, 'max_chars': 4, 'proposed': False}
    assert '1.5至3秒要查记忆或核图' in model.requests[0].system_extra


def test_pending_work_ticket_cannot_be_used_to_create_a_watch_for_continuing_to_listen():
    observe = {'操作': '新增', '编号': 'W8', '要做的事': '继续听介绍，暂不抢答', '关注信号': ['对话']}
    timer = {'操作': '新增', '要做的事': '到时提醒喝水', '多少秒后': 600, '关注信号': ['时间']}
    update = {'操作': '更新', '编号': 'W7', '进展': '已有新依据'}
    first = entry('background', 'keep', preparation=None,
                  work_updates={'W8': 'keep'}, work_target='', 留心=[observe, timer, update])
    result, _ = run('combined', first, delivery={'state': 'thinking', 'slow_work': {'W8': {}},
        '_situation_material': {'环境场版本': 2, '当前环境场': {'当前留心事项': {'W7': {}}, '未解疑问': {}},
                                '本轮可引用材料': ['I1']}})
    assert not result.model_error and result.work_updates == {'W8': 'keep'}, result.stage_records
    assert result.watch_updates == (timer, update)


def test_old_tasks_outside_the_topic_are_omitted_before_q_reference_validation():
    now = 1_800_000_000
    tasks = [{'ref': 'Q1', 'purpose': '搜索风景摄影资料', 'updated_at': now - 40*86400},
             {'ref': 'Q2', 'purpose': '引导导航', 'updated_at': now - 27*86400, 'running': True},
             {'ref': 'Q3', 'purpose': '刚才的工具结果', 'updated_at': now-20}]
    def prompt(mode):
        result, model = run(mode, delivery={'state': 'completed', 'task_context': tasks, 'now': now*1000})
        assert not result.model_error
        return model.requests[0]
    req = prompt('combined')
    assert '搜索风景摄影资料' not in req.input_text and 'Q1' not in req.system_extra
    assert all(token in req.input_text for token in ('Q2', 'Q3'))
    assert '搜索风景摄影资料' in prompt('split').input_text
    assert tasks[0]['ref'] == 'Q1' and tasks[0]['updated_at'] == now - 40*86400


@pytest.mark.parametrize('bad_delay', [True, '1', 0, 86401, float('nan'), float('inf')])
def test_unsafe_watch_delay_does_not_discard_valid_reply_or_other_reminders(bad_delay):
    invalid = {'操作': '新增', '要做的事': '不合法的计时', '多少秒后': bad_delay}
    valid = {'操作': '新增', '要做的事': '合法的计时', '多少秒后': 3.5}
    result, _ = run('combined', entry(留心=[invalid, valid]), delivery={'state': 'completed',
        '_situation_material': {'环境场版本': 2, '当前环境场': {'未解疑问': {}}, '本轮可引用材料': ['I1']}})
    assert not result.model_error and result.route == 'main'
    assert result.watch_updates == (valid,)


def test_deferral_requires_a_fresh_player_receipt_for_this_listener(process):
    import asyncio
    from time import monotonic, time
    from jshi.app.voice_judge import JudgeMaterial
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from tests.test_voice import FakeCloud

    async def exercise():
        async def send(message):
            pass

        speaker = SpeakerEvidence('voice', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
        voice = VoiceConversation(process, 'stone', FakeCloud(), send,
                                  jev=VoiceJEV(Model([]), mode='combined', fallback_models=[]))
        try:
            now = time() * 1000
            u = SceneUtterance('下次再跟你说。', speaker, 30, 700, input_id='deferral', received_at_ms=now)
            delivery = voice.delivery.begin('具体是哪一片？', voice.scene_id)
            async def qualifies():
                j = JudgeMaterial((u,), speaker, False, None, monotonic(), time())
                await voice._judge_playback(j)
                return bool(j.delivery.get('_answered_question'))
            assert not await qualifies()
            delivery.generated = True
            assert voice.delivery.acknowledge(delivery.reply_id, 0, 'started')
            assert voice.delivery.acknowledge(delivery.reply_id, 0, 'completed')
            assert not await qualifies()
            voice.played_history.append(dict(who='匠石', basis='已播出', text=delivery.texts[0],
                reply_id=delivery.reply_id, targets=[], at=now-3400))
            assert await qualifies()
            voice.played_history[-1]['targets'] = ['other']
            assert not await qualifies()
            voice.played_history[-1].update(targets=['lux-id'], at=now-16000)
            assert not await qualifies()
        finally:
            await voice.close()
    asyncio.run(exercise())
