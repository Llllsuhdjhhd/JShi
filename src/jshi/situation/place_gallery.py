"""Choose complementary confirmed views without changing evidence or attribution."""
import json
from math import dist, sqrt
from statistics import median

from . import place_segments


# Retrieval can inspect four directions. Keep alternate lighting and occlusion
# for each without re-reading an entire lifetime of camera frames.
VIEW_LIMIT = 12
_ALL = frozenset(range(192))


def _visible(boxes, width=16, height=12):
    if not boxes and (width, height) == (16, 12):
        return _ALL
    return {y*width+x for y in range(height) for x in range(width)
            if not any(left <= (x+.5)/width <= right and top <= (y+.5)/height <= bottom
                       for left, top, right, bottom in boxes)}


def inspectable(db, subject, frame):
    """Reject unreadable or featureless originals before accepting a new referent."""
    from . import place_alignment, place_recall, place_view_audit
    from PIL import Image
    data = place_recall.image(db, subject, frame)
    if not data:
        return False
    boxes = place_view_audit.frame_boxes(db, subject, [frame])[frame]
    try:
        edges = place_alignment.gradients(data, boxes)
    except (ValueError, OSError, Image.DecompressionBombError):
        return False
    # OpenCV is optional. Other gallery checks still apply without it.
    return edges is None or bool(place_alignment.supported(edges, edges))


def _corroborated_margin(db, subject, frame, boxes):
    """A narrow visible margin needs distributed matches on a second original.

    The neighbouring image tests the quality of the *visible* background. It
    receives neither the attribution nor a place in the gallery.
    """
    from . import place_alignment, place_evidence, place_recall, place_view_audit
    from .place_read import independent_view
    from PIL import Image
    first = place_recall.image(db, subject, frame)
    if not first:
        return False
    try:
        edges = place_alignment.gradients(first, boxes)
    except (ValueError, OSError, Image.DecompressionBombError):
        return False
    if edges is None or not place_alignment.supported(edges, edges):
        return False
    pairs = db.execute("""select b.input_id, b.frame, b.source, i.meta
        from field_place_observations a join field_place_observations b
          on b.subject=a.subject and b.session=a.session and b.segment=a.segment
        join field_inputs i on i.subject=b.subject and i.id=b.input_id
        join field_frames f on f.subject=a.subject and f.frame=a.frame
        join field_frames g on g.subject=b.subject and g.frame=b.frame
        where a.subject=? and a.frame=? and b.captured between a.captured-6 and a.captured+6
          and g.hash<>f.hash and a.capture=b.capture and a.stream=b.stream
          and json_extract(i.meta,'$.independent_view')=1
        order by abs(b.captured-a.captured), b.input_id limit 4""", (subject, frame))
    for ident, key, source, raw in pairs:
        meta = json.loads(raw)
        other = place_segments.owner(db, subject, ident)
        if (not independent_view(source, key, meta) or not other or other['held']
                or other['room'] or place_evidence.withdrawn(db, subject, key)):
            continue
        pixels = place_recall.image(db, subject, key)
        if not pixels:
            continue
        mask = place_view_audit.frame_boxes(db, subject, [key])[key] | place_view_audit.track_boxes(meta)
        try:
            ref = place_alignment.gradients(pixels, mask)
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
        if place_alignment.supported(edges, ref) and place_alignment.supported(ref, edges):
            return True
    return False


def adds_background(db, subject, frame, boxes, current):
    """Reject small exposure/noise changes only on the common visible background.

    Use the cheap luminance samples already computed by the segmenter. The
    comparison never establishes a room and never changes the stored original.
    """
    visible = _visible(boxes)
    if len(visible) < 48:
        return bool(not current and len(visible) >= 32 and _corroborated_margin(db, subject, frame, boxes))
    if not current:
        return True
    now = place_segments._samples(db, subject, frame)
    if not now:
        return False
    for row in current:
        shared = visible & _visible(row['boxes'])
        # A newly exposed part of the background deserves its own comparison.
        if len(shared) < 48 or len(visible) - len(shared) >= 8:
            continue
        before = place_segments._samples(db, subject, row['frame'])
        if not before:
            continue
        changes = [now[i] - before[i] for i in shared]
        exposure = median(changes)
        errors = [abs(v - exposure) for v in changes]
        # Preserve local changes such as a partly opened door, even when the
        # rest of the picture and the coarse colour descriptor barely move.
        if max(errors) < 24 and sum(errors) <= 4*len(shared) and sum(v >= 12 for v in errors) < 3:
            return False
    return True


def _descriptor(row):
    """Put both generations of stored colour grids on the same 8x8 scale."""
    values = row['features']
    side = 4 if len(values) == 48 else 8
    visible = _visible(row['boxes'], side, side)
    scaled = [(y*side//8)*side + x*side//8 for y in range(8) for x in range(8)]
    grid = [values[i*3+c] if i in visible else 0 for i in scaled for c in range(3)]
    norm = sqrt(sum(x*x for x in grid))
    if not norm:
        return 0.0, tuple(grid)
    return len(visible)/(side*side), tuple(x / norm for x in grid)


def overflow(rows):
    """Farthest-first coverage over eligible views, with stable ties.

    Seed with a minimally occluded view. Each next representative should
    cover a different part of the scene. Never decode images on this path.
    """
    if len(rows) <= VIEW_LIMIT:
        return set()
    remaining = {row['frame']: _descriptor(row) for row in rows}
    separation = dict.fromkeys(remaining, float('inf'))
    seed = max(remaining, key=lambda k: remaining[k][0])
    for _ in range(VIEW_LIMIT):
        _, chosen = remaining.pop(seed)
        for key, (_, grid) in remaining.items():
            separation[key] = min(separation[key], dist(chosen, grid))
        seed = max(remaining, key=lambda k: separation[k] * remaining[k][0])
    return set(remaining)


def shelve(db, subject, profile, frames):
    """Remove only from online selection. Preserve evidence for audit and conflict checks."""
    if frames:
        db.executemany('insert or ignore into field_place_spare_views values(?,?,?)',
                       ((subject, profile, frame) for frame in frames))
