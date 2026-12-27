"""No production data or camera: compare isolated galleries and bounded, causal frame groups."""
from io import BytesIO
import json
from random import Random

from PIL import Image, ImageDraw
import pytest

from jshi.situation import field_journal as journal, place_alignment, place_recall, place_segments
from tests.test_place_recall_independence import store, first, reference, input_row, recall, unexpected


def scene(offset=0):
    image = Image.new('L', (320, 180), 72)
    draw = ImageDraw.Draw(image)
    for x, y in ((4, 4), (44, 95), (216, 30), (257, 110)):
        draw.rectangle((x+offset, y, x+38+offset, y+37), outline=230, width=4)
        draw.line((x+offset, y, x+offset+18, y+30), fill=165, width=4)
    data = BytesIO()
    image.save(data, 'PNG')
    return data.getvalue()


def test_tilted_background_requires_distributed_support_and_honors_changed_mask():
    pytest.importorskip('cv2')
    rng = Random(3)
    picture = Image.new('L', (640, 360), 83)
    draw = ImageDraw.Draw(picture)
    for _ in range(130):
        x, y = rng.randrange(595), rng.randrange(319)
        draw.rectangle((x, y, x+rng.randrange(11, 45), y+rng.randrange(10, 40)),
                       outline=rng.randrange(95, 243), width=3)
    source, reference = BytesIO(), BytesIO()
    picture.save(source, 'PNG')
    picture.rotate(11, resample=Image.Resampling.BILINEAR).save(reference, 'PNG')
    now, ref = source.getvalue(), reference.getvalue()
    first, other = place_alignment.gradients(now, ()), place_alignment.gradients(ref, ())
    check = place_alignment.DetailCheck(now, (), first)
    assert not place_alignment.supported(first, other)
    assert check.matches(ref, (), other, 'same-pixels')
    covered = ((0., 0., 1., 1.),)
    assert not check.matches(ref, covered, place_alignment.gradients(ref, covered), 'same-pixels')


def test_a_single_straight_edge_does_not_pass_the_detailed_alignment():
    pytest.importorskip('cv2')
    picture = Image.new('L', (640, 360), 83)
    ImageDraw.Draw(picture).line([(94, 0), (94, 360)], fill=212, width=8)
    data = BytesIO()
    picture.save(data, 'PNG')
    pixels = data.getvalue()
    edges = place_alignment.gradients(pixels, ())
    assert not place_alignment.DetailCheck(pixels, (), edges).matches(pixels, (), edges, 'edge')


def prepare(store, *, at=4, camera='camera', previous=None, changed=False, occluded=True):
    with store._transaction(write=True) as db:
        journal.save_pixels(db, 's', {'before': previous or scene(2), 'current': scene(1)})
        reference(db, pixels=scene())
        if occluded:
            input_row(db, 'current', '人物', tracks=[{'box': [.35, .2, .6, .8]}])
        for frame, stamp, capture in [('before', at, camera), ('current', 10, 'camera')]:
            key = input_row(db, frame)
            place_segments.observe(db, 's', 'visit', key, stamp, '慢看', frame, '旧描述不送出',
                                   dict(capture_id=capture, place_relation='changed' if changed and stamp==10 else 'same'))


def test_single_image_must_qualify_even_when_prior_view_matches(store):
    prepare(store)
    assert recall(store, unexpected, evidence=['current'], tracks=[{'box':[0,0,1,1]}])['place_recall']=='unknown'


def test_supplemental_view_is_verified_and_revocation_breaks_group_cache(store):
    pytest.importorskip('cv2')
    prepare(store)
    calls=[]
    def compare(task, *, images, **kwargs):
        calls.append([k for k,v in images])
        assert ('同段补图' in task) == (len(images)==3)
        assert '旧描述' not in json.dumps(kwargs, ensure_ascii=False)
        return first()
    assert recall(store, compare, evidence=['current'])['recognized_unit']=='room1'
    assert calls[0]==['当前原图','同段补图','L1 参考图1']
    with store._transaction(write=True) as db:
        db.execute("delete from field_frames where frame='before'")
    assert recall(store, compare, evidence=['current'])['recognized_unit']=='room1'
    assert calls[1]==['当前原图','L1 参考图1']


@pytest.mark.parametrize('kwargs',[{'camera':'another'}, {'at':-6}, {'at':11},
                                   {'previous':scene(1)}, {'changed':True}, {'occluded':False}])
def test_supplement_cannot_cross_capture_time_segment_or_reuse_identical_pixels(store, kwargs):
    prepare(store, **kwargs)
    def compare(task, *, images, **kw):
        assert task == place_recall.TASK and len(images)==2
        return first()
    assert recall(store, compare, evidence=['current'])['recognized_unit']=='room1'


def test_withdraw_companion_during_decision_discards_result(store):
    pytest.importorskip('cv2')
    prepare(store)
    def compare(task, **kw):
        assert '同段补图' in task
        with store._transaction(write=True) as db:
            db.execute("delete from field_frames where frame='before'")
        return first()
    assert recall(store, compare, evidence=['current']) == {'place_recall':'stale'}


def test_full_check_runs_only_after_initial_filter_and_independent_mode_does_not_cache(store, monkeypatch):
    prepare(store)
    monkeypatch.setattr(place_alignment,'supported',lambda *a:False)
    calls=[]
    monkeypatch.setattr(place_alignment.DetailCheck,'matches',lambda *a:True)
    row=dict(source='慢看',session='visit',captured=10)
    meta=dict(capture_id='camera',evidence=['current'])
    def compare(task, **kw):
        calls.append(task)
        return first()
    assert place_recall.recognize(store,'s',row,meta,unexpected,thorough=False)['place_recall']=='unknown'
    for _ in range(2):
        assert place_recall.recognize(store,'s',row,meta,compare,use_cache=False)['recognized_unit']=='room1'
    assert len(calls)==2
    assert place_recall.recognize(store,'s',row,meta,unexpected,thorough=False)['place_recall']=='unknown'


@pytest.mark.parametrize('second_chance', ['unknown', 'matched'])
def test_one_retry_on_a_distinct_supported_image_after_abstention(store, second_chance):
    with store._transaction(write=True) as db:
        reference(db, pixels=scene())
        journal.save_pixels(db, 's', {'one':scene(1), 'duplicate':scene(1), 'two':scene(2), 'three':scene(3)})

    def abstain(*args, **kwargs):
        return {'首图范围':'室内','证据判断': '不足', '支持与反证':'遮挡过多','所在':'未知'}

    assert recall(store, abstain, evidence=['one'])['place_recall'] == 'unknown'
    assert recall(store, unexpected, at=11, evidence=['duplicate'])['place_recall'] == 'unknown'
    calls = []

    def retry(*args, **kwargs):
        calls.append(1)
        return first() if second_chance == 'matched' else abstain()

    assert recall(store, retry, at=12, evidence=['two'])['place_recall'] == second_chance
    assert recall(store, unexpected, at=13, evidence=['three'])['place_recall'] == second_chance
    assert len(calls) == 1


def test_two_supported_references_do_not_need_a_previous_view(store):
    prepare(store)
    with store._transaction(write=True) as db:
        journal.save_pixels(db, 's', {'other': scene(3)})
        profile = db.execute("select id from field_profiles where anchor='room1'").fetchone()[0]
        place_recall.remember(db, profile, 's', [dict(source='慢看', text='',
                              meta=json.dumps(dict(sample_frame='other')))])

    def compare(task, *, images, **kwargs):
        assert task == place_recall.TASK
        assert [label for label, _ in images] == ['当前原图', 'L1 参考图1', 'L1 参考图2']
        return first()

    assert recall(store, compare, evidence=['current'])['recognized_unit'] == 'room1'


def test_rejected_sibling_cannot_leak_its_description_into_same_place(store):
    prepare(store)
    with store._transaction(write=True) as db:
        journal.save_pixels(db, 's', {'invalid': scene(7)})
        p = db.execute("select id from field_profiles where anchor='room1'").fetchone()[0]
        place_recall.remember(db,p,'s',[dict(source='慢看',meta=json.dumps(dict(sample_frame='invalid',
                              tracks=[dict(box=[0,0,1,1])])),text='立柱右侧有入口')])
    def compare(task, *, images, material, **kw):
        assert '立柱' not in str(material)
        assert len([k for k,v in images if k.startswith('L')])==1
        return first()
    assert recall(store, compare, evidence=['current'])['recognized_unit']=='room1'
