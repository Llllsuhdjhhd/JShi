"""Camera review hints stay separate from direct measurements and enrollment."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from math import sqrt
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from jshi.vision import VisionConfig
from jshi.vision.faces import FaceReferences, LocalFaces


PERSON = {'class': 'person', 'track': 7, 'box': [0, 0, .6, 1]}
FACE = {'box': [.1, .1, .4, .4], 'feature': [1., 0.]}


def portrait(color):
    image = pytest.importorskip('PIL.Image')
    output = BytesIO()
    with image.new('RGB', (112, 112), color) as crop:
        crop.save(output, 'JPEG')
    return output.getvalue()


@pytest.fixture
def camera(tmp_path, confirm_people):
    profiles = confirm_people(tmp_path, 'alice', 'bob')
    config = VisionConfig(detector='yolo', face_enabled=True, cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    refs = FaceReferences(tmp_path, config)
    live = portrait('blue')
    camera = LocalFaces(tmp_path, config, extractor=lambda _: [dict(FACE, image=live)])
    camera.references = refs
    return camera, profiles


def seed(camera, face, owner, similarity, color='red'):
    # The live feature is (1, 0), so the first coordinate gives the cosine.
    feature = json.dumps([similarity, sqrt(1 - similarity ** 2)])
    image = portrait(color)
    with closing(sqlite3.connect(camera.references.path)) as db, db:
        db.execute("insert or ignore into faces(subject,face,object_id) values('stone',?,?)", (face, owner))
        db.execute("insert into samples(subject,face,hash,image,feature,observed) values('stone',?,?,?,?,5)",
                   (face, sha256(image).hexdigest(), image, feature))
    return image


def measure(camera, frame='frame', *, people=(PERSON,), count=1, compare_only=True):
    return camera.analyze(b'full camera frame', subject='stone', observed_at=100, frame=frame,
                          detections=people, raw_person_count=count, track_view=('browser', 'visit'),
                          compare_only=compare_only)


@pytest.mark.parametrize('mode,anonymous,count', [('standard', 'F4', None), ('five_frame', 'F5', 1)])
def test_anonymous_hit_keeps_original_result_and_best_known_crop_separate(camera, mode, anonymous, count):
    faces, _ = camera
    faces.config = replace(faces.config, processing_mode=mode)
    faces.review_candidates = lambda *args: pytest.fail('compare_only launched a model review')
    seed(faces, 'F1', 'alice', .38)
    seed(faces, 'F2', 'alice', .40, 'yellow')
    best = seed(faces, 'F2', 'alice', .41126, 'green')
    seed(faces, 'F3', 'bob', .27)
    seed(faces, anonymous, '', .94)

    direct = measure(faces, count=count)
    assert direct == {'faces': [dict(face=anonymous, object_id='', certainty='unknown', track=7,
                                     box=FACE['box'], score=.94, gap=None, match_pool='unconfirmed')]}
    assert sha256(best).hexdigest() not in json.dumps(direct)
    assert faces.weak_review('stone', 'frame', 7) == {
        'face': 'F2', 'object_id': 'alice', 'score': pytest.approx(.41126),
        'live': portrait('blue'), 'reference': best,
    }
    assert faces.weak_review('other', 'frame', 7) is None
    assert faces.weak_review('stone', 'other', 7) is None
    assert faces.weak_review('stone', 'frame', 8) is None
    with closing(sqlite3.connect(faces.references.path)) as db:
        assert db.execute('select count(*) from samples').fetchone()[0] == 5
        assert db.execute('select object_id from faces where face=?', (anonymous,)).fetchone()[0] == ''
        assert not db.execute('select 1 from face_labels').fetchone()


@pytest.mark.parametrize('score,runner_up,eligible', [
    (.29999, None, False), (.30, None, True), (.307, .21, True),
    (.411, .332, False), (.411, .411, False), (.55, None, True),
    (.59, None, False), (.55, .32, False), (.55, .53, False),
])
def test_review_floor_and_distinct_person_margin_preserve_direct_decision(camera, score, runner_up, eligible):
    faces, _ = camera
    seed(faces, 'F1', 'alice', score)
    if runner_up is not None:
        seed(faces, 'F2', 'bob', runner_up)
    result, = measure(faces)['faces']
    candidate = faces.weak_review('stone', 'frame', 7)
    assert bool(candidate) == eligible
    if score < .50:
        assert not result['face'] and not result['object_id']
    else:
        assert result['object_id'] == 'alice'
        assert bool(result.get('ambiguous')) == (score < .58 if runner_up is None else score - runner_up < .08)


def test_review_requires_one_detected_face_and_one_unambiguous_body(camera):
    faces, _ = camera
    seed(faces, 'F1', 'alice', .39)
    other = dict(PERSON, track=8, box=[.7, 0, 1, 1])
    for options in ({'count': 2}, {'count': 0}, {'people': (PERSON, other), 'count': None},
                    {'people': ()}, {'people': (dict(PERSON, track=None),)}, {'frame': ''}):
        measure(faces, **options)
        assert faces.weak_review('stone', options.get('frame', 'frame'), 7) is None
    measure(faces)
    assert faces.weak_review('stone', 'frame', 7)
    # An extra untracked face invalidates even a previous result on that frame.
    first = faces.extractor(None)[0]
    faces.extractor = lambda _: [first, dict(first, box=[.7, .1, .8, .3])]
    measure(faces)
    assert faces.weak_review('stone', 'frame', 7) is None


def test_regular_review_does_not_seed_or_replace_read_only_candidates(camera):
    faces, _ = camera
    seed(faces, 'F1', 'alice', .45)
    requests = []
    faces.review_candidates = lambda *args: requests.append(args)
    measure(faces, 'regular', compare_only=False)
    assert faces.weak_review('stone', 'regular', 7) is None
    measure(faces)
    candidate = faces.weak_review('stone', 'frame', 7)
    assert candidate
    # The second enrollment check in PeopleWorker can re-read the same frame.
    measure(faces, compare_only=False)
    assert faces.weak_review('stone', 'frame', 7) == candidate
    assert len(requests) == 2


def test_low_detail_never_offers_an_aligned_crop(camera, monkeypatch):
    faces, _ = camera
    seed(faces, 'F1', 'alice', .41)
    np = pytest.importorskip('numpy')
    aligned = np.zeros((112, 112))
    monkeypatch.setitem(sys.modules, 'cv2', SimpleNamespace(
        cvtColor=lambda *args: aligned, Laplacian=lambda *args: aligned, COLOR_BGR2GRAY=1, CV_64F=2))
    faces.recognizer = SimpleNamespace(alignCrop=lambda *args: aligned)
    faces.extractor = None
    faces.config = replace(faces.config, face_detector_model=str(faces.references.path),
                           face_recognizer_model=str(faces.references.path))
    monkeypatch.setattr(faces, '_detect', lambda _: (aligned, [dict(FACE, landmarks=[])]))
    result, = measure(faces)['faces']
    assert result['reason'] == 'low_detail'
    assert faces.weak_review('stone', 'frame', 7) is None


@pytest.mark.parametrize('permission', ['face_enabled', 'portrait_enabled'])
def test_review_respects_permissions_at_measurement_and_read(camera, permission):
    faces, _ = camera
    seed(faces, 'F1', 'alice', .39)
    measure(faces)
    assert faces.weak_review('stone', 'frame', 7)
    original = faces.config
    faces.config = replace(original, **{permission: False})
    assert faces.weak_review('stone', 'frame', 7) is None
    measure(faces, 'disabled')
    faces.config = original
    assert faces.weak_review('stone', 'disabled', 7) is None


@pytest.mark.parametrize('change', ['reassigned', 'rejected', 'provisional', 'deleted', 'replaced'])
def test_review_rechecks_exact_reference_and_confirmed_owner(camera, change):
    faces, profiles = camera
    seed(faces, 'F1', 'alice', .39)
    measure(faces)
    assert faces.weak_review('stone', 'frame', 7)
    if change in ('rejected', 'provisional'):
        profiles.update_status('alice', change)
    else:
        with closing(sqlite3.connect(faces.references.path)) as db, db:
            if change == 'reassigned':
                db.execute("update faces set object_id='bob'")
            elif change == 'deleted':
                db.execute('delete from samples')
            else:
                db.execute('update samples set image=?', (portrait('white'),))
    assert faces.weak_review('stone', 'frame', 7) is None


def test_review_is_bounded_and_cleared_by_binding(camera):
    faces, _ = camera
    seed(faces, 'F1', 'alice', .39)
    seed(faces, 'F2', '', .03)
    measure(faces)
    assert faces.weak_review('stone', 'frame', 7)
    for index in range(64):
        measure(faces, str(index), people=(), count=0)
    assert faces.weak_review('stone', 'frame', 7) is None
    measure(faces, 'new')
    assert faces.weak_review('stone', 'new', 7)
    faces.bind('stone', 'F2', 'bob', basis='manual')
    assert faces.weak_review('stone', 'new', 7) is None
