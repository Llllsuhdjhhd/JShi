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

    def measure(_decoded, face, _subject, _when, _frame, capture):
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


def test_only_changed_people_are_reverified(observed_faces):
    observe, measured, observations = observed_faces
    left, right = person(1,0,.4), person(2,.55,1)
    observe(100, [left, right])
    stable = observe(102, [left, right])
    assert len(measured) == 2
    assert [f['basis'] for f in stable] == ['人体轨迹延续'] * 2
    assert all(f['check_age_s'] == 2 and 'score' not in f for f in stable)
    observe(104, [left, person(3,.55,1)])
    assert len(measured) == 3
    # A lost face cannot reclaim the old identity without a fresh measurement.
    previous_face = observations.pop()
    observe(106, [left])
    observations.append(previous_face)
    stable, found = observe(108, [left, right])
    assert stable['basis'] == '人体轨迹延续' and 'basis' not in found
    observe(110, [left, right])
    assert len(measured) == 4
    refreshed, _ = observe(112, [left, right])
    assert 'basis' not in refreshed
    assert len(measured) == 5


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
