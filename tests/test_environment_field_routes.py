from concurrent.futures import ThreadPoolExecutor
import asyncio
from threading import Event
from time import time

from jshi.situation import SituationStore
from jshi.situation.field import EVENTS, PEOPLE, PLACE, QUESTIONS, SECTIONS, record_observation
from jshi.situation.questions import QuestionLedger
from jshi.voice.situation import Evidence, apply_entry, read
from jshi.models.prompt import build_user
from jshi.models import ModelResponse
from jshi.skill.cognition import CognitionSkill
from tests.test_jev_split_modes import entry, run
from tests.test_main_situation import utterance
from tests.test_write_zone_split import ReplyModel, runtime


def test_visual_material_fast_conflict_and_slow_answer(tmp_path):
    class Thinking(ReplyModel):
        feedback = []

        def generate(self, request):
            self.request = request
            return ModelResponse(model=self.name, field_feedback=self.feedback)

    model = Thinking()
    process, _ = runtime(tmp_path, model, None)
    store, ledger = process.situation, process.situation_questions
    stamp = time() - 10
    def observe(source, frame, contents):
        record_observation(store,ledger,'stone','visit',source,frame,stamp,contents)
    observe('快看','private-frame',{PEOPLE:'门边的人，面部候选为甲。'})
    observe('慢看','other-frame',{PLACE:'门旁有矮柜。',EVENTS:'刚才有人从桌边走向门口。'})
    reading = read(process,'stone','visit',{'I1':Evidence('private-speech',stamp+2)})
    material = reading.material(four_sections=True)
    assert tuple(material['环境场四部分']) == SECTIONS
    assert 'private-frame' not in str(material)
    feedback = [{'类型':'矛盾','对象':'门边的人','原说法':'人脸候选为甲','新线索':'本人自称乙'}]
    decision, _ = run('split',first=entry('background','keep',interaction='none',反馈=feedback),
                      delivery={'state':'completed','_situation_material':material})
    assert decision.field_feedback == tuple(feedback)
    apply_entry(reading,decision,'event')
    apply_entry(reading,decision,'event')
    question = ledger.read('stone',store.current('stone')['process_id'])
    assert list(question['refs'])==['Q1']
    model.feedback = [{'类型':'回答','问题':'Q1','进度':'部分解决','内容':'门边的人希望称为乙。',
                       '仍待解':'仍需确定身份。','记入':PEOPLE}]
    envelope = utterance('visit','叫我乙就好。')
    process.experience('stone',envelope.text,envelope=envelope,defer_write=True)
    assert '门旁有矮柜' in build_user(model.request)
    schema = CognitionSkill(model).output_schema(model.request)
    assert '反馈' in schema['properties'] and 'scene_updates' not in schema['properties']
    snap = store.display('stone','visit',questions=ledger)
    assert snap['questions'][0]['state']=='部分解决'
    assert '希望称为乙' in str(snap['sections'][PEOPLE])
    r = read(process,'stone','visit',{'I1':Evidence('new',time())})
    r.register_feedback([{'类型':'回答','问题':'Q1','进度':'已解决','内容':'确认门边人为乙。','记入':PEOPLE}],
                        '快思考','done')
    assert not store.display('stone','visit',questions=ledger)['questions']
    assert '确认门边人为乙' in str(SituationStore(store.path).display('stone','visit')['sections'][PEOPLE])


def test_observation_replay_concurrency_and_snapshot(tmp_path):
    path = tmp_path/'subject.sqlite'
    store, questions = SituationStore(path), QuestionLedger(path)
    stamp = time()
    def record(i):
        record_observation(store,questions,'one','s','慢看','frame',stamp,
                           {PLACE:'暂时只看见窗户', QUESTIONS:'这是刚才那个房间吗？'})
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(record,range(2)))
    assert len(store.current('one','s')['environment_material'])==1
    assert len(store.display('one','s',questions=questions)['questions'])==1
    assert not any(store.display('two','s',questions=questions)['sections'].values())


def test_sidebar_and_both_thinkers_read_current_account_over_old_exposures(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.situation.organizer import FieldOrganizer
    from jshi.voice.config import VoiceConfig
    from jshi.vision import VisionConfig, VisionService, VisionStore

    sent = []
    class Thinking(ReplyModel):
        def generate(self, request):
            sent.append(build_user(request))
            return super().generate(request)

    process, _ = runtime(tmp_path,Thinking(),None)
    store, ledger = process.situation, process.situation_questions
    config = VisionConfig(cloud_enabled=False)
    vision = VisionService(VisionStore(tmp_path/'vision',config),config)
    process.vision = vision
    stamp = time()
    exposures = ['白墙、门、书架、地图、黄色贴画','白色墙面、地图、门框、白色书架。',
                 '室内环境，墙面有地图与装饰画，右侧有门框，左侧有柜子与镜子。','白墙、地图、门框、白色置物架']
    for i, text in enumerate(exposures):
        record_observation(store,ledger,'stone','old-camera','慢看',f'old-{i}',stamp-86400+i,{PLACE:text})
    waiting, release = Event(), Event()
    errors = []
    account = '地图挂在白墙上，书架在门框旁。'
    def organize(task, *, material, response_schema):
        source = material['新材料']['E1']['来源']
        if source == '慢看':
            from jshi.models.schema_check import validate
            import pytest
            checks = response_schema['schema']['properties']['检查']['properties']
            with pytest.raises(ValueError):
                validate({'状态':'已确认','依据性质':'直接依据','依据':['E1'],'缺口':''},checks['地点'])
        if source == '人物':
            waiting.set()
            assert release.wait(5)
        refs = ['E1']
        return {'检查':{'地点':{'状态':'待确认','依据性质':'证据不足','依据':refs,'缺口':'这是哪个房间？'},
                      '交谈对象':{'状态':'待确认','依据性质':'证据不足','依据':refs,'缺口':'在和谁说话？'}},
                '现场人物':[], '栏目':[], '疑问':[],
                '概况':[{'栏目':PLACE,'内容':account,'依据':refs}]}
    organizer = FieldOrganizer(store,ledger,organize,on_error=lambda _,e:errors.append(e))
    vision.field_organizer = organizer

    def thinking_views():
        fast = read(process,'stone','web-text',{'I1':Evidence('audio',stamp)})
        view = fast.material(four_sections=True)['环境场四部分']
        envelope = utterance('web-text','这里有什么？')
        process.experience('stone',envelope.text,envelope=envelope,defer_write=True)
        return str(view), sent[-1]

    async def check():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig('')))) as client:
            async def sidebar():
                response = await client.get('/api/situation')
                assert response.status == 200
                return await response.json()
            previous = await sidebar()
            assert previous['sections'][PLACE] == {'地点检查':'待确认'}
            assert previous['sections'][PEOPLE] == {'交谈对象检查':'待确认'}
            assert set(exposures) <= {r['value'] for r in previous['detail_fields']}
            for text in thinking_views():
                assert not any(old in text for old in exposures)
            organizer.submit('stone','web-text','慢看','new-room',stamp-1,{PLACE:'墙上有地图，门边有书架。'})
            organizer.executor.submit(lambda:None).result(timeout=2)
            organizer.submit('stone','web-text','人物','new-conflict',stamp,{PEOPLE:'T1 身份冲突，暂缓称名。',
                             'conflicts':['T1'],'evidence':['new-conflict']})
            assert waiting.wait(2)
            organizer.submit('stone','web-text','快看','mixed',stamp,{PLACE:'刚显出挂钟。',
                             PEOPLE:'同帧重复的人物描述。','evidence':['new-conflict']})
            current = await sidebar()
            assert current['field_version'] == 1
            assert current['sections'][PLACE]['当前认识'] == account
            assert set(current['sections'][QUESTIONS]) == {'这是哪个房间？','在和谁说话？'}
            for text in (str(current['sections']),*thinking_views()):
                assert account in text and 'T1 身份冲突' in text and '这是哪个房间' in text
                assert '刚显出挂钟' in text and '同帧重复的人物描述' not in text
                assert not any(old in text for old in exposures)
            release.set()
            organizer.executor.submit(lambda:None).result(timeout=2)
            after_restart = SituationStore(store.path).display('stone','web-text',questions=ledger)
            assert 'T1 身份冲突' in after_restart['sections'][PEOPLE]['身份待复核']
            assert not errors
    try:
        asyncio.run(check())
    finally:
        release.set()
        vision.close()


def test_versioned_feedback_keeps_question_identity_and_rejects_obsolete_conclusions(tmp_path):
    from jshi.situation.organizer import FieldOrganizer
    from jshi.situation.field import sections, visible_facts

    store = SituationStore(tmp_path/'state.sqlite')
    ledger = QuestionLedger(store.path)
    calls, errors = [], []
    question = '门边和我交谈的人是谁？'
    def model(task, *, material, response_schema):
        item = material['新材料']['E1']
        feedback = item.get('反馈',{})
        calls.append(feedback)
        kind = feedback.get('类型')
        basis = {'依据':['E1'],'依据性质':'直接依据'}
        person = {'对象':'T1','在场':'现在在场','最后所见':'门边','身份':'候选','候选':'阿青',
                  '过去关系':'','交往':'正在交谈','观察':'门边的人在答话','推测':'可能朝走廊去，身体转向门口',**{'依据':['E1']}}
        proposals = []
        if kind=='部分解决':
            proposals.append({'对象':'交谈对象','问题':question,'已有依据':'能听到回应',
                '缺口':'还缺本人报姓名','优先级':'ordinary','处理':'部分解答','问题代号':feedback['问题'],'依据':['E1']})
        place = '待确认' if kind=='矛盾' else '已确认'
        return {'检查':{'地点':{**basis,'状态':place,'缺口':'跨门后在哪个房间？' if kind=='矛盾' else '',
                          '依据性质':'反证' if kind=='矛盾' else '直接依据'},
                      '交谈对象':{**basis,'状态':'已确认' if kind=='已解决' else '待确认',
                               '缺口':'' if kind=='已解决' else question}},
                '现场人物':[person], '概况':[] if kind else [{'栏目':PLACE,'内容':'位于客厅门边。','依据':['E1']}],
                '栏目':[],'疑问':proposals}
    worker = FieldOrganizer(store,ledger,model,on_error=lambda _,exc:errors.append(exc))
    at = time()-5
    def wait():
        worker.executor.submit(lambda:None).result(timeout=3)
        assert not errors
    def freeze():
        snap = store.current('stone','visit')
        frozen = ledger.read('stone',snap['process_id'])
        view = sections(snap,frozen['context'],limit=3000)
        snap['environment_fact_refs'] = visible_facts(view)
        return snap,frozen
    def send(reading, row, n):
        snap,frozen = reading
        worker.feedback('stone','visit','快思考' if n%2 else '慢思考',str(n),snap,frozen,
                        {'I1':Evidence('evidence-'+str(n),at+n/10)},[dict(row,场版本=snap['environment_assessment']['version'])])
        wait()
    try:
        worker.submit('stone','visit','慢看','first',at,{PLACE:'房间已与客厅档案对上。', 'room_anchor':True,
                                                     PEOPLE:'门边的人在答话，候选阿青。'})
        wait()
        first = freeze()
        code, stable_id = next(iter(first[1]['refs'].items()))
        from unittest.mock import patch
        with patch('jshi.situation.questions.time',return_value=at+86400):
            assert freeze()[1]['refs'][code] == stable_id
        answer = {'类型':'回答','问题':code,'进度':'部分解决','内容':'门边的人正在回应','记入':PEOPLE,
                  '仍待解':'本人姓名','新证据':['I1']}
        send(first,{'类型':'暂无线索','问题':code,'新证据':[]},1)
        assert len(calls)==1
        send(first,answer,2)
        second = freeze()
        assert second[1]['refs'][code]==stable_id and second[1]['context'][code]['状态']=='部分解决'
        send(first,{'类型':'回答','问题':code,'进度':'已解决','内容':'过时结论','记入':PEOPLE,'新证据':['I1']},3)
        assert len(calls)==2 and freeze()[1]['context'][code]['状态']=='部分解决'
        send(second,{'类型':'矛盾','事实':second[0]['environment_fact_refs'][0],'对象':'所在房间',
                     '原说法':'客厅','新线索':'已跨门','新证据':['I1']},4)
        third = freeze()
        code = next(q for q,x in third[1]['refs'].items() if x==stable_id)
        assert third[0]['environment_assessment']['检查']['地点']['状态']=='待确认'
        send(third,{'类型':'回答','问题':code,'进度':'已解决','内容':'本人确认是阿青','记入':PEOPLE,'新证据':['I1']},5)
        final = freeze()
        assert final[0]['environment_assessment']['检查']['交谈对象']['状态']=='已确认'
        assert final[1]['context'][next(q for q,x in final[1]['refs'].items() if x==stable_id)]['状态']=='观察已解开'
        assert calls[2]['所读版本的事实'] == second[0]['environment_fact_refs'][0]
        assert calls[3]['所读场版本'] == third[0]['environment_assessment']['version']
        person = final[0]['environment_assessment']['现场人物'][0]
        assert person['最后所见']=='门边' and person['候选']=='阿青' and '可能' in person['推测']
    finally:
        worker.close()


def test_visual_models_own_deltas_and_share_scoped_refresh_targets(tmp_path):
    from jshi.situation.organizer import FieldOrganizer
    from jshi.vision.look_result import look_decision

    path = tmp_path / 'field.sqlite'
    store, ledger = SituationStore(path), QuestionLedger(path)
    errors = []

    def organize(_task, *, material, response_schema):
        # The organizer may propose another wording for a camera observation.
        # The originating visual model already decided which facts to add.
        return {'检查':{'地点':{'状态':'待确认','依据性质':'证据不足','依据':['E1'],'缺口':'在哪个房间？'},
                      '交谈对象':{'状态':'不适用','依据性质':'直接依据','依据':['E1'],'缺口':''}},
                '现场人物':[], '栏目':[{'归入':'新增','栏目':PLACE,'内容':'额外的改写','依据':['E1']}],
                '疑问':[], '概况':[]}

    worker = FieldOrganizer(store,ledger,organize,on_error=lambda _,exc:errors.append(exc),
                            session_for_time=lambda at:'visit')
    stamp = time()-10

    def camera(source, event, offset, *, delta='', ref=0, visible='未见', pos='', words='同一面墙'):
        at = stamp + offset
        refs = worker.summary('stone',at,'cam',8)
        output = {'栏目':'环境','画面人物':visible,'所见位置':pos,'参照':ref,'新发现':delta}
        worker.submit('stone','visit',source,event,at,{PLACE:words,'capture_id':'cam',**look_decision(output,refs)})
        worker.executor.submit(lambda:None).result(timeout=5)
        assert not errors
        return store.current('stone','visit')

    try:
        camera('慢看','map',0,delta='墙上挂有地图')
        snap = camera('快看','piano',1,delta='靠门有钢琴',ref=1,visible='可见',pos='画面右侧')
        facts = {r['text']:r for r in snap['environment_material']}
        assert set(facts) == {'墙上挂有地图','靠门有钢琴'}
        assert facts['墙上挂有地图']['at'] == stamp+1
        assert snap['environment_assessment']['现场人物'][0]['在场'] == '现在在场'
        snap = camera('慢看','rephrased',3,ref=1,words='白色墙面上悬着地图')
        facts = {r['text']:r for r in snap['environment_material']}
        assert {k:r['at'] for k,r in facts.items()} == {'墙上挂有地图':stamp+3,'靠门有钢琴':stamp+1}
        person, = snap['environment_assessment']['现场人物']
        assert (person['在场'],person['last_seen_at'],person['最后所见']) == ('暂未看见',stamp+1,'画面右侧')
        snap = camera('快看','late',0.5,visible='可见',pos='画面左侧')
        assert snap['environment_assessment']['现场人物'] == [person]
        assert worker.summary('stone',stamp+150,'cam',8)['已知发现'][1]=='墙上挂有地图'
        assert not worker.summary('stone',stamp+4,'cam',9).targets
        assert not worker.summary('stone',stamp+4,'reconnected',8).targets
        assert not worker.summary('stone',stamp-2,'cam',8).targets
    finally:
        worker.close()


def test_new_arrival_reaches_organizer_ahead_of_routine_work_without_a_new_fact(tmp_path):
    from jshi.situation.organizer import FieldOrganizer
    from jshi.vision.look_result import look_decision

    db = tmp_path / 'field.sqlite'
    store = SituationStore(db)
    calls, errors = [], []
    account = '起先只有一人在桌边，后来另一人走到桌旁，两人现在面对面。'
    reason = '第二人走进了房间。'

    def organize(task, *, material, response_schema):
        row = material['新材料']['E1']
        calls.append(row)
        return {'检查':{'地点':{'状态':'待确认','依据性质':'证据不足','依据':['E1'],'缺口':'这里是哪里？'},
                      '交谈对象':{'状态':'不适用','依据性质':'直接依据','依据':['E1'],'缺口':''}},
                '现场人物':[], '栏目':[], '疑问':[],
                '概况':[{'栏目':EVENTS,'内容':account,'依据':['E1']}] if row.get('立即整理原因') else []}

    worker = FieldOrganizer(store, QuestionLedger(db), organize, on_error=lambda subject,exc: errors.append(exc))
    gate = Event()
    worker.executor.submit(gate.wait,5)
    at = time()
    try:
        worker.submit('other','visit','固定场景','ordinary',at,{PLACE:'窗边有一把椅子。'})
        decision = look_decision({'栏目':'人物','新发现':'','参照':0,'画面人物':'可见','所见位置':'桌旁',
                                  '立即整理原因':reason},None)
        decision['look']['since'] = at-2
        worker.submit('stone','visit','快看','arrival',at,{PEOPLE:account, **decision})
        gate.set()
        worker.executor.submit(lambda:None).result(timeout=5)
        assert not errors
        assert [row['来源'] for row in calls] == ['快看','固定场景']
        assert calls[0]['立即整理原因'] == reason and calls[0]['观察时长秒'] == 2
        snap = store.current('stone','visit')
        assert snap['environment_assessment']['概况'][EVENTS]['text'] == account
        assert not snap.get('environment_material')
    finally:
        gate.set()
        worker.close()
