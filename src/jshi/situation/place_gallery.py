"""Choose complementary confirmed views without changing evidence or attribution."""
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


def adds_background(db, subject, frame, boxes, current):
    """Reject small exposure/noise changes only on the common visible background.

    Use the cheap luminance samples already computed by the segmenter. The
    comparison never establishes a room and never changes the stored original.
    """
    visible = _visible(boxes)
    if len(visible) < 48:
        return False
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
