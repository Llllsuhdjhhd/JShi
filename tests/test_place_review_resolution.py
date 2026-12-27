"""A disputed picture can lead to a neutral question, never to a silent change of room."""
from types import SimpleNamespace

import pytest

from jshi.reflection import place_review
from jshi.situation import field_places, place_dialogue, place_evidence, place_segments
from tests.test_place_review_followups import check, inbox, reflect, view


def sample(inbox, at, color, **changes):
    ident = view(inbox, at, color, place_recall='unknown', **changes)
    with inbox.store._transaction(write=True) as db:
        db.execute("update field_inputs set done=1 where id=?", (ident,))
    return ident


def dispute(inbox, *, tentative=False, reason='过去误归', color='blue'):
    early = sample(inbox, 1, 'green')
    target = sample(inbox, 31, color)
    with inbox.store._transaction(write=True) as db:
        if tentative:
            field_places.new_unit(db, 'stone', category='房间', anchor='old')
            place_segments.recognize(db, 'stone', target, 'old')
            db.execute("update field_inputs set meta=json_set(meta,'$.place_recall','matched') where id=?",
                       (target,))
        sid = place_segments.owner(db, 'stone', target)['segment']
        ident = place_evidence.queue(db, 'stone', [target])
    check(inbox)
    assert reflect(inbox, reason, now=32) == ident
    return early, target, sid, ident


def ask(db, sid, at=33, dwell=30):
    return place_evidence.review_target(db, 'stone', 'one', sid, at, dwell)


def say(inbox, at, text, status='recognized'):
    inbox.record_dialogue_turn('stone', 'one', str(at), at, speaker_id='p',
                               speaker_status=status, user_text=text)


@pytest.mark.parametrize('tentative', [False, True])
def test_only_exact_unsettled_original_is_eligible_after_dwell(inbox, tentative):
    earlier, target, sid, ident = dispute(inbox, tentative=tentative)
    with inbox.store._transaction() as db:
        assert ask(db, sid) == {'input_id':target, 'captured':31}
        assert not ask(db, sid, dwell=31)
        assert not ask(db, sid, at=62)
        assert not place_evidence.review_target(db, 'stone', 'other', sid, 33, 30)
        assert not place_evidence.review_target(db, 'other', 'one', sid, 33, 30)
        assert place_evidence.followups(db, 'stone')[0]['status'] == '需复核'
        assert not place_segments.owner(db, 'stone', earlier)['room']
        assert not db.execute('select 1 from field_place_views').fetchone()
    sample(inbox, 34, 'yellow')
    with inbox.store._transaction() as db:
        assert not ask(db, sid, at=35)
        assert place_evidence.followups(db, 'stone')[0]['evidence'] == ident


@pytest.mark.parametrize('case', ['withdrawn','cut','held','confirmed','change','same-pixels','busy'])
def test_no_retargeting_or_stale_question(inbox, case):
    _, target, sid, _ = dispute(inbox, color='green' if case=='same-pixels' else 'blue',
                                reason='现实变化' if case=='change' else '过去误归')
    if case == 'cut':
        sample(inbox, 32, 'red', place_relation='changed')
    with inbox.store._transaction(write=True) as db:
        if case == 'withdrawn':
            db.execute("delete from field_frames where frame='camera-31'")
        elif case == 'held':
            place_segments.revise(db, 'stone', {target:0}, None, [target], '待查')
        elif case == 'confirmed':
            room = field_places.new_unit(db, 'stone', category='房间')
            place_segments.attach(db, 'stone', [target], room)
        elif case == 'busy':
            db.execute("update field_inputs set done=0 where id=?", (target,))
        assert not ask(db, sid)


def test_confirmation_retires_only_its_own_work_and_later_revision_reopens_it(inbox):
    earlier, target, sid, ident = dispute(inbox, tentative=True)
    say(inbox, 33, '这是书房。', 'unknown')
    with inbox.store._transaction() as db:
        assert ask(db, sid, 34)
    say(inbox, 35, '这是书房。')
    with inbox.store._transaction() as db:
        current = place_segments.owner(db, 'stone', target)
        assert current['room_name'] == '书房' and not current['tentative']
        assert not place_segments.owner(db, 'stone', earlier)['room']
        assert place_evidence.resolved(db, 'stone', ident)
        assert not place_evidence.followups(db, 'stone') and not ask(db, sid, 36)
        assert not place_review.read(db, 'stone', ident)
    assert not place_review.pending(inbox.store, 'stone', 37)
    with inbox.store._transaction(write=True) as db:
        place_segments.undo(db, 'stone', {target:current['revision']}, '撤回确认')
        assert not place_evidence.resolved(db, 'stone', ident)
    assert place_review.pending(inbox.store, 'stone', 38)[0] == ident


def test_home_statement_does_not_close_room_question(inbox):
    _, _, _, ident = dispute(inbox)
    say(inbox, 34, '这还是我家。')
    with inbox.store._transaction() as db:
        assert not place_evidence.resolved(db, 'stone', ident)
    assert place_review.pending(inbox.store, 'stone', 35)[0] == ident


def test_tentative_match_gets_a_neutral_offer_and_only_its_answer_is_used(inbox):
    early, target, _, job = dispute(inbox, tentative=True)
    with inbox.store._transaction(write=True) as db:
        blocked, ref, question = place_dialogue.candidate(db, 'stone', 'one', 33, 30)
        assert not blocked and ref['target'] == target
        assert question['text'] == '这里是什么地方？' and 'old' not in str(ref)
        place_dialogue.offered(db, 'stone', 'one', ref, 33)
    inbox.record_dialogue_turn('stone', 'one', 'asking', 34, reply_text=question['text'], playback_confirmed=True)
    say(inbox, 35, '书房。')
    with inbox.store._transaction() as db:
        assert place_evidence.resolved(db, 'stone', job)
        assert place_segments.owner(db, 'stone', target)['room_name'] == '书房'
        assert not place_segments.owner(db, 'stone', early)['room']


def test_split_answer_keeps_the_decisive_words_with_the_played_question(inbox):
    target = sample(inbox, 31, 'green')
    question = '这里是什么地方？'
    inbox.record_dialogue_turn('stone', 'one', 'asking', 32, reply_text=question, playback_confirmed=True)
    say(inbox, 33, '嗯，')
    say(inbox, 34, '啊，')
    say(inbox, 35, '书房。')
    with inbox.store._transaction(write=True) as db:
        place_evidence.queue(db, 'stone', [target])
    check(inbox)
    _, payload, _ = place_review.pending(inbox.store, 'stone', 36)
    assert payload['观察']['图1']['对应交谈'] == [{'已播问题':question, '原话':'嗯，啊，书房。'}]


def test_one_reply_does_not_confirm_two_pictures(inbox):
    first = sample(inbox, 1, 'green')
    last = sample(inbox, 31, 'blue')
    with inbox.store._transaction(write=True) as db:
        job = place_evidence.queue(db, 'stone', [first, last])
    check(inbox, n=2)
    reflect(inbox, '过去误归', now=32)
    say(inbox, 33, '这是书房。')
    with inbox.store._transaction() as db:
        assert not place_evidence.resolved(db, 'stone', job)
        assert not place_segments.owner(db, 'stone', first)['room']
    assert place_review.pending(inbox.store, 'stone', 34)[0] == job


@pytest.mark.parametrize('answer', ['同一间。', '不清楚。', '另一间。'])
def test_relation_conflict_can_ask_about_the_tentative_half_only(inbox, answer):
    first = sample(inbox, 1, 'green')
    say(inbox, 2, '这是书房。')
    last = sample(inbox, 31, 'blue')
    with inbox.store._transaction(write=True) as db:
        field_places.new_unit(db, 'stone', category='房间', anchor='old')
        place_segments.recognize(db, 'stone', last, 'old')
        db.execute("update field_inputs set meta=json_set(meta,'$.place_recall','matched') where id=?", (last,))
        job = place_evidence.queue(db, 'stone', [first, last])
        before = place_segments.owner(db, 'stone', first)
        tentative = place_segments.owner(db, 'stone', last)
    check(inbox, n=2)
    with inbox.store._transaction(write=True) as db:
        assert '冲突' in place_evidence.followups(db, 'stone')[0]['reason']
        blocked, ref, question = place_dialogue.candidate(db, 'stone', 'one', 33, 30)
        assert not blocked and ref['target'] == last
        assert question['text'] == '这里和刚才的书房是同一间还是另一间？'
        place_dialogue.offered(db, 'stone', 'one', ref, 33)
    inbox.record_dialogue_turn('stone', 'one', 'asking', 34, reply_text=question['text'], playback_confirmed=True)
    say(inbox, 35, answer)
    with inbox.store._transaction() as db:
        current = place_segments.owner(db, 'stone', last)
        assert place_segments.owner(db, 'stone', first) == before
        assert place_evidence.resolved(db, 'stone', job) == (answer == '同一间。')
        if answer == '同一间。':
            assert current['room'] == before['room'] and not current['tentative']
        elif answer == '不清楚。':
            assert current == tentative
        else:
            assert current['segment'] != before['segment']
            assert current['revision'] > tentative['revision'] and not current['tentative']
            assert current['room'] and current['room'] != before['room']
            assert not place_evidence.followups(db, 'stone')
    if answer == '另一间。':
        reopened, payload, _ = place_review.pending(inbox.store, 'stone', 36)
        assert reopened == job
        frames = payload['观察']
        assert frames['图1']['观察段'] != frames['图2']['观察段']
        assert frames['图2']['对应交谈'] == [{'已播问题':question['text'], '原话':answer}]


def test_reopened_job_backs_off_on_failure(inbox):
    _, target, _, job = dispute(inbox, tentative=True)
    say(inbox, 33, '这是书房。')
    with inbox.store._transaction(write=True) as db:
        current = place_segments.owner(db, 'stone', target)
        place_segments.undo(db, 'stone', {target:current['revision']}, '撤回确认')
    task = place_review.pending(inbox.store, 'stone', 40)
    assert task[0] == job
    with pytest.raises(ValueError):
        place_review.review(SimpleNamespace(ask=lambda *args: {}), inbox.store, 'stone', task, 40)
    assert not place_review.pending(inbox.store, 'stone', 339)
    assert place_review.pending(inbox.store, 'stone', 340)[0] == job
