"""Bounded, direct evidence of shared background between two place observations.

This never decides a room identity. In particular, a failed comparison can be a
pan to a different wall in the same room, and must not be read as a room change.
"""
from hashlib import sha256
from threading import local

from . import place_alignment


# Match the worker-local, bounded reference cache used for visual detail checks.
# Only descriptors are cached. Always re-read the subject, originals and masks.
_worker = local()


def _distributed(points, cv2, np):
    # place_alignment extracts points on a 640 x 360 canvas. Multiple SIFT
    # orientations of one small logo must not count as separate landmarks.
    if len(set(map(tuple, (points // 18).astype(int)))) < 8:
        return False
    xy = points / np.float32([640, 360])
    width, height = np.ptp(xy, axis=0)
    return (width >= .25 and height >= .20
            and cv2.contourArea(cv2.convexHull(xy)) >= .06
            and np.any((xy < .20) | (xy > .80)))


def _fit(first, second, cv2, np, minimum):
    if first is None or second is None:
        return None
    # Require a distinctive match in both directions, not a collection of
    # repeated glyphs or shelf edges matching a single feature in the other view.
    matcher = cv2.BFMatcher()

    def unique(a, b):
        return {m.queryIdx: m.trainIdx for m, other in matcher.knnMatch(a, b, k=2)
                if m.distance < .85 * other.distance}

    forward = unique(first[1], second[1])
    if len(forward) < minimum:
        return None
    reverse = unique(second[1], first[1])
    pairs = [(i, j) for i, j in forward.items() if reverse.get(j) == i]
    if len(pairs) < minimum:
        return None
    src = first[0][[i for i, _ in pairs]]
    dst = second[0][[j for _, j in pairs]]
    transform, inliers = cv2.estimateAffinePartial2D(src, dst, ransacReprojThreshold=7, maxIters=500)
    if transform is None or not .60 <= np.linalg.norm(transform[0, :2]) <= 1.67:
        return None
    keep = inliers.ravel() > 0
    return transform, src[keep], dst[keep], len(pairs)


def proposal(first, second):
    """A partial local match can justify showing two originals to a model.

    Unlike _alignment this never approves growth, even with many inliers.
    """
    import cv2
    import numpy as np

    result = _fit(first, second, cv2, np, 4)
    if result is None:
        return 0
    _, src, dst, count = result
    if len(src) < count * .25:
        return 0
    cells = min(len(set(map(tuple, (p // 18).astype(int)))) for p in (src,dst))
    if cells < 4:
        return 0
    area = min(cv2.contourArea(cv2.convexHull(p)) for p in (src,dst)) / (640 * 360)
    return cells * (1 + min(.15, area) * 4) if area >= .002 else 0


def _alignment(first, second, cv2, np):
    result = _fit(first, second, cv2, np, 10)
    if result is None:
        return None
    transform, src, dst, total = result
    if len(src) < max(10, total * .30):
        return None
    if not all(_distributed(points, cv2, np) for points in (src, dst)):
        return None
    return transform, src


def _texture_agrees(first, second, transform, points, cv2, np):
    # Similar outlines can align even if every textured surface is different.
    # Recheck the surrounding detail on place_alignment's smaller gradient grid.
    height, width = first.shape[:2]
    scale = width / 640
    transform[:, 2] *= scale
    warped = cv2.warpAffine(second, transform, (width, height),
                            flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    matches = set()
    for x, y in (points * scale).astype(int):
        if not (8 <= x <= width - 8 and 8 <= y <= height - 8):
            continue
        tile = first[y-8:y+8, x-8:x+8]
        nearby = warped[max(0, y-10):y+10, max(0, x-10):x+10]
        scores = cv2.matchTemplate(nearby, tile, cv2.TM_CCORR_NORMED)
        if np.max(scores) >= .65:
            matches.add((x // 16, y // 16))
            if len(matches) >= 4:
                return True
    return False


def strong_overlap(db, subject, frame_a, frame_b):
    """Return True only for two distinct, available views with broad geometric support."""
    from . import place_view_audit
    from .place_evidence import withdrawn

    if not frame_a or not frame_b or frame_a == frame_b:
        return False
    if withdrawn(db, subject, frame_a) or withdrawn(db, subject, frame_b):
        return False
    # Canonical order makes the transform estimate independent of call order.
    rows = db.execute("""select f.frame, f.hash, p.data from field_frames f
        join field_pixels p on p.hash=f.hash where f.subject=? and f.frame in (?,?)
        order by f.hash""", (subject, frame_a, frame_b)).fetchall()
    if len(rows) != 2 or rows[0][1] == rows[1][1]:
        return False
    if any(not isinstance(data, bytes) or sha256(data).hexdigest() != digest for _, digest, data in rows):
        return False
    try:
        import cv2
        import numpy as np
    except ImportError:
        return False
    if not hasattr(_worker, 'cache'):
        _worker.cache = place_alignment.ReferenceCache()
    try:
        masks = place_view_audit.frame_boxes(db, subject, (frame_a, frame_b))
        views = [(data, tuple(sorted(masks[frame])), digest) for frame, digest, data in rows]
        a, b = (_worker.cache.keypoints(*v) for v in views)
        fit = _alignment(a, b, cv2, np)
        if fit is None:
            return False
        first, second = (_worker.cache.gradients(*v) for v in views)
        return _texture_agrees(first, second, *fit, cv2, np)
    except (cv2.error, ValueError, OSError, TypeError):
        return False
