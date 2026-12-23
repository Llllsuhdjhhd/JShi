from dataclasses import asdict

from jshi.experienceledger import InProcessExperienceLedger
from jshi.memorycontrol import InProcessMemoryControl
from jshi.memorycontrol.narrative import clean_recalled_text


def _batch(ledger):
    return InProcessMemoryControl(ledger, None).build_batch('stone')


def test_legacy_voice_signals_removed_only_from_memory_text():
    ledger = InProcessExperienceLedger()
    text = ('甲 [对象=OBJ-first；轨迹=1；20–320ms]：下午出发。\n'
            '声音归属待定 [对象=OBJ-second；轨迹=2；410–730ms]：几点？')
    original = ledger.append_external('stone',actor_object_id='room',text_raw=text,
             objects={'语音现场':'room','甲':'OBJ-first','声音归属待定':'OBJ-second'},source_ids=('input',))
    old = asdict(original)
    item, = _batch(ledger).experiences
    assert item.text == '甲：下午出发。\n声音归属待定：几点？'
    assert item.ledger_text_chars == len(item.text)
    assert item.source_ids == original.source_ids and item.objects == original.objects
    assert item.segment_id == original.segment_id and item.occurred_at == original.occurred_at
    assert item.interlocutor == original.actor_object_id
    assert asdict(ledger.list_experiences('stone')[0]) == old
    assert clean_recalled_text('语音现场：'+text) == item.text


def test_numbered_dialogue_and_synthetic_visual_role():
    ledger = InProcessExperienceLedger()
    for text in ('1. 甲：刚才你说几点？\n2. 乙：三点。\n有的话在匠石上一轮回应生成之前就已说出。',
                 '环境观察：【环境观察变化或观察结果，不是人物发言】\n门开了。\n甲：回来了。',
                 '甲：一号。\n乙：二号。'):
        ledger.append_external('stone', actor_object_id='room', objects={'语音现场':'room'}, text_raw=text)
    assert [e.text for e in _batch(ledger).experiences] == [
        '甲：刚才你说几点？\n乙：三点。', '门开了。\n甲：回来了。', '甲：一号。\n乙：二号。']
    assert clean_recalled_text('甲：1. 甲：开车。') == '甲：开车。'


def test_unplayed_plans_never_become_an_utterance_and_receipts_are_not_words():
    ledger = InProcessExperienceLedger()
    plan = dict(items=[dict(channel='verbal',text='你好。'),dict(channel='embodied',text='无动作')])
    ledger.append_subject_reply('stone', text_raw='（准备通过语音说，实际交付待播放器反馈）你好。（动作：无动作）',
                                response_plan=plan)
    ledger.append_subject_reply('stone', text_raw='（播放器确认此句播放完成）你好。',state_delta=dict(delivery='played'))
    ledger.append_subject_reply('stone', text_raw='也许。（动作：无动作）',response_plan=plan)
    ledger.append_subject_reply('stone', text_raw='未播出。',state_delta=dict(delivery='planned_audio',embodied='无动作'))
    ledger.append_subject_state('stone',state_delta=dict(embodied=['无动作']))
    ledger.append_subject_state('stone',state_delta=dict(embodied=['无动作','点头']))
    batch = _batch(ledger)
    assert [e.text for e in batch.experiences] == ['', '匠石：你好。', '匠石：也许。', '', '', '匠石：（动作：点头）']
    assert batch.sequences == tuple(range(1,7))
    old = ('匠石：（准备通过语音说，实际交付待播放器反馈）没来得及说的\n第二句。（动作：无动作）\n'
           '匠石：（播放器确认此句播放完成）你好。\n匠石：（动作：无动作）\n甲：你好。')
    assert clean_recalled_text(old)=='匠石：你好。\n甲：你好。'


def test_preserve_literal_user_content_and_real_embodied_text():
    ledger = InProcessExperienceLedger()
    lines = ['（播放器确认此句播放完成）是个标签。','我想说的是（动作：无动作）',
             '这个[对象=OBJ-id；轨迹=1；40–100ms]是什么意思？',
             '1. 时间：下午\n2. 地点：楼下','无动作','（程序说明）这几个字要保留。']
    for text in lines:
        ledger.append_external('stone',actor_object_id='who',objects={'甲':'who'},text_raw=text)
    ledger.append_subject_reply('stone',text_raw='我在。（动作：挥手）')
    rows = [e.text for e in _batch(ledger).experiences]
    assert rows == ['甲：'+text for text in lines]+['匠石：我在。（动作：挥手）']
    for text in rows:
        assert clean_recalled_text(text)==text
