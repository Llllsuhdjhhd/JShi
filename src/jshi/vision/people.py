"""Track presence and match faces on the camera timeline."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from itertools import combinations
from threading import RLock
from time import time

from . import face_views as angles
from .trajectory import center
from .evidence import EvidenceModules, VisualEvidence
from .faces import _face_overlap, same_face_identity


# A hint lives for at most two uninterrupted camera gaps after the last
# direct comparison. Anonymous hits and new body boxes never renew it.
TRACK_GAP = 4.5
CANDIDATE_TTL = 2 * TRACK_GAP


def current_tracks(tracks, at):
    """Keep anonymous crossing history on the tracker, not on a newly measured face."""
    visible = [p for p in tracks if p['presence'] == 'present']
    if len(visible) != 1:
        return tracks
    person = visible[0]
    checked = person.get('identity_at')
    if (person['identity_status'] not in ('confirmed', 'candidate') or not person.get('object_id')
            or not checked or person.get('conflicted_at') or person.get('last_seen') != at
            or not (person.get('segment_start') or 0) <= checked <= at):
        return tracks
    # A named or evidenced dispute always survives. In particular a new
    # body number on its own cannot clear an unresolved crossing.
    return [p for p in tracks if not (
        p['presence'] == 'not_seen' and p['identity_status'] == 'conflict'
        and p.get('last_seen', at) < checked and p.get('conflicted_at') and p['conflicted_at'] <= checked
        and not any(p.get(k) for k in ('object_id', 'withheld_object_id', 'disputed_frames',
                                         'identity_evidence', 'before_crossing'))
    )]


def _lower_body_echo(detections, raw_count, tracks):
    """Find a weak new lower-body box nested in the established single body.

    ByteTrack can surface boxes below the detector's person-count threshold.
    Defer crossing adjudication briefly, never discard the raw face inputs.
    """
    people = [p for p in detections if p.get('class') == 'person']
    if raw_count != 1 or len(people) != 2 or any(p.get('confidence') is None for p in people):
        return None
    weak, strong = sorted(people, key=lambda p: p['confidence'])
    key = weak.get('track')
    prior = tracks.get(strong.get('track'))
    if (key is None or key in tracks or not prior or not prior.present or prior.disputed
            or sum(row.present for row in tracks.values()) != 1
            or weak['confidence'] >= .25 or strong['confidence'] < .65
            or _face_overlap(prior.box, strong['box']) < .65):
        return None
    x, y, right, bottom = strong['box']
    a, b, c, d = weak['box']
    width, height = right - x, bottom - y
    if (width > 0 and height > 0 and y + .4 * height <= b < d
            and abs(d - bottom) <= .06 * height
            and max(abs(a - x), abs(c - right)) <= .12 * width):
        return key
    return None


def single_frame_tracks(tracks):
    """A spatial aid for one image. Temporal track references stay with sequences."""
    return [{key: value for key, value in track.items() if key != '轨迹'} for track in tracks]


@dataclass
class Track:
    box: list
    seen: float
    segment_start: float = 0
    first_position: tuple = ()
    first_frame: str = ''
    match: dict = field(default_factory=dict)
    checked: float = 0
    disputed: float = 0
    disputed_owner: str = ''
    present: bool = True
    support: dict = field(default_factory=dict)
    unknown_image: bytes = b''
    disputed_frames: tuple = ()
    needs_confirmation: bool = False
    last_view_attempt: float = 0
    window: angles.Window | None = field(default=None, repr=False)

    def weaken(self, at, single):
        # The old comparison, not the weak frame, owns this time limit.
        self.needs_confirmation = True
        if self.match.get('identity_status') == 'confirmed':
            self.match['from_confirmation'] = True
        self.match['identity_status'] = 'candidate'
        self.expire_candidate(at, single)

    def expire_candidate(self, at, single):
        if self.match.get('identity_status') != 'candidate':
            return
        if self.present and at - self.checked <= CANDIDATE_TTL and (single or not self.needs_confirmation):
            return
        self.match.clear()
        self.support.clear()
        self.checked = 0
        self.needs_confirmation = True


class PeopleWorker:
    def __init__(self, store, faces, on_update=None, *, collect_unknown=None):
        self.store = store
        self.faces = EvidenceModules({'face': faces})
        self.on_update = on_update
        self.on_face_evidence = None
        self.collect_unknown = collect_unknown
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-identity')
        self.lock = RLock()
        self.scope = None
        self.generation = 0
        self.run = None
        self.at = 0
        self.completed = 0
        self.tracks = {}
        self.overlap = set()
        self.echo = (None, 0)
        self.last_probe = None
        self.history = deque(maxlen=20)
        self.timeline = deque(maxlen=160)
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
            if scope != self.scope or now - self.at > TRACK_GAP:
                self._reset()
                self.run = item.frame
            self.scope, self.at = scope, now
            self.last_item = item
            self.completed = time()
            self.tracks = {key: row for key, row in self.tracks.items() if now - row.seen <= 30}
            echo = _lower_body_echo(detections, raw_count, self.tracks)
            count = self.echo[1] + 1 if echo is not None and echo == self.echo[0] else 1
            self.echo = (echo, count)
            if echo is not None and count <= 2:
                # Keep both boxes for face measurement. Only the presence
                # tracker waits for a third hit or independent support.
                bodies.pop(echo)
            overlap = {key for left, right in combinations(bodies, 2)
                       if _face_overlap(bodies[left], bodies[right]) >= .12 for key in (left, right)}
            absent = {key for key,row in self.tracks.items() if not row.present}
            lone = raw_count == 1 and sum(p.get('class') == 'person' for p in detections) == 1
            for key, row in self.tracks.items():
                row.present = key in bodies
                if row.window and (not lone or not row.present or now - row.window.last > TRACK_GAP
                                   or _face_overlap(row.box, bodies[key]) < .35):
                    row.window = None
                row.expire_candidate(now, len(bodies) == 1 and raw_count in (None, 1))
                if key in overlap and key not in self.overlap:
                    self._dispute(row, now)
                if not row.present and not row.disputed and any(_face_overlap(row.box, box) >= .08 for box in bodies.values()):
                    self._dispute(row, now)
            for key, box in bodies.items():
                row = self.tracks.setdefault(key, Track(box, now, now, tuple(center(box)), item.frame))
                if key in absent:
                    # A reused body number starts with no face evidence. Keep any
                    # crossing dispute until a fresh measurement can resolve it.
                    row.match.clear()
                    row.checked = 0
                    row.support.clear()
                    row.unknown_image = b''
                    row.needs_confirmation = False
                if key in absent or row.disputed == now or key in self.overlap - overlap:
                    row.segment_start, row.first_position, row.first_frame = now, tuple(center(box)), item.frame
                row.box, row.seen, row.present = box, now, True
                if key in self.overlap - overlap:
                    # Only a measurement after the bodies separate can resolve the dispute.
                    self._dispute(row, now)
                elif key in overlap and not row.disputed:
                    self._dispute(row, now)
            self.overlap = overlap
            self.history.append((now,bodies))
            self.timeline.append((now,self._current()))
            # Stable, recently confirmed tracks can carry identity between direct face checks.
            # Unknown people still need a current frame for a spoken confirmation.
            assignment=tuple((track,tuple(body)) for track,body in bodies.items())
            settled=all(self.tracks[key].match.get('identity_status')=='confirmed'
                        and 0<=now-self.tracks[key].checked<.45 for key in bodies)
            probe=(sha256(item.image).digest(),assignment) if bodies else None
            if probe and (not settled or probe!=self.last_probe or overlap):
                self.pending = (scope, self.generation, item, detections, raw_count)
                if not self.running:
                    self.running = True
                    self.executor.submit(self._drain)
            self.last_probe = probe
        self._notify(item, scope, 'track')

    def _reset(self):
        self.generation += 1
        self.scope = None
        self.tracks.clear()
        self.overlap.clear()
        self.echo = (None, 0)
        self.last_probe = None
        self.history.clear()
        self.timeline.clear()
        self.pending = None
        self.last_item = None

    def reset(self):
        with self.lock:
            self._reset()

    def _track_at(self, key, at):
        """Only apply a delayed result to the segment that supplied its frame."""
        row = self.tracks.get(key)
        return row if row and row.segment_start <= at else None

    @staticmethod
    def _dispute(row, at):
        row.window = None
        row.disputed = max(row.disputed, at)
        row.disputed_owner = row.match.get('object_id') or row.disputed_owner
        row.match = {}
        row.disputed_frames=tuple(row.support.values()) or row.disputed_frames
        row.support.clear()
        row.unknown_image=b''
        row.needs_confirmation = False

    def review(self, subject, source, capture, first, at, box):
        """Apply a camera observation to tracks at the cited time and position."""
        scope = (subject, source, capture)
        with self.lock:
            if self.scope != scope or at > self.at or self.at - at > TRACK_GAP:
                return
            stamp, candidates = next(((t, bodies) for t, bodies in reversed(self.history) if first <= t <= at), (at, {}))
            changed = False
            for key, position in candidates.items():
                row = self._track_at(key, stamp)
                if row and row.checked <= at and _face_overlap(position, box) >= .12:
                    self._dispute(row, at)
                    changed = True
            if changed:
                self.timeline.append((self.at,self._current()))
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
        views = angles.FrameViews() if (self.collect_unknown and self.collect_unknown() and item.source != 'photo') else None
        rows = self.faces.analyze(item.image, item.frame, now, subject=item.subject,
                                  detections=detections, track_view=scope[1:],
                                  raw_person_count=raw_count, compare_only=True, face_views=views)
        evidence = rows[0]
        findings = (evidence.get('result') or {}).get('faces', ())
        view = views[0] if views and len(findings) == 1 else None
        camera = self.faces.modules['face']
        marked = bool(view and view.image and angles.important(camera, item.subject, view.owner))
        context = None
        save_view = False
        counts = Counter(row.get('track') for row in findings)
        fingerprint = sha256(item.image).digest() if findings else None
        enroll=False
        before={}
        with self.lock:
            if self.closed or scope != self.scope or generation != self.generation:
                return
            if raw_count == 1 and sum(p.get('class') == 'person' for p in detections) == 2:
                accepted = next((b for t, b in reversed(self.history) if t == now), {})
                if len(accepted) == 1 and ((evidence.get('result') or {}).get('multiple_faces')
                                           or any(key not in accepted for key in counts)):
                    # Independent face evidence overrides deferred box overlap.
                    key, = accepted
                    if (track := self._track_at(key, now)) and track.checked <= now:
                        self._dispute(track, now)
                        counts[key] += 1
            for finding in findings:
                key=finding.get('track')
                track=self._track_at(key, now)
                if track and track.disputed and track.disputed_frames and not finding.get('ambiguous'):
                    before[key]=track.disputed_frames
            if (not view and self.collect_unknown and self.collect_unknown() and len(findings)==1 and raw_count==1
                    and sum(p.get('class') == 'person' for p in detections) == 1):
                candidate=findings[0]
                track=self._track_at(candidate.get('track'), now)
                if (track and track.present and not track.disputed and not track.needs_confirmation
                        and not track.match and not self.overlap and
                        not candidate.get('face') and not candidate.get('ambiguous') and not candidate.get('reason')):
                    enroll=bool(track.unknown_image and fingerprint!=track.unknown_image)
                    track.unknown_image=fingerprint
        if enroll and self.store.frame_is_live(item.subject,item.frame,scope[2]):
            with self.lock:
                if self.closed or scope != self.scope or generation != self.generation:
                    return
                track = self._track_at(candidate.get('track'), now)
                enroll = track and track.present and not track.disputed and not self.overlap
            if enroll:
                rows=self.faces.analyze(item.image,item.frame,now,subject=item.subject,detections=detections,
                                        track_view=scope[1:],raw_person_count=raw_count)
                evidence=rows[0]
                findings=(evidence.get('result') or {}).get('faces',())
                counts=Counter(r.get('track') for r in findings)
        prior={}
        for key,frames in before.items():
            for frame in reversed(frames):
                try:
                    records=self.store.evidence(frame,item.subject)
                except KeyError:
                    continue
                candidates=[f for record in records if record['module']=='face' and record['status']=='completed'
                            for f in record['result'].get('faces',[]) if f.get('track')==key and not f.get('ambiguous')]
                if len(candidates)==1:
                    prior[key]={'frame':frame,'box':candidates[0]['box'],'object_id':candidates[0].get('object_id','')}
                    break
        measured = tuple(counts) or tuple(p['track'] for p in detections
                                         if p.get('class') == 'person' and p.get('track') is not None)
        with self.lock:
            if self.closed or scope != self.scope or generation != self.generation:
                return
            for finding in findings:
                key = finding.get('track')
                row = self._track_at(key, now)
                if not row or key in self.overlap or counts[key] != 1 or now <= row.disputed or now < row.checked:
                    finding.update(face='', object_id='', ambiguous=True)
                    continue
                single = (raw_count in (None, 1) and len(findings) == 1
                          and sum(t.present for t in self.tracks.values()) == 1)
                earlier = row.match.get('face')
                match = finding.get('object_id')
                prior_owner = row.match.get('object_id')
                status = row.match.get('identity_status')
                if (view and not view.image and single and row.present and not row.disputed
                        and not prior_owner and not row.match.get('candidate_object_id')
                        and not finding.get('ambiguous') and self.at - now <= CANDIDATE_TTL):
                    # Keep the raw comparison (including any anonymous hit) intact.
                    # A corroborated hint can only start a candidate, never refresh one.
                    row.support.clear()
                    row.match = {'face': view.face, 'object_id': view.owner, 'identity_status': 'candidate'}
                    row.checked = now
                    row.needs_confirmation = True
                    continue
                if finding.get('ambiguous') or not finding.get('face'):
                    if prior_owner and finding.get('ambiguous') and not row.disputed:
                        row.weaken(self.at, single)
                        continue
                    # An anonymous cluster should not hide a fresh weak
                    # comparison against a named reference in a lone track.
                    if (not row.disputed and row.present and match and not prior_owner
                            and (not earlier or single) and self.at - now <= CANDIDATE_TTL):
                        row.support.clear()
                        row.match = {**finding, 'identity_status':'candidate'}
                        row.checked = now
                    continue
                if prior_owner and not match and not finding.get('candidate_object_id'):
                    # A privately numbered, unbound face is not a second known
                    # person. Keep its raw evidence separate from the last name.
                    finding['identity_status'] = 'familiar' if finding.get('score') is not None else 'unknown'
                    row.weaken(self.at, single)
                    continue
                # Only a direct hit can replace an anonymous number. Two
                # incompatible known owners still require an explicit dispute.
                newly_named = match and not prior_owner and not row.match.get('candidate_object_id') and single
                # Two different anonymous sample numbers on a lone track
                # cannot establish a conflict between named identities.
                anonymous = (single and not match and not prior_owner and not row.disputed
                             and not row.match.get('candidate_object_id') and not finding.get('candidate_object_id'))
                if (earlier and not same_face_identity(row.match, finding)
                        and not newly_named and not anonymous
                        and (status != 'candidate' or row.match.get('from_confirmation'))):
                    self._dispute(row, now)
                    finding.update(face='', object_id='', ambiguous=True, track_disagreement=True)
                    continue
                duplicate = next((other for t,other in self.tracks.items() if t != key and other.present
                                  and other.segment_start <= now
                                  and match and other.match.get('identity_status') == 'confirmed'
                                  and other.match.get('object_id') == match), None)
                if duplicate:
                    finding.update(face='', object_id='', ambiguous=True, track_disagreement=True)
                    self._dispute(duplicate, now)
                    self._dispute(row, now)
                    continue
                if row.disputed and key in prior:
                    finding['before_crossing']=prior[key]
                if (view and view.image and view.novel and single and row.present and not row.disputed
                        and status == 'confirmed' and prior_owner == match == view.owner and earlier == view.face
                        and 0 < now - row.checked <= TRACK_GAP and fingerprint not in row.support
                        and (not row.last_view_attempt or now - row.last_view_attempt >= (5 if marked else 10))):
                    save_view = True
                    row.last_view_attempt = now
                finding['identity_status'] = ('confirmed' if finding.get('object_id') else
                                              'familiar' if finding.get('score') is not None else 'unknown')
                if earlier != finding['face']:
                    row.support.clear()
                row.support.setdefault(fingerprint, item.frame)
                if len(row.support) > 4:
                    del row.support[next(iter(row.support))]
                row.match, row.checked, row.disputed = dict(finding), now, 0
                if match:
                    row.needs_confirmation = False
                row.disputed_owner = ''
                row.disputed_frames = ()
            if len(measured) == 1 and (track := self._track_at(measured[0], now)):
                if (views is not None and views.single and evidence['status'] == 'completed'
                        and track.present and not track.disputed and not self.overlap and self.at == now
                        and (track.window or marked)):
                    track.window, context = angles.observe(
                        track.window, item, track.box, findings[0] if findings else {}, view,
                        partial=views.partial, marked=marked, max_gap=TRACK_GAP)
                else:
                    track.window = None
            if any(self._track_at(key, now) for key in measured):
                self.completed = max(self.completed, evidence['completed_at'])
                self.timeline.append((self.at, self._current()))
        if self.store.frame_is_live(item.subject, item.frame, scope[2]):
            self.store.add_evidence(item.subject, item.frame, rows)
            # Keep evidence on the original frame, but do not announce an old
            # measurement as a presence or identity change in a newer segment.
            with self.lock:
                if (self.closed or scope != self.scope or generation != self.generation
                        or not any(self._track_at(key, now) for key in measured)):
                    return
            if self.on_face_evidence:
                self.on_face_evidence(item.subject, item.frame)
            self._notify(item, scope, 'identity', generation=generation, measured=measured)
            if (save_view or context) and self.collect_unknown():
                with self.lock:
                    track = self._track_at(measured[0], now)
                    if (self.closed or scope != self.scope or generation != self.generation
                            or not track or track.disputed or not track.present or track.checked != now
                            or track.match.get('object_id') != view.owner
                            or track.match.get('identity_status') != 'confirmed'):
                        return
                if context and not all(self.store.frame_is_live(item.subject, key, scope[2])
                                       for key in (context.before, context.frame)):
                    context = None
                if self.store.frame_is_live(item.subject, item.frame, scope[2]):
                    angles.remember(camera, item.subject, item.frame, now, view,
                                    context=context, save_view=save_view)

    def _notify(self, item, scope, stage, *, generation=None, measured=()):
        if not self.on_update:
            return
        with self.lock:
            if self.scope != scope or self.closed or generation is not None and generation != self.generation:
                return
            if stage == 'identity' and not any(self._track_at(key, item.captured) for key in measured):
                return
            # A face measured on an earlier frame can change the identity of a
            # track whose latest box is newer. Keep both capture references.
            latest = self.last_item if stage == 'identity' else item
            snapshot = self.snapshot(*scope, latest.captured)
            if snapshot:
                snapshot['run'] = self.run
            if snapshot and stage == 'identity':
                snapshot['face_frame'] = item.frame
        if snapshot:
            self.on_update(latest, snapshot, stage)

    def snapshot(self, subject, source, capture, at, *, read_frame=''):
        with self.lock:
            if self.scope != (subject, source, capture):
                return None
            for stamp, sample in reversed(self.timeline):
                if stamp <= at:
                    if at-stamp > TRACK_GAP:
                        return None
                    if read_frame:
                        self.reads.append({'frame':read_frame,'captured_at':stamp,
                                           'completed_at':sample['completed_at'],'read_at':time()})
                    from copy import deepcopy
                    result = deepcopy(sample)
                    for person in result['result']:
                        if (person['identity_status'] == 'candidate'
                                and at - (person['identity_at'] or 0) > CANDIDATE_TTL):
                            person.update(identity_status='unknown', object_id='', identity_at=None)
                    return result
            return None

    def at_frame(self,subject,frame):
        view=self.store.frame(frame,subject)
        at=view['captured']
        snap=self.snapshot(subject,view['source'],view['capture_id'],at,read_frame=frame)
        if snap:
            labels={'conflict':'待复核','confirmed':'已确认','candidate':'候选',
                    'familiar':'匿名熟悉','unknown':'未知'}
            names=self.store.known_visual_names() if any(
                p.get('object_id') and p.get('identity_status') in ('confirmed','candidate') for p in snap['result']) else {}
            def attribution(person):
                status=person['identity_status']
                label=labels[status]
                name=names.get(person.get('object_id','')) if status in ('confirmed','candidate') else ''
                return f'{label}:{name}' if name else label
            return [{'轨迹':'T'+str(p['track']),'框':[round(v*100) for v in p['box']],
                     '可见':p['presence']=='present','距实见秒':round(at-p['last_seen'],1),
                     '归属':attribution(p)}
                    for p in snap['result']]
        # Delayed observers can still look up the detector result on their exact source frame.
        for row in self.store.evidence(frame,subject):
            if row['module']=='local_detection' and row['status']=='completed':
                return [{'轨迹':'T'+str(p['track']),'框':[round(v*100) for v in p['box']],'可见':True}
                        for p in (row.get('result') or {}).get('detections',()) if p.get('class')=='person' and p.get('track') is not None]
        return []

    def _current(self):
        return asdict(VisualEvidence('people', '', self.at, 'completed', [
                {'track': key, 'box': row.box, 'last_seen': row.seen, 'segment_start':row.segment_start, 'first_position':row.first_position, 'first_frame':row.first_frame,
                 'presence': 'present' if row.present else 'not_seen',
                 'identity_at': row.checked or None, 'conflicted_at':row.disputed or None,
                 'withheld_object_id':row.disputed_owner,'disputed_frames':list(row.disputed_frames),
                 'identity_evidence':[] if row.needs_confirmation else list(row.support.values()),
                 'before_crossing':None if row.needs_confirmation else row.match.get('before_crossing'),
                 **({'identity_pending':True} if row.needs_confirmation else {}),
                 'identity_status': 'conflict' if row.disputed else row.match.get('identity_status','unknown'),
                 'object_id': row.match.get('object_id', '') if not row.disputed else ''}
                for key, row in self.tracks.items()], self.completed))

    def close(self):
        with self.lock:
            self.closed = True
            self.pending = None
            for track in self.tracks.values():
                track.window = None
        self.executor.shutdown(wait=True, cancel_futures=True)
