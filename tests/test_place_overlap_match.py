"""A second photograph helps only while both originals and their masks remain valid."""
from contextlib import closing
import json
import sqlite3

import pytest

from jshi.situation import field_journal as journal
from jshi.situation.place_overlap_match import strong_overlap


cv2 = pytest.importorskip('cv2')
np = pytest.importorskip('numpy')


def _view(seed=1, *, panel=False, letters=False):
    # Controlled geometry, without private photos or model dependencies.
    raster = np.full((360, 640), 90, np.uint8)
    if letters:
        for y in range(18, 352, 36):
            cv2.putText(raster, 'abc ' * 12, (10, y), cv2.FONT_HERSHEY_SIMPLEX, .6, 240, 2)
        return raster
    rng = np.random.default_rng(seed)
    regions = [(210, 100, 430, 260)] if panel else [
        (20, 30, 170, 140), (370, 30, 590, 110), (470, 180, 620, 330), (30, 210, 220, 330)]
    for left, top, right, bottom in regions:
        raster[top:bottom, left:right] = rng.integers(0, 256, (bottom-top, right-left), dtype=np.uint8)
    return raster


def _pan(view):
    matrix = cv2.getRotationMatrix2D((320, 180), 4, .97)
    matrix[:, 2] += [24, 10]
    return cv2.warpAffine(view, matrix, (640, 360), borderValue=90)


def _encode(view):
    return cv2.imencode('.png', view)[1].tobytes()


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as con:
        con.row_factory = sqlite3.Row
        journal.initialize(con)
        journal.save_pixels(con, 's', {'a': _encode(_view()), 'b': _encode(_pan(_view()))})
        yield con


def test_direct_match_symmetric_rejects_unrelated_or_repeated_pixels(db):
    assert strong_overlap(db, 's', 'a', 'b')
    assert strong_overlap(db, 's', 'b', 'a')
    journal.save_pixels(db, 's', {'copy': _encode(_view()), 'other': _encode(_view(83)), 'bad': b'broken'})
    for frame in ('a', 'copy', 'other', 'missing', 'bad'):
        assert not strong_overlap(db, 's', 'a', frame)


@pytest.mark.parametrize('kind', ['panel', 'letters'])
def test_one_object_or_repetitive_text_does_not_identify_a_room(db, kind):
    view = _view(**{kind: True})
    journal.save_pixels(db, 's', {'first': _encode(view), 'second': _encode(_pan(view))})
    assert not strong_overlap(db, 's', 'first', 'second')


def test_person_mask_invalidates_warm_descriptors(db):
    assert strong_overlap(db, 's', 'a', 'b')
    db.execute("""insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent)
                  values('s','visit','人物','new','人物',1,1,'',?,'field',0)""",
               (json.dumps({'sample_frame': 'a', 'tracks': [{'box': [0, 0, 1, 1]}]}),))
    assert not strong_overlap(db, 's', 'a', 'b')


def test_retained_pixels_are_not_authority_for_a_withdrawn_or_other_subject_frame(db):
    assert strong_overlap(db, 's', 'a', 'b')
    journal.save_pixels(db, 'other', {'a': _encode(_view())})
    assert not strong_overlap(db, 'other', 'a', 'b')
    db.execute('create table if not exists withdrawn_frames(subject text,frame text)')
    db.execute("insert into withdrawn_frames(subject, frame) values ('s','a')")
    assert not strong_overlap(db, 's', 'a', 'b')


def test_corrupt_pixel_store_cannot_reuse_cached_result(db):
    assert strong_overlap(db, 's', 'a', 'b')
    db.execute("update field_pixels set data=? where hash=(select hash from field_frames where frame='a')",
               (_encode(_view(4)),))
    assert not strong_overlap(db, 's', 'a', 'b')
