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
    assert len(model.requests)==1 and '已有认识与本轮依据' in model.requests[0].input_text
    apply_entry(reading,decision,'real-activity',stale=True)
    assert not proc.situation.current('stone')['process_id']
    apply_entry(reading,decision,'real-activity')
    snap = proc.situation.current('stone','visit')
    assert snap['fields']['现场理解']['value']=='我听到他们还要回来。'
    ledger = proc.situation_questions
    assert ledger.read('stone',snap['process_id'],('known-person',))['context']['Q1']['状态']=='待弄清'
    assert not ledger.read('stone',snap['process_id'],('somebody-else',))['context']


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


def test_scene_writer_grounds_only_accepted_independent_observations(tmp_path):
    proc=services(tmp_path/'s.sqlite')
    now=time()*1000
    db=JEVSceneStore(tmp_path/'scene.json')
    db.append('snapshot-abc',{'text':'等候的人离开镜头。','at':now,'kind':'visual_observation',
        '_observed_people':['known'],'_observed_place':'true-place','_observed_sources':['original-frame']})
    snapshot=db.snapshot()
    ref=snapshot['event_refs']['snapshot-abc']
    class Writer:
        def generate(self,req):
            assert '相关疑问' in req.input_text and '视觉' not in req.purpose
            assert 'original-frame' not in req.input_text and 'true-place' not in req.input_text
            return ModelResponse(model='fixture',text=json.dumps({'scene':'人已离开镜头。','situation_update':delta(ref,'我已经看不见他。')}))
    result,_=JEVSceneWriter(Writer(),process=proc).run('s',snapshot,'')
    assert not proc.situation.current('s')['process_id']
    assert db.commit(snapshot,result)
    apply_scene_situation(snapshot,'actual-write')
    stored=proc.situation.history('s',place_id='true-place')
    assert stored and 'original-frame' in stored[0]['evidence'] and 'known' in stored[0]['person_ids']


def test_fast_context_retains_spatial_overview_when_people_fill_the_budget():
    from jshi.situation import SPATIAL_SCOPE
    from jshi.voice.situation import _fast_view
    people = {f'人物{n}':'交谈经过'*45 for n in range(9)}
    spatial = {SPATIAL_SCOPE:'门廊转角连着平台，上楼以后仍可看见入口的拱形窗。'}
    snapshot = {'context':{'人物':people,'已有认识':spatial},'scope_refs':{'知2':SPATIAL_SCOPE}}
    shown, _ = _fast_view(snapshot,{})
    assert shown['context']['已有认识']==spatial
    assert shown['scope_refs']=={'知2':SPATIAL_SCOPE}
    assert len(shown['context']['人物'])<len(people)


def test_first_observed_room_survives_a_keep_for_an_unrelated_dispute(tmp_path):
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
        gate=VisualArrival(Mock(), 's',SimpleNamespace(store=store,config=SimpleNamespace(recent_scene_seconds=90)),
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
    gate=VoiceJEV(Model([dict(route='speak',expression=spoken,encounter='收到。',pending='',question_update=reminder)]),
                  fallback_models=[])
    material={'已有认识与本轮依据':{'已有认识':{},'本轮可引用材料':['V1'],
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
