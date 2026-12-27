"""Deferred place verification uses private originals in an isolated journal."""
from types import SimpleNamespace

import pytest

from jshi.reflection import place_review
from jshi.situation import field_journal, field_places, place_evidence, place_segments
from jshi.situation.environment import FieldInbox
from jshi.situation.field import PLACE
from jshi.situation.store import SituationStore
from tests.test_place_archive_evidence import facts
from tests.test_vision import image


@pytest.fixture
def inbox(tmp_path):
    store = SituationStore(tmp_path / 'test.db')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    return FieldInbox(store, legacy_places=True)  # Synchronous archive from before model grounding.


def view(inbox, at, color='green', *, session='one', source='慢看', **meta):
    inbox.original = lambda subject, frame: image(color) if color else None
    inbox.submit('stone', session, source, f'camera-{at}', at, {PLACE:'不应传给复核的旧描述', **meta})
    with inbox.store._transaction() as db:
        return db.execute('select id from field_inputs where event=?', (f'camera-{at}',)).fetchone()[0]


def check(inbox, *, n=1, answer=None):
    calls = []
    def look(prompt, *, material, images, response_schema):
        calls.append(len(images))
        assert material == {'图序':[f'图{i+1}' for i in range(n)]}
        return answer or facts(n)
    place_evidence.review(inbox.store, 'stone', look)
    assert calls == [n]


def reflect(inbox, judgment='仍待核', *, now=5, task=None):
    task = task or place_review.pending(inbox.store, 'stone', now)
    assert task and '旧描述' not in str(task[1])
    answer = {'判断':judgment, '依据':'仅供调查的建议', '待补证':'需要另一角度'}
    executor = SimpleNamespace(ask=lambda *args:answer, checkpoint=lambda:None)
    assert place_review.review(executor, inbox.store, 'stone', task, now)
    return task[0]


def test_suspension_has_a_private_investigation_and_withdrawal_stops_it(inbox):
    ident = view(inbox, 1)
    with inbox.store._transaction(write=True) as db:
        place_segments.revise(db, 'stone', {ident:0}, None, [ident], '暂停归属')
        with pytest.raises(ValueError):
            place_evidence.queue(db, 'stone', [ident])
        job = place_evidence.queue_investigation(db, 'stone', [ident])
        assert db.execute('select count(*) from field_place_evidence').fetchone()[0] == 1
    check(inbox)
    assert reflect(inbox, '过去误归') == job
    with inbox.store._transaction(write=True) as db:
        assert place_evidence.review_facts(db, 'stone', job) == facts()
        assert not place_evidence.latest(db, 'stone') and not place_evidence.read(db, 'stone', job)
        assert not place_review.read(db, 'stone', job)
        assert place_segments.owner(db, 'stone', ident)['held']
        actions = place_evidence.followups(db, 'stone')
        assert actions[0]['status'] == '需复核' and '仅供调查' not in str(actions)
        assert not place_evidence.followups(db, 'other')
        db.execute('create table if not exists withdrawn_frames(subject text, frame text)')
        db.execute("insert into withdrawn_frames values('stone','camera-1')")
        assert not place_evidence.followups(db, 'stone')
        assert not place_evidence.review_facts(db, 'stone', job)
        with pytest.raises(ValueError):
            place_evidence.queue_investigation(db, 'stone', [ident])
    assert not place_review.pending(inbox.store, 'stone', 6)


@pytest.mark.parametrize('reason', ['missing', 'unreadable', 'uncertain'])
def test_new_angle_wakes_only_one_review_without_a_recursive_chain(inbox, reason):
    ident = view(inbox, 1, color=None if reason == 'missing' else 'green')
    with inbox.store._transaction(write=True) as db:
        job = place_evidence.queue(db, 'stone', [ident])
    if reason == 'unreadable':
        check(inbox, answer={**facts(), '图1':{'可辨程度':'不可辨','固定参照':[],'位置关系':[]}})
    elif reason == 'uncertain':
        check(inbox)
        assert reflect(inbox) == job
    view(inbox, 2, 'red', session='other')
    view(inbox, 3, 'red', source='快看')
    if reason != 'missing':
        view(inbox, 4, 'green')
    with inbox.store._transaction() as db:
        assert not place_evidence.due(db)
        assert place_evidence.followups(db, 'stone')[0]['status'] == '待新观察'
    assert not place_review.pending(inbox.store, 'stone', 10)
    view(inbox, 5, 'blue')
    view(inbox, 6, 'red')
    with inbox.store._transaction() as db:
        action, = place_evidence.followups(db, 'stone')
        assert action['status'] == '已补送' and action['evidence'] == job
        assert db.execute('select count(*) from field_place_evidence').fetchone()[0] == 2
    check(inbox, n=1 if reason == 'missing' else 2)
    assert reflect(inbox) == action['next_evidence']
    view(inbox, 7, 'yellow')
    with inbox.store._transaction() as db:
        assert not place_evidence.due(db)
        assert place_evidence.followups(db, 'stone')[0]['status'] == '需复核'
        assert not place_evidence.read(db, 'stone', action['next_evidence'])
        assert not db.execute('select 1 from field_place_assignments').fetchone()
        assert not db.execute('select 1 from field_profiles').fetchone()
    assert not place_review.pending(inbox.store, 'stone', 20)


def test_new_room_cannot_complete_an_older_check(inbox):
    ident = view(inbox, 1)
    with inbox.store._transaction(write=True) as db:
        place_evidence.queue(db, 'stone', [ident])
    check(inbox)
    reflect(inbox)
    view(inbox, 2, 'blue', place_relation='changed')
    with inbox.store._transaction() as db:
        assert not place_evidence.due(db)
        assert place_evidence.followups(db, 'stone')[0]['status'] == '待新观察'


def test_upgrade_indexes_old_waits_once_and_bounds_outstanding_supplements(inbox):
    first, missing = view(inbox, 1), view(inbox, 2, None)
    with inbox.store._transaction(write=True) as db:
        place_evidence.queue(db, 'stone', [first])
        place_evidence.queue(db, 'stone', [missing])
    check(inbox)
    reflect(inbox)
    with inbox.store._transaction(write=True) as db:
        # Recreate the pre-upgrade state in this fixture only.
        db.execute('drop table field_place_followups')
        assert place_evidence.followups(db, 'stone') == []
        place_evidence.initialize(db)
        place_evidence.initialize(db)
        assert [a['status'] for a in place_evidence.followups(db, 'stone')] == ['待新观察'] * 2
        assert not place_evidence.due(db)
    assert not place_review.pending(inbox.store, 'stone', 1000)
    for at in range(3, 10):
        view(inbox, at, 'blue')
    with inbox.store._transaction() as db:
        assert db.execute("select count(*) from field_place_evidence where status='待处理'").fetchone()[0] == 1
    check(inbox, n=2)
    view(inbox, 11, 'yellow')
    with inbox.store._transaction() as db:
        assert [a['status'] for a in place_evidence.followups(db, 'stone')] == ['已补送'] * 2


def test_assignment_changed_during_reflection_cannot_publish_an_outdated_hint(inbox):
    ident = view(inbox, 1)
    with inbox.store._transaction(write=True) as db:
        job = place_evidence.queue(db, 'stone', [ident])
    check(inbox)
    task = place_review.pending(inbox.store, 'stone', 5)
    def ask(*args):
        with inbox.store._transaction(write=True) as db:
            room = field_places.new_unit(db, 'stone', category='房间')
            place_segments.attach(db, 'stone', [ident], room)
        return {'判断':'过去误归', '依据':'不再适用的推断', '待补证':''}
    executor = SimpleNamespace(ask=ask, checkpoint=lambda:None)
    assert not place_review.review(executor, inbox.store, 'stone', task, 5)
    with inbox.store._transaction() as db:
        assert not place_review.read(db, 'stone', job)
        assert not place_evidence.followups(db, 'stone')
    assert place_review.pending(inbox.store, 'stone', 6)[0] == job


def test_disagreement_is_advice_only_and_changed_ownership_gets_a_fresh_review(inbox):
    ids = [view(inbox, 1), view(inbox, 2, 'red')]
    with inbox.store._transaction(write=True) as db:
        rooms = [field_places.new_unit(db, 'stone', category='房间') for _ in ids]
        for i, room in zip(ids, rooms):
            place_segments.attach(db, 'stone', [i], room)
        job = place_evidence.queue(db, 'stone', ids)
    check(inbox, n=2)
    with inbox.store._transaction() as db:
        assert '冲突' in place_evidence.followups(db, 'stone')[0]['reason']
    assert reflect(inbox, '过去误归') == job
    assert not place_review.pending(inbox.store, 'stone', 6)
    with inbox.store._transaction(write=True) as db:
        assert [place_segments.owner(db, 'stone', i)['room'] for i in ids] == rooms
        assert place_review.read(db, 'stone', job)['判断'] == '过去误归'
        prior = place_segments.owner(db, 'stone', ids[0])
        place_segments.revise(db, 'stone', {ids[0]:prior['revision']}, rooms[1], ids, '独立更正')
        assert not place_review.read(db, 'stone', job) and not place_evidence.followups(db, 'stone')
    task = place_review.pending(inbox.store, 'stone', 7)
    assert task and task[0] == job
    failing = SimpleNamespace(ask=lambda *args: (_ for _ in ()).throw(RuntimeError('busy')))
    with pytest.raises(RuntimeError):
        place_review.review(failing, inbox.store, 'stone', task, 7)
    assert not place_review.pending(inbox.store, 'stone', 8)
    assert reflect(inbox, now=308) == job
    with inbox.store._transaction() as db:
        assert place_review.read(db, 'stone', job)['判断'] == '仍待核'
        assert place_evidence.followups(db, 'stone')[0]['status'] == '待新观察'
        assert not place_evidence.due(db)
