"""Historical frames remain addressable when a remembered episode spans several views."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.assembly.port import AssemblyFragment
from jshi.models.base import ModelResponse, ResponseItem, ResponsePlan
from jshi.vision.recall import focus_match
from jshi.vision.service import VisionService
from tests.test_vision import Detector, Model, process, snapshot, store


def memory(name, sources):
    return AssemblyFragment(source='memory', id='memory:'+name, kind='fact',
                            content=name, source_ids=tuple(sources))


@pytest.mark.parametrize(('level', 'count', 'chars'), [(1, 4, 120), (2, 2, 72), (3, 1, 36)])
def test_earlier_focus_is_recalled_across_experiences(store, process, level, count, chars):
    frames = []
    colors = ['red', 'green', 'blue', 'yellow', 'gray', 'black']
    for index, color in enumerate(colors):
        description = ('有人指着书页' if index == 0 else '其余画面') + '。' * 200
        shot = snapshot(store, color, 1_700_000_000 + index, description)
        store.bind('stone', str(index), shot['id'])
        frames.append(shot['frame'])
        if index == 0:
            assert store.save_focus('stone', shot['id'], '编号', [0, 0, .5, .5], '0')
    cfg = replace(store.config, cognition_images=True, recall_photo_limit=4)
    process.vision = SimpleNamespace(store=store, config=cfg)
    state = replace(process.assemble_current_state('stone', '那一页的编号是什么'),
                    prompt_level=level, fragments=(memory('看书', ['0','1','2','3','4']), memory('离场', ['5'])))
    refs = {}
    result = process._recall_media(state, refs)
    views = [p['reference'] for p in result.input_parts if p['role'] == 'memory_overview']
    assert len(views) == count
    assert views[0] == frames[0]
    assert [p['reference'] for p in result.input_parts if p['role'] == 'memory_crop'] == [frames[0]]
    assert refs['R1'] == frames[0]
    if count > 1:
        assert views[1] == frames[5]
    notes = '\n'.join(f.content for f in result.fragments)
    assert '。' * chars not in notes
    assert len(refs) == min(count * 2, len(frames))
    for i, frame in enumerate(views, start=1):
        assert refs[f'R{i}'] == frame
    for i in range(count + 1, len(refs) + 1):
        assert f'R{i}，' in notes and '仅文字索引' in notes


def test_shared_frame_only_described_and_attached_once(store, process):
    shot = snapshot(store, description='老人指向桌边的花瓶')
    store.bind('stone','same',shot['id'])
    process.vision = SimpleNamespace(store=store, config=replace(store.config, cognition_images=True))
    state = replace(process.assemble_current_state('stone','花瓶'),
                    fragments=(memory('第一段',['same']), memory('第二段',['same'])))
    refs = {}
    result = process._recall_media(state, refs)
    assert refs == {'R1': shot['frame']}
    assert len(result.input_parts) == 1
    assert '老人指向桌边的花瓶' in result.fragments[0].content
    assert '关联图片1（R1）' in result.fragments[1].content
    assert '老人指向桌边的花瓶' not in result.fragments[1].content


def test_unrelated_detail_does_not_expand_a_single_saved_crop():
    targets = [('毛衣颜色', [0, 0, .5, .5])]
    assert focus_match(targets, '看清桌子的颜色') is None
    assert focus_match(targets, '毛衣是什么颜色？') == targets[0]
    assert focus_match(targets * 2, '毛衣颜色') is None


def test_unresolved_history_action_never_opens_live_pixels(store, process):
    snapshot(store)
    service = VisionService(store, store.config, Model(), Detector())
    try:
        assert not service.request_action('stone','回看照片 R1：谁在那里')
        assert service.action_future is None
        assert '未能解析' in store.errors('stone')[0]['message']
        process.vision = service
        action = ResponseItem(channel='embodied', text='回看照片 R1：谁在那里')
        process.cognition = SimpleNamespace(generate=lambda request:
            ModelResponse(model='test', response_plan=ResponsePlan('respond', items=(action,))))
        current = process.assemble_current_state('stone','再看看那张照片')
        response = process._cognize_once(current, (), activity_id='missing-reference')
        assert not response.response_plan.items
        assert '本轮没有对应' in store.errors('stone')[0]['message']
        assert service.action_future is None
    finally:
        service.close()


def test_actual_request_can_address_an_indexed_frame_without_sending_its_pixels(store, process):
    import json
    from jshi.models.base import _chat_payload

    past = snapshot(store, 'red', 1_700_000_000, '打开的书页' + '后续细节' * 600)
    latest = snapshot(store, 'blue', 1_700_000_006, '正在合书')
    store.bind('stone', 'earlier', past['id'])
    store.bind('stone', 'later', latest['id'])
    process.vision = SimpleNamespace(store=store, config=replace(store.config, cognition_images=True))
    actions = (ResponseItem(channel='embodied', text='回看照片 R2：另一帧里有什么？'),
               ResponseItem(channel='embodied', text='回看照片 R9：谁在那里？'))
    requests = []
    def generate(request):
        requests.append(request)
        return ModelResponse(model='test', response_plan=ResponsePlan('respond', items=actions))
    process.cognition = SimpleNamespace(generate=generate)
    state = replace(process.assemble_current_state('stone','那时打开的书页上有什么'),
                    prompt_level=3, fragments=(memory('看书',['earlier','later']),))
    response = process._cognize_once(state, (), activity_id='index-recall')
    assert [item.text for item in response.response_plan.items] == [
        f'回看照片 {latest["frame"]}：另一帧里有什么？']
    content = json.loads(_chat_payload('test', requests[0]))['messages'][1]['content']
    assert sum(block['type']=='image_url' for block in content) == 1
    text = '\n'.join(block['text'] for block in content if block['type']=='text')
    assert '打开的书页' in text and 'R2' in text and '仅文字索引' in text
    assert '后续细节' * 12 not in text
    assert past['frame'] not in text and latest['frame'] not in text


def test_followup_after_several_photos_resolves_only_a_unique_focal_target(store, process):
    first, second = snapshot(store), snapshot(store, 'blue')
    assert store.save_focus('stone', first['id'], '封面编号', [0, 0, .5, .5], 'first')
    cfg = replace(store.config, cognition_images=True)
    process.vision = SimpleNamespace(store=store, config=cfg)
    state = replace(process.assemble_current_state('stone','那张照片的封面编号呢'), media_context='camera')
    key = ('stone', 'camera', getattr(state.speaker, 'object_id', ''))
    views = [dict(kind='image', role='memory_overview', reference=shot['frame'], time_label='昨天', label=f'图片{i}')
             for i, shot in enumerate((first, second), 1)]
    process._main_images.remember_recall(key, views)
    refs = {}
    selected = process._recall_media(state, refs)
    assert [part['role'] for part in selected.input_parts] == ['memory_overview', 'memory_crop']
    assert refs == {'R1': first['frame']}
    assert store.save_focus('stone', second['id'], '封面编号', [0, 0, .5, .5], 'second')
    assert not process._recall_media(state).input_parts


def test_equally_plausible_historical_crops_are_left_for_disambiguation(store, process):
    shots = (snapshot(store, 'red', description='甲的证件'), snapshot(store, 'blue', description='乙的证件'))
    for index, shot in enumerate(shots):
        assert store.save_focus('stone', shot['id'], '编号', [0, 0, .5, .5], str(index))
    process.vision = SimpleNamespace(store=store, config=replace(store.config, cognition_images=True))
    state = replace(process.assemble_current_state('stone','当时的编号呢'),
                    fragments=(memory('两个证件', ['0', '1']),))
    assert [p['role'] for p in process._recall_media(state).input_parts] == ['memory_overview'] * 2
