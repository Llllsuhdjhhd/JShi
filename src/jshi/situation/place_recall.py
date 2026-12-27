"""Compare current and previous views without using spoken or assigned place names."""

from io import BytesIO
import json
from math import dist, isfinite, sqrt
import re
from weakref import WeakKeyDictionary

from . import field_places as places, place_segments, place_view_audit as views
from .field_protocol import choices, contract, string, checked

RECALL_COOLDOWN_S = 180.0
RECALL_VIEW_DIST = 0.38
_RECENT_RECALLS = WeakKeyDictionary()

TASK = (
    '辨认当前镜头所在的地点单位。逐一对照当前原图与各代号的参考图，核对出入口、固定结构和相对位置，并找出反证。'
    '原描述仅为参考图的局部结构线索，以图为准。忽略人物身份和穿戴，不用可移动物件单独认定地点。'
    '区分所在和透过门看见的地点。相似、候选顺序或同款设施不足以确认；只有独特参照及关系吻合才选代号。'
    '仅确认上级、背景被遮挡或证据不足时选未知。支持与反证用一句话简要说明关键吻合点或差异（最多80字），'
    '不要逐条罗列L1/L2/L3参考图细节。只输出JSON。'
)

# Only a complete, neutral structural observation can accompany an image. Never trim an
# old narrative, a name, a proposed match or a parent relation into a new observation.
_STRUCTURE = r'(?:出入口|入口|出口|门框|门口|窗户|窗框|墙角|楼梯|扶梯|收银台|立柱|台阶|固定柜|门|窗)'
_LAYOUT = re.compile(_STRUCTURE + r'(?:左侧|右侧|上方|下方|对面|旁边|旁)(?:有|是)' + _STRUCTURE + '。?')


def initialize(db):
    db.execute('''create table if not exists field_place_views(profile integer,subject text,frame text,
        vector text not null,description text not null,primary key(profile,frame))''')
    views.initialize(db)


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
    if home:
        inside = [g for g in ranked if g[0]['parent'] == home]
        outside = [g for g in ranked if g[0]['parent'] != home]
        # Reserve a comparison outside the stated home. An introduction can be mistaken.
        ranked = inside[:2] + outside[:1] + inside[2:] + outside[1:]
    return ranked


def _comparison(db, subject, pixels, ranked):
    from jshi.vision.scene import encoded_view
    from PIL import Image

    images = [('当前原图', encoded_view(pixels, side=448))]
    aliases, prompts = {}, {}
    for group in ranked:
        code = f'L{len(aliases)+1}'
        descriptions = []
        count = 0
        for row in group:
            try:
                data = encoded_view(image(db, subject, row['frame']), side=448)
            except (ValueError, OSError, Image.DecompressionBombError):
                continue
            count += 1
            images.append((f'{code} 参考图{count}', data))
            if _LAYOUT.fullmatch(row['description']) and row['description'] != row['name']:
                descriptions.append(row['description'])
            if count == 2:
                break
        if count:
            aliases[code] = group[0]['anchor']
            prompts[code] = {'原描述': descriptions}
        if len(aliases) == 3:
            break
    return images, aliases, {'候选地点': prompts}


def _references(db, subject, session, captured, changed):
    visit = places.current_visit(db, subject, session, captured) or {}
    room = None if changed else visit.get('room')
    candidates = [c for c in views.references(db, subject) if not c['reasons']
                  and not places.different(db, subject, room, c['profile'])]
    segment = place_segments.active(db, subject, session, captured) if views._has(db, 'field_place_segments') else None
    sig = (session, visit.get('home'), room, segment and segment['id'],
           places.last_boundary(db, subject, session, captured),
           tuple((c['profile'], c['anchor'], c['parent'], c['frame'], c['hash'], c['boxes']) for c in candidates))
    return candidates, visit.get('home'), sig


def _display(result, candidates):
    # A cache hit can supply the match, never the name in use on an earlier turn.
    name = next((c['name'] for c in candidates if c['anchor'] == result['recognized_unit']), '')
    return {**result, 'unit_name': name}


def recognize(store, subject, row, meta, ask):
    source = row['source']
    if source not in ('慢看', '固定场景'):
        return None
    captured = row['captured'] if 'captured' in row.keys() else None
    session = dict(row).get('session', '')
    capture_id = str(meta.get('capture_id') or '').strip()
    look = meta.get('look') or {}
    changed = (meta.get('trigger') in ('突然换场', '紧急切换')
               or look.get('judgment') == '突然换场' or meta.get('changed')
               or meta.get('place_relation') == 'changed' or meta.get('scene_relation') == 'changed'
               or (meta.get('scene_relation') in ('new', 'uncertain') and meta.get('place_relation') != 'same'))
    cache = _RECENT_RECALLS.setdefault(store, {})
    key = (subject, capture_id)
    timed = bool(capture_id) and isinstance(captured, (int, float)) and isfinite(captured)
    if changed:
        cache.pop(key, None)  # A failed or busy comparison must not leave the previous room reusable.
    if not meta.get('evidence'):
        return {'place_recall': 'no_evidence'}
    frame = meta.get('sample_frame') or meta['evidence'][0]
    scope = (meta.get('visit_segment_id'), meta.get('field_stream'), look.get('place_start'))
    with store._transaction() as db:
        candidates, home, sig = _references(db, subject, session, captured, changed)
        if not candidates:
            return {'place_recall': 'no_reference'}
        pixels = image(db, subject, frame)
        if not pixels or not (values := vector(pixels, side=8)):
            return {'place_recall': 'no_pixels'}
        boxes = tuple(sorted(views.frame_boxes(db, subject, [frame])[frame] | views.track_boxes(meta)))
        prev = cache.get(key)
        if (timed and source == '慢看' and not meta.get('urgent') and not changed
                and prev and prev['sig'] == sig and prev['scope'] == scope and prev['boxes'] == boxes
                and 0 <= captured - prev['captured'] < RECALL_COOLDOWN_S
                and dist(values, prev['values']) < RECALL_VIEW_DIST):
            return _display(prev['result'], candidates)
        current = {192: values}
        if any(len(c['features']) == 48 for c in candidates):
            current[48] = vector(pixels)
        ranked = _ranked_groups(candidates, current, boxes, home)
        images, aliases, material = _comparison(db, subject, pixels, ranked)
        if not aliases:
            return {'place_recall': 'no_reference'}

    schema = contract('place_unit_recognition', {'所在': choices(('未知', *aliases)), '支持与反证': string(80)})
    answer = checked(lambda p, **k: ask(p, images=images, **k), TASK, material, schema)
    # A reference may have been withdrawn/reassigned while the model was working.
    with store._transaction() as db:
        candidates, _, verified = _references(db, subject, session, captured, changed)
        if verified != sig or image(db, subject, frame) != pixels:
            return {'place_recall': 'stale'}
    matched = aliases.get(answer['所在'], '')
    result = {
        'recognized_unit': matched,
        'unit_basis': answer['支持与反证'],
        'place_recall': 'matched' if matched else 'unknown',
    }
    if timed:
        cache[key] = {'captured': captured, 'values': values, 'boxes': boxes, 'scope': scope,
                      'sig': sig, 'result': dict(result)}
    return _display(result, candidates)
