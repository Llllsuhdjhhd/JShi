"""Independent analyzers contribute evidence; absence and failure stay explicit."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from collections import Counter
from time import time


@dataclass(frozen=True)
class VisualEvidence:
    module: str
    frame: str
    observed_at: float
    status: str
    result: object = None
    completed_at: float = 0
    version: str = "1"
    error: str = ""


class EvidenceModules:
    def __init__(self, modules=()):
        self.modules = dict(modules)

    def analyze(self, image, frame, captured, *, subject, detections=(), track_view=None):
        def run(name, module):
            try:
                import inspect
                parameters = inspect.signature(module.analyze).parameters
                kwargs = {'subject':subject}
                if 'observed_at' in parameters: kwargs['observed_at'] = captured
                if 'frame' in parameters: kwargs['frame'] = frame
                if 'detections' in parameters: kwargs['detections'] = detections
                if 'track_view' in parameters: kwargs['track_view'] = track_view
                value = module.analyze(image, **kwargs)
                status = value.pop('_status', 'completed') if isinstance(value, dict) else 'completed'
                return asdict(VisualEvidence(name, frame, captured, status, value, time()))
            except Exception as exc:
                return asdict(VisualEvidence(name, frame, captured, 'failed', None, time(), error=type(exc).__name__))
        if not self.modules:
            return []
        if len(self.modules) == 1:
            return [run(*next(iter(self.modules.items())))]
        with ThreadPoolExecutor(max_workers=min(4, len(self.modules))) as pool:
            jobs = [pool.submit(run, name, module) for name, module in self.modules.items()]
            return [job.result() for job in jobs]


def frame_faces(analysis, frame, captured):
    """Pair a measurement and its later review only on the same sampled face."""
    faces, boxes = [], {}
    rows = [r for r in analysis if r.get('module') in {'face', 'face_review'}
            and r.get('status') == 'completed' and r.get('frame') == frame and r.get('observed_at') == captured]
    for row in sorted(rows, key=lambda r: r['module'] == 'face_review'):
        for face in (row.get('result') or {}).get('faces', ()):
            if not isinstance(face, dict):
                continue
            box = tuple(face.get('box') or ())
            if row['module'] == 'face_review' and box in boxes:
                index = boxes[box]
                faces[index] = {**faces[index], 'ambiguous': False, **face}
            else:
                if box:
                    boxes[box] = len(faces)
                faces.append(face)
    counts = Counter(f.get('face') for f in faces)
    return [{**f, 'ambiguous': True} if f.get('face') and counts[f['face']] > 1 else f for f in faces]


def face_basis(face):
    if face.get('ambiguous'):
        return '本帧面孔候选有歧义，身份待核对'
    if face.get('basis') == '人体轨迹延续':
        identity = '已有对应的人物候选' if face.get('object_id') else '姓名未关联'
        return f'沿用人体轨迹上的面孔记录，{identity}，本帧未重新比对'
    if face.get('object_id'):
        return face.get('basis') or '本帧人脸与已关联参考照匹配'
    if face.get('face'):
        return '本帧直接比对所得面孔代号，姓名未关联'
    return '本帧检测到面孔，跨帧归属未知'


FAMILIAR_FACE_TASK = (
    '对方问是否认识时，面孔可靠匹配旧照，就直接告诉对方你认得这张脸。'
    '眼前的人能对应到以前的交往，就按已有关系接话，说起具体往事时以当时的记录为据。已给并能对应眼前人的称呼直接沿用；'
    '称呼未知也可以接着聊，眼下确实需要且对方还没给过才问。')


def previous_face_observation(face):
    if face.get('ambiguous') or face.get('object_id') or not face.get('face'):
        return ''
    note = face.get('prior_face_observation') or ''
    if note and face.get('basis') == '人体轨迹延续':
        return '沿用本轮稍早的直接比对。' + note
    return note


def visible_people(snapshot):
    """Named face evidence on the exact camera frame, separate from speaker attribution."""
    people = {}
    positions = {}
    for entry in snapshot.get('analysis', ()):
        if (entry.get('module') not in {'face', 'face_review'} or entry.get('status') != 'completed'
                or entry.get('frame') != snapshot['frame'] or entry.get('observed_at') != snapshot['captured']):
            continue
        for face in (entry.get('result') or {}).get('faces', ()):
            owner = face.get('object_id')
            if not owner or face.get('ambiguous'):
                continue
            basis = face.get('basis') or '本帧人脸与已关联参考照匹配'
            people[owner] = basis
            box = face.get('box')
            if (isinstance(box, (tuple, list)) and len(box) == 4
                    and all(type(n) in (float,int) and 0 <= n <= 1 for n in box)
                    and box[0] < box[2] and box[1] < box[3]):
                x = (box[0] + box[2]) / 2
                region = '左侧' if x < 1/3 else '右侧' if x > 2/3 else '中部'
                positions.setdefault(owner, set()).add(region)
    for owner, regions in positions.items():
        position = '面孔在该帧画面' + next(iter(regions)) if len(regions) == 1 else '同帧多个位置匹配该候选，位置待核对'
        people[owner] += '（' + position + '）'
    return people


def lone_face_track(sample):
    """An unnamed face and a sole tracked body in one measured frame."""
    if not sample.get('field_stream'):
        return None
    modules = {row['module']: row.get('result') or {} for row in sample.get('analysis', ())
               if row.get('status') == 'completed' and row.get('frame') == sample['frame']
               and row.get('observed_at') == sample['captured']}
    faces = modules.get('face', {}).get('faces', ())
    people = [r for r in modules.get('local_detection', {}).get('detections', ()) if r.get('class') == 'person']
    if len(faces) != 1 or len(people) != 1:
        return None
    face = faces[0]
    if (not face.get('face') or face.get('ambiguous') or face.get('object_id')
            or face.get('track') is None or face['track'] != people[0].get('track')):
        return None
    return (sample['field_stream'], sample['field_start'], face['track'], face['face'])


def contemporaneous_faces(snapshot, utterance):
    start, end = utterance.recorded_start_at_ms, utterance.recorded_end_at_ms
    return (type(start) in (float, int) and type(end) in (float, int) and 0 < start <= end
            and start-2000 <= snapshot['captured']*1000 <= end+2000)
