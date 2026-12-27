"""Walkthroughs with out-of-order field and archive decisions, using isolated journals."""
import json

import pytest

from jshi.situation import field_journal as journal
from tests.test_place_recall_independence import picture
from jshi.situation import field_batch, field_experience, field_places as places, place_resolution as res
from jshi.situation import place_segments as segments
from tests.test_place_archive_evidence import new, observe, store, version
from tests.test_place_grounding import finding, live, submit
from tests.test_place_segments import see, tell

S = 'stone'


def pan(db, n):
    observe(db, n, color=None, extra={'independent_view':True})
    journal.save_pixels(db,S,{f'private-frame-{n}':picture(left=n==1,top=n==2,dark=20+n)})
    if n > 1:
        segments.start(db, S, 's', n, n, '视角中断')


def decision(db, n):
    return json.loads(db.execute("select meta from field_inputs where source='交谈陈述' and captured=?", (n,)
                      ).fetchone()[0])['place_decision']


@pytest.mark.parametrize('change', ['', '杂物间', '又到了另一处'])
def test_description_cannot_split_the_room_even_if_relation_is_wrong(live, change):
    see(live, 1)
    tell(live, 2, '这是所在的房间')
    submit(live, finding('这是所在的房间'))
    other = see(live, 3, marker=2)
    words = '有点像个杂物间'
    tell(live, 4, words)
    wrong = finding(words, relation='另一处', noun='杂物间', name='杂物间')
    submit(live, dict(wrong, 换处原话=change))
    with live.store._transaction() as db:
        assert decision(db,4)['pending'] == res.UNCERTAIN
        assert db.execute("select count(*) from field_profiles").fetchone()[0] == 1
        assert not db.execute("select * from field_place_relations").fetchall()
        assert not segments.owner(db, S, other)['room']


@pytest.mark.parametrize('reverse', [True, False])
def test_late_archive_and_late_statement_use_one_room(live, monkeypatch, reverse):
    monkeypatch.setattr(res, 'strong_overlap', lambda *args: True)
    with live.store._transaction(write=True) as db:
        pan(db, 1)
        pan(db, 2)
    def archive():
        with live.store._transaction(write=True) as db:
            version(db,[1],number=100)
        field_experience.review(live.store,S,lambda *a,**kw:new(场所概念词='卧室'),preferred_lane='place')
    def speech():
        words = '现在到了另一个房间，刚才只是路过洗手台'
        tell(live,3,words)
        submit(live,dict(finding(words, relation='另一处',code='景1',terms=['洗手台']),换处原话='到了另一个房间'))
    for action in ([speech,archive] if reverse else [archive,speech]):
        action()
    with live.store._transaction() as db:
        current = places.current_visit(db,S,'s',3)
        assert current and current['room']
        assert current['room'] == segments.owner(db,S,1)['room'] == segments.owner(db,S,2)['room']
        assert [tuple(r) for r in db.execute('select category,name from field_profiles')] == [('卧室','')]


def test_first_confirmed_archive_assignment_during_model_call(live):
    ident = see(live,1)
    tell(live,2,'这里是书房')
    original = live.ask
    original.claims = [finding('这里是书房',noun='书房',name='书房')]
    def concurrent(*a,**kw):
        with live.store._transaction(write=True) as db:
            room = places.new_unit(db,S,category='房间')
            segments.attach(db,S,[ident],room)
        return original(*a,**kw)
    live.ask = concurrent
    submit(live)
    with live.store._transaction() as db:
        assert places.current_visit(db,S,'s',2)['room_name']=='书房'
        assert db.execute("select count(*) from field_profiles").fetchone()[0]==1


@pytest.mark.parametrize('risk', ['ok','tentative','conflict','revoked','restart','withdrawn','model'])
def test_only_direct_unique_live_evidence_grows_gallery(store, monkeypatch, risk):
    monkeypatch.setattr(res, 'strong_overlap', lambda *args: True)
    with store._transaction(write=True) as db:
        a,b = (places.new_unit(db,S,category='卧室') for i in range(2))
        for i in range(1,4):
            pan(db,i)
        proof = segments.attach(db,S,[1],a,reason='原图复认' if risk=='tentative' else '原件确认')
        if risk=='restart':
            db.execute("update field_place_segments set reason='采集重启' where first_input=2")
        pending = res.prepare_growth(db,S,[3])
        if risk in ('tentative','restart'):
            assert pending is None
        else:
            assert pending
        if risk=='conflict':
            segments.attach(db,S,[2],b)
        if risk=='revoked':
            segments.revise(db,S,proof,None,[1],'归属撤销')
        if risk=='withdrawn':
            db.execute('delete from field_frames where frame=?',('private-frame-1',))
        res.grow(db,S,pending,recognized=places.unit(db,S,b)['anchor'] if risk=='model' else '')
        assert segments.owner(db,S,3)['room'] == (a if risk=='ok' else None)
        if risk=='ok':
            segments.revise(db,S,proof,None,[1],'被撤回')
            assert segments.owner(db,S,3)['held']
            assert not segments.frame_eligible(db,S,'private-frame-3',a)
            pan(db,4)
            assert not res.prepare_growth(db,S,[4])


def test_deny_only_exact_area_with_history_and_real_revisions(store):
    with store._transaction(write=True) as db:
        observe(db,1)
        observe(db,2)
        observe(db,3,source='交谈陈述',text='这个杂物间不算一个房间')
        a = places.new_unit(db,S,category='浴室')
        b = places.new_unit(db,S,category='房间')
        places.bind(db,S,b,'杂物间',[3])
        segments.attach(db,S,[1],a)
        segments.attach(db,S,[2],b)
        with pytest.raises(ValueError):
            places.deny_room(db,S,'s',3,'洗手台','',3)
        assert places.deny_room(db,S,'s',3,'杂物间','',3)==b
        assert segments.owner(db,S,1)['room']==a
        assert segments.owner(db,S,2)['held']
        assert not places.available(db,S,b)
        assert db.execute("select count(*) from field_place_assignments where input_id=2").fetchone()[0]==2


def test_due_dialogue_not_starved_by_newer_camera_alarms(store):
    with store._transaction(write=True) as db:
        observe(db,1)
        observe(db,2,source='交谈陈述',extra={'speaker_words':'这边是卧室'})
        observe(db,6,extra={'observed_since':5, 'capture_id':'capture'})
        db.execute("update field_inputs set done=0,urgent=(id=6) where id in (2,6)")
        job,_ = field_batch.choose(db,7)
        assert [r['id'] for r in job[2]]==[2]


def test_join_fragmented_introduction_with_two_originals(live):
    first = see(live,1)
    tell(live,2,'带你到了新的地方，你现在')
    with live.store._transaction(write=True) as db:
        db.execute("update field_inputs set meta=json_set(meta,'$.more_speech',1) where captured=2")
    second = see(live,3,place_relation='same')
    tell(live,4,'在的这个房间')
    submit(live, finding('带你到了新的地方',noun=''),finding('在的这个房间',key='E2',name='房间'))
    assert live.calls[0][0]['新材料']['E2']['接续前句']=='E1'
    with live.store._transaction() as db:
        assert decision(db,2)['target']==first and 'pending' not in decision(db,2)
        assert decision(db,4)['continued_target']==first
        a,b = (segments.owner(db,S,i) for i in (first,second))
        assert a['room'] and a['room']==b['room'] and not b['room_name']


def test_provisional_voice_cannot_borrow_last_confirmed_owner(live):
    see(live,1)
    tell(live,2,'这里是书房')
    submit(live, finding('这里是书房',noun='书房'))
    see(live,3,marker=2)
    tell(live,4,'这是我家',status='provisional')
    submit(live)
    assert '地点指认' not in live.calls[-1][1]['schema']['properties']
    with live.store._transaction() as db:
        assert not db.execute("select 1 from field_profiles where category='住宅'").fetchone()


def test_backfill_selects_only_uncontested_confirmed_anchors(store):
    with store._transaction(write=True) as db:
        room = places.new_unit(db,S,category='房间')
        for n in range(1,4):
            observe(db,n,color=None)
        segments.attach(db,S,[1,2],room)
        segments.attach(db,S,[3],room,reason='原图复认')
        segments.revise(db,S,{2:segments.owner(db,S,2)['revision']},None,[2],'暂停')
        assert res.missing_anchors(db,S) == ['private-frame-1']
        db.execute("insert into field_place_quarantine values(?,?,'test')",(S,room))
        assert res.missing_anchors(db,S)==[]
