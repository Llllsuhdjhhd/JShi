"""Real field intake and a controlled model claim. No deployment data or inference."""
import json

import pytest

from jshi.situation import field_places, field_journal, place_recall, place_segments as segments
from tests.test_field_speaker_attribution import spoken, inputs
from tests.test_place_grounding import live, finding, submit
from tests.test_place_recall_independence import picture
from tests.test_place_segments import see, tell, played


QUESTION = '前两天你跟我说过家里这间比较小，拿来堆杂物的，是不是就是这间？'
REPLY = '哦，是的，我我我说了，就是你说的对，就是这个房间，你认识，你记得是吧？'


def history(worker):
    worker.original = lambda _, k: picture(dark=10 + int(k[1:]) % 90)
    earlier = see(worker, 1, session='old', independent_view=True)
    with worker.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', anchor='home:OBJ-lux', category='住宅')
        field_places.bind(db, 'stone', home, 'lux家', [earlier])
        room = field_places.new_unit(db, 'stone', category='房间', parent=home, anchor='stuff')
        segments.attach(db, 'stone', [earlier], room, basis=[earlier], reason='原件确认')
        place_recall.remember(db, room, 'stone', [dict(db.execute('select * from field_inputs where id=?', (earlier,)).fetchone())])
    return room


def recognized(worker, at, anchor='stuff'):
    ident = see(worker, at, independent_view=True, place_relation='same', place_recall='matched',
                recognized_unit=anchor, unit_basis='门把手和墙角插座相对位置一致')
    with worker.store._transaction(write=True) as db:
        segments.recognize(db, 'stone', ident, anchor)
    return ident


def confirm(worker, at, words, *, quote=None, speaker='lux', scope='眼前', relation='同一处'):
    worker.record_dialogue_turn('stone', 's', str(at), at, utterances=[spoken(at, speaker, words)])
    n = sum(r['source']=='交谈陈述' for r in inputs(worker))
    submit(worker, finding(quote or words, scope, relation=relation, key=f'E{n}'))


@pytest.mark.parametrize('scope,relation', [('眼前','同一处'), ('回答已播问题','同一处'), ('回答已播问题','本处')])
def test_direct_reply_uses_checked_room_and_only_promotes_matching_observation(live, scope, relation):
    room = history(live)
    before = recognized(live, 4)
    current = recognized(live, 8)
    played(live, 9, text='我说的是不是这间？')
    latest = see(live, 10, place_relation='same')
    confirm(live, 11, '对，就是这个房间。', scope=scope, relation=relation)
    with live.store._transaction() as db:
        visit = field_places.current_visit(db, 'stone', 's', 11)
        assert visit and visit['room'] == room and not visit['home']
        assert segments.owner(db, 'stone', before)['tentative']
        assert not segments.owner(db, 'stone', current)['tentative']
        assert not segments.owner(db, 'stone', latest)['room']
        assert db.execute('select reply from field_place_answers').fetchone()[0]
        assert db.execute("select count(*) from field_profiles where kind='place'").fetchone()[0] == 2
    state = live.store.current('stone', 's')['field_state']
    card = field_journal.view(state, 2000)
    assert '已确认（未命名房间，档案归属lux家）' in card['现场清晰度']
    assert card['实时现场']['空间']['档案归属'] == 'lux家'
    assert '住宅' not in card['实时现场']['空间']


def test_explicit_later_statement_references_played_comparison_not_an_unplayed_followup(live):
    room = history(live)
    first = recognized(live, 17)
    played(live, 35, text=QUESTION)
    see(live, 36, place_relation='same', place_recall='unknown')
    played(live, 82, text='左边白墙旁有白色金属网格架，右边堆着黑色行李箱和纸箱。')
    played(live, 83, actual=False, text='我说的是不是这间？')
    previous = recognized(live, 107)
    current = recognized(live, 138)
    played(live, 143, text='我在听。刚才你问的那些杂物，我已经答过了。')
    # The recognizer had not committed this frame at the time of the reply.
    pending = see(live, 144, independent_view=True, place_relation='same')
    latest = see(live, 146, place_relation='same')
    confirm(live, 149, REPLY, quote='就是这个房间，')
    with live.store._transaction() as db:
        visit = field_places.current_visit(db, 'stone', 's', 149)
        assert not segments.owner(db, 'stone', pending)['room']
        assert segments.owner(db, 'stone', previous)['tentative']
        basis = db.execute('select basis from field_place_assignments where input_id=? and tentative=0', (current,)).fetchone()
        assert basis and {first, previous, current} <= set(json.loads(basis[0]))

        assert visit and visit['room'] == room and not visit['home']
        assert segments.owner(db, 'stone', first)['tentative']
        assert not segments.owner(db, 'stone', current)['tentative']
        assert not segments.owner(db, 'stone', latest)['room']
        assert [tuple(r) for r in db.execute('select words,reply from field_place_answers')] == [(QUESTION, None)]


@pytest.mark.parametrize('case', ['not_played','wrong_question','wrong_speaker','one_match','same_pixels',
    'negated','question','newer_unknown','other_room','cut','expired','deleted','revoked','unconfirmed','unclear'])
def test_tentative_match_cannot_confirm_itself(live, case):
    room = history(live)
    before = recognized(live, 4)
    if case == 'same_pixels':
        live.original = lambda *_: picture(dark=14)
    if case != 'one_match':
        recognized(live, 8)
    played(live, 9, actual=case!='not_played', text='纸杯还在吗？' if case=='wrong_question' else QUESTION)
    if case == 'newer_unknown':
        see(live, 10, place_relation='same', place_recall='unknown')
    if case == 'cut':
        see(live, 10, place_relation='changed')
    if case == 'other_room':
        with live.store._transaction(write=True) as db:
            field_places.new_unit(db,'stone',anchor='other',parent=field_places.unit(db,'stone',room)['parent'])
        recognized(live, 10, 'other')
    if case == 'deleted':
        with live.store._transaction(write=True) as db:
            db.execute("delete from field_frames where frame='f1'")
    if case == 'revoked':
        with live.store._transaction(write=True) as db:
            revision = segments.owner(db, 'stone', before)['revision']
            segments.revise(db, 'stone', {before:revision}, None, [before], '归属待核')
    words = {'negated':'不是这个房间。','question':'就是这个房间吗？', 'unclear':'这个房间有点乱。'}.get(case, '就是这个房间。')
    if case == 'unconfirmed':
        tell(live, 11, words, status='provisional')
        submit(live, finding(words, relation='同一处'))
    else:
        confirm(live, 44 if case=='expired' else 11, words, quote='这个房间', speaker='luguang' if case=='wrong_speaker' else 'lux')
    with live.store._transaction() as db:
        assert not field_places.current_visit(db, 'stone', 's', 200)
        assert not db.execute("select 1 from field_place_statements").fetchall()


@pytest.mark.parametrize('question,words', [
    ('你说的不是这间吗？', '对，就是这个房间。'),
    ('你说的是隔壁，还是这间？', '是这个房间。'),
    ('我说的是不是这间？', '对，就是这个房间吗？'),
    ('我说的是不是这间？', '对，就是这个房间，不对，是隔壁。'),
])
def test_question_or_interrupted_correction_does_not_create_authority(live, question, words):
    history(live)
    recognized(live, 4)
    recognized(live, 8)
    played(live, 9, text=question)
    confirm(live, 11, words, quote='这个房间')
    with live.store._transaction() as db:
        assert not field_places.current_visit(db, 'stone', 's', 11)


@pytest.mark.parametrize('case', ['denied', 'uncited','stale','other_question','same_view_after_cut','later_explicit'])
def test_delayed_echo_needs_explicit_restatement_and_unbroken_evidence(live, case):
    history(live)
    recognized(live, 4)
    played(live, 9, text=QUESTION)
    if case == 'denied':
        tell(live, 22, '不是这间。')
        submit(live)
    if case == 'other_question':
        played(live, 27, text='这里是哪一间？')
    if case == 'same_view_after_cut':
        see(live, 35, place_relation='changed')
    at = 150 if case=='stale' else 50
    recognized(live, at - 6)
    recognized(live, at - 3)
    words = '就是这个房间。' if case=='uncited' else '你说的对，就是这个房间，你还记得吗？'
    confirm(live, at, words, quote='就是这个房间')
    with live.store._transaction() as db:
        visit = field_places.current_visit(db, 'stone', 's', at)
        assert bool(visit) == (case == 'later_explicit')
