"""Pixel reclamation runs under the same write lock as live speech registration."""
from contextlib import closing
import json
import sqlite3

from jshi.situation import field_journal as journal, place_segments


def test_protected_frames_use_each_subjects_latest_session_with_stable_ties():
    with closing(sqlite3.connect(':memory:')) as db:
        journal.initialize(db)
        place_segments.initialize(db)
        for subject in ('a', 'b'):
            for session, captured, received, frame in (
                ('old', 1, 21, 'stale'),
                ('old', 20000, 20, 'recent'),
                ('active', 2, 19, 'same_session'),
                ('active', 3, 21, 'wins_tie'),
            ):
                db.execute("""insert into field_inputs
                    (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                    values(?,?,'快看',?,'所处环境',?,?,'',?,'field',0,1)""",
                    (subject, session, frame, captured, received, json.dumps({'sample_frame':frame})))
            for session, captured, frame in (
                ('obs1', 1, 'expired'), ('obs2', 2, 'prior_view'),
                ('obs1', 20000, 'recent_view'), ('obs2', 20000, 'last_view'),
            ):
                db.execute("""insert into field_place_observations
                    (subject,session,segment,captured,frame,capture,marker,source,original,stream)
                    values(?,?,1,?,?,'',0,'快看','','')""", (subject,session,captured,frame))
        assert journal._protected_frames(db) == {
            (subject, frame) for subject in ('a', 'b')
            for frame in ('recent', 'same_session', 'wins_tie', 'prior_view', 'recent_view', 'last_view')
        }


def test_pixel_protection_does_not_rescan_history_for_every_frame():
    with closing(sqlite3.connect(':memory:')) as db:
        journal.initialize(db)
        place_segments.initialize(db)
        db.executemany("""insert into field_inputs
            (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
            values('a','s','快看',?,'所处环境',?,?,'','{}','field',0,1)""",
            ((str(n),n,n) for n in range(2000)))
        db.execute("""insert into field_place_observations
            (subject,session,segment,captured,frame,capture,marker,source,original,stream)
            select subject,session,1,captured,event,'',0,source,'','' from field_inputs""")
        # Count SQLite instructions, independent of machine speed. A correlated
        # scan already exceeds this budget at a fraction of a live history.
        ticks = 0
        def budget():
            nonlocal ticks
            ticks += 1
            return ticks > 2000
        db.set_progress_handler(budget, 1000)
        try:
            assert len(journal._protected_frames(db)) == 2000
        finally:
            db.set_progress_handler(None, 0)


def test_reclamation_orders_by_latest_capture_not_mentions_and_joins_pending_reviews():
    with closing(sqlite3.connect(':memory:')) as db:
        journal.initialize(db)
        place_segments.initialize(db)
        for index, (frame, stamp) in enumerate((
            ('a', 15), ('a', 10), ('b', 11), ('c', 18), ('live', 20000),
        ), 1):
            db.execute("""insert into field_inputs
                (subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                values('s',?,'快看',?,'所处环境',?,?,'',?,'field',0,1)""",
                ('now' if frame == 'live' else 'old', str(index), stamp, stamp,
                 json.dumps({'sample_frame': frame, 'evidence': ['a'] if frame == 'c' else []})))
        db.executemany("""insert into field_place_observations
            (subject,session,segment,captured,frame,capture,marker,source,original,stream)
            values('s',?,1,?,?,'',0,'快看','','')""",
            [('old', 9, 'a'), ('old', 13, 'b'), ('now', 20000, 'live')])
        # A version can have several changes. Only unresolved changes protect their own references.
        db.execute("insert into field_versions values('s',1,'old',1,?,'[]')",
                   (json.dumps([{'依据': [1]}, {'依据': [3]}]),))
        db.executemany("""insert into field_review_items(subject,lane,version,change_idx,status,detail)
            values('s','place',1,?,?,'')""", [(0,'已跳过'), (1,'待补证')])
        captures = {}
        assert journal._protected_frames(db, capture_times=captures) == {('s','b'), ('s','live')}
        assert captures == {('s','a'): 15, ('s','b'): 13, ('s','c'): 18, ('s','live'): 20000}
