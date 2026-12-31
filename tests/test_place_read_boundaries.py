"""A remembered room, a card and an independent observation have different scopes."""
from copy import deepcopy
from dataclasses import replace
from time import time
from types import SimpleNamespace

import pytest

from jshi.situation.place_read import sight_scope
from jshi.subject.process import AssembledCurrentState
from jshi.subject.situation import situation_material
from jshi.subject.turn_prompt import TurnPromptMixin
from jshi.vision.store import VisionStore
from jshi.voice.jev import VoiceJEV
from jshi.voice.situation import Evidence, Reading, read
from tests.test_jev_split_modes import Model, entry, main_preparation


def scene():
    t = time()
    return {'session_id': 'visit', 'fields': {}, 'view_limit': 2000, 'field_state': {
        'facts': {'F1': {'id': 3, 'kind': '所在与所见', 'owner': '红吊灯房',
                         'text': '卡片里有黄葫芦', 'captured': t, 'gap': ''}},
        'pending': [{'来源': '慢看', '涉及': '所处环境', '采集': t, '线索': '旧水壶'}],
        'version': 11, 'period': {'变化': {'H1': {'变化': '旧彩灯'}}},
        'stated_place': '橱柜之家', 'stated_room': '红吊灯房',
        'experience': [{'档案类型': '人物', '称呼': '晓明'},
                       {'档案类型': '地点', '称呼': '红吊灯房', '经验条目': [{'内容': '灯下有地图'}]}],
        'current_view': [{'frame': 'frame-B', 'source': '慢看', 'captured': t, 'text': '浅木门', 'independent': True}],
        'earlier_views': [{'frame': 'frame-A', 'source': '慢看', 'captured': t-2, 'text': '窗前书桌', 'independent': True}],
    }}


def state(snap, words):
    return AssembledCurrentState(words, SimpleNamespace(subject_id='stone'), (), None, (), (),
                                 situation_snapshot=snap, visual_snapshot={
                                     'frame': 'frame-B', 'place_scope_id': 'place1',
                                     'environment_experience': {'status': 'consistent'},
                                     'previous_place_candidate': 'place2'})


def test_legacy_place_and_candidate_only_read_in_legacy_mode():
    calls = []

    def lookup(subject, scope, key, **kwargs):
        calls.append((scope, key))
        return [{'content': f'反思旧档{key}'}]

    process = SimpleNamespace(reflection_memory=SimpleNamespace(situation_experiences=lookup))
    snap = scene()
    snap.update(process_id='journey1', fields={'话题': {'session_id': 'visit'}})
    current = state(snap, '上次在这里看到了什么？')
    result = situation_material(process, current)
    assert calls == [('journey', 'journey1')]
    assert '反思旧档journey1' in result and '灯下有地图' in result
    del snap['field_state']
    result = situation_material(process, current)
    assert '反思旧档place1' in result and '反思旧档place2' in result


def reading(snap, words):
    refs = {'I1': Evidence('question', time(), text=words),
            'V1': Evidence('capture', time(), visual=True, related=('frame-B',))}
    return Reading(None, 'stone', 'visit', snap, refs, None, {}, (),
                   place_experiences=({'以往经验': '旧反思档'},)).material(four_sections=True)


def test_jev_skips_legacy_place_lookup_when_the_native_field_exists():
    calls = []

    def lookup(subject, scope, key, **kwargs):
        calls.append((scope, key))
        return [{'content': '旧反思地点'}]

    snapshot = {**scene(), 'context': {}}
    process = SimpleNamespace(situation=SimpleNamespace(current=lambda *a, **kw: snapshot),
                              reflection_memory=SimpleNamespace(situation_experiences=lookup))
    refs = {'V1': Evidence('capture', time(), place='place1', visual=True, related=('frame-B',))}
    native = read(process, 'stone', 'visit', refs)
    assert not native.place_experiences and not calls
    del snapshot['field_state']
    legacy = read(process, 'stone', 'visit', refs)
    assert legacy.place_experiences and calls == [('place', 'place1')]


@pytest.mark.parametrize('words, mode', [
    ('那你现在看到了吗？', 'current'),
    ('现在还能看见红灯吗？', 'current'),
    ('你眼前有什么？', 'current'),
    ('房间里有红灯吗？', 'current'),
    ('我看到这是我家的另一个房间。', ''),
    ('你看到我以后提醒我打电话。', ''),
    ('我看见你了，你看见我了吗？', 'current'),
    ('看下我手里拿着什么', 'current'),
    ('那你能看见红灯不？', 'current'),
    ('下次你看到我，就提醒我拿灯。', ''),
    ('你刚才看到什么？', 'recent'),
    ('刚才在这间见过什么？', 'recent'),
    ('刚才转过来之前你看到了什么？', 'recent'),
    ('这个房间里你现在看到了什么？', 'current'),
    ('我家的红灯以前在哪间？', ''),
    ('原来这个房间里有什么，现在又看到了什么？', 'mixed'),
    ('你还记得昨天在这里看到了什么吗？', ''),
    ('这是哪里？', ''),
    ('你是谁创建的？', ''),
])
def test_scope(words, mode):
    assert sight_scope(words) == mode


def test_both_readers_hide_history_but_preserve_current_and_other_domains():
    snap = scene()
    original = deepcopy(snap)
    process = SimpleNamespace()
    for words, allowed, withheld in [
        ('那你现在看到了吗？', ['浅木门', '晓明'], ['窗前书桌', '红吊灯房', '橱柜之家', '灯下有地图']),
        ('刚才看到了什么？', ['窗前书桌', '晓明'], ['浅木门', '红吊灯房']),
        ('上次和现在分别看到了什么？', ['浅木门', '灯下有地图', '晓明'], []),
    ]:
        for material in [situation_material(process, state(snap, words)), str(reading(snap, words))]:
            assert all(word in material for word in allowed)
            assert not any(word in material for word in [*withheld, '旧反思档', '旧彩灯', '黄葫芦', '旧水壶', 'frame-B'])
    assert snap == original
    snap['visual_anchor'] = 'newer-frame'
    for material in [situation_material(process, state(snap, '你现在看到什么？')),
                     str(reading(snap, '你现在看到什么？'))]:
        assert '浅木门' not in material
        assert '暂无可核对' in material
    snap['visual_anchor'] = 'frame-A'
    for material in [situation_material(process, state(snap, '你现在看到什么？')),
                     str(reading(snap, '你现在看到什么？'))]:
        assert '浅木门' not in material and '窗前书桌' in material


def test_split_handoff_does_not_restore_old_observation():
    query = '匠石，现在看到了吗？'
    field = reading(scene(), query)
    old = {'慢看结果': '历史灰帘', '较早采样的快看结果': '过去的柜子',
           '快看结果': '错配的窗帘', '背景依据': {'范围': '包含本次最新采样'},
           '待判断的视觉线索': {'观察': '错误的架子'},
           '此前的视觉观察': {'描述': '之前的灯'}, '最新本地检测': {'检出人数': 1}}
    model = Model([entry(front=None), main_preparation()])
    decision = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'who': 'P1', 'text': query, 'candidates': [{'who': 'P1'}]}], [],
        {'_situation_material': field, 'envelope': {'visual_field': old}})
    assert decision.judged and len(model.requests) == 2
    for request in model.requests:
        assert '浅木门' in request.input_text and '检出人数' in request.input_text
        assert not any(word in request.input_text for word in (
            '历史灰帘', '过去的柜子', '之前的灯', '红吊灯房', '错配的窗帘', '错误的架子'))


def test_hidden_pending_observation_is_not_a_feedback_reference():
    snap = scene()
    snap['field_feedback_version'] = 11
    snap['field_state']['pending'][0]['引用'] = 'D1'
    snap['field_state']['pending_refs'] = {'D1': {'frames': ['frame-A']}}
    refs = {'I1': Evidence('question', time(), text='现在看到什么？'),
            'D1': Evidence('older', time(), visual=True, related=('frame-A',))}
    raw = deepcopy(snap['field_state'])
    field = Reading(None, 'stone', 'visit', snap, refs, None, {}, ()).material(four_sections=True)
    assert field['本轮可引用材料'] == ['I1']
    assert 'D1' not in situation_material(SimpleNamespace(), state(snap, '现在看到什么？'))
    assert snap['field_state']['pending_refs'] == {}
    assert snap['field_state']['pending'] == raw['pending']


def test_main_visual_description_must_match_exact_sample():
    process = SimpleNamespace(vision=SimpleNamespace(field_organizer=True, store=VisionStore,
                                                    config=SimpleNamespace(face_enabled=False)))
    current = replace(state(scene(), '现在看到什么？'), input_parts=(
        {'kind': 'image', 'reference': 'frame-A', 'handoff_at': 1},
        {'kind': 'image', 'reference': 'frame-B', 'handoff_at': 2}))
    stamp = time()
    visual = {'frame': 'frame-B', 'captured': stamp, 'described_at': stamp, 'description': '木门',
              'field': {'scene_account': '窗前红灯', 'scene_since': stamp-1, 'independent_view': True}, 'detections': [],
              'analysis': [{'module': 'fixed_room', 'result': {'place': '地图房'}}],
              'environment_experience': {'status': 'candidate', 'place': '窗帘房'}}
    for source in ('frame-A', 'frame-B'):
        material = TurnPromptMixin._visual_material(process, current, dict(visual, description_frame=source),
                                                    'stone', current.input_text, None, {}, False)
        assert ('木门' in material.transport_context) == (source == 'frame-B')
        assert not any(term in material.transport_context for term in ('窗前红灯', '地图房', '窗帘房'))
        assert material.input_parts == current.input_parts[1:]

    material = TurnPromptMixin._visual_material(process, current, dict(visual, description_frame='frame-B'),
                                                'stone', current.input_text, None, {}, False,
                                                visual_anchor='frame-C')
    assert '木门' not in material.transport_context
    assert not material.input_parts and material.visual_snapshot is None

    current = replace(current, input_items=({'parts': current.input_parts},))
    material = TurnPromptMixin._visual_material(process, current, None, 'stone', current.input_text,
                                                None, {}, False, visual_anchor='frame-B')
    assert material.input_parts == material.input_items[0]['parts'] == current.input_parts[1:]


@pytest.mark.parametrize('legacy', [{'status':'unknown'}, {'status':'candidate', 'place':'旧房间'}])
def test_single_place_authority_keeps_the_camera_observation(monkeypatch, legacy):
    monkeypatch.setattr('jshi.vision.scene.scene_history', lambda *args: [])
    process = SimpleNamespace(vision=SimpleNamespace(store=VisionStore,
                              config=SimpleNamespace(face_enabled=False, cognition_images=False)))
    current = replace(state(scene(), '这里是哪里？'), input_items=({'source':'audio', 'text':'这里是哪里？'},))
    stamp = time()
    visual = dict(frame='frame-B', captured=stamp, described_at=stamp, description_frame='frame-B',
                  description='窗边有白色风扇', detections=[], environment_experience=legacy,
                  analysis=[{'module':'fixed_room', 'result':{'place':'旧房间'}}])
    profile = SimpleNamespace(scene_view=2, main_image='omit')
    def render(turn):
        return TurnPromptMixin._visual_material(process, turn, visual, 'stone', turn.input_text, profile, {}, False)
    out = render(current)
    body = situation_material(process, out) + out.transport_context
    assert '橱柜之家' in body and '窗边有白色风扇' in body
    assert not out.current_place_note and '旧房间' not in body and '本帧没有辨认出地点' not in body
    assert visual['environment_experience'] == legacy and visual['analysis']
    fallback = render(replace(current, situation_snapshot=None))
    assert '地点判断' in fallback.current_place_note
