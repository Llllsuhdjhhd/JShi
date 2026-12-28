"""Additional angles help suggest a person, never confirm one or enroll more angles."""
from contextlib import closing
from dataclasses import dataclass
import json
import sqlite3

from jshi.recognition.photos import PersonPhotos


@dataclass(frozen=True, repr=False)
class FaceView:
    face: str
    owner: str
    anchor: str
    feature: list
    capture: str
    image: bytes = b''  # Empty for a comparison hint.
    novel: bool = True


class FrameViews(list):
    """Ephemeral detector output. Nothing here is serialized into visual evidence."""
    single = False
    partial = False


@dataclass(frozen=True, repr=False)
class ContextPhoto:
    frame: str
    captured: float
    image: bytes
    box: tuple
    before: str
    anchor: str


@dataclass(repr=False)
class Window:
    face: str
    owner: str
    anchor: str
    frame: str
    started: float
    last: float
    box: tuple
    digest: bytes
    pending: ContextPhoto | None = None


def important(camera, subject, owner):
    check = getattr(camera, 'important_person', None)
    return bool(check and check(subject, owner))


def observe(window, item, box, finding, view, *, partial, marked, max_gap):
    """Buffer one body crop between independent matches on one uninterrupted track.

    A hint or an ambiguous face never opens, extends or completes the window.
    The in-between image is for the person's history only, never a face vector.
    """
    from .faces import _face_overlap
    from hashlib import sha256
    now = item.captured
    box = tuple(box)
    if (len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)
            or (box[2]-box[0])*(box[3]-box[1]) < .06):
        return None, None
    if window and (not 0 < now-window.last <= max_gap or now-window.started > 2*max_gap
                   or _face_overlap(window.box, box) < .35):
        window = None
    if view and view.image and marked and not partial and not finding.get('ambiguous'):
        digest = sha256(item.image).digest()
        next_window = Window(view.face, view.owner, view.anchor, item.frame, now, now, box, digest)
        if (window and window.pending and window.owner == view.owner and window.face == view.face
                and window.frame != item.frame and window.digest != digest
                and window.pending.frame != item.frame and window.pending.image != item.image):
            return next_window, window.pending
        return next_window, None
    if not window or (view and view.owner != window.owner):
        return None, None
    if (finding.get('face') not in (None, '', window.face)
            or finding.get('object_id') not in (None, '', window.owner)
            or finding.get('candidate_object_id') or finding.get('track_disagreement')
            or finding.get('ambiguous') and (finding.get('object_id') != window.owner
                                             or finding.get('gap') is not None)):
        return None, None
    window.last, window.box = now, box
    # Same-person direct matches below the strong threshold can bridge a gap,
    # but are not interesting as weak views unless the detector was partial.
    if (not window.pending and item.frame != window.frame and sha256(item.image).digest() != window.digest
            and (partial or not finding.get('object_id') or finding.get('ambiguous'))):
        window.pending = ContextPhoto(item.frame, now, item.image, box, window.frame, window.anchor)
    return window, None


def _recent(db, subject, owner, face):
    if not db.execute("select 1 from sqlite_master where name='portrait_comparisons'").fetchone():
        return []
    return db.execute("""select p.id,p.captured,v.capture,v.anchor,v.feature
        from portrait_comparisons v join person_photo_history p on p.id=v.id
        where p.subject_id=? and p.object_id=? and v.face=? and p.basis='local_face_match'
        order by p.captured desc""", (subject,owner,face)).fetchall()


def supports(root, subject, view, anchors, threshold, observed):
    """A weak, unambiguous lead must independently match another visit by that person."""
    from .faces import cosine
    path = PersonPhotos(root).path
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=0)) as db:
            for _, at, capture, anchor, feature in _recent(db, subject, view.owner, view.face):
                if at >= observed or capture == view.capture or anchor not in anchors:
                    continue
                prior = json.loads(feature)
                if len(prior) == len(view.feature) and cosine(view.feature, prior) >= threshold:
                    return True
    except (sqlite3.Error, ValueError):
        pass  # Busy or unreadable supplementary data must never suppress the original measurement.
    return False


def remember(camera, subject, frame, at, view, *, context=None, save_view=True):
    """Recheck the binding after publication. Never wait for another writer on the camera worker."""
    config = camera.config
    if not (view.image and config.face_enabled and config.portrait_enabled and camera.references):
        return
    marked = important(camera, subject, view.owner)
    try:
        path = camera.references.path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(path, uri=True, timeout=0)) as db:
            db.execute("attach ? as profiles", ((camera.root/'subject.sqlite3').resolve().as_uri()+'?mode=ro',))
            db.execute("begin")
            if not db.execute("""select 1 from samples s join faces f on s.subject=f.subject and s.face=f.face
                    join profiles.object_profiles p on p.object_id=f.object_id and p.status='confirmed'
                    where s.subject=? and s.face=? and f.object_id=? and s.hash=?""",
                    (subject, view.face, view.owner, view.anchor)).fetchone():
                return
            photos = PersonPhotos(camera.root)
            evidence = (f'视觉面孔关联 {view.face}',)
            if save_view and view.novel:
                photos.put(subject, view.owner, view.image, captured=at, frame=frame, status='candidate',
                           basis='local_face_match', evidence=evidence,
                           index_view=lambda c, key: index(c, subject, view.owner, key, at, view, config, marked))
            if (context and marked and db.execute(
                    'select 1 from samples where subject=? and face=? and hash=?',
                    (subject, view.face, context.anchor)).fetchone()):
                photos.put(subject, view.owner, context.image, captured=context.captured, frame=context.frame,
                           status='candidate', box=context.box, basis='track_context',
                           evidence=(*evidence, '单人连续轨迹，前后分别确认，中间画面身份待核'),
                           index_view=lambda c, key: _context_index(c, subject, view, key, context, frame))
    except sqlite3.OperationalError as exc:
        if getattr(exc, 'sqlite_errorcode', None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise


def index(db, subject, owner, photo_id, at, view, config, marked=False):
    """Called within the photo transaction. Protect original enrollment and confirmed portraits."""
    from .faces import cosine
    rows = _recent(db, subject, owner, view.face)
    # Keep some capacity for another day. Repeated near-identical views do not renew the interval.
    limit = config.portrait_limit * (2 if marked else 1)
    if (rows and at - rows[0][1] < (5 if marked else 10)
            or sum(r[2] == view.capture for r in rows) >= min(limit, 6 if marked else 3)
            or any(cosine(view.feature, json.loads(r[4])) >= min(.85, config.portrait_similarity_limit)
                   for r in rows)):
        return False
    db.execute("""create table if not exists portrait_comparisons(
        id text primary key,face text,capture text,anchor text,feature text)""")
    db.execute("""create trigger if not exists drop_portrait_comparison after delete on person_photo_history
        begin delete from portrait_comparisons where id=old.id; end""")
    db.execute("insert into portrait_comparisons values(?,?,?,?,?)",
               (photo_id, view.face, view.capture, view.anchor, json.dumps(view.feature)))
    # Rotate only the hints. The existing byte budget still governs the photos themselves.
    db.executemany('delete from portrait_comparisons where id=?',
                   [(r[0],) for r in rows[limit-1:]])
    return True


def _context_index(db, subject, view, key, sample, after):
    """Maintain a small separate history with exact endpoints and no embeddings."""
    db.execute("""create table if not exists portrait_context(
        id text primary key, capture text, before_frame text, after_frame text)""")
    db.execute("""create trigger if not exists drop_portrait_context after delete on person_photo_history
        begin delete from portrait_context where id=old.id; end""")
    rows = db.execute("""select p.id,p.captured,w.capture from portrait_context w
        join person_photo_history p on p.id=w.id where p.subject_id=? and p.object_id=?
        and p.basis='track_context' and p.status='candidate' order by p.captured desc""",
        (subject,view.owner)).fetchall()
    if (rows and sample.captured - rows[0][1] < 5) or sum(r[2] == view.capture for r in rows) >= 3:
        return False
    db.execute('insert into portrait_context values(?,?,?,?)', (key, view.capture, sample.before, after))
    for old, _, _ in rows[11:]:
        db.execute('delete from portrait_traits where id=?', (old,))
        db.execute('delete from person_photo_history where id=?', (old,))
    return True
