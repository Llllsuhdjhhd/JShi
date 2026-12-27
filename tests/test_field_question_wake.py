from types import SimpleNamespace

from jshi.app.visual_arrival import VisualArrival
from jshi.situation import field_journal as journal
from jshi.situation.store import SituationStore


def fact(db, kind, text, captured):
    db.execute(
        """insert into field_facts(subject,session,version,kind,owner,text,gap,captured,sources,active)
        values('s','talk',1,?,'',?,'',?,'[]',1)""",
        (kind, text, captured),
    )


def arrival(store):
    item = VisualArrival.__new__(VisualArrival)
    item.subject_id = 's'
    item.visual = SimpleNamespace(field_organizer=SimpleNamespace(store=store))
    item._woken_field_questions = ('', set())
    return item


def test_each_open_question_wakes_once_and_needs_a_present_person(tmp_path):
    store = SituationStore(tmp_path / 'wake.db')
    with store._transaction() as db:
        journal.initialize(db)
    item = arrival(store)
    with store._transaction(write=True) as db:
        fact(db, '疑问', '这是哪里', 1)
    assert item._field_question_cue('talk') == ''  # nobody to ask
    with store._transaction(write=True) as db:
        fact(db, '人物现况', '一位穿灰衣的人站在门口', 2)
    first = item._field_question_cue('talk')
    assert '这是哪里' in first
    assert item._field_question_cue('talk') == ''  # same unresolved question never nags
    with store._transaction(write=True) as db:
        fact(db, '疑问', '这是哪里？', 2.1)
    assert not item._field_question_cue('talk')  # organizer allocated a different row
    with store._transaction(write=True) as db:
        fact(db, '疑问', '这是哪里？', 2.2)
        db.execute("update field_facts set owner='另一人' where captured=2.2")
    assert '另一人' in item._field_question_cue('talk')
    with store._transaction(write=True) as db:
        fact(db, '疑问', '门口的人是谁', 3)
    assert '门口的人是谁' in item._field_question_cue('talk')
    assert item._field_question_cue('talk') == ''
    assert item._field_question_cue('') == ''
