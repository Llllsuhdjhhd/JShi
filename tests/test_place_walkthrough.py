"""Exercise the live field and controlled geometry in isolated journals."""
import json

import pytest

from jshi.situation import field_journal as journal, field_places as places, place_dialogue
from jshi.situation import place_resolution as resolution, place_segments as segments
from jshi.situation import place_walkthrough
from tests.test_place_grounding import finding, live, submit
from tests.test_place_recall_independence import picture
from tests.test_place_segments import played, see, tell


S = 'stone'
TOUR = '刚才我带你在这个房间转了一圈。'


def photos(worker):
    worker.original = lambda _, key: picture(left=int(key[1:]) % 2, top=int(key[1:]) % 3, dark=20+int(key[1:]))


def shot(worker, n, *, session='s', change=False):
    return see(worker, n, f'独立所见 {n}', session=session, independent_view=True,
               place_relation='changed' if change else 'same')


def geometry(monkeypatch, *pairs):
    good = {frozenset((f'f{i}',f'f{j}')) for i,j in pairs}
    monkeypatch.setattr(resolution, 'strong_overlap', lambda db,s,a,b: frozenset((a,b)) in good)


@pytest.mark.parametrize('status', ['unknown','provisional'])
def test_unattributed_home_can_prompt_an_anchored_confirmation_but_cannot_write(live, status):
    photos(live)
    frame = shot(live, 1)
    tell(live, 2, '这是我家。', status=status)
    submit(live, finding('这是我家。', home='本人家', relation='仅住宅', noun=''))
    with live.store._transaction(write=True) as db:
        assert not places.current_visit(db, S, 's', 3)
        assert not db.execute('select 1 from field_profiles').fetchone()
        assert not segments.owner(db, S, frame)['home']
        blocked, ref, cue = place_dialogue.candidate(db, S, 's', 3, 30)
        assert not blocked and cue['text']=='这里是你家吗？' and ref['target']==frame
        place_dialogue.offered(db, S, 's', ref, 3)
        assert place_dialogue.candidate(db, S, 's', 4, 30)[0]
    played(live, 4, text=cue['text'])
    tell(live, 5, '对，是我家。')
    submit(live, finding('对，是我家。','回答已播问题', home='本人家', relation='仅住宅', noun=''))
    with live.store._transaction() as db:
        assert segments.owner(db, S, frame)['home_name']=='lux家'
        assert db.execute('select count(*) from field_place_visits').fetchone()[0]==1


@pytest.mark.parametrize('fault', ['none','no_quote','bad_quote','no_return','no_support','moved','held','other'])
def test_tour_requires_closed_pan_explicit_scope_and_distinct_support(live, monkeypatch, fault):
    photos(live)
    start = shot(live, 1)
    extra = shot(live, 3)
    support = shot(live, 5, change=fault=='moved')
    target = shot(live, 7)
    with live.store._transaction(write=True) as db:
        segments.start(db, S, 's', 7, target, '视角中断')
        if fault=='held':
            segments.revise(db, S, {support:0}, None, [support], '待核对')
        if fault=='other':
            segments.attach(db, S, [support], places.new_unit(db, S, category='走廊'))
    geometry(monkeypatch, *(([(1,7)] if fault!='no_return' else []) +
                           ([(3,5)] if fault!='no_support' else [])))
    tell(live, 8, TOUR)
    quote = {'bad_quote':'这句从没说过','no_quote':''}.get(fault, TOUR)
    submit(live, dict(finding(TOUR), 环看原话=quote, 同室补图=['景3']))
    with live.store._transaction(write=True) as db:
        room = segments.owner(db, S, target)['room']
        assert room
        assert bool(segments.owner(db, S, extra)['room']) == (fault=='none')
        assert segments.owner(db, S, support)['room'] != room
        if fault in ('none','bad_quote','no_quote','no_support'):
            assert segments.owner(db, S, start)['room'] == room
        else:
            assert not segments.owner(db, S, start)['room']
        if fault=='none':
            assert (S,'f5') in journal._protected_frames(db)
            assert segments.owner(db, S, extra)['room']==room
            segments.revise(db, S, {support:0}, None, [support], '核对后暂停')
            assert segments.owner(db, S, extra)['held']
            assert not segments.frame_eligible(db, S, 'f3', room)


@pytest.mark.parametrize('risk', ['none','conflict','quarantine','late_withdrawal','no_second_witness'])
def test_old_reference_needs_corroborated_unique_raw_geometry(live, monkeypatch, risk):
    photos(live)
    old, duplicate = (shot(live, n, session='old') for n in (1,2))
    one, two, broader, closeup = (shot(live, n) for n in (10,12,14,40))
    with live.store._transaction(write=True) as db:
        room = places.new_unit(db,S,category='书房')
        segments.attach(db,S,[old],room)
        if risk=='quarantine':
            db.execute("insert into field_place_quarantine values(?,?,'test')",(S,room))
        if risk=='conflict':
            segments.attach(db,S,[duplicate],places.new_unit(db,S,category='卧室'))
        for n, ident in ((14,broader),(40,closeup)):
            segments.start(db,S,'s',n,ident,'视角中断')
    pairs = [(40,14),(14,12),(14,10),(10,1),(10,2),(12,2)]
    if risk!='no_second_witness':
        pairs.append((12,1))
    geometry(monkeypatch,*pairs)
    if risk=='late_withdrawal':
        prepare = place_walkthrough.prepare
        def revoke(*a):
            proof = prepare(*a)
            with live.store._transaction(write=True) as db:
                db.execute("delete from field_frames where frame='f12'")
            return proof
        monkeypatch.setattr(place_walkthrough,'prepare',revoke)
    tell(live,41,'这是一个房间。')
    submit(live,finding('这是一个房间。'))
    with live.store._transaction() as db:
        latest = segments.owner(db,S,closeup)
        if risk in ('conflict','late_withdrawal'):
            assert not latest['room']
            assert db.execute('select 1 from field_facts where kind="疑问"').fetchone()
        elif risk=='none':
            assert all(segments.owner(db,S,i)['room']==room for i in (one,two,broader,closeup))
            assert db.execute('select count(*) from field_profiles').fetchone()[0]==1
            cited = db.execute('select basis from field_place_assignments where input_id=?',(closeup,)).fetchone()[0]
            assert {old,one,two,broader,closeup} <= set(json.loads(cited))
        else:
            assert latest['room'] != room


def test_delayed_new_angle_uses_direct_anchor_but_not_its_children(live,monkeypatch):
    photos(live)
    first = shot(live,1)
    second = shot(live,31)
    third = shot(live,40)
    geometry(monkeypatch,(1,31),(31,40))
    with live.store._transaction(write=True) as db:
        room = places.new_unit(db,S,category='房间')
        segments.attach(db,S,[first],room)
        segments.start(db,S,'s',31,second,'视角中断')
        proof = resolution.prepare_growth(db,S,[second])
        resolution.grow(db,S,proof)
        assert segments.owner(db,S,second)['room']==room
        assert not resolution.prepare_growth(db,S,[third])


@pytest.mark.parametrize('dispute',[False,True])
def test_large_history_checks_recent_and_older_candidates_with_a_fixed_budget(live,monkeypatch,dispute):
    photos(live)
    refs = [shot(live, n, session='prior') for n in range(1,21)]
    shot(live,31)
    latest = shot(live,32)
    with live.store._transaction(write=True) as db:
        for ident in refs:
            room = places.new_unit(db,S,category='房间')
            segments.attach(db,S,[ident],room)
    checked = set()
    def matches(db,subject,a,b):
        lo,hi = sorted((int(a[1:]),int(b[1:])))
        if lo<=20:
            checked.add(lo)
        return lo==31 or lo==20 or dispute and lo==19
    monkeypatch.setattr(resolution,'strong_overlap',matches)
    tell(live,33,'这是一个房间。')
    submit(live,finding('这是一个房间。'))
    with live.store._transaction() as db:
        assert len(checked)==12 and min(checked)<17
        assert segments.owner(db,S,latest)['room']==(None if dispute else room)
        assert db.execute('select count(*) from field_profiles').fetchone()[0]==20
