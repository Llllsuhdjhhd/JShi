from __future__ import annotations

import asyncio
import json
from threading import Event
from time import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from jshi.app.voice import VoiceConversation, create_app
from jshi.models import ModelRequest, ModelResponse, ResponseItem, ResponsePlan, build_user
from jshi.core import SubjectState
from jshi.voice.config import VoiceConfig
from jshi.voice.dialogue import VoiceDialogue


def test_legacy_delivery_close_does_not_refresh_old_playback(tmp_path):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    state=VoiceDialogue(tmp_path/'legacy-clock.json')
    def row(kind,at,**content):
        return SimpleNamespace(event_type=kind,created_at=datetime.fromtimestamp(at/1000,timezone.utc),content=content)
    common={'reply_id':'r','session_id':'old','played_text':'我在呢。','state':'completed'}
    state.import_history('stone',[
        row('voice_delivery',1000000,**common),
        row('voice_playback_clock',1001000,reply_id='r',segment=0,phase='completed',received_at_ms=1001000),
        row('voice_delivery',2000000,**common)])
    assert state.state['replies'][0]['played_at']['0']==1001000
    assert state.recent('stone',cutoff=2000001,session='new')==[]
    assert state.recent('stone',cutoff=1002000,session='new')[0]['scope']=='previous_session'
from jshi.voice.direct_reply import reply_state
from jshi.voice.jev import VoiceJEV
from jshi.voice.volc import Transcript
from tests.test_voice import FakeCloud, Model, process


class ScriptedControl:
    """The fixture returns decisions, not a second implementation of intent matching."""
    def __init__(self, *decisions):
        self.decisions = iter(decisions)
        self.requests = []

    def generate(self, request):
        if request.purpose == 'voice_jev_scene':
            return ModelResponse(model='scene-fixture',text=json.dumps({'scene':'近期在交往。'}))
        self.requests.append(request)
        payload = json.loads(request.input_text)
        decision = next(self.decisions)
        if isinstance(decision, str):
            decision = {'control':decision}
        result = {'items':[{'i':r['i'], 'person':r.get('p') if r.get('source') == 'web_text' else 'unknown',
                           'certainty':'confirmed' if r.get('source') == 'web_text' else 'unknown',
                           'why':'本次测试提供的语义判断'} for r in payload['input']['lines']],
                  'level':3,'recall_memory':False,'main_image':'omit','control':'redirect',
                  'route':'main','reply':''}
        result.update(decision)
        return ModelResponse(text=json.dumps(result,ensure_ascii=False),model='control-fixture')


def test_dialogue_defaults_to_confirmed_segments_and_retains_raw_output(tmp_path):
    state = VoiceDialogue(tmp_path/'dialogue.json')
    assert not state.include_unplayed
    state.input('s','question','杭州天气怎么样？','lux')
    state.plan('s','answer','session',['我先问一个问题。','你要哪个城市的天气？'])
    state.bind('answer','reply')
    assert '你要哪个城市' not in state.note('s')
    state.played('reply',0)
    note = state.note('s')
    assert '我先问一个问题。' in note and '你要哪个城市' not in note
    state.stop('session')
    request = ModelRequest(purpose='subject_activity',input_text='我引用你要哪个城市的天气？',
        subject_state=SubjectState('s','匠石','测试'),
        persona_user_text='旧计划：你要哪个城市的天气？\n当前输入：我引用你要哪个城市的天气？',
        context=({'pending_text':'你要哪个城市的天气？'},))
    filtered = state.request(request)
    assert '旧计划：你要哪个城市' not in filtered.persona_user_text
    assert request.input_text in filtered.persona_user_text
    assert 'pending_text' not in filtered.context[0]
    assert '你要哪个城市' in state.path.read_text(encoding='utf-8')  # Diagnostic source remains intact.
    state.configure(True)
    assert '你要哪个城市' in state.note('s') and '未确认播出' in state.note('s')
    assert VoiceDialogue(state.path).include_unplayed


def test_waiting_ack_text_stays_visible_before_playback_receipt(tmp_path):
    state = VoiceDialogue(tmp_path/'dialogue.json')
    state.plan('s','formal','session',['正式回复还没播出。'])
    state.plan('s','ack','session',['我查一下天气'], hide_until_played=False)
    note = '【本轮过渡语】已安排语音，未确认播出，可能跳过："我查一下天气"。'
    assert '我查一下天气' in state.filter_text(note)
    assert '正式回复还没播出' not in state.filter_text('旁白：正式回复还没播出。')


def test_delivery_note_and_sources_share_one_snapshot(tmp_path, monkeypatch):
    from jshi.core.withdrawal import WithdrawalPolicy
    state = VoiceDialogue(tmp_path/'dialogue.json')
    state.input('s', 'first', '原先', '甲')
    state.input('s', 'second', '说法', '甲')
    state.revise_input('s', ('first', 'second'), '这周改三点。')
    state.input('s', 'current', '正在问的', '甲')
    state.input('other', 'other-id', '另一人', '乙')
    state.plan('s', 'voice', 'mic', ['知道了。', '待播。'], input_ids=['first'])
    state.bind('voice', 'player-id')
    state.played('player-id', 0)
    state.plan('s', 'text:web-id', 'web', ['收到。'], shown=True)
    state = VoiceDialogue(state.path)
    original = state.recent
    calls = []

    def concurrent(*args, **kwargs):
        calls.append(1)
        snapshot = original(*args, **kwargs)
        state.played('player-id', 1)
        return snapshot

    monkeypatch.setattr(state, 'recent', concurrent)
    frozen = state.delivery_fields('s', exclude={'current'})
    assert len(calls) == 1
    text = frozen['delivery_context']
    assert '这周改三点。' in text and '知道了。' in text and '收到。' in text
    assert '待播。' not in text and '正在问的' not in text and '另一人' not in text
    assert set(frozen['delivery_source_ids']) == {
        'first', 'second', 'reply:voice:0', 'player-id', 'reply:text:web-id:0', 'web-id'}
    assert all(ref not in text for ref in frozen['delivery_source_ids'])
    assert all('source_ids' not in entry for entry in original('s', include_ids=True, group_replies=True))
    policy = WithdrawalPolicy(tmp_path)
    policy.refs['s'] = {'second'}
    assert policy.intersects('s', [dict(envelope=frozen)])


def test_fast_handoff_only_omits_complete_exchanges_already_in_delivery_snapshot(tmp_path):
    from dataclasses import replace
    from jshi.memorycontrol.fast_queue import FastMemoryItem

    state = VoiceDialogue(tmp_path / 'dialogue.json')
    state.input('s', 'user-id', '算吧。', '甲')
    state.plan('s', 'mic:jev-x-early', 'mic', ['明白。', '只是偏好。'], input_ids=['user-id'])
    state.bind('mic:jev-x-early', 'player-id')
    state.played('player-id', 0)
    state.displayed('player-id')
    _, partial = state.delivery_snapshot('s')
    state.played('player-id', 1)
    fields, full = state.delivery_snapshot('s')
    item = FastMemoryItem(input_id='user-id', subject_id='s', session_id='mic',
                          reply_id='jev-x-early', speaker_object_id='actor', speaker_label='甲',
                          user_text='甲：算吧。', reply_text='明白。只是偏好。', played_text='明白。只是偏好。',
                          occurred_at=time(), memory_status='pending', playback_state='completed')
    assert state.covers_fast_exchange(full, item)
    assert not state.covers_fast_exchange(partial, item)
    assert not state.covers_fast_exchange(full[1:], item)  # user line fell out of the window
    assert not state.covers_fast_exchange(full, replace(item, playback_state='partial'))
    assert not state.covers_fast_exchange(full, replace(item, reply_id='jev-other'))
    assert not state.covers_fast_exchange(full, replace(item, input_id='earlier'))
    assert not state.covers_fast_exchange(full, replace(item, user_text='乙：算吧。'))
    assert not state.covers_fast_exchange(full, replace(item, user_text='乙：在。\n甲：算吧。'))
    assert 'player-id' in fields['delivery_source_ids'] and 'player-id' not in fields['delivery_context']


def test_delivery_source_ids_do_not_reduce_window(tmp_path):
    state = VoiceDialogue(tmp_path/'dialogue.json')
    for i in range(34):
        state.input('s', 'host-' + str(i) + 'a' * 240, '第' + str(i) + '句', '甲')
    old = state.recent('s', include_ids=True)
    snapshot = state.delivery_fields('s')
    assert len(old) == 24
    assert len(snapshot['delivery_source_ids']) == 32
    assert snapshot['delivery_source_ids'][-24:] == tuple(r['input_id'] for r in old)
    assert '第2句' in snapshot['delivery_context'] and '第1句' not in snapshot['delivery_context']
    assert all(r['text'] in snapshot['delivery_context'] for r in old)


def test_dialogue_cutoff_and_subject_scope_do_not_mix_delivery(tmp_path):
    state=VoiceDialogue(tmp_path/'dialogue.json')
    before=time()*1000
    state.plan('one','answer','s',['另一主体尚未播出的回答。'])
    state.bind('answer','reply')
    state.played('reply',0)
    assert '另一主体' not in state.note('one',cutoff=before)
    state.plan('two','secret','t',['只属于第二主体的未播出正文。'])
    assert state.filter_text('只属于第二主体的未播出正文。',subject='one')=='只属于第二主体的未播出正文。'
    assert '只属于第二主体' not in state.filter_text('只属于第二主体的未播出正文。',subject='two')


def test_context_filter_preserves_current_input_and_structured_json(tmp_path):
    state=VoiceDialogue(tmp_path/'dialogue.json')
    state.plan('s','p','session',['原先未播出的回答。'])
    text='原先未播出的回答。'
    request=ModelRequest(purpose='subject_activity',subject_state=SubjectState('s','匠石','测试'),
        input_text='1. P1：'+text+'\n入口说明',input_items=({'text':text},),
        persona_user_text='【此时的输入】\n1. lux：'+text)
    assert text in state.request(request).persona_user_text
    body=json.dumps({'input':'请解释“我准备说”的含义','plan':text},ensure_ascii=False)
    filtered=json.loads(state.filter_text(body))
    assert filtered['input']=='请解释“我准备说”的含义'
    assert text not in filtered['plan']


def test_stop_reaches_player_even_if_dialogue_disk_write_fails(process,monkeypatch):
    async def run():
        sent=[]
        async def send(message):sent.append(message)
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            await c._start_plan((ResponseItem('verbal','这是尚未完成的回复。',('lux-id',)),),
                                'lux-id',c.epoch,(c.epoch,0))
            def fail():raise OSError('disk unavailable')
            with monkeypatch.context() as patch:
                patch.setattr(c.dialogue,'_save',fail)
                await c.stop('semantic_stop')
            assert c.delivery.snapshot()['state']=='stopped'
            assert any(m['type']=='stop' for m in sent)
        finally:await c.close()
    asyncio.run(run())


def test_participation_withdrawal_cancels_playback_pending_and_late_generation(process):
    from tests.test_jev_split_modes import Model as EntryModel, entry
    async def run():
        sent = []
        async def send(message): sent.append(message)
        model = EntryModel([entry('background', 'stop', interaction='none', front=None,
            decision_reason='外部上下文已撤回匠石继续参与的前提')])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        c.person_reviewer = None
        try:
            old_epoch = c.epoch
            items = (ResponseItem('verbal', '已经生成但还没有播完的内容。', ('lux-id',)),)
            await c._start_plan(items, 'lux-id', old_epoch, (old_epoch, 1))
            await c._start_plan(items, 'lux-id', old_epoch, (old_epoch, 2))
            assert c.pending_plans
            # The semantic result is supplied by the fixture. No stop word.
            await c.accept(Transcript('这是我们两个之间的事。', 'A', 0, 2000, True))
            await asyncio.wait_for(c.queue.join(), 3)
            assert c.epoch > old_epoch and c.delivery.snapshot()['state'] == 'stopped'
            assert not c.pending_plans
            stop_index = max(i for i, m in enumerate(sent) if m['type'] == 'stop')
            # A non-cancellable remote generation completing later cannot play.
            await c._start_plan(items, 'lux-id', old_epoch, (old_epoch, 3))
            await asyncio.sleep(.01)
            assert not any(m['type'] == 'audio' for m in sent[stop_index + 1:])
            assert len([r for r in model.requests if r.purpose == 'voice_jev_entry']) == 1
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('utterance,control', [
    ('哦你别说你别说了哎呀你说得太多了停一下','stop'),
    ('先让我想想，现在不用你继续解释了','stop'),
    ('别停，接着说','keep'),
    ('他说了一句停一下，我在复述','keep'),
    ('不是这个问题，现在帮我看另一件事','redirect'),
])
def test_semantic_control_uses_one_model_call_without_keyword_override(utterance,control):
    model = ScriptedControl(control)
    result = VoiceJEV(model, mode='legacy').decide_batch('s',[{'n':1,'text':utterance}],[],{'state':'playing'})
    assert result.control == control and result.judged
    assert len(model.requests) == 1
    assert result.items[0].speaker_pick == 'unknown'  # Unknown identity does not prevent stopping.


def test_context_setting_is_same_origin_boolean_and_persistent(process):
    async def run():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig('')))) as client:
            assert (await (await client.get('/api/voice-context')).json()) == {'include_unplayed':False}
            assert (await client.post('/api/voice-context',json={'include_unplayed':True})).status == 403
            headers={'Origin':str(client.make_url('')).rstrip('/')}
            assert (await client.post('/api/voice-context',headers=headers,json={'include_unplayed':'true'})).status == 400
            response=await client.post('/api/voice-context',headers=headers,json={'include_unplayed':True})
            assert await response.json() == {'include_unplayed':True}
            assert VoiceDialogue(process.repository.path.parent/'voice_dialogue.json').include_unplayed
    asyncio.run(run())


def test_standalone_text_jev_question_is_shared_with_main(process):
    first=process.experience('stone','你好',object_ref='lux',objects={'lux':'lux-id'})
    reply_state(process).prime('stone',first)
    model=ScriptedControl({'route':'self_reply','reply':'你要哪个城市的天气？'},'redirect','keep')
    async def run():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig(''),jev=VoiceJEV(model, mode='legacy')))) as client:
            headers={'Origin':str(client.make_url('')).rstrip('/')}
            response=await client.post('/text-input',headers=headers,json={'object_id':'lux-id','text':'天气怎么样？'})
            assert (await response.json())['route']=='self_reply'
            response=await client.post('/text-input',headers=headers,json={'object_id':'lux-id','text':'杭州'})
            assert response.status==200
            assert (await response.json())['route']=='main'
            main_text = build_user(process.cognition.requests[-1])
            assert '你要哪个城市的天气？' in main_text
            records = process.repository.list_history('stone',limit=100)
            envelope = next(r.content['envelope'] for r in records
                            if r.event_type == 'external_input' and '杭州' in r.content['text'])
            refs = envelope['delivery_source_ids']
            assert any(ref.startswith('reply:text:') for ref in refs)
            assert all(ref not in main_text for ref in refs)
            assert '【输入当时的信封现场材料】' in main_text and '言2' in main_text
            assert '键入' in main_text
            before=len(process.cognition.requests)
            response=await client.post('/text-input',headers=headers,json={'object_id':'lux-id','text':'我在跟旁边的人说话'})
            body=await response.json()
            assert body['route']=='main'
            assert len(process.cognition.requests)==before+1
            assert '对匠石说' in build_user(process.cognition.requests[-1])
    asyncio.run(run())


@pytest.mark.parametrize('include',[False,True])
def test_jev2_filters_unplayed_source_and_main_scene_with_same_switch(process,include):
    from jshi.voice.jev_scene import JEVSceneWriter
    class Writer:
        requests=[]
        def generate(self,request):
            self.requests.append(request)
            return ModelResponse(model='scene-fixture',text=json.dumps({'scene':'当前正在交流，播放器尚未确认完整交付。'}))
    async def run():
        async def send(message):pass
        c=VoiceConversation(process,'stone',FakeCloud(),send,scene_idle_s=60)
        writer=Writer()
        c.person_reviewer=JEVSceneWriter(writer)
        try:
            c.dialogue.configure(include)
            c.dialogue.plan('stone','pending','test',['尚未播出的具体回答。'])
            c.jev_scene_store.append('event',{'p':'匠石','text':'尚未播出的具体回答。','at':time()*1000,'basis':'尚未播出'})
            process.zone_store.apply_edit('stone',(),append_blocks=('我准备说：“尚未播出的具体回答。”',))
            c.schedule_person_review((),())
            await asyncio.wait_for(c.person_review_queue.join(),3)
            assert len(writer.requests)==1
            assert ('尚未播出的具体回答。' in writer.requests[0].input_text)==include
            snapshot=c.jev_scene_store.snapshot()
            assert snapshot['revisions'][-1]['events'][0]['payload']['text']=='尚未播出的具体回答。'
            assert snapshot['revisions'][-1]['material_window']['model_input_ids']==['event']
        finally:await c.close()
    asyncio.run(run())


def test_jev_weather_question_reaches_following_main_context_after_playback(process):
    first=process.experience('stone','你好',object_ref='lux',objects={'lux':'lux-id'})
    reply_state(process).prime('stone',first)
    model=ScriptedControl({'route':'self_reply','reply':'你要哪个城市的天气？'},'redirect')
    async def run():
        sent=[]
        async def send(message):sent.append(message)
        c=VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(model, mode='legacy'),scene_idle_s=60)
        c.person_reviewer=None
        try:
            before=len(process.cognition.requests)
            await c.typed('天气怎么样？','lux-id')
            await asyncio.wait_for(c.turn_queue.join(),3)
            assert len(process.cognition.requests)==before
            reply=next(m for m in sent if m['type']=='reply')
            assert '你要哪个城市' not in c.dialogue.note('stone')
            if c.tts_task:await c.tts_task
            await c.acknowledge({'reply_id':reply['reply_id'],'segment':0,'phase':'started'})
            await c.acknowledge({'reply_id':reply['reply_id'],'segment':0,'phase':'completed'})
            await c.typed('杭州','lux-id')
            await asyncio.wait_for(c.turn_queue.join(),3)
            user=build_user(process.cognition.requests[-1])
            assert '你要哪个城市的天气？' in user and '天气怎么样' in user and '杭州' in user
            records = process.repository.list_history('stone',limit=100)
            envelope = next(r.content['envelope'] for r in records
                            if r.event_type == 'external_input' and '杭州' in r.content['text'])
            assert reply['reply_id'] in envelope['delivery_source_ids']
            assert reply['reply_id'] not in user
            payload=json.loads(model.requests[-1].input_text)
            assert any(r['text']=='你要哪个城市的天气？' for r in payload['conversation'])
            assert len(model.requests)==2
            assert any(r.event_type=='voice_delivery' for r in process.repository.list_history('stone',limit=100))
        finally:await c.close()
    asyncio.run(run())


@pytest.mark.parametrize(('control', 'old_use', 'route', 'expected'), [
    ('stop', 'end', 'background', []),
    ('redirect', 'end', 'main', ['这是新问题的回答。']),
    ('keep', 'keep', 'background', ['这是旧问题的回答。']),
])
def test_control_while_thinking_does_not_wait_for_old_model_or_revive_it(process, control, old_use, route, expected):
    entered, release, exited = Event(), Event(), Event()

    class BlockingMain(Model):
        def generate(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                entered.set()
                from jshi.subject.cancellation import check
                try:
                    while not release.wait(.025):
                        check()
                finally:
                    exited.set()
                text = '这是旧问题的回答。'
            else:
                assert exited.is_set(), '新问题须等同一主体的旧推理收尾'
                text = '这是新问题的回答。'
            return ModelResponse(text=text, model='main',
                response_plan=ResponsePlan('respond', items=(ResponseItem('verbal', text, ('lux-id',)),)))

    process.cognition = BlockingMain()
    model = ScriptedControl('redirect', {'control':control, 'route':route, 'work_updates':{'W1':old_use},
        'work_target':'', 'utterance_complete':'complete', 'decision_reason':'本轮判断旧问题及新要求',
        'decision_refs':['I1']})

    async def run():
        sent = []
        async def send(message):
            sent.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='legacy', fallback_models=[]), scene_idle_s=60)
        c.person_reviewer = None
        try:
            await c.typed('先回答第一个问题', 'lux-id')
            assert await asyncio.to_thread(entered.wait, 2)
            generation = c.epoch
            old = c.slow_work.current['W1']
            stops_before = sum(m['type'] == 'stop' for m in sent)
            await asyncio.wait_for(c.typed('我还有新的控制要求', 'lux-id'), 2)
            await asyncio.wait_for(c.input_idle.wait(), 2)
            assert '先回答第一个问题' in json.loads(model.requests[-1].input_text)['在途慢思考']['W1']['问题和条件']
            assert old.disposition == old_use
            assert not release.is_set() and not exited.is_set()
            assert c.epoch == generation and sum(m['type'] == 'stop' for m in sent) == stops_before
            assert not any(m['type'] == 'reply' for m in sent)

            release.set()
            await asyncio.wait_for(c.turn_queue.join(), 3)
            assert exited.is_set()
            replies = [m for m in sent if m['type'] == 'reply']
            assert [m['text'] for m in replies] == expected
            assert len(process.cognition.requests) == (2 if route == 'main' else 1)
            for reply in replies:
                for phase in ('started', 'completed'):
                    await c.acknowledge({'reply_id':reply['reply_id'], 'segment':0, 'phase':phase})
                assert reply['text'] in c.dialogue.note('stone')
            if old_use == 'end':
                assert '旧问题的回答' not in c.dialogue.note('stone')
                assert '旧问题的回答' not in process.pending_scene.render('stone')
        finally:
            release.set()
            await c.close()

    asyncio.run(run())


def test_reply_target_name_never_shows_the_internal_id():
    from types import SimpleNamespace
    profiles = {
        'OBJ-scene': SimpleNamespace(label='语音现场', source='voice_scene'),
        'OBJ-lux': SimpleNamespace(label='lux', source='manual'),
        'OBJ-blank': SimpleNamespace(label='OBJ-blank', source='voice_anonymous'),
    }
    talk = SimpleNamespace(process=SimpleNamespace(profiles=SimpleNamespace(get=profiles.get)))
    assert VoiceConversation.reply_target_name(talk, 'OBJ-scene') == '现场'
    assert VoiceConversation.reply_target_name(talk, 'OBJ-lux') == 'lux'
    assert VoiceConversation.reply_target_name(talk, 'OBJ-blank') == '对方'
    assert VoiceConversation.reply_target_name(talk, '') == '现场'


@pytest.mark.parametrize('control, playback, expected', [
    ('keep', None, 'playing'),
    ('stop', None, 'stopped'),
    ('keep', 'continue', 'playing'),
    ('keep', 'pause', 'paused'),
    ('stop', 'stop', 'stopped'),
])
def test_identical_speech_and_reason_follow_structured_playback_decision(process, control, playback, expected):
    from tests.test_jev_split_modes import Model as EntryModel, entry
    from tests.test_slow_work_delivery import question

    async def run():
        sent = []

        async def send(message):
            sent.append(message)

        # Deliberately keep both the transcript and the explanation identical.
        text = '你先等一下'
        result = entry('background', control, interaction='none', front=None,
                       decision_reason='话中有停说含义，具体对象不明。',
                       items=[dict(i=1, person='unknown', certainty='unknown', why='来声不明')])
        if playback:
            result.update(work_updates={'W1': 'keep'}, work_target='', work_playback=playback)
        model = EntryModel([result])
        voice = VoiceConversation(process, 'stone', FakeCloud(), send,
                                  jev=VoiceJEV(model, mode='split', fallback_models=[]))
        try:
            key = (voice.epoch, 1)
            if playback:
                voice.slow_work.open(key, question('今天怎么安排？', 'prior'))
            await voice._start_plan((ResponseItem('verbal', '先去古镇。', ('lux-id',)),), 'lux-id', voice.epoch, key)
            await asyncio.wait_for(asyncio.shield(voice.tts_task), 3)
            reply = voice.delivery.current
            await voice.acknowledge({'reply_id': reply.reply_id, 'segment': 0, 'phase': 'started'})
            await voice.accept(Transcript(text, 'A', 0, 1000, True))
            await asyncio.wait_for(voice.queue.join(), 3)
            await asyncio.wait_for(voice.turn_queue.join(), 3)
            requests = [r for r in model.requests if r.purpose == 'voice_jev_entry']
            assert len(requests) == 1 and text in requests[0].input_text
            verdict, = [m for m in sent if m['type'] == 'jev_completeness']
            assert not verdict['failed'] and verdict['control'] == control
            assert reply.state == expected
            commands = [m['type'] for m in sent if m.get('reply_id') == reply.reply_id
                        and m['type'] in {'stop', 'pause', 'resume'}]
            assert commands == {'playing': [], 'stopped': ['stop'], 'paused': ['pause']}[expected]
            assert not process.cognition.requests
        finally:
            await voice.close()

    asyncio.run(run())
