"""Slow work and field-writer handoffs in the actual entry requests."""
import json

import pytest

from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation, run


CARDS = {'W1': {'问题': '上次会面的安排'}, 'W2': {'问题': '外出的路线'}}
FIELD = {'current_version': 3, 'writers': [{'阶段': '整理中'}], 'recent': [{'内容': '镜头刚转向门口'}]}
DELIVERY = {'state': 'thinking', 'slow_work': CARDS, 'field_handoff': FIELD}
UPDATES = {'W1': 'revise', 'W2': 'hold'}


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_work_relation_and_field_progress_are_visible_at_entry_and_attached_before_control(mode):
    received = []
    result, model = run(mode, entry(control='keep', work_updates=UPDATES, work_target='W1'),
                         on_entry=lambda result: received.append((result.work_updates, result.work_target)),
                         delivery={**DELIVERY, 'interaction_origin': {'text': '匠石'}})
    assert received == [(UPDATES, 'W1')]
    assert len(model.requests) == 1
    req = model.requests[0]
    assert '上次会面的安排' in req.input_text and '镜头刚转向门口' in req.input_text
    assert req.input_text.count('【在途慢思考】') == req.input_text.count('【写场交接记录】') == 1
    schema = json.loads(req.system_extra.split('JSON Schema：')[-1])
    assert schema['properties']['work_updates']['required'] == ['W1','W2']
    assert result.work_updates == UPDATES and result.work_target == 'W1'
    assert result.route == 'main' and not result.model_error


def test_new_direct_question_can_be_answered_while_old_work_is_allowed_to_finish():
    result, _ = run('split', entry(control='keep', work_updates={'W1':'keep','W2':'hold'}, work_target='',
                                    work_coverage={'W1': {'scope':'none','remaining':'仍待上次的结论'}, 'W2': {'scope':'none'}}),
        preparation(route='self_reply', reply='我在。', level=3),
        delivery={**DELIVERY, 'short_chat': {'allowed':True, 'scope':'general'}, 'interaction_origin': {'text': '匠石'}})
    assert result.direct_reply == '我在。' and result.work_updates['W1'] == 'keep'
    assert result.work_coverage == {}


@pytest.mark.parametrize('updates,target', [({'W1': 'revise'},'W1'), ({'W1':'end','W2':'keep'},'W1'),
                                             ({'W1':'keep','W3':'hold'},'')])
def test_unknown_partial_or_contradictory_work_is_never_applied(updates, target):
    result, _ = run('split', entry(work_updates=updates, work_target=target), delivery=DELIVERY)
    assert result.work_updates == {} and result.work_playback == ''
    assert not result.model_error and result.stage_records[0].get('work_error')


@pytest.mark.parametrize('route,target', [('main','W1'),('quiet','')])
def test_visual_judgment_applies_even_when_silent_and_reports_real_handoff(route,target):
    seen = []
    model = Model([{'route':route, 'expression':'', 'work_updates':UPDATES, 'work_target':target}])
    plan = VoiceJEV(model, fallback_models=[]).visual_response('stone', DELIVERY,
                            on_work=lambda *args: seen.append(args))
    assert seen == [(UPDATES, target, '')]
    assert (plan is None) == (route == 'main')
    material = json.loads(model.requests[0].input_text)
    assert material['在途慢思考'] == CARDS and material['写场交接记录'] == FIELD
    assert not {'slow_work', 'field_handoff'}.intersection(material)


def test_visual_missing_work_cannot_look_like_authorized_main():
    seen = []
    gate = VoiceJEV(Model([{'route':'main','expression':''}]), fallback_models=[])
    gate.visual_response('stone', DELIVERY, on_work=lambda *args: seen.append(args))
    assert not seen


def test_field_only_does_not_require_work_even_with_new_visual_callback():
    seen = []
    gate = VoiceJEV(Model([{'route':'quiet','expression':''}]), fallback_models=[])
    gate.visual_response('stone', {'field_handoff':FIELD}, on_work=lambda *args: seen.append(args))
    assert seen == [({},'','')]
    assert 'work_updates' not in gate.model.requests[0].output_schema['properties']
    assert '交接字段的格式' not in gate.model.requests[0].system_extra


def test_legacy_protocol_can_identify_the_old_work_but_old_responses_cannot_invent_a_disposition():
    answer = {'items': [{'i':1,'person':'unknown','certainty':'unknown','why':'未提供声源'}],
              'level':1, 'recall_memory':False, 'main_image':'omit', 'utterance_complete':'complete',
              'control':'keep', 'route':'main', 'decision_reason':'对方更正日期', 'decision_refs':['I1'],
              'reply':'', 'work_updates':UPDATES, 'work_target':'W1'}
    gate = VoiceJEV(Model([answer, {'action':'ignore','reason':'旧协议'}]), mode='legacy', fallback_models=[])
    batch = [{'n':1,'who':'unknown','text':'我是说上周'}]
    result = gate.decide_batch('stone', batch, [], DELIVERY)
    assert result.work_updates == UPDATES and result.work_target == 'W1'
    old = gate.decide_batch('stone', batch, [], DELIVERY)
    assert old.work_updates == {} and old.work_target == ''


def test_pause_current_playback_keeps_computing_old_answer_without_forcing_a_new_one():
    result, _ = run('split', entry('background', 'keep', work_updates={'W1':'keep', 'W2':'hold'},
                                  work_target='', work_playback='pause'),
                    delivery={**DELIVERY, 'state':'playing'})
    assert result.work_playback == 'pause' and result.work_updates['W1'] == 'keep'
    assert result.route == 'background' and not result.model_error


def test_visual_review_can_independently_hold_old_reply_and_stop_remaining_playback():
    answer = {'route':'quiet','expression':'','work_updates':{'W1':'hold','W2':'keep'},
              'work_target':'','work_playback':'stop'}
    gate = VoiceJEV(Model([answer]), fallback_models=[])
    seen = []
    gate.visual_response('stone', {**DELIVERY, 'playback_state':'paused'}, on_work=lambda *args: seen.append(args))
    assert seen == [(answer['work_updates'], '', 'stop')]
    # DeepSeek receives ordinary JSON mode. The actual system message must convey
    # the per-request shape even without provider-side schema enforcement.
    from jshi.models.routing import ProviderModel
    provider = ProviderModel({'protocol':'openai'}, 'deepseek-v4-flash')
    request = gate.model.requests[0]
    system = provider._messages(request)[0]['content']
    fields, _ = json.JSONDecoder().raw_decode(system.split('交接字段的格式：', 1)[1])
    assert fields == {k: request.output_schema['properties'][k]
                      for k in ('work_updates', 'work_target', 'work_links', 'work_coverage', 'work_playback')}
    assert fields['work_updates']['type'] == 'object'
    assert fields['work_updates']['required'] == list(CARDS)


def test_wait_on_existing_result_keeps_the_new_input_with_its_owner():
    seen = []
    first = entry('background', 'keep', work_updates={'W1': 'keep', 'W2': 'hold'},
                  work_target='', work_links={'I1': 'W1'})
    result, model = run('split', first, on_entry=seen.append, delivery=DELIVERY)
    assert result.work_links == seen[0].work_links == {'I1': 'W1'}
    assert result.route == 'background' and not result.pending_refs
    assert len(model.requests) == 1


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_quick_reply_can_plan_to_deliver_part_of_a_kept_objective(mode):
    take = {'W1': {'scope': 'partial', 'remaining': '核对是否曾见过这位来客'}}
    first = entry(control='keep', work_updates={'W1': 'keep', 'W2': 'hold'},
                  work_target='', work_coverage={**take, 'W2': {'scope': 'none'}})
    result, _ = run(mode, first, preparation(route='self_reply', reply='你好。', level=3),
                    delivery={**DELIVERY, 'short_chat': {'allowed': True, 'scope': 'general'},
                              'interaction_origin': {'text': '匠石'}})
    assert result.work_coverage == take and result.direct_reply == '你好。'


@pytest.mark.parametrize('fields', [
    {'work_links': {'E1': 'W1'}}, {'work_links': {'I1': 'W2'}}, {'work_links': {'I1': []}},
    {'work_coverage': {'W3': {'scope': 'full'}}},
    {'work_coverage': {'W1': {'scope': 'partial'}}},
    {'work_coverage': {'W1': {'scope': 'full', 'remaining': '再问'}}},
    {'work_coverage': {'W1': {'scope': 'full'}}, 'work_updates': {'W1': 'end', 'W2': 'hold'}},
])
def test_bad_assignments_leave_previous_work_and_independent_entry_intact(fields):
    first = entry('prepare', 'keep', **{'work_updates': {'W1': 'keep', 'W2': 'hold'},
                                        'work_target': '', **fields})
    result, _ = run('split', first, preparation(route='self_reply', reply='你好。', level=3),
                    delivery={**DELIVERY, 'interaction_origin': {'text': '匠石'}})
    assert not result.work_updates and not result.work_coverage and not result.work_links
    assert result.stage_records[0].get('work_error')


def test_visual_hello_and_revision_share_one_decision():
    answer = {'route': 'speak', 'expression': '你好。', 'recipient': '现场',
              'work_updates': {'W1': 'revise', 'W2': 'keep'}, 'work_target': 'W1',
              'work_links': {'V1': 'W1'}, 'work_coverage': {'W1': {'scope':'none'}, 'W2': {'scope': 'full'}}}
    gate = VoiceJEV(Model([answer]), fallback_models=[])
    work, assignments = [], []
    plan = gate.visual_response('stone', DELIVERY, on_work=lambda *args: work.append(args),
                                on_assignment=lambda *args: assignments.append(args))
    assert plan.items[0].text == '你好。'
    assert work == [(answer['work_updates'], 'W1', '')]
    assert assignments == [({'V1': 'W1'}, {'W2': {'scope': 'full', 'remaining': ''}})]


def test_unspoken_coverage_does_not_erase_the_owner_of_a_followup():
    result, _ = run('split', entry('prepare', 'keep', work_updates={'W1': 'keep', 'W2': 'hold'},
        work_links={'I1': 'W1'}, work_target='', work_coverage={'W1': {'scope': 'partial', 'remaining': '查日期'}}),
        preparation(), delivery={**DELIVERY, 'interaction_origin': {'text': '匠石'}})
    assert result.work_updates == {'W1': 'keep', 'W2': 'hold'}
    assert result.work_links == {'I1': 'W1'} and result.work_coverage == {}
    assert result.stage_records[0].get('discarded_coverage')


def test_complete_followup_waiting_on_old_result_is_removed_from_listen_queue():
    first = entry('wait', 'keep', work_updates={'W1': 'keep', 'W2': 'hold'},
                  work_target='', work_links={'I1': 'W1'})
    result, _ = run('split', first, delivery=DELIVERY)
    assert result.route == 'background' and not result.pending_refs
    assert result.work_links == {'I1': 'W1'}
    assert result.stage_records[0]['normalization'] == 'complete_inputs_wait_on_work'


def test_complete_direct_revision_during_playback_updates_the_named_work():
    first = entry('wait', 'redirect', work_updates={'W4': 'revise'}, work_links={'I1': 'W4'},
                  work_target='W4', work_playback='stop', work_coverage={})
    received = []
    delivery = {'state': 'playing', 'slow_work': {'W4': {'问题':'向刚介绍的人问好'}},
                'interaction_origin': {'text': '匠石'}}
    result, _ = run('split', first, delivery=delivery, on_entry=received.append)
    assert not result.model_error and result.route == 'main' and not result.pending_refs
    assert result.stage_records[0]['normalization'] == 'complete_inputs_revise_work'
    assert result.work_links == {'I1':'W4'} and result.work_updates == {'W4':'revise'}
    assert received[0].work_target == 'W4' and received[0].process_refs == ('I1',)
    assert received[0].work_playback == 'stop' and received[0].control == 'redirect'
    for invalid in ({'work_target': 'W9'}, {'work_playback': 'continue'}, {'work_updates': {}}):
        received.clear()
        result, _ = run('split', {**first, **invalid}, delivery=delivery, on_entry=received.append)
        assert not received and result.model_error and not result.work_target
    delivery.pop('interaction_origin')
    result = VoiceJEV(Model([{**first, 'front': None}]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'source': 'voice', 'who': 'P1', 'text': '请解释一下'}], [], delivery)
    assert result.route == 'background' and not result.work_target and not result.work_playback


def test_speaking_without_explicit_coverage_for_each_old_goal_requires_review():
    first = entry('prepare', 'keep', work_updates={'W1': 'keep', 'W2': 'hold'},
                  work_target='', work_links={'I1': 'W1'}, work_coverage={})
    result, _ = run('split', first, preparation(route='self_reply', level=3, reply='你好。'),
                    delivery={**DELIVERY, 'interaction_origin': {'text': '匠石'}})
    assert not result.work_updates and not result.work_links
    assert '逐项' in result.stage_records[0]['work_error']


def test_revised_silence_can_be_closed_by_a_cited_delivered_segment():
    response = {'action': 'covered', 'keep_segments': [], 'receipt_refs': ['D1'], 'reason': '问候已向目标对象交付'}
    model = Model([response])
    seen = []
    decision = VoiceJEV(model, fallback_models=[]).review_remaining('stone', goal='向来客问候',
        remaining='还要问候来客', delivered=[{'text': '你好。', 'recipients': ['P2 来客']}],
        candidate=[], recipient='P1 委托人', on_request=seen.append)
    assert decision == response and seen == model.requests
    assert seen[0].purpose == 'voice_jev_work_review'
    material = json.loads(seen[0].input_text)
    assert material['已确认交付'] == {'D1': {'已播原话': '你好。', '交付对象': ['P2 来客']}}
    assert material['候选慢答'] == {}


@pytest.mark.parametrize('action,segments,refs,recipients,valid', [
    ('keep', [2], ['D1'], ['P2'], True),
    ('hold', [], [], [], True),
    ('keep', [2, 1], [], ['P2'], False),
    ('keep', [2, 2], [], ['P2'], False),
    ('keep', [3], [], ['P2'], False),
    ('keep', [], [], ['P2'], False),
    ('covered', [], [], ['P2'], False),
    ('covered', [1], ['D1'], ['P2'], False),
    ('covered', [], ['D2'], ['P2'], False),
    ('covered', [], ['D1'], [], False),
])
def test_remaining_review_never_invents_a_segment_or_playback_receipt(action, segments, refs, recipients, valid):
    answer = {'action': action, 'keep_segments': segments, 'receipt_refs': refs, 'reason': '回执和候选的依据'}
    result = VoiceJEV(Model([answer]), fallback_models=[]).review_remaining('stone', goal='问候并确认安排',
        remaining='确认见面时间', delivered=[{'text': '你好。', 'recipients': recipients}],
        candidate=['你好。', '我们明天见。'], recipient='来客')
    assert result == (answer if valid else None)


@pytest.mark.parametrize('action', ['keep', 'hold', 'covered'])
def test_start_without_completion_can_retain_new_content_but_cannot_settle(action):
    answer = {'action': action, 'keep_segments': [1] if action == 'keep' else [], 'receipt_refs': [],
              'reason': '之前仅开始播放，尚未确认整句'}
    model = Model([answer])
    decision = VoiceJEV(model, fallback_models=[]).review_remaining('stone', goal='核实见面时间',
        remaining='仅起播：我查一查。仍欠日期。', delivered=[], candidate=['明天见。'], recipient='来客')
    assert decision == (None if action == 'covered' else answer)
    assert json.loads(model.requests[0].input_text)['已确认交付'] == {}


def test_missing_gate_cannot_admit_unreviewed_replacement():
    assert VoiceJEV(None, fallback_models=[]).review_remaining('stone', goal='问候', remaining='问候',
        delivered=[], candidate=['你好。'], recipient='来客') is None


def test_waiter_receipt_review_keeps_unrelated_words_from_the_same_person():
    answers = {'K1': {'action': 'covered', 'receipt_refs': ['D1'], 'reason': '这句话问时间，日期已向本人说清'},
               'K2': {'action': 'recheck', 'receipt_refs': [], 'reason': '独立告别还没接到'}}
    observed = []
    gate = VoiceJEV(Model([answers]), fallback_models=[])
    result = gate.review_waiters('stone', goal='核实日期',
        delivered=[{'text': '我们是周五见的。', 'recipients': ['P1']}],
        waiters=[{'text': '想起哪天见过了吗？', 'recipient': 'P1'}, {'text': '我先睡了。', 'recipient': 'P1'}],
        on_request=observed.append)
    assert answers == result and len(observed) == 1
    material = json.loads(observed[0].input_text)
    assert list(material['要逐句核对的原话']) == ['K1', 'K2'] and list(material['已确认交付']) == ['D1']


@pytest.mark.parametrize('wrong', [
    {'K1': {'action':'covered', 'receipt_refs': [], 'reason':'未引用回执'}},
    {'K1': {'action':'covered', 'receipt_refs': ['D1'], 'reason':'只送到了另一人'}},
    {'K1': {'action':'covered', 'receipt_refs': ['D2'], 'reason':'虚构回执'}},
    {'K2': {'action':'recheck', 'receipt_refs': [], 'reason':'虚构追问'}},
    {},
])
def test_unverified_waiter_coverage_cannot_close_the_question(wrong):
    gate = VoiceJEV(Model([wrong]), fallback_models=[])
    assert gate.review_waiters('stone', goal='答日期',
        delivered=[{'text': '是周五。', 'recipients': ['P2']}],
        waiters=[{'text': '查到日期了吗？', 'recipient': 'P1'}]) is None



@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_retrying_a_mislinked_question_reads_the_full_original_and_actual_delivery(mode):
    from jshi.voice.jev_work import RECHECK_TASK
    original, delivered = '原来问的事' * 560 + '原话结尾', '已经播的答复' * 470 + '答复结尾'
    row = {'原话': original, '旧目标': '查询时间', '实际答复': [delivered], '重新判断原因': '谈的是别的事'}
    result, model = run(mode, entry('background', 'keep'), delivery={'state': 'completed',
        'field_handoff': {'仍需重新判断的原话': [row], 'writers': [{'阶段': '整理中'}]}})
    assert not result.model_error and len(model.requests) == 1
    request = model.requests[0]
    assert request.input_text.count(original) == request.input_text.count(delivered) == 1
    assert '【仍需重新判断的原话】' in request.input_text and RECHECK_TASK in request.system_extra
    assert '【写场交接记录】' in request.input_text
    if mode == 'decision':
        assert result.stage_records[0]['reason'] == 'waiter_recheck_requires_chat'



def test_revised_answer_can_deliver_progress_and_still_owe_the_result():
    answer = {'action': 'keep', 'keep_segments': [1], 'receipt_refs': ['D1'],
              'after_delivery_remaining': '核实上次见面的日期后告知本人', 'reason': '尚未查到，承诺查到后交代'}
    gate = VoiceJEV(Model([answer]), fallback_models=[])
    assert gate.review_remaining('stone', goal='问候并核实日期', remaining='还欠日期',
        candidate=['暂时还查不到，核实了告诉你。'], delivered=[{'text':'你好。','recipients':['P1']}],
        recipient='P1') == answer


def test_a_covered_verdict_cannot_also_promise_an_open_remainder():
    answer = {'action': 'covered', 'keep_segments': [], 'receipt_refs':['D1'],
              'after_delivery_remaining': '查日期', 'reason': '自相矛盾'}
    gate = VoiceJEV(Model([answer]), fallback_models=[])
    assert gate.review_remaining('stone', goal='问候并核实日期', remaining='还欠日期',
        candidate=[], delivered=[{'text':'你好。','recipients':['P1']}], recipient='P1') is None

@pytest.mark.parametrize('mode', ['combined', 'split'])
def test_uncovered_greeting_keeps_old_work_and_routes_once_to_main(mode):
    result, model = run(mode, entry(control='keep', work_updates=dict.fromkeys(CARDS, 'keep'),
        work_target='', work_links={}, work_updates_note=None, 写场交接记录=FIELD),
        preparation(route='self_reply', reply='记得，你叫小陈。'), delivery=DELIVERY)
    assert result.judged and result.route == 'main' and not result.model_error
    assert result.work_updates == dict.fromkeys(CARDS, 'keep') and not result.direct_reply
    assert sum(r.purpose in {'voice_jev','voice_jev_entry'} for r in model.requests) == 1

def test_unfinished_followup_rechecks_the_link_when_speech_continues():
    result, _ = run('split', entry('wait','keep',utterance_complete='incomplete',
        work_updates=dict.fromkeys(CARDS, 'keep'), work_target='', work_links={'I1':'W2'}),
        delivery=DELIVERY)
    assert result.pending_refs == ('I1',) and result.route == 'wait'
    assert not result.work_links and not result.stage_records[0].get('work_error')
    assert result.work_updates == dict.fromkeys(CARDS, 'keep')


@pytest.mark.parametrize(('state', 'expected'), [('queued', 'stop'), ('playing', 'pause'), ('paused', 'pause')])
def test_unfinished_interruption_keeps_playback_decision_despite_redundant_link(state, expected):
    result, _ = run('split', entry('wait', 'redirect', utterance_complete='incomplete',
        work_updates=dict.fromkeys(CARDS, 'keep'), work_target='', work_links={'I1':'W2'},
        work_playback='pause', work_coverage={}), delivery={**DELIVERY, 'state':state})
    assert not result.model_error and result.pending_refs == ('I1',)
    assert not result.work_links and result.work_playback == expected
    assert result.work_updates == dict.fromkeys(CARDS, 'keep')


def test_quick_confirmation_and_explicit_revision_do_not_stall_the_linked_request():
    first = entry('prepare','keep',work_updates={'W1':'revise','W2':'keep'},
        work_target='W1',work_links={'I1':'W1'},work_coverage={
            'W1':{'scope':'partial','remaining':'等对方回来才招呼'},'W2':{'scope':'none'}})
    result, _ = run('split', first, preparation(route='self_reply',reply='可以，等你回来。',level=3),
                    delivery={**DELIVERY,'interaction_origin':{'text':'匠石'}})
    assert result.route == 'main' and result.work_target == 'W1' and result.work_links == {'I1':'W1'}
    assert not result.work_coverage and not result.direct_reply and not result.model_error


def test_idle_participation_shorthand_only_applies_to_an_idle_floor():
    first = entry('prepare','keep',participation='idle')
    result, _ = run('split',first,delivery={'state':'completed'})
    assert result.judged and not result.model_error
    busy, _ = run('split',first,delivery={'state':'playing'})
    assert busy.model_error


def test_held_old_goals_do_not_block_independent_input_without_coverage():
    first = entry('prepare','keep',work_updates={'W1':'hold','W2':'hold'},work_target='',work_links={})
    result, _ = run('split',first,preparation(route='self_reply',reply='晚安。',level=3),delivery=DELIVERY)
    assert result.route=='main' and result.work_updates=={'W1':'hold','W2':'hold'}
    assert not result.direct_reply and not result.work_coverage and not result.model_error


def test_optional_speaker_evidence_is_checked_against_that_utterance():
    from jshi.voice.jev_serial import check_identity_citations
    data={'decision_reason':'已经在接话','items':[
        {'i':2,'person':'P1','certainty':'confirmed','why':'同帧发声','independent_basis':'1'},
        {'i':1,'person':'P1','certainty':'confirmed','why':'沿用上句','decision_reason':'又写了一次',
         'independent_basis':'1','score_override':True}]}
    check_identity_citations(data,[{'i':1},{'i':2,'speaker_evidence':['同期观察']}])
    assert data['items'][0]['person']=='P1' and data['items'][0]['independent_basis']==1
    assert data['items'][1]['person']=='unknown' and data['items'][1]['certainty']=='unknown'
    assert not {'independent_basis','score_override','decision_reason'}.intersection(data['items'][1])


def test_compact_direct_reply_uses_the_same_permission_and_scope():
    permit = {'allowed':True, 'scope':'general'}
    short = entry('prepare','keep',front='早上好。')
    short['items'][0]['why'] = '连续交谈' * 31
    batch = [{'n':1,'who':'P1','text':'哈喽，匠石。','source':'voice','at':1000,
              'candidates':[{'who':'P1','source':'scene'}]}]
    model = Model([short])
    gate = VoiceJEV(model, mode='split', fallback_models=[])
    result = gate.decide_batch('stone',batch,[],{'state':'completed','short_chat':permit,
                                'interaction_origin':{'text':'匠石'}})
    assert len(model.requests) == 1
    assert result.direct_reply == '早上好。' and result.route == 'self_reply'
    assert result.process_refs == ('I1',)
    unfamiliar = Model([dict(short,front='你好，P4。')])
    protected = VoiceJEV(unfamiliar,mode='split',fallback_models=[]).decide_batch(
        'stone',batch,[],{'state':'completed','short_chat':permit,'interaction_origin':{'text':'匠石'}})
    assert protected.route == 'main' and not protected.direct_reply and len(unfamiliar.requests) == 1
    ambiguous, ordinary = run('split',short,delivery={'state':'completed','short_chat':permit})
    assert not ambiguous.direct_reply and '把答语直接写成' not in ordinary.requests[0].system_extra
    ordinary_schema = json.loads(ordinary.requests[0].system_extra.split('JSON Schema：')[-1])
    assert ordinary_schema['properties']['items']['items']['properties']['why']['maxLength'] == 120
    assert json.loads(model.requests[0].system_extra.split('JSON Schema：')[-1])[
        'properties']['items']['items']['properties']['why']['maxLength'] == 160
    busy_model = Model([short, preparation()])
    busy = VoiceJEV(busy_model,mode='split',fallback_models=[])
    forbidden = busy.decide_batch('stone',batch,[],{'state':'playing','short_chat':permit})
    assert not forbidden.direct_reply
    assert '把答语直接写成' not in busy_model.requests[0].system_extra


@pytest.mark.parametrize('link,coverage,expected', [
    ('W1', {}, True),
    ('W7', {}, False),
    ('W1', {'W1':{'scope':'full'}, 'W2':{'scope':'none'}}, False),
])
def test_held_card_cannot_take_or_discharge_an_independent_question(link, coverage, expected):
    old = dict.fromkeys(CARDS, 'hold')
    first = entry('prepare','keep',work_updates=old,work_target='',work_links={'I1':link},
                  work_coverage=coverage)
    result, model = run('split', first, preparation(route='self_reply',reply='晚安。',level=3),delivery=DELIVERY)
    assert '把答语直接写成' not in model.requests[0].system_extra
    assert not result.direct_reply and not result.work_links
    if expected:
        assert result.judged and result.route == 'main' and result.process_refs == ('I1',)
        assert result.work_updates == old and not result.work_coverage
        assert result.stage_records[0]['normalization'] == 'held_links_returned_to_current_input'
    else:
        assert result.stage_records[0].get('work_error')


def test_visual_review_ungrounded_speak_still_delivers_valid_work_updates():
    answer = {
        'route': 'speak',
        'recipient': '核对',  # valid enum in 受话对象依据, but statement does not ask identity -> not grounded
        'expression': '你好呀，我是匠石。',
        'work_updates': {'W1': 'keep', 'W2': 'hold'},
        'work_target': '',
        'work_playback': 'stop',
    }
    gate = VoiceJEV(Model([answer]), fallback_models=[])
    seen = []
    plan = gate.visual_response(
        'stone',
        {**DELIVERY, 'playback_state': 'paused', '受话对象依据': {'F1': 'lux', '核对': 'P2'}},
        on_work=lambda *args: seen.append(args),
    )
    assert plan.mode == 'wait' and not plan.items
    assert seen == [(answer['work_updates'], '', 'stop')]
