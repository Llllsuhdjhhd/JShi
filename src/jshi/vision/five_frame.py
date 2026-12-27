"""A rolling camera window for local multimodal review."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO

from .brief_sheet import BriefInputs
from .evidence import face_basis
from .sampling import CaptureClock, QUICK_FRAME_INTERVAL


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



class FiveFrameSchedule:
    def __init__(self):
        self.samples = deque(maxlen=WINDOW_SIZE)
        self.scope = None
        self.steps = 0
        self.clock = CaptureClock(QUICK_FRAME_INTERVAL)

    def add(self, scope, sample):
        previous = self.samples[-1] if self.samples else None
        if scope != self.scope or previous and sample.captured - previous.captured > MAX_SAMPLE_GAP:
            self.samples.clear()
            self.scope, self.steps = scope, 0
            self.clock = CaptureClock(QUICK_FRAME_INTERVAL)
        if not self.clock.due(scope, sample.captured):
            return ()
        self.clock.accept(scope, sample.captured)
        self.samples.append(sample)
        self.steps += 1
        if len(self.samples) == WINDOW_SIZE and self.steps >= 4:
            self.steps = 0
            return tuple(self.samples)
        return ()


def _box(box):
    return [round(value, 2) for value in box]


def frame_time(captured):
    return datetime.fromtimestamp(captured).astimezone().isoformat(timespec='seconds')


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


def prepare_window(store, subject, samples, *, include_previous=True):
    from PIL import Image

    anchor = samples[-1]
    old = store.jev_background(subject, anchor.frame) if include_previous else None
    context = {'五帧连续观察': True, '当前采样':frame_time(anchor.captured)}
    if old:
        context.update({'旧场截止':frame_time(old['captured']),
                        '旧场文字（以旧场截止为准）':old['text'][:240]})
    images = []
    try:
        for index, sample in enumerate(samples, 1):
            raw = store.image(sample.frame, subject)
            if index < WINDOW_SIZE:
                with Image.open(BytesIO(raw)) as image:
                    half = image.resize((max(1,image.width//2), max(1,image.height//2)), Image.Resampling.LANCZOS)
                    encoded = BytesIO()
                    half.save(encoded, 'JPEG', quality=80)
                    raw = encoded.getvalue()
            facts = {'距末帧秒数': round(sample.captured - anchor.captured, 2)}
            images.append({'label':f'图{index}（{"当前清晰图" if index == WINDOW_SIZE else "较早缩图"}）',
                           'image':raw, 'facts':facts})
    except KeyError:
        return None
    if sum(len(page['image']) for page in images) > store.config.max_image_bytes:
        return None
    return BriefInputs('change' if old else 'scene',context,images,[s.frame for s in samples],
                       samples[0].captured,set(),old['frame'] if old else None)
