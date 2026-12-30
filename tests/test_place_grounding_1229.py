"""Same-room statements, session home inference and unverified-pixel guards (isolated, synthetic)."""
import json

import pytest

from jshi.situation import field_places, place_segments, place_view_audit
from jshi.situation.field_journal import statement_speaker
from tests.test_field_speaker_attribution import inputs
from tests.test_place_grounding import finding, live, submit  # noqa: F401  (fixture)
from tests.test_place_segments import see, tell


def test_paraphrased_label_does_not_block_same_room_relation(live):
    """Accept a grounded description even if the model drops a demonstrative."""
    target = see(live, 1)
    words = '就是你现在放电脑的这个房间，跟这些杂物是同一个房间。'
    tell(live, 2, words)
    submit(live, finding(words, noun='房间', name='放电脑的房间', home='本人家'))
    with live.store._transaction() as db:
        visit = field_places.current_visit(db, 'stone', 's', 2)
        assert visit and visit['room']
        assert place_segments.owner(db, 'stone', target)['room'] == visit['room']


def test_invented_label_still_rejects_the_whole_statement(live):
    see(live, 1)
    words = '这是书房。'
    tell(live, 2, words)
    submit(live, finding(words, noun='书房', name='客厅'))
    with live.store._transaction() as db:
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()


def test_pure_recall_question_is_not_a_place_statement(live):
    target = see(live, 1)
    words = '你还记得刚刚带你去看那个卧室吗？'
    tell(live, 2, words)
    submit(live, finding(words, scope='眼前', noun='卧室', name='卧室'))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', target)['room']
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()
        decision = json.loads(db.execute(
            "select meta from field_inputs where captured=2").fetchone()[0])['place_decision']
        assert decision['scope'] == '无指认'


def test_ungrounded_rooms_rank_below_named_or_homed_rooms(live):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', category='住宅')
        homed = field_places.new_unit(db, 'stone', category='房间', parent=home)
        orphan = field_places.new_unit(db, 'stone', category='门厅')
        for unit in (homed, orphan):
            db.execute("insert into field_place_views values(?,?,?,?,?)",
                       (unit, 'stone', f'frame-{unit}', json.dumps([0.0] * 192), ''))
        rows = {r['profile']: r['grounded'] for r in place_view_audit.references(db, 'stone')}
        assert rows[homed] is True and rows[orphan] is False


@pytest.mark.parametrize('reason', ['competing', 'withdrawn', 'left', 'corrected'])
def test_inferred_home_requires_live_consistent_originals(live, reason):
    first, duplicate, second = (see(live, n) for n in (1, 2, 4))
    with live.store._transaction(write=True) as db:
        def inferred(at=10, speaker='OBJ-lux'):
            return field_places.inferred_session_home(db, 'stone', 's', speaker, at)
        assert inferred() is None
        home = field_places.new_unit(db, 'stone', anchor='home:OBJ-lux', category='住宅')
        room = field_places.new_unit(db, 'stone', category='房间', parent=home)
        place_segments.attach(db, 'stone', [first], room, reason='原图复认')
        assert inferred() is None
        place_segments.attach(db, 'stone', [second], room, reason='原图复认')
        assert inferred() == home
        assert inferred(speaker='OBJ-other') is None
        assert inferred(at=130) is None
        if reason == 'competing':
            other = field_places.new_unit(db, 'stone', category='住宅')
            outside = field_places.new_unit(db, 'stone', category='卧室', parent=other)
            place_segments.attach(db, 'stone', [duplicate], outside, reason='原图复认')
        elif reason == 'withdrawn':
            db.execute("delete from field_frames where frame='f4'")
        elif reason == 'left':
            field_places.leave(db, 'stone', 's', 'OBJ-lux', 11, 9, None)
        else:
            prior = place_segments.owner(db, 'stone', second)
            place_segments.revise(db, 'stone', {second: prior['revision']}, None, [second], '暂停参考')
        assert inferred() is None


@pytest.mark.parametrize('words', ['电脑跟杂物不是同一个房间。', '这两个是同一个房间吗？', '电脑跟杂物是不是同一个房间'])
def test_same_room_words_do_not_override_negation_or_question(live, words):
    target = see(live, 1)
    tell(live, 2, words)
    submit(live, finding(words[words.index('同一个'):]))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', target)['room']
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()


def test_same_room_confirmation_without_noun_does_not_rename(live):
    first = see(live, 1)
    tell(live, 2, '这是书房。')
    submit(live, finding('这是书房。', noun='书房', name='书房'))
    second = see(live, 4, marker=2)
    words = '电脑和这些杂物在同一个房间。'
    tell(live, 5, words)
    submit(live, finding(words, noun='', name='杂物间'))
    with live.store._transaction() as db:
        room = place_segments.owner(db, 'stone', first)['room']
        assert room and place_segments.owner(db, 'stone', second)['room'] == room
        assert field_places.unit(db, 'stone', room)['name'] == '书房'


@pytest.mark.parametrize('scope', ['other_home','unknown_home','ambiguous','unique','negative'])
def test_old_room_reference_needs_one_compatible_home(live, scope):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', category='住宅')
        other = field_places.new_unit(db, 'stone', category='住宅')
        room = field_places.new_unit(db, 'stone', category='卧室', parent=home)
        words = '昨天看的那个卧室'
        if scope == 'ambiguous':
            field_places.new_unit(db, 'stone', category='卧室', parent=home)
            with pytest.raises(ValueError):
                field_places._reusable_prior_room(db,'stone',home,'卧室',None,False,words)
            return
        if scope == 'negative':
            words = '不是' + words
        candidate = {'other_home':other, 'unknown_home':None}.get(scope,home)
        found = field_places._reusable_prior_room(db,'stone',candidate,'卧室',None,False,words)
        assert found == (room if scope == 'unique' else None)


@pytest.mark.parametrize('past', [True, False])
def test_stray_reference_cannot_bind_a_past_room_to_present_pixels(live, past):
    see(live,1)
    target = see(live,4,marker=2)
    words = '刚才那个是卧室。' if past else '这里是一个卧室。'
    tell(live,5,words)
    submit(live, finding(words,noun='卧室',name='卧室',terms=('地图',)))
    with live.store._transaction() as db:
        assert bool(place_segments.owner(db,'stone',target)['room']) != past


@pytest.mark.parametrize('intro, outcome', [
    ('这是我家昨天看的那个卧室。', 'reuse'),
    ('这是我家的卧室。', 'ask'),
    ('这是我家的另一间卧室。', 'new'),
])
def test_cross_day_room_link_through_organizer(live, intro, outcome):
    target = see(live, 1)
    tell(live, 2, intro)
    speech = next(row for row in inputs(live) if row['source'] == '交谈陈述')
    speaker = statement_speaker(json.loads(speech['meta']))
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', anchor='home:' + speaker, category='住宅')
        old = field_places.new_unit(db, 'stone', category='卧室', parent=home)
    submit(live, finding(intro, noun='卧室', name='卧室', home='本人家',
                         relation='另一处' if outcome == 'new' else '本处'))
    with live.store._transaction() as db:
        room = place_segments.owner(db, 'stone', target)['room']
        if outcome == 'ask':
            assert room is None
            assert db.execute("select text from field_facts where kind='疑问' and active=1").fetchone()[0] == '这里是之前看过的卧室，还是家里另一间？'
        else:
            assert room and (room == old) == (outcome == 'reuse')
        assert db.execute("select count(*) from field_profiles where parent=?", (home,)).fetchone()[0] == (2 if outcome == 'new' else 1)

    if outcome == 'ask':
        clarification = '这里就是我家昨天看的那个卧室。'
        tell(live, 3, clarification)
        submit(live, finding(clarification, noun='卧室', name='卧室', home='本人家'))
        request = live.calls[-1][0]
        assert request['旧场']['Q1']['细项']['空间核对'] == request['新材料']['E1']['发言归属']['代号']
        with live.store._transaction() as db:
            assert place_segments.owner(db, 'stone', target)['room'] == old
            assert not db.execute("select 1 from field_facts where kind='疑问' and active=1").fetchone()
