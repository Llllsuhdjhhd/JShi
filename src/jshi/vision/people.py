"""Track presence and match faces on the camera timeline."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from itertools import combinations
from threading import RLock
from time import time

from .evidence import EvidenceModules, VisualEvidence
from .faces import _face_overlap, same_face_identity


@dataclass
class Track:
    box: list
    seen: float
    match: dict = field(default_factory=dict)
    checked: float = 0
    disputed: float = 0
    disputed_owner: str = ''
    present: bool = True
    support: dict = field(default_factory=dict)


class PeopleWorker:
    def __init__(self, store, faces, on_update=None):
        self.store = store
        self.faces = EvidenceModules({'face': faces})
        self.on_update = on_update
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-identity')
        self.lock = RLock()
        self.scope = None
        self.generation = 0
        self.at = 0
        self.completed = 0
        self.tracks = {}
        self.overlap = set()
        self.history = deque(maxlen=20)
        self.reads = deque(maxlen=128)
        self.last_item = None
        self.pending = None
        self.running = self.closed = False

    def tracked(self, item, detections, raw_count):
        scope = (item.subject, item.source, (item.clock or {}).get('capture_id', ''))
        now = item.captured
        bodies = {row['track']: row['box'] for row in detections
                  if row.get('class') == 'person' and row.get('track') is not None}
        with self.lock:
            if self.closed or (scope == self.scope and now <= self.at):
                return
            if scope != self.scope or now - self.at > 4.5:
                self._reset()
            self.scope, self.at = scope, now
            self.last_item = item
            self.completed = time()
            self.tracks = {key: row for key, row in self.tracks.items() if now - row.seen <= 30}
            overlap = {key for left, right in combinations(bodies, 2)
                       if _face_overlap(bodies[left], bodies[right]) >= .12 for key in (left, right)}
            for key, row in self.tracks.items():
                row.present = key in bodies
                if key in overlap and key not in self.overlap:
                    self._dispute(row, now)
                if not row.present and any(_face_overlap(row.box, box) >= .08 for box in bodies.values()):
                    self._dispute(row, now)
            for key, box in bodies.items():
                row = self.tracks.setdefault(key, Track(box, now))
                row.box, row.seen, row.present = box, now, True
                if key in self.overlap - overlap:
                    # Only a measurement after the bodies separate can resolve the dispute.
                    self._dispute(row, now)
                elif key in overlap and not row.disputed:
                    self._dispute(row, now)
            self.overlap = overlap
            self.history.append((now,bodies))
            if bodies:
                self.pending = (scope, self.generation, item, detections, raw_count)
                if not self.running:
                    self.running = True
                    self.executor.submit(self._drain)
        self._notify(item, scope, 'track')

    def _reset(self):
        self.generation += 1
        self.scope = None
        self.tracks.clear()
        self.overlap.clear()
        self.history.clear()
        self.pending = None
        self.last_item = None

    def reset(self):
        with self.lock:
            self._reset()

    @staticmethod
    def _dispute(row, at):
        row.disputed = max(row.disputed, at)
        row.disputed_owner = row.match.get('object_id') or row.disputed_owner
        row.match = {}
        row.support.clear()

    def review(self, subject, source, capture, first, at, box):
        """Apply a camera observation to tracks at the cited time and position."""
        scope = (subject, source, capture)
        with self.lock:
            if self.scope != scope or at > self.at or self.at - at > 4.5:
                return
            candidates = next((bodies for stamp,bodies in reversed(self.history) if first <= stamp <= at), {})
            changed = False
            for key, position in candidates.items():
                row = self.tracks.get(key)
                if row and row.checked <= at and _face_overlap(position, box) >= .12:
                    self._dispute(row, at)
                    changed = True
            item = self.last_item
        if changed and item:
            self._notify(item, scope, 'review')

    def _drain(self):
        while True:
            with self.lock:
                job, self.pending = self.pending, None
                if self.closed or job is None:
                    self.running = False
                    return
            scope, generation, item, detections, raw_count = job
            try:
                self._measure(scope, generation, item, detections, raw_count)
            except Exception as exc:
                self.store.error(item.subject, exc)

    def _measure(self, scope, generation, item, detections, raw_count):
        now = item.captured
        rows = self.faces.analyze(item.image, item.frame, now, subject=item.subject,
                                  detections=detections, track_view=scope[1:],
                                  raw_person_count=raw_count, compare_only=True)
        evidence = rows[0]
        findings = (evidence.get('result') or {}).get('faces', ())
        counts = Counter(row.get('track') for row in findings)
        fingerprint = sha256(item.image).digest() if findings else None
        with self.lock:
            if self.closed or scope != self.scope or generation != self.generation:
                return
            for finding in findings:
                key = finding.get('track')
                row = self.tracks.get(key)
                if not row or key in self.overlap or counts[key] != 1 or now <= row.disputed or now < row.checked:
                    finding.update(face='', object_id='', ambiguous=True)
                    continue
                if finding.get('ambiguous') or not finding.get('face'):
                    if not row.disputed and not row.match.get('face') and finding.get('object_id'):
                        row.match = {**finding, 'identity_status':'candidate'}
                        row.checked = now
                    continue
                earlier = row.match.get('face')
                match = finding.get('object_id')
                if earlier and not same_face_identity(row.match, finding) and row.match.get('identity_status') != 'candidate':
                    self._dispute(row, now)
                    finding.update(face='', object_id='', ambiguous=True, track_disagreement=True)
                    continue
                duplicate = next((other for t,other in self.tracks.items() if t != key and other.present
                                  and match and other.match.get('identity_status') == 'confirmed'
                                  and other.match.get('object_id') == match), None)
                if duplicate:
                    finding.update(face='', object_id='', ambiguous=True, track_disagreement=True)
                    self._dispute(duplicate, now)
                    self._dispute(row, now)
                    continue
                finding['identity_status'] = 'confirmed' if finding.get('object_id') else 'familiar'
                if earlier != finding['face']:
                    row.support.clear()
                row.support.setdefault(fingerprint, item.frame)
                if len(row.support) > 4:
                    del row.support[next(iter(row.support))]
                row.match, row.checked, row.disputed = dict(finding), now, 0
                row.disputed_owner = ''
            self.completed = max(self.completed, evidence['completed_at'])
        if self.store.frame_is_live(item.subject, item.frame, scope[2]):
            self.store.add_evidence(item.subject, item.frame, rows)
            self._notify(item, scope, 'identity', generation=generation)

    def _notify(self, item, scope, stage, *, generation=None):
        if not self.on_update:
            return
        with self.lock:
            if self.scope != scope or self.closed or generation is not None and generation != self.generation:
                return
            # A face measured on an earlier frame can change the identity of a
            # track whose latest box is newer. Keep both capture references.
            latest = self.last_item if stage == 'identity' else item
            snapshot = self.snapshot(*scope, latest.captured)
            if snapshot and stage == 'identity':
                snapshot['face_frame'] = item.frame
        if snapshot:
            self.on_update(latest, snapshot, stage)

    def snapshot(self, subject, source, capture, at, *, read_frame=''):
        with self.lock:
            if self.scope != (subject, source, capture) or self.at > at or at - self.at > 4.5:
                return None
            if read_frame:
                self.reads.append({'frame':read_frame, 'captured_at':self.at, 'completed_at':self.completed, 'read_at':time()})
            return asdict(VisualEvidence('people', '', self.at, 'completed', [
                {'track': key, 'box': row.box, 'last_seen': row.seen,
                 'presence': 'present' if row.present else 'not_seen',
                 'identity_at': row.checked or None, 'conflicted_at':row.disputed or None,
                 'withheld_object_id':row.disputed_owner,
                 'identity_evidence':list(row.support.values()),
                 'identity_status': 'conflict' if row.disputed else row.match.get('identity_status','unknown'),
                 'object_id': row.match.get('object_id', '') if not row.disputed else ''}
                for key, row in self.tracks.items()], self.completed))

    def close(self):
        with self.lock:
            self.closed = True
            self.pending = None
        self.executor.shutdown(wait=True, cancel_futures=True)
