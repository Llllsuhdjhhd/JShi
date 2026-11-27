"""Frame-bound visual derivatives and time-bounded evidence for scene context."""
from io import BytesIO
import json
import math
import re
from hashlib import sha256

from jshi.textutil import query_terms


def observation_excerpt(description, terms, limit):
    """Take a continuous passage from the recorded observation, within its text budget."""
    text = ' '.join(description.split())
    if len(text) <= limit:
        return text
    sentences = [m.span() for m in re.finditer(r'[^。！？!?]+[。！？!?]*', text)]
    if not sentences:
        return text[:limit - 1] + '…'
    start, end = max(sentences, key=lambda span: len(terms & query_terms(text[slice(*span)])))
    budget = limit - int(start > 0) - int(end < len(text))
    if end - start > budget:
        # Keep the matching clause when one long observation covers several objects.
        clauses = list(re.finditer(r'[^，、；,;]+[，、；,;]*', text[start:end]))
        if clauses:
            best = max(clauses, key=lambda m: len(terms & query_terms(m.group())))
            start += best.start()
    left = '…' if start else ''
    excerpt = text[start:start + limit - len(left)]
    if start + len(excerpt) < len(text):
        excerpt = excerpt[:-1] + '…'
    return left + excerpt



def encoded_view(image_data, box=None, *, side=512):
    from PIL import Image
    with Image.open(BytesIO(image_data)) as image:
        if box is None:
            if max(image.size) <= side:
                return image_data
            image.thumbnail((side, side))
        else:
            if len(box) != 4 or not all(math.isfinite(v) and 0 <= v <= 1 for v in box):
                raise ValueError('焦点区域超出图片')
            x, y, right, bottom = box
            if x >= right or y >= bottom:
                raise ValueError('焦点区域为空')
            w, h = image.size
            image = image.crop((int(x*w), int(y*h), math.ceil(right*w), math.ceil(bottom*h)))
        output = BytesIO()
        image.save(output, 'JPEG', quality=88 if box else 72)
        return output.getvalue()


def retain_view(c, subject, frame, target, box, config):
    region = json.dumps(box, separators=(',', ':'))
    key = (subject, frame, target, region)
    if c.execute('select 1 from visual_views where subject=? and frame=? and target=? and region=?', key).fetchone():
        return True
    row = c.execute('select a.data,f.asset=f.source_asset from frames f join assets a on f.asset=a.id where f.subject=? and f.id=?',
                    (subject, frame)).fetchone()
    if not row or (box is not None and not row[1]):
        return False
    data = encoded_view(row[0], box, side=config.overview_side)
    asset = sha256(data).hexdigest()
    # Account for pre-migration photos that still occupy their full size.
    used = c.execute('''select coalesce(sum(size),0) from assets where id!=? and id in (
        select asset from visual_views union select f.asset from frames f join snapshots s
        on s.description_frame=f.id where s.id in (select snapshot from bindings where retain_photo=1
        union select snapshot from events where retain_photo=1) and f.id!=?
        and not exists(select 1 from visual_views v where v.frame=f.id and v.target=''))''',
                     (asset,frame)).fetchone()[0]
    if used + len(data) > config.memory_bytes:
        return False
    c.execute('insert or ignore into assets values(?,?,?)', (asset, data, len(data)))
    c.execute('insert into visual_views values(?,?,?,?,?)', (*key, asset))
    return True


def scene_history(store, subject, frame):
    """Prior independently described frames from the same physical capture."""
    with store.db() as c:
        rows = c.execute("""
            select s.frame, s.captured, s.description, s.field_record, max(s.completed) as completed from frames anchor
            join frames f on f.subject=anchor.subject and f.source=anchor.source
                and f.capture_id=anchor.capture_id and anchor.capture_id!=''
                and anchor.source!='photo' and f.captured < anchor.captured
                and f.captured >= anchor.captured-?
            join snapshots s on s.subject=f.subject and s.frame=f.id
            where anchor.subject=? and anchor.id=? and s.frame=s.description_frame
                and s.described_at>0 and s.model!='local' and s.reason not in ('observation_result','recall_image','main_image')
            group by f.id order by f.captured desc""", (store.config.main_scene_seconds, subject, frame))
        from .labels import frame_evidence
        history = [dict(row) for row in rows]
        for row in history:
            row['faces'] = next((json.dumps(item) for item in frame_evidence(c,subject,row['frame'])
                                 if item['module']=='face'), None)
        return history

def scene_materials(recent, snapshot, question, limit, include_images):
    """Choose a question-relevant view and time-separated context from this capture."""
    distinct = []
    for row in recent:  # newest first
        if not distinct or row['description'] != distinct[-1]['description']:
            distinct.append(row)
    if not distinct:
        return [], []
    terms = {t for t in query_terms(question) if len(t) > 1}
    focus = max(distinct, key=lambda row: len(terms & query_terms(row['description'])))
    middle = distinct[len(distinct) // 2]
    chosen = {row['frame']: row for row in (focus, distinct[0], distinct[-1], middle)}
    # Preserve the question's target first and spend remaining slots on temporal context.
    chosen = list(chosen.values())[:limit]
    notes, pictures = [], []
    for row in sorted(chosen, key=lambda row: row['captured']):
        age = round(snapshot['captured'] - row['captured'])
        excerpt = observation_excerpt(row['description'], terms, {3:120, 2:72, 1:36}[limit])
        notes.append(f"距本帧约{age}秒：{excerpt}")
        if include_images:
            anchor = row['frame'] == focus['frame']
            pictures.append({'kind': 'image', 'role': 'recent', 'reference': row['frame'],
                             'focus_anchor': anchor, 'label': f'近期图（距本帧约{age}秒）'})
    notes.insert(0, '同次采集的近期观察，按拍摄顺序：')
    notes.append('这些采样之间的过程未知。')
    if pictures:
        pictures.sort(key=lambda part: not part['focus_anchor'])
    return notes, pictures


def layout_signature(detections):
    """Coarse positions of visible fixtures; keep people and portable objects out."""
    fixtures = {'chair', 'couch', 'bed', 'dining table', 'toilet', 'sink', 'refrigerator',
                'oven', 'bookcase', 'bookshelf', 'door', 'window', 'desk'}
    cells = set()
    for item in detections:
        label = item.get('class')
        box = item.get('box')
        if label in fixtures and isinstance(box, (list,tuple)) and len(box)==4:
            if all(isinstance(v,(int,float)) and math.isfinite(v) and 0<=v<=1 for v in box):
                center = (box[0]+box[2])/2
                cells.add(label+'@'+('左' if center<1/3 else '右' if center>2/3 else '中'))
    return sorted(cells)


def place_experience(c, subject, frame, detections):
    """Keep the last named place as history unless this frame supports it."""
    cells = set(layout_signature(detections))
    anchor = c.execute("""select p.place, p.frame, p.captured, p.layout,
        current.asset=attribution.asset as same_view,
        exists(select 1 from snapshots change join frames f on f.id=change.frame
            where f.subject=current.subject and f.capture_id=current.capture_id
            and f.source=current.source and change.change_degree='high'
            and f.captured>p.captured and f.captured<=current.captured) as scene_break
        from frames current join active_place_facts p on p.subject=current.subject
        and p.capture=current.capture_id and p.source=current.source and p.captured<=current.captured
        left join frames attribution on attribution.id=p.frame and attribution.subject=p.subject
        where current.subject=? and current.id=? and p.capture!=''
        order by p.captured desc,p.fact_order desc limit 1""", (subject,frame)).fetchone()
    status = 'unknown'
    if anchor:
        status = 'previously_reported'
        if anchor['frame'] == frame:
            status = 'reported'
        elif anchor['same_view'] and not anchor['scene_break']:
            status = 'consistent'
    place = {'status':status, 'place':anchor['place']} if status in ('reported','consistent') else None
    if status != 'reported' and len(cells) >= 2:
        # A single current match can support the attribution for this visit.
        # Across visits, require independent captures on different dates.
        matches = {}
        for row in c.execute("""select p.place,p.capture,date(p.captured,'unixepoch','localtime') as day,p.layout
                from active_place_facts p join frames f on f.id=? and f.subject=p.subject
                where p.subject=? and p.layout!='[]' and p.captured<f.captured
                and p.capture!=f.capture_id and p.capture!=''""", (frame,subject)):
            if _layout_matches(cells, row['layout']):
                captures, days = matches.setdefault(row['place'], (set(), set()))
                captures.add(row['capture'])
                days.add(row['day'])
        local_match = anchor and not anchor['scene_break'] and _layout_matches(cells, anchor['layout'])
        if local_match or status == 'consistent':
            matches.setdefault(anchor['place'], (set(), set()))
        if len(matches) == 1:
            name, (captures, days) = next(iter(matches.items()))
            visits = min(len(captures), len(days))
            if visits >= 2 or local_match:
                exact_fixtures = (local_match and cells == set(json.loads(anchor['layout']))
                                  and len({cell.split('@')[0] for cell in cells}) >= 2)
                status = 'consistent' if status == 'consistent' or exact_fixtures else 'candidate'
                place = {'status':status, 'place':name, 'layout':sorted(cells), 'visits':visits}
    if not anchor:
        return {**(place or {'status':'unknown'}), 'references':[]}
    rows = c.execute("""select p.feature,p.observation,p.captured,p.place from active_place_facts p
        join frames current on current.id=? and current.subject=p.subject
        where p.subject=? and p.place=? and p.captured<=current.captured
        order by p.captured desc,p.fact_order desc""", (frame,subject,anchor['place']))
    latest = {}
    for row in rows:
        latest.setdefault(row['feature'],dict(row))
        if len(latest)==4:
            break
    return {**(place or {'status':status}), 'references':list(latest.values())}

def _layout_matches(cells, recorded):
    saved = set(json.loads(recorded))
    shared = cells & saved
    return len(shared) >= 2 and len(shared) / len(cells | saved) >= 0.75


def participant_context(recent, snapshot, object_codes):
    """Report the source of presence evidence without refreshing an older sighting."""
    codes = dict(object_codes)
    def people(evidence, *, tracked=False):
        if not evidence or evidence.get('status') != 'completed':
            return set()
        return {codes[f['object_id']] for f in (evidence.get('result') or {}).get('faces', ())
                if f.get('object_id') in codes and not f.get('ambiguous')
                and (f.get('basis') == '人体轨迹延续') == tracked}

    now, candidates = set(), set()
    for item in snapshot.get('analysis', ()):
        if item.get('module') == 'face':
            now.update(people(item))
            candidates.update(people(item, tracked=True))
    previous = set()
    for row in recent:
        if row['faces']:
            previous.update(people(json.loads(row['faces'])))
    notes = []
    if now:
        notes.append('当前图中的已关联面孔：' + '、'.join(sorted(now)))
    if candidates - now:
        notes.append('当前人体轨迹沿用先前身份候选，本帧未重新核对面孔：' + '、'.join(sorted(candidates - now)))
    if previous - now:
        notes.append('先前画面关联过、当前身份或在场情况待核实：' + '、'.join(sorted(previous - now)))
    return notes
