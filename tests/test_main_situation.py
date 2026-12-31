from dataclasses import replace
import json
from pathlib import Path
from time import time

import pytest

from jshi.core.envelope import InputEnvelope, InputPart, SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse, ResponsePlan, STIMULUS_IDLE
from jshi.models.prompt import build_system, build_user
from jshi.skill.cognition import CognitionSkill
from tests.test_write_zone_split import ReplyModel, runtime


def utterance(session, text='是他接着摆。', *, known=True):
    who = SpeakerEvidence('local', 'OBJ-USER' if known else '', 'user' if known else '来人',
                          'recognized' if known else 'unknown', 'user_selected' if known else 'unidentified')
    current = SceneUtterance(text, who, 0, 0, input_id=session + '-utterance')
    return InputEnvelope(session, 'text', (InputPart('text', text),), who, current_utterances=(current,))


def test_visual_handoff_cannot_revive_a_previous_visits_unanswered_topic(tmp_path):
    requests = []

    class Thinking(ReplyModel):
        def generate(self, request):
            requests.append(build_user(request))
            return ModelResponse(model=self.name, response_plan=ResponsePlan(mode='wait'))

    process, _ = runtime(tmp_path, Thinking(), None)
    store = process.situation
    for session, scope, value, age in [
        ('web', '交谈进度', '机器人落地的话题还等我答。', 1754),
        ('phone', '当前来人', '刚有人走到镜头前。', 1),
    ]:
        store.apply(store.propose('stone', session_id=session, source='fast', source_id=session,
            occurred_at=time()-age, changes={scope:value}, live_fields=[scope]))
    e = InputEnvelope('phone', 'initiative', (), SpeakerEvidence('environment'),
                      cognition_mode='initiative', visual_snapshot_id='current-camera-sample')
    process.experience('stone', e.text, envelope=e, stimulus=STIMULUS_IDLE, defer_write=True)
    assert '刚有人走到镜头前' in requests[-1]
    assert '机器人落地' not in requests[-1]
    assert store.current('stone', 'web')['fields']['交谈进度']['value'] == '机器人落地的话题还等我答。'


@pytest.mark.parametrize('pack', ['wood', 'smith', 'suxipo', 'aqiu'])
@pytest.mark.parametrize('initiative', [False, True])
def test_main_and_initiative_read_and_update_the_same_situation(tmp_path, pack, initiative):
    updated = {'scope': '轮到谁', 'understanding': '对方还在安排下一步，我可以先等。', 'basis': '他正在指给同伴看。'}

    class Thinking(ReplyModel):
        def generate(self, request):
            self.request = request
            return ModelResponse(model=self.name, response_plan=ResponsePlan(mode='wait'), scene_updates=[updated])

    model = Thinking()
    process, _ = runtime(tmp_path, model, None)
    process.style_packs.set('stone', pack)
    if pack != 'wood':
        process.zone_store.boot('stone', value='我是匠石。', scene=['有人在摆桌子。'])
    store = process.situation
    store.apply(store.propose('stone', session_id='same', source='fast', source_id='fast-private-id',
        occurred_at=time() - 2, changes={'轮到谁': '他把盒子推向同伴。'}, live_fields=['轮到谁']))
    envelope = utterance('same')
    if initiative:
        envelope = InputEnvelope('same', 'initiative', (), envelope.speaker, cognition_mode='initiative')
    process.experience('stone', envelope.text, envelope=envelope,
                       stimulus=STIMULUS_IDLE if initiative else 'speech', defer_write=True)
    user = build_user(model.request)
    assert '【当前环境场】' in user and '轮到谁' in user and '他把盒子推向同伴。' in user
    assert all(part in user for part in ('所处环境','现场人物与关系','近期过程','未解疑问'))
    assert 'fast-private-id' not in build_user(model.request)
    system = CognitionSkill(model).system_extra(model.request)
    prompt = build_system(replace(model.request, system_extra=system))
    if not initiative:
        assert prompt.count('只承接他确认的那一点') == 1
        assert '不换个问法继续追问' in prompt
        assert '眼前所见不能代替回忆' in prompt
        assert '有对应的保存结果才说已经记下' in prompt
    assert '发现矛盾' in prompt and '独立线索沿用原scope' not in prompt
    assert ('在response_plan.items写入channel为verbal' if pack == 'wood' else '在reply写出要说的原句') in system
    assert 'recheck_ref' not in system and '"decision":' not in system and '核1' not in system
    assert model.request.situation_refs['scopes'] == ('知1',)
    state = store.current('stone', 'same')
    assert updated['understanding'] in state['context']['本次现场线索']['轮到谁']
    assert updated['basis'] in state['context']['本次现场线索']['轮到谁']
    assert '轮到谁' in store.current('stone', 'next')['context']['此前会话的现场线索（当前待核）']
    if not initiative:
        assert envelope.current_utterances[0].input_id in store.history('stone')[0]['evidence']


def test_wood_empty_respond_and_outward_action_remain_distinct():
    from jshi.skill.cognition import _to_model_response
    empty = _to_model_response({'response_plan':{'mode':'respond','reason':'接住纠正'}},'wood')
    assert empty.response_plan.mode == 'think' and not empty.response_plan.verbal_text()
    action = {'channel':'embodied','text':'看桌面'}
    for mode in ('respond','wait','think'):
        out = _to_model_response({'response_plan':{'mode':mode,'items':[action]}},'wood')
        assert out.response_plan.mode == mode and out.response_plan.items[0].text == '看桌面'


def test_disputed_field_exposes_only_its_frozen_review_and_evidence_codes():
    from jshi.core.scene_updates import scoped_scene_schema
    from jshi.subject.situation import situation_instruction
    refs = dict(scopes=('知2',), reviews=('核3',), evidence=('N4','M2'))
    fields = scoped_scene_schema(refs)['items']['properties']
    assert fields['scope_ref']['enum'] == ['知2'] and fields['recheck_ref']['enum'] == ['核3']
    assert fields['evidence_refs']['items']['enum'] == ['N4','M2'] and 'decision' in fields
    assert 'recheck_ref' in situation_instruction(refs)
    empty = scoped_scene_schema({})['items']['properties']
    assert set(empty) == {'scope','understanding','basis','operation','ongoing','kind'}
    assert empty['kind']['enum'] == ['已知','经过','判断','约定']


def test_delayed_main_cannot_republish_an_obsolete_fast_field(tmp_path):
    class Thinking(ReplyModel):
        def generate(self, request):
            store = process.situation
            store.apply(store.propose('stone', session_id='live', source='fast', source_id='new-event',
                occurred_at=time(), changes={'当前活动': '两人已收好盒子'}, live_fields=['当前活动']))
            return ModelResponse(model=self.name, response_plan=ResponsePlan(mode='wait'), scene_updates=[
                {'scope':'当前活动', 'understanding':'还在摆盒子', 'basis':'先前的观察'},
                {'scope':'下一步', 'understanding':'明天还要继续', 'basis':'本句说“明天接着来”', 'ongoing':True}])

    process, _ = runtime(tmp_path, Thinking(), None)
    envelope = utterance('live', '明天接着来')
    process.experience('stone', envelope.text, envelope=envelope, defer_write=True)
    state = process.situation.current('stone','live')
    assert state['fields']['当前活动']['value'] == '两人已收好盒子'
    assert '下一步' in state['context']['过程认识']
    event, = process.pending_scene.shared_events('stone')
    assert event['update']['scope'] == '下一步'
    assert '还在摆盒子' not in str(event)


def test_main_question_survives_rejected_summary_in_the_same_process(tmp_path):
    from jshi.situation import SUMMARY_SCOPE
    class Thinking(ReplyModel):
        def generate(self, request):
            store = process.situation
            store.apply(store.propose('stone', session_id='visit', source='fast', source_id='newer',
                occurred_at=time(), changes={SUMMARY_SCOPE:'大家已经到门口了。'}, live_fields=[SUMMARY_SCOPE]))
            return ModelResponse(model=self.name,response_plan=ResponsePlan(mode='wait'),scene_updates=[
                {'scope':SUMMARY_SCOPE,'understanding':'大家还在屋里。','basis':'先前所见。'}],
                question_update={'ref':'new','scope':'situation','question':'明天在哪里集合？',
                                 'action':'retain','basis':'下一次会合的地点仍未定。'})

    process, _ = runtime(tmp_path, Thinking(), None)
    store = process.situation
    store.apply(store.propose('stone',session_id='visit',source='fast',source_id='start',occurred_at=time()-2,
        changes={SUMMARY_SCOPE:'大家在出发前整理行李。'}, live_fields=[SUMMARY_SCOPE]))
    message = utterance('visit','明天再聚。')
    process.experience('stone',message.text,envelope=message,defer_write=True)
    here = store.current('stone','visit')
    assert here['fields'][SUMMARY_SCOPE]['value'] == '大家已经到门口了。'
    assert process.situation_questions.read('stone',here['process_id'])['context']['Q1']['疑问'] == '明天在哪里集合？'


def test_reflection_experience_rechecks_person_place_and_session(tmp_path):
    from jshi.subject.situation import situation_material
    from jshi.assembly.port import AssemblySpeaker
    from jshi.core.main_input import make_input
    process, _ = runtime(tmp_path, ReplyModel(), None)
    store = process.situation
    put = store.apply(store.propose('stone',session_id='visit',source='fast',source_id='one',
        occurred_at=time()-2, changes={'目的': '在看版画'}))
    process.reflection_memory.save_situation_review('stone','journey',put['process_id'],1,[
        dict(scope='journey', key=put['process_id'], content='沿用上次核对的版次。',
             source_refs=['one'], person_ids=[], place_ids=[]),
        dict(scope='journey', key=put['process_id'], content='他只给我看的私人笔记。',
             source_refs=['one'], person_ids=['OBJ-USER'], place_ids=['工作室'])])
    known = AssemblySpeaker('OBJ-USER','user',status='confirmed')
    item = make_input('input',known.object_id,known.label,'好',level='确定')
    current = replace(process.assemble_current_state('stone','好'), speaker=known, input_items=(item,),
        source_session_id='visit', situation_snapshot=store.current('stone','visit'),
        visual_snapshot={'place_scope_id':'工作室','environment_experience':{'status':'reported','place':'工作室'}})
    assert '私人笔记' in situation_material(process,current)
    assert '私人笔记' not in situation_material(process, replace(current,speaker=None))
    assert '私人笔记' not in situation_material(process, replace(current,
        visual_snapshot={'environment_experience':{'status':'candidate','place':'工作室'}}))
    assert '核对的版次' not in situation_material(process,replace(current,
        source_session_id='next', situation_snapshot=store.current('stone','next')))


def test_grounded_place_experience_survives_person_history_and_ineligible_recent_items(tmp_path):
    from jshi.subject.situation import situation_material
    from jshi.assembly.port import AssemblySpeaker
    from jshi.core.main_input import make_input
    process, _ = runtime(tmp_path, ReplyModel(), None)
    receipt = process.situation.apply(process.situation.propose('stone',session_id='visit',source='fast',source_id='seen',
        occurred_at=time(), changes={'行程':'仍在楼内'}))
    pid = receipt['process_id']
    def save(scope, key, entries):
        process.reflection_memory.save_situation_review('stone', scope, key, 1, [
            dict(scope=scope,key=key,content=content,source_refs=['seen'],person_ids=people,place_ids=['工作室'])
            for content, people in entries])
    save('person','OBJ-USER', [('人物经验'+str(i)+'有据可查。'*19,['OBJ-USER']) for i in range(3)])
    save('place','工作室',[('走廊在接待桌的右手边。',[])] + [('另一人的私事'+str(i),['other']) for i in range(3)])
    save('journey',pid,[('我已经从楼梯走到了接待处。',[])])
    speaker = AssemblySpeaker('OBJ-USER','user',status='confirmed')
    utterance = make_input('input',speaker.object_id,speaker.label,'你好',level='确定')
    current = replace(process.assemble_current_state('stone','你好'),speaker=speaker,input_items=(utterance,),
        source_session_id='visit',situation_snapshot=process.situation.current('stone','visit'),
        visual_snapshot={'place_scope_id':'工作室','environment_experience':{'status':'consistent'}})
    text = situation_material(process,current)
    assert all(s in text for s in ('走廊在接待桌','我已经从楼梯','人物经验'))
    assert '另一人的私事' not in text
    assert len(text.split('【此前反思的经验，可修订】\n')[1]) <= 280


@pytest.mark.parametrize('has_summary', [False, True])
def test_main_receives_independent_questions_on_a_new_input_even_without_a_summary(tmp_path, has_summary):
    from jshi.situation import SUMMARY_SCOPE
    from jshi.voice.situation import Evidence, read

    class Quiet(ReplyModel):
        def generate(self, request):
            self.request = request
            return ModelResponse(model=self.name, response_plan=ResponsePlan(mode='wait'))

    model = Quiet()
    process, _ = runtime(tmp_path, model, None)
    stamp = time() - 8
    question = '我们接下来在哪个展厅会合？'
    reader = read(process,'stone','visit',{'I1':Evidence('prior',stamp,('earlier-speaker',))})
    reader.apply('quick_speech',None,question={'ref':'new','scope':'situation','action':'retain',
        'question':question,'basis':'约定了会合，但地点还没定。'})
    if has_summary:
        process.situation.apply(process.situation.propose('stone', session_id='visit',source='fast',
            source_id='summary',occurred_at=stamp+1,changes={SUMMARY_SCOPE:'同行的人正在分组参观。',
            '同行线索':'刚才还有人去取票。'},live_fields=[SUMMARY_SCOPE,'同行线索']))
    incoming = utterance('visit','先等一会儿。',known=False)
    process.experience('stone',incoming.text,envelope=incoming,defer_write=True)
    user = build_user(model.request)
    assert model.request.question_refs == ('Q1',)
    assert question in user and '待弄清' in user and 'earlier-speaker' not in user
    assert user.count(question) == 1
    if has_summary:
        assert SUMMARY_SCOPE in user and '刚才还有人去取票。' in user and '未解疑问' in user


def test_main_drops_copies_of_current_inputs_but_keeps_distinct_evidence(tmp_path):
    from jshi.core.main_input import make_input
    from jshi.subject.situation import situation_material
    process, _ = runtime(tmp_path, ReplyModel(), None)
    quote = '我们还需要等一位同伴。'
    store = process.situation
    store.apply(store.propose('stone',session_id='visit',source='fast',source_id='recv',
        occurred_at=time(),changes={'这次原话':quote,'稍早听到':quote,'现场理解':'有人还没到。'},
        field_sources={'这次原话':{'evidence':['input']},'稍早听到':{'evidence':['prior']}},
        live_fields=('这次原话','稍早听到','现场理解')))
    current = replace(process.assemble_current_state('stone',quote),source_session_id='visit',
        situation_snapshot=store.current('stone','visit'),
        input_items=(make_input('input','','来人',quote),),interaction_scene='现场理解：有人还没到。')
    rendered = situation_material(process,current)
    assert '这次原话：' not in rendered and '现场理解：' not in rendered
    assert '稍早听到：' + quote in rendered
    assert set(store.current('stone','visit')['fields']) == {'这次原话','稍早听到','现场理解'}


def test_main_can_ask_then_accept_an_answer_and_suppress_the_repeated_question(tmp_path):
    from jshi.models import ResponseItem
    question = '桌上的设备用来做什么？'
    class Asking(ReplyModel):
        def generate(self, request):
            refs = request.question_refs
            action = 'answered' if '接下来它要记录温度' in request.input_text else 'ask'
            intent = {'ref': refs[0] if refs else 'new', 'question': question, 'action':action,
                      'basis':'对方已说明用途' if action=='answered' else '用途会影响我对接下来工作的理解。'}
            raw = {'mode':'respond','reply':question,'reason':'询问用途','question_update':intent}
            from jshi.skill.cognition import _persona_to_model_response
            reply = _persona_to_model_response(raw,self.name)
            return replace(reply,response_plan=ResponsePlan(mode='respond',items=(ResponseItem('verbal',question),)))
    process, _ = runtime(tmp_path, Asking(), None)
    def turn(text):
        e = utterance('one',text)
        result = process.experience('stone',e.text,envelope=e,defer_write=True)
        return result,process.last_model_response
    first,response = turn('我们在清点仪器。')
    pid = process.situation.current('stone')['process_id']
    ledger=process.situation_questions
    assert pid and response.metadata['situation_question_id']
    assert ledger.acknowledge('stone',first.activity.id,question,medium='display',receipt_id='page-ack')
    _,response = turn('我还在清点。')
    assert not response.response_plan.verbal_text()
    turn('接下来它要记录温度。')
    assert ledger.read('stone',pid,('OBJ-USER',))['context']['Q1']['状态']=='对方已解答'


@pytest.mark.parametrize('decision,expected', [({},True),({'decision':'accept'},True),
    ({'decision':'keep'},False),({'decision':'accept','recheck_ref':'核9'},True),
    ({'decision':'accept','recheck_ref':'核9','supersedes':False},False)])
def test_main_revises_exact_program_field_on_independent_new_input(tmp_path,decision,expected):
    class Revising(ReplyModel):
        def generate(self, request):
            assert '发言对象' in build_user(request) and '知1' in request.situation_refs['scopes']
            return ModelResponse(model=self.name,response_plan=ResponsePlan(mode='wait'),scene_updates=[{
                'scope':'称呼的对象','scope_ref':'知1','understanding':'这句是对同伴说的。','basis':'N1明确纠正知1；不是在叫匠石。',
                'supersedes':True,'evidence_refs':['N1'],**decision}])
    process,_=runtime(tmp_path,Revising(),None)
    store=process.situation
    old=store.apply(store.propose('stone',session_id='live',source='program',source_id='rule-old',occurred_at=time()-3,
        changes={'发言对象':'匠石'},live_fields=['发言对象'],evidence=['old-utterance']))
    e=utterance('live','那句我是对小陈说的。')
    process.experience('stone',e.text,envelope=e,defer_write=True)
    result = process.last_model_response.metadata['situation_update_result']
    if not expected:
        assert result == {'status':'rejected','applied_fields':[]}
        assert store.current('stone','live')['fields']['发言对象']['value'] == '匠石'
        return
    assert result['applied_fields'] and result['status'] == 'applied'
    assert '对同伴说' in store.current('stone','live')['fields']['发言对象']['value']
    stored = store.current('stone','live')['fields']['发言对象']['value']
    assert '知1' not in stored and 'N1' not in stored and '不是在叫匠石' in stored
    assert store.invalidated_fields('stone',[old['revision']])[old['revision']] == {'发言对象'}
    assert 'old-utterance' in store.history('stone')[1]['evidence']


@pytest.mark.parametrize('attempt',[0,1,2,3])
def test_recorded_bookstore_correction_replies_and_revises_only_the_location(tmp_path,attempt):
    from jshi.skill.cognition import _to_model_response
    recording = Path(__file__).resolve().parents[1] / 'doc/提示词/实际例子/P20-10.0-新证据纠正程序地点断言.json'
    example = json.loads(recording.read_text())
    raw = json.loads(([trial['原始返回'] for trial in example['改动过程中先前版本的三次实际返回']] +
                      [example['模型'][0]['returned_content']])[attempt])
    class Replay(ReplyModel):
        def generate(self, request):
            return _to_model_response(raw,self.name)
    process,_ = runtime(tmp_path,Replay(),None)
    store = process.situation
    before = store.apply(store.propose('stone',session_id='visit',source='program',source_id='previous',
        occurred_at=time()-4,changes={'当前地点':'程序依据布局将当前地点判定为书店（确定）。'},evidence=['original-layout']))
    envelope = utterance('visit',example['原话'])
    process.experience('stone',envelope.text,envelope=envelope,defer_write=True)
    result = process.last_model_response
    assert bool(result.response_plan.verbal_text()) == (attempt > 0)
    assert result.metadata['situation_update_result'] == {'status':'applied','applied_fields':['当前地点']}
    value = store.current('stone','visit')['fields']['当前地点']['value']
    assert '不是书店' in value and '工作室' in value and '知1' not in value and 'N1' not in value
    assert store.invalidated_fields('stone',[before['revision']])[before['revision']] == {'当前地点'}


def test_main_silently_keeps_two_questions_in_an_initial_field(tmp_path):
    class Listening(ReplyModel):
        def generate(self, request):
            self.request = request
            return ModelResponse(model=self.name, response_plan=ResponsePlan(mode='wait'), question_update={
                'ref':'new','action':'retain','scope':'situation','question':'这是我来过的街吗？','basis':'认得桥，还没看见路牌。',
                'additional':[{'ref':'new','action':'retain','scope':'situation','question':'五点在哪里集合？',
                               'basis':'即将分别走，集合地点还没听清。','priority':'urgent'}]})
    model = Listening()
    process, _ = runtime(tmp_path,model,None)
    e = utterance('walk','先到前面看看。')
    process.experience('stone',e.text,envelope=e,defer_write=True)
    snap = process.situation.current('stone','walk')
    frozen = process.situation_questions.read('stone',snap['process_id'])
    assert {v['疑问'] for v in frozen['context'].values()} == {'这是我来过的街吗？','五点在哪里集合？'}
    assert frozen['context']['Q1']['紧迫程度'] == '眼下优先'
    assert all(v['状态']=='待弄清' for v in frozen['context'].values())
    skill = CognitionSkill(model)
    assert '部分解决' in skill.system_extra(model.request)
    assert '反馈' in skill.output_schema(model.request)['properties']
