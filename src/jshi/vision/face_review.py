"""Bounded local second look at uncertain face matches, attached only to the sampled frame."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
import logging
from threading import Lock
from time import monotonic, time

from jshi.core.person_names import known_names
from jshi.recognition.face_register import profile_statuses
from .evidence import VisualEvidence


_SCENE_FACE_AGE = 2.5  # A face probe and an observation need not use the same camera sample.


class FaceReview:
    def __init__(self, store, config, model, faces):
        self.store, self.config, self.model, self.faces = store, config, model, faces
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vision-face-review')
        self.lock = Lock()
        self.closed = False
        self.future = None
        self.last_start = float('-inf')
        self.recent = deque(maxlen=128)

    def for_scene(self, subject, frame, people, profiles, *, timeout):
        """Run one local comparison within the visual JEV deadline. No evidence or labels are written."""
        if (timeout <= 0 or not self.config.face_enabled or not self.config.portrait_enabled
                or not self.config.cloud_enabled or not getattr(self.model, 'local_face_route', lambda: None)()):
            return None
        deadline = monotonic() + timeout
        with self.lock:
            if (self.closed or self.future is not None and not self.future.done()
                    or monotonic() - self.last_start < self.config.cooldown_seconds):
                return None
            self.future = future = self.executor.submit(
                self._scene_comparison, subject, frame, people, profiles, deadline)
        try:
            return future.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
            future.cancel()
        except Exception as exc:
            logging.getLogger(__name__).info('Scene face comparison unavailable (%s)', type(exc).__name__)
        return None

    def _scene_pair(self, subject, frame, people):
        # Select the last measurement as of the reviewed frame, including negative
        # results. A newer empty or disputed observation must not revive an older face.
        with self.store.db() as db:
            db.execute('pragma busy_timeout=50')
            row = db.execute("""select a.captured as anchor, a.source, a.capture_id, n.captured as latest,
                       f.id, f.captured, e.data from frames a
                join live_capture l on l.subject=a.subject and l.capture_id=a.capture_id
                join sample_current u on u.subject=a.subject
                join frames n on n.id=u.frame and n.field_stream=a.field_stream
                join frames f on f.subject=a.subject and f.field_stream=a.field_stream
                    and f.source=a.source and f.capture_id=a.capture_id
                join evidence e on e.frame=f.id and e.module='face'
                where a.subject=? and a.id=? and a.source!='photo' and a.sample_ready=1
                    and a.captured<=n.captured and f.captured between a.captured-? and a.captured
                order by f.captured desc,f.rowid desc limit 1""", (subject, frame, _SCENE_FACE_AGE)).fetchone()
        if not row or not 0 <= time() - row['captured'] <= 6:
            return None
        evidence = json.loads(row['data'])
        measured = (evidence.get('result') or {}).get('faces', ())
        if evidence['status'] != 'completed' or len(measured) not in (0, 1):
            return None
        if len(measured) == 1:
            face = measured[0]
            track = face.get('track')
            if (track is None or face.get('track_disagreement') or face.get('candidate_object_id')
                    or face.get('basis') == '人体轨迹延续' or face.get('identity_status') == 'confirmed'
                    or (face.get('object_id') and not face.get('ambiguous'))):
                return None
            for stamp in dict.fromkeys((row['anchor'], row['latest'])):
                snap = people.snapshot(subject, row['source'], row['capture_id'], stamp)
                seen = [p for p in (snap or {}).get('result', ()) if p['presence'] == 'present']
                if len(seen) != 1 or seen[0]['track'] != track:
                    return None
                person = seen[0]
                if (person['segment_start'] > row['captured'] or person['last_seen'] < row['captured']
                        or person['identity_status'] in ('conflict', 'confirmed')):
                    return None
            pair = self.faces.weak_review(subject, row['id'], track)
            if pair and (not face.get('object_id') or face['object_id'] == pair['object_id']):
                return row['id'], track, row['anchor'] - row['captured'], pair
            return None
        track = None
        for stamp in dict.fromkeys((row['anchor'], row['latest'])):
            snap = people.snapshot(subject, row['source'], row['capture_id'], stamp)
            seen = [p for p in (snap or {}).get('result', ()) if p['presence'] == 'present']
            if len(seen) != 1:
                return None
            person = seen[0]
            if (person['track'] is None or (track is not None and person['track'] != track)
                    or person['segment_start'] > row['captured'] or person['last_seen'] < row['captured']
                    or person['identity_status'] in ('conflict', 'confirmed')):
                return None
            track = person['track']
        pair = self.faces.weak_review(subject, row['id'], track)
        return (row['id'], track, row['anchor'] - row['captured'], pair) if pair else None

    def _scene_comparison(self, subject, frame, people, profiles, deadline):
        chosen = self._scene_pair(subject, frame, people)
        if not chosen:
            return None
        measured, track, age, pair = chosen
        key = (subject, measured, track)
        with self.lock:
            remaining = deadline - monotonic()
            if self.closed or remaining <= 0 or key in self.recent:
                return None
            self.recent.append(key)
            self.last_start = monotonic()
        verdict = self.model.compare_face(pair['live'], pair['reference'], timeout=remaining)
        if (verdict not in ('支持', '不符', '看不清') or monotonic() >= deadline
                or chosen != self._scene_pair(subject, frame, people)):
            return None
        result = {'本机双图比对': verdict, '距本帧秒数': round(age, 1)}
        if verdict == '支持':
            owner = pair['object_id']
            name = known_names({owner: owner}, profiles).get(owner)
            if not name:
                return None
            result['候选人物'] = name
        return result

    def submit(self, subject, frame, observed_at, track_view, track, box, live, candidates):
        if (not self.config.cloud_enabled or not self.config.face_enabled or not candidates
                or not live or not getattr(self.model, 'local_face_route', lambda: None)()):
            return False
        candidates = tuple(candidates[:2])
        with self.lock:
            now = monotonic()
            if (self.closed or self.future is not None and not self.future.done()
                    or now - self.last_start < self.config.cooldown_seconds):
                return False
            key = (subject, sha256(live).digest(), tuple((face, oid, sha256(ref).digest())
                                                        for face, oid, ref in candidates))
            if key in self.recent:
                return False
            self.recent.append(key)
            self.last_start = now
            self.future = self.executor.submit(self._review, subject, frame, observed_at, track_view,
                                               track, tuple(box), live, candidates, key)
            return True

    def _review(self, subject, frame, observed_at, track_view, track, box, live, candidates, key):
        try:
            verdicts = []
            for _, _, reference in candidates:
                with self.lock:
                    if self.closed:
                        return
                verdicts.append(self.model.compare_face(live, reference))
            # A competing candidate that remains unreadable keeps the group unresolved.
            supported = (verdicts.count('支持') == 1 and '看不清' not in verdicts)
            result = {'faces':[], 'comparisons':verdicts, 'box':box}
            references = self.faces.references
            if references is None:
                return
            expected = {face:oid for face, oid, _ in candidates}
            with references.lock:
                statuses = profile_statuses(references.path.parent, set(expected.values()))
                if (references.bound_objects(subject, expected) != expected or
                        any(statuses.get(owner) != 'confirmed' for owner in expected.values())):
                    return
                if supported:
                    face, object_id, _ = candidates[verdicts.index('支持')]
                    item = {'face':face, 'object_id':object_id, 'certainty':'tentative',
                            'basis':'本机双图复核', 'box':box, 'match_pool':'confirmed'}
                    if track is not None:
                        item['track'] = track
                    result['faces'].append(item)
                evidence = VisualEvidence('face_review', frame, observed_at, 'completed', result, time())
                self._write_frame(subject, frame, observed_at, track_view, evidence)
        except Exception as exc:
            with self.lock:
                self.recent.remove(key)  # Allow a transient error to retry after cooldown.
            logging.getLogger(__name__).info('Local face comparison unavailable (%s)', type(exc).__name__)
            evidence = VisualEvidence('face_review', frame, observed_at, 'failed', None, time(),
                                      error=type(exc).__name__)
            self._write_frame(subject, frame, observed_at, track_view, evidence)

    def _write_frame(self, subject, frame, observed_at, track_view, evidence):
        with self.store.db() as c:
            c.execute('begin immediate')
            source = c.execute('select source,capture_id,captured from frames where id=? and subject=?',
                               (frame, subject)).fetchone()
            if (not source or source['captured'] != observed_at
                    or track_view and (source['source'], source['capture_id']) != track_view
                    or not self.store._capture_matches(c, subject, source['capture_id'])):
                return
            with self.lock:
                if not self.closed:
                    c.execute("""insert into evidence(frame,module,data) values(?,?,?)
                              on conflict(frame,module) do update set data=excluded.data
                              where json_extract(evidence.data,'$.status')='failed'""",
                              (frame, 'face_review', json.dumps(asdict(evidence), ensure_ascii=False)))

    def close(self):
        with self.lock:
            self.closed = True
        self.executor.shutdown(wait=True, cancel_futures=True)
