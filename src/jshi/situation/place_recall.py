"""Compare current and previous views without using spoken or assigned place names."""

from hashlib import sha256
from io import BytesIO
import json
from math import dist, isfinite, sqrt
import re
from weakref import WeakKeyDictionary

from . import field_places as places, place_alignment, place_overlap, place_segments, place_view_audit as views
from .field_protocol import choices, contract, string, checked

RECALL_COOLDOWN_S = 180.0
RECALL_VIEW_DIST = 0.38
_RECENT_RECALLS = WeakKeyDictionary()
_REFERENCE_FEATURES = WeakKeyDictionary()

TASK = (
    '首图是现在的画面。判断首图的背景类型，忽略人物。能看到室内结构填室内，能看到镜头身边的栏杆、道路等填室外近景。只有窗外、远处建筑或隔门看见的另一处，填远景。'
    '后面的参考图按代号分组，同一组内可能朝向不同。找出与首图拍到同一处的参考图。'
    '先在首图中找两个分开的近处固定细节，再确认它们在同一张参考图里位置关系也吻合。忽略人、衣着和遮挡，允许光线、角度和门的开合变化。'
    '先看门窗框、墙角、吊顶、栏杆、固定柜等建筑结构。只写两图都能看清的结构和相对位置，不能用风扇、包装、海报、衣物等可移动物品或墙色作证。'
    '有这样的唯一对应就填支持和该图所属代号。首图是远景或不清楚、只有通用物件相似、多个地点都符合或没有对应，填不足或冲突，所在填未知。'
    '先写首图范围，再写支持与反证（简述对应结构及位置，不超过50字），最后填证据判断和所在。只输出JSON。'
)

LAYOUT = (
    '首图是现在的画面。判断首图的背景类型，忽略人物。能看到室内结构或室内陈设填室内，能看到镜头身边的栏杆、道路等填室外近景。'
    '只有窗外、远处建筑或隔门看见的另一处填远景。后面的参考图按代号分组。找出与首图拍到同一处的参考图。'
    '比较两图共同可见的近处布局，可以是建筑结构，也可以是有辨识度的成组陈设。'
    '在同一张参考图里核对两处不同细节的相对位置，允许转向、缩放、光照和局部变化。'
    '只看到了人、屏幕内容、单个物品、重复纹理、墙色或远景都不够。'
    '先写首图范围，再写支持与反证（具体指出共同细节及相对位置，限50字），最后填证据判断和所在。'
    '有这样的唯一对应就填支持和该图所属代号。多处都符合或存在矛盾填冲突，没有对应填不足，两者所在均填未知。只输出JSON。'
)

SERIES = (
    '第二张是同段补图，只帮助理解首图被遮挡的地方。第三张才是L1参考图。首图须与第三张独立吻合，两张现场图冲突时填未知。'
)

# Only a complete, neutral structural observation can accompany an image. Never trim an
# old narrative, a name, a proposed match or a parent relation into a new observation.
_STRUCTURE = r'(?:出入口|入口|出口|门框|门口|窗户|窗框|墙角|楼梯|扶梯|收银台|立柱|台阶|固定柜|门|窗)'
_LAYOUT = re.compile(_STRUCTURE + r'(?:左侧|右侧|上方|下方|对面|旁边|旁)(?:有|是)' + _STRUCTURE + '。?')


def initialize(db):
    db.execute('''create table if not exists field_place_views(profile integer,subject text,frame text,
        vector text not null,description text not null,primary key(profile,frame))''')
    views.initialize(db)
    place_overlap.initialize(db)


def _normalize(values, weights=None):
    """Mean-center on common visible background before normalizing brightness and contrast."""
    if not values:
        return []
    if weights:
        mean = sum(v*w for v,w in zip(values, weights)) / sum(weights)
        centered = [(v-mean)*sqrt(w) for v,w in zip(values, weights)]
    else:
        mean = sum(values) / len(values)
        centered = [v-mean for v in values]
    norm = sqrt(sum(v*v for v in centered))
    if norm < 1e-6:
        return [0.0 for _ in values]
    return [v/norm for v in centered]


def vector(data, *, side=4):
    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(data)) as picture:
            thumb = ImageOps.exif_transpose(picture).convert('RGB').resize((side, side))
            return _normalize([n / 255 for n in thumb.tobytes()])
    except (ValueError, OSError, Image.DecompressionBombError):
        return []


def _distance(left, right, boxes):
    if not boxes:
        return dist(left, _normalize(right))
    # Downweight the strongest box overlap per cell on either image. Keep a small
    # contribution even inside a box: a detection rectangle also contains background.
    side = 4 if len(left) == 48 else 8
    weights = []
    for y in range(side):
        for x in range(side):
            overlap = max(
                max(0, min(x+1, r*side)-max(x, l*side)) * max(0, min(y+1, b*side)-max(y, t*side))
                for l,t,r,b in boxes
            )
            weights.extend([1 - 0.96 * overlap] * 3)
    return dist(_normalize(left, weights), _normalize(right, weights))


def image(db, subject, frame):
    row = db.execute(
        'select p.data from field_frames f join field_pixels p on p.hash=f.hash where f.subject=? and f.frame=?',
        (subject, frame),
    ).fetchone()
    return row[0] if row else None


def remember(db, profile, subject, records):
    views.preserve_flags(db, subject)
    for source in records:
        meta = json.loads(source['meta'])
        if source['source'] not in ('慢看', '固定场景', '快看'):
            continue
        for frame in [meta['sample_frame']] if meta.get('sample_frame') else meta.get('evidence', ())[:1]:
            if db.execute(
                'select 1 from field_place_views where profile=? and frame=?', (profile, frame)
            ).fetchone():
                continue
            pixels = image(db, subject, frame)
            if pixels and (values := vector(pixels, side=8)):
                db.execute(
                    'insert into field_place_views values(?,?,?,?,?)',
                    (profile, subject, frame, json.dumps(values), meta.get('原描述') or source['text']),
                )
                if boxes := views.track_boxes(meta):
                    db.execute('insert or replace into field_place_view_masks values(?,?,?)',
                               (subject, frame, json.dumps(sorted(boxes))))


def _ranked_groups(candidates, current, boxes, home):
    def score(candidate):
        reference = candidate['features']
        return _distance(current[len(reference)], reference, boxes + candidate['boxes'])

    # References are already in stable profile/frame order. Do not count copies of one image twice.
    groups = {}
    for row in sorted(candidates, key=score):
        groups.setdefault(row['profile'], {}).setdefault(row['hash'], row)
    ranked = [list(group.values()) for group in groups.values()]
    ranked = (
        [g for g in ranked if g[0].get('grounded', True)]
        + [g for g in ranked if not g[0].get('grounded', True)]
    )
    if home:
        inside = [g for g in ranked if g[0]['parent'] == home]
        outside = [g for g in ranked if g[0]['parent'] != home]
        # Reserve a comparison outside the stated home. An introduction can be mistaken.
        ranked = inside[:2] + outside[:1] + inside[2:] + outside[1:]
    return ranked


def _diverse(group):
    # Prefer a different direction to burst copies of the closest one.
    # This only orders originals for inspection, never authorizes a match.
    selected, later = [], []
    for row in group:
        if any(len(r['features']) == len(row['features']) and
               dist(r['features'], row['features']) < RECALL_VIEW_DIST for r in selected):
            later.append(row)
        else:
            selected.append(row)
            if len(selected) == 4:
                break
    return selected + later


def _shortlist(db, subject, ranked, limit=4):
    from PIL import Image

    groups = []
    for group in ranked:
        photos = []
        for row in _diverse(group):
            data = image(db, subject, row['frame'])
            try:
                with Image.open(BytesIO(data)) as picture:
                    picture.verify()
            except (ValueError, OSError, Image.DecompressionBombError):
                continue
            photos.append((data, row))
            if len(photos) == limit:
                break
        if photos:
            groups.append(photos)
        if len(groups) == 3:
            break
    return groups


def _comparison(pixels, groups, companion=None):
    from jshi.vision.scene import encoded_view

    images = [('当前原图', encoded_view(pixels, side=448))]
    if companion:
        images.append(('同段补图', encoded_view(companion, side=448)))
    aliases, prompts = {}, {}
    for index, photos in enumerate(groups, 1):
        code = f'L{index}'
        aliases[code] = photos[0][1]['anchor']
        descriptions = []
        for count, (data, row) in enumerate(photos, 1):
            images.append((f'{code} 参考图{count}', encoded_view(data, side=448)))
            if _LAYOUT.fullmatch(row['description']) and row['description'] != row['name']:
                descriptions.append(row['description'])
        prompts[code] = {'原描述': descriptions}
    return images, aliases, {'候选地点': prompts}


def _previous(db, subject, session, at, capture, frame):
    """Read a short window of raw pixels. No historic conclusions, labels or later frames."""
    from .place_evidence import withdrawn
    if not capture or not at or not views._has(db, 'field_place_observations'):
        return []
    segment = place_segments.active(db, subject, session, at)
    if not segment:
        return []
    rows = db.execute("""select o.input_id, o.frame, f.hash, o.stream from field_place_observations o
        join field_frames f on f.frame=o.frame and f.subject=o.subject
        where o.subject=? and o.session=? and o.segment=? and o.capture=?
        and (o.frame=? and o.captured=? or o.captured>=? and o.captured<?)
        order by o.captured desc, o.input_id desc limit 12""",
        (subject, session, segment['id'], capture, frame, at, at-12, at))
    found = []
    seen = set()
    stream = None
    for ident, key, digest, channel in rows:
        if not seen:
            if key != frame:
                return []
            stream = channel
        if channel != stream or withdrawn(db, subject, key):
            break
        owner = place_segments.owner(db, subject, ident)
        if not owner or owner['held']:
            break
        if digest not in seen and key != frame:
            data = image(db, subject, key)
            if data:
                boxes = tuple(sorted(views.frame_boxes(db, subject, [key])[key]))
                found.append(((ident, key, digest, boxes, owner['revision']), data))
                if len(found) == 2:
                    break
        seen.add(digest)
    return found


def _companion(pixels, boxes, previous, supported):
    """An adjacent image can reinforce an existing candidate, never introduce one."""
    if not previous or not boxes:
        return None
    current = place_alignment.gradients(pixels, boxes)
    for token, data in previous:
        _, _, digest, masks, _ = token
        if all(any(a <= l and b <= t and c >= r and d >= s for a,b,c,d in masks)
               for l,t,r,s in boxes) or not vector(data):
            continue
        earlier = place_alignment.gradients(data, masks)
        if not place_alignment.supported(current, earlier):
            continue
        for photos in supported:
            for photo, row in photos:
                if digest != row['hash'] and place_alignment.supported(
                        earlier, place_alignment.gradients(photo, row['boxes'])):
                    return token, data
    return None


def _stationary(now, reference, boxes):
    # No corners or no OpenCV: only compare nearly identical, non-uniform
    # layouts. Completely covered frames provide no evidence at all.
    side = 4 if len(reference) == 48 else 8
    visible = []
    for cell in range(side*side):
        x, y = ((cell % side)+.5)/side, ((cell // side)+.5)/side
        if not any(l <= x <= r and t <= y <= b for l, t, r, b in boxes):
            visible.append(cell)
    if len(visible) < side*side//4:
        return False

    def light(values):
        return _normalize([sum(values[3*i:3*i+3]) for i in visible])

    left, right = light(now), light(reference)
    return any(left) and any(right) and dist(left, right) < .2


def _corroborated(check, shortlist, current, thorough):
    # Compare at most four angles per room locally. Only send corroborated
    # photos, even if another view of their room is a strong match.
    from PIL import Image

    query, boxes = check.edges, check.boxes
    supported, signature, remaining, weak = [], [], [], []
    for photos in shortlist:
        valid, options, stationary = [], [], []
        for data, row in photos:
            try:
                other = check.references.gradients(data, row['boxes'], row['hash'])
            except (ValueError, OSError, Image.DecompressionBombError):
                continue
            result = place_alignment.supported(query, other)
            features = row['features']
            if result:
                valid.append((data, row))
                if len(valid) == 2:
                    break
            else:
                # If the reference is heavily occluded, the reverse comparison
                # can be texture-poor even when the current image is not.
                if (result is None or row['boxes'] and place_alignment.supported(other, query) is None) and _stationary(
                        current[len(features)], features, boxes + row['boxes']):
                    stationary.append((data, row))
                options.append((data, row, other))
        if valid:
            supported.append(valid)
            signature.append(tuple((r['anchor'], r['hash']) for _, r in valid))
        else:
            remaining.append(options)
            if stationary:
                weak.append(stationary[:2])
    direct = bool(supported)
    if thorough and remaining:
        for options in remaining:
            for data, row, other in options:
                if check.matches(data, row['boxes'], other, row['hash']):
                    supported.append([(data, row)])
                    signature.append(((row['anchor'], row['hash']),))
                    break
    if not supported:
        for group in weak:
            supported.append(group)
            signature.append(tuple((r['anchor'],r['hash']) for _, r in group))
    return supported, tuple(signature), direct


def _layout_candidates(store, subject, check, ranked, supported):
    """Re-rank established galleries by local correspondences, not by thumbnail colour.

    Never rescue an unverified legacy view, override a competing match, or
    make an admission decision. Bound the total across the three places.
    """
    from . import place_overlap_match

    if check.edges is None or len(supported) > 1:
        return []
    existing = supported[0][0][1]['profile'] if supported else None
    groups = [[row for row in group if row['confirmed']] for group in ranked[:3]
              if existing is None or group[0]['profile']==existing]
    groups = [g for g in groups if len(g)>=2]
    if not groups:
        return []
    points = check.keypoints()
    # Spend unused slots on additional directions of a smaller shortlist.
    pool = {g[0]['profile']:[] for g in groups}
    with store._transaction() as db:
        budget = 12
        for n in range(12):
            for group in groups:
                if n < len(group) and budget:
                    row = group[n]
                    data = image(db,subject,row['frame'])
                    if data:
                        pool[row['profile']].append((data,row))
                    budget -= 1
            if not budget:
                break
    coarse = None
    output = []
    for photos in pool.values():
        scored = []
        for data,row in photos:
            other = check.references.keypoints(data,row['boxes'],row['hash'])
            score = place_overlap_match.proposal(points,other)
            if score:
                scored.append((score,data,row))
        if not scored and not supported:
            # Blurred backgrounds can lose fine details. Never replace an
            # existing structural match with a colour-based suggestion.
            if coarse is None:
                coarse = place_alignment._coarse(check.pixels, check.boxes)
            for data, row in photos:
                other = check.references.coarse(data, row['boxes'], row['hash'])
                score = place_alignment.coarse_proposal(coarse, other)
                if score:
                    scored.append((score, data, row))
        if scored:
            scored.sort(key=lambda item:-item[0])
            output.append([(data,row) for _,data,row in scored[:2]])
    return output


def _references(db, subject, session, captured, changed):
    visit = places.current_visit(db, subject, session, captured, for_recall=True) or {}
    room = None if changed else visit.get('room')
    candidates = [c for c in views.references(db, subject) if not c['reasons']
                  and not places.different(db, subject, room, c['profile'])]
    segment = place_segments.active(db, subject, session, captured) if views._has(db, 'field_place_segments') else None
    sig = (session, visit.get('home'), room, segment and segment['id'],
           places.last_boundary(db, subject, session, captured),
           tuple((c['profile'], c['anchor'], c['parent'], c['frame'], c['hash'], c['boxes'], c['confirmed']) for c in candidates))
    return candidates, visit.get('home'), sig


def _display(result, candidates):
    # A cache hit can supply the match, never the name in use on an earlier turn.
    name = next((c['name'] for c in candidates if c['anchor'] == result['recognized_unit']), '')
    return {**result, 'unit_name': name}


def recognition_schema(aliases):
    return contract('place_unit_recognition', {
        '首图范围': choices(('室内', '室外近景', '远景', '不清楚')),
        '支持与反证': string(80), '证据判断': choices(('不足', '冲突', '支持')),
        '所在': choices(('未知', *aliases)),
    })


_DENIED = re.compile(
    r'无法(?:确认|确定|判断|判定|核实|匹配|建立)|不能(?:确认|确定|判定|匹配)|不(?:对应|吻合|匹配|支持|相符)'
    r'|无(?:明显|明确|直接|足够)?(?:关联|联系|对应|依据)|并非同一|非同一|不是同一|(?:证据|依据|信息)不足'
    r'|(?:结构|位置|布局|特征)(?:明显|完全)?(?:不符|不一致|不同|矛盾)|(?:地点|场所)不唯一|无参考图'
    r'|不相符|难以(?:判断|确认|确定)|不能证明|未(?:见|发现|找到)(?:明显|明确)?(?:匹配|对应)')
_MOVABLE = re.compile('风扇|落地扇|塔扇|包装|纸箱|纸盒|盒子|展板|海报|衣服|衣物|跑车|条纹窗帘|挂历|地图')
_BUILT = re.compile('门框|门套|门洞|门口|门板|门把|门边框|推拉门|落地窗|窗框|窗台|墙角|墙边转角|吊顶|筒灯'
                    '|插座|开关|柜体|固定柜|镜柜|立柱|横梁|台阶|楼梯|扶梯|栏杆|护栏')
_LIGHTING = re.compile('吊灯|吸顶灯|灯槽|灯池')
_DISTANT = re.compile('远处|远景|窗外|远楼|高楼|楼群|楼栋|楼体|建筑群')
_NEAR = re.compile('栏杆|护栏|扶手|横杆|立柱|台阶|路沿|路缘|路面|斑马线|围墙|路牌')


def _indoor(answer):
    return answer['首图范围'] == '室内' and bool(_BUILT.search(answer['支持与反证']))


def _inconsistent(answer, *, layout=False):
    text = answer['支持与反证'].strip()
    return (answer['证据判断'] != '支持' or not text or bool(_DENIED.search(text))
            or bool(_DISTANT.search(text) and not (_NEAR.search(text) or _indoor(answer)))
            or bool(not layout and _MOVABLE.search(text) and not (_BUILT.search(text) or _LIGHTING.search(text))))


def _changed(meta):
    look = meta.get('look') or {}
    return (meta.get('trigger') in ('突然换场', '紧急切换')
            or look.get('judgment') == '突然换场' or meta.get('changed')
            or meta.get('place_relation') == 'changed' or meta.get('scene_relation') == 'changed'
            or (meta.get('scene_relation') in ('new', 'uncertain') and meta.get('place_relation') != 'same'))


def _stamp(sig, frame, pixels, boxes):
    # Opaque validation data never enters a prompt. Include masks, scene
    # boundaries and gallery membership, not just the chosen room name.
    return sha256(repr((sig, frame, sha256(pixels).digest(), boxes)).encode()).hexdigest()


def reuse(db, subject, row, meta):
    """Revalidate the evidence at settlement, including if a photo was withdrawn."""
    if meta.get('place_recall') not in ('matched', 'unknown') or not meta.get('evidence'):
        return None
    frame = meta.get('sample_frame') or row['event']
    session, at = row['session'], row['captured']
    proof = meta.get('recall_proof')
    if not isinstance(proof, dict) or not proof.get('stamp'):
        return None
    candidates, _, sig = _references(db, subject, session, at, _changed(meta))
    pixels = image(db, subject, frame)
    boxes = tuple(sorted(views.frame_boxes(db, subject, [frame])[frame] | views.track_boxes(meta)))
    if not pixels or proof['stamp'] != _stamp(sig, frame, pixels, boxes):
        return None
    if proof.get('companion'):
        previous = _previous(db, subject, session, at, meta.get('capture_id'), frame)
        if not any(repr(token) == proof['companion'] for token, _ in previous):
            return None
    owner = place_segments.owner(db, subject, row['id'])
    if owner and (owner['held'] or owner['room'] and owner['room_anchor'] != meta.get('recognized_unit')):
        return None
    if proof.get('link'):
        live = place_overlap.observation(db, subject, session, frame, at)
        values = vector(pixels, side=8)
        if not live or not values:
            return None
        current = {192: values}
        if any(len(c['features']) == 48 for c in candidates):
            current[48] = vector(pixels)
        ranked = _ranked_groups([c for c in candidates if c['frame'] != frame], current, boxes, sig[1])
        options = place_overlap.options(db, subject, live, at, _shortlist(db, subject, ranked), values)
        if not any(repr(opt[0]) == proof['link'] for opt in options):
            return None
    return _display({k: meta[k] for k in ('recognized_unit', 'unit_basis', 'place_recall',
                                          'overlap_input', 'recall_proof', 'live_recalled') if k in meta}, candidates)


def recognize(store, subject, row, meta, ask, *, thorough=True, use_cache=True, allow_overlap=True):
    source = row['source']
    if source not in ('慢看', '固定场景'):
        return None
    captured = row['captured'] if 'captured' in row.keys() else None
    session = dict(row).get('session', '')
    capture_id = str(meta.get('capture_id') or '').strip()
    look = meta.get('look') or {}
    changed = _changed(meta)
    cache = _RECENT_RECALLS.setdefault(store, {})
    key = (subject, capture_id)
    timed = use_cache and bool(capture_id) and isinstance(captured, (int, float)) and isfinite(captured)
    if changed and use_cache:
        cache.pop(key, None)  # A failed or busy comparison must not leave the previous room reusable.
    if not meta.get('evidence'):
        return {'place_recall': 'no_evidence'}
    frame = meta.get('sample_frame') or meta['evidence'][0]
    scope = (thorough, allow_overlap, meta.get('visit_segment_id'), meta.get('field_stream'), look.get('place_start'))
    with store._transaction() as db:
        candidates, home, sig = _references(db, subject, session, captured, changed)
        if not candidates:
            return {'place_recall': 'no_reference'}
        pixels = image(db, subject, frame)
        if not pixels or not (values := vector(pixels, side=8)):
            return {'place_recall': 'no_pixels'}
        boxes = tuple(sorted(views.frame_boxes(db, subject, [frame])[frame] | views.track_boxes(meta)))
        live = place_overlap.observation(db, subject, session, frame, captured) if thorough and allow_overlap else None
        current = {192: values}
        if any(len(c['features']) == 48 for c in candidates):
            current[48] = vector(pixels)
        ranked = _ranked_groups([c for c in candidates if c['frame'] != frame], current, boxes, home)
        shortlist = _shortlist(db, subject, ranked, 4 if thorough else 2)
        if not shortlist:
            return {'place_recall': 'no_reference'}

    # Reuse extracted features only, never a previous eligibility decision.
    features = (_REFERENCE_FEATURES.setdefault(store, place_alignment.ReferenceCache()) if use_cache
                else place_alignment.ReferenceCache())
    check = place_alignment.DetailCheck(pixels, boxes, place_alignment.gradients(pixels, boxes), features)
    supported, support, direct = _corroborated(check, shortlist, current, thorough)
    link = None
    if live and not supported:
        with store._transaction() as db:
            options = place_overlap.options(db, subject, live, captured, shortlist, values)
        link = place_overlap.compare(check, options)
        if link:
            token, middle, middle_row = link
            supported = [[(middle, middle_row)]]
            support = ('overlap', token)
    layout = False
    if thorough and not direct and not link:
        proposals = _layout_candidates(store, subject, check, ranked, supported)
        if proposals:
            layout = True
            supported = proposals
            support = ('layout', tuple(tuple((r['anchor'], r['hash']) for _,r in photos)
                                       for photos in proposals))
    prev = cache.get(key)
    cached = (timed and source == '慢看' and not meta.get('urgent') and not changed
            and prev and prev['sig'] == sig and prev['scope'] == scope and prev['boxes'] == boxes
            and prev['support'] == support
            and 0 <= captured - prev['captured'] < RECALL_COOLDOWN_S
            and dist(values, prev['values']) < RECALL_VIEW_DIST)
    companion = None
    if cached and prev.get('companion'):
        with store._transaction() as db:
            cached = any(token == prev['companion'] for token, _ in
                         _previous(db, subject, session, captured, capture_id, frame))
    # A single model abstention must not suppress the next clear photograph.
    # Allow one more try for distinct pixels with their own background support.
    digest = sha256(pixels).digest() if timed and supported else None
    retry = bool(cached and supported and prev['result']['place_recall'] == 'unknown'
                 and not prev['retried'] and prev['digest'] != digest)
    if retry:
        cached = False
    if supported and not cached:
        # A second scene view is useful for a lone correspondence. Avoid
        # diluting two good references or tipping a tie between places.
        if boxes and thorough and not changed and not link and not layout and len(supported) == 1 and len(supported[0]) == 1:
            with store._transaction() as db:
                previous = _previous(db, subject, session, captured, capture_id, frame)
            companion = _companion(pixels, boxes, previous, supported)
        images, aliases, material = _comparison(pixels, supported, companion and companion[1])
        schema = recognition_schema(aliases)
        task = LAYOUT if layout else TASK + SERIES if companion else TASK
        answer = checked(lambda p, **k: ask(p, images=images, **k), task, material, schema)
    else:
        aliases = {}
        answer = {'所在': '未知', '支持与反证': '未核实分开的背景结构'}
    matched = aliases.get(answer['所在'], '')
    # A distant skyline can match a small part of a balcony photo.
    # For an outdoor partial match, require local evidence in two
    # distinct originals of the selected place. Strong geometry is unaffected.
    outdoor_single = (layout and matched and answer['首图范围'] == '室外近景'
                      and not any(len(group) >= 2 and group[0][1]['anchor'] == matched for group in supported))
    rejected = bool(matched and (_inconsistent(answer, layout=layout) or answer['首图范围'] not in ('室内', '室外近景')
                                 or outdoor_single or link and not _indoor(answer))
                    or not matched and answer.get('证据判断') in ('冲突', '支持'))
    if rejected:
        matched = ''
        answer = {'支持与反证': '未确认镜头一侧的近处结构' if answer['首图范围'] not in ('室内', '室外近景')
                  else '证据与地点结论不一致，暂不采用'}
    # Only one direct pair, checked by the model and by distributed alignment.
    # Neither a cache hit nor a second-hand comparison can extend the chain.
    save = (live and matched and not layout and not link and not companion and len(supported) == len(supported[0]) == 1
            and _indoor(answer) and not _MOVABLE.search(answer['支持与反证']))
    if save:
        data, origin = supported[0][0]
        save = place_alignment.supported(check.edges, features.gradients(data, origin['boxes'], origin['hash']))
    # Recheck after CPU alignment as well as inference, even on cache hits.
    with store._transaction(write=bool(save)) as db:
        candidates, _, verified = _references(db, subject, session, captured, changed)
        live_boxes = views.frame_boxes(db, subject, [frame])[frame] | views.track_boxes(meta)
        if verified != sig or image(db, subject, frame) != pixels or set(boxes) != live_boxes:
            return {'place_recall': 'stale'}
        if live and live != place_overlap.observation(db, subject, session, frame, captured):
            return {'place_recall': 'stale'}
        if link and not any(opt[0] == link[0] and opt[1] == link[1] for opt in
                            place_overlap.options(db, subject, live, captured, shortlist, values)):
            return {'place_recall': 'stale'}
        if companion or cached and prev.get('companion'):
            token = companion[0] if companion else prev['companion']
            if not any(ref == token for ref, _ in _previous(db, subject, session, captured, capture_id, frame)):
                return {'place_recall': 'stale'}
        if save:
            place_overlap.note(db, subject, live, frame, captured, boxes, values, origin)
    proof = {}
    if 'part' in row.keys() and 'id' in row.keys():
        proof['stamp'] = _stamp(sig, frame, pixels, boxes)
        if link:
            proof['link'] = repr(link[0])
        if companion or cached and prev.get('companion'):
            proof['companion'] = repr(companion[0] if companion else prev['companion'])
    if cached:
        result = _display(prev['result'], candidates)
        return {**result, 'recall_proof': proof} if proof else result
    result = {
        'recognized_unit': matched,
        'unit_basis': answer['支持与反证'],
        'place_recall': 'matched' if matched else 'unknown',
    }
    if link:
        result['overlap_input'] = link[0][0]
    if rejected:
        cache.pop(key, None)
    elif timed:
        cache[key] = {'captured': captured, 'values': values, 'boxes': boxes, 'scope': scope,
                      'sig': sig, 'support': support, 'result': dict(result),
                      'companion': companion and companion[0], 'digest': digest, 'retried': retry}
    if proof:
        result['recall_proof'] = proof
    return _display(result, candidates)
