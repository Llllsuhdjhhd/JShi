"""Optional local face embeddings, anonymous enrollment and explicit identity links."""
from pathlib import Path
from collections import Counter, OrderedDict
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import sqlite3
from threading import RLock
from time import time

from jshi.recognition.face_register import profile_statuses
from . import face_views as angles


# A lower bound for offering a comparison, independent of identity confirmation.
_WEAK_REVIEW_FLOOR = .30
_WEAK_REVIEW_FRAMES = 64
_PARTIAL_DETECT_THRESHOLD = .6


@dataclass(frozen=True, repr=False)
class _WeakCandidate:
    face: str
    owner: str
    sample_hash: str
    score: float
    live: bytes


def cosine(a, b):
    import math
    denominator = math.sqrt(sum(x*x for x in a) * sum(x*x for x in b))
    return sum(x*y for x,y in zip(a,b)) / denominator if denominator else -1


def same_face_identity(first, second):
    if first.get('object_id') and second.get('object_id'):
        return first['object_id'] == second['object_id']
    return bool(first.get('face') and first['face'] == second.get('face'))


class FaceReferences:
    def __init__(self, root, config, important_person=None):
        self.important_person = important_person
        self.path = Path(root) / 'face_references.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.lock = RLock()
        with closing(sqlite3.connect(self.path)) as c, c:
            c.executescript('''
                create table if not exists faces(subject text, face text, object_id text not null default '',
                    basis text not null default '', primary key(subject,face));
                create table if not exists sample_observations(subject text,frame text,description text,primary key(subject,frame));
                create table if not exists sample_captures(subject text,frame text,capture_id text,primary key(subject,frame));
                create table if not exists portrait_visits(subject text,face text,captured real,primary key(subject,face));
                create table if not exists face_archive_sync(subject text,face text,revision integer not null,
                    primary key(subject,face));
                create table if not exists face_labels(seq integer primary key, subject text not null,
                    face text not null, old_owner text not null, owner text not null, frame text not null,
                    basis text not null, recorded real not null);
                create table if not exists face_label_reasons(seq integer primary key, reason text not null);
                create index if not exists face_label_subject on face_labels(subject,seq);
                create table if not exists samples(subject text, face text, hash text, image blob,
                    feature text, observed real, frame text not null default '', primary key(subject,face,hash));
            ''')
            if 'frame' not in {r[1] for r in c.execute('pragma table_info(samples)')}:
                c.execute("alter table samples add column frame text not null default ''")

            c.execute('create index if not exists sample_frame on samples(subject,frame)')

    def note_frame(self, subject, frame, description):
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            c.execute("""insert or replace into sample_observations select ?,?,? where exists
                (select 1 from samples where subject=? and frame=?)""",(subject,frame,description[:1000],subject,frame))

    @staticmethod
    def _rank_samples(db, subject, feature, candidates):
        """One best sample per contender. Read embeddings only for the selected pool."""
        best, by_sample = {}, {}
        if candidates:
            rows = db.execute('select face, hash, feature from samples where subject=? and face in '
                              '(select value from json_each(?))', (subject,json.dumps(list(candidates))))
            for face, sample_hash, embedding in rows:
                score = cosine(feature, json.loads(embedding))
                by_sample.setdefault(face, {})[sample_hash] = score
                key = candidates[face]
                if key not in best or score > best[key][0]:
                    best[key] = (score, face, sample_hash)
        return sorted(best.values(), key=lambda item:item[0], reverse=True), by_sample

    def match_or_enroll(self, subject, feature, image, *, observed_at=None, frame='', capture='', collect=True,
                        review_known=False, defer_matched_sample=False, allow_new=True, weak_candidates=None,
                        face_views=None):
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            c.execute('begin immediate' if collect else 'begin')
            identities = dict(c.execute('select face,object_id from faces where subject=?', (subject,)))
            states = profile_statuses(self.path.parent, set(filter(None, identities.values())))
            confirmed = {face:owner for face,owner in identities.items() if states.get(owner)=='confirmed'}
            known, by_sample = self._rank_samples(c, subject, feature, confirmed)
            anchors = by_sample
            threshold, min_gap = self.config.face_match_threshold, self.config.face_match_gap
            known_hit = bool(known and known[0][0] >= threshold)
            if known_hit:
                ranked = known
            else:
                unconfirmed = {face:face for face,owner in identities.items()
                               if states.get(owner) not in ('confirmed','rejected')}
                ranked, by_sample = self._rank_samples(c, subject, feature, unconfirmed)
            score, match, _ = ranked[0] if ranked else (None, None, None)
            gap = score - ranked[1][0] if len(ranked)>1 else None
            reliable = match is not None and score >= threshold and (gap is None or gap >= min_gap)
            owner = confirmed.get(match, '')
            if owner and gap is None:
                reliable = reliable and score >= min(1,threshold+min_gap)
            # Keep the known-person ranking separate even when the direct
            # measurement selected a familiar anonymous face. Nothing from this
            # side channel belongs in serialized evidence or sample collection.
            if weak_candidates is not None and known and not (known_hit and reliable):
                value, face, sample_hash = known[0]
                if (value >= _WEAK_REVIEW_FLOOR and image and
                        (len(known) == 1 or (value > known[1][0] and value - known[1][0] >= min_gap))):
                    weak_candidates.append(_WeakCandidate(face, confirmed[face], sample_hash, value, image))
            if face_views is not None and known and image:
                value, face, anchor = known[0]
                # A separate return channel keeps face pixels and embeddings out of serialized evidence.
                if owner and reliable and threshold + max(.10, 2*min_gap) <= value:
                    # A near-duplicate is still useful to delimit an observation,
                    # even though storing another copy would add no information.
                    face_views.append(angles.FaceView(face, owner, anchor, feature, capture, image,
                        novel=value < min(.85, self.config.portrait_similarity_limit)))
                elif (not known_hit and weak_candidates and not identities.get(match)):
                    hint = angles.FaceView(face, confirmed[face], anchor, feature, capture)
                    if angles.supports(self.path.parent, subject, hint, anchors[face], threshold, observed_at):
                        face_views.append(hint)
            if not reliable:
                familiar={}
                if known_hit:
                    pool={f:f for f,o in identities.items() if states.get(o) not in ('confirmed','rejected')}
                    anonymous,_=self._rank_samples(c,subject,feature,pool)
                    if anonymous and anonymous[0][0]>=threshold and (len(anonymous)==1 or anonymous[0][0]-anonymous[1][0]>=min_gap):
                        familiar={'anonymous_familiarity':anonymous[0][1]}
                if review_known and known and (known_hit or match is None or score < threshold):
                    candidates = []
                    for value, face, sample_hash in known[:2]:
                        if value < threshold-min_gap or known[0][0]-value > min_gap:
                            break
                        sample = c.execute('select image from samples where subject=? and face=? and hash=?',
                                           (subject, face, sample_hash)).fetchone()
                        candidates.append((face, confirmed[face], sample[0]))
                    if candidates:
                        return {'face':'', 'object_id':'', 'certainty':'unknown', 'ambiguous':True,
                                '_review_candidates':candidates,**familiar}
                # Ambiguous close matches must not seed another identity or contaminate one.
                if match is not None and score >= self.config.face_match_threshold:
                    return {'face':match, 'object_id':owner, 'certainty':'tentative' if owner else 'unknown',
                            'ambiguous':True, 'score':round(score,3), 'gap':round(gap,3) if gap is not None else None,**familiar}
                if not allow_new:
                    return {'face':'', 'object_id':'', 'certainty':'unknown'}
                if not collect:
                    return {'face':'','object_id':'','certainty':'unknown','reference_collection':'disabled'}
                number = c.execute('select count(*) from faces where subject=?', (subject,)).fetchone()[0] + 1
                if number > self.config.face_identity_limit:
                    return {'face':'', 'object_id':'', 'certainty':'unknown', 'reference_collection':'capacity_reached'}
                match = f'F{number}'
                c.execute('insert into faces(subject,face) values(?,?)', (subject,match))
                identities[match] = ''
            image_hash = sha256(image).hexdigest()
            previous = ''
            if reliable and not owner and capture and observed_at:
                from .face_familiarity import prior_reference
                minimum = self.config.face_match_threshold
                if len(ranked) > 1:
                    minimum = max(minimum, ranked[1][0] + min_gap)
                eligible = {key: value for key, value in by_sample[match].items() if value >= minimum}
                previous = prior_reference(c, self.path.parent/'vision'/'vision.sqlite3', subject, match,
                                           eligible, capture=capture, observed=observed_at, image_hash=image_hash)
            deferred = {}
            if collect:
                if reliable and defer_matched_sample:
                    deferred['_pending_sample'] = (feature, image, identities[match], score)
                else:
                    self._save_sample(c, subject, match, owner, feature, image, score, observed_at, frame, capture)
            return {'face':match, 'object_id':owner, 'certainty':'tentative' if owner else 'unknown',
                    'match_pool':'confirmed' if known_hit else 'unconfirmed',
                    **({'candidate_object_id':identities[match]} if states.get(identities[match])=='provisional' else {}),
                    **deferred, **({'prior_face_observation':previous} if previous else {}),
                    'score':round(score,3) if score is not None else None, 'gap':round(gap,3) if gap is not None else None}

    def _save_sample(self, c, subject, match, owner, feature, image, score, observed_at, frame, capture):
        # A later visit can provide visual experience even after biometric enrollment is full.
        if owner and observed_at and frame:
            recent = c.execute('select max(observed) from samples where subject=? and face=?',(subject,match)).fetchone()[0]
            period = c.execute('select captured from portrait_visits where subject=? and face=?',(subject,match)).fetchone()
            if recent and observed_at-max(recent,period[0] if period else 0)>=86400:
                from jshi.recognition.photos import PersonPhotos
                PersonPhotos(self.path.parent).put(subject,owner,image,captured=observed_at,frame=frame,
                    basis='period_face_match', evidence=(f'视觉面孔关联 {match}',),status='candidate')
                c.execute('insert or replace into portrait_visits values(?,?,?)',(subject,match,observed_at))
        count = c.execute('select count(*) from samples where subject=? and face=?', (subject,match)).fetchone()[0]
        # Automatic anonymous reference collection is bounded and can be disabled.
        if count < self.config.portrait_limit and (count == 0 or score is None or score < self.config.portrait_similarity_limit):
            stored = c.execute('insert or ignore into samples(subject,face,hash,image,feature,observed,frame) values(?,?,?,?,?,?,?)',
                      (subject,match,sha256(image).hexdigest(),image,json.dumps(feature),observed_at if observed_at is not None else time(),frame))
            if stored.rowcount and capture and frame:
                c.execute('insert or ignore into sample_captures values(?,?,?)',(subject,frame,capture))
            if owner and (self.important_person is None or self.important_person(subject, owner)):
                from jshi.recognition.photos import PersonPhotos
                PersonPhotos(self.path.parent).put(subject, owner, image,
                    captured=observed_at, frame=frame, basis='local_face_match',
                    evidence=(f'视觉面孔关联 {match}',), status='candidate')

    def collect_frame_samples(self, subject, pending, observed_at, frame, capture):
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            c.execute('begin immediate')
            for face, (feature, image, owner, score) in pending:
                if face.get('ambiguous'):
                    continue
                ref = face['face']
                current = c.execute('select object_id from faces where subject=? and face=?', (subject, ref)).fetchone()
                if current and current[0] == owner:
                    self._save_sample(c, subject, ref, face.get('object_id',''), feature, image, score, observed_at, frame, capture)

    def single_confirmed_reference(self, subject):
        """Return (face, owner, sample_hash) when exactly one confirmed person is enrolled."""
        try:
            path = self.path.resolve().as_uri() + '?mode=ro'
            with self.lock, closing(sqlite3.connect(path, uri=True, timeout=.2)) as db:
                identities = dict(db.execute('select face,object_id from faces where subject=?', (subject,)))
                states = profile_statuses(self.path.parent, set(filter(None, identities.values())))
                confirmed = [(face, owner) for face, owner in identities.items() if states.get(owner) == 'confirmed']
                if len(confirmed) != 1:
                    return None
                face, owner = confirmed[0]
                row = db.execute(
                    'select hash from samples where subject=? and face=? order by observed desc, rowid desc limit 1',
                    (subject, face),
                ).fetchone()
                return (face, owner, row[0]) if row and row[0] else None
        except sqlite3.Error:
            return None

    def bound_objects(self, subject, faces):
        if not faces:
            return {}
        marks = ','.join('?' for _ in faces)
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            return dict(c.execute(f'select face,object_id from faces where subject=? and face in ({marks})',
                                  (subject, *faces)))

    def bind(self, subject, face, object_id, *, basis, frame="", reason="", other_faces=(), require_unbound=False):
        if not object_id or basis not in (
            'main_visual_association', 'spoken_identity_confirmation', 'field_identity_confirmation', 'manual',
        ):
            raise ValueError('explicit visual identity association required')
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            c.execute('begin immediate')
            row = c.execute('select object_id,basis from faces where subject=? and face=?', (subject,face)).fetchone()
            if row is None:
                raise KeyError('face unavailable')
            old_owner, old_basis = row
            if require_unbound and old_owner:
                raise ValueError('该面孔已有归属，请刷新后核对')
            if other_faces and basis != 'manual':
                marks = ','.join('?' for _ in other_faces)
                conflict = c.execute(f'select 1 from faces where subject=? and object_id=? and face in ({marks})',
                                     (subject, object_id, *other_faces)).fetchone()
                if conflict:
                    raise ValueError('another face in this frame already matches the specified person')
            if old_owner and old_owner != object_id and basis != 'manual':
                raise ValueError('existing identity conflict requires manual correction')
            if not old_owner and basis != 'manual' and c.execute(
                    'select 1 from faces where subject=? and object_id=? limit 1', (subject, object_id)).fetchone():
                raise ValueError('该人物已有另一张登记面孔，本次未独立匹配，需核对后再关联')
            latest = c.execute("""select l.seq,r.reason from face_labels l left join face_label_reasons r
                on r.seq=l.seq where l.subject=? and l.face=? order by l.seq desc limit 1""",
                (subject, face)).fetchone()
            revision = latest[0] if latest else None
            priority = {
                'main_visual_association': 1,
                'spoken_identity_confirmation': 2,
                'field_identity_confirmation': 2,
                'manual': 3,
            }
            stronger = priority[basis] > priority.get(old_basis, 0)
            supplies_reason = reason and basis == old_basis and (not latest or not latest[1])
            if old_owner != object_id or stronger or supplies_reason:
                revision = c.execute("""insert into face_labels(subject,face,old_owner,owner,frame,basis,recorded)
                    values(?,?,?,?,?,?,?)""", (subject,face,old_owner,object_id,frame,basis,time())).lastrowid
                if reason:
                    c.execute('insert into face_label_reasons values(?,?)', (revision, reason[:160]))
                c.execute('update faces set object_id=?,basis=? where subject=? and face=?',
                          (object_id,basis,subject,face))
            else:
                basis = old_basis
        # Project the committed label into the separate photo store. On retry, use the
        # durable revision log, since faces.object_id already contains the new owner.
        from jshi.recognition.photos import PersonPhotos
        with self.lock, closing(sqlite3.connect(self.path)) as c, c:
            c.execute('begin immediate')
            active = c.execute('select object_id from faces where subject=? and face=?',(subject,face)).fetchone()[0]
            if active != object_id:
                return revision
            photos = c.execute('select image,observed,frame from samples where subject=? and face=?',(subject,face)).fetchall()
            archive = PersonPhotos(self.path.parent)
            previous = c.execute("""select distinct old_owner from face_labels where subject=? and face=?
                and old_owner!='' and old_owner!=? and seq>coalesce((select revision from face_archive_sync
                where subject=? and face=?),0)""",(subject,face,object_id,subject,face)).fetchall()
            for (old_owner,) in previous:
                archive.withdraw_face_association(subject, old_owner, face)
            if self.important_person is not None and not self.important_person(subject, object_id):
                # Prefer the clearest available aligned portrait for an ordinary profile.
                from PIL import Image, ImageFilter, ImageStat
                from io import BytesIO
                def detail(sample):
                    with Image.open(BytesIO(sample[0])) as im:
                        edges = im.convert('L').filter(ImageFilter.FIND_EDGES)
                        return ImageStat.Stat(edges.crop((1, 1, edges.width-1, edges.height-1))).var[0]
                if photos:
                    representative = max(photos, key=detail)
                    latest = max(photos, key=lambda photo:photo[1])
                    first = min(photos, key=lambda photo:photo[1])
                    photos = [first, latest] if latest[1]-first[1]>=86400 else [representative]
            for photo, at, frame in photos:
                archive.put(subject, object_id, photo, captured=at, frame=frame, basis=basis,
                            evidence=(f'视觉面孔关联 {face}',), status='confirmed')
            if revision is not None:
                c.execute('insert or replace into face_archive_sync values(?,?,?)',(subject,face,revision))
        return revision


@dataclass
class TrackMatch:
    box: list
    last_seen: float
    checked: float
    match: dict
    recheck: bool = False
    challenger: tuple = ()
    body_box: list | None = None


def _face_overlap(a, b):
    width = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    intersection = width * height
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - intersection
    return intersection / union if union > 0 else 0


def _head_crop(decoded, box):
    """Crop the upper 60% of a tracked person box if large and detailed enough for VLM review."""
    if decoded is None or len(box) != 4:
        return None
    import cv2
    height, width = decoded.shape[:2]
    left, top, right, bottom = box
    x1 = max(0, min(width, int(round(left * width))))
    x2 = max(0, min(width, int(round(right * width))))
    y1 = max(0, min(height, int(round(top * height))))
    y2 = max(0, min(height, int(round((top + (bottom - top) * 0.6) * height))))
    if min(x2 - x1, y2 - y1) < 64:
        return None
    crop = decoded[y1:y2, x1:x2]
    detail = cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F)
    if detail[8:-8, 8:-8].var() < 16:
        return None
    ok, encoded = cv2.imencode('.jpg', crop)
    return encoded.tobytes() if ok else None


def _person_track(face_box, people):
    x, y = (face_box[0]+face_box[2])/2, (face_box[1]+face_box[3])/2
    owners = [p.get('track') for p in people
              if p['box'][0] <= x <= p['box'][2] and p['box'][1] <= y <= p['box'][3]]
    return owners[0] if len(owners) == 1 else None


class LocalFaces:
    def __init__(self, root, config, extractor=None, important_person=None):
        self.important_person = important_person
        self.config = config
        self.root = Path(root)
        self.references = None
        self.extractor = extractor
        self.detector = self.recognizer = None
        self.track_lock = RLock()
        self.track_scope = None
        self.matches = {}
        self.review_candidates = None
        self._weak_reviews = OrderedDict()

    def weak_review(self, subject, frame, track):
        """Return the original crop pair only while its enrollment is still valid."""
        with self.track_lock:
            entry = self._weak_reviews.get((subject, frame))
            refs = self.references
            if (not entry or entry[0] != track or refs is None
                    or not self.config.face_enabled or not self.config.portrait_enabled):
                return None
            candidate = entry[1]
            try:
                path = refs.path.resolve().as_uri() + '?mode=ro'
                with refs.lock, closing(sqlite3.connect(path, uri=True, timeout=.2)) as db:
                    if profile_statuses(self.root, {candidate.owner}).get(candidate.owner) != 'confirmed':
                        return None
                    row = db.execute("""select s.image from samples s join faces f
                        on f.subject=s.subject and f.face=s.face
                        where s.subject=? and s.face=? and f.object_id=? and s.hash=?""",
                        (subject, candidate.face, candidate.owner, candidate.sample_hash)).fetchone()
            except sqlite3.Error:
                return None
            if not row or not row[0] or sha256(row[0]).hexdigest() != candidate.sample_hash:
                return None
            return dict(face=candidate.face, object_id=candidate.owner, score=candidate.score,
                        live=candidate.live, reference=row[0])

    def bound_objects(self, subject, faces):
        from jshi.recognition.face_register import read_face_register
        if self.references is not None:
            return self.references.bound_objects(subject, faces)
        # Only synchronize lazy initialization. Once open, a name lookup need not
        # wait for the detector or for alignment of the current camera frame.
        with self.track_lock:
            return read_face_register(self.root, subject, references=faces)

    def _scan(self, decoded, *, partial=False):
        import cv2
        # Some camera streams deliver landscape pixels with the face on its side.
        # Align the portrait in detector coordinates, but track it in camera coordinates.
        for rotation in (None, cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE):
            view = decoded if rotation is None else cv2.rotate(decoded, rotation)
            height, width = view.shape[:2]
            self.detector.setInputSize((width, height))
            _, faces = self.detector.detect(view)
            found = []
            min_size = min(self.config.face_min_size, 40) if partial else self.config.face_min_size
            for face in faces if faces is not None else ():
                x, y, w, h = face[:4]
                if min(w, h) < min_size:
                    continue
                left, top, right, bottom = x / width, y / height, (x+w) / width, (y+h) / height
                if rotation == cv2.ROTATE_90_CLOCKWISE:
                    box = (top, 1-right, bottom, 1-left)
                elif rotation == cv2.ROTATE_90_COUNTERCLOCKWISE:
                    box = (1-bottom, left, 1-top, right)
                else:
                    box = (left, top, right, bottom)
                item = {'box': [round(float(max(0, min(1, v))), 3) for v in box], 'landmarks': face}
                if partial:
                    item['partial_detect'] = True
                found.append(item)
            if found:
                return view, found
        return decoded, []

    def _detect(self, image):
        import cv2
        import numpy as np
        if self.detector is None:
            self.detector = cv2.FaceDetectorYN.create(self.config.face_detector_model, '', (320,320), .9)
            self.recognizer = cv2.FaceRecognizerSF.create(self.config.face_recognizer_model, '')
        decoded = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
        view, found = self._scan(decoded)
        if not found and hasattr(self.detector, 'setScoreThreshold'):
            self.detector.setScoreThreshold(_PARTIAL_DETECT_THRESHOLD)
            try:
                view, found = self._scan(decoded, partial=True)
            finally:
                self.detector.setScoreThreshold(.9)
        return view, found

    def _measure(self, decoded, face, subject, observed_at, frame, capture, *, defer_sample=False, allow_new=True,
                 compare_only=False, weak_candidates=None, allow_collect=True, face_views=None):
        if (compare_only or not self.config.portrait_enabled) and not (self.root/'face_references.sqlite3').is_file():
            return {'face':'', 'object_id':'', 'certainty':'unknown', 'reference_collection':'disabled'}
        if self.references is None:
            self.references = FaceReferences(self.root, self.config, self.important_person)
        if decoded is None:
            feature, sample = face['feature'], face['image']
        else:
            import cv2
            aligned = self.recognizer.alignCrop(decoded, face['landmarks'])
            if compare_only or self.config.portrait_enabled:
                detail = cv2.Laplacian(cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY), cv2.CV_64F)
                if detail[8:-8, 8:-8].var() < 16:
                    return {'face':'', 'object_id':'', 'certainty':'unknown', 'reason':'low_detail'}
            feature = self.recognizer.feature(aligned).flatten().tolist()
            _, encoded = cv2.imencode('.jpg', aligned)
            sample = encoded.tobytes()
        match = self.references.match_or_enroll(subject, feature, sample, observed_at=observed_at,
                                               frame=frame, capture=capture,
                                               collect=self.config.portrait_enabled and not compare_only and allow_collect,
                                               review_known=not compare_only and self.review_candidates is not None and bool(frame),
                                               defer_matched_sample=defer_sample, allow_new=allow_new and allow_collect,
                                               weak_candidates=weak_candidates, face_views=face_views)
        if '_review_candidates' in match:
            match['_review_image'] = sample
        return match

    def analyze(self, image, *, subject, observed_at=None, frame='', detections=(), track_view=None,
                raw_person_count=None, view_changed=False, compare_only=False, face_views=None):
        if not self.config.face_enabled:
            return {'_status':'not_run', 'reason':'disabled', 'faces':[]}
        models = (self.config.face_detector_model, self.config.face_recognizer_model)
        if self.extractor is None and not all(p and Path(p).is_file() for p in models):
            return {'_status':'not_run', 'reason':'missing_models', 'faces':[]}
        with self.track_lock:
            # Count every measured frame, including empty or rejected frames, so
            # an old crop cannot linger through a long run of strong matches.
            review_key = (subject, frame)
            if compare_only and frame and self.config.portrait_enabled:
                self._weak_reviews[review_key] = None
                self._weak_reviews.move_to_end(review_key)
                if len(self._weak_reviews) > _WEAK_REVIEW_FRAMES:
                    self._weak_reviews.popitem(last=False)
            decoded, found = (None, self.extractor(image)) if self.extractor else self._detect(image)
            people = [p for p in detections if p.get('class') == 'person' and len(p.get('box', ())) == 4]
            if compare_only:
                tracks = [_person_track(face['box'], people) for face in found]
                counts = Counter(tracks)
                capture = track_view[1] if track_view else ''
                usable = [(face, track) for face, track in zip(found, tracks)
                          if track is not None and counts[track] == 1]
                weak = [] if (frame and self.config.portrait_enabled and raw_person_count in (None, 1)
                              and len(people) == len(found) == len(usable) == 1) else None
                if (isinstance(face_views, angles.FrameViews) and self.config.portrait_enabled
                        and frame and capture and raw_person_count == len(people) == 1
                        and len(found) == len(usable) <= 1):
                    face_views.single = True
                    face_views.partial = bool(found and found[0].get('partial_detect'))
                if (weak is None or raw_person_count != 1 or not capture or not observed_at
                        or found[0].get('partial_detect')):
                    face_views = None
                matches = [{**self._measure(decoded, face, subject, observed_at, frame, capture,
                                            allow_new=False, compare_only=True, weak_candidates=weak,
                                            face_views=face_views,
                                            **({'allow_collect': False} if face.get('partial_detect') else {})),
                            'track':track, 'box':face['box']} for face, track in usable]
                if weak:
                    self._weak_reviews[review_key] = (usable[0][1], weak[0])
                elif (not any(m.get('object_id') or m.get('reason') == 'low_detail' for m in matches)
                      and frame and self.config.portrait_enabled
                      and decoded is not None and raw_person_count in (None, 1) and len(people) == 1
                      and people[0].get('track') is not None
                      and (self.root / 'face_references.sqlite3').is_file()):
                    if self.references is None:
                        self.references = FaceReferences(self.root, self.config, self.important_person)
                    single_ref = self.references.single_confirmed_reference(subject)
                    if single_ref:
                        crop = _head_crop(decoded, people[0]['box'])
                        if crop:
                            self._weak_reviews[review_key] = (
                                people[0]['track'],
                                _WeakCandidate(single_ref[0], single_ref[1], single_ref[2], 0.0, crop),
                            )
                from .evidence import conflicting_face_matches
                for group in conflicting_face_matches(matches):
                    for candidate in group:
                        candidate['ambiguous'] = True
                # In overlapping boxes a face centre can have two possible
                # tracks and get dropped from matches. Keep that independent
                # population signal for the single-body continuity check.
                if raw_person_count == 1 and len(people) == 2 and len(found) > 1:
                    return {'faces': matches, 'multiple_faces': True}
                return {'faces': matches}
            # Entering, leaving or replacing a participant can leave the same track at
            # the same position. Recheck the actual faces at that transition.
            single = len(people) == 1 and raw_person_count in (None, 1) and len(found) <= 1
            population = (1 if single else len(found), len(people), raw_person_count, frozenset(p.get('track') for p in people))
            scope = (subject, track_view, population)
            tracks = [_person_track(face['box'], people) for face in found]
            counts = Counter(tracks)
            prior = self.matches if scope == self.track_scope and track_view and not view_changed else {}
            if prior and self.references is not None:
                owners = {t.match['object_id'] for t in prior.values() if t.match.get('object_id')}
                statuses = profile_statuses(self.root, owners)
                prior = {key:t for key,t in prior.items() if not t.match.get('object_id')
                         or statuses.get(t.match['object_id'])=='confirmed'}
            self.track_scope, self.matches = scope, {}
            if single and not found and observed_at is not None:
                # No visible face to report. Keep the last measurement briefly when
                # the same single body remains, and remeasure as soon as a face returns.
                for track, old in prior.items():
                    body = people[0]['box']
                    if (0 < observed_at - old.last_seen <= 4.5 and observed_at - old.checked <= 30
                            and old.body_box and _face_overlap(old.body_box, body) >= .6):
                        self.matches[track] = TrackMatch(old.box, observed_at, old.checked, old.match,
                                                         recheck=True, body_box=body)
            result = []
            pending = []
            capture = track_view[1] if isinstance(track_view, tuple) and len(track_view) == 2 else ''
            for face, track in zip(found, tracks):
                box = face['box']
                stable_track = track is not None and counts[track] == 1 and track_view and observed_at is not None
                previous = prior.get(track) if stable_track else None
                body_box = people[0]['box'] if single else None
                # A gap, overlapping trajectories, or a discontinuous face position requires a fresh sample.
                reuse = (not self.config.five_frame and previous is not None and not previous.recheck and 0 < observed_at - previous.last_seen <= 4
                         and observed_at - previous.checked < 12 and _face_overlap(previous.box, box) >= .5
                         and not any(_face_overlap(p.box, box) > .15 for t, p in prior.items() if t != track))
                if reuse:
                    match = previous.match
                    self.matches[track] = TrackMatch(box, observed_at, previous.checked, match, body_box=body_box)
                    result.append({'box':box, 'face':match['face'], 'object_id':match.get('object_id',''),
                                   'certainty':match['certainty'], 'track':track, 'basis':'人体轨迹延续',
                                   **{k:match[k] for k in ('match_pool','candidate_object_id') if k in match},
                                   **({'prior_face_observation':match['prior_face_observation']} if match.get('prior_face_observation') else {}),
                                   'check_age_s':round(observed_at - previous.checked)})
                else:
                    body_overlap = _face_overlap(previous.body_box, body_box) if single and previous and previous.body_box else 0
                    continuous = (single and previous is not None and 0 < observed_at - previous.last_seen <= 4.5
                                  and (body_overlap >= .8 or _face_overlap(previous.box, box) >= .25
                                       or body_overlap >= .6 and _face_overlap(previous.box, box) >= .1))
                    match = self._measure(decoded, face, subject, observed_at, frame, capture,
                                          defer_sample=len(found) > 1 or continuous,
                                          allow_new=(not continuous) and not face.get('partial_detect'),
                                          **({'allow_collect': False} if face.get('partial_detect') else {}))
                    pending_sample = match.pop('_pending_sample', None)
                    candidates = match.pop('_review_candidates', ())
                    if continuous and (match.get('ambiguous') or not same_face_identity(previous.match, match)):
                        # A run of low-quality or nearly tied matches cannot outvote
                        # a clear measurement of the same continuously tracked body.
                        minimum = max(self.config.face_match_threshold,
                                      (previous.match.get('score') or 0) - self.config.face_match_gap)
                        candidate = (match.get('face') if not match.get('ambiguous')
                                     and (match.get('score') or 0) >= minimum else '')
                        crop = pending_sample[1] if pending_sample else face.get('image', image)
                        signature = sha256(crop).digest()
                        corroborated = (candidate and previous.challenger and previous.challenger[0] == candidate
                                        and previous.challenger[1] != signature)
                        if not corroborated:
                            self.matches[track] = TrackMatch(box, observed_at, previous.checked, previous.match,
                                recheck=True, challenger=(candidate, signature) if candidate else (), body_box=body_box)
                            finding = {'box':box, 'track':track, 'face':previous.match['face'],
                                'object_id':previous.match.get('object_id',''), 'certainty':'tentative',
                                'basis':'人体轨迹延续', 'track_disagreement':True,
                                **{k:previous.match[k] for k in ('match_pool','candidate_object_id') if k in previous.match},
                                'check_age_s':round(observed_at - previous.checked)}
                            if self.config.five_frame:
                                finding['ambiguous'] = True
                                finding['direct_comparison'] = {k:match[k] for k in ('face','score','gap','ambiguous') if k in match}
                            result.append(finding)
                            continue
                    if candidates:
                        sample = match.pop('_review_image')
                        self.review_candidates(subject, frame, observed_at, track_view, track, box, sample, candidates)
                    direct = {**match, 'box':box}
                    if stable_track:
                        direct['track'] = track
                    result.append(direct)
                    if pending_sample is not None:
                        pending.append((direct, pending_sample))
                    if stable_track and match.get('face') and not match.get('ambiguous'):
                        self.matches[track] = TrackMatch(box, observed_at, observed_at, match,
                            recheck=bool(single and not previous and not match.get('object_id')), body_box=body_box)
            # One identity cannot establish two people at once. Resolve the whole frame
            # before extending any previously enrolled face with another person's crop.
            from .evidence import conflicting_face_matches
            for group in conflicting_face_matches(result):
                for candidate in group:
                    self.matches.pop(candidate.get('track'), None)
                ranked = sorted(group, key=lambda f: f.get('score') or 0, reverse=True)
                winner = None
                if (all(f.get('score') is not None for f in ranked) and not ranked[0].get('ambiguous')
                        and ranked[0]['score'] - ranked[1]['score'] > self.config.face_match_gap):
                    winner = ranked[0]
                for candidate in group:
                    if candidate is not winner:
                        if self.config.five_frame:
                            candidate['direct_comparison'] = {k:candidate[k] for k in ('face','score','gap') if k in candidate}
                        candidate.update(face='', object_id='', certainty='unknown', ambiguous=True)
                        candidate.pop('prior_face_observation', None)
            if pending:
                self.references.collect_frame_samples(subject, pending, observed_at, frame, capture)
            return {'faces':result}

    def bind(self, subject, face, object_id, *, basis, frame="", reason="", other_faces=(), require_unbound=False):
        with self.track_lock:
            if not self.config.portrait_enabled:
                raise ValueError('面孔参考功能未开启')
            if self.references is None:
                if not (self.root / 'face_references.sqlite3').is_file():
                    raise ValueError('本地还没有面孔参考库')
                self.references = FaceReferences(self.root, self.config, self.important_person)
            result = self.references.bind(subject, face, object_id, basis=basis, frame=frame, reason=reason,
                                          other_faces=other_faces, require_unbound=require_unbound)
            self.matches.clear()
            self._weak_reviews.clear()
            return result
