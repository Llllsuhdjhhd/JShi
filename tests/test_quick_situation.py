from time import time
from types import SimpleNamespace
import json
import pytest

from jshi.models import ModelResponse
from jshi.situation import SituationStore
from jshi.situation.questions import QuestionLedger
from jshi.voice.situation import Evidence, read, apply_entry
from jshi.voice.jev import VoiceJEV
from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter, apply_scene_situation
from tests.test_jev_split_modes import run, entry
from tests.test_voice import process


def services(path):
    return SimpleNamespace(situation=SituationStore(path),situation_questions=QuestionLedger(path))


def question(action, ref='new', text='对方是否希望我在这里等他？'):
    return {'ref':ref,'action':action,'question':text,'basis':'对方正要离开，弄清这次安排会影响我接下来怎么做。'}


def delta(ref, text):
    return {'refs':[ref], 'changes':[{'field':'现场理解','scope':'live','text':text,'refs':[ref]}]}


def test_camera_visit_cannot_resume_a_previous_web_exchange_without_a_new_cue(tmp_path):
    proc = services(tmp_path/'subject.db')
    now = time()
    old = read(proc,'stone','web-text',{'I1':Evidence('web-question',now-1754,('lux',),'home')})
    old.apply('quick_speech', {'refs':['I1'],'changes':[
        {'field':'当前交往','scope':'live','text':'刚才在谈机器人。','refs':['I1']},
        {'field':'所处空间','scope':'lasting','text':'住处有红色吊灯。','refs':['I1']}]},
        activity='web', question={**question('defer',text='他想聊机器人吗？'),'scope':'situation'})
    later = read(proc,'stone','web-text',{'I1':Evidence('second',now-1753,('lux',))})
    later.apply('quick_speech',None,activity='second-q', question={
        **question('retain',text='他希望用哪个称呼？'),'scope':'person','basis':'上次在谈机器人的时候提过。'})

    def view(*, who=(), place='', visual=True):
        reading = read(proc,'stone','phone',{'V1':Evidence('current',now,who,place,visual=True)},
                       visual_initiative=visual)
        return reading.material()
    empty = view()
    assert '机器人' not in str(empty) and not empty['相关疑问']
    revisiting = view(who=('lux',),place='home')
    assert '机器人' not in str(revisiting)
    assert '红色吊灯' in str(revisiting['已有认识']) and '他希望用哪个称呼' in str(revisiting['相关疑问'])
    assert '当前交往' not in revisiting.get('已有认识范围',{}).values()
    assert '机器人' in str(view(who=('lux',), visual=False))
    during = read(proc,'stone','phone',{'V1':Evidence('wave',now+1,visual=True)},visual_initiative=True)
    during.apply('quick_visual',None,activity='wave-review',question={
        **question('retain',text='门口的人在向谁挥手？'),'scope':'situation'})
    assert '在向谁挥手' in str(view()['相关疑问'])


@pytest.mark.parametrize('legacy', [False, True])
def test_visual_question_basis_belongs_to_its_own_visit_even_after_playback(tmp_path, legacy):
    from contextlib import closing
    proc = services(tmp_path/'subject.db')
    ledger = proc.situation_questions
    now = time()
    words = '以后怎么称呼你？'
    first = read(proc,'stone','camera-a',{'I1':Evidence('audio-a',now-4,('lux',))})
    first.apply('quick_speech',delta('I1','在门口见到了熟人。'),activity='tentative-name',spoken=words,
                question={**question('ask',text=words),'scope':'person'})
    next_visit = read(proc,'stone','camera-b',{'I1':Evidence('audio-b',now-2,('lux',))})
    other_basis = '他说刚才念的是收件人的称呼。'
    next_visit.apply('quick_speech',delta('I1','在清点包裹。'),activity='parcel-name',
                     question={**question('retain','Q1',text=words),'basis':other_basis})
    if legacy:
        with closing(ledger._db()) as db:
            db.execute('delete from situation_question_event_sessions')
    pid = proc.situation.current('stone')['process_id']

    def view(visit):
        return ledger.read('stone',pid,('lux',),visual_session=visit)['context']['Q1']

    for delivered in (False, True):
        if delivered:
            assert ledger.acknowledge('stone','tentative-name',words,medium='audio',receipt_id='late-a')
        assert '依据' not in view('camera-a')
        assert view('camera-b')['依据'] == other_basis
        assert view(None)['依据'] == other_basis
        assert view('camera-a')['状态'] == ('已问，等待回答' if delivered else '待弄清')
    frozen = ledger.read('stone',pid,('lux',))
    assert ledger.accept('stone',pid,frozen,question('defer','Q1',text=words),evidence_id='pause-b',
                         occurred_at=time(),target_ids=('lux',),session_id='camera-b')
    assert not ledger.read('stone',pid,('lux',), visual_session='camera-a')['context']


@pytest.mark.parametrize('mode',['split','combined'])
def test_quiet_speech_can_learn_without_speaking_and_rejects_stale(tmp_path,mode):
    proc = services(tmp_path/'subject.sqlite')
    now = time()
    reading = read(proc,'stone','visit',{'I1':Evidence('raw-utterance',now,('known-person',))})
    request = entry('background','keep',interaction='none', situation_update=delta('I1','我听到他们还要回来。'),
                    question_update=question('retain'))
    decision, model = run(mode, first=request, delivery={'state':'completed','now':now*1000,
        '_situation_material':reading.material()})
    assert decision.judged and decision.route=='background', decision.model_error
    assert len(model.requests)==1 and '环境场与本轮依据' in model.requests[0].input_text
    apply_entry(reading,decision,'real-activity',stale=True)
    assert not proc.situation.current('stone')['process_id']
    apply_entry(reading,decision,'real-activity')
    snap = proc.situation.current('stone','visit')
    assert snap['fields']['现场理解']['value']=='我听到他们还要回来。'
    ledger = proc.situation_questions
    assert ledger.read('stone',snap['process_id'],('known-person',))['context']['Q1']['状态']=='待弄清'
    assert not ledger.read('stone',snap['process_id'],('somebody-else',))['context']


@pytest.mark.parametrize('changed_process', [False, True])
def test_new_separately_grounded_question_survives_a_conflicting_summary_only_in_its_process(
        tmp_path,changed_process):
    proc = services(tmp_path/'scene.db')
    now = time()-6
    first = read(proc,'stone','visit',{'I1':Evidence('first',now)})
    first.apply('quick_speech',delta('I1','刚开始收拾。'))
    late = read(proc,'stone','visit',{'I1':Evidence('earlier',now+1),'I2':Evidence('independent',now+2)})
    current = proc.situation.current('stone','visit')
    proc.situation.apply(proc.situation.propose('stone',session_id='visit',source='main',source_id='newer',
        process_id=current['process_id'],base_revision=current['revision'],occurred_at=now+3,
        changes={'现场理解':'已经收拾好了。'},start_new=changed_process))
    q = {**question('retain',text='我们还要等哪位同伴？'), 'scope':'situation','sources':['I2']}
    receipt = late.apply('quick_speech',delta('I1','还在收拾。'),question=q)
    assert receipt['status'] == 'stale'
    frozen = proc.situation.current('stone','visit')
    got = proc.situation_questions.read('stone',frozen['process_id'])['context']
    assert bool(got) == (not changed_process)
    assert frozen['fields']['现场理解']['value'] == '已经收拾好了。'


def test_independent_question_reaches_entry_and_read_only_handoff_even_if_added_this_turn(tmp_path):
    proc = services(tmp_path/'subject.db')
    now = time()
    reading = read(proc,'stone','visit',{'I1':Evidence('heard',now)})
    first = question('retain', text='展厅是否还向参观者开放？')
    reading.apply('quick_speech',None,activity='opening-hours',question=first)
    reading = read(proc,'stone','visit',{'I1':Evidence('new-remark',now+1)})
    proposed = question('retain',text='下一站的入口在哪里？')
    dec, model = run('split',first=entry(front=None,question_update=proposed),
        delivery={'state':'completed','_situation_material':reading.material()})
    assert dec.judged and dec.route == 'main'
    initial, transfer = model.requests
    assert first['question'] in initial.input_text and proposed['question'] not in initial.input_text
    material = transfer.input_text.split('【环境场的待解疑问】\n')[1].split('\n\n')[0]
    pending = json.loads(material)
    assert [row['疑问'] for row in pending] == [first['question'], proposed['question']]
    assert pending[1]['状态'] == '待弄清' and pending[1]['本轮入口判断'] == '新提出，待写回'
    assert '环境场与本轮依据' not in transfer.input_text

    stale_read = read(proc,'stone','visit',{})
    quiet, model = run('combined',first=entry('background','keep',interaction='none'),
        delivery={'state':'completed','_situation_material':stale_read.material()})
    assert quiet.judged and first['question'] in model.requests[0].input_text
    assert '本次仅读取' in model.requests[0].system_extra
    assert 'question_update' not in model.requests[0].system_extra
    assert not stale_read.apply('quick_speech',None,activity='missing-source',question=question('observed','Q1'))


def test_same_question_for_two_people_stays_distinct_in_handoff():
    from jshi.voice.situation import pending_question_material
    query = '他愿意一起走吗？'
    material = {'相关疑问':{'Q1':{'疑问':query,'状态':'已问，等待回答','所涉人物':['P1']}}}
    guard = {'targets_by_ref':{'Q1':('first',)},'source_targets':{'I1':('first',),'I2':('second',)},
             'labels_by_id':{'first':'P1','second':'P2'}}
    proposed = {**question('retain',text=query),'scope':'person','sources':['I2']}
    both = pending_question_material(material, proposed, guard=guard)
    assert [q['所涉人物'] for q in both] == [['P1'],['P2']]
    duplicate = pending_question_material(material, {**proposed, 'sources':['I1']}, guard=guard)
    assert duplicate == [material['相关疑问']['Q1']]


@pytest.mark.parametrize('section', ['环境场与本轮依据', '已有认识与本轮依据'])
def test_pending_visual_and_shared_question_are_sent_once_with_shared_state(section):
    from tests.test_jev_split_modes import Model
    query = '在入口等候的人要一起走吗？'
    shared = {'已有认识':{},'相关疑问':{'Q1':{'疑问':query, '状态':'已问，等待回答'}},'本轮可引用材料':['V1']}
    material = {'上次仍待弄清':query,section:shared,'近期已播问题与随后回应':[{'已播问题':'我们还等谁？'}]}
    model = Model([{'route':'quiet','expression':''}])
    result = VoiceJEV(model,fallback_models=[]).visual_response('stone',material)
    assert result and model.requests[0].input_text.count(query) == 1
    sent = json.loads(model.requests[0].input_text)
    assert sent['环境场与本轮依据']['相关疑问']['Q1']['状态'] == '已问，等待回答'
    assert '近期已播问题与随后回应' in sent and '上次仍待弄清' in material


def test_question_about_present_person_survives_when_unrelated_old_questions_recede(tmp_path,monkeypatch):
    proc = services(tmp_path/'scene.sqlite3')
    now = [100.]
    monkeypatch.setattr('jshi.situation.questions.time',lambda:now[0])
    initial = read(proc,'stone','visit',{'I1':Evidence('raw',100,('person-a',))})
    initial.apply('quick_speech',None,question=question('retain'),activity='question-1')
    ledger = proc.situation_questions
    pid = proc.situation.current('stone','visit')['process_id']
    ledger.accept('stone',pid,ledger.read('stone',pid),question('retain',text='刚才的声音从哪里来？'),
                  evidence_id='heard',occurred_at=101)
    now[0] += 86400
    material = ledger.read('stone',pid,('person-a',))['context']
    assert [row['疑问'] for row in material.values()] == ['对方是否希望我在这里等他？']
    assert not ledger.read('stone',pid,('someone-else',))['context']


def test_scene_question_survives_a_change_of_speaker_and_person_question_keeps_its_owner(tmp_path):
    proc = services(tmp_path/'scene.sqlite3')
    at = time() - 5
    reporter = read(proc,'stone','visit',{'I1':Evidence('first',at,('guide',))})
    reporter.apply('quick_speech',None,question={**question('retain',text='眼前哪个入口通往中庭？'),
        'scope':'situation','sources':['I1']},activity='open-scene-question')
    reader = read(proc,'stone','visit',{'I1':Evidence('next',at+1,('guide',))})
    reader.apply('quick_speech',None,question={**question('retain',text='这位向导愿意怎样被称呼？'),
        'scope':'person','sources':['I1']},activity='open-person-question')
    ledger = proc.situation_questions
    pid = proc.situation.current('stone','visit')['process_id']
    assert len(ledger.read('stone',pid,('guide',))['refs']) == 2
    for targets in [(),('visitor',)]:
        item, = ledger.read('stone',pid,targets)['context'].values()
        assert item['疑问'] == '眼前哪个入口通往中庭？'
    other = ledger.read('stone',pid,('visitor',))
    assert other['targets_by_ref'] == {'Q1':()}
    assert ledger.accept('stone',pid,other,question('answered','Q1',text='眼前哪个入口通往中庭？'),
                         evidence_id='answer',occurred_at=at+2,target_ids=('visitor',))
    privileged = ledger.read('stone',pid,('guide',))
    person_ref = next(k for k,v in privileged['context'].items() if v['疑问'].startswith('这位向导'))
    assert privileged['targets_by_ref'][person_ref] == ('guide',)
    assert not ledger.accept('stone',pid,privileged,{**question('answered',person_ref),'scope':'situation'},
                             evidence_id='wrong-owner',occurred_at=at+3,target_ids=('visitor',))


@pytest.mark.parametrize('chars', [540,800])
def test_all_applicable_open_questions_precede_bases_and_closed_reminders(tmp_path, chars):
    proc = services(tmp_path/'scene.sqlite3')
    ledger = proc.situation_questions
    now = time() - 30
    seed = read(proc,'stone','visit',{'V1':Evidence('first',now,visual=True)})
    seed.apply('quick_visual',None,question=question('leave',text='曾经想问、对方已经拒绝的问题？'),
               activity='closed')
    pid = proc.situation.current('stone','visit')['process_id']
    expected = {}
    for n in range(16):
        text = f'第{n}处看到的标志代表哪一段路，接下来要怎么走？'
        action = ('ask','retain','defer')[n%3]
        proposal = {**question(action,text=text), 'basis':'仍在同一路段，需要把路线弄清楚。'*8}
        frozen = ledger.read('stone',pid)
        assert ledger.accept('stone',pid,frozen,proposal,occurred_at=now+n,evidence_id=f'e-{n}',spoken=text)
        if action == 'ask':
            assert ledger.acknowledge('stone',f'e-{n}',text,medium='display',receipt_id=f'r-{n}')
        expected[text] = {'ask':'已问，等待回答','retain':'待弄清','defer':'暂缓'}[action]
    frozen = ledger.read('stone',pid,chars=chars)
    assert {v['疑问']:v['状态'] for v in frozen['context'].values()} == expected
    assert all('依据' not in v for v in frozen['context'].values())
    assert set(frozen['refs']) == set(frozen['context'])
    assert set(frozen['versions']) == set(frozen['refs'].values())
    assert {v['text'] for v in proc.situation.display('stone','visit',questions=ledger)['questions']} == set(expected)


def test_hidden_recent_resolution_prevents_a_repeat_only_for_its_original_target(tmp_path, monkeypatch):
    from jshi.situation.questions import repeated_ask
    proc = services(tmp_path/'scene.sqlite3')
    now = [100.]
    monkeypatch.setattr('jshi.situation.questions.time',lambda:now[0])
    reading = read(proc,'stone','visit',{'I1':Evidence('first',100.,('one',))})
    text = '你希望我怎么称呼？'
    reading.apply('quick_speech',None,question={**question('leave',text=text),'scope':'person'},activity='refused')
    ledger = proc.situation_questions
    pid = proc.situation.current('stone','visit')['process_id']
    mapping = {'I1':('one',),'I2':('two',)}
    def guard():
        return {**ledger.read('stone',pid,('one','two'),chars=0),'source_targets':mapping}
    frozen = guard()
    assert frozen['context'] == {}
    ask = {**question('ask',text=text),'sources':['I1'],'scope':'person'}
    assert repeated_ask(frozen,ask)
    assert not repeated_ask(frozen,{**ask,'sources':['I2']})
    assert not repeated_ask(frozen,{**ask,'scope':'situation'})
    assert not repeated_ask(ledger.read('stone','other-process',('one',)),ask)
    now[0] += 86400
    assert not repeated_ask(guard(),ask)


@pytest.mark.parametrize('medium',['audio','display'])
def test_question_acknowledgement_requires_completed_delivery_and_same_coordinates(tmp_path,medium):
    proc = services(tmp_path/'s.sqlite')
    at = time()-10
    ref = {'V1':Evidence('snapshot',at,('someone',),'place-scope',('frame',))}
    initial = read(proc,'s','visit',ref)
    spoken = '等你回来，我们再出发？'
    initial.apply('quick_visual',None,question=question('ask'),spoken=spoken,activity='visual-iteration')
    snap = proc.situation.current('s'); pid=snap['process_id']
    ledger=QuestionLedger(tmp_path/'s.sqlite')
    def visible():
        return ledger.read('s',pid,('someone',))
    assert visible()['context']['Q1']['状态']=='待弄清'
    assert not ledger.acknowledge('s','visual-iteration','等你回来，',medium=medium,receipt_id='partial')
    assert ledger.acknowledge('s','visual-iteration',spoken,medium=medium,receipt_id='complete')
    assert not ledger.acknowledge('s','visual-iteration',spoken,medium=medium,receipt_id='duplicate')
    assert visible()['context']['Q1']['状态']=='已问，等待回答'
    old = visible()
    assert not ledger.accept('s',pid,old,question('ask','Q1'),evidence_id='idle',occurred_at=time(),target_ids=('someone',),spoken=spoken)
    assert not ledger.accept('s',pid,old,question('answered','Q1'),evidence_id='wrong-speaker',occurred_at=time(),target_ids=('other',))
    assert ledger.accept('s',pid,old,question('answered','Q1'),evidence_id='real-answer',occurred_at=time(),target_ids=('someone',))
    assert visible()['context']['Q1']['状态']=='对方已解答'
    assert not ledger.accept('s',pid,old,question('defer','Q1'),evidence_id='late-writer',occurred_at=time(),target_ids=('someone',))


def test_scene_writer_reads_the_field_and_only_writes_interaction_history(tmp_path):
    proc=services(tmp_path/'s.sqlite')
    now=time()*1000
    db=JEVSceneStore(tmp_path/'scene.json')
    db.append('snapshot-abc',{'text':'等候的人离开镜头。','at':now,'kind':'visual_observation',
        '_observed_people':['known'],'_observed_place':'true-place','_observed_sources':['original-frame']})
    snapshot=db.snapshot()
    ref=snapshot['event_refs']['snapshot-abc']
    class Writer:
        def generate(self,req):
            assert '未解疑问' in req.input_text and '视觉' not in req.purpose
            assert '反馈' not in req.output_schema['properties'] and 'situation_update' not in req.output_schema['properties']
            assert 'original-frame' not in req.input_text and 'true-place' not in req.input_text
            return ModelResponse(model='fixture',text=json.dumps({'scene':'人已离开镜头。'}))
    result,_=JEVSceneWriter(Writer(),process=proc).run('s',snapshot,'')
    assert not proc.situation.current('s')['process_id']
    assert db.commit(snapshot,result)
    apply_scene_situation(snapshot,'actual-write')
    stored=proc.situation.history('s',place_id='true-place')
    assert not stored and result=='人已离开镜头。'


def test_fast_context_retains_spatial_overview_when_people_fill_the_budget(tmp_path):
    from jshi.situation import SPATIAL_SCOPE
    proc = services(tmp_path/'scene.sqlite3')
    at = time()
    changes = {f'人物{n}':'交谈经过'*45 for n in range(9)}
    changes[SPATIAL_SCOPE] = '门廊转角连着平台，上楼以后仍可看见入口的拱形窗。'
    proc.situation.apply(proc.situation.propose('s', session_id='visit',source='test',source_id='observed',
                                                occurred_at=at, changes=changes))
    shown = read(proc,'s','visit',{'V1':Evidence('frame',at,visual=True)}).snap
    included = shown['context']['过程认识']
    assert included[SPATIAL_SCOPE] == changes[SPATIAL_SCOPE]
    assert set(included) == set(shown['scope_refs'].values())
    assert 1 < len(included) < len(changes)


def test_first_observed_room_survives_a_keep_for_an_unrelated_dispute(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 6)
    proc = services(tmp_path/'s.sqlite')
    store = proc.situation
    def put(i, at, value, **kwargs):
        return store.apply(store.propose('stone', session_id='visit', source='test', source_id=i,
            occurred_at=at, evidence=[i], changes={'谁在说话':value}, **kwargs))
    put('initial', 1, '门边的人')
    first = store.current('stone')
    put('new',3,'门外的人')
    put('conflict',2,'桌边的人', base_revision=first['revision'], process_id=first['process_id'])
    refs = {'E6':Evidence('own-frame',4,visual=True),'E13':Evidence('recent-turn',5)}
    reading = read(proc,'stone','visit',refs)
    code, = reading.snap['scope_refs']
    check, = reading.snap['review_refs']
    change = {'field':'所处空间','text':'仍在同一室内，右侧红色半球吊灯和书桌陈设延续。','scope':'live',
              'refs':['E6','E13'],'scope_ref':code,'recheck_ref':check,'decision':'keep',
              'reason':'本帧与先前取景的参照物对得上。'}
    result = reading.apply('interaction_write',{'refs':['E6','E13'],'changes':[change]})
    assert result['applied_fields']==['所处空间']
    state = store.current('stone','visit')
    assert state['fields']['所处空间']['value']==change['text']
    assert state['fields']['谁在说话']['value']=='门外的人' and state['review_refs']==reading.snap['review_refs']


def test_voice_playback_acknowledges_complete_question_only(process):
    import asyncio
    from jshi.app.voice import VoiceConversation
    from tests.test_voice import FakeCloud
    async def go():
        async def send(message):
            pass
        conversation = VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(None))
        try:
            text = '我们可以明天再来。你想几点？'
            observed = read(process,'stone',conversation.session_id,{'I1':Evidence('input',time()-2,('lux-id',))})
            observed.apply('quick_speech',None,question=question('ask'),spoken=text,activity='quick-question')
            db = process.situation_questions
            pid = process.situation.current('stone')['process_id']
            audio = conversation.delivery.begin(text,'lux-id')
            conversation.delivery.generated(audio.reply_id)
            conversation.reply_epochs[audio.reply_id]='quick-question'
            def state():
                return db.read('stone',pid,('lux-id',))['context']['Q1']['状态']
            for i in range(len(audio.texts)):
                await conversation.acknowledge({'reply_id':audio.reply_id,'segment':i,'phase':'completed'})
                assert state()==('已问，等待回答' if i==len(audio.texts)-1 else '待弄清')
        finally:
            await conversation.close()
    asyncio.run(go())


def test_idle_main_question_is_only_asked_after_page_render(process, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient,TestServer
    from jshi.app.voice import create_app
    from jshi.models import ResponseItem,ResponsePlan
    from jshi.subject.wakeups import WakeQueue
    from jshi.voice.config import VoiceConfig
    now=[0.]
    init = WakeQueue.__init__
    monkeypatch.setattr(WakeQueue,'__init__',lambda self,**kw:init(self,clock=lambda:now[0],seconds=10))
    words='要我把刚才的安排再说明一下吗？'
    def generate(request):
        return ModelResponse(model='fixture',text=words,response_plan=ResponsePlan('respond',
            items=(ResponseItem('verbal',words),)),question_update=question('ask',text='我需要补充说明安排吗？'))
    monkeypatch.setattr(process.cognition,'generate',generate)
    async def go():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig('')))) as client:
            now[0]=11
            headers={'Origin':str(client.make_url('/')).rstrip('/')}
            opened=await client.post('/initiative-results',json={'object_id':'lux-id'},headers=headers)
            data=await opened.json()
            assert opened.status==200 and data['reply']==words, data
            pid=process.situation.current('stone')['process_id']
            def state():
                return process.situation_questions.read('stone',pid,('lux-id',))['context']['Q1']['状态']
            assert state()=='待弄清'
            for body,state_after in [(dict(activity_id=data['activity_id'],text='另一次回答'),'待弄清'),
                                     (dict(activity_id=data['activity_id'],text=data['reply']),'已问，等待回答')]:
                assert (await client.post('/question-displayed',json=body,headers=headers)).status==204
                assert state()==state_after
    asyncio.run(go())


def test_visual_learner_consumes_independent_stable_changes_at_review_interval():
    import asyncio
    from unittest.mock import Mock
    from jshi.app.visual_arrival import VisualArrival
    async def go():
        store=SimpleNamespace(frame_is_live=lambda *args:True,_brief_scope=lambda *args:{'field_stream':'camera','start_seq':0})
        conversation=SimpleNamespace(pending_visual_question=None,wakeups=Mock(),enqueue_turn=Mock())
        captures=SimpleNamespace(active=SimpleNamespace(accepting=True,capture_id='phone'))
        selected=[]
        gate=VisualArrival(Mock(sayhello=None), 's',SimpleNamespace(store=store,config=SimpleNamespace(recent_scene_seconds=90)),
                           captures,conversation=lambda:conversation,busy=lambda:False,text_wakes=Mock(),
                           offer_scene_observation=lambda obs,session,iid:selected.append((obs['description'],iid)))
        at=time()-103
        async def emit(offset,desc,reason='periodic_refresh'):
            await gate.deliver({'frame':str(offset),'id':'snapshot-'+str(offset),'captured':at+offset,'description':desc,
                                'reason':reason,'model':'independent','field':{'contact':'无明确招呼'}},None)
        await emit(0,'桌上放着一张还没展开的纸。')
        await emit(2,'桌上放着一张还没展开的纸。')
        await emit(7,'纸翻过来了。')
        await emit(92,'纸已经摊开，我能看见图案。')
        await emit(93,'沿用上一帧。','local_detection')
        assert [r[0] for r in selected]==['桌上放着一张还没展开的纸。','纸已经摊开，我能看见图案。']
        assert all(r[1] for r in selected)
    asyncio.run(go())


def test_visual_model_respects_answered_ref_without_discarding_other_sentence():
    from tests.test_jev_split_modes import Model
    spoken='我等你回来。我们在哪里会合？'
    reminder=question('ask','Q1',text='我们在哪里会合？')
    reminder['wording']='我们在哪里会合？'
    gate=VoiceJEV(Model([dict(route='speak',recipient='现场',expression=spoken,encounter='收到。',pending='',question_update=reminder)]),
                  fallback_models=[])
    material={'环境场与本轮依据':{'已有认识':{},'本轮可引用材料':['V1'],
                '相关疑问':{'Q1':{'疑问':'我们在哪里会合？','状态':'对方已解答','依据':'对方约好门口。'}}}}
    plan=gate.visual_response('s',material)
    assert plan.verbal_text()=='我等你回来。'


def test_packet_restores_local_scope_and_keeps_independent_changes(tmp_path):
    proc=services(tmp_path/'s.sqlite')
    first=read(proc,'s','visit',{'I1':Evidence('first',time()-5)})
    first.apply('quick_speech',delta('I1','我看见大家准备出发。'))
    current=read(proc,'s','visit',{'I1':Evidence('next',time()-1)})
    scope=next(iter(current.snap['scope_refs']))
    good=delta('I1','先前的'+scope+'需要补充：他们把车停在门口。')
    good['changes'] += [dict(field='核999',text='伪造的名词。',scope='live',refs=['I1']),
                        dict(field='无关的坏字段',text='越界引用。',scope='live',refs=['I77']),
                        dict(field='同行者',text='有人还在门口等。',scope='live',refs=['I1'])]
    current.apply('quick_speech',good)
    fields=proc.situation.current('s')['fields']
    assert fields['现场理解']['value']=='先前的现场理解需要补充：他们把车停在门口。'
    assert fields['同行者']['value']=='有人还在门口等。'
    assert '核999' not in fields and '无关的坏字段' not in fields


def test_confirmed_speaker_is_bound_per_utterance_and_revised_only_with_grounded_evidence():
    from jshi.voice.situation import audio_owners
    from jshi.voice.jev import BatchItem
    profiles=SimpleNamespace(get=lambda owner:SimpleNamespace(status='confirmed'))
    rows=[dict(n=1,source='voice',who='P1',joint_evidence={'confirmation':{'p':'P1'}}),
          dict(n=2,source='voice',who='P2',person_scope='unaligned_cloud_span')]
    codes={'P1':'alice','P2':'bob'}
    assert audio_owners(rows,codes,profiles)=={'I1':('alice',),'I2':()}
    revised=BatchItem(1,'',speaker_pick='P2',speaker_level='确定',attribution_basis='本句复核画面与原话。')
    assert audio_owners(rows,codes,profiles,[revised])=={'I1':('bob',),'I2':()}
    tentative=BatchItem(1,'',speaker_pick='P2',speaker_level='可能')
    assert audio_owners(rows,codes,profiles,[tentative])=={'I1':(),'I2':()}


def test_single_visual_moment_needs_further_evidence_for_lasting_familiarity(tmp_path):
    proc=services(tmp_path/'s.sqlite'); now=time()
    first=read(proc,'s','one',{'V1':Evidence('snapshot1',now-9,visual=True)})
    update=delta('V1','我看见墙边放着工具。')
    update['changes'][0]['scope']='lasting'
    first.apply('quick_visual',update)
    old=proc.situation.current('s','two')
    assert '现场理解' in old['context']['此前会话的现场线索（当前待核）']
    second=read(proc,'s','two',{'V1':Evidence('snapshot2',now,visual=True)})
    row=update['changes'][0]
    row.update(scope_ref=next(iter(second.snap['scope_refs'])),text='两次进来时工具都放在墙边。')
    second.apply('quick_visual',update)
    assert not proc.situation.current('s','two')['fields']['现场理解']['live']


@pytest.mark.parametrize('case,adopted',[('supported',True),('unused_recheck',True),('invented_review_only',False),('no_reason',False),('same_source',False)])
def test_only_grounded_direct_correction_tolerates_redundant_accept(tmp_path,case,adopted):
    proc=services(tmp_path/'s.sqlite');now=time()
    first=read(proc,'s','one',{'I1':Evidence('initial-event',now-9)})
    first.apply('quick_speech',delta('I1','约好在北门见。'))
    original='initial-event' if case=='same_source' else 'actual-correction'
    later=read(proc,'s','one',{'I1':Evidence(original,now)})
    patch=delta('I1','原来约好的是南门。')
    change=patch['changes'][0]
    change.update(scope_ref=next(iter(later.snap['scope_refs'])),supersedes=True,decision='accept',reason='刚看到原始约定。')
    if case in {'unused_recheck','invented_review_only'}: change['recheck_ref']='核999'
    if case=='invented_review_only': change.pop('supersedes')
    if case=='no_reason': change.pop('reason')
    later.apply('interaction_writer',patch)
    value=proc.situation.current('s')['fields']['现场理解']['value']
    assert (value=='原来约好的是南门。') is adopted


def test_quick_review_controls_are_only_present_for_a_shown_dispute():
    from jshi.voice.situation import instructions,output_properties
    base={'已有认识范围':{'知2':'约定'},'本轮可引用材料':['I1']}
    def fields(material):
        return output_properties(material)['situation_update']['properties']['changes']['items']['properties']
    assert 'recheck_ref' not in instructions(base) and 'recheck_ref' not in fields(base)
    assert 'decision' not in fields(base) and 'supersedes' in fields(base)
    review={**base,'待重审':{'核2':{'范围':'约定'}}}
    assert 'recheck_ref' in instructions(review)
    assert fields(review)['recheck_ref']['enum']==['核2']
    blank={'本轮可引用材料':['I1']}
    assert 'supersedes' not in instructions(blank) and 'scope_ref' not in fields(blank)


def test_wrong_recheck_cannot_claim_an_existing_dispute(tmp_path):
    proc=services(tmp_path/'s.sqlite'); now=time()
    first=read(proc,'s','visit',{'I1':Evidence('first',now-5)})
    first.apply('quick_speech',delta('I1','地点还不清楚。'))
    upcoming=read(proc,'s','visit',{'I1':Evidence('upcoming',now-2)})
    previous=read(proc,'s','visit',{'I1':Evidence('slow',now-3)})
    upcoming.apply('quick_speech',delta('I1','有人说是北门。'))
    previous.apply('interaction_writer',delta('I1','先前有人说南门。'))
    fresh=read(proc,'s','visit',{'I1':Evidence('map',now)})
    assert fresh.snap['review_refs']
    attempt=delta('I1','原来一直是南门。')
    attempt['changes'][0].update(scope_ref=next(iter(fresh.snap['scope_refs'])),recheck_ref='核999',decision='accept',
                                 supersedes=True,reason='核对了约定。')
    fresh.apply('quick_speech',attempt)
    latest=proc.situation.current('s','visit')
    assert latest['fields']['现场理解']['value']=='有人说是北门。'
    assert latest['review_refs']


def test_curiosity_round_keeps_independent_questions_and_only_acknowledges_spoken_one(tmp_path):
    from jshi.voice.situation import instructions, output_properties, pending_question_material
    from jshi.models.schema_check import validate
    proc = services(tmp_path/'s.db')
    now = time()
    r = read(proc,'stone','visit',{'I1':Evidence('hello',now,('lin',)), 'V1':Evidence('board',now,visual=True)})
    words = '你刚才为什么笑？'
    primary = dict(question('ask',text=words),wording=words,scope='person',sources=['I1'])
    extra = dict(question('retain',text='厨房旁边的木板现在是做什么用的？'),scope='situation',sources=['V1'])
    both = dict(primary,additional=[extra])
    mat = r.material()
    assert all(x in instructions(mat) for x in ('我想逐渐熟悉','家庭','逛街','月亮船','柳湾街'))
    validate(both,output_properties(mat)['question_update'])
    assert len(pending_question_material(mat,both))==2
    update = delta('I1','她说上次我们聊过包饺子。')
    update['changes'][0]['kind'] = '经过'
    r.apply('quick_speech',update,activity='turn-1',question=both,spoken=words)
    assert proc.situation_questions.acknowledge('stone','turn-1',words,medium='audio',receipt_id='played')
    later = read(proc,'stone','visit',{'I1':Evidence('answer',now+5,('lin',))})
    rows = later.material()['相关疑问']
    assert {v['疑问']:v['状态'] for v in rows.values()} == {words:'已问，等待回答',extra['question']:'待弄清'}
    assert '〔经过〕' in str(later.material()['已有认识'])
    later.apply('quick_speech',None,activity='answers',question=dict(question('answered',next(k for k,v in rows.items() if v['疑问']==words)),additional=[
        question('answered',next(k for k,v in rows.items() if v['疑问']==extra['question']))]))
    assert not proc.situation.display('stone','visit',questions=proc.situation_questions)['questions']


def test_crowded_field_keeps_a_bounded_read_and_all_open_questions_in_storage(tmp_path):
    from jshi.situation import budget
    proc = services(tmp_path/'s.db')
    at = time()
    first = read(proc,'stone','visit',{'I1':Evidence('origin',at)})
    first.apply('quick_speech',delta('I1','我们走过拱桥。'))
    for i in range(70):
        r = read(proc,'stone','visit',{'I1':Evidence(f'input-{i}',at+i)})
        r.apply('quick_speech',None,activity=f'turn-{i}',question=question('retain',text=f'第{i}段路上看到的木牌是做什么用的？'))
    last = read(proc,'stone','visit',{'I1':Evidence('next',at+90)})
    m = last.material()
    assert 0 < len(m['相关疑问']) < 70
    assert budget.cost({k:m[k] for k in ('已有认识','相关疑问','已有认识范围') if k in m}) <= m['环境场可读预算']
    with proc.situation._transaction() as db:
        assert db.execute("select count(*) from situation_questions where state='retain'").fetchone()[0]==70
