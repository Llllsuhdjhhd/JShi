"""A confirmed sighting can teach another angle, but never teach itself an identity."""
from contextlib import closing
from dataclasses import replace
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.recognition.photos import PersonPhotos
from jshi.vision import VisionConfig
from jshi.vision.faces import FaceReferences, LocalFaces
from jshi.vision.people import PeopleWorker


def photo(color):
    from PIL import Image
    result = BytesIO()
    with Image.new('RGB', (112, 112), color) as im:
        im.save(result, 'JPEG')
    return result.getvalue()


FRONT = (1, 0, 0)
LEFT = (.8, .6, 0)
RIGHT = (.8, -.6, 0)
TURN = (.8, 0, .6)
SIDE = (.4, .92, 0)


@pytest.fixture
def camera(tmp_path, confirm_people):
    confirm_people(tmp_path, 'alice', 'bob')
    config = VisionConfig(face_enabled=True, cloud_enabled=False)
    refs = FaceReferences(tmp_path, config)
    refs.match_or_enroll('stone', FRONT, photo('red'), observed_at=1, frame='start')
    refs.bind('stone', 'F1', 'alice', basis='manual')
    photos = PersonPhotos(tmp_path)
    frames, evidence, errors = {}, {}, []
    local = LocalFaces(tmp_path, config, extractor=frames.get)
    local.references = refs
    store = SimpleNamespace(frame_is_live=lambda *a: True, error=lambda subject, exc: errors.append(exc),
                            add_evidence=lambda subject, key, rows: evidence.update({key:rows}),
                            evidence=lambda key, subject: evidence.get(key, []))
    worker = PeopleWorker(store, local, collect_unknown=lambda: True)

    def submit(t, feature, color='blue', *, capture='visit', track=1, count=1, partial=False, source='browser',
               pixels=None, box=None):
        f = f'{source}-{capture}-{t}'
        image = pixels or f.encode()
        frames[image] = ([] if feature is None else [
            dict(box=[.2,.2,.6,.6], image=photo(color), feature=feature, partial_detect=partial)])
        item = SimpleNamespace(subject='stone', source=source, captured=t, image=image,
                               clock={'capture_id':capture}, frame=f)
        worker.tracked(item, [{'track':track, 'class':'person', 'box':box or [0,0,1,1]}], count)
        worker.executor.submit(lambda: None).result(timeout=3)
        assert not errors
        current = worker.snapshot('stone', source, capture, t)['result']
        return next(row for row in current if row['presence'] == 'present')

    def candidates():
        return [p for p in photos.list('stone','alice') if p['status'] == 'candidate']

    try:
        yield SimpleNamespace(config=config, local=local, refs=refs, photos=photos, worker=worker,
                              store=store, submit=submit, candidates=candidates, evidence=evidence)
    finally:
        worker.close()


def test_new_pose_on_confirmed_track_offers_only_a_hint_on_return(camera):
    c = camera
    c.local.config = replace(c.config, portrait_limit=1)
    assert c.submit(10, FRONT)['identity_status'] == 'confirmed'
    assert not c.candidates()
    assert c.submit(12, LEFT)['identity_status'] == 'confirmed'
    extra, = c.candidates()
    assert extra['frame'] == 'browser-visit-12' and extra['basis'] == 'local_face_match'
    assert len(c.photos.list('stone', 'alice', confirmed_only=True)) == 1
    # New evidence from the same capture cannot corroborate itself on another track.
    assert c.submit(18, SIDE)['identity_status'] == 'unknown'
    hint = c.submit(24, SIDE, capture='return')
    assert hint['identity_status'] == 'candidate' and hint['object_id'] == 'alice'
    assert not hint['identity_evidence'] and hint['identity_pending']
    recorded, = c.evidence['browser-return-24'][0]['result']['faces']
    assert not recorded['face'] and not recorded['object_id']
    assert 'feature' not in json.dumps(c.evidence) and 'image' not in json.dumps(c.evidence)
    assert c.submit(26, SIDE, 'pink', capture='return')['identity_at'] == 24
    assert c.submit(28, FRONT, capture='return')['identity_status'] == 'confirmed'
    assert len(c.candidates()) == 1
    with closing(sqlite3.connect(c.refs.path)) as db:
        assert db.execute('select face,frame from samples').fetchall() == [('F1','start')]


@pytest.mark.parametrize('reason', ['unknown_count','multiple','partial','gap','track','closed',
                                     'disabled','photo','stale','rebound','busy'])
def test_uncertain_or_unavailable_views_do_not_enter_gallery(camera, reason):
    c = camera
    source = 'photo' if reason == 'photo' else 'browser'
    c.submit(10, FRONT, source=source)
    if reason == 'disabled':
        c.local.config = replace(c.config, portrait_enabled=False)
    if reason == 'closed':
        c.worker.collect_unknown = lambda: False
    if reason == 'stale':
        c.store.frame_is_live = lambda *a: False
    if reason == 'rebound':
        c.worker.on_face_evidence = lambda *a: c.refs.bind('stone','F1','bob',basis='manual')
    with closing(sqlite3.connect(c.photos.path)) as writer:
        if reason == 'busy':
            writer.execute('begin immediate')
        c.submit(16 if reason == 'gap' else 12, LEFT, track=2 if reason == 'track' else 1,
                 count={'multiple':2,'unknown_count':None}.get(reason,1), source=source, partial=reason=='partial')
    # Correcting the owner demotes only the original reference, without adding another portrait.
    assert [p['frame'] for p in c.candidates()] == (['start'] if reason == 'rebound' else [])


def test_view_index_rotates_only_hints_and_drops_with_photo(camera):
    c = camera
    c.local.config = replace(c.config, portrait_limit=2)
    for t, pose, color in ((10,LEFT,'green'),(50,RIGHT,'yellow'),(90,TURN,'blue')):
        c.submit(t, FRONT, capture=str(t))
        c.submit(t+2, pose, color, capture=str(t))
        c.submit(t+4, FRONT, capture=str(t))
        c.submit(t+6, RIGHT, 'purple', capture=str(t))  # too soon
        c.submit(t+12, FRONT, capture=str(t))
        c.submit(t+14, pose, 'white', capture=str(t))  # near-duplicate
    assert len(c.candidates()) == 3
    with closing(sqlite3.connect(c.photos.path)) as db, db:
        assert db.execute('select capture from portrait_comparisons order by rowid').fetchall() == [('50',),('90',)]
        db.execute("delete from person_photo_history where status='candidate'")
        assert not db.execute('select 1 from portrait_comparisons').fetchone()
    assert c.submit(120, SIDE, capture='later')['identity_status'] == 'unknown'


def test_rebinding_face_drops_old_hints(camera):
    c = camera
    c.submit(10, FRONT)
    c.submit(12, LEFT)
    c.refs.bind('stone', 'F1', 'bob', basis='manual')
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert not db.execute('select 1 from portrait_comparisons').fetchone()
    assert c.submit(14, SIDE, capture='return')['identity_status'] == 'unknown'


def test_losing_enrollment_evidence_disables_the_supplement(camera):
    c = camera
    c.submit(10, FRONT)
    c.submit(12, LEFT)
    with closing(sqlite3.connect(c.refs.path)) as db, db:
        db.execute("delete from samples where frame='start'")
    assert c.submit(20, SIDE, capture='next')['identity_status'] == 'unknown'


def test_supplement_cannot_displace_confirmed_photos(camera):
    c = camera
    c.photos.put('stone', 'alice', photo('purple'), captured=2)
    protected = c.photos.list('stone','alice')
    budget = sum(len(c.photos.image('stone','alice',p['id'])) for p in protected)
    c.photos.set_budget('stone', 'alice', budget)
    c.submit(10, FRONT)
    c.submit(12, LEFT)
    assert c.photos.list('stone','alice') == protected


def blurred(color='teal'):
    from PIL import Image, ImageFilter
    result = BytesIO()
    with Image.new('RGB', (320, 240), 'white') as im:
        im.paste(color, (40, 70, 270, 240))
        im.filter(ImageFilter.GaussianBlur(12)).save(result, 'JPEG')
    return result.getvalue()


@pytest.mark.parametrize('feature,partial', [(None,False), ((.57,.82,0),False), (LEFT,True)])
def test_only_bracketed_observation_becomes_context(camera, feature, partial):
    c = camera
    c.local.important_person = lambda s,p: (s,p) == ('stone','alice')
    original = c.photos.get('stone','alice')
    c.submit(10, FRONT)
    c.submit(12, feature, pixels=blurred(), partial=partial, box=[.1,.05,.9,.95])
    assert not c.candidates()
    c.submit(14, FRONT)
    weak, = c.candidates()
    assert weak['frame'] == 'browser-visit-12' and weak['captured'] == 12
    assert weak['basis'] == 'track_context' and weak['box'] == [.1,.05,.9,.95]
    assert c.photos.get('stone','alice') == original
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert db.execute('select before_frame,after_frame from portrait_context').fetchall() == [
            ('browser-visit-10','browser-visit-14')]
        assert not db.execute("select 1 from sqlite_master where name='portrait_comparisons'").fetchone()
    assert 'image' not in json.dumps(c.evidence)
    assert c.submit(25, SIDE, capture='other')['identity_status'] == 'unknown'
    with closing(sqlite3.connect(c.refs.path)) as db:
        assert db.execute('select count(*) from samples').fetchone()[0] == 1


@pytest.mark.parametrize('reason', ['ordinary','downgrade','missing','gap','track','many','unknown_count',
                                    'capture','disabled','dismissed','ambiguous','before','middle','blank',
                                    'disputed','other','jump','budget','repeat','anchor_deleted'])
def test_context_requires_single_continuous_live_track(camera, reason):
    c = camera
    c.local.important_person = lambda *_: reason != 'ordinary'
    if reason in ('other', 'ambiguous'):
        c.refs.match_or_enroll('stone', (0,1,0), photo('brown'), observed_at=2, frame='second')
        c.refs.bind('stone', 'F2', 'bob', basis='manual')
    c.submit(10, FRONT)
    if reason == 'budget':
        c.photos.set_budget('stone','alice',len(c.photos.get('stone','alice')))
    if reason == 'disabled':
        c.worker.collect_unknown = lambda: False
    if reason == 'missing':
        item = SimpleNamespace(subject='stone', source='browser', captured=11, image=b'', frame='lost',
                               clock={'capture_id':'visit'})
        c.worker.tracked(item, [], 0)
    mid = {'ambiguous':(.7,.7,0),'other':(0,1,0)}.get(reason)
    c.submit(12, mid, pixels=photo('white') if reason == 'blank' else blurred(),
             count={'many':2, 'unknown_count':None}.get(reason,1),
             box=[0,0,.4,.4] if reason == 'jump' else None)
    c.worker.collect_unknown = lambda: True
    if reason == 'disputed':
        c.worker.review('stone','browser','visit',10,12,[0,0,1,1])
    if reason == 'downgrade':
        c.local.important_person = lambda *_: False
    if reason == 'dismissed':
        c.worker.on_face_evidence = lambda *_: setattr(c.worker, 'collect_unknown', lambda: False)
    if reason == 'anchor_deleted':
        with closing(sqlite3.connect(c.refs.path)) as db, db:
            db.execute('delete from samples')
    if reason in ('before','middle'):
        key = 'browser-visit-10' if reason == 'before' else 'browser-visit-12'
        c.store.frame_is_live = lambda s,f,cap: f != key
    c.submit(18 if reason == 'gap' else 14, FRONT, track=2 if reason == 'track' else 1,
             capture='another' if reason == 'capture' else 'visit',
             pixels=b'browser-visit-10' if reason == 'repeat' else None)
    assert not c.candidates()


@pytest.mark.parametrize('when', [10,12,14])
def test_withdrawal_of_either_endpoint_or_middle_removes_context(camera, tmp_path, when):
    from jshi.core.withdrawal import apply_withdrawal
    c = camera
    c.local.important_person = lambda *_: True
    c.submit(10, FRONT)
    c.submit(12, None, pixels=blurred())
    c.submit(14, FRONT)
    assert len(c.candidates()) == 1
    apply_withdrawal(tmp_path, 'stone', 'field_frame', f'browser-visit-{when}', 'derived')
    assert not c.candidates()
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert not db.execute('select 1 from portrait_context').fetchone()
        assert db.execute('select frame from person_photo_history').fetchall() == [('start',)]


def test_comparison_withdrawal_removes_supplementary_index(camera, tmp_path):
    from jshi.core.withdrawal import apply_withdrawal
    c = camera
    c.submit(10, FRONT)
    c.submit(12, LEFT)
    extra, = c.candidates()
    apply_withdrawal(tmp_path, 'stone', 'photo', extra['id'])
    assert not c.candidates()
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert not db.execute('select 1 from portrait_comparisons').fetchone()


@pytest.mark.parametrize('marked', [False, True])
def test_tier_changes_pose_rate_and_rotating_capacity(camera, marked):
    c = camera
    c.local.important_person = lambda *_: marked
    c.local.config = replace(c.config, portrait_limit=1)
    for t, pose, color in ((10, FRONT, 'white'), (12, LEFT, 'blue'), (15, FRONT, 'red'),
                           (18, RIGHT, 'pink'), (22, FRONT, 'gray'), (25, TURN, 'yellow')):
        c.submit(t, pose, color)
    assert len(c.candidates()) == (2 if marked else 1)
    c.submit(30, FRONT, capture='return')
    c.submit(32, TURN, 'yellow', capture='return')
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert db.execute('select count(*) from portrait_comparisons').fetchone()[0] == (2 if marked else 1)
    assert len(c.photos.list('stone','alice',confirmed_only=True)) == 1


def test_context_count_limits_and_cleanup_across_visits(camera):
    c = camera
    c.local.important_person = lambda *_: True
    for day in range(5):
        for i in range(4):
            index = day*4+i
            color = (index%4*58, (index//4)*48, 12)
            when = 10 + index * 10
            c.submit(when, FRONT, capture=str(day))
            c.submit(when+2, None, pixels=blurred(color), capture=str(day))
            c.submit(when+4, FRONT, capture=str(day))
        assert len(c.candidates()) == min((day+1)*3,12)
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert db.execute('select capture,count(*) from portrait_context group by capture').fetchall() == [
            (str(i),3) for i in range(1,5)]
        assert db.execute('select count(*) from portrait_traits').fetchone()[0] == 13
    assert [p['frame'] for p in c.photos.list('stone','alice',confirmed_only=True)] == ['start']


def test_budget_trim_keeps_confirmed_and_distinct_pose_ahead_of_context(camera):
    c = camera
    c.local.important_person = lambda *_: True
    c.submit(10, FRONT)
    c.submit(12, LEFT)
    c.submit(14, None, pixels=blurred())
    c.submit(16, FRONT)
    assert [r['basis'] for r in c.candidates()] == ['track_context', 'local_face_match']
    used = c.photos.usage('stone','alice')['used_bytes']
    c.photos.set_budget('stone','alice',used-1)
    assert [r['basis'] for r in c.candidates()] == ['local_face_match']
    assert c.photos.usage('stone','alice')['used_bytes'] <= used-1
    with closing(sqlite3.connect(c.photos.path)) as db:
        assert not db.execute('select id from portrait_context').fetchall()
        assert db.execute('select count(*) from portrait_comparisons').fetchone()[0] == 1
    assert c.photos.get('stone','alice')


def test_budget_applies_to_all_writers_and_respects_personal_override(tmp_path, monkeypatch):
    from jshi.vision.store import VisionStore
    store = VisionStore(tmp_path/'vision', VisionConfig())
    monkeypatch.setenv('JSHI_PERSON_PORTRAIT_BYTES','1100')
    monkeypatch.delenv('JSHI_IMPORTANT_PERSON_PORTRAIT_BYTES', raising=False)
    gallery = PersonPhotos(tmp_path)
    store.set_archive_tier('stone','person','alice','important')
    assert gallery.usage('stone','alice') == dict(used_bytes=0,limit_bytes=5500,custom=False)
    assert gallery.usage('stone','bob')['limit_bytes'] == gallery.usage('another','alice')['limit_bytes'] == 1100
    assert not gallery.path.exists()
    for who in ('alice','bob'):
        base = gallery.put('stone',who,photo('red'),captured=1)
        for i in range(12):
            gallery.put('stone',who,photo((i*20,0,100)),captured=i+2,
                        basis='observed_portrait',status='candidate')
            usage = gallery.usage('stone',who)
            assert usage['used_bytes'] <= usage['limit_bytes']
        assert gallery.image('stone',who,base) == gallery.get('stone',who)
    assert len(gallery.list('stone','bob')) == 1 < len(gallery.list('stone','alice'))
    monkeypatch.setenv('JSHI_IMPORTANT_PERSON_PORTRAIT_BYTES','8000')
    assert PersonPhotos(tmp_path).usage('stone','alice')['limit_bytes'] == 8000
    store.set_archive_tier('stone','person','alice','ordinary')
    prior = gallery.usage('stone','alice')
    assert prior['used_bytes'] > prior['limit_bytes'] == 1100  # no destructive switch
    gallery.put('stone','alice',photo('blue'),captured=17)
    assert gallery.usage('stone','alice')['used_bytes'] <= 1100
    gallery.set_budget('stone','alice',1700)
    store.set_archive_tier('stone','person','alice','important')
    gallery.put('stone','alice',photo('gray'),captured=18)
    result = PersonPhotos(tmp_path).usage('stone','alice')
    assert result['custom'] and result['used_bytes'] <= result['limit_bytes'] == 1700
