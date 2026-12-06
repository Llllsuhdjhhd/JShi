from concurrent.futures import ThreadPoolExecutor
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
