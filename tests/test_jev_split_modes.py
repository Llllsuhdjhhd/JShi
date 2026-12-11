"""New protocol behavior, including calls, controls, scope and durable coverage."""
from copy import deepcopy
import json
from time import time

import pytest

from jshi.models import ModelResponse
from jshi.voice.jev import VoiceJEV
from jshi.voice.jev_material import support_evidence
from jshi.voice.jev_scene import JEVSceneStore, recent_material
from tests.test_voice import process, FakeCloud, Model as MainModel


def entry(route='prepare', control='redirect', **changes):
    data = {'participation': {'basis':'测试提供的既有交往依据', 'verdict':'withdraw' if control=='stop' else 'continue'}, 'items': [{'i': 1, 'person': 'P1', 'certainty': 'confirmed', 'why': '前句确认，发言连续'}],
            'interaction': 'direct', 'utterance_complete': 'complete', 'control': control, 'route': route,
            'process_refs': ['I1'] if route == 'prepare' else [],
            'pending_refs': ['I1'] if route == 'wait' else [],
            'decision_reason': '当前明确向匠石交往', 'decision_refs': ['I1']}
    data.update(changes)
    return data


def preparation(**changes):
    data = {'route': 'main', 'level': 2, 'recall_memory': False, 'recall_query': '',
            'main_image': 'omit', 'reply': '', 'waiting_reply': '', 'reason': '需要展开理解'}
    data.update(changes)
    return data


def main_preparation(**changes):
    return {k: v for k, v in preparation(**changes).items() if k not in {'route', 'reply'}}


class Model:
    def __init__(self, answers):
        self.answers, self.requests = list(answers), []

    def generate(self, request):
        self.requests.append(request)
        if request.purpose == 'voice_jev_scene':
            return ModelResponse(text=json.dumps({'scene':'【话题：交往】本批已处理。'}), model='fixture')
        result = self.answers.pop(0)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            result = result(request)
        return ModelResponse(text=json.dumps(result, ensure_ascii=False), model='fixture')


def run(mode, first=None, second=None, **kwargs):
    first = first or entry()
    second = second or preparation()
    field = 'preparation' if mode == 'combined' else 'front'
    first = dict(first)
    first.setdefault(field, second if first['route'] == 'prepare' else None)
    answers = [first]
    if mode == 'split':
        answers.append({k: v for k, v in second.items() if k not in {'reply', 'route'}})
    model = Model(answers)
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    batch = [{'n': 1, 'who': 'P1', 'text': '请解释一下', 'at': time()*1000,
              'voice_evidence': {'pick': 'P1', 'strength': 'weak'},
              'candidates': [{'who': 'P1', 'score': 1., 'source': 'personal_classifier', 'verified': False}]}]
    delivery = kwargs.pop('delivery', {'state': 'completed', 'now': time()*1000,
                                     'jev_scene': '【话题：家庭讨论】P1在连续讲述。'})
    result = gate.decide_batch('stone', batch, [], delivery, **kwargs)
    return result, model


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_same_decision_and_only_needed_calls(mode):
    result, model = run(mode)
    assert result.judged and result.route == 'main' and not result.model_error
    assert result.main_prompt_hint['level'] == 2
    assert len(model.requests) == 1
    assert '交往片场' in model.requests[0].input_text
    assert 'classification_score' not in model.requests[0].input_text
    assert '未分档' in model.requests[0].input_text


def test_invalid_optional_reply_preserves_the_accepted_turn():
    model = Model([entry(front={'route': 'self_reply', 'reply': '不能发出的答复'}), main_preparation()])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '请解释一下'}], [], {'state': 'completed'})
    assert not result.model_error and result.route == 'main' and result.process_refs == ('I1',)
    assert not result.direct_reply and not result.waiting_reply and len(model.requests) == 2


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_open_name_uses_existing_chat_entry_and_current_observation(mode):
    from types import SimpleNamespace
    dispatch = []
    bridge = SimpleNamespace(protocol='native-v3', report=lambda *args: dispatch.append(args))
    field = 'preparation' if mode == 'combined' else 'front'
    first = entry(items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '无独立实名',
                          'face_name_answer': {'decision':'bind','referent':'答话者本人','stance':'承认','quote':'我是 Lux','name':'Lux','name_source':'answer','reason':'当面回答','basis':2}}], **{field: preparation()})
    model = Model([first])
    batch = [{'n': 1, 'who': 'P1', 'text': '我是 Lux', 'face_name_exchange': {
        'face_ref': 'F1', 'played': '我该怎么称呼你？', 'observations': ['镜头前有一人。', '他指自己开口作答。']}}]
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', batch, [], {'state': 'completed', '_decision_entry': bridge})
    assert result.judged and result.items[0].face_name_answer == {'decision':'bind','referent':'答话者本人','stance':'承认','quote':'我是 Lux','name':'Lux','name_source':'answer','reason':'当面回答','basis':'他指自己开口作答。'}
    assert len(model.requests) == 1
    assert dispatch == ([('split', 'spoken_name_requires_quotation')] if mode == 'decision' else [])


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
@pytest.mark.parametrize('candidate_source', ['visual_presence', 'recent_speaker'])
def test_only_a_current_visual_alternative_changes_the_chat_identity_instruction(mode, candidate_source):
    visible = candidate_source == 'visual_presence'
    field = 'preparation' if mode == 'combined' else 'front'
    first = entry(items=[{'i':1, 'person':'P2', 'certainty':'confirmed', 'why':'采样中这位接过刚才的问题'}],
                  **{field:preparation()})
    model = Model([first])
    batch = [{'n':1, 'who':'P1', 'text':'大家好', 'joint_evidence':{'confirmation':{'p':'P1','rule':'已达标'}},
              'candidates':[{'who':'P1','source':'voiceprint','score':.33},
                            {'who':'P2','source':candidate_source,'applicability':'本句采样'}]}]
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch('s', batch, [], {'state':'completed'})
    system = model.requests[0].system_extra
    assert ('若本句的交往证据指向另一位同期可见候选' in system) == visible
    assert ('没有可核对的发言依据时最多暂定' in system) == visible
    assert '快答未获许可，只影响由谁回答' in system
    assert result.items[0].speaker_pick == ('P2' if visible else 'P1')
    assert result.items[0].speaker_level == ('可能' if visible else '确定')


def test_history_retains_fallible_addressee_judgment_separately_from_identity():
    from jshi.voice.scene_material import dialogue_row
    row = dialogue_row({'p': 'P1', 'text': '几点走', 'entry_interaction': 'none',
                        'judgment': {'person': 'P1', 'certainty': '确定'}})
    assert row['entry_interaction'] == 'none'
    assert row['identity']['certainty'] == '确定'


def test_revision_alternative_reaches_entry_and_main_without_becoming_new_speech():
    from jshi.voice.jev_material import support_for_main
    model = Model([entry(front=preparation())])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': 'You should get enough sleep.',
                   'asr_previous': ['你看是不是会背了？']}], [], {'state': 'completed'})
    assert not result.model_error
    assert '你看是不是会背了？' in model.requests[0].input_text
    assert any('后到不保证更准确' in note for row in result.entry_support for note in row['notes'])


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('first', [entry('background', 'keep', interaction='none'),
                                 entry('wait', 'keep', utterance_complete='incomplete'),
                                 entry('background', 'stop')])
def test_background_wait_and_stop_skip_preparation(mode, first):
    result, model = run(mode, first)
    assert result.route == first['route'] and not result.direct_reply
    assert len(model.requests) == 1
    assert result.action == ('stop' if first['control'] == 'stop' else 'ignore')


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('control,interaction', [('stop', 'none'), ('stop', 'direct'), ('keep', 'none')])
def test_contextual_participation_result_is_not_rewritten_by_sentence_suffix(mode, control, interaction):
    # A model fixture tests the control contract, not real semantic accuracy.
    # In context the final "continue" addresses another participant.
    first = entry('background', control, interaction=interaction,
                  decision_reason='外部问答表明本轮参与对象改变', front=None)
    if mode == 'combined':
        first.pop('front')
        first['preparation'] = None
    model = Model([first])
    controls = []
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '这边是我们两个在讨论，你继续啊。'}], [],
        {'state': 'playing', 'jev_scene': 'P1与另一参与者交流；匠石正在插话。'},
        on_entry=lambda value: controls.append(value.control))
    assert result.judged and not result.model_error
    assert controls == [control] and result.control == control
    assert not result.direct_reply and not result.waiting_reply
    assert len(model.requests) == 1


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_normal_correction_continues_when_model_preserves_participation(mode):
    result, model = run(mode, entry(control='redirect', decision_reason='交往继续，修正回答内容'))
    assert not result.model_error and result.control == 'redirect' and result.route == 'main'


def test_control_survives_missing_handoff_details():
    controls = []
    def answer(request):
        assert controls == ['redirect']
        return main_preparation(level=2)
    model = Model([entry(), answer])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '换个话题'}], [], {},
                              on_entry=lambda e: controls.append(e.control))
    assert controls == ['redirect'] and len(model.requests) == 2
    assert result.judged and result.items[0].speaker_pick == 'P1'
    assert result.route == 'main' and not result.model_error
    assert not result.direct_reply and not result.waiting_reply


@pytest.mark.parametrize('recall,query,expected', [(True, '上周的出行约定', '上周的出行约定'), (False, '不该带上', None)])
def test_recall_query_reaches_main_hint_only_when_recall_is_requested(recall, query, expected):
    result, _ = run('split', entry(), preparation(recall_memory=recall, recall_query=query))
    assert result.main_prompt_hint.get('recall_query') == expected


def test_stop_and_independent_operation_is_silent_l1():
    result, _ = run('split', entry(control='stop'), preparation(level=3))
    assert result.action == 'respond' and result.silent_operation
    assert result.main_prompt_hint['level'] == 1 and result.route == 'main'
    assert not result.direct_reply and not result.waiting_reply


def test_invalid_refs_never_apply_control():
    applied = []
    result, model = run('split', entry(decision_refs=['I99']), on_entry=lambda e: applied.append(e))
    assert result.model_error and not applied and len(model.requests) == 1


def test_stale_entry_never_speaks():
    state = {'current': True}
    def late_entry(_):
        state['current'] = False
        return entry(front=preparation(route='self_reply', level=3, reply='你好'))
    model = Model([late_entry])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '你好'}], [],
                              {'short_chat': {'allowed': True}}, is_current=lambda: state['current'])
    assert result.model_error and not result.direct_reply


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_direct_answer_permission_checked_by_program(mode):
    result, _ = run(mode, second=preparation(route='self_reply', level=3, reply='你好'))
    assert result.route == 'main' and not result.direct_reply
    result, _ = run(mode, second=preparation(route='self_reply', level=3, reply='你好'),
                    delivery={'short_chat': {'allowed': True, 'person_code': 'P1'}})
    assert result.route == 'self_reply' and result.direct_reply == '你好'


@pytest.mark.parametrize('mode', ['split','combined'])
@pytest.mark.parametrize('scope,person,recent,allowed', [
    ('general',None,[],True), ('person',{'name':'其他人'},[],False),
    ('general',{'name':'其他人'},[],False), ('general',None,[{'reply':'旧人物经历'}],False)])
def test_general_short_reply_survives_attribution_but_cannot_borrow_personal_context(mode,scope,person,recent,allowed):
    first=entry(items=[{'i':1,'person':'P1','certainty':'tentative','why':'仅候选'}])
    result,_=run(mode,first,preparation(route='self_reply',level=3,reply='我在，你说。'),
        delivery={'short_chat':{'allowed':True,'person_code':'P2','scope':scope,'person':person,'recent':recent}})
    assert bool(result.direct_reply) is allowed


@pytest.mark.parametrize('mode', ['split','combined'])
def test_exact_transport_marker_is_not_a_decision_field(mode):
    first=entry()
    second=preparation()
    first['type']='json_object'
    result,_=run(mode,first,second)
    assert result.route=='main' and not result.model_error
    assert any(s.get('normalization')=='transport_json_object_marker' for s in result.stage_records)
    first=entry(type='other')
    result,_=run(mode,first,preparation())
    assert result.model_error and not result.direct_reply


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('certainty,person,spoken', [('tentative', 'P1', '你好'), ('unknown', 'unknown', '')])
def test_tentative_person_may_get_short_reply_but_unknown_may_not(mode, certainty, person, spoken):
    first = entry(items=[{'i': 1, 'person': person, 'certainty': certainty, 'why': '声纹未分档'}])
    result, _ = run(mode, first, preparation(route='self_reply', level=3, reply='你好'),
                    delivery={'short_chat': {'allowed': True, 'person_code': 'P1'}})
    assert result.direct_reply == spoken
    assert result.route == ('self_reply' if spoken else 'main')


def test_mixed_completeness_keeps_identity_but_only_passes_complete_part():
    first = entry(utterance_complete='uncertain', pending_refs=['I2'])
    first['items'].append({'i': 2, 'person': 'unknown', 'certainty': 'unknown', 'why': '没有有效证据'})
    model = Model([first, main_preparation(level=2)])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '解释一下'},
        {'n': 2, 'text': '还有那个……'}], [], {})
    assert result.items[0].keep and not result.items[1].keep
    assert result.pending_refs == ('I2',) and result.process_refs == ('I1',)
    assert result.route == 'main' and len(model.requests) == 2
    assert result.main_prompt_hint['level'] == 2 and not result.direct_reply


def test_support_requires_calibration_matched_to_source_and_model():
    candidate = {'p': 'P1', 'score': 1., 'source': 'personal_classifier', 'model_version': 'v1'}
    assert support_evidence(candidate)['support'] == '未分档'

    candidate['support_calibration'] = {'model_version': 'v1', 'source': 'personal_classifier',
                                      'validated': True, 'boundaries': [.12, .31, .76, .98]}
    assert support_evidence(candidate)['support'] == '强支持'
    candidate['model_version'] = 'v2'
    assert support_evidence(candidate)['support'] == '未分档'


def test_task_reference_and_clock_survive_shared_snapshot():
    from jshi.voice.jev_input import compact_jev_input
    source = {'now': 200000, 'task_context': [{'ref':'Q1','updated_at':190.,'purpose':'取消下载'}]}
    result = compact_jev_input(source)
    assert result['task_context'][0]['ref'] == 'Q1'
    assert result['task_context'][0]['updated_at'] == -10
    assert source['task_context'][0]['updated_at'] == 190.


def test_snapshot_merges_duplicate_history_views_without_merging_people_or_times():
    from jshi.voice.jev_material import build_snapshot
    payload = {'input': {'lines': [], 'unwritten': [
        {'ref':'E1','p':'P1','text':'你看得到吗？','at':0}]},
        'conversation': [
            {'evidence_ref':'C1','who':'qf','text':'你看得到吗？','at':0},
            {'evidence_ref':'C2','who':'P2','text':'你看得到吗？','at':0},
            {'evidence_ref':'C3','who':'P1','text':'你看得到吗？','at':-1000}]}
    events=build_snapshot(payload, [], {'named_people':{'P1':'qf'}})['events']
    assert len(events)==3
    assert events[1]['ref']=='E1'
    assert [r.get('evidence_ref') for r in events]==['C3',None,'C2']


def test_latest_human_question_follows_older_assistant_question_across_history_views():
    from jshi.voice.jev_material import build_snapshot
    payload={'input':{'lines':[],'unwritten':[
        {'ref':'E10','p':'lux','text':'你今天还玩游戏，是吧？','at':-3374}]},
        'conversation':[{'evidence_ref':'C5','who':'匠石','text':'有什么事？','at':-15471},
                        {'evidence_ref':'C6','who':'qf','text':'时间未提供','at':None}]}
    events=build_snapshot(payload,[],{})['events']
    assert [r['text'] for r in events[:2]]==['有什么事？','你今天还玩游戏，是吧？']
    assert events[-1]['at'] is None


def test_ambient_question_needs_interaction_evidence_but_keeps_real_continuations():
    from jshi.voice.jev_serial import voice_interaction_has_basis
    base={'lines':[{'source':'voice','text':'你看得到吗？'}],
          'state':{'state':'completed','names':['匠石']},'events':[],
          'availability':{'image_available':False},'environment':None}
    assert not voice_interaction_has_basis(base)
    for change in [
        {'lines':[{'source':'voice','text':'匠石，你看得到吗？'}]},
        {'events':[{'p':'P1','text':'匠石，先听我说。','basis':'收到的原话'}]},
        {'availability':{'image_available':True}},
        {'state':{'state':'playing','names':['匠石'],'interaction_origin':{'text':'你好','basis':'有效面对面交往'}}},
        {'lines':[{'source':'web_text','text':'你看得到吗？'}]}]:
        assert voice_interaction_has_basis({**base,**change})
    assert not voice_interaction_has_basis({**base,'environment':{'status':'description_stale','description':'面对电脑'}})
    assert not voice_interaction_has_basis({**base,'events':[{'p':'匠石','text':'你想让我看什么？','basis':'已播'}],
        'scene':'匠石和此人持续交谈，匠石说能调参数。',
        'state':{'state':'playing','spoken':'我帮你调','names':['匠石']}})
    assert not voice_interaction_has_basis({**base,'events':[{'p':'P1','text':'匠石，先听我说。',
        'basis':'收到的原话','scope':'previous_session'}]})


@pytest.mark.parametrize('observed,expected', [(1,'main'), (2,'background'), (None,'background')])
def test_only_processed_speech_can_supply_its_synchronized_visual_basis(observed, expected):
    items = [{'i':i, 'person':'unknown', 'certainty':'unknown', 'why':'说话者尚未确认。'} for i in (1,2)]
    first = entry(items=items, process_refs=['I1'], pending_refs=[], decision_refs=['I1'], front=preparation())
    batch = [{'n':i, 'who':'unknown', 'source':'voice', 'text':s, '_has_speech_observation':i==observed}
             for i,s in enumerate(('你好。','旁边还有人。'),1)]
    result = VoiceJEV(Model([first]),mode='split',fallback_models=[]).decide_batch('s',batch,[],{'state':'completed'})
    assert result.judged and result.route == expected


@pytest.mark.parametrize('field, expected', [
    ({'本帧所见':'近处的人转向设备，朝镜头挥手'}, 'self_reply'),
    ({'相较旧场的新观察':'发言人刚转向桌面设备'}, 'self_reply'),
    ({'待判断的视觉线索':{'引用':'V0','观察':'近处有人面向设备开口'}}, 'self_reply'),
    ({'尚未入场的新图':[{'距本次最新采样秒数':0,'人物':[{'label':'在场者'}]}]}, 'self_reply'),
    ({'场内代表图':[{'距本次最新采样秒数':0,'本帧背景':'人正靠近桌上设备'}]}, 'self_reply'),
    ({'较早采样的快看结果':'此前有人面向设备','慢看结果':'此前两人在场'}, 'background'),
    ({'尚未入场的新图':[{'距本次最新采样秒数':0,'本帧背景':'尚无本帧独立描述','处理状态':'已采样'}]}, 'background'),
    ({'场内代表图':[{'距本次最新采样秒数':9,'本帧背景':'此前有人靠近'}]}, 'background'),
])
def test_split_checks_current_textual_observations_independently_of_main_image(field, expected):
    from types import SimpleNamespace
    from jshi.vision.config import VisionConfig

    first = entry(control='keep', front=preparation(route='self_reply', level=3, reply='我在。'))
    gate = VoiceJEV(Model([first]), mode='split', fallback_models=[])
    gate.capability_process = SimpleNamespace(vision=SimpleNamespace(config=VisionConfig(cognition_images=False)))
    result = gate.decide_batch('stone', [{'n':1,'source':'voice','who':'P1','text':'你在吗？'}], [],
        {'state':'idle', 'short_chat':{'allowed':True,'scope':'general','person':None},
         'envelope':{'handoff_image_available':True,'visual_field':field}})
    assert result.route == expected
    assert '"image_available":false' in gate.model.requests[0].input_text


@pytest.mark.parametrize('mode',['split','combined'])
def test_unfounded_ambient_direct_result_never_generates_or_applies_redirect(mode):
    first=entry()
    if mode=='combined':first={**first,'preparation':preparation()}
    model=Model([first])
    controls=[]
    result=VoiceJEV(model,mode=mode,fallback_models=[]).decide_batch('stone',
        [{'n':1,'who':'P1','source':'voice','text':'你看得到吗？'}],[],
        {'state':'completed','now':time()*1000},on_entry=lambda r:controls.append(r.control))
    assert result.route=='background' and result.control=='keep'
    assert len(model.requests)==1 and controls==['keep']
    assert any(r['stage']=='interaction_grounding' for r in result.stage_records)


def test_old_self_interjections_cannot_bootstrap_another_short_reply():
    first = entry(front=preparation(route='self_reply', level=3, reply='可以'))
    model = Model([first])
    controls = []
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch('stone',
        [{'n': 1, 'who': 'P1', 'source': 'voice', 'text': '这样调可以吧？'}],
        [{'p': '匠石', 'text': '我按这个顺序调整。', 'basis': '已播', 'at': time()*1000-1000}],
        {'state': 'completed', 'spoken': '我按这个顺序调整。', 'now': time()*1000,
         'jev_scene': '匠石承诺调整，P1持续讨论参数。',
         'short_chat': {'allowed': True, 'scope': 'general', 'person': None, 'recent': []}},
        on_entry=lambda r: controls.append(r.control))
    assert result.route == 'background' and not result.direct_reply
    assert controls == ['keep'] and len(model.requests) == 1


@pytest.mark.parametrize('scope,expected', [('general', 'self_reply'), ('person', 'main')])
def test_split_anonymous_single_addressee_can_only_use_general_material(scope, expected):
    first = entry(items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '未确认姓名'}],
                  front=preparation(route='self_reply', level=3, reply='我在。'))
    result, model = run('split', first, delivery={'state': 'completed', 'now': time()*1000,
        'short_chat': {'allowed': True, 'scope': scope, 'person': None, 'recent': [], 'person_code': 'P1'}})
    assert result.route == expected and len(model.requests) == (1 if expected == 'self_reply' else 2)
    assert result.items[0].speaker_pick == 'unknown' and result.items[0].speaker_level == '不确定'
    assert bool(result.direct_reply) == (scope == 'general')


def test_old_uncovered_event_survives_idle_window(tmp_path):
    store = JEVSceneStore(tmp_path/'scene.json')
    now = time()*1000
    store.append('old', {'at': now-1800000, 'text': '等大家到齐再开始'})
    material = store.material_view(now)
    assert material['events'][0]['text'] == '等大家到齐再开始'


def test_archived_is_not_understood_and_revised_event_reenters(tmp_path):
    store = JEVSceneStore(tmp_path/'scene.json')
    store.append('long', {'text': 'a'*4000, 'at': time()*1000})
    store.append('short', {'text': '此前暂归', 'at': time()*1000})
    snapshot = store.snapshot()
    recent_material(snapshot, '')
    assert store.commit(snapshot, '【话题：讨论】人物暂归。')
    state = store.snapshot()
    assert 'long' not in state['covered'] and 'long' in state['archived_unread']
    assert 'short' in state['covered']
    store.append('short', {'text': '原话修订', 'at': time()*1000})
    state = store.snapshot()
    assert 'short' not in state['covered'] and any(r['id'] == 'short' for r in state['events'])
    assert state['event_versions']['short'] == 2


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_voice_pipeline_runs_main_once_in_both_modes(process, mode):
    import asyncio
    from jshi.app.voice import VoiceConversation
    from jshi.voice.volc import Transcript
    from jshi.models import ResponsePlan
    first = entry(items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '声音证据不足，交往明确'}])
    answers = [{**first, ('front' if mode == 'split' else 'preparation'): preparation()}]
    model = Model(answers)
    class Quiet(MainModel):
        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(model='quiet', response_plan=ResponsePlan(mode='ignore'))
    process.cognition = Quiet()
    process.style_packs.set('stone', 'smith')
    async def scenario():
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode=mode, fallback_models=[]))
        try:
            await c.accept(Transcript('匠石，解释一下', 'A', 0, 1000, True))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.turn_queue.join(), 4)
            assert len(process.cognition.requests) == 1
            assert c.epoch == 1  # redirect applied once, before preparation
            assert all(r.get('entry_interaction') == 'direct' for r in c.input_records.values())
            snapshot = c.jev_scene_store.snapshot()
            captured = snapshot['events'] + [e for r in snapshot['revisions'] for e in r['events']]
            assert any(e['payload'].get('entry_interaction') == 'direct' for e in captured)
            assert len([r for r in model.requests if r.purpose != 'voice_jev_scene']) == 1
        finally:
            await c.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('invalidate', ['stop', 'revision'])
def test_voice_discards_stale_entry_before_playback_control(process, invalidate):
    import asyncio
    from threading import Event
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    started, release = Event(), Event()
    first = entry(items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '身份未知但改向明确'}])
    def delayed_entry(_):
        started.set()
        assert release.wait(3)
        return {**first, 'front': preparation()}
    async def scenario():
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(Model([delayed_entry]), mode='split', fallback_models=[]))
        task = None
        try:
            speaker = SpeakerEvidence('A')
            utterance = SceneUtterance('匠石，换个话题', speaker, 0, 1000, input_id='a', received_at_ms=time()*1000)
            task = asyncio.create_task(c._judge((utterance,), speaker, False))
            async def wait_started():
                while not started.is_set():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait_started(), 2)
            assert c.epoch == 0 and not task.done()
            if invalidate == 'stop':
                await c.stop('explicit stop')
            else:
                from types import SimpleNamespace
                c.input_records['a'] = {'transcript': SimpleNamespace(text='修订后的原话')}
            release.set()
            decision, record, _ = await asyncio.wait_for(task, 2)
            assert decision.action == 'ignore' and record['route'] == 'background'
            assert not record['direct_reply'] and not record['waiting_reply']
        finally:
            release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await c.close()
    asyncio.run(scenario())


def test_mode_switch_persists_and_reuses_model_route(tmp_path):
    from jshi.app.model_settings import ModelSettings
    from tests.test_model_settings import process as settings_process
    gate = VoiceJEV(Model([]), mode='split')
    settings = ModelSettings(tmp_path, settings_process(tmp_path), gate)
    model = gate.model
    assert settings.save({'jev_mode': 'combined'})['jev_mode'] == 'combined'
    assert gate.mode == 'combined' and gate.model is model
    restored = VoiceJEV(Model([]), mode='split')
    ModelSettings(tmp_path, settings_process(tmp_path), restored)
    assert restored.mode == 'combined'
    with pytest.raises(ValueError):
        settings.save({'jev_mode': 'parallel'})


def test_scene_can_supply_identity_candidate_without_voice_match():
    model = Model([entry(front=preparation())])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch('stone',
        [{'n':1,'text':'这一步还要加盐','who':'unknown','candidates':[]}], [],
        {'jev_scene':'【话题：做饭】P1持续讲述，前句已确认。','people':{'P1':'小林'}})
    assert result.items[0].speaker_pick == 'P1' and result.judged and not result.model_error


def test_silent_operation_runs_main_but_never_delivers_its_reply(process):
    from dataclasses import replace
    from tests.test_voice import envelope
    from jshi.models import ResponsePlan, ResponseItem, ToolUseIntent
    seen = []
    class Main(MainModel):
        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(model='main', response_plan=ResponsePlan('respond', items=(ResponseItem('verbal','已经取消'),)),
                                 tool_intent=ToolUseIntent(need='取消下载'))
    process.cognition = Main()
    incoming, identities = envelope(process, '别说了，把下载取消')
    incoming = replace(incoming, jev_calls=({'silent_operation':True,
                      'main_prompt_hint':{'level':1,'recall_memory':False}},))
    process._intake_tool_if_requested = lambda *args, **kwargs: seen.append(args[3].tool_intent.need)
    spoken = []
    result = process.experience('stone', incoming.text, envelope=incoming,
        resolved_speaker=identities.candidate(incoming.speaker), on_verbal=spoken.append, defer_write=True)
    assert len(process.cognition.requests) == 1 and seen == ['取消下载']
    assert not result.action_text and not result.response_plan.verbal_text() and not spoken


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_standalone_text_logs_one_request_and_preserves_person_scope(process, mode):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    from jshi.app.web_data import WebData
    first = entry()
    answers = [{**first, ('front' if mode == 'split' else 'preparation'): preparation()}]
    model = Model(answers)
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    async def scenario():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig(api_key=''),jev=gate))) as client:
            origin = str(client.make_url('')).rstrip('/')
            response = await client.post('/text-input', headers={'Origin':origin},
                                         json={'text':'请解释一下','object_id':'lux-id'})
            assert response.status == 200, await response.text()
            data = await response.json()
            assert data['label'] == 'lux'
            assert len(process.cognition.requests) == 1
    asyncio.run(scenario())
    calls = [r for r in process.step_inputs._read() if r.get('kind') == 'call']
    assert [r['purpose'] for r in calls if r['purpose'] in {'voice_jev_entry','voice_jev','voice_jev_prepare','voice_jev_handoff'}] == [
        'voice_jev_entry' if mode == 'split' else 'voice_jev']
    rendered = WebData(process.repository.path.parent,'stone').diagnostics(section='prompt',purpose='voice_jev')
    assert '【当前输入】' in rendered['text']
    scenes = list((process.repository.path.parent/'jev_scenes').rglob('text-entry.json'))
    assert scenes and JEVSceneStore(scenes[0]).snapshot()['codes']['P1'] == 'lux-id'


def test_standalone_missing_handoff_details_reaches_main(process):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    model = Model([entry(), main_preparation(level=2)])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    async def scenario():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig(api_key=''),jev=gate))) as client:
            origin = str(client.make_url('')).rstrip('/')
            response = await client.post('/text-input',headers={'Origin':origin},
                                         json={'text':'请解释一下','object_id':'lux-id'})
            assert response.status == 200
            data = await response.json()
            assert data['reply'] and data['route'] == 'main'
            assert process.cognition.requests
            assert not data['timing']['end_to_end'].get('jev_fallback')
            assert [r.purpose for r in model.requests if r.purpose != 'voice_jev_scene'] == ['voice_jev_entry', 'voice_jev_handoff']
    asyncio.run(scenario())
    calls = [r for r in process.step_inputs._read() if r.get('kind') == 'call'
             and r['purpose'] in {'voice_jev_entry', 'voice_jev_handoff'}]
    assert [r['purpose'] for r in calls] == ['voice_jev_entry', 'voice_jev_handoff']
    assert calls[0]['activity_id'] == calls[1]['activity_id']
    from jshi.app.web_data import WebData
    rendered = WebData(process.repository.path.parent,'stone').diagnostics(section='prompt',purpose='voice_jev')
    assert '【第一步已采纳的结论】' in rendered['text']


@pytest.mark.parametrize('mode', ['split', 'combined'])
def test_stop_survives_invalid_background_process_scope(mode):
    controls = []
    def apply(value):
        controls.append(value.control)
        return 7
    # Reproduces 2026-11-03 19:18:57: stop was correct, process_refs was redundant.
    first = entry('background', 'stop', process_refs=['I1'])
    first['items'][0].update(person='unknown', certainty='unknown', why='姓名未知')
    result, model = run(mode, first, on_entry=apply)
    assert controls == ['stop']
    assert result.action == result.control == 'stop' and result.control_applied
    assert result.applied_epoch == 7 and result.routing_error
    assert not result.direct_reply and not result.waiting_reply and len(model.requests) == 1


def test_rejected_stop_receipt_does_not_promote_failed_route():
    result, _ = run('split', entry('background', 'stop', process_refs=['I1']),
                    on_entry=lambda value: False)
    assert result.control != 'stop' and not result.control_applied


def test_invalid_stop_reference_cannot_reach_control_callback():
    applied = []
    result, _ = run('split', entry('background', 'stop', process_refs=['I1'], decision_refs=['I99']),
                    on_entry=lambda value: applied.append(value))
    assert not applied and result.control != 'stop'


def test_stale_stop_does_not_reach_control_callback():
    state = {'current': True}
    def response(request):
        state['current'] = False
        return entry('background', 'stop', process_refs=['I1'])
    applied = []
    model = Model([response])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n':1,'text':'不用解释了'}], [], {},
        is_current=lambda: state['current'], on_entry=lambda value: applied.append(value))
    assert not applied and result.control != 'stop'


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('bad_control', ['prepare', None, [], False])
def test_invalid_control_defaults_only_when_idle(mode, bad_control):
    result, model = run(mode, entry(control=bad_control))
    assert result.judged and not result.model_error and result.control == 'keep'
    assert len(model.requests) == 1
    assert result.stage_records[0]['control_fallback']['applied'] is True
    assert json.loads(result.stage_records[0]['raw'])['control'] == bad_control


@pytest.mark.parametrize('state', ['thinking', 'playing', 'paused', 'queued', 'unknown'])
@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('recovers', [True, False])
def test_busy_control_error_retries_once_before_any_effect(state, mode, recovers):
    invalid = entry(control='prepare')
    valid = entry(route='background', control='keep', interaction='none')
    if mode == 'combined':
        invalid = {**invalid, 'preparation': preparation()}
        valid = {**valid, 'preparation': None}
    model = Model([invalid, valid if recovers else invalid])
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    controls = []
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '你好'}], [],
                              {'state': state}, on_entry=lambda r: controls.append(r.control))
    assert len(model.requests) == 2
    assert all(r.purpose != 'voice_jev_prepare' for r in model.requests)
    assert result.stage_records[0]['status'] == 'retried'
    assert result.stage_records[0]['control_fallback']['applied'] is False
    assert controls == (['keep'] if recovers else [])
    assert bool(result.model_error) is (not recovers)
    assert not result.direct_reply and result.control == 'keep'


@pytest.mark.parametrize('change', [{'route': 'oops'}, {'decision_refs': ['MISSING']},
                                   {'extra': True}, {'utterance_complete': 123}])
def test_control_default_does_not_hide_other_schema_errors(change):
    result, model = run('split', entry(control='prepare', **change))
    assert result.model_error and not result.direct_reply
    assert len(model.requests) == 1


def test_control_default_does_not_hide_route_conflict():
    result, model = run('split', entry(control='prepare', utterance_complete='incomplete'))
    assert result.model_error and not result.direct_reply
    assert len(model.requests) == 1


@pytest.mark.parametrize('mode',['split','combined'])
def test_missing_ambient_addressee_does_not_swallow_stop_and_cancel_operation(mode):
    first=entry(control='stop')
    second=preparation(level=1)
    model=Model([{**first,'preparation':second}] if mode=='combined' else [first])
    controls=[]
    result=VoiceJEV(model,mode=mode,fallback_models=[]).decide_batch('stone',
        [{'n':1,'who':'P1','text':'别说了，把下载也取消','source':'voice'}],[],
        {'state':'completed'},on_entry=lambda value:controls.append(value.control))
    assert controls==['stop'] and result.silent_operation and result.route=='main'
    assert not result.direct_reply and not result.waiting_reply

@pytest.mark.parametrize('text', ['我有点累，只想安静一会儿。', '给我一个放松的小建议。'])
def test_split_first_call_can_answer_beyond_greetings(text):
    first=entry(front=preparation(route='self_reply',level=3,reply='先放松肩膀，慢慢呼吸。'))
    model=Model([first])
    result=VoiceJEV(model,mode='split',fallback_models=[]).decide_batch('stone',
        [{'n':1,'who':'P1','source':'web_text','text':text}],[],
        {'state':'completed','short_chat':{'allowed':True,'person_code':'P1'}})
    assert not result.model_error and result.direct_reply=='先放松肩膀，慢慢呼吸。'
    assert len(model.requests)==1 and model.requests[0].purpose=='voice_jev_entry'


def test_split_first_call_can_prepare_main_and_waiting_reply():
    first=entry(front=preparation(level=1,waiting_reply='我核对一下。'))
    model=Model([first])
    result=VoiceJEV(model,mode='split',fallback_models=[]).decide_batch('stone',
        [{'n':1,'who':'P1','source':'web_text','text':'查一下杭州这周天气'}],[],
        {'state':'completed','waiting':{'allowed':True,'levels':{'L1':{'expected_seconds':3,'max_chars':16}}}})
    assert not result.model_error and result.route=='main'
    assert result.waiting_reply=='我核对一下。' and len(model.requests)==1


def test_combined_does_not_accept_split_front_field():
    result,model=run('combined',entry(front=preparation()))
    assert result.model_error and not result.direct_reply


@pytest.mark.parametrize('state,control,overlap', [('playing','redirect',False),('completed','stop',False),('completed','redirect',True)])
def test_split_discards_ineligible_reply_during_playback_stop_or_overlap(state,control,overlap):
    result,model=run('split',entry(control=control,front=preparation(route='self_reply',level=3,reply='不能提前说出')),
                     preparation(level=1),delivery={'state':state},overlap=overlap)
    assert not result.model_error and not result.direct_reply
    assert result.route == 'main' and len(model.requests) == 2


def test_direct_greeting_can_take_turn_from_confirmed_unspoken_idle_review():
    controls = []
    def apply_control(decision):
        controls.append(decision.control)
        return 7
    result, model = run('split',entry(front=preparation(route='self_reply',level=3,reply='你好。')),
        delivery={'state':'thinking','_idle_review':True,'short_chat':{'allowed':True,'person_code':'P1'}},
        on_entry=apply_control)
    assert controls == ['redirect'] and result.control_applied and result.direct_reply == '你好。'
    assert len(model.requests) == 1


def test_split_front_cannot_use_another_persons_cached_context():
    result,model=run('split',entry(front=preparation(route='self_reply',level=3,reply='不能提前说出')),
        delivery={'state':'completed','short_chat':{'allowed':True,'scope':'person','person_code':'P2','person':{'name':'其他人'}}})
    assert not result.model_error and result.route=='main' and not result.direct_reply


@pytest.mark.parametrize('takes_turn', [True, False])
def test_listener_takes_turn_mid_answer_or_keeps_listening(process, takes_turn):
    import asyncio
    from jshi.app.voice import VoiceConversation
    from jshi.models import ResponseItem
    from jshi.voice.contracts import Transcript

    first = entry(route='wait' if takes_turn else 'background',
                  control='redirect' if takes_turn else 'keep',
                  utterance_complete='incomplete' if takes_turn else 'complete',
                  items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '按原话判断指向'}])
    model = Model([first])

    async def scenario():
        messages = []
        async def send(message):
            messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        try:
            c.jev_interaction_origin = {'text': '请匠石回答我的问题'}
            k = (c.epoch, 1)
            c.reply_input_ids[k] = ['question']
            c.input_records['question'] = {'transcript': Transcript('这个问题怎么看？', 'A', 1, 2, True)}
            await c._start_plan((ResponseItem('verbal', '第一句。第二句。', ('lux-id',)),), 'lux-id', c.epoch, k)
            d = c.delivery.current
            await c.acknowledge({'reply_id': d.reply_id, 'segment': 0, 'phase': 'started'})
            text = '刚才说好用英文，而且我还想补充' if takes_turn else '嗯，你接着说。'
            await c.accept(Transcript(text, 'A', 3, 5, True, input_id='new-input'))
            await asyncio.wait_for(c.queue.join(), 4)
            request = next(r for r in model.requests if r.purpose == 'voice_jev_entry')
            state = json.loads(request.input_text.split('【当前状态】\n')[1].split('\n\n', 1)[0])
            expression = state['expression_under_review']
            assert expression['targets'] == ['lux'] and expression['trigger'] == '这个问题怎么看？'
            assert 'lux-id' not in request.input_text
            assert any(m['type'] == 'stop' and m['reply_id'] == d.reply_id for m in messages) == takes_turn
            assert d.state == ('stopped' if takes_turn else 'playing')
            assert ('new-input' in c.jev_pending_inputs) == takes_turn
            assert not process.cognition.requests
        finally:
            await c.close()
    asyncio.run(scenario())


def test_wait_on_idle_keeps_pending_input_without_interrupting():
    first = entry(route='wait', control='redirect', utterance_complete='incomplete')
    for state in ('idle', 'completed'):
        controls = []
        result, _ = run('split', first, delivery={'state': state}, on_entry=lambda r: controls.append(r.control))
        assert not result.model_error and controls == ['keep']
        assert result.route == 'wait' and result.pending_refs == ('I1',)


def test_obsolete_or_ungrounded_wait_cannot_yield_a_live_turn():
    for state, completeness in (({'state': 'playing', 'expression_under_review': {'before_playback': ['I1']}}, 'incomplete'),
                                ({'state': 'completed'}, 'complete'), ({'state': 'thinking'}, 'incomplete')):
        first = entry(route='wait', control='redirect', utterance_complete=completeness)
        controls = []
        result, _ = run('split', first, delivery=state, on_entry=lambda r: controls.append(r.control))
        assert result.model_error and not controls


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_current_situation_visual_citation_is_scoped_separately_from_pending_cue(mode):
    for offered, cited, accepted in ((['I1','V1'], 'V1', True), (['I1'], 'V1', False),
                                    (['I1','V1'], 'V0', False), (['I1','V1'], 'V9', False)):
        material = {'本轮可引用材料': offered}
        output = entry(route='background', control='keep', decision_refs=['I1', cited])
        result, model = run(mode, output, delivery={'state': 'completed', '_situation_material':material})
        assert (not result.model_error) is accepted
        assert len(model.requests) == 1
        if accepted:
            assert result.decision_refs == ('I1', 'V1')
        else:
            assert '$.decision_refs[1]' in result.model_error


def test_explanatory_text_and_empty_annotations_preserve_a_grounded_entry():
    material = {'本轮可引用材料': ['I1']}
    first = entry(route='background', control='keep', changes=[], properties={}, additionalProperties=True)
    first['items'][0]['why'] = '依据' * 44
    result, _ = run('split', first, delivery={'_situation_material':material})
    assert not result.model_error and result.items[0].speaker_reason == first['items'][0]['why']
    assert not result.situation_update
    first['changes'] = [{'field':'无来源'}]
    result, _ = run('split', first, delivery={'_situation_material':material})
    assert result.model_error and not result.situation_update


def test_overlong_unused_fast_reply_does_not_block_playback_control():
    controls = []
    first = entry(front=preparation(route='self_reply', reply='x' * 199))
    result, _ = run('split', first, delivery={'state': 'playing'}, on_entry=lambda r: controls.append(r.control))
    assert controls == ['redirect'] and result.route == 'main' and not result.direct_reply
    assert result.stage_records[0]['front_deferred'] == 'active_playback'


@pytest.mark.parametrize('first_front', [None, 'omitted'])
def test_null_or_omitted_reply_details_transfer_without_speaking(first_front):
    first = entry(**({'front': None} if first_front is None else {}))
    model = Model([first, main_preparation(level=2, recall_memory=True, recall_query='对方此前提到的经历')])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '你还记得我别的吗', 'source': 'web_text'}], [],
        {'state': 'completed', 'waiting': {'allowed': True, 'levels': {'L2': {'expected_seconds': 4, 'max_chars': 16}}}})
    assert not result.model_error and result.route == 'main'
    assert not result.waiting_reply and not result.direct_reply
    assert result.main_prompt_hint == {'level': 2, 'needs': [], 'recall_memory': True, 'recall_query': '对方此前提到的经历', 'main_image': 'omit'}
    assert [r.purpose for r in model.requests] == ['voice_jev_entry', 'voice_jev_handoff']


@pytest.mark.parametrize('mode', ['split', 'serial'])
def test_handoff_is_main_only_and_uses_the_first_steps_snapshot(mode):
    delivery = {'state': 'playing', 'jev_scene': '交接前的交往片场',
                'waiting': {'allowed': True, 'levels': {'L1': {'expected_seconds': 6, 'max_chars': 7}}}}
    original_field = {'当前环境场': {'所处环境': {}, '现场人物': {}, '关系': {}, '近期经过': {}, '未解疑问': {}},
                      '环境场版本': 7, '待整理证据': [{'引用': 'D1', '线索': '交叉后只看见人在门旁'}],
                      '近半小时变化': {'变化': [{'内容': '此前从货架走向门口'}]}, '本轮可引用材料': ['I1']}
    delivery['_situation_material'] = deepcopy(original_field)
    receipts = []

    def apply_control(result):
        reading = delivery['_situation_material']
        reading['环境场版本'] = 8
        reading['待整理证据'][0]['线索'] = '两步之间才到的观察'
        receipts.append((result.control, result.process_refs, result.silent_operation))
        delivery['jev_scene'] = '模型请求之间才形成的新片场'
        return 5

    def handoff(request):
        assert receipts == [('stop', ('I1',), True)]
        section = request.input_text.split('【第一步冻结的环境场依据】\n')[1].split('\n\n', 1)[0]
        assert json.loads(section) == {k: v for k, v in original_field.items() if k != '本轮可引用材料'}
        assert '两步之间才到的观察' not in request.input_text
        assert '交接前的交往片场' in request.input_text and '请求之间才形成' not in request.input_text
        assert not request.input_parts
        schema = json.loads(request.system_extra.split('\nJSON Schema：')[1])
        assert set(schema['required']) == {'level','recall_memory','recall_query','main_image','waiting_reply','reason'}
        return main_preparation(level=2, waiting_reply='我看一下。')

    model = Model([entry(control='stop', front=None), handoff])
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', [{'n':1,'who':'P1','text':'别说了，取消上次的预约','source':'web_text'}],
        [], delivery, on_entry=apply_control)
    assert [r.purpose for r in model.requests] == ['voice_jev_entry','voice_jev_handoff']
    assert result.control_applied and result.applied_epoch == 5 and result.silent_operation
    assert result.route == 'main' and result.main_prompt_hint['level'] == 1
    assert not result.direct_reply and not result.waiting_reply
    first = model.requests[0].input_text.split('【环境场与本轮依据】\n')[1].split('\n\n', 1)[0]
    assert json.loads(first) == original_field


@pytest.mark.parametrize('expired', [False, True])
def test_invalid_handoff_never_answers_or_revives_stale_input(expired):
    validity = {'current': True}

    def invalid(_):
        validity['current'] = not expired
        return preparation(route='self_reply', level=3, reply='不应交付')

    model = Model([entry(front=None), invalid])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n':1,'who':'P1','text':'请核对安排','source':'web_text'}],
        [], {'state':'completed'}, is_current=lambda: validity['current'])
    assert [r.purpose for r in model.requests] == ['voice_jev_entry','voice_jev_handoff']
    assert (result.route, result.process_refs) == ('background' if expired else 'main', ('I1',))
    assert not result.direct_reply and not result.waiting_reply
    assert any(s.get('error_kind') == 'output_schema' for s in result.stage_records)
    if expired:
        assert result.stage_records[-1]['error_kind'] == 'stale'
    else:
        assert result.main_prompt_hint['level'] == 1 and result.items[0].speaker_pick == 'P1'


def test_voice_handoff_timeout_preserves_stop_and_the_independent_operation(process):
    import asyncio
    from threading import Event
    from jshi.app.voice import VoiceConversation
    from jshi.voice.volc import Transcript

    release = Event()
    started = Event()

    def late(_):
        started.set()
        release.wait(3)
        return main_preparation(waiting_reply='迟到的接话')

    gate = VoiceJEV(Model([entry(control='stop', front=None), late]), mode='split', fallback_models=[])

    async def scenario():
        async def send(message):
            pass

        voice = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate, timeout_s=.15)
        try:
            await voice.accept(Transcript('匠石，停一下，取消刚才的预约。', 'A', 0, 1000, True))
            await asyncio.wait_for(voice.queue.join(), 4)
            await asyncio.wait_for(voice.turn_queue.join(), 4)
            diag = [row.content for row in process.repository.list_history('stone')
                    if row.event_type == 'voice_jev_diagnostics'][-1]
            assert started.is_set() and diag['timed_out'] and diag['failure_stage'] == 'voice_jev_handoff'
            assert diag['route'] == 'main' and diag['control'] == 'stop' and diag['control_applied']
            assert diag['silent_operation'] and diag['process_refs'] == ['I1']
            assert not diag['direct_reply'] and not diag['waiting_reply']
        finally:
            release.set()
            if voice.jev_running:
                await asyncio.gather(*voice.jev_running, return_exceptions=True)
            await voice.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('allowed,state,control,seconds,phrase', [
    (False, 'completed', 'keep', 4, '嗯……'),
    (True, 'playing', 'keep', 4, '嗯……'),
    (True, 'completed', 'keep', 1, '嗯……'),
    (True, 'completed', 'keep', 4, ''),
])
def test_first_request_ack_keeps_existing_permissions(allowed, state, control, seconds, phrase):
    model = Model([entry(control=control, front=preparation(waiting_reply=phrase))])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '你还记得别的吗', 'source': 'web_text'}], [],
        {'state': state, 'waiting': {'allowed': allowed, 'levels': {'L2': {'expected_seconds': seconds, 'max_chars': 16}}}})
    assert result.route == 'main' and not result.model_error and not result.waiting_reply
    assert len(model.requests) == 1


def test_busy_main_preparation_is_preserved_without_speech_or_extra_call():
    model = Model([entry(control='keep', front=preparation(recall_memory=True, recall_query='以前的称呼约定'))])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '还记得别的吗', 'source': 'web_text'}], [],
        {'state': 'playing', 'waiting': {'allowed': False}})
    assert result.route == 'main' and not result.model_error and result.main_prompt_hint['recall_memory']
    assert not result.direct_reply and not result.waiting_reply and len(model.requests) == 1


@pytest.mark.parametrize('phrase,expected', [('嗯，我翻翻。', '嗯，我翻翻。'), ('嗯……', '嗯……'), ('我再仔细想一下', ''), ('……', '')])
def test_ack_budget_counts_speech_without_discouraging_natural_pauses(phrase, expected):
    model = Model([entry(front=preparation(level=3, recall_memory=True, recall_query='以前的称呼约定', waiting_reply=phrase))])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': '你还记得我别的吗', 'source': 'web_text'}], [],
        {'state': 'completed', 'waiting': {'allowed': True, 'levels': {'L3': {'expected_seconds': 2.2, 'max_chars': 4}}}})
    assert not result.model_error and result.waiting_reply == expected and result.route == 'main'
    assert len(model.requests) == 1


def test_withdraw_assessment_cannot_leave_keep_or_wait_running():
    result, model=run('split', first=entry('wait','keep', interaction='uncertain',
        participation={'basis':'原表达没有外部接纳，先让位','verdict':'withdraw'},
        process_refs=[],pending_refs=['I1']), delivery={'state':'playing'})
    assert result.control=='stop' and result.route=='background'
    assert not result.direct_reply and not result.waiting_reply
    assert len(model.requests)==1
