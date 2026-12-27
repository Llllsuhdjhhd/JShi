"""Regression cases from the room-change session. No device, live data or model required."""
import asyncio
from dataclasses import replace
from time import monotonic, time
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.situation import field_journal as journal
from jshi.situation.field import PLACE
from jshi.voice.contracts import Transcript
from jshi.voice.playback_echo import PlaybackEcho
from tests.test_field_question_wake import arrival, fact
from tests.test_field_speaker_attribution import engine, feedback, inputs, spoken
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


async def send(_):
    pass


def test_real_words_shared_by_all_routes_and_playback_not_a_user_statement(tmp_path):
    field = engine(tmp_path, None)
    u = spoken(1, 'lux', '我给你换了个地方，我希望你下次记住。')
    field.record_dialogue_turn('stone', 's', 'judge', 10, utterances=(u,))
    feedback(field, u)
    field.record_dialogue_turn('stone', 's', 'retry', 13, utterances=(u,))
    field.record_dialogue_turn('stone', 's', 'reply', 14, reply_text='前半句。', playback_confirmed=True)
    row, = inputs(field)
    assert journal.speaker_words(row) == u.text and row['captured'] == 1
    with field.store._transaction() as db:
        receipt, = db.execute("select * from field_inputs where done=1")
        assert not journal.speaker_words(receipt) and receipt['captured'] == 14


def test_long_statement_keeps_its_verbatim_evidence_after_the_speaker_label(tmp_path):
    field = engine(tmp_path, None)
    u = spoken(1, 'lux', '这是刚才提到的另一个房间。' * 21)
    field.record_dialogue_turn('stone', 's', 'judge', 10, utterances=(u,))
    row, = inputs(field)
    assert journal.speaker_words(row) == u.text[:240]


def test_only_played_main_sentences_become_reply_evidence(process, monkeypatch):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            calls = []
            field = SimpleNamespace(record_dialogue_turn=lambda *a, **k: calls.append(k))
            with monkeypatch.context() as patch:
                patch.setattr(process, 'vision', SimpleNamespace(field_organizer=field))
                d = c.delivery.begin('第一句。第二句。', 'lux')
                c._record_main_playback(d)
                assert not calls
                c.delivery.acknowledge(d.reply_id, 0, 'started')
                c.delivery.acknowledge(d.reply_id, 0, 'completed')
                c.delivery.acknowledge(d.reply_id, 1, 'started')
                c.delivery.stop('user')
                c._notify_fast_playback(d, final=True)
                await asyncio.gather(*c.background_tasks)
                assert calls == [{'reply_text':'第一句。', 'playback_confirmed':True}]
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['quiet', 'speaking', 'newer', 'different_speaker', 'linked'])
def test_silence_recheck_uses_revised_words_once_and_respects_new_speech(process, case):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            first = replace(spoken(1, 'luguang' if case == 'different_speaker' else 'lux', '我把你。'),
                            start_ms=100, end_ms=1100)
            last = replace(spoken(2, 'lux', '我把电脑搬了个房间'), start_ms=1730, end_ms=9300)
            final = Transcript('我把电脑搬了个房间。', 'mic', last.start_ms, last.end_ms, True)
            c.input_records[last.input_id] = {'transcript':final}
            c._hold_jev_inputs([first, last] if case != 'linked' else [first])
            record = dict(route='wait', interaction='direct', judged=True)
            c.speech_active = lambda: case == 'speaking'
            seen = []
            async def judge(lines, *args):
                seen.append([u.text for u in lines])
                return SimpleNamespace(action='ignore'), dict(record, control='keep', entry_route='wait',
                    pending_refs=['I1'], input_ids=[u.input_id for u in lines]), ()
            c._judge = judge
            c._schedule_continuation_check([last], record, delay=.001)
            if case == 'newer':
                c.last_input_at = monotonic()
            check = c.continuation_check
            if check:
                await check
            await asyncio.wait_for(c.input_idle.wait(), 2)
            assert c.continuation_check is check
            if case == 'quiet':
                assert seen == [[first.text, final.text]]
            elif case == 'different_speaker':
                assert seen == [[final.text]]
            else:
                assert not seen
        finally:
            await c.close()
    asyncio.run(run())


def test_wait_cannot_release_old_answer_and_new_greeting_gets_paused_slot(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('为什么记住我的脸？', 'old'))
            work.disposition = 'hold'
            work.held_since = monotonic()
            async def settle(u, **extra):
                c.slow_work.begin_review([u.input_id])
                record = dict(judged=True, reviewed_work=True, interaction='direct', control='keep',
                              input_ids=[u.input_id], **extra)
                await c._settle_judgment([u], SimpleNamespace(action='respond'), record, (), origin='speech')
            await settle(spoken(1, 'lux', '这个。'), route='wait', work_updates={'W1':'keep'})
            assert work.disposition == 'hold'
            d = c.delivery.begin('我是记得你。', 'OBJ-lux')
            c.reply_epochs[d.reply_id] = key
            c.delivery.acknowledge(d.reply_id, 0, 'started')
            await c.apply_reviewed_playback(d.reply_id, 'pause')
            new = spoken(2, 'lux', '哈喽，匠石。')
            await settle(new, route='self_reply', direct_reply='哈喽，我在。',
                         reviewed_reply_id=d.reply_id, work_playback='pause', work_updates={'W1':'hold'})
            c.voice_timings['new'] = (monotonic(), {'route':'self_reply'})
            c.reply_input_ids['new'] = [new.input_id]
            assert d.state == 'paused'
            await c._start_plan((ResponseItem('verbal', '哈喽，我在。'),), 'OBJ-lux', c.epoch, 'new')
            assert d.state == 'stopped' and c.delivery.current.texts == ('哈喽，我在。',)
            assert not c.pending_plans
        finally:
            await c.close()
    asyncio.run(run())


def test_camera_bookkeeping_not_a_reason_to_call_out_or_count_a_second_lux(tmp_path):
    field = engine(tmp_path, None)
    item = arrival(field.store)
    with field.store._transaction(write=True) as db:
        fact(db, '人物现况', '黑衣男子', 1)
        fact(db, '疑问', '这里是哪里？', 2)
        fact(db, '疑问', '这条人物观察与所引原句是否指向同一人？', 3)
        fact(db, '疑问', '本刻画面仍未检出可见人体，lux是否仍在附近？', 4)
        db.execute("update field_facts set details=? where kind='人物现况'", (journal.pack({'在场':'暂不可见'}),))
    assert not item._field_question_cue('talk')
    with field.store._transaction(write=True) as db:
        fact(db, '人物现况', '镜头中的男人', 5)
        db.execute("update field_facts set owner='lux',details=? where captured=5",
                   (journal.pack({'在场':'可见','视觉身份':{'状态':'已确认','称呼':'lux'}}),))
        db.execute("update field_facts set owner='lux',track_binding=? where captured=1",
                   (journal.pack({'state':'待核'}),))
        view = journal.view(journal.snapshot(db, 's', 'talk'), 4000)
        assert len(view['现场人物']) == 1
        assert '人物：lux；' in view['现场清晰度'] and len(view['未解疑问']) == 1
        assert len(journal.facts(db, 's', 'talk')) == 5
    assert '这里是哪里' in item._field_question_cue('talk')
    assert not item._field_question_cue('talk')


def test_repeated_room_detail_and_person_in_room_summary():
    old = '室内为浅黄色墙面，左侧木框门通走廊，门内可见绿植与灯光，右边墙有电源插座，右下角可复见饮水机。'
    extra = '室内浅黄色墙面，左侧木框门通走廊，门内可见绿植和灯光，右边墙有电源插座，右下角有饮水机；左侧有置物架。'
    text = journal._append_place(old, extra)
    assert text.count('木框门') == 1 and '置物架' in text
    clean = journal._place_description('厨房内有红灯。本刻画面中部有穿黑色连帽羽绒服的人正对镜头，背景为门框。')
    assert '红灯' in clean and '门框' in clean and '羽绒服' not in clean


def test_place_queue_timeout_keeps_batch_eligible(tmp_path, monkeypatch):
    comparisons = []
    def busy(*args):
        comparisons.append(args[2]['event'])
        raise LocalQueueBusy(1000)
    monkeypatch.setattr('jshi.situation.place_recall.recognize', busy)
    calls = []
    def ask(prompt, *, material, response_schema):
        calls.append(material)
        if response_schema['name'] == 'environment_first_view':
            return {'所见依据':'句1'}
        return {key:[] for key in response_schema['schema']['properties']}
    field = engine(tmp_path, ask)
    field.submit('stone', 's', '慢看', 'frame', time(), {PLACE:'室内有书架。'})
    field.submit('stone', 's', '慢看', 'next', time(), {PLACE:'门边放着椅子。'})
    field._settle('stone', inputs(field))
    assert comparisons == ['frame']
    assert calls and not inputs(field)
    assert '未吻合' not in str(calls)


def test_echo_evidence_requires_reference_and_no_independent_voice():
    echo = PlaybackEcho()
    echo.played('reply', 1, 'started', '你刚问的“忘掉没有”。', 0)
    row = Transcript('你刚问的。', 'guest', 420, 1200, True)
    assert not echo.confirmed_playback_echo(row)
    echo.render_evidence.extend((t, True, True, False) for t in range(0, 1200, 20))
    assert echo.confirmed_playback_echo(row)
    for changes in [dict(overlap=True), dict(voiceprint_id='lux'), dict(text='你先等一下。'),
                    dict(replaces_input_ids=('a',)), dict(start_ms=720)]:
        assert not echo.confirmed_playback_echo(replace(row, **changes))
    echo.render_evidence[-1] = (1180, True, True, True)
    assert not echo.confirmed_playback_echo(row)


def test_playback_echo_does_not_reappear_via_recovery_or_mask_a_user_correction():
    from jshi.voice.transcription_recovery import RecoveryIntake
    async def run():
        deliveries = []
        async def deliver(rows, **kwargs):
            deliveries.extend(rows)
        intake = RecoveryIntake(None, None, deliver, lambda *args: None)
        try:
            row = Transcript('你刚问的。', 'guest', 420, 1200, True)
            assert intake.claim_playback_echo(420, 1200)
            await intake.publish((row,), preliminary=True, source_span=(420, 1200))
            assert not deliveries
            human = replace(row, text='你刚问的我听到了。', end_ms=2150)
            await intake.publish((human,), source=human)
            assert [r.text for r in deliveries] == [human.text]
            assert not intake.claim_playback_echo(2100, 2400)
        finally:
            await intake.close()
    asyncio.run(run())


def test_incomplete_speech_overrides_redundant_links_with_mixed_holds():
    from tests.test_jev_split_modes import entry, run
    from tests.test_jev_work import DELIVERY
    updates = {'W1':'hold','W2':'keep'}
    result, model = run('split', entry('wait','redirect', utterance_complete='incomplete',
        work_updates=updates, work_target='', work_links={'I1':'W2'}, work_playback='pause'),
        delivery={**DELIVERY, 'state':'paused'})
    assert not result.model_error and not result.work_links
    assert result.pending_refs == ('I1',) and result.work_updates == updates
    assert len(model.requests) == 1


def test_direct_answer_with_held_links_does_not_claim_delivery_or_repeat_entry():
    from tests.test_jev_split_modes import entry, run, preparation
    from tests.test_jev_work import DELIVERY
    result, model = run('split', entry('prepare', 'redirect', work_updates={'W1':'hold','W2':'hold'},
        work_playback='pause', work_links={'I1':'W2'}, work_target='',
        work_coverage={'W1':{'scope':'none', 'remaining':'稍后处理'}, 'W2':{'scope':'none'}}),
        preparation(route='self_reply', reply='哈喽，我在。', level=3),
        delivery={**DELIVERY, 'state':'paused', 'short_chat':{'allowed':True,'scope':'general'},
                  'interaction_origin':{'text':'匠石'}})
    assert not result.model_error and not result.work_links and not result.work_coverage
    assert result.direct_reply == '哈喽，我在。'
    assert len(model.requests) == 1


def test_player_queue_reports_exact_candidate_to_the_next_review(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.delivery.begin('旧话。', 'lux-id')
            key = (c.epoch, 1)
            work = c.slow_work.open(key, question('记住我吧？', 'old'))
            await c._start_plan((ResponseItem('verbal', '这张脸我记住了。'),), 'lux-id', c.epoch, key)
            assert work.card()['待播候选答语'] == '这张脸我记住了。'
            assert c.pending_plans
        finally:
            await c.close()
    asyncio.run(run())


def test_invalid_visual_reference_gets_a_specific_retry_without_guessing():
    from jshi.situation.field_protocol import coerce_to_schema, visual_enum_hint
    schema = {'properties':{'人物现况':{'type':'array','items':{'type':'object','properties':{
        '处置':{'type':'string', 'enum':['修正 F1']}, '引文':{'type':'string','enum':['E1.1']},
    }}}}}
    data = coerce_to_schema({'人物现况':[{'处置':'修正F1', '引文':'E2.1'}]}, schema,
                            schema_name='environment_visual_facts')
    assert data['人物现况'] == [{'处置':'修正 F1', '引文':'E2.1'}]
    hint = visual_enum_hint(data, schema)
    assert '人物现况第1条' in hint and '引文' in hint and 'E2.1' not in hint


def test_unconfirmed_reentry_does_not_assign_the_familiar_speaker_to_a_back():
    old = {'id':1,'kind':'人物现况','owner':'lux','text':'曾看到正脸。','gap':'',
           'details':journal.pack({'在场':'未知','视觉身份':{'状态':'已确认','称呼':'lux'}})}
    back = {'id':2,'kind':'人物现况','owner':'lux','text':'背对镜头。','gap':'前后是否同一人待核。',
            'details':journal.pack({'在场':'可见','身份':'身份不明'}),
            'track_binding':journal.pack({'state':'待核', 'reason':'只见背影'})}
    state = {'facts':{'F1':old, 'F2':back}}
    view = journal.view(state, 4000)
    assert '人物：1人待核' in view['现场清晰度']
    assert view['现场人物']['F1']['对象'] == 'lux'
    assert view['现场人物']['F2']['对象'] != 'lux'
    assert back['owner'] == 'lux'
