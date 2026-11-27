import base64
from dataclasses import replace
from io import BytesIO
from time import time
from types import SimpleNamespace

import pytest

pytest.importorskip('PIL')
from PIL import Image

from jshi.models.base import ImageInputUnsupported, ModelResponse, ResponseItem, ResponsePlan
from jshi.vision import VisionConfig, VisionStore, VisionService
from tests.test_voice import process


def observe(store, color='red', seconds_ago=0):
    buf = BytesIO()
    Image.new('RGB', (1200, 800), color).save(buf, 'JPEG')
    frame = store.add_frame('stone', buf.getvalue(), time() - seconds_ago)
    return store.publish('stone', frame, '桌上有书')


def test_rejected_focus_is_released_but_another_exposure_keeps_its_view(tmp_path):
    store = VisionStore(tmp_path, VisionConfig(retention_seconds=1))
    snap = observe(store, seconds_ago=30)
    box = [0., 0., .5, .5]
    for source in ('a', 'b'):
        store.record_main_images('stone', [source], [snap['frame']])
        assert store.save_focus('stone', snap['id'], '袖口', box, source)
    assert store.save_focus('stone', snap['id'], '只属于 a 的衣领', [0., .5, 1., 1.], 'a')
    observe(store, 'blue')
    for source in ('a', 'b'):
        associated = store.associated('stone', [source])
        store.record_delivery('stone', {'segment': associated}, {}, segment_sources={'segment': [source]})
        store.cleanup()
        expected = [('袖口', box)] if source == 'a' else []
        assert store.focus_targets('stone', snap['frame']) == expected
        assert not store.associated_many('stone', [([source], '')], images_only=True)[0]


def test_reclaimed_source_cannot_create_new_detail_and_retry_keeps_existing_one(tmp_path):
    store = VisionStore(tmp_path, VisionConfig(retention_seconds=1))
    snap = observe(store, seconds_ago=30)
    box = [0., 0., .5, .5]
    assert store.save_focus('stone', snap['id'], '袖口', box, 'a')
    observe(store, 'blue')
    store.cleanup()
    with pytest.raises(KeyError):
        store.focus_detail('stone', snap['frame'], box)
    assert not store.save_focus('stone', snap['id'], '衣领', box, 'a')
    assert store.save_focus('stone', snap['id'], '袖口', box, 'a')
    with Image.open(BytesIO(store.memory_view('stone', snap['frame'], '袖口', box))) as im:
        assert im.size == (600, 400)


@pytest.mark.parametrize('case', ['normal', 'repeated', 'already_spoken', 'invalid', 'fallback'])
def test_inspection_reaches_model_once_and_preserves_spoken_delivery(tmp_path, process, case):
    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    snap = observe(store)
    process.vision = SimpleNamespace(store=store, config=store.config)
    current = replace(process.assemble_current_state('stone', '看看左上角的封面'), visual_snapshot=snap,
                      main_image='include', media_context='camera', media_source_ids=('turn',))
    requests, spoken = [], []

    class Cognition:
        def generate_stream(self, request, on_reply):
            requests.append(request)
            has_image = any(part.get('kind') == 'image' for part in request.input_parts)
            if len(requests) == 1 or case == 'repeated':
                if case == 'already_spoken':
                    on_reply('已经开口')
                target = '细看视觉焦点 0 0 .5 .5 封面' if case != 'invalid' else '细看视觉焦点 -1 0 .5 .5 封面'
                return ModelResponse('test', response_plan=ResponsePlan('respond', items=(ResponseItem('embodied', target),)))
            if case == 'fallback' and has_image:
                raise ImageInputUnsupported('no images')
            on_reply('看到了' if has_image else '只收到文字')
            return ModelResponse('test', text='完成')

    process.cognition = Cognition()
    process._cognize_once(current, (), activity_id='inspect', on_reply=spoken.append)
    if case == 'already_spoken':
        assert spoken == ['已经开口']
        assert len(requests) == 1
        return
    assert len(requests) == (3 if case == 'fallback' else 2)
    parts = requests[1].input_parts
    assert requests[1].input_text == current.input_text
    if case == 'invalid':
        assert '未取得局部' in parts[-1]['text']
    else:
        images = [p for p in parts if p.get('kind') == 'image']
        assert [p['role'] for p in images] == ['current', 'focus_detail']
        with Image.open(BytesIO(base64.b64decode(images[-1]['image_url'].split(',')[1]))) as im:
            assert im.size == (600, 400)
    assert spoken == ([] if case == 'repeated' else ['只收到文字' if case == 'fallback' else '看到了'])


def test_quota_prefers_overview_and_rejection_releases_space(tmp_path):
    store = VisionStore(tmp_path, VisionConfig())
    snap = observe(store)
    full = store.memory_view('stone', snap['frame'])
    store.config = replace(store.config, memory_bytes=len(full))
    assert not store.save_focus('stone', snap['id'], '袖口', [0., 0., .5, .5], 'turn')
    assert store.focus_targets('stone', snap['frame']) == []
    assert store.associated_many('stone', [(['turn'], '')], images_only=True)[0]
    other = observe(store, 'blue')
    assert not store.bind('stone', 'before', other['id'], photo_candidate=True)
    store.record_delivery('stone', {'s': [snap]}, {}, finished=False)
    assert store.associated_many('stone', [(['turn'], '')], images_only=True)[0]
    store.record_delivery('stone', {'s': [snap]}, {}, finished=True)
    assert store.bind('stone', 'after', other['id'], photo_candidate=True)


@pytest.mark.parametrize(('view', 'chosen_frame', 'color_channel'), [('前图 V1', 0, 1), ('前图 V2', 1, 2), ('前帧焦点', 1, 2)])
def test_recent_focus_uses_selected_frame_and_original_pixels(tmp_path, process, request, view, chosen_frame, color_channel):
    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    older = observe(store, 'green', 12)
    anchor = observe(store, 'blue', 5)
    current_snap = observe(store)
    process.vision = VisionService(store, store.config)
    request.addfinalizer(process.vision.close)
    prior_inputs = tuple({'kind':'image', 'reference':snap['frame'], 'role':'recent',
                          'label':label, 'focus_anchor':chosen}
                         for snap,label,chosen in ((older,'过程图',False), (anchor,'焦点参照图',True)))
    current = replace(process.assemble_current_state('stone', '看一下刚才的颜色'), visual_snapshot=current_snap,
                      input_parts=prior_inputs, main_image='include', media_context='camera', media_source_ids=('turn',))
    requests = []

    class Cognition:
        def generate(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse('test', response_plan=ResponsePlan('respond',
                    items=(ResponseItem('embodied', f'细看{view} 0 0 .5 .5 袖口'),)))
            return ModelResponse('test', response_plan=ResponsePlan('respond',
                items=(ResponseItem('embodied', f'保留{view} 0 0 .5 .5 袖口'),)))

    process.cognition = Cognition()
    response = process._cognize_once(current, (), activity_id='inspect-prior')
    process._apply_visual_associations('stone', current, response)
    frames = (older['frame'], anchor['frame'])
    assert response.metadata['presented_prior_frames'] == {'V1': frames[0], 'V2': frames[1]}
    assert all(requests[0].input_parts[i+1]['label'].startswith(f'V{i+1}') for i in range(2))
    assert store.focus_targets('stone', frames[chosen_frame])
    assert not store.focus_targets('stone', frames[1-chosen_frame])
    assert len(requests) == 2
    image = next(part for part in requests[1].input_parts if part.get('role') == 'focus_detail')
    with Image.open(BytesIO(base64.b64decode(image['image_url'].split(',')[1]))) as im:
        assert im.size == (600, 400)
        assert im.getpixel((1, 1))[color_channel] > 110


def test_cancelled_inspection_does_not_start_another_request(tmp_path, process):
    from jshi.subject.cancellation import generation_scope, TurnCancelled

    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    snap = observe(store)
    process.vision = SimpleNamespace(store=store, config=store.config)
    current = replace(process.assemble_current_state('stone', '细看'), visual_snapshot=snap, main_image='include')
    requests = []

    class Cognition:
        def generate(self, request):
            requests.append(request)
            return ModelResponse('test', response_plan=ResponsePlan('respond',
                items=(ResponseItem('embodied', '细看视觉焦点 0 0 1 1 文字'),)))

    process.cognition = Cognition()
    with pytest.raises(TurnCancelled), generation_scope(lambda: not requests):
        process._cognize_once(current, (), activity_id='cancel')
    assert len(requests) == 1


def test_old_data_after_source_reclamation_is_not_used_for_new_crops(tmp_path):
    root = tmp_path/'vision'
    config = VisionConfig(retention_seconds=1)
    store = VisionStore(root, config)
    shot = observe(store, seconds_ago=30)
    box = [0., 0., .5, .5]
    assert store.save_focus('stone', shot['id'], '袖口', box, 'a')
    observe(store, 'blue')
    store.cleanup()
    with store.db() as c:
        c.execute('alter table frames drop column source_asset')
        c.execute('drop table focus_bindings')
    migrated = VisionStore(root, config)
    assert not migrated.save_focus('stone', shot['id'], '新区域', box, 'a')
    assert migrated.save_focus('stone', shot['id'], '袖口', box, 'a')
    assert migrated.memory_view('stone', shot['frame'], '袖口', box)


def test_budget_unavailable_presents_the_correct_result_without_inventing_pixels(tmp_path, process):
    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    shot = observe(store)
    store.config = replace(store.config, main_image_bytes=len(store.image(shot['frame'], 'stone')))
    process.vision = SimpleNamespace(store=store, config=store.config)
    current = replace(process.assemble_current_state('stone', '看看封面'), visual_snapshot=shot, main_image='include')
    requests = []

    class Cognition:
        def generate(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse('test', response_plan=ResponsePlan('respond',
                    items=(ResponseItem('embodied', '细看视觉焦点 0 0 .5 .5 标题'),)))
            return ModelResponse('test', text='只有全图')

    process.cognition = Cognition()
    process._cognize_once(current, (), activity_id='budget')
    assert len(requests) == 2
    assert [p['role'] for p in requests[-1].input_parts if p.get('kind') == 'image'] == ['current']
    assert '图片预算不足' in requests[-1].input_parts[-1]['text']


def test_text_fallback_cannot_save_using_a_previous_delivery(tmp_path, process, request):
    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    snap = observe(store)
    store.record_main_images('stone', ['retried-source'], [snap['frame']])
    process.vision = VisionService(store, store.config)
    request.addfinalizer(process.vision.close)
    current = replace(process.assemble_current_state('stone', '看封面'), visual_snapshot=snap,
                      main_image='include', media_source_ids=('retried-source',))
    calls = []

    class Cognition:
        def generate(self, req):
            calls.append(req)
            if any(p.get('kind') == 'image' for p in req.input_parts):
                raise ImageInputUnsupported('text only')
            return ModelResponse('test', response_plan=ResponsePlan('respond',
                items=(ResponseItem('embodied', '保留视觉焦点 0 0 .5 .5 封面'),)))

    process.cognition = Cognition()
    reply = process._cognize_once(current, (), activity_id='retried')
    process._apply_visual_associations('stone', current, reply)
    assert len(calls) == 2
    assert all('保留视觉焦点' not in p.get('text', '') for p in calls[1].input_parts)
    assert store.focus_targets('stone', snap['frame']) == []
