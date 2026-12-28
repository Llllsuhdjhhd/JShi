"""Check whether separated parts of two views move together. Never decides which room it is."""
from io import BytesIO
from itertools import combinations
from math import dist


# A small, fixed comparison grid bounds the work per reference. Require detail on
# both axes: the length of a blank wall or one straight door edge is not support.
_WIDTH, _HEIGHT = 256, 144
_TILE, _STEP = 32, 16


def gradients(data, boxes):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    from PIL import Image, ImageOps
    with Image.open(BytesIO(data)) as source:
        picture = ImageOps.exif_transpose(source).convert('L').resize((_WIDTH, _HEIGHT), Image.Resampling.BOX)
    gray = cv2.GaussianBlur(np.asarray(picture), (3, 3), 0)
    edges = np.stack([cv2.Sobel(gray, cv2.CV_32F, x, 1-x) for x in (0, 1)], axis=2)
    # Mask AFTER differentiation so that a detection box never creates a landmark.
    for left, top, right, bottom in boxes:
        edges[max(0, int(top*_HEIGHT)-2):int(bottom*_HEIGHT)+3,
              max(0, int(left*_WIDTH)-2):int(right*_WIDTH)+3] = 0
    return np.clip(edges, -110, 110)


def sharpness(data, boxes=()):
    """Fast background gradient energy for picking clearer frames within one batch."""
    edges = gradients(data, boxes)
    if edges is None:
        return 0.0
    import numpy as np
    return float(np.mean(edges ** 2))


def supported(current, reference):
    """True for a common displacement across separate patches, None for insufficient texture."""
    if current is None or reference is None:
        return None
    import cv2
    import numpy as np

    # Compare modest shifts (allow more horizontal panning than tilt). A
    # small common crop after a large pan need not show the camera's side.
    horizontal, vertical = _WIDTH//4, _HEIGHT//5
    matches = []
    textured = 0
    # Every successful comparison needs a strong match at a margin. Exhaust
    # these patches first, avoiding the rest of the search on unrelated rooms.
    xs = range(0, _WIDTH-_TILE+1, _STEP)
    margin = [x for x in xs if x <= _TILE or x >= _WIDTH-2*_TILE]
    for x in margin + [x for x in xs if x not in margin]:
        if x not in margin and textured >= 3 and not any(s >= .78 for *_, s in matches):
            return False
        for y in range(0, _HEIGHT-_TILE+1, _STEP):
            # Prefer the periphery even when no exact-frame person mask arrived.
            if _WIDTH//4 <= x <= _WIDTH*3//4-_TILE and 0 < y < _HEIGHT-_TILE:
                continue
            patch = current[y:y+_TILE, x:x+_TILE]
            if np.mean(patch**2, axis=(0, 1)).min() < 8**2:
                continue
            textured += 1
            left, top = max(x-horizontal, 0), max(y-vertical, 0)
            region = reference[top:y+_TILE+vertical, left:x+_TILE+horizontal]
            scores = cv2.matchTemplate(region, patch, cv2.TM_CCORR_NORMED)
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            if score >= .63:
                matches.append((x, y, left+u-x, top+v-y, score))
    if textured < 3:
        return None

    for _, _, dx, dy, _ in matches:
        nearby = [(a, b, s) for a, b, u, v, s in matches if abs(u-dx) <= 5 and abs(v-dy) <= 5]
        if len(nearby) < 3:
            continue
        # A single face, panel, or repeated small item is insufficient. Require
        # a strong match at the margin and a second, non-adjacent region.
        if not any(s >= .78 and a in margin for a, _, s in nearby):
            continue
        if any(dist((a, b), (c, d)) >= 2*_TILE
               for i, (a, b, _) in enumerate(nearby) for c, d, _ in nearby[i+1:]):
            return True
    return False


def _structure(edges):
    """Pool horizontal and vertical edges separately, ignoring reversal of contrast."""
    import cv2
    import numpy as np

    x, y = np.abs(edges).transpose(2, 0, 1)
    axes = np.stack([np.maximum(0, a - .7*b - 12) for a, b in ((x, y), (y, x))], axis=2)
    return cv2.GaussianBlur(axes, (9, 9), 1.6)


def _frame_match(query, other):
    """For low-texture interiors require both axes, a peripheral span and a consistent shift."""
    import cv2
    import numpy as np

    width, height = 64, 48
    for y in (0, _HEIGHT-height):
        for side in (0, _WIDTH-width):
            proposals = []
            for inset in range(0, width, _STEP):
                x = side-inset if side else inset
                patch = query[y:y+height, x:x+width]
                # A single edge or a dense repeated pattern is not a distinctive frame.
                if (np.mean(patch**2, axis=(0, 1)).min() < 4**2
                        or np.mean(patch, axis=(0, 1)).max() > 16):
                    continue
                left, top = max(0, x-48), max(0, y-24)
                region = other[top:y+height+24, left:x+width+48]
                sx, sy = (cv2.matchTemplate(region[:, :, k], patch[:, :, k], cv2.TM_CCORR_NORMED)
                          for k in (0, 1))
                _, score, _, (u, v) = cv2.minMaxLoc((sx+sy)*.5)
                if score < .70 or min(sx[v, u], sy[v, u]) < .68:
                    continue
                dx, dy = left+u-x, top+v-y
                if any(max(score, s) >= .78 and abs(a-dx) <= 6 and abs(b-dy) <= 4
                       for a, b, s in proposals):
                    return True
                if inset <= _STEP:
                    proposals.append((dx, dy, score))
    return False


def _keypoints(data, boxes):
    """Use scale-invariant points to estimate a transform, never as a final match."""
    import cv2
    import numpy as np

    try:
        gray = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    except cv2.error:
        return None
    if gray is None:
        return None
    gray = cv2.resize(gray, (640, 360), interpolation=cv2.INTER_AREA)
    mask = np.full(gray.shape, 255, dtype=np.uint8)
    for left, top, right, bottom in boxes:
        mask[max(0, int(top*360)-8):int(bottom*360)+9, max(0, int(left*640)-8):int(right*640)+9] = 0
    points, vectors = cv2.SIFT_create(nfeatures=600, contrastThreshold=.018,
                                     edgeThreshold=12).detectAndCompute(gray, mask)
    if vectors is None or len(points) < 6:
        return None
    positions = np.float32([p.pt for p in points])
    return positions, np.sqrt(vectors / (vectors.sum(axis=1, keepdims=True)+1e-9))


def _tilted(query, other, first, second):
    """Verify the proposed scale and roll over widely separated patches, including a margin."""
    if not first or not second:
        return False
    import cv2
    import numpy as np

    pairs = cv2.BFMatcher().knnMatch(first[1], second[1], k=2)
    good = [a for a, b in pairs if a.distance < .8*b.distance]
    if len(good) < 7:
        return False
    src = first[0][[m.queryIdx for m in good]]
    dest = second[0][[m.trainIdx for m in good]]
    matrix, inliers = cv2.estimateAffinePartial2D(src, dest, ransacReprojThreshold=5, maxIters=400)
    if matrix is None or not .60 <= np.linalg.norm(matrix[0, :2]) <= 1.6:
        return False
    for coords in (src, dest):
        points = coords[inliers.ravel() > 0]
        if (len(points) < 6 or np.linalg.norm(np.ptp(points, axis=0)) < 100
                or len(set(map(tuple, (points//18).astype(int)))) < 5):
            return False
    matrix[:, 2] *= _WIDTH/640
    warped = cv2.warpAffine(other, matrix, (_WIDTH, _HEIGHT), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    patches = []
    for y in range(0, _HEIGHT-_TILE+1, _STEP):
        for x in range(0, _WIDTH-_TILE+1, _STEP):
            tile = query[y:y+_TILE, x:x+_TILE]
            if np.mean(tile**2, axis=(0, 1)).min() < 4**2:
                continue
            region = warped[max(0, y-4):y+_TILE+4, max(0, x-4):x+_TILE+4]
            scores = [cv2.matchTemplate(region[:, :, k], tile[:, :, k], cv2.TM_CCORR_NORMED)
                      for k in (0, 1)]
            if cv2.minMaxLoc((scores[0]+scores[1])*.5)[1] >= .78:
                patches.append((x, y))
    return len(patches) >= 4 and any(
        (x <= _TILE or x >= _WIDTH-2*_TILE) and dist((x, y), position) >= 3*_TILE
        for x, y in patches for position in patches)


def _coarse(data, boxes):
    """Low frequencies survive motion blur. Masked regions must not become edges."""
    import cv2
    import numpy as np

    try:
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    except cv2.error:
        return None
    if image is None:
        return None
    thumb = cv2.resize(image, (128, 72), interpolation=cv2.INTER_AREA)
    small = cv2.resize(thumb, (64, 36), interpolation=cv2.INTER_AREA)
    clean = np.ones((36, 64), np.uint8)
    for l, t, r, b in boxes:
        clean[max(0, int(t*36)-1):int(b*36)+2, max(0, int(l*64)-1):int(r*64)+2] = 0
    return cv2.GaussianBlur(small.astype(np.float32), (3, 3), .8), clean


def coarse_proposal(query, reference):
    """Only nominate a view. Three separated patches must translate together."""
    import cv2
    import numpy as np

    if not query or not reference:
        return 0
    a, visible = query
    b, other = reference
    matches = []
    for y in (0, 10, 20):
        for x in (0, 16, 32, 48):
            if not visible[y:y+16, x:x+16].all():
                continue
            tile = a[y:y+16, x:x+16]
            if tile.std(axis=(0, 1)).min() < 15:
                continue
            _, score, _, (u, v) = cv2.minMaxLoc(cv2.matchTemplate(b, tile, cv2.TM_CCOEFF_NORMED))
            if score < .72 or not other[v:v+16, u:u+16].all():
                continue
            if np.linalg.norm((tile - b[v:v+16, u:u+16]).mean(axis=(0, 1))) <= 60:
                matches.append((x, y, u-x, v-y, score))
    best = 0
    for triple in combinations(matches, 3):
        # Require pairwise agreement: a middle patch must not join two
        # incompatible displacements, e.g. the top and bottom of a box.
        if any(abs(a[k]-b[k]) > 5 for a,b in combinations(triple, 2) for k in (2,3)):
            continue
        if any(dist(a[:2], b[:2]) >= 22 for a,b in combinations(triple, 2)):
            best = max(best, sum(m[4] for m in triple))
    return best


class ReferenceCache:
    """Only reusable pixel features, indexed by content and the exact foreground mask."""
    def __init__(self):
        self.edges = {}
        self.points = {}
        self.coarse_views = {}

    @staticmethod
    def _read(cache, extract, data, boxes, digest):
        key = digest, tuple(boxes)
        try:
            return cache[key]
        except KeyError:
            value = extract(data, boxes)
            if len(cache) >= 12:
                cache.pop(next(iter(cache)), None)
            cache[key] = value
            return value

    def coarse(self, data, boxes, digest):
        return self._read(self.coarse_views, _coarse, data, boxes, digest)

    def gradients(self, data, boxes, digest):
        return self._read(self.edges, gradients, data, boxes, digest)

    def keypoints(self, data, boxes, digest):
        return self._read(self.points, _keypoints, data, boxes, digest)


class DetailCheck:
    """Lazily prepare one query for the second pass. No persistent copy of withdrawn images."""
    def __init__(self, pixels, boxes, edges, references=None):
        self.pixels, self.boxes, self.edges = pixels, boxes, edges
        self.layout = self.points = None
        self.extracted = False
        self.references = references if references is not None else ReferenceCache()

    def matches(self, data, boxes, edges, digest):
        if self.edges is None or edges is None:
            return False
        if self.layout is None:
            self.layout = _structure(self.edges)
        layout = _structure(edges)
        if _frame_match(self.layout, layout):
            return True
        return self.tilted(data, boxes, edges, digest, layout)

    def keypoints(self):
        if not self.extracted:
            self.points = _keypoints(self.pixels, self.boxes)
            self.extracted = True
        return self.points

    def tilted(self, data, boxes, edges, digest, layout=None):
        if self.edges is None or edges is None or not self.keypoints():
            return False
        points = self.references.keypoints(data, boxes, digest)
        if self.layout is None:
            self.layout = _structure(self.edges)
        if layout is None:
            layout = _structure(edges)
        return _tilted(self.layout, layout, self.points, points)
