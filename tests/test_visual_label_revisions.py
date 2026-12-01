from time import time

from jshi.recognition.photos import PersonPhotos
from jshi.vision.faces import FaceReferences
from jshi.vision.scene import scene_history
from tests.test_vision import image, store


def test_relabel_face_updates_existing_picture_and_keeps_original_evidence(store):
    import json
    from jshi.vision.evidence import visible_people
    refs = FaceReferences(store.root.parent, store.config)
    at = time() - 4
    store.set_capture('stone', 'phone')
    frame = store.add_frame('stone', image(), at, 'browser', capture_id='phone')
    with refs.lock:
        refs.match_or_enroll('stone', [1, 0], image(), observed_at=at, frame=frame)
    evidence = {'frame':frame, 'module':'face', 'observed_at':at, 'status':'completed',
                'result':{'faces':[{'face':'F1','object_id':'','certainty':'unknown'}]}}
    store.add_evidence('stone', frame, [evidence])
    snap = store.publish('stone', frame, '一个人坐在桌边')
    first = refs.bind('stone', 'F1', 'lux', basis='manual', frame=frame)
    assert first and visible_people(store.snapshot(snap['id'], 'stone')).keys() == {'lux'}
    revised = refs.bind('stone','F1','visitor',basis='manual',frame=frame)
    assert revised > first and store.annotation_revision('stone')[0] == revised
    assert visible_people(store.snapshot(snap['id'], 'stone')).keys() == {'visitor'}
    assert not PersonPhotos(store.root.parent).list('stone','lux',confirmed_only=True)
    second = store.add_frame('stone', image('blue'), at+1, 'browser', capture_id='phone')
    assert json.loads(scene_history(store,'stone',second)[0]['faces'])['result']['faces'][0]['object_id'] == 'visitor'
    with store.db() as c:
        assert json.loads(c.execute('select data from evidence where frame=?',(frame,)).fetchone()[0]) == evidence


def test_place_revision_can_return_to_previous_name_without_rewriting_facts(store):
    at = time()
    store.set_capture('stone', 'phone')
    frame = store.add_frame('stone', image(), at, 'browser', capture_id='phone')
    snap = store.publish('stone',frame,'桌边')
    for place in ('客厅','书房','客厅'):
        store.record_place('stone',frame,place,'地点名称',place,'manual-place:'+frame)
        assert store.snapshot(snap['id'],'stone')['environment_experience']['place'] == place
        assert store.archive_catalog('stone')[1] == [place]
    with store.db() as c:
        assert [r[0] for r in c.execute('select place from place_labels order by seq')] == ['客厅','书房','客厅']
        assert c.execute('select count(*) from place_facts').fetchone()[0] == 2


def test_new_face_sample_precedes_description_and_respects_capture(store):
    from dataclasses import replace
    store.config = replace(store.config, face_enabled=True)
    at = time()-1
    store.set_capture('stone','camera')
    f = store.add_frame('stone', image(), at, 'browser', capture_id='camera')
    store.add_evidence('stone',f,[{'module':'face','frame':f,'observed_at':at,'status':'completed',
        'result':{'faces':[{'object_id':'lux','certainty':'tentative'}]}}])
    store.record_place('stone',f,'书房','地点名称','书房','manual')
    field = store.recent_field('stone',label={'lux':'P2'}.get)
    assert not field['frames'] and field['pending'][0]['people'][0]['label']=='P2'
    assert field['pending'][0]['place']['name']=='书房'
    assert store.live_people_samples('stone','',f)[0][1].keys()=={'lux'}
    store.set_capture('stone','next-camera')
    assert not store.live_people_samples('stone','',f)


def test_retry_after_partial_face_rebind_preserves_independent_upload(store,monkeypatch):
    import pytest
    refs = FaceReferences(store.root.parent,store.config)
    archive = PersonPhotos(store.root.parent)
    at = time()-3
    for index,(vector,color) in enumerate([([1,0],'red'),([.85,.5],'blue')]):
        refs.match_or_enroll('stone',vector,image(color),observed_at=at+index,frame=str(index))
    refs.bind('stone','F1','lux',basis='manual')
    # Same pixels deliberately attached to lux separately by a human.
    direct = archive.put('stone','lux',image('red'),basis='manual')
    original = PersonPhotos.withdraw_face_association
    def fail(*args):
        raise OSError('temporary photo store write failure')
    monkeypatch.setattr(PersonPhotos,'withdraw_face_association',fail)
    with pytest.raises(OSError):
        refs.bind('stone','F1','visitor',basis='manual')
    monkeypatch.setattr(PersonPhotos,'withdraw_face_association',original)
    revision = refs.bind('stone','F1','visitor',basis='manual')
    assert refs.bound_objects('stone',['F1'])=={'F1':'visitor'}
    assert store.annotation_revision('stone')[0]==revision
    assert {r['id'] for r in archive.list('stone','lux',confirmed_only=True)}=={direct}
    assert len(archive.list('stone','visitor',confirmed_only=True))==2


def test_recognition_distinguishes_homonymous_places_and_keeps_same_view(store):
    from jshi.vision.scene import current_place_id, place_name
    at = time() - 10
    def observe(capture, color, offset, label=False):
        store.set_capture('stone', capture)
        frame = store.add_frame('stone', image(color), at+offset, 'browser', capture_id=capture)
        snap = store.publish('stone', frame, '一间室内空间', model='test')
        if label:
            store.record_place('stone', frame, '家', '房间', '这里是我家', frame)
            snap = store.snapshot(snap['id'], 'stone')
        return snap
    first = observe('a', 'red', 0, True)
    same = observe('a', 'red', 1)
    other = observe('b', 'blue', 2, True)
    assert current_place_id(first) == current_place_id(same)
    assert current_place_id(first) != current_place_id(other)
    assert {place_name(current_place_id(row)) for row in (first, same, other)} == {'家'}
    assert all(ref['captured'] >= at+2 for ref in other['environment_experience']['references'])
    # Existing facts without a place key receive a reproducible identity per named frame.
    with store.db() as db:
        db.execute("update place_facts set place_id=''")
    reopened = type(store)(store.root, store.config)
    for original in (first, other):
        assert current_place_id(reopened.snapshot(original['id'], 'stone')) == current_place_id(original)
