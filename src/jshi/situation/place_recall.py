"""Retrieve a few visually similar place records and compare their original views."""

from io import BytesIO
import json
from math import dist, isfinite, sqrt
import re
from weakref import WeakKeyDictionary
from .field_protocol import choices, contract, string, checked

RECALL_COOLDOWN_S = 180.0
RECALL_VIEW_DIST = 0.38
RECALL_DESC_OVERLAP = 0.35
_RECENT_RECALLS = WeakKeyDictionary()

TASK = (
    '辨认当前镜头所在的地点单位。逐一对照典型原图、当时原描述、固定陈设、入口和上级位置关系。'
    '区分所在和透过门看见的地点。相似、同名、向量靠近只能提出候选。只有独特参照及关系吻合才选代号；'
    '仅确认上级或证据不足时选未知。支持与反证用一句话简要说明关键吻合点或差异（最多80字），不要逐条罗列L1/L2/L3参考图细节。只输出JSON。'
)


def initialize(db):
    db.execute('''create table if not exists field_place_views(profile integer,subject text,frame text,
        vector text not null,description text not null,primary key(profile,frame))''')


def _normalize(values):
    """Mean-center and L2-normalize a feature vector so day/night brightness shifts don't distort distance."""
    if not values:
        return []
    mean = sum(values) / len(values)
    centered = [v - mean for v in values]
    norm = sqrt(sum(v * v for v in centered))
    if norm < 1e-6:
        return [0.0 for _ in values]
    return [v / norm for v in centered]


def _text_tokens(text):
    clean = re.sub(r'[\s，,。；;！？!?：:（）()\[\]“”"\'、\-]+', '', str(text or ''))
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def vector(data):
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as picture:
            thumb = ImageOps.exif_transpose(picture).convert('RGB').resize((4, 4))
            return _normalize([n / 255 for n in thumb.tobytes()])
    except (ValueError, OSError, UnidentifiedImageError):
        return []


def image(db, subject, frame):
    row = db.execute(
        'select p.data from field_frames f join field_pixels p on p.hash=f.hash where f.subject=? and f.frame=?',
        (subject, frame),
    ).fetchone()
    return row[0] if row else None


def remember(db, profile, subject, records):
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
            if pixels and (values := vector(pixels)):
                db.execute(
                    'insert into field_place_views values(?,?,?,?,?)',
                    (profile, subject, frame, json.dumps(values), meta.get('原描述') or source['text']),
                )


def recognize(store, subject, row, meta, ask):
    source = row['source']
    if source not in ('慢看', '固定场景'):
        return None
    if not meta.get('evidence'):
        return {'place_recall': 'no_evidence'}
    captured = row['captured'] if 'captured' in row.keys() else None
    capture_id = str(meta.get('capture_id') or '').strip()
    from . import field_places as places
    with store._transaction() as db:
        candidates = db.execute(
            '''select v.profile,v.frame,v.vector,v.description,p.name,p.anchor,p.category,
                    p.relation,parent.name as parent from field_place_views v join field_profiles p on v.profile=p.id
                    left join field_profiles parent on parent.id=p.parent
                    where v.subject=? and p.subject=v.subject and p.active=1 and p.kind='place'
                      and coalesce(p.category,'') not in ('人物', '人物档案')''',
            (subject,),
        ).fetchall()
        names = places.person_names(db, subject)
        visit = places.current_visit(db, subject, dict(row).get('session', ''), captured)
        candidates = [c for c in candidates if not places.suspect(c['name'], c['category'], names)
                      and not (visit and places.different(db, subject, visit['room'], c['profile']))]
        if not candidates:
            return {'place_recall': 'no_reference'}
        frame = meta.get('sample_frame') or meta['evidence'][0]
        pixels = image(db, subject, frame)
        if not pixels or not (values := vector(pixels)):
            return {'place_recall': 'no_pixels'}
        candidate_sig = (dict(row).get('session'), visit['room'] if visit else None,
                         tuple(sorted((c['profile'], c['frame'], c['name'], c['parent']) for c in candidates)))
        cacheable = (
            source == '慢看'
            and bool(capture_id)
            and not meta.get('urgent')
            and meta.get('trigger') != '突然换场'
            and isinstance(captured, (int, float))
            and isfinite(captured)
        )
        cur_desc = meta.get('原描述') or row['text']
        cur_tokens = _text_tokens(cur_desc)
        if cacheable:
            prev = _RECENT_RECALLS.get(store, {}).get((subject, capture_id))
            if (
                prev
                and prev['sig'] == candidate_sig
                and 0 <= captured - prev['captured'] < RECALL_COOLDOWN_S
            ):
                visual_same = len(values) == len(prev['values']) and dist(values, prev['values']) < RECALL_VIEW_DIST
                prev_tokens = prev.get('desc_tokens') or set()
                desc_overlap = (
                    len(cur_tokens & prev_tokens) / max(1, len(cur_tokens | prev_tokens))
                    if (cur_tokens and prev_tokens) else 0.0
                )
                if visual_same and (not prev_tokens or not cur_tokens or desc_overlap >= RECALL_DESC_OVERLAP):
                    return dict(prev['result'])
        known_place = str(meta.get('place_name') or '').strip()

        def score(candidate):
            cand_vec = _normalize(json.loads(candidate['vector']))
            visual_d = dist(values, cand_vec) if len(cand_vec) == len(values) else 2.0
            cand_tokens = _text_tokens(f"{candidate['name']} {candidate['description']}")
            overlap = (len(cur_tokens & cand_tokens) / max(1, len(cur_tokens | cand_tokens))) if (cur_tokens and cand_tokens) else 0.0
            name_bonus = 0.12 if (known_place and candidate['name'] and known_place in candidate['name']) else 0.0
            return visual_d - 0.2 * overlap - name_bonus

        ranked = sorted(candidates, key=score)
        chosen = {}
        for candidate in ranked:
            ident = candidate['profile']
            if ident not in chosen and len(chosen) >= 3:
                continue
            group = chosen.setdefault(ident, [])
            if len(group) < 2:
                group.append(candidate)
        from jshi.vision.scene import encoded_view

        def view(data):
            return encoded_view(data, side=448)

        images = [('当前原图', view(pixels))]
        aliases = {}
        prompts = {}
        for i, group in enumerate(chosen.values(), 1):
            code = f'L{i}'
            candidate = group[0]
            aliases[code] = candidate['anchor']
            prompts[code] = {
                '称呼': candidate['name'],
                '上级': candidate['parent'],
                '位置关系': candidate['relation'],
                '原描述': [c['description'][:200] for c in group],
            }
            for j, c in enumerate(group, 1):
                images.append((f'{code} 参考图{j}', view(image(db, subject, c['frame']))))
    schema = contract(
        'place_unit_recognition', {'所在': choices(('未知', *aliases)), '支持与反证': string(80)}
    )
    material = {
        '当前原描述': meta.get('原描述') or row['text'],
        '已知所在': meta.get('place_name', ''),
        '候选地点': prompts,
    }
    answer = checked(lambda p, **k: ask(p, images=images, **k), TASK, material, schema)
    code = answer['所在']
    matched = aliases.get(code, '')
    result = {
        'recognized_unit': matched,
        'unit_name': prompts.get(code, {}).get('称呼', ''),
        'unit_basis': answer['支持与反证'],
        'place_recall': 'matched' if matched else 'unknown',
    }
    if capture_id and isinstance(captured, (int, float)) and isfinite(captured):
        _RECENT_RECALLS.setdefault(store, {})[(subject, capture_id)] = {
            'captured': captured,
            'values': values,
            'desc_tokens': cur_tokens,
            'sig': candidate_sig,
            'result': dict(result),
        }
    return result
