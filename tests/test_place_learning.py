"""Collect while the location is known, even when the live organizer cannot run."""
import json
import time

import pytest

from jshi.situation import field_journal as journal, place_learning as learning, place_overlap
from jshi.situation import place_resolution as resolution, place_segments as segments
from tests.test_place_grounding import live, finding, submit
from tests.test_place_reference_growth import active, observe, room, store, SUBJECT as S
from tests.test_place_recall_independence import picture
from tests.test_place_walkthrough import geometry, photos, shot, tell


def drain(store):
    learned = []
    for _ in range(40):
        with store._transaction() as db:
            job = learning.pending(db)
        if not job:
            return learned
        if result := learning.process(store, *job):
            learned.append(result)
    pytest.fail('local learning failed to drain')


def sample(db, n, *, session='s', data=None, **extra):
    observe(db, n, session=session, color=None, extra={'independent_view':True, **extra})
    if data is None:
        data = picture(left=bool(n % 2), top=bool(n % 3), dark=20+n)
    if data:
        journal.save_pixels(db, S, {f'private-frame-{n}':data})


def anchor(db):
    target = room(db)
    sample(db, 1)
    segments.revise(db, S, {1:0}, target, [1], '原件确认')
    return target


@pytest.mark.parametrize('timing', ['before', 'after', 'returned_pixels'])
def test_opportunity_survives_coalescing_or_organizer_outage(live, monkeypatch, timing):
    photos(live)
    root = shot(live, 1)
    tell(live, 2, '这是我的书房。')
    before = timing == 'before'
    if before:
        more = shot(live, 3)
    submit(live, finding('这是我的书房。', noun='书房'))
    if not before:
        more = shot(live, 3)
    geometry(monkeypatch, (1,3), (3,6))
    distractor = shot(live, 6)
    with live.store._transaction(write=True) as db:
        assert segments.owner(db, S, root)['room']
        if timing=='returned_pixels':
            db.execute("delete from field_frames where frame='f3'")
        # An organizer would have taken the last row, or dropped the older image.
        db.execute("update field_inputs set done=1 where id=?", (more,))
    live.review_retry = live.field_retry = time.time()+300
    job, _ = live._next('review')
    assert job[0]=='place_learning' and job[2][0]['input_id']==more
    if timing=='returned_pixels':
        assert drain(live.store)==[]
        live._restore_originals(S,'s',{'E1':{'source':'慢看'}},{'E1':{'sample_frame':'f3'}},6)
    assert drain(live.store)==[more]
    assert len(live.calls)==1
    with live.store._transaction() as db:
        target = segments.owner(db, S, root)['room']
        assert active(db)=={(target,'f1'),(target,'f3')}
        assert not segments.owner(db,S,distractor)['room']
        assert json.loads(segments._latest(db,S,more)['basis'])==[root,more]


@pytest.mark.parametrize('case',['same_guess','other_guess','same_pixels','restart','mask','correction',
                                 'after_boundary','new_room','unrelated','carried','changed'])
def test_requires_valid_direct_ownership_and_new_pixels(store,monkeypatch,case):
    with store._transaction(write=True) as db:
        target = anchor(db)
        opts = {
            'same_pixels': {'data':picture(left=True,top=True,dark=21)},
            'restart': {'capture_id':'different'},
            'changed': {'place_relation':'changed'},
            'carried': {'independent_view':False},
            'mask': {'tracks':[{'box':[0,0,.98,1]}]},
        }.get(case,{})
        sample(db, 3, **opts)
        if case=='same_guess':
            segments.recognize(db,S,3,'study')
        if case=='other_guess':
            room(db,'living')
            segments.recognize(db,S,3,'living')
        if case=='new_room':
            sample(db, 4)
            segments.attach(db,S,[4],room(db,'living'))
    def compare(*args):
        # If the SIFT check is ever moved under BEGIN IMMEDIATE this would deadlock.
        if case=='correction':
            with store._transaction(write=True) as other:
                segments.revise(other,S,{1:segments.owner(other,S,1)['revision']},None,[1],'重核')
        return case!='unrelated'
    monkeypatch.setattr(resolution,'strong_overlap',compare)
    accepted = case in ('same_guess','after_boundary')
    assert drain(store)==([3] if accepted else [])
    with store._transaction(write=True) as db:
        if case=='after_boundary':
            segments.start(db,S,'s',3,3,'换场')
            assert segments.owner(db,S,3)['held']
        assert ((target,'private-frame-3') in active(db)) == (case=='same_guess')
        if case=='other_guess':
            assert segments.owner(db,S,3)['tentative']


@pytest.mark.parametrize('witness',['both','one','same_picture','withdrawn','late_cut','next_generation'])
def test_only_original_tour_views_may_pair(live, monkeypatch, witness):
    photos(live)
    left = shot(live,1)
    right = shot(live,2)
    root = shot(live,3)
    geometry(monkeypatch, (1,3), (2,3))
    tell(live,4,'这是一个房间。')
    submit(live,finding('这是一个房间。'))
    drain(live.store)
    angle = shot(live,6)
    pairs = [(1,6)]
    if witness!='one':
        pairs.append((2,6))
    geometry(monkeypatch,*pairs)
    with live.store._transaction(write=True) as db:
        if witness=='same_picture':
            db.execute("update field_frames set hash=(select hash from field_frames where frame='f1') where frame='f2'")
    assert drain(live.store)==([] if witness in ('one','same_picture') else [angle])
    if witness in ('one','same_picture'):
        return
    with live.store._transaction(write=True) as db:
        assert json.loads(segments._latest(db,S,angle)['basis'])==[root,angle,right,left]
        if witness=='withdrawn':
            db.execute("delete from field_frames where frame='f2'")
        if witness=='late_cut':
            segments.start(db,S,'s',6,angle,'明确换房')
        assert segments.owner(db,S,angle)['held']==(witness in ('withdrawn','late_cut'))
    if witness=='next_generation':
        shot(live,8)
        geometry(monkeypatch,(6,8),(2,8))
        assert drain(live.store)==[]


@pytest.mark.parametrize('case',['direct','same_pixels','single','guess_only','stale_mask','one_overlap','moved'])
def test_revisit_needs_direct_model_check_plus_two_real_matches(store,monkeypatch,case):
    with store._transaction(write=True) as db:
        target=anchor(db)
        if case!='single':
            sample(db, 8, session='later')
        sample(db, 9, session='later', recognized_unit='study',
               data=picture(left=False, top=True, dark=28) if case=='same_pixels' else None,
               place_relation='changed' if case=='moved' else 'same')
        if case!='guess_only':
            current=place_overlap.observation(db,S,'later','private-frame-9',9)
            digest=db.execute("select hash from field_frames where frame='private-frame-1'").fetchone()[0]
            reference=dict(profile=target, frame='private-frame-1', hash=digest, boxes=[])
            place_overlap.note(db,S,current,'private-frame-9',9,[],[0.5],reference)
        segments.recognize(db,S,9,'study')
        if case=='stale_mask':
            db.execute("update field_place_overlaps set masks='[[0,0,1,1]]'")
    monkeypatch.setattr(resolution,'strong_overlap',lambda db,s,a,b: case!='one_overlap' or b.endswith('-9'))
    assert drain(store)==([9] if case=='direct' else [])
    with store._transaction(write=True) as db:
        assert segments.owner(db,S,9)['tentative']==(case!='direct')
        if case=='direct':
            assert json.loads(segments._latest(db,S,9)['basis'])==[1,9,8]
            assert not segments.owner(db,S,8)['room']
            segments.revise(db,S,{8:0},None,[8],'暂停参考')
            assert segments.owner(db,S,9)['held']


@pytest.mark.parametrize('case', ['valid','quick','busy','no_link','crossed','withdraw','unknown'])
def test_one_way_pan_requires_live_bridge_and_rechecks_before_commit(live, monkeypatch, case):
    photos(live)
    root = shot(live,1)
    tell(live,2,'这里是卧室。')
    submit(live, finding('这里是卧室。',noun='卧室'))
    if case == 'quick':
        from jshi.situation.field import PLACE
        live.submit(S, 's', '快看', 'f3', 3, {PLACE: '可见窗台与窗帘', 'capture_id': 'a',
                                           'independent_view': True, 'place_relation': 'same'})
    else:
        shot(live,3)
    end = shot(live,6)
    geometry(monkeypatch, (1,3), (3,6) if case!='no_link' else (4,5))
    with live.store._transaction(write=True) as db:
        segments.start(db,S,'s',6,end,'视角中断')
        job = dict(db.execute('select * from field_place_learning where input_id=?',(end,)).fetchone())
        room_id = segments.owner(db,S,root)['room']
        if case=='busy':
            for i in range(4):
                learning.failed(db,job,10+i,busy=True)
            row = db.execute('select attempts,retry from field_place_learning where input_id=?',(end,)).fetchone()
            assert tuple(row)==(0,23)
    called = []
    def ask(prompt, *, images, material, response_schema):
        assert [k for k,_ in images]==['起点','过渡','图1']
        called.append(prompt)
        if case=='withdraw':
            with live.store._transaction(write=True) as db:
                db.execute("delete from field_frames where frame='f3'")
        return {'画面依据':'相邻两图有固定结构衔接','图1':'背景可辨',
                '跨界':{'crossed':'穿过','unknown':'不确定'}.get(case,'未见')}
    learning.process(live.store,S,job,ask=ask)
    assert bool(called) == (case!='no_link')
    with live.store._transaction(write=True) as db:
        assert segments.owner(db,S,end)['room']==(room_id if case in ('valid','quick','busy') else None)
        if case=='valid':
            db.execute("delete from field_frames where frame='f3'")
            assert not segments.owner(db,S,end)['room']


def test_pan_with_real_feature_matches_and_no_endpoint_overlap(live):
    """Exercise the image matcher and normal job order, with only model answers controlled."""
    pytest.importorskip('cv2')
    from tests.test_place_overlap_match import _encode, _view, np

    left, right = _view(10), np.fliplr(_view(11))
    middle = np.hstack([left[:, 320:], right[:, :320]])
    pixels = {'f1': _encode(left), 'f3': _encode(middle), 'f6': _encode(right)}
    live.original = lambda _, key: pixels[key]
    root = shot(live, 1)
    tell(live, 2, '这里是卧室。')
    submit(live, finding('这里是卧室。', noun='卧室'))
    shot(live, 3)
    end = shot(live, 6)
    with live.store._transaction() as db:
        assert not resolution.strong_overlap(db, S, 'f1', 'f6')
        room_id = segments.owner(db, S, root)['room']
    calls = []

    def ask(prompt, *, images, **options):
        calls.append([k for k, _ in images])
        return {'画面依据': '相邻图固定结构衔接', '图1': '背景可辨', '跨界': '未见'}

    for _ in range(2):
        with live.store._transaction() as db:
            job = learning.pending(db)
        assert job
        learning.process(live.store, *job, ask=ask)
    assert calls == [['起点', '过渡', '图1']]
    with live.store._transaction() as db:
        assert room_id and segments.owner(db, S, end)['room'] == room_id
        assert {r[0] for r in db.execute('select frame from field_place_views where profile=?', (room_id,))} == set(pixels)
