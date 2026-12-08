from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.vision.config import VisionConfig
from jshi.vision.evidence import EvidenceModules
from jshi.vision.faces import LocalFaces
from jshi.vision.service import VisionService


def person(number, left, right):
    return {'class':'person', 'track':number, 'box':[left, 0, right, 1]}


@pytest.fixture
def observed_faces(tmp_path, monkeypatch):
    observations = [{'box':[.1,.1,.2,.2]}, {'box':[.65,.1,.75,.2]}]
    measured = []
    faces = LocalFaces(tmp_path, replace(VisionConfig(), face_enabled=True), extractor=lambda _: observations)

    def measure(_decoded, face, _subject, _when, _frame, capture, *, defer_sample, allow_new=True):
        measured.append((face['box'], capture))
        number = observations.index(face) + 1
        return {'face':f'F{number}', 'object_id':f'person-{number}', 'certainty':'tentative'}

    monkeypatch.setattr(faces, '_measure', measure)
    modules = EvidenceModules({'face':faces})

    def observe(at, people, view=('browser','first'), subject='stone'):
        previous = len(measured)
        evidence, = modules.analyze(b'', str(at), at, subject=subject, detections=people, track_view=view)
        assert evidence['status'] == 'completed'
        assert all(capture == (view[1] if view else '') for _,capture in measured[previous:])
        return evidence['result']['faces']

    return observe, measured, observations


def test_stable_group_reuses_tracks_until_composition_change_or_refresh(observed_faces):
    observe, measured, observations = observed_faces
    left, right = person(1,0,.4), person(2,.55,1)
    observe(100, [left, right])
    stable = observe(102, [left, right])
    assert len(measured) == 2
    assert [f['basis'] for f in stable] == ['人体轨迹延续'] * 2
    assert all(f['check_age_s'] == 2 and 'score' not in f for f in stable)
    observe(104, [left, person(3,.55,1)])
    assert len(measured) == 4
    # A lost face cannot reclaim the old identity without a fresh measurement.
    previous_face = observations.pop()
    observe(106, [left])
    observations.append(previous_face)
    assert all('basis' not in face for face in observe(108, [left, right]))
    for at in (110, 112, 114, 116, 118):
        assert all(face['basis'] == '人体轨迹延续' for face in observe(at, [left, right]))
    assert len(measured) == 7
    assert all('basis' not in face for face in observe(120, [left, right]))
    assert len(measured) == 9


def test_overlap_capture_changes_and_gaps_require_new_measurement(observed_faces):
    observe, measured, _ = observed_faces
    people = [person(1,0,.4),person(2,.55,1)]
    observe(100, people)
    overlap = observe(102,[person(1,0,1),person(2,0,1)])
    assert len(measured) == 4 and all('basis' not in f for f in overlap)
    observe(103, people)
    for at, view, subject in [(104, ('browser','second'),'stone'), (105, ('browser','second'),'other'),
                              (112, ('browser','second'),'other'), (113,None,'other'), (114,None,'other')]:
        assert all('basis' not in f for f in observe(at, people, view, subject))
    assert len(measured) == 16


@pytest.mark.parametrize('face', [
    {'face': 'F1', 'object_id': 'x', 'basis': '人体轨迹延续'},
    {'face': 'F1', 'ambiguous': True},
])
def test_uncertain_face_cannot_create_an_identity_association(face):
    store = SimpleNamespace(evidence=lambda *_: [
        {'module':'face','status':'completed','result':{'faces':[face]}}])
    with pytest.raises(ValueError, match='missing or ambiguous'):
        VisionService.associate_face(SimpleNamespace(store=store), 'stone','frame','F1','y')


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('competing_score', [.87, .60])
def test_two_faces_cannot_train_the_same_known_person(tmp_path, reverse, competing_score, confirm_people):
    confirm_people(tmp_path, 'lux')
    import math
    import sqlite3

    from jshi.recognition.photos import PersonPhotos
    from jshi.vision.evidence import visible_people
    from jshi.vision.faces import FaceReferences
    from tests.test_visual_pipeline import picture

    config = replace(VisionConfig(), face_enabled=True, portrait_enabled=True)
    refs = FaceReferences(tmp_path, config)
    refs.match_or_enroll('stone', [1, 0], picture('white'), observed_at=1, frame='enrollment')
    refs.bind('stone', 'F1', 'lux', basis='manual')
    def observation(score, x, color, sign):
        return {'feature':[score, sign * math.sqrt(1-score**2)], 'image':picture(color), 'box':[x, .1, x+.1, .3]}
    left = observation(.90, .1, 'red', 1)
    right = observation(competing_score, .7, 'blue', -1)
    faces = LocalFaces(tmp_path, config, extractor=lambda _: [right, left] if reverse else [left, right])
    group = faces.analyze(b'', subject='stone', observed_at=90000, frame='together')
    clear_winner = competing_score == .60
    named = [f['box'] for f in group['faces'] if not f.get('ambiguous') and f.get('object_id') == 'lux']
    assert named == ([left['box']] if clear_winner else [])
    assert all(not f.get('object_id') for f in group['faces'] if f.get('ambiguous'))
    snapshot = {'frame':'together','captured':90000, 'analysis':[
        {'module':'face','frame':'together','observed_at':90000,'status':'completed','result':group}]}
    assert list(visible_people(snapshot)) == (['lux'] if clear_winner else [])
    with sqlite3.connect(refs.path) as c:
        saved = c.execute("select image from samples where subject='stone' and face='F1' and frame='together'").fetchall()
        assert saved == ([(left['image'],)] if clear_winner else [])
    photos = PersonPhotos(tmp_path).list('stone', 'lux')
    assert len(photos) == (2 if clear_winner else 1)
    assert refs.bound_objects('stone',['F1']) == {'F1':'lux'}
    # The other person's next view is close to the rejected group crop alone.
    faces.extractor = lambda _: [observation(.05, .7, 'green', -1)]
    revisited, = faces.analyze(b'', subject='stone', observed_at=90001, frame='after')['faces']
    assert revisited['object_id'] == '' and revisited['face'] != 'F1'


def test_legacy_duplicate_owner_and_late_face_review_are_not_speaker_evidence():
    from jshi.vision.evidence import visible_people

    left, right = [.1,.1,.2,.3], [.7,.1,.8,.3]
    def evidence(module, faces):
        return {'module':module, 'status':'completed', 'frame':'group', 'observed_at':100, 'result':{'faces':faces}}
    snapshot = {'frame':'group','captured':100,'analysis':[
        evidence('face', [{'box':left, 'face':'F1', 'object_id':'lux'}, {'box':right, 'face':'', 'ambiguous':True}]),
        evidence('face_review', [{'box':right, 'face':'F2', 'object_id':'lux'}])]}
    assert visible_people(snapshot) == {}


def test_cognition_cannot_bind_second_face_to_first_person_in_same_frame():
    faces = [{'face':'F1','object_id':'lux'}, {'face':'F2','object_id':''}]
    store = SimpleNamespace(evidence=lambda *_: [{'module':'face','status':'completed','result':{'faces':faces}}])
    vision = SimpleNamespace(store=store, faces=SimpleNamespace(bind=lambda *args, **kwargs: args[-1]))
    with pytest.raises(ValueError, match='another face'):
        VisionService.associate_face(vision, 'stone','together','F2','lux')
    assert VisionService.associate_face(vision, 'stone','together','F2','luguang') == 'luguang'
    assert VisionService.associate_face(vision, 'stone','together','F2','lux',basis='manual') == 'lux'


def test_faces_are_remeasured_when_someone_enters_leaves_or_the_camera_turns(tmp_path, confirm_people):
    confirm_people(tmp_path, 'lux','luguang')
    from jshi.vision.faces import FaceReferences
    from tests.test_visual_pipeline import picture

    config = replace(VisionConfig(), face_enabled=True, portrait_enabled=True)
    refs = FaceReferences(tmp_path, config)
    reference = {'lux':([1,0], picture('red')), 'luguang':([0,1], picture('blue'))}
    for name, (feature, portrait) in reference.items():
        ref = refs.match_or_enroll('stone', feature, portrait)
        refs.bind('stone', ref['face'], name, basis='manual')
    observations = []
    faces = LocalFaces(tmp_path, config, extractor=lambda _: observations)
    def observe(at, names, *, raw=None, turned=False):
        observations.clear()
        for i, name in enumerate(names):
            x = .1 + i*.55
            feature, portrait = reference[name]
            observations.append({'feature':feature, 'image':portrait, 'box':[x, .1, x+.1, .3]})
        detections = [person(i+1, i*.55, i*.55+.45) for i in range(len(names))]
        result = faces.analyze(b'', subject='stone', observed_at=at, frame=str(at), detections=detections,
                               track_view=('camera','a'), raw_person_count=raw, view_changed=turned)
        return [(f['object_id'], f.get('basis', '本帧比对')) for f in result['faces']]

    assert observe(100, ['lux'], raw=1) == [('lux','本帧比对')]
    assert observe(101, ['lux'], raw=1) == [('lux','人体轨迹延续')]
    # YOLO can see the new body before ByteTrack hands it a track ID or its face is exposed.
    assert observe(102, ['lux'], raw=2) == [('lux','本帧比对')]
    assert observe(103, ['lux','luguang'], raw=2) == [('lux','本帧比对'), ('luguang','本帧比对')]
    # The remaining person now occupies Lux's former box and retains the old body's track ID.
    assert observe(104, ['luguang'], raw=1) == [('luguang','本帧比对')]
    assert observe(105, ['luguang'], raw=1) == [('luguang','人体轨迹延续')]
    assert observe(106, ['lux'], raw=1, turned=True) == [('lux','本帧比对')]


def test_raw_second_person_prevents_single_face_spoken_enrollment():
    from jshi.vision.evidence import lone_face_track
    from jshi.vision.identity_question import single_face

    def evidence(module, result):
        return {'module':module,'status':'completed','frame':'f','observed_at':100,'result':result}
    analysis = [evidence('local_detection', {'raw_person_count':2,'detections':[person(1,0,.45)]}),
                evidence('face', {'faces':[{'face':'F1','track':1}]})]
    sample = {'frame':'f','captured':100,'field_stream':'a','field_start':1,'analysis':analysis}
    store = SimpleNamespace(_brief_scope=lambda *_: {'captured':100,'field_stream':'a','start_seq':1},
                            evidence=lambda *_: analysis)
    assert single_face(store, 'stone', 'f') is None
    assert lone_face_track(sample) is None


def test_simultaneous_binding_of_two_visible_faces_keeps_one_owner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from jshi.vision.faces import FaceReferences
    from tests.test_visual_pipeline import picture

    refs = FaceReferences(tmp_path, VisionConfig())
    refs.match_or_enroll('stone', [1,0], picture('red'))
    refs.match_or_enroll('stone', [0,1], picture('blue'))
    def bind(ref, peer):
        other_client = FaceReferences(tmp_path, VisionConfig())
        try:
            other_client.bind('stone', ref, 'lux', basis='main_visual_association', other_faces=(peer,))
            return True
        except ValueError as exc:
            assert 'another face' in str(exc)
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(bind, ref, peer) for ref, peer in [('F1','F2'), ('F2','F1')]]
        assert sorted(job.result() for job in jobs) == [False, True]
    assert sorted(refs.bound_objects('stone', ('F1','F2')).values()) == ['', 'lux']


def test_continuous_person_checks_competing_crops_before_switching(tmp_path, confirm_people):
    confirm_people(tmp_path, 'one','two')
    from jshi.vision.faces import FaceReferences
    from jshi.vision.evidence import face_basis
    from tests.test_visual_pipeline import picture
    config = replace(VisionConfig(), face_enabled=True, portrait_enabled=True)
    refs = FaceReferences(tmp_path, config)
    for owner, feature in [('one',[1,0]), ('two',[0,1])]:
        known = refs.match_or_enroll('stone',feature,picture('red' if owner=='one' else 'blue'))
        refs.bind('stone',known['face'],owner,basis='manual')
    found = []
    faces = LocalFaces(tmp_path,config,extractor=lambda _:found)
    def observe(t, feature, crop, box):
        found[:] = [{'box':box,'feature':feature,'image':picture((crop[0],100,160))}] if feature else []
        return faces.analyze(b'',subject='stone',observed_at=t,frame=str(t),track_view=('front','visit'),
                             raw_person_count=1,detections=[person(1,0,1)])['faces']
    left, right = [.3,.2,.6,.6], [.43,.2,.73,.6]
    assert observe(100,[1,0],b'a',left)[0]['object_id'] == 'one'
    dubious, = observe(102,[0,1],b'b',right)
    assert dubious['track_disagreement'] and dubious['object_id'] == 'one' and '分歧' in face_basis(dubious)
    assert observe(104,[1,0],b'c',left)[0]['object_id'] == 'one'
    assert not observe(106,None,None,None)
    ambiguous, = observe(108,[.72,.7],b'd',left)
    assert ambiguous['track_disagreement'] and ambiguous['face'] == 'F1'
    assert observe(110,[0,1],b'e',right)[0]['track_disagreement']
    assert observe(112,[0,1],b'e',right)[0]['track_disagreement']  # repeated copy of one crop
    switched, = observe(114,[0,1],b'f',right)
    assert switched['object_id'] == 'two' and 'track_disagreement' not in switched
