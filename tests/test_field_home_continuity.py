"""Real visit/claim paths with isolated pictures, typed scheduling inputs and fixed answers."""
import json

import pytest

from jshi.situation import field_batch, field_journal, field_places, place_segments
from tests.test_place_grounding import finding, live, submit
from tests.test_place_segments import played, see, tell


def _visual_home(live):
    first = see(live, 1)
    second = see(live, 4)
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', anchor='home:OBJ-lux', category='住宅')
        field_places.bind(db, 'stone', home, 'lux家', [0])
        study = field_places.new_unit(db, 'stone', category='书房', parent=home)
        for frame in (first, second):
            place_segments.attach(db, 'stone', [frame], study, reason='原图复认')
        assert field_places.inferred_session_home(db, 'stone', 's', 'OBJ-lux', 5) == home
    return home


def test_visual_household_is_a_search_hint_only_even_after_room_confirmation(live):
    home = _visual_home(live)
    view = see(live, 6, marker=2)
    tell(live, 7, '这是会议室。')
    submit(live, finding('这是会议室。', noun='会议室', name='会议室'))
    with live.store._transaction() as db:
        assert field_places.current_visit(db, 'stone', 's', 7, for_recall=True)['home'] == home
        assert not field_places.current_visit(db, 'stone', 's', 7)['home']
        assert not field_journal.snapshot(db, 'stone', 's').get('stated_place')
        assert not place_segments.owner(db, 'stone', view)['home']
    see(live, 8, place_relation='changed')
    with live.store._transaction() as db:
        assert not field_places.current_visit(db, 'stone', 's', 9, for_recall=True)


def test_retrospective_naming_cannot_attach_a_new_room_to_an_inferred_home(live):
    _visual_home(live)
    target = see(live, 6, '地图和绿色挂历', marker=2, independent_view=True)
    words = '刚才有地图和挂历的地方叫餐厅。'
    tell(live, 20, words)
    submit(live, finding(words, '回指', '餐厅', '餐厅', code='景1', terms=['地图', '挂历']))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        assert owner['room_name'] == '餐厅'
        assert owner['home'] is None


def test_home_declared_after_moving_does_not_rewrite_a_previous_frame(live):
    target = see(live, 1, '有地图和挂历', independent_view=True)
    see(live, 4, '一张书桌', place_relation='changed')
    tell(live, 5, '这是我家。')
    submit(live, finding('这是我家。', noun='', home='本人家', relation='仅住宅'))
    words = '刚才有地图和挂历的地方叫餐厅。'
    tell(live, 20, words)
    submit(live, finding(words, '回指', '餐厅', '餐厅', code='景1', terms=['地图', '挂历']))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        assert owner['room_name'] == '餐厅' and owner['home'] is None
        assert field_places.current_visit(db, 'stone', 's', 20)['home_name'] == 'lux家'


@pytest.mark.parametrize('declared', [False, True])
def test_legacy_home_must_have_a_spoken_source_before_it_can_bind_the_next_room(live, declared):
    see(live, 1)
    words = '这是我家的书房。' if declared else '这是书房。'
    tell(live, 2, words)
    submit(live, finding(words, noun='书房', name='书房', home='本人家' if declared else '沿用'))
    with live.store._transaction(write=True) as db:
        # Recreate both variants of the previous nine-column visit ledger.
        db.execute("update field_inputs set meta=json_remove(meta,'$.home_confirmed')")
        visit = db.execute("select home,room from field_place_visits").fetchone()
        home = visit['home']
        if not declared:
            home = field_places.new_unit(db, 'stone', anchor='home:OBJ-lux', category='住宅')
            field_places.bind(db, 'stone', home, 'lux家', [0])
            db.execute("update field_place_visits set home=?", (home,))
            db.execute("update field_profiles set parent=? where id=?", (home, visit['room']))
    view = see(live, 4, '白色墙壁', place_relation='changed')
    tell(live, 5, '这是健身房。')
    submit(live, finding('这是健身房。', noun='健身房', name='健身房'))
    prior = live.calls[-1][0]['新材料']['E1']['同人上次指认（不证明仍在）']
    assert ('住宅' in prior) == declared
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', view)
        assert owner['room_name'] == '健身房'
        assert owner['home'] == (home if declared else None)


@pytest.mark.parametrize('words,returns', [
    ('我们回到了卧室。', True), ('现在又回到卧室了，你看清了吗？', True),
    ('这是我家这回新装修的卧室。', False), ('走廊拐回去是卧室。', False),
    ('上回卧室的窗户还没修。', False), ('你想回卧室吗？', False),
])
def test_return_action_must_refer_to_the_room(live, words, returns):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', category='住宅')
        room = field_places.new_unit(db, 'stone', category='卧室', parent=home)
        if returns:
            assert field_places._reusable_prior_room(db, 'stone', home, '卧室', None, False, words) == room
        else:
            with pytest.raises(ValueError, match=field_places.ROOM_NAME_UNCLEAR):
                field_places._reusable_prior_room(db, 'stone', home, '卧室', None, False, words)


@pytest.mark.parametrize('words,fast', [
    ('这是什么？', False), ('这个是干什么的？', False), ('你知道我的名字是什么吗', False),
    ('我的名字是陆兴。', True), ('我现在站在卧室里。', True), ('我们回到了客厅。', True),
    ('这是卧室，你看到了吗？', True),
])
def test_fast_window_is_a_scheduling_hint_for_completed_statements(words, fast):
    row = dict(source='交谈陈述', event='a', meta=json.dumps({'speaker_words': words}))
    assert field_batch._is_fast_grounding(row) is fast
    row['meta'] = json.dumps({'speaker_words': words, 'more_speech': True})
    assert not field_batch._is_fast_grounding(row)


def test_new_fast_statement_cannot_postpone_older_dialogue_or_claim_busy_frame(live):
    tell(live, 1, '你好。')
    tell(live, 2, '我们来了。')
    tell(live, 3, '这是卧室。')
    frame = see(live, 4, urgent=True)
    with live.store._transaction(write=True) as db:
        db.execute("update field_inputs set done=1 where captured=1")
        db.execute("update field_inputs set received=case when captured=3 then 102.4 else 100 end")
        assert field_batch.choose(db, 102.5)[0][2][0]['id'] == frame
        job, _ = field_batch.choose(db, 102.5, exclude_ids=[frame])
        assert job and [r['captured'] for r in job[2]] == [2, 3]
        assert '2.5秒' in job[2][0]['batch_reason']


@pytest.mark.parametrize('change', ['first_guess', 'later_revision', 'new_segment', 'new_pixels', 'played'])
def test_current_declaration_can_supersede_only_a_first_concurrent_guess(live, change):
    target = see(live, 1)
    if change == 'played':
        played(live, 2)
    words = '这是卧室。'
    tell(live, 3, words)
    with live.store._transaction(write=True) as db:
        study = field_places.new_unit(db, 'stone', anchor='study', category='书房')
        frame = dict(db.execute('select * from field_inputs where id=?', (target,)).fetchone())

    # Finish the space worker after prepare() froze the target but before
    # the organizer returns the speaker's explicit declaration.
    organize = live.ask
    live._compare_frame = lambda *_: {'recognized_unit': 'study', 'place_recall': 'matched'}

    def ask(*args, **kwargs):
        organize.claims = ask.claims
        answer = organize(*args, **kwargs)
        assert live._run_space_recall('stone', frame)
        with live.store._transaction(write=True) as db:
            if change == 'later_revision':
                revision = place_segments.owner(db, 'stone', target)['revision']
                place_segments.revise(db, 'stone', {target: revision}, study, [target], '原图复认', tentative=True)
            elif change == 'new_segment':
                boundary = db.execute('select id from field_inputs where captured=3').fetchone()[0]
                place_segments.start(db, 'stone', 's', 1, boundary, '明确换房')
            elif change == 'new_pixels':
                db.execute("delete from field_frames where subject='stone' and frame='f1'")
                field_journal.save_pixels(db, 'stone', {'f1': live.original('stone', 'f4')})
        return answer

    live.ask = ask
    scope = '回答已播问题' if change == 'played' else '眼前'
    submit(live, finding(words, scope, noun='卧室', name='卧室'))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        decision = json.loads(db.execute('select meta from field_inputs where captured=3').fetchone()[0])['place_decision']
        if change == 'first_guess':
            assert decision.get('target') == target
            assert owner['room_name'] == '卧室' and not owner['tentative']
            space = field_journal.snapshot(db, 'stone', 's')['live_space']
            assert (space['room_name'], space['confidence']) == ('卧室', '已确认')
        else:
            assert 'pending' in decision and owner['room'] == study and owner['tentative']
            assert not field_places.current_visit(db, 'stone', 's', 3)
