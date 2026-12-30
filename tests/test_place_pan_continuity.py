"""An aligned pan can disprove an optical cut, but it cannot assign a room."""
from io import BytesIO
import json
from random import Random

from PIL import Image
import pytest

from jshi.situation import field_places, place_segments
from jshi.vision import slow_views
from tests.test_live_visual_isolation import camera
from tests.test_place_grounding import live, finding, submit
from tests.test_place_segment_boundaries import picture
from tests.test_place_segments import see, tell


def panel(offset, *, seed=111, light=0):
    # Shift a viewport over a large manufactured, non-repeating pattern.
    random = Random(seed)
    wide = [random.randrange(12, 235) for _ in range(24 * 12)]
    cells = bytes(wide[y*24 + x + offset] + light for y in range(12) for x in range(16))
    out = BytesIO()
    Image.frombytes('L', (16, 12), cells).resize((320, 240), Image.Resampling.NEAREST).save(out, 'PNG')
    return out.getvalue()


def test_pan_does_not_trigger_an_extra_model_call_or_a_claim_of_same_place(camera, monkeypatch):
    _, sample, calls, store = camera
    photos = iter([panel(0), panel(3, light=10)])
    monkeypatch.setattr('tests.test_live_visual_isolation.image', lambda *_: next(photos))
    sample(0)
    latest = sample(2)
    assert latest['field']['place_relation'] == 'unknown'
    assert latest['field']['scene_relation'] == 'uncertain'
    assert calls == ['visual_current', 'visual_current']
    with store._transaction() as db:
        assert db.execute('select count(*) from field_place_segments').fetchone()[0] == 1
        assert not db.execute('select * from field_place_assignments').fetchall()


def test_contiguous_pan_does_not_block_explicit_description(live, monkeypatch):
    from jshi.situation import place_resolution
    # Flat panels may have no robust SIFT matches. Exercise the segment
    # decision separately from the independent cross-visit lookup.
    monkeypatch.setattr(place_resolution, 'strong_overlap', lambda *a: False)
    live.original = lambda _, k: panel(0 if k == 'f1' else 3)
    first = see(live, 1, field_stream='cam')
    tell(live, 2, '这是我家的一个房间。')
    submit(live, finding('这是我家的一个房间。', home='本人家'))
    second = see(live, 3, field_stream='cam', scene_relation='uncertain', place_relation='unknown')
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', second)['room']
    words = '类似一个杂物间一样的，因为房间比较小，所以我们拿来堆杂物了。'
    tell(live, 4, words)
    submit(live, finding(words, noun='杂物间'))
    with live.store._transaction() as db:
        decision = json.loads(db.execute("select meta from field_inputs where source='交谈陈述' and captured=4"
                                        ).fetchone()[0])['place_decision']
        assert not decision.get('pending'), decision
        room = place_segments.owner(db, 'stone', first)['room']
        assert room and place_segments.owner(db, 'stone', second)['room'] == room
        assert field_places.unit(db, 'stone', room)['category'] == '杂物间'


@pytest.mark.parametrize('extra,reason', [
    ({'field_stream': 'two'}, '采集重启'), ({'capture': 'b'}, '采集重启'),
    ({'marker': 2}, '观察中断'), ({'place_relation': 'changed'}, '换场'),
    ({'scene_relation': 'new'}, '视角中断'), ({'trigger': '突然换场'}, '视角中断'),
    ({'time': 7}, '视角中断'), ({'field_stream': ''}, '视角中断'),
])
def test_hard_boundaries_still_win(live, extra, reason):
    live.original = lambda _, k: panel(0 if k == 'f1' else 3)
    see(live, 1, field_stream='cam')
    meta = dict(field_stream='cam', scene_relation='uncertain', place_relation='unknown')
    meta.update(extra)
    at = meta.pop('time', 3)
    see(live, at, **meta)
    with live.store._transaction() as db:
        assert place_segments.active(db, 'stone', 's', at)['reason'] == reason


def test_no_chain_of_local_matches_across_a_room(live):
    live.original = lambda _, k: panel({'f1': 0, 'f3': 3, 'f5': 6}[k])
    for at in [1, 3, 5]:
        see(live, at, field_stream='cam', scene_relation='uncertain', place_relation='unknown')
    with live.store._transaction() as db:
        def seg(at):
            return place_segments.active(db, 'stone', 's', at)['id']
        assert seg(1) == seg(3) != seg(5)


@pytest.mark.parametrize('images', [(picture(), picture(flipped=True)), (panel(0), panel(3, seed=870))])
def test_repeating_or_unrelated_background_is_not_a_bridge(live, images):
    live.original = lambda _, k: images[int(k == 'f3')]
    for at in [1, 3]:
        see(live, at, field_stream='cam', scene_relation='uncertain', place_relation='unknown')
    with live.store._transaction() as db:
        assert place_segments.active(db, 'stone', 's', 3)['reason'] == '视角中断'


@pytest.mark.parametrize('withdraw', [True, False])
def test_held_reference_is_not_used_to_bridge_a_pan(live, withdraw):
    live.original = lambda _, k: panel(0 if k == 'f1' else 3)
    first = see(live, 1, field_stream='cam')
    with live.store._transaction(write=True) as db:
        if withdraw:
            db.execute('create table if not exists withdrawn_frames(subject text, frame text)')
            db.execute("insert into withdrawn_frames values('stone','f1')")
        else:
            place_segments.revise(db, 'stone', {first: 0}, None, [first], '核对后暂停')
    see(live, 3, field_stream='cam', scene_relation='uncertain', place_relation='unknown')
    with live.store._transaction() as db:
        assert place_segments.active(db, 'stone', 's', 3)['reason'] == '视角中断'
