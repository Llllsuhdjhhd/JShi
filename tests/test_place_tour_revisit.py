"""The recognition worker may finish before a live introduction or a guided pan."""
import json

import pytest

from jshi.situation import field_places, place_segments as segments, place_walkthrough
from tests.test_place_grounding import finding, live, submit
from tests.test_place_played_confirmation import history, recognized
from tests.test_place_segments import see, tell
from tests.test_place_walkthrough import geometry, photos, shot


@pytest.mark.parametrize('case', ['aligned', 'no_target_link', 'no_history_link', 'late_withdrawal',
                                  'wrong_room', 'no_unassigned_hit', 'cut'])
def test_raw_picture_can_corroborate_a_revisit_without_promoting_its_guess(live, monkeypatch, case):
    room = history(live)
    anchor = 'stuff'
    if case == 'wrong_room':
        anchor = 'another'
        with live.store._transaction(write=True) as db:
            home = field_places.unit(db, 'stone', room)['parent']
            field_places.new_unit(db, 'stone', anchor=anchor, category='房间', parent=home)
    tentative = recognized(live, 4, anchor)
    witness = shot(live, 6)
    target = shot(live, 8)
    if case == 'cut':
        with live.store._transaction(write=True) as db:
            segments.start(db, 'stone', 's', 6, witness, '视角中断')
    edges = [(6, 8)]
    if case != 'no_unassigned_hit':
        edges.append((6, 1))
    if case != 'no_target_link':
        edges.append((4, 8))
    if case != 'no_history_link':
        edges.append((4, 1))
    geometry(monkeypatch, *edges)
    if case == 'late_withdrawal':
        original = place_walkthrough.prepare

        def withdraw(*args):
            proof = original(*args)
            with live.store._transaction(write=True) as db:
                db.execute("delete from field_frames where frame='f4'")
            return proof

        monkeypatch.setattr(place_walkthrough, 'prepare', withdraw)
    words = '这个房间就是我家呀。'
    tell(live, 9, words)
    submit(live, finding(words, home='本人家'))
    with live.store._transaction() as db:
        actual = segments.owner(db, 'stone', target)
        assert segments.owner(db, 'stone', tentative)['tentative']
        if case == 'aligned':
            assert actual['room'] == room and not actual['tentative']
            assert db.execute("select count(*) from field_profiles where kind='place'").fetchone()[0] == 2
            proof = db.execute('select basis from field_place_assignments where input_id=?', (target,)).fetchone()
            assert {tentative, witness, target} <= set(json.loads(proof[0]))
        elif case == 'late_withdrawal':
            assert not actual['room']
        else:
            assert actual['room'] != room


@pytest.mark.parametrize('case', ['tour', 'hard_cut', 'gap', 'no_witness', 'question',
                                  'negated', 'other_room', 'generic', 'no_guidance', 'confirmation'])
def test_explicit_tour_can_cross_soft_cuts_without_reassigning_the_path(live, monkeypatch, case):
    photos(live)
    geometry(monkeypatch, *([] if case == 'no_witness' else [(8, 10)]))

    def frame(at):
        return see(live, at, independent_view=True, place_relation='same', field_stream='phone')

    first = frame(1)
    tell(live, 2, '这是我家的一个房间。')
    submit(live, finding('这是我家的一个房间。', home='本人家'))
    intermediate = None if case == 'gap' else frame(4)
    witness = frame(8)
    target = frame(10)
    with live.store._transaction(write=True) as db:
        room = segments.owner(db, 'stone', first)['room']
        assert room
        if intermediate:
            segments.start(db, 'stone', 's', 4, intermediate, '换场' if case == 'hard_cut' else '视角中断')
        segments.start(db, 'stone', 's', 8, witness, '视角中断')
        if case == 'other_room':
            other = field_places.new_unit(db, 'stone', category='卧室')
            segments.attach(db, 'stone', [intermediate], other, reason='原图复认')
    quote = '就是这个房间呀'
    words = {
        'question': '就是这个房间呀？你看看。',
        'confirmation': '你看就是这个房间呀，对吧？',
        'negated': '不是说就是这个房间呀，你看看。',
        'no_guidance': '就是这个房间呀。',
        'generic': '这是个房间，你看那边有风扇。',
    }.get(case, '就是这个房间呀你看这个是门吗然后这边是纸盒对吧')
    tell(live, 11, words)
    submit(live, finding('这是个房间' if case == 'generic' else quote))
    with live.store._transaction() as db:
        actual = segments.owner(db, 'stone', target)
        assert actual['segment'] != segments.owner(db, 'stone', first)['segment']
        if case == 'tour':
            assert actual['room'] == room and not actual['tentative']
            assert segments.owner(db, 'stone', witness)['room'] == room
            assert not segments.owner(db, 'stone', intermediate)['room']
            proof = db.execute('select basis from field_place_assignments where input_id=?', (target,)).fetchone()
            assert {first, witness, target} <= set(json.loads(proof[0]))
        else:
            assert not actual['room']
