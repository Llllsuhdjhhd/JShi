"""Capacity belongs to unique original bytes, not to their individual frame names."""
from contextlib import closing
import json
import sqlite3

import pytest

from jshi.situation import field_journal as journal


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv('JSHI_FIELD_PIXEL_BYTES', '8')
    with closing(sqlite3.connect(':memory:')) as connection:
        journal.initialize(connection)
        yield connection


def observed(db, *frames, session='old', subject='s', at=1000):
    db.executemany("""insert into field_inputs
        (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
        values(?,?,'慢看',?,'所处环境',?,?,'',?,'field',0,1)""",
        [(subject, session, frame, at+i, at+i, json.dumps({'sample_frame': frame}))
         for i, frame in enumerate(frames)])


def snapshot(db):
    return list(db.execute("""select subject,frame,data from field_frames
        left join field_pixels using(hash) order by subject,frame"""))


def usage(db):
    result = db.execute('select bytes,rejected from field_pixel_usage').fetchone()
    assert result[0] == db.execute('select coalesce(sum(length(data)),0) from field_pixels').fetchone()[0]
    return result


def test_reclaim_frees_one_complete_digest_once(db):
    observed(db, 'one', 'copy', 'other')
    journal.save_pixels(db, 's', {'one': b'1234', 'copy': b'1234', 'other': b'abcd'})
    assert usage(db) == (8, 0)
    observed(db, 'new', session='now', at=20000)
    journal.save_pixels(db, 's', {'new': b'xyz'})
    assert snapshot(db) == [('s', 'new', b'xyz'), ('s', 'other', b'abcd')]
    assert usage(db) == (7, 0)


def test_insufficient_space_does_not_discard_reclaimable_aliases(db):
    observed(db, 'one', 'copy')
    journal.save_pixels(db, 's', {'one': b'1234', 'copy': b'1234'})
    observed(db, 'current', 'new', session='now', at=20000)
    journal.save_pixels(db, 's', {'current': b'abcd'})
    before = snapshot(db)
    journal.save_pixels(db, 's', {'new': b'abcde'})
    assert snapshot(db) == before
    assert usage(db) == (8, 1)


def test_missing_capture_history_is_not_a_finished_session(db):
    journal.save_pixels(db, 's', {'untracked': b'1234'})
    observed(db, 'old')
    journal.save_pixels(db, 's', {'old': b'abcd'})
    observed(db, 'new', session='now', at=20000)
    journal.save_pixels(db, 's', {'new': b'xyz'})
    assert snapshot(db) == [('s', 'new', b'xyz'), ('s', 'untracked', b'1234')]
    assert usage(db) == (7, 0)


def test_protected_alias_in_another_subject_preserves_the_entire_digest(db):
    observed(db, 'one', 'other')
    journal.save_pixels(db, 's', {'one': b'1234', 'other': b'abcd'})
    observed(db, 'copy', subject='second')
    journal.save_pixels(db, 'second', {'copy': b'1234'})
    observed(db, 'new', session='now', at=20000)
    journal.save_pixels(db, 's', {'new': b'xyz'})
    assert snapshot(db) == [('s', 'new', b'xyz'), ('s', 'one', b'1234'), ('second', 'copy', b'1234')]
    assert usage(db) == (7, 0)


@pytest.mark.parametrize('first', [True, False])
def test_new_alias_in_same_batch_protects_old_original_regardless_of_order(db, first):
    observed(db, 'one', 'other')
    journal.save_pixels(db, 's', {'one': b'1234', 'other': b'abcd'})
    observed(db, 'new', 'copy', session='now', at=20000)
    batch = [('new', b'xyz'), ('copy', b'1234')]
    journal.save_pixels(db, 's', dict(batch if first else reversed(batch)))
    assert snapshot(db) == [('s', 'copy', b'1234'), ('s', 'new', b'xyz'), ('s', 'one', b'1234')]
    assert usage(db) == (7, 0)
