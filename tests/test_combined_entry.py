"""Combined-only contract and the edge cases shared with the split entry."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from jshi.vision.config import VisionConfig
from jshi.voice.jev import VoiceJEV
from jshi.voice.jev_combined import entry_snapshot
from jshi.voice.speech_stream import SentenceFeed
from tests.test_jev_place_recall import judge, QUESTION, Stream
from tests.test_jev_split_modes import entry, run, Model

PERMISSION = {'allowed': True, 'scope': 'person', 'person_code': 'P1'}
GENERAL = {'allowed': True, 'scope': 'general'}
MAIN = {'route': 'main', 'level': 2}
DIRECT = {'route': 'self_reply', 'reply': '在。'}


def test_sparse_handoff_keeps_actual_input_for_recall_and_does_not_edit_split_material():
    field = {'环境场版本': 3, '本轮可引用材料': ['I1', 'D1'],
             '当前环境场': {'实时现场': {'人物': [{'在场': '同行'}]}, '未解疑问': {}},
             '待整理证据': [{'引用': 'D1', '线索': '门旁的人'}],
             '近半小时变化': {'变化': [{'内容': '更早看见的桌子'}]}, '历史经验': ['过往陈设'],
             '相关人物的以往经验': ['以往经历']}
    delivery = {'state': 'completed', '_situation_material': deepcopy(field)}
    result, model = run('combined', entry(preparation={**MAIN, 'recall_memory': True}), delivery=delivery)
    assert not result.model_error and result.main_prompt_hint == {
        'level': 2, 'needs': [], 'recall_memory': True, 'main_image': 'omit'}
    request, = model.requests
    assert request.purpose == 'voice_jev'
    assert all(part in request.input_text for part in ('门旁的人', '同行', 'D1'))
    assert not any(part in request.input_text for part in ('过往陈设', '以往经历', '更早看见的桌子'))
    schema = json.loads(request.system_extra.rsplit('JSON Schema：', 1)[1])
    assert schema['properties']['preparation']['anyOf'][0]['required'] == ['route']
    assert delivery['_situation_material'] == field
    _, split = run('split', entry(front=None), delivery=delivery)
    assert [r.purpose for r in split.requests] == ['voice_jev_entry', 'voice_jev_handoff']
    assert '过往陈设' in split.requests[0].input_text
    assert 'preparation' not in json.loads(split.requests[0].system_extra.rsplit('JSON Schema：', 1)[1])['properties']


def test_confirmed_agreement_is_lightweight_but_conflicts_keep_full_evidence():
    match = {'ref': 'I1', 'voice': {'pick': 'P1', 'score': .34, 'frame_observation': '向镜头问好'},
             'joint': {'state': 'agreement', 'confirmation': {'p': 'P1'}, 'voice': {'p': 'P1'}, 'mlp': {'p': 'P1'}},
             'candidates': [{'p': 'P1', 'source': 'voiceprint', 'similarity': .34}]}
    other = {**match, 'ref': 'I2', 'candidates': match['candidates'] + [{'p': 'P2', 'source': 'visual_presence'}]}
    snapshot = {'evidence': [match, other, {'ref': 'I3', 'same_as': 'I1'}], 'availability': {}}
    thin, full, shared = entry_snapshot(snapshot)['evidence']
    assert 'score' not in thin['voice'] and 'score' in match['voice']
    assert thin['joint']['confirmation'] == {'p': 'P1'} and thin['voice']['frame_observation'] == '向镜头问好'
    assert full == other and shared['same_as'] == 'I1'


@pytest.mark.parametrize('state,complete,seconds,expected', [
    ('idle', 'complete', 5, '我想想。'), ('idle', 'uncertain', 5, ''),
    ('playing', 'complete', 5, ''), ('idle', 'complete', 1, '')])
def test_combined_ack_needs_permission_and_does_not_lose_recall(state, complete, seconds, expected):
    delivery = {'state': state, 'waiting': {'allowed': True, 'levels': {
        'L2': {'expected_seconds': seconds, 'max_chars': 5, 'samples': 12}}}}
    plan = {**MAIN, 'recall_memory': True, 'recall_query': '上次的采购约定', 'waiting_reply': '我想想。'}
    result, model = run('combined', entry(utterance_complete=complete, preparation=plan), delivery=delivery)
    assert result.route == 'main' and result.waiting_reply == expected and not result.direct_reply
    assert result.main_prompt_hint['recall_query'] == '上次的采购约定'
    assert len(model.requests) == 1 and 'samples' not in model.requests[0].input_text


@pytest.mark.parametrize('field,expected', [
    ('自述确认（家，卧室）', 'self_reply'), ('自述确认（家，具体房间未命名）', 'main'),
    ('自述确认（家），视觉暂认（卧室）', 'main')])
def test_confirmed_room_distinct_from_home_and_tentative_room(field, expected):
    result, spoken, requests = judge(QUESTION, {**DIRECT, 'reply': '卧室。'}, mode='combined', place=field)
    assert result.route == expected and len(requests) == 1
    assert result.main_prompt_hint['recall_memory'] == (expected == 'main')
    assert not spoken  # This fixture has personal permission but no prior score confirmation.
    assert result.direct_reply == ('卧室。' if expected == 'self_reply' else '')


@pytest.mark.parametrize('enabled,can_forward', [(True, False), (False, True), (False, False)])
def test_combined_photo_delivery_and_main_photo_permission_are_independent(enabled, can_forward):
    model = Model([entry(preparation=DIRECT)])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    config = VisionConfig(jev_images=enabled, cognition_images=can_forward)
    gate.capability_process = SimpleNamespace(vision=SimpleNamespace(config=config))
    photo = {'kind': 'image', 'image_url': 'data:image/jpeg;base64,aW1hZ2U='}
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '能看清我的眼睛吗？'}], [],
        {'state': 'idle', 'short_chat': PERMISSION, 'envelope': {'parts': [photo]}})
    assert not result.model_error
    assert bool(model.requests[0].input_parts) == enabled
    assert 'base64' not in model.requests[0].input_text
    assert bool(result.direct_reply) == enabled
    assert result.main_prompt_hint['main_image'] == ('include' if can_forward else 'omit')


@pytest.mark.parametrize('applied', [False, True])
def test_visual_interruption_must_be_confirmed_before_direct_reply(applied):
    result, model = run('combined', entry(preparation=DIRECT),
        delivery={'state': 'playing', '_late_visual_playback': True, 'short_chat': PERMISSION},
        on_entry=lambda _: 1 if applied else None)
    assert not result.model_error and len(model.requests) == 1
    assert bool(result.direct_reply) == applied


def test_combined_can_stop_and_retain_a_silent_operation():
    received = []
    result, model = run('combined', entry(control='stop', preparation={**MAIN, 'waiting_reply': '嗯。'}),
                        on_entry=received.append)
    assert not result.model_error and len(model.requests) == 1
    assert len(received) == 1 and received[0].process_refs == ('I1',)
    assert result.silent_operation and result.main_prompt_hint['level'] == 1 and not result.waiting_reply


def test_combined_reuses_the_covered_answer_without_handoff():
    first = entry(control='keep', preparation=None, work_target='', work_links={'I1': 'W1'},
                  work_updates={'W1': 'keep'}, work_coverage={})
    result, model = run('combined', first, delivery={'state': 'thinking', 'slow_work': {'W1': {'问题': '请解释一下'}}})
    assert not result.model_error and result.work_links == {'I1': 'W1'} and len(model.requests) == 1
    assert any(r['stage'] == 'linked_answer' for r in result.stage_records)


@pytest.mark.parametrize('plan,spoken', [('在。', ['在。']), (DIRECT, ['在。']),
    ({**MAIN, 'waiting_reply': '我想想。'}, [])])
def test_only_top_level_combined_direct_reply_streams(plan, spoken):
    async def scenario():
        model = Stream([{'preparation': plan, **entry()}])
        gate = VoiceJEV(model, mode='combined', fallback_models=[])
        gate._sentence_feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
        found = []
        result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '匠石，在吗？'}], [],
            {'state': 'completed', 'short_chat': GENERAL}, on_spoken=found.append)
        assert not result.model_error and found == spoken and len(model.requests) == 1
        assert result.direct_reply == ''.join(spoken)
    asyncio.run(scenario())


@pytest.mark.parametrize('sent,text,route', [
    (True, '能看清我的眼睛吗？', 'self_reply'), (False, '能看清我的眼睛吗？', 'background'),
    (True, '我在哪？', 'main'), (False, '我在哪？', 'background')])
def test_voice_question_needs_actual_photo_or_other_address_evidence(sent, text, route):
    model = Stream([entry(preparation=DIRECT)])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    config = VisionConfig(jev_images=sent, cognition_images=True)
    gate.capability_process = SimpleNamespace(vision=SimpleNamespace(config=config))
    photo = {'kind': 'image', 'image_url': 'data:image/jpeg;base64,aW1hZ2U='}
    spoken = []
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': text, 'source': 'voice'}],
        [], {'state': 'idle', 'short_chat': PERMISSION, 'envelope': {'parts': [photo]}}, on_spoken=spoken.append)
    assert not result.model_error and not spoken
    assert result.route == route
    assert any(r.get('current_image') for r in result.stage_records) == sent


@pytest.mark.parametrize('plan', [
    {**DIRECT, 'waiting_reply': '我想想。'}, {**DIRECT, 'recall_memory': True},
    {**DIRECT, 'main_image': 'include'}, {**DIRECT, 'level': 1}, '无点名时不许抢播。'])
def test_conflicting_or_unauthorized_draft_cannot_stream(plan):
    model = Stream([{'preparation': plan, **entry()}])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '你还记得吗？'}], [],
        {'state': 'idle', 'short_chat': GENERAL}, on_spoken=pytest.fail)
    assert not result.direct_reply and not result.waiting_reply and result.route == 'main'


def test_stream_releases_valid_answer_before_the_rest_of_the_judgment():
    heard = []

    class Partial(Model):
        def generate_stream(self, request):
            yield '{"preparation":{"route":"self_reply","reply":"在。"'
            assert not heard
            yield '},'
            assert heard == ['在。']
            yield json.dumps(entry(), ensure_ascii=False)[1:]

    gate = VoiceJEV(Partial([]), mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '匠石，在吗？'}], [],
        {'state': 'idle', 'short_chat': GENERAL}, on_spoken=heard.append)
    assert result.direct_reply == '在。' and heard == ['在。']


def test_photo_metadata_alone_is_not_a_current_description():
    from jshi.models.prompt import build_system
    _, model = run('combined', delivery={'state': 'idle', 'envelope': {
        'visual_field': {'最新采样时间': '2026-12-30T12:22:33+08:00'}}})
    prompt = build_system(model.requests[0])
    assert '视觉采样及快慢看记录' in prompt and '请求未附画面像素' in prompt


def test_unconfirmed_speaker_position_is_not_a_fast_visual_fact():
    result, spoken, _ = judge('匠石，我在哪？', DIRECT, mode='combined')
    assert not spoken and result.route == 'main' and result.main_prompt_hint['recall_memory']
    result, _, _ = judge('我的钥匙在哪里？', DIRECT, mode='combined')
    assert result.direct_reply == DIRECT['reply']


@pytest.mark.parametrize('route', ['wait', 'background', 'prepare'])
def test_combined_abstention_keeps_decision_without_using_candidate_identity(route):
    row = {'i': 1, 'person': 'P1', 'certainty': 'unknown', 'why': '只有候选，缺少本句声纹'}
    data = entry(route=route, control='keep', items=[row], preparation=MAIN if route == 'prepare' else None,
                 utterance_complete='incomplete' if route == 'wait' else 'complete')
    result, _ = run('combined', data)
    assert not result.model_error and result.route == ('main' if route == 'prepare' else route)
    assert result.items[0].speaker_pick == 'unknown' and result.items[0].speaker_level == '不确定'
    assert result.stage_records[0]['abstained_speakers'] == [1]
    assert json.loads(result.model_raw)['items'][0] == row
    split, _ = run('split', {k: v for k, v in data.items() if k != 'preparation'})
    assert split.model_error


def test_abstention_cannot_grant_personal_speech_permission():
    row = {'i': 1, 'person': 'P1', 'certainty': 'unknown', 'why': '只有候选，缺少本句声纹'}
    result, _ = run('combined', entry(items=[row], preparation=DIRECT),
                    delivery={'state': 'idle', 'short_chat': PERMISSION})
    assert result.route == 'main' and not result.direct_reply and not result.waiting_reply


@pytest.mark.parametrize('overrides,required', [({}, True), ({'recall_memory': False}, False),
                                                ({'recall_query': '  '}, False)])
def test_combined_main_query_without_flag_and_explicit_opt_out(overrides, required):
    plan = {**MAIN, 'recall_query': '上次的采购约定', **overrides}
    result, _ = run('combined', entry(preparation=plan))
    assert not result.model_error and result.main_prompt_hint['recall_memory'] is required
    assert ('recall_query' in result.main_prompt_hint) is required


@pytest.mark.parametrize('extra,allow', [
    ({}, False),
    ({'joint_evidence': {'confirmation': {'p': 'P1'}, 'confirmation_conflict': True}}, False),
    ({'joint_evidence': {'confirmation': {'p': 'P1'}}}, True),
    ({'speaker': {'method': 'user_selected'}, 'source': 'web_text'}, True),
])
def test_personal_reply_needs_independent_identity_before_streaming(extra, allow):
    item = {'i': 1, 'person': 'P1', 'certainty': 'unknown', 'why': '只有候选'}
    model = Stream([{'preparation': DIRECT, **entry(control='keep', items=[item])}])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    heard = []
    row = {'n': 1, 'source': 'voice', 'who': 'P1', 'text': '匠石，在吗？', **extra}
    result = gate.decide_batch('stone', [row], [], {'state': 'idle', 'short_chat': PERMISSION},
                               on_spoken=heard.append)
    assert not result.model_error
    assert heard == (['在。'] if allow else [])
    assert bool(result.direct_reply) == allow


@pytest.mark.parametrize('mode', ['combined', 'split'])
def test_bad_json_gets_one_corrective_retry_only_in_combined(mode):
    from jshi.models import ModelResponse

    class Broken(Model):
        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(text='{"reply":"不可回传的旧草稿', model='fixture')

    model = Broken([])
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '匠石，在吗？', 'source': 'voice'}],
                               [], {'state': 'idle', 'short_chat': GENERAL})
    assert result.model_error and not result.direct_reply and not result.waiting_reply
    first, retry = model.requests
    assert first.input_text == retry.input_text and '不可回传' not in retry.system_extra + retry.input_text
    correction = '上次输出未通过校验（JSON 对象未能解析。每个字段只写一次，简短填写理由，检查引号和括号）。请依据原材料重新判断，只返回符合下方 Schema 的完整 JSON 对象。'
    if mode == 'combined':
        assert retry.system_extra == first.system_extra.replace('\nJSON Schema：', '\n' + correction + '\nJSON Schema：')
    else:
        assert retry.system_extra == first.system_extra


@pytest.mark.parametrize('prefix,expected', [
    ('', True), ('  \n', True), ('```json\n', True), ('```\n', True),
    ('以下是我的草稿\n', False), ('草稿' * 2000 + '\n```json\n', False),
])
def test_combined_only_streams_from_a_clean_json_start(prefix, expected):
    from jshi.voice.speech_stream import consume_spoken
    pieces = [prefix[:2], prefix[2:], '{"preparation":', '{"route":"self_reply","reply":"在。"},']
    heard = []
    raw = consume_spoken(pieces, heard.append, combined_compact=False)
    assert heard == (['在。'] if expected else [])
    assert raw == ''.join(pieces)


def test_explanatory_prefix_waits_for_the_final_verdict_and_can_still_retry():
    class Draft(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            yield '草稿\n{"preparation":{"route":"self_reply","reply":"在。"},'
            if len(self.requests) == 2:
                yield json.dumps(entry(control='keep'), ensure_ascii=False)[1:]

    model = Draft([])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'source': 'voice', 'text': '匠石，在吗？'}], [],
        {'state': 'idle', 'short_chat': GENERAL}, on_spoken=pytest.fail)
    assert len(model.requests) == 2
    assert not result.model_error and result.direct_reply == '在。'
