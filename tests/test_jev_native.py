import pytest
from jshi.decision.jev_native import entry_questions, decode_entry, PREPARE
from jshi.decision.base import DecisionResult
from jshi.decision.service import defaults
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_jev_decision_mode import native_answer


def run_native(prepare_failure=False, rows=1):
    fallback = entry(items=[dict(entry()['items'][0], i=i) for i in range(1, rows + 1)],
                     process_refs=[f'I{i}' for i in range(1, rows + 1)], front=preparation())
    model=Model([fallback] if rows > 3 else [])
    questions=[]
    def bridge(state, **kw):
        assert state['material'].count('【当前部署的身份与能力】') == 1
        assert '请求未附画面像素' in state['material']
        q=kw['questions'];questions.append(q)
        result=native_answer(q)
        if prepare_failure and q is PREPARE: result=DecisionResult('timeout')
        return result, defaults()
    bridge.protocol='native-v3';bridge.report=lambda *args: None
    result=VoiceJEV(model,mode='decision',fallback_models=[]).decide_batch('s',
        [{'n':i,'who':'P1','text':'匠石，解释一下','candidates':[{'who':'P1'}]} for i in range(1,rows+1)],[],
        {'_decision_entry':bridge})
    return result,model,questions


def test_native_prepare_reads_outstanding_questions_without_copying_the_full_field():
    material = {'已有认识':{'本次现场线索':{'现场综述':'在站台等车。'}},
                '本轮可引用材料':['I1'], '相关疑问':{'Q1':{'疑问':'站台还会变更吗？','状态':'待弄清'}}}
    sent = []
    def bridge(state, **kw):
        sent.append(state['material'])
        return native_answer(kw['questions']), defaults()
    bridge.protocol = 'native-v3'
    bridge.report = lambda *args:None
    result = VoiceJEV(Model([]),mode='decision',fallback_models=[]).decide_batch('stone',
        [{'n':1,'who':'P1','text':'现在出发吧','candidates':[{'who':'P1'}]}],[],
        {'_decision_entry':bridge,'_situation_material':material})
    assert result.judged and len(sent) == 2
    first, prepare = sent
    assert '在站台等车。' in first and '在站台等车。' not in prepare
    assert '站台还会变更吗？' in first and '站台还会变更吗？' in prepare


def test_native_replaces_both_generated_judgments():
    result,model,questions=run_native()
    assert not result.model_error and result.route=='main'
    assert result.items[0].speaker_pick=='unknown'
    assert len(questions)==2 and not model.requests


def test_native_choice_has_no_model_reason_to_revise_voice_confirmation():
    def bridge(state, *, questions, **kwargs):
        result = native_answer(questions)
        if 'p1' in questions:
            result.answers['p1']['choice'] = 'P2'
            result.answers['c1']['choice'] = 'confirmed'
        return result, defaults()
    bridge.protocol = 'native-v3'
    bridge.report = lambda *args: None
    model = Model([])
    batch = [{'n': 1, 'who': 'P1', 'text': '答好了', 'source': 'voice',
              'joint_evidence': {'confirmation': {'p': 'P1', 'rule': '声纹超过门槛'}},
              'candidates': [{'who': 'P1', 'source': 'voiceprint', 'score': .32},
                             {'who': 'P2', 'source': 'visual_presence', 'applicability': '本句同期采样中的在场者'}]}]
    result = VoiceJEV(model, mode='decision', fallback_models=[]).decide_batch(
        's', batch, [], {'state': 'completed', '_decision_entry': bridge})
    item = result.items[0]
    assert not result.model_error and not model.requests
    assert item.speaker_pick == 'P1' and item.evidence_relation != 'score_override'
    assert '程序按同人三档分数条件确认' in item.speaker_reason


def test_prepare_failure_keeps_native_identity_and_goes_directly_to_main():
    result,model,questions=run_native(True)
    assert not result.model_error and not model.requests
    assert result.items[0].speaker_pick == 'unknown' and result.process_refs == ('I1',)
    assert result.main_prompt_hint['level'] == 1 and result.route == 'main'
    assert not result.direct_reply and not result.waiting_reply
    assert questions[-1] is PREPARE


def test_three_rows_fit_without_identity_generation():
    result,model,questions=run_native(rows=3)
    assert not result.model_error and len(result.items)==3
    assert len(questions[0])==14
    assert not model.requests


def test_four_rows_fall_back_before_native_request():
    result,model,questions=run_native(rows=4)
    assert not questions
    assert [r.purpose for r in model.requests] == ['voice_jev_entry']
    assert not result.model_error and result.route == 'main'
    assert result.process_refs == ('I1', 'I2', 'I3', 'I4') and result.main_prompt_hint['level'] == 2


def test_background_does_not_require_complete_expression():
    from tests.test_decision_runtime import answers
    from jshi.voice.jev_serial import entry_schema
    lines=[{'i':1,'p':'unknown','evidence_ref':'I1'}]
    schema=entry_schema(lines,{'I1'});q=entry_questions(lines,schema)
    result=DecisionResult('success',answers(q,dict(p1='unknown',c1='unknown',a1='other',e1='incomplete',effect='keep',work='none')))
    decoded=decode_entry(result,lines,q,.9)
    assert decoded['route']=='background' and not decoded['pending_refs']


def test_native_withdrawal_stops_without_continuing_interaction_or_fallback():
    from tests.test_decision_runtime import answers
    model = Model([])
    controls = []
    def bridge(state, **kw):
        return DecisionResult('success', answers(kw['questions'], dict(
            p1='unknown', c1='unknown', a1='other', e1='complete',
            effect='stop', work='none'))), defaults()
    bridge.protocol = 'native-v3'
    bridge.report = lambda *a: None
    result = VoiceJEV(model, mode='decision', fallback_models=[]).decide_batch(
        's', [{'n': 1, 'text': '这是我们两个人的讨论。'}], [],
        {'state': 'playing', '_decision_entry': bridge},
        on_entry=lambda decision: controls.append(decision.control))
    assert result.control == 'stop' and result.interaction == 'none'
    assert not result.model_error and controls == ['stop'] and not model.requests


def test_native_short_reply_only_generates_text_after_permissions():
    from tests.test_decision_runtime import answers
    model=Model([{'reply':'你好。'}])
    def bridge(state, **kw):
        q=kw['questions']
        if q is PREPARE:
            values=dict(level='L3',memory='no',image='no',route='self_reply',ack='no')
        else:
            values=dict(p1='P1',c1='confirmed',a1='direct',e1='complete',effect='redirect',work='none')
        return DecisionResult('success',answers(q,values)),defaults()
    bridge.protocol='native-v3';bridge.report=lambda *a:None
    value=VoiceJEV(model,mode='decision',fallback_models=[]).decide_batch('s',
        [{'n':1,'who':'P1','text':'你好','source':'web_text','speaker':{'method':'user_selected'}}],[],
        {'_decision_entry':bridge,'short_chat':{'allowed':True,'person_code':'P1'}})
    assert not value.model_error and value.route=='self_reply' and value.direct_reply=='你好。'
    assert [r.purpose for r in model.requests]==['voice_jev_reply']


@pytest.mark.parametrize('choice, covered', [('covered', True), ('separate', False)])
def test_native_decision_binds_coverage_to_the_offered_visual_cue(choice, covered):
    from jshi.voice.jev_serial import entry_schema
    from tests.test_decision_runtime import answers
    lines = [{'i':1, 'p':'unknown', 'evidence_ref':'I1'}]
    questions = entry_questions(lines, entry_schema(lines, {'I1', 'V0'}))
    result = DecisionResult('success', answers(questions, dict(p1='unknown', c1='unknown', a1='direct',
        e1='complete', effect='keep', work='none', visual_contact=choice)))
    decoded = decode_entry(result, lines, questions, .6)
    assert ('V0' in decoded['decision_refs']) == covered
