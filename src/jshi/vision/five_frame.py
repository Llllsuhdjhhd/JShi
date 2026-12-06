"""A rolling camera window for local multimodal review."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from itertools import combinations

from .brief_sheet import BriefInputs
from .evidence import face_basis
from .faces import _face_overlap


WINDOW_SIZE = 5
MAX_SAMPLE_GAP = .85


@dataclass(frozen=True)
class Sample:
    frame: str
    captured: float
    rows: tuple

    @property
    def detection(self):
        row = next((row for row in self.rows if row['module'] == 'local_detection'), {})
        return row.get('result') or {}

    @property
    def people(self):
        return [item for item in self.detection.get('detections', ()) if item['class'] == 'person']

    @property
    def faces(self):
        row = next((row for row in self.rows if row['module'] == 'face'), {})
        return row.get('status', 'not_run'), (row.get('result') or {}).get('faces', ())

    @property
    def matched_tracks(self):
        return {face['track']:face['face'] for face in self.faces[1]
                if face.get('track') is not None and face.get('face') and face.get('score') is not None
                and not face.get('ambiguous') and not face.get('track_disagreement')}


class FiveFrameSchedule:
    def __init__(self):
        self.samples = deque(maxlen=WINDOW_SIZE)
        self.scope = None
        self.steps = 0
        self.overlapping = {}
        self.was_uncertain = False
        self.occluded = None
        self.review_due = False

    def add(self, scope, sample):
        previous = self.samples[-1] if self.samples else None
        if scope == self.scope and previous and sample.captured <= previous.captured:
            return ()
        if scope != self.scope or previous and sample.captured - previous.captured > MAX_SAMPLE_GAP:
            self.samples.clear()
            self.scope, self.steps = scope, 0
            self.overlapping.clear()
            self.was_uncertain = False
            self.occluded = None
            self.review_due = False
            previous = None
        people = {p['track']:p['box'] for p in sample.people if p.get('track') is not None}
        pairs = {tuple(sorted((a,b))) for a,b in combinations(people,2) if _face_overlap(people[a],people[b]) >= .12}
        matched = sample.matched_tracks
        earlier = previous.matched_tracks if previous else {}
        uncertain_crossing = False
        for pair in pairs:
            self.overlapping.setdefault(pair, (sample.captured, tuple(earlier.get(t) for t in pair)))
        for pair, (started, prior_faces) in tuple(self.overlapping.items()):
            if sample.captured - started > 2:
                del self.overlapping[pair]
            elif pair not in pairs and all(t in people for t in pair):
                new_faces = tuple(matched.get(t) for t in pair)
                uncertain_crossing |= None in new_faces or new_faces != prior_faces
                del self.overlapping[pair]
        if previous and len(people) >= 2:
            uncertain_crossing |= any(face in earlier.values() and earlier.get(track) != face
                                      for track,face in matched.items())
            uncertain_crossing |= any(f.get('track_disagreement') for f in sample.faces[1])
        before_count = previous.detection.get('raw_person_count') if previous else None
        count = sample.detection.get('raw_person_count')
        if self.occluded and sample.captured - self.occluded[0] > 2:
            self.occluded = None
        if self.occluded and count is not None and count >= self.occluded[1]:
            uncertain_crossing |= len(matched) < count or matched != self.occluded[2]
            self.occluded = None
        if before_count and count and 0 < count < before_count:
            for prior in previous.people:
                box = prior['box']
                if (prior.get('track') not in people and box[0] > .08 and box[2] < .92
                        and any(_face_overlap(box, current) >= .08 for current in people.values())):
                    self.occluded = (sample.captured, before_count, earlier)
                    break
        self.review_due |= uncertain_crossing and not self.was_uncertain
        self.was_uncertain = uncertain_crossing
        self.samples.append(sample)
        self.steps += 1
        # At 2 FPS the model needs time to finish an in-flight window. Merge
        # earlier signals into the next eligible anchor instead of piling up jobs.
        if len(self.samples) == WINDOW_SIZE and (self.steps >= 4 or self.review_due and self.steps >= 3):
            self.steps = 0
            self.review_due = False
            return tuple(self.samples)
        return ()


def _box(box):
    return [round(value, 2) for value in box]


def frame_time(captured):
    return datetime.fromtimestamp(captured).astimezone().isoformat(timespec='milliseconds')


def sample_material(sample, names=None):
    names = names or {}
    status, faces = sample.faces
    face_status = {'not_run':'未执行', 'failed':'失败'}.get(status, '已比对' if faces else '未检出')
    people = [{'轨迹':f"T{p['track']}" if p.get('track') is not None else '未定',
               '位置':_box(p['box'])} for p in sample.people]
    measured = []
    for face in faces:
        basis = ('原轨迹与本帧面孔比对有冲突，待核' if face.get('track_disagreement') else face_basis(face))
        row = {'轨迹':f"T{face['track']}" if face.get('track') is not None else '未定',
               '位置':_box(face['box']), '面孔':face.get('face') or '未定', '依据':basis}
        if face.get('object_id') in names and not (face.get('ambiguous') or face.get('track_disagreement')):
            row['人物候选'] = names[face['object_id']]
        if face.get('score') is not None:
            row['相似度'] = face['score']
        if face.get('gap') is not None:
            row['分差'] = face['gap']
        if comparison := face.get('direct_comparison'):
            row['有冲突的本帧比对'] = comparison
        measured.append(row)
    return {'采样时间':frame_time(sample.captured), 'YOLO检出人数':sample.detection.get('raw_person_count'),
            'YOLO人体':people, '人脸状态':face_status, '人脸':measured}


def window_material(sample, names):
    data = sample_material(sample, names)
    data['YOLO人体'] = [[p['轨迹'], *(round(v*100) for v in p['位置'])] for p in data['YOLO人体']]
    for face in data['人脸']:
        face['位置'] = [round(v*100) for v in face['位置']]
    return data


def prepare_window(store, subject, samples, names):
    from PIL import Image

    anchor = samples[-1]
    old = store.jev_background(subject, anchor.frame)
    context = {'五帧连续观察': True, '当前采样':frame_time(anchor.captured)}
    if old:
        context.update({'旧场截止':frame_time(old['captured']),
                        '旧场文字（以旧场截止为准）':old['text'][:240]})
    images, owners = [], set()
    try:
        for index, sample in enumerate(samples, 1):
            raw = store.image(sample.frame, subject)
            if index < WINDOW_SIZE:
                with Image.open(BytesIO(raw)) as image:
                    half = image.resize((max(1,image.width//2), max(1,image.height//2)), Image.Resampling.LANCZOS)
                    encoded = BytesIO()
                    half.save(encoded, 'JPEG', quality=80)
                    raw = encoded.getvalue()
            facts = window_material(sample, names)
            facts['距末帧秒数'] = round(sample.captured - anchor.captured, 2)
            images.append({'label':f'图{index}（{"当前清晰图" if index == WINDOW_SIZE else "较早缩图"}）',
                           'image':raw, 'facts':facts})
            owners.update(f['object_id'] for f in sample.faces[1] if f.get('object_id') in names)
    except KeyError:
        return None
    if sum(len(page['image']) for page in images) > store.config.max_image_bytes:
        return None
    if old:
        # The prior text can contain a name that isn't repeated in this window.
        owners.update(owner for owner, name in names.items() if name and name in old['text'])
    return BriefInputs('change' if old else 'scene',context,images,[s.frame for s in samples],
                       samples[0].captured,owners,old['frame'] if old else None)
