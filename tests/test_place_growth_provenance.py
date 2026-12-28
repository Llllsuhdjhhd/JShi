"""A later visit may use an added angle only while its original proof holds."""

import pytest

from jshi.situation import field_journal as journal, place_recall, place_resolution
from jshi.situation import place_segments as segments
from tests.test_place_recall_independence import first, picture
from tests.test_place_reference_growth import SUBJECT, active, observe, room, store


def gallery(db):
    study = room(db)
    for ident, image in enumerate((picture(top=True), picture(left=True), picture()), 1):
        observe(db, ident, color=None, extra={'independent_view': True})
        journal.save_pixels(db, SUBJECT, {f'private-frame-{ident}': image})
    observe(db, 4, source='交谈陈述', text='这里是书房')
    anchor = segments.attach(db, SUBJECT, [1], study, reason='现场自述', basis=[1, 4])
    added = segments.revise(db, SUBJECT, {2: 0}, study, [1, 2, 4, 3], segments.GROWTH)
    journal.save_pixels(db, SUBJECT, {'return': picture(left=True, dark=18)})
    return study, anchor, added


def revisit(store):
    # Only the remote decision is simulated. Rebuild the shortlist, compare
    # the new pixels and recheck the reference ledger on every visit.
    result = place_recall.recognize(
        store, SUBJECT, dict(session='later', captured=95, source='慢看'),
        dict(evidence=['return'], capture_id='next'), first,
    )
    return result.get('recognized_unit') or ''


@pytest.mark.parametrize('conflict', ['other_guess', 'suspended', 'withdrawn'])
def test_raw_witness_survives_same_room_guess_without_becoming_a_reference(store, conflict):
    with store._transaction(write=True) as db:
        study, _, _ = gallery(db)
        segments.recognize(db, SUBJECT, 3, 'study')
        witness = segments.owner(db, SUBJECT, 3)
        assert witness['tentative'] and not segments.eligible(db, SUBJECT, 3, study)
        assert active(db) == {(study, 'private-frame-1'), (study, 'private-frame-2')}
    assert revisit(store) == 'study'
    with store._transaction(write=True) as db:
        if conflict == 'withdrawn':
            db.execute("delete from field_frames where frame='private-frame-3'")
        else:
            other = room(db, 'living') if conflict == 'other_guess' else None
            segments.revise(db, SUBJECT, {3: witness['revision']}, other, [3], '重新核对',
                            tentative=bool(other))
        assert segments.owner(db, SUBJECT, 2)['held']
    assert not revisit(store)


def test_undo_restores_the_angle_but_never_makes_it_an_independent_anchor(store):
    with store._transaction(write=True) as db:
        study, anchor, added = gallery(db)
    assert revisit(store) == 'study'
    with store._transaction(write=True) as db:
        paused = segments.revise(db, SUBJECT, added, None, [2], '检查角度')
    assert not revisit(store)
    with store._transaction(write=True) as db:
        restored = segments.undo(db, SUBJECT, paused, '恢复补图')
        provenance = db.execute("select restored_from,reason from field_place_growth_restores where revision=?",
                                (restored[2],)).fetchone()
        assert tuple(provenance) == (added[2], '恢复补图')
        assert segments.owner(db, SUBJECT, 2)['room'] == study
        refs = place_resolution._anchors(db, SUBJECT, place_resolution.observation(db, SUBJECT, 3))
        assert [r['input_id'] for r in refs] == [1]
    assert revisit(store) == 'study'
    with store._transaction(write=True) as db:
        segments.revise(db, SUBJECT, anchor, None, [1], '撤回原图归属')
        assert segments.owner(db, SUBJECT, 2)['held']
    assert not revisit(store)


@pytest.mark.parametrize('changed', ['source', 'witness', 'image'])
def test_a_cited_angle_loses_its_original_independent_evidence(store, changed):
    with store._transaction(write=True) as db:
        study, _, _ = gallery(db)
        for ident in (5, 6):
            observe(db, ident, color=None, extra={'independent_view': True})
            journal.save_pixels(db, SUBJECT, {f'private-frame-{ident}': picture(top=True, dark=ident)})
        source = segments.attach(db, SUBJECT, [5], study)
        segments.revise(db, SUBJECT, {3: 0}, study, [5, 3, 6], segments.GROWTH)
        assert segments.owner(db, SUBJECT, 2)['room'] == study
        if changed == 'source':
            segments.revise(db, SUBJECT, source, study, [5], '新判断')
        elif changed == 'witness':
            segments.revise(db, SUBJECT, {6: 0}, None, [6], '原始旁证暂停')
        else:
            db.execute("delete from field_frames where frame='private-frame-5'")
        assert segments.owner(db, SUBJECT, 3)['held']
        assert segments.owner(db, SUBJECT, 2)['held']
        assert (study, 'private-frame-2') not in active(db)


@pytest.mark.parametrize('order', ['before', 'together', 'reverse'])
def test_undo_cannot_refresh_a_stale_proof_even_if_the_room_id_matches(store, order):
    with store._transaction(write=True) as db:
        study, anchor, added = gallery(db)
        paused = segments.revise(db, SUBJECT, added, None, [2], '检查补图')
        revised = segments.revise(db, SUBJECT, anchor, study, [1, 4], '新依据')
        if order == 'before':
            segments.undo(db, SUBJECT, revised, '撤销新依据')
        elif order == 'together':
            paused = {**revised, **paused}
        else:
            paused = {**paused, **revised}
        segments.undo(db, SUBJECT, paused, '撤销检查')
        assert segments.owner(db, SUBJECT, 1)['room'] == study
        assert segments.owner(db, SUBJECT, 2)['held']
        assert active(db) == {(study, 'private-frame-1')}
    assert not revisit(store)
