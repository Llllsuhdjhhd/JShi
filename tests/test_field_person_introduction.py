"""Follow-up speech, appearance and speaker identity are independent evidence."""
from contextlib import closing
import json
import sqlite3

import pytest

from jshi.situation import field_journal as journal, field_live as live
from jshi.situation.identity_commit import guard
from tests.test_field_speaker_attribution import person


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.row_factory = sqlite3.Row
        journal.initialize(conn)
        yield conn


def add(db, at, text, *, speaker='OBJ-lux', source='交谈陈述', meta=None, done=False):
    if source == '交谈陈述':
        label = speaker.removeprefix('OBJ-') if speaker else ''
        base = dict(speaker_object=speaker, speaker_status='confirmed' if speaker else 'unknown',
                    owners={speaker:label} if speaker else {}, speaker_words=text)
        text = (label or '对方') + '说：' + text
        meta = {**base, **(meta or {})}
    ins = db.execute("""insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                     values('stone','s',?,?,'近期经过',?,?,?,?,'field',1,?)""",
                     (source, str(at), at, at, text, journal.pack(meta or {}), done))
    return dict(db.execute('select * from field_inputs where id=?',(ins.lastrowid,)).fetchone())


def commit(db, batch, actions, targets=None):
    assert journal.commit_field(db, 'stone', 's', batch, targets or {}, actions, journal.version(db,'stone'))


def observe(db, at, owner, side, track, *, start=1, run='r', disputed=False):
    row = add(db, at, f'两人同框，{owner}在画面{side}。', source='慢看')
    segment = dict(track=track, run=run, start=start, conflict=disputed, **{'from':at, 'to':at})
    binding = {'state':'待核','segment':segment}
    item = person(owner, 实见人体=True, 依据性质='目击', 轨迹对应=binding,
                  细项={'在场':'可见','身份':'待核','位置':side})
    commit(db, {'E1':row}, {'E1':[item]})
    return dict(db.execute('select * from field_facts where last_seen=?',(at,)).fetchone())


def decline():
    return {'操作':'不写','依据':['E1']}


def test_reference_after_played_question_never_changes_introducer_or_binds_disputed_face(db):
    # Three real utterances, reduced to their relevant time and evidence relationships.
    first = add(db, 12, '他叫陆广啊？你不认识吗？')
    commit(db, {'E1':first}, {'E1':[decline()]})
    alias = add(db, 18, '他名字叫淘气包陆广。')
    commit(db, {'E1':alias}, {'E1':[decline()]})
    assert not db.execute('select 1 from field_identity_claims').fetchone()
    speaker = observe(db, 23, 'lux', '左侧前景', 1)
    guest = observe(db, 24, '右侧男孩', '画面右侧', 21, disputed=True)
    add(db, 29, '', speaker='', meta={'played_words':'陆广？现在画面里右边戴眼镜的这位，我还对不上就是本人。'}, done=True)
    rows = [add(db,31,'他就是陆广。'), add(db,41,'对，他很稳定的，要么就是79，要么就是81这样子。'),
            add(db,51,'八十大师，号称八大师。')]
    batch = {f'E{i}':row for i,row in enumerate(rows,1)}
    actions = {k:[person('lux', 操作='补充',目标='F1',依据=list(dict.fromkeys(('E1',k))),
                         内容='lux发言指认左侧男子为陆广。',细项={'身份':'lux，指认左侧男子为陆广'})] for k in batch}
    commit(db,batch,actions,{'F1':speaker,'F2':guest})
    assert dict(db.execute("select * from field_facts where id=?", (speaker['id'],)).fetchone()) == speaker
    assert dict(db.execute("select * from field_facts where id=?", (guest['id'],)).fetchone()) == guest
    claim, = map(dict,db.execute("select * from field_identity_claims"))
    assert (claim['fact'],claim['introducer'],claim['source'],claim['name']) == (guest['id'],'lux','他人介绍','陆广')
    assert json.loads(claim['faces']) == []
    assert json.loads(claim['evidence']) == {'input':rows[0]['id'],'speaker_object':'OBJ-lux','speaker_status':'confirmed'}
    with pytest.raises(ValueError,match='介绍者'):
        guard(claim, {'决定':'对应已有','档案':'P1'}, {'profiles':{'P1':'OBJ-lux'}})
    assert not db.execute("select 1 from field_fact_evidence where input>=?",(rows[0]['id'],)).fetchone()


@pytest.mark.parametrize('condition', ['two','stale','uncertain','question','negation','job','assistant','nickname','foreign'])
def test_uncertain_referent_or_untrusted_name_never_binds(db, condition):
    observe(db, 10, 'lux', '左侧', 1)
    observe(db, 11, '少年', '画面右侧', 21)
    if condition == 'two':
        observe(db,12,'男孩','前景',22)
    if condition == 'foreign':
        add(db, 12, '他叫陆广。',speaker='OBJ-a',done=True)
    words = {'question':'他叫陆广吗？','negation':'他不是陆广。','job':'他就是老师。','assistant':'',
             'nickname':'他名字叫淘气包陆广。','foreign':'他就是陆广。'}.get(condition,'他名字叫陆广。')
    row = add(db, 35 if condition == 'stale' else 13, words, speaker='' if condition=='uncertain' else 'OBJ-lux',
              meta={'played_words':'他叫陆广。'} if condition=='assistant' else {})
    commit(db, {'E1':row}, {'E1':[decline()]})
    assert not db.execute('select 1 from field_identity_claims').fetchone()
    if condition in ('two','uncertain','stale','nickname'):
        assert '人物介绍待核' in db.execute('select receipt from field_inputs where id=?',(row['id'],)).fetchone()[0]


def test_discarded_simple_third_party_introduction_is_submitted_only_once(db):
    observe(db, 10, 'lux', '左侧', 1)
    guest = observe(db, 11, '少年', '画面右侧', 21)
    row = add(db, 12, '他名字叫陆广。')
    for _ in range(2):
        commit(db, {'E1':row}, {'E1':[decline()]})
    claim, = db.execute('select * from field_identity_claims')
    assert claim['fact']==guest['id'] and claim['name']=='陆广' and claim['status']=='pending'


@pytest.mark.parametrize('change',['same','track','run','start','conflict'])
def test_new_description_reuses_only_an_exact_safe_segment_when_two_people_present(db,change):
    observe(db,10,'儿童','前景',14)
    observe(db,11,'前景男孩','右侧',21 if change=='track' else 14, run='next' if change=='run' else 'r',
            start=5 if change=='start' else 1, disputed=change=='conflict')
    assert len(db.execute("select * from field_facts where active=1 and kind='人物现况'").fetchall()) == (1 if change=='same' else 2)


def test_tracker_after_organizer_keeps_one_anonymous_card_and_no_false_identification(db):
    boy = observe(db, 10, '前景男孩', '右侧', 14)
    live.note_tracks(db,'stone','s',11,{'capture_id':'cam','tracks':[dict(track=14,presence='present',segment_start=1)],
                                       'segments':[dict(run='r',track=14,start=1)]})
    one, = live.read(db,'stone','s',12)['people']
    assert one['fact_id']==boy['id'] and not one['object_id'] and one['presence_at']==11


def test_question_alone_cannot_be_promoted_by_a_mislabeled_model_answer(db):
    guest = observe(db, 11, '少年', '画面右侧', 21)
    row = add(db, 12, '他叫陆广啊？你不认识吗？')
    item = person('少年', 操作='补充', 目标='F1', 称呼='陆广', 称呼来源='他人介绍', 介绍人='lux')
    commit(db, {'E1':row}, {'E1':[item]}, {'F1':guest})
    assert not db.execute('select 1 from field_identity_claims').fetchone()


def test_joint_citation_never_loses_the_introducer(db):
    first = add(db, 10, '他叫陆广。')
    second = add(db, 11, '他就是陆广。')
    item = person('少年', 称呼='陆广', 称呼来源='他人介绍', 介绍人='lux')
    journal._remember_identity_claim(db, 'stone', 's', 1, item, [first,second])
    claim, = map(dict, db.execute('select * from field_identity_claims'))
    assert json.loads(claim['evidence'])['speaker_object'] == 'OBJ-lux'
    with pytest.raises(ValueError,match='介绍者'):
        guard(claim, {'决定':'对应已有','档案':'P1'}, {'profiles':{'P1':'OBJ-lux'}})


@pytest.mark.parametrize('words', [
    '他叫外卖。', '他叫我。', '她叫了一声。', '他叫出租车。', '他叫小明来。', '他叫小王开会。',
    '他叫小明吗', '他叫小明吗？', '他叫陆广。',
])
def test_ambiguous_verb_alone_is_never_an_automatic_identity_even_on_repeat(db, words):
    observe(db, 10, 'lux', '画面左侧', 1)
    observe(db, 11, '右侧男孩', '画面右侧', 21)
    for at in (12,13):
        row = add(db, at, words)
        commit(db, {'E1':row}, {'E1':[decline()]})
        assert '人物介绍' not in db.execute('select receipt from field_inputs where id=?',(row['id'],)).fetchone()[0]
    assert not db.execute('select 1 from field_identity_claims').fetchone()


def test_organizer_can_still_explicitly_recognize_a_third_party_name(db):
    guest = observe(db, 11, '少年', '画面右侧', 21)
    row = add(db, 12, '他叫陆广。')
    item = person('少年', 操作='补充', 目标='F1', 称呼='陆广', 称呼来源='他人介绍', 介绍人='lux')
    commit(db, {'E1':row}, {'E1':[item]}, {'F1':guest})
    claim, = db.execute("select * from field_identity_claims")
    assert claim['name'] == '陆广' and claim['fact'] == guest['id']
