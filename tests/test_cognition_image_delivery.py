"""Keep application-level image receipts aligned with each real model request."""
from base64 import b64decode
from dataclasses import replace
from io import BytesIO
from time import time
from types import SimpleNamespace

import pytest

from jshi.models.base import ImageInputUnsupported, ModelResponse, ResponseItem, ResponsePlan, _chat_payload
from jshi.subject.preparation import NeedDeep
from jshi.vision import VisionConfig, VisionStore
from jshi.vision.video_history import VideoWindow
from tests.test_voice import process

pytest.importorskip('PIL')
from PIL import Image


def _picture(color):
    out = BytesIO()
    Image.new('RGB', (800, 600), color).save(out, 'JPEG')
    return out.getvalue()


def _action(text):
    return ModelResponse('test', response_plan=ResponsePlan('respond', items=(ResponseItem('embodied', text),)))


@pytest.fixture
def run(process, tmp_path, monkeypatch):
    store = VisionStore(tmp_path / 'images', VisionConfig(cognition_images=True))
    frame = store.add_frame('stone', _picture('blue'), time() - .5)
    snap = store.publish('stone', frame, '桌上有书。')
    state = replace(process.assemble_current_state('stone', '书上写了什么？'),
                    main_image='include', visual_snapshot=snap,
                    media_source_ids=('input-unit',), media_context='camera')
    process.vision = SimpleNamespace(store=store, config=store.config)
    receipts, old, requests = [], [], []
    persist = store.record_cognition_images

    def record(subject, sources, activity, attempt, pictures, *, status):
        receipts.append((subject, sources, activity, attempt, status, pictures))
        return persist(subject, sources, activity, attempt, pictures, status=status)

    monkeypatch.setattr(store, 'record_cognition_images', record)
    monkeypatch.setattr(store, 'record_main_images', lambda *args: old.append(args))

    def invoke(*outputs, **options):
        def generate(request):
            requests.append(request)
            output = outputs[len(requests)-1]
            if isinstance(output, Exception):
                raise output
            return output
        process.cognition = SimpleNamespace(generate=generate)
        return process._cognize_once(replace(state, **options), (), activity_id='activity')
    try:
        yield SimpleNamespace(store=store, invoke=invoke, records=receipts, old=old, requests=requests,
                              frame=frame, snap=snap)
    finally:
        store.release_references()


def test_focus_rejected_does_not_erase_prior_success(run):
    run.invoke(_action('细看视觉焦点 0 0 .5 .5 书名'), ImageInputUnsupported(), ModelResponse('test', text='文字'))
    assert len(run.requests) == 3 and not run.old
    first, second = run.records
    assert first[:5] == ('stone', ('input-unit',), 'activity', 1, 'accepted')
    assert second[3:5] == (2, 'rejected')
    full, = first[5]
    assert full['frame'] == run.frame and full['data'] == run.store.image(run.frame, 'stone')
    assert full['captured'] == run.snap['captured']
    repeated, crop = second[5]
    assert repeated == full
    assert crop['role'] == 'focus_detail' and crop['ref'] == 'M2' and crop['frame'] == run.frame
    assert crop['target'] == '书名' and crop['region'] == [0., 0., .5, .5]
    assert crop['data'] == run.store.focus_detail('stone', run.frame, crop['region'])[0]
    assert not any(p['kind'] == 'image' for p in run.requests[-1].input_parts)
    receipts = run.store.cognition_images('stone', 'activity')
    assert [(r['attempt'], r['status'], r['retention']) for r in receipts] == [
        (1, 'accepted', 'saved'), (2, 'rejected', 'skipped'), (2, 'rejected', 'skipped')]
    assert run.store.was_presented('stone', ('input-unit',), run.frame)
    assert not run.store.focus_targets('stone', run.frame)


def test_handoff_respects_freshness_and_two_image_limit_and_does_not_leak_frame_ids(run):
    now = time()
    old, start, last = (run.store.add_frame('stone', _picture(c), now - seconds)
                        for c, seconds in [('red', 1000), ('green', 2), ('yellow', 1)])
    parts = [dict(kind='image', reference=f, handoff_at=run.store.frame(f,'stone')['captured'])
             for f in (old, start, last)]
    parts.append(dict(kind='image', reference=run.frame, role='memory_overview', time_label='上周'))
    run.invoke(ModelResponse('test',text='好了'), input_parts=tuple(parts))
    result, = run.records
    assert [(p['frame'],p['ref']) for p in result[5]] == [(start,'M1'),(last,'M2')]
    payload = _chat_payload('test', run.requests[0])
    for f in (old,start,last,run.frame):
        assert f.encode() not in payload


def test_identical_pixels_preserve_each_source_without_extra_attachment(run):
    duplicate = run.store.add_frame('stone', _picture('blue'), time() - 2)
    assert duplicate != run.frame
    run.invoke(ModelResponse('test'), input_parts=(dict(kind='image', role='recent', reference=duplicate),))
    record, = run.records
    assert [(p['frame'],p['role'],p['ref']) for p in record[5]] == [
        (run.frame,'current','M1'), (duplicate,'recent','M1')]
    assert sum(p['kind'] == 'image' for p in run.requests[0].input_parts) == 1


def test_historical_overview_and_crop_are_distinct_from_current_image(run):
    box = [0.,0.,.5,.5]
    assert run.store.save_focus('stone', run.snap['id'], '封面', box, 'past')
    overview = dict(kind='image', role='memory_overview', reference=run.frame, time_label='过去')
    run.invoke(ModelResponse('test'), main_image='omit', input_parts=(
        overview, dict(overview, role='memory_crop', target='封面',region=box)))
    record, = run.records
    assert [p['role'] for p in record[5]] == ['memory_overview','memory_crop']
    assert [r['retention'] for r in run.store.cognition_images('stone','activity')] == ['reused','reused']
    assert not run.store.was_presented('stone', ('input-unit',), run.frame)
    for picture in record[5]:
        assert picture['frame'] == run.frame
        assert picture['data'] == run.store.memory_view('stone',run.frame,picture['target'],picture['region'])


def test_video_followup_replaces_sources_and_binds_exact_decoded_time(run, monkeypatch):
    now = run.snap['captured']
    image = _picture('red')
    clip = SimpleNamespace(start=now-2, end=now, picture=lambda target: (target-.01, image))
    window = VideoWindow(now, now-2, (clip,))
    monkeypatch.setattr(run.store,'video_window',lambda *args:window)
    run.invoke(_action('回看近期视频 1'), ModelResponse('test',text='红色'))
    first, second = run.records
    assert first[5][0]['role'] == 'current'
    frame, = second[5]
    assert frame['ref'] == 'M1' and frame['role']=='video_frame' and frame['frame']==''
    assert frame['captured'] == now - 1 - .01 and frame['data'] == image
    assert frame['data'] == b64decode(run.requests[1].input_parts[0]['image_url'].partition(',')[2])
    before, review = run.store.cognition_images('stone','activity')
    assert before['frame'] == run.frame and review['frame'] != run.frame
    assert review['available'] and review['captured'] == frame['captured']
    assert run.store.was_presented('stone', ('input-unit',), review['frame'])


def test_light_answer_and_full_pass_keep_separate_receipts(run):
    run.invoke(NeedDeep(),ModelResponse('test',text='答复'),light_finalize=True)
    assert [(r[3], r[4]) for r in run.records] == [(1,'accepted'),(2,'accepted')]
    assert run.records[0][5] == run.records[1][5]


def test_model_failure_does_not_invent_pixel_acceptance(run):
    with pytest.raises(TimeoutError):
        run.invoke(TimeoutError())
    receipt, = run.records
    assert receipt[4] == 'unknown' and not run.old
    assert not run.store.was_presented('stone', ('input-unit',), run.frame)


def test_no_picture_receipt_for_omitted_image_or_budget_skip(run):
    run.store.config = replace(run.store.config, main_image_bytes=1)
    run.invoke(ModelResponse('test',text='仅文字'))
    assert not any(p['kind'] == 'image' for p in run.requests[0].input_parts)
    assert not run.records and not run.store.cognition_images('stone', 'activity')


def test_initial_rejection_is_not_a_view_even_if_text_retry_succeeds(run):
    run.invoke(ImageInputUnsupported(), ModelResponse('test', text='只看到文字。'))
    rejected, = run.store.cognition_images('stone','activity')
    assert not rejected['available'] and rejected['status'] == 'rejected'
    assert not run.store.was_presented('stone', ('input-unit',), run.frame)
    assert len(run.requests) == 2 and not run.old


def test_record_failure_cannot_replace_answer_or_retry_via_legacy_method(run, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError('unavailable')
    monkeypatch.setattr(run.store,'record_cognition_images',broken)
    result = run.invoke(ModelResponse('test',text='看到了'))
    assert result.text == '看到了' and not run.old


def test_legacy_store_uses_old_callback_once_after_success(run, monkeypatch):
    monkeypatch.setattr(run.store,'record_cognition_images',None)
    run.invoke(ModelResponse('test',text='看到了'))
    assert run.old == [('stone', ('input-unit',), (run.frame,))]


def test_saved_crop_belongs_to_selected_prior_frame_and_keeps_its_time(run):
    old = run.store.add_frame('stone', _picture('green'), time() - 6)
    parts = (dict(kind='image', reference=old, role='recent', label='上一帧'),)
    run.invoke(_action('细看前图 V1 0 0 .5 .5 字迹'), ModelResponse('test',text='看清了'), input_parts=parts)
    receipts = run.store.cognition_images('stone', 'activity')
    assert [r['role'] for r in receipts] == ['current','recent','current','recent','focus_detail']
    crop = receipts[-1]
    assert crop['available'] and crop['frame'] == old and crop['ref']=='M3'
    assert crop['captured'] == run.store.frame(old,'stone')['captured']
    assert run.store.memory_view('stone',old,'字迹',crop['region']) == run.records[1][5][-1]['data']
    assert not run.store.focus_targets('stone',run.frame)
