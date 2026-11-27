"""Independent analyzers contribute evidence; absence and failure stay explicit."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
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


def contemporaneous_faces(snapshot, utterance):
    start, end = utterance.recorded_start_at_ms, utterance.recorded_end_at_ms
    return (type(start) in (float, int) and type(end) in (float, int) and 0 < start <= end
            and start-2000 <= snapshot['captured']*1000 <= end+2000)
