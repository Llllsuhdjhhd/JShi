"""An overlapping earlier photograph is not a new reference or a room fact."""
from io import BytesIO
import json

from PIL import Image, ImageDraw
import pytest

from jshi.situation import (field_journal as journal, place_alignment, place_overlap,
                            place_recall, place_segments)
from tests.test_place_recall_independence import store, first, reference, input_row, recall, unexpected


def view(*sides):
    picture = Image.new('L', (320, 180), 56)
    draw = ImageDraw.Draw(picture)
    for side in sides:
        x = 7 if side == 'left' else 252
        for i, y in enumerate([4, 75, 133]):
            if side == 'right':
                draw.ellipse((x, y, x+40, y+30), outline=195, width=5)
                continue
            draw.rectangle((x, y, x+33+i*8, y+34), outline=235, width=3)
            draw.line((x, y+10, x+28, y+31), fill=178, width=4)
    buf = BytesIO()
    picture.save(buf, 'PNG')
    return buf.getvalue()


def setup(store, at=20):
    pytest.importorskip('cv2')
    with store._transaction(write=True) as db:
        target = reference(db, pixels=view('left'), desc='门框左侧有窗框')
        journal.save_pixels(db, 's', {'middle': view('left', 'right'), 'query': view('right')})
        ids = []
        for frame, stamp in [('middle', 10), ('query', at)]:
            ids.append(input_row(db, frame))
            place_segments.observe(db, 's', 'visit', ids[-1], stamp, '慢看', frame, '旧叙述',
                                   dict(capture_id='camera', place_relation='changed'))
    return target, ids


def test_only_direct_verified_pair_can_link_across_segments(store):
    _, (middle, query) = setup(store)
    assert recall(store, unexpected, evidence=['query'], at=20)['place_recall'] == 'unknown'
    assert recall(store, first, evidence=['middle'])['recognized_unit'] == 'room1'
    with store._transaction(write=True) as db:
        place_segments.recognize(db, 's', middle, 'room1')
        assert place_segments.owner(db, 's', middle)['tentative']
    # No cached answer or shared in-memory descriptors, only the two rechecked originals.
    def compare(task, *, images, material, **kw):
        assert task == place_recall.TASK
        assert images == [('当前原图', view('right')), ('L1 参考图1', view('left', 'right'))]
        assert material == {'候选地点': {'L1': {'原描述': []}}}
        return first()
    row = dict(source='慢看', session='visit', captured=20)
    meta = dict(evidence=['query'], capture_id='camera')
    assert place_recall.recognize(store, 's', row, meta, unexpected, allow_overlap=False)['place_recall'] == 'unknown'
    result = place_recall.recognize(store, 's', row, meta, compare, use_cache=False)
    assert result['recognized_unit'] == 'room1' and result['overlap_input'] == middle
    with store._transaction(write=True) as db:
        place_segments.recognize(db, 's', query, 'room1')
        assert place_segments.owner(db, 's', query)['tentative']
        assert [r[0] for r in db.execute('select input_id from field_place_overlaps')] == [middle]
        assert [r[0] for r in db.execute('select frame from field_place_views')] == ['ref1']


@pytest.mark.parametrize('at', [5, 10, 11 + place_overlap.MAX_AGE])
def test_never_link_to_future_same_time_or_expired_observation(store, at):
    setup(store, at)
    recall(store, first, evidence=['middle'])
    assert recall(store, unexpected, evidence=['query'], at=at)['place_recall'] == 'unknown'


@pytest.mark.parametrize('action', ['withdraw', 'mask', 'move', 'origin'])
def test_revocation_during_inference_also_breaks_later_reuse(store, action):
    _, (middle, _) = setup(store)
    recall(store, first, evidence=['middle'])
    def change(*args, **kw):
        with store._transaction(write=True) as db:
            if action == 'mask':
                input_row(db, 'middle', '人物', tracks=[{'box':[0,0,.9,1]}])
            elif action == 'move':
                other = reference(db, 'other', pixels=view(), frame='other')
                place_segments.attach(db, 's', [middle], other, reason='用户改正')
            else:
                db.execute("delete from field_frames where frame=?", ('middle' if action == 'withdraw' else 'ref1',))
                assert not db.execute("select 1 from field_place_overlaps").fetchone()
        return first()
    assert recall(store, change, evidence=['query'], at=20) == {'place_recall': 'stale'}
    assert recall(store, unexpected, evidence=['query'], at=20)['place_recall'] in ('unknown','no_reference')


@pytest.mark.parametrize('changes', [
    {'支持与反证': '结构相似但无法确认是否为同一间'},
    {'支持与反证': '门框位置不对应'},
    {'支持与反证': '落地扇和包装盒位置一致'},
    {'首图范围': '室外近景', '支持与反证': '两栋高楼的外观完全一致'},
    {'证据判断': '不足'}, {'证据判断': '冲突', '所在': '未知'}, {'所在': '未知'},
])
def test_contradictions_and_weak_basis_do_not_seed_a_cache_or_link(store, changes):
    setup(store)
    assert recall(store, lambda *a, **k: {**first(), **changes}, evidence=['middle'])['place_recall'] == 'unknown'
    with store._transaction() as db:
        assert db.execute('select count(*) from field_place_overlaps').fetchone()[0] == 0
    assert ('s', 'camera') not in place_recall._RECENT_RECALLS[store]
    assert recall(store, unexpected, evidence=['query'], at=20)['place_recall'] == 'unknown'
    assert recall(store, first, evidence=['middle'])['recognized_unit'] == 'room1'


def test_independent_room_still_gets_detailed_check_after_first_pass_hit(store, monkeypatch):
    with store._transaction(write=True) as db:
        reference(db)
        reference(db, 'other', frame='other', pixels=view('right'))
    direct = iter((True, False))
    monkeypatch.setattr(place_alignment, 'supported', lambda *a: next(direct))
    monkeypatch.setattr(place_alignment.DetailCheck, 'matches', lambda *a: True)
    def compare(*a, images, **kw):
        assert [k for k, _ in images] == ['当前原图', 'L1 参考图1', 'L2 参考图1']
        return {**first(), '证据判断': '不足', '所在': '未知'}
    assert recall(store, compare)['place_recall'] == 'unknown'


def test_live_inbox_across_sessions_and_restart_keeps_only_the_direct_link(store):
    pytest.importorskip('cv2')
    from jshi.situation.environment import EnvironmentField
    from jshi.situation.field import PLACE
    from jshi.situation.store import SituationStore

    def ask(prompt, *, material, response_schema, **kw):
        if response_schema['name'] == 'place_unit_recognition':
            assert '旧叙述' not in str(material)
            return first()
        if response_schema['name'] == 'environment_first_view':
            return {'所见依据': '未知'}
        assert response_schema['name'] == 'environment_field'
        assert 'overlap_input' not in str(material)
        return {key: [{'操作': '不写', '依据': [key]}] for key in material['新材料']}

    with store._transaction(write=True) as db:
        reference(db, pixels=view('left'))

    def settle(session, frame, at, data):
        worker = EnvironmentField(SituationStore(store.path), ask, None, original=lambda s, f: data)
        worker.close()
        assert not any(t.is_alive() for t in worker.threads)
        worker.submit('s', session, '慢看', frame, at, {
            PLACE: '旧叙述', 'sample_frame': frame, 'capture_id': session, 'look': {'place_start': at}})
        with store._transaction() as db:
            batch = [dict(r) for r in db.execute("select * from field_inputs where event=?", (frame,))]
        assert len(batch) == 1
        worker._settle('s', batch)
        with store._transaction() as db:
            ident, done, meta = db.execute('select id,done,meta from field_inputs where event=?', (frame,)).fetchone()
            assert done and place_segments.owner(db, 's', ident)['tentative']
            assert db.execute('select count(*) from field_place_views').fetchone()[0] == 1
            return ident, json.loads(meta)

    middle, direct = settle('first', 'middle', 10, view('left', 'right'))
    assert direct['recognized_unit'] == 'room1' and 'overlap_input' not in direct
    _, linked = settle('second', 'query', 10000, view('right'))
    assert linked['recognized_unit'] == 'room1' and linked['overlap_input'] == middle


def test_two_rooms_with_a_similar_intermediate_view_remain_unknown(store):
    setup(store)
    recall(store, first, evidence=['middle'])
    with store._transaction(write=True) as db:
        # A second, independently recorded comparison points to a different room.
        other = reference(db, 'other', frame='second', pixels=view('left'))
        journal.save_pixels(db, 's', {'other-middle':view('left', 'right')})
        ident = input_row(db, 'other-middle')
        place_segments.observe(db, 's', 'visit', ident, 11, '慢看', 'other-middle', '', {})
        origin = next(x for x in place_recall.views.references(db, 's') if x['profile'] == other)
        obs = place_overlap.observation(db, 's', 'visit', 'other-middle', 11)
        place_overlap.note(db, 's', obs, 'other-middle', 11, (), place_recall.vector(view('left','right'), side=8), origin)
        assert db.execute("select count(*) from field_place_overlaps").fetchone()[0] == 2
    assert recall(store, unexpected, evidence=['query'], at=20)['place_recall'] == 'unknown'


def test_changed_person_mask_excludes_prior_image_from_positive_cache(store):
    setup(store)
    recall(store, first, evidence=['middle'])
    assert recall(store, first, evidence=['query'], at=20)['recognized_unit'] == 'room1'
    with store._transaction(write=True) as db:
        input_row(db, 'middle', '人物', tracks=[{'box':[.2,0,.8,1]}])
    assert recall(store, unexpected, evidence=['query'], at=20)['place_recall'] == 'unknown'
