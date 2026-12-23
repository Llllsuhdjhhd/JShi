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


def test_partial_face_detect_fallback_restores_threshold_and_never_enrolls(tmp_path, confirm_people, monkeypatch):
    np = pytest.importorskip('numpy')
    confirm_people(tmp_path, 'alice')
    config = VisionConfig(detector='yolo', face_enabled=True, portrait_enabled=True, cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    refs = FaceReferences(tmp_path, config)
    config = replace(config, face_detector_model=str(refs.path), face_recognizer_model=str(refs.path))
    faces = LocalFaces(tmp_path, config)
    faces.references = refs

    thresholds = []
    class FakeDetector:
        def __init__(self):
            self.threshold = .9
        def setInputSize(self, size):
            pass
        def setScoreThreshold(self, value):
            self.threshold = value
            thresholds.append(value)
        def detect(self, view):
            if self.threshold >= .9:
                return 0, None
            return 1, np.array([[20, 20, 80, 80, 40, 40, 70, 40, 55, 60, 45, 75, 65, 75, .65]], dtype=np.float32)

    textured = np.zeros((160, 160, 3), dtype=np.uint8)
    textured[::4, ::4] = 255
    textured[2::4, 2::4] = 180

    live_feature = np.array([1.0, 0.0], dtype=np.float32)
    class FakeRecognizer:
        def alignCrop(self, decoded, landmarks):
            return textured[:112, :112]
        def feature(self, aligned):
            return live_feature

    fake_cv2 = SimpleNamespace(
        IMREAD_COLOR=1,
        ROTATE_90_CLOCKWISE=0,
        ROTATE_90_COUNTERCLOCKWISE=2,
        COLOR_BGR2GRAY=6,
        CV_64F=6,
        imdecode=lambda buf, flags: textured,
        rotate=lambda img, code: img,
        cvtColor=lambda img, code: img[:, :, 0],
        Laplacian=lambda img, dtype: img.astype(np.float64),
        imencode=lambda ext, img: (True, np.frombuffer(portrait('blue'), dtype=np.uint8)),
    )
    monkeypatch.setitem(sys.modules, 'cv2', fake_cv2)
    faces.detector = FakeDetector()
    faces.recognizer = FakeRecognizer()

    # Unknown partial face in regular mode must NOT enroll a new anonymous face or save samples.
    res_unknown = faces.analyze(b'frame', subject='stone', observed_at=100, frame='f-unknown',
                                detections=(PERSON,), raw_person_count=1, compare_only=False)
    assert res_unknown['faces'][0]['face'] == '' and res_unknown['faces'][0]['object_id'] == ''
    assert thresholds == [.6, .9] and faces.detector.threshold == .9
    with closing(sqlite3.connect(refs.path)) as db:
        assert db.execute('select count(*) from faces').fetchone()[0] == 0
        assert db.execute('select count(*) from samples').fetchone()[0] == 0

    # Confirmed partial face at weak similarity yields weak_review without enrolling new samples.
    best = seed(faces, 'F1', 'alice', .39, 'green')
    thresholds.clear()
    res_known = faces.analyze(b'frame', subject='stone', observed_at=101, frame='f-known',
                              detections=(PERSON,), raw_person_count=1, compare_only=True)
    assert res_known['faces'][0]['face'] == ''
    assert thresholds == [.6, .9] and faces.detector.threshold == .9
    pair = faces.weak_review('stone', 'f-known', 7)
    assert pair and pair['object_id'] == 'alice' and pair['reference'] == best
    with closing(sqlite3.connect(refs.path)) as db:
        assert db.execute('select count(*) from faces').fetchone()[0] == 1
        assert db.execute('select count(*) from samples').fetchone()[0] == 1


def test_single_person_head_crop_fallback_requires_single_owner_and_detail(tmp_path, confirm_people, monkeypatch):
    np = pytest.importorskip('numpy')
    profiles = confirm_people(tmp_path, 'alice', 'bob')
    config = VisionConfig(detector='yolo', face_enabled=True, portrait_enabled=True, cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    refs = FaceReferences(tmp_path, config)
    config = replace(config, face_detector_model=str(refs.path), face_recognizer_model=str(refs.path))
    faces = LocalFaces(tmp_path, config)
    faces.references = refs
    ref_img = seed(faces, 'F1', 'alice', .40, 'green')

    textured = np.zeros((200, 200, 3), dtype=np.uint8)
    textured[::4, ::4] = 255
    textured[2::4, 2::4] = 180
    flat = np.zeros((200, 200, 3), dtype=np.uint8)
    current = [textured]

    class EmptyDetector:
        def setInputSize(self, size):
            pass
        def setScoreThreshold(self, value):
            pass
        def detect(self, view):
            return 0, None

    fake_cv2 = SimpleNamespace(
        IMREAD_COLOR=1,
        ROTATE_90_CLOCKWISE=0,
        ROTATE_90_COUNTERCLOCKWISE=2,
        COLOR_BGR2GRAY=6,
        CV_64F=6,
        imdecode=lambda buf, flags: current[0],
        rotate=lambda img, code: img,
        cvtColor=lambda img, code: img[:, :, 0],
        Laplacian=lambda img, dtype: img.astype(np.float64),
        imencode=lambda ext, img: (True, np.frombuffer(portrait('blue'), dtype=np.uint8)),
    )
    monkeypatch.setitem(sys.modules, 'cv2', fake_cv2)
    faces.detector = EmptyDetector()
    faces.recognizer = object()

    person = {'class': 'person', 'track': 7, 'box': [0.1, 0.0, 0.9, 1.0]}
    out = faces.analyze(b'frame', subject='stone', observed_at=100, frame='f-head',
                        detections=(person,), raw_person_count=1, compare_only=True)
    assert out == {'faces': []}
    pair = faces.weak_review('stone', 'f-head', 7)
    assert pair and pair['object_id'] == 'alice' and pair['reference'] == ref_img and pair['score'] == 0.0

    # Low-detail / flat crop must not seed weak_review.
    current[0] = flat
    faces.analyze(b'frame', subject='stone', observed_at=101, frame='f-flat',
                  detections=(person,), raw_person_count=1, compare_only=True)
    assert faces.weak_review('stone', 'f-flat', 7) is None

    # Two confirmed owners must not seed a head-crop fallback.
    current[0] = textured
    seed(faces, 'F2', 'bob', .40, 'yellow')
    faces.analyze(b'frame', subject='stone', observed_at=102, frame='f-two',
                  detections=(person,), raw_person_count=1, compare_only=True)
    assert faces.weak_review('stone', 'f-two', 7) is None
    assert profiles is not None


def test_partial_face_below_weak_floor_falls_back_to_single_person_head_crop(tmp_path, confirm_people, monkeypatch):
    np = pytest.importorskip('numpy')
    confirm_people(tmp_path, 'alice')
    config = VisionConfig(detector='yolo', face_enabled=True, portrait_enabled=True, cloud_enabled=False,
                          face_detector_model='yunet', face_recognizer_model='sface')
    refs = FaceReferences(tmp_path, config)
    config = replace(config, face_detector_model=str(refs.path), face_recognizer_model=str(refs.path))
    faces = LocalFaces(tmp_path, config)
    faces.references = refs
    ref_img = seed(faces, 'F1', 'alice', .10, 'green')

    textured = np.zeros((200, 200, 3), dtype=np.uint8)
    textured[::4, ::4] = 255
    textured[2::4, 2::4] = 180

    class PartialDetector:
        def __init__(self):
            self.threshold = .9
        def setInputSize(self, size):
            pass
        def setScoreThreshold(self, value):
            self.threshold = value
        def detect(self, view):
            if self.threshold >= .9:
                return 0, None
            # Narrow 44px partial face (accepted only when partial=True lowers min_size to 40).
            return 1, np.array([[20, 20, 44, 60, 30, 40, 50, 40, 40, 55, 32, 68, 48, 68, .65]], dtype=np.float32)

    class FakeRecognizer:
        def alignCrop(self, decoded, landmarks):
            return textured[:112, :112]
        def feature(self, aligned):
            return np.array([1.0, 0.0], dtype=np.float32)

    fake_cv2 = SimpleNamespace(
        IMREAD_COLOR=1,
        ROTATE_90_CLOCKWISE=0,
        ROTATE_90_COUNTERCLOCKWISE=2,
        COLOR_BGR2GRAY=6,
        CV_64F=6,
        imdecode=lambda buf, flags: textured,
        rotate=lambda img, code: img,
        cvtColor=lambda img, code: img[:, :, 0],
        Laplacian=lambda img, dtype: img.astype(np.float64),
        imencode=lambda ext, img: (True, np.frombuffer(portrait('blue'), dtype=np.uint8)),
    )
    monkeypatch.setitem(sys.modules, 'cv2', fake_cv2)
    faces.detector = PartialDetector()
    faces.recognizer = FakeRecognizer()

    person = {'class': 'person', 'track': 7, 'box': [0.1, 0.0, 0.9, 1.0]}
    out = faces.analyze(b'frame', subject='stone', observed_at=100, frame='f-partial-low',
                        detections=(person,), raw_person_count=1, compare_only=True)
    assert out['faces'][0]['object_id'] == ''
    pair = faces.weak_review('stone', 'f-partial-low', 7)
    assert pair and pair['object_id'] == 'alice' and pair['reference'] == ref_img and pair['score'] == 0.0
