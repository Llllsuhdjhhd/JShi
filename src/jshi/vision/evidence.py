"""Independent analyzers contribute evidence; absence and failure stay explicit."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from collections import defaultdict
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

    def analyze(self, image, frame, captured, *, subject, detections=(), track_view=None, raw_person_count=None,
                view_changed=False, compare_only=False, face_views=None):
        def run(name, module):
            try:
                import inspect
                parameters = inspect.signature(module.analyze).parameters
                kwargs = {'subject':subject}
                if 'observed_at' in parameters: kwargs['observed_at'] = captured
                if 'frame' in parameters: kwargs['frame'] = frame
                if 'detections' in parameters: kwargs['detections'] = detections
                if 'track_view' in parameters: kwargs['track_view'] = track_view
                if 'raw_person_count' in parameters: kwargs['raw_person_count'] = raw_person_count
                if 'view_changed' in parameters: kwargs['view_changed'] = view_changed
                if 'compare_only' in parameters: kwargs['compare_only'] = compare_only
                if name == 'face' and 'face_views' in parameters: kwargs['face_views'] = face_views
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


def conflicting_face_matches(faces):
    owners = {f['face']: f['object_id'] for f in faces if f.get('face') and f.get('object_id')}
    groups = defaultdict(list)
    for face in faces:
        ref = face.get('face')
        owner = owners.get(ref) or face.get('object_id')
        if owner or ref:
            groups[('owner', owner) if owner else ('face', ref)].append(face)
    return [group for group in groups.values() if len(group) > 1]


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
    conflicts = {id(f) for group in conflicting_face_matches(faces) for f in group}
    return [{**f, 'ambiguous': True} if id(f) in conflicts else f for f in faces]


def confirmed_object_ids(analysis, frame, captured):
    """Unambiguous, confirmed identities measured on this frame only."""
    if not frame or captured is None:
        return ()
    return tuple(dict.fromkeys(
        face['object_id'] for face in frame_faces(analysis, frame, captured)
        if face.get('object_id') and face.get('identity_status') == 'confirmed'
        and not face.get('ambiguous') and not face.get('track_disagreement')
        and face.get('basis') != '人体轨迹延续'
    ))


def observation_verdicts(analysis, frame, captured, requests):
    """Accept explicit, versioned condition results from same-frame analyzers only."""
    demands = {req.request_id: req for req in requests if req.evidence_kind == 'structured'}
    verdicts = {}
    for row in analysis:
        if (row.get('frame') != frame or row.get('observed_at') != captured
                or row.get('status') != 'completed'):
            continue
        result = row.get('result')
        values = result.get('structured_verdicts') if isinstance(result, dict) else None
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            req = demands.get(key)
            if (not req or not isinstance(value, dict) or value.get('source_version') != req.source_version
                    or value.get('target_object_id', '') != req.required_target):
                continue
            observed = value.get('evidence')
            if type(observed) is not bool:
                continue
            if key in verdicts and verdicts[key][0] is not observed:
                verdicts[key] = (None, 'conflicting_frame_evidence')
            else:
                verdicts[key] = (observed, 'structured_frame_evidence')
    return verdicts


def face_basis(face):
    if face.get('track_disagreement'):
        if not face.get('face'):
            return '当前轨迹的身份有冲突，暂停称名，等待争议时点之后的清晰人脸复核'
        return '同一人仍在原轨迹上。本帧比对有分歧，沿用先前面孔作现场判断，等待清晰画面复核'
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
    '称呼未知也可以接着聊，眼下确实需要且对方还没给过才问。'
    '只有匿名面孔匹配时，把片场里的人名、附近听到的名字和自己以前说过的称呼留作待核线索。')


def previous_face_observation(face):
    if face.get('ambiguous') or face.get('object_id') or not face.get('face'):
        return ''
    note = face.get('prior_face_observation') or ''
    if note and face.get('basis') == '人体轨迹延续':
        return '沿用本轮稍早的直接比对。' + note
    return note


def visible_people(snapshot, *, direct_only=False):
    """Named face evidence on the exact camera frame, separate from speaker attribution."""
    people = {}
    for face in frame_faces(snapshot.get('analysis', ()), snapshot.get('frame'), snapshot.get('captured')):
        owner = face.get('object_id')
        if not owner or face.get('ambiguous') or (direct_only and face.get('basis') == '人体轨迹延续'):
            continue
        basis = face.get('basis') or '本帧人脸与已关联参考照匹配'
        box = face.get('box')
        if (isinstance(box, (tuple, list)) and len(box) == 4
                and all(type(n) in (float,int) and 0 <= n <= 1 for n in box)
                and box[0] < box[2] and box[1] < box[3]):
            x = (box[0] + box[2]) / 2
            region = '左侧' if x < 1/3 else '右侧' if x > 2/3 else '中部'
            basis += '（面孔在该帧画面' + region + '）'
        people[owner] = basis
    return people


def measured_person_tracks(observation):
    """Missing or incomplete detections cannot establish that the audience changed."""
    for row in observation.get('analysis') or ():
        if (row.get('module') == 'local_detection' and row.get('status') == 'completed'
                and row.get('frame') == observation['frame'] and row.get('observed_at') == observation['captured']):
            result = row.get('result') or {}
            people = [d.get('track') for d in result.get('detections') or () if d.get('class') == 'person']
            tracks = set(people)
            if None not in tracks and len(tracks) == len(people) == result.get('raw_person_count'):
                return tracks
    return None

def lone_face_track(sample):
    """An unnamed face and a sole tracked body in one measured frame."""
    if not sample.get('field_stream'):
        return None
    modules = {row['module']: row.get('result') or {} for row in sample.get('analysis', ())
               if row.get('status') == 'completed' and row.get('frame') == sample['frame']
               and row.get('observed_at') == sample['captured']}
    faces = modules.get('face', {}).get('faces', ())
    detection = modules.get('local_detection', {})
    people = [r for r in detection.get('detections', ()) if r.get('class') == 'person']
    if detection.get('raw_person_count', 0) > 1 or len(faces) != 1 or len(people) != 1:
        return None
    face = faces[0]
    if (not face.get('face') or face.get('ambiguous') or face.get('track_disagreement') or face.get('object_id')
            or face.get('track') is None or face['track'] != people[0].get('track')):
        return None
    return (sample['field_stream'], sample['field_start'], face['track'], face['face'])


def contemporaneous_faces(snapshot, utterance):
    start, end = utterance.recorded_start_at_ms, utterance.recorded_end_at_ms
    return (type(start) in (float, int) and type(end) in (float, int) and 0 < start <= end
            and start-2000 <= snapshot['captured']*1000 <= end+2000)
