"""Frame-bound visual derivatives and time-bounded evidence for scene context."""
from io import BytesIO
import json
import math
import re
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from jshi.textutil import query_terms


# A visual visit can be unnamed even when the speaker has confirmed the home or room.
WITNESSED_LAYOUT_NOTE = "已连续观察到这处布局，单凭画面未能核定地点。所在及称呼以当前环境场的确认范围为准。"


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


_LOCATION_STATEMENT = re.compile(
    r'(?P<intro>这(?:里|儿|边|地方|个地方)?(?:就)?(?:是|在|叫(?:作|做)?)|'
    r'此(?:处|地)(?:是|叫(?:作|做)?)|(?:我(?:们)?|咱们)(?:现在|目前|此刻)?(?:所在的地方(?:是|叫)|身处|位于|在))'
    r'(?P<place>[^，,。！？?!、；;\s]{1,32})')

_RECALL_ASIDE = re.compile(
    r'(?:我(?:们)?(?:之前|以前|上次|刚才)?(?:好像|应该|已经)?(?:跟你|和你|向你|给你)?'
    r'(?:说过|提过|讲过|介绍过|说起过)(?:了)?(?:吧|呀|啊|吗)?|你(?:还)?记得吗)[。！？?!]*')


def place_answer(text):
    """Parse a complete naming statement. A bare demonstrative still needs a grounded referent."""
    statement = text.strip()
    clauses = re.split(r'[，,。；;]', statement, maxsplit=1)
    if len(clauses) == 2 and _RECALL_ASIDE.fullmatch(clauses[1].strip()):
        statement = clauses[0]
    statement = statement.rstrip('。！!').strip()
    statement = re.sub(r'(?<=[\u4e00-\u9fff])[呀啊呢]$', '', statement)
    match = _LOCATION_STATEMENT.fullmatch(statement)
    if not match or match['place'].startswith(('不是', '不在', '不确定')) or match['place'].endswith(('吗','么','吧')):
        return None
    return match['place'], match['intro'] in ('这是', '这就是', '这叫', '这叫作', '这叫做')


def names_current_place(text, quote, place):
    answer = place_answer(text)
    return bool(answer and place in (answer[0], relative_place(answer[0])) and text.strip(' 。！!') == quote.strip(' 。！!'))


def explicitly_locates(text):
    """Distinguish locative grammar from an activity such as ‘我在看书’."""
    match = _LOCATION_STATEMENT.match(text.strip())
    return bool(match and re.search(r'身处|位于|所在的地方|(?:地方|此地|此处)(?:就)?是|(?:地方|此地|此处|这儿|这里|这边)叫|^这(?:里|儿|边|地方|个地方)?(?:就)?在$', match['intro']))


def relative_place(place):
    match = re.fullmatch(r'(?:我们|咱们|我)(?:的)?(.+)', place)
    return match[1] if match else ''


def attributed_place(place, quote, speaker):
    answer = place_answer(quote)
    naming = _LOCATION_STATEMENT.match(quote.strip())
    if (answer and naming and '叫' not in naming['intro'] and (relative := relative_place(answer[0]))
            and place in (answer[0],relative)):
        return (speaker or '说话人') + '的' + relative
    return place


def repeats_place_name(feature, place, quote):
    text = feature.strip(' 。！!')
    base_name = relative_place(place) or place
    return (text == quote.strip(' 。！!') and names_current_place(quote, quote, place)) or bool(re.fullmatch(
        r'(?:(?:我|你|他|她|我们|你们|他们|她们|咱们)的?)?' + re.escape(base_name), text))


def asks_current_place(question):
    return bool(re.search(
        r'(?:这[里儿边]|这(?:是|在)|此[地处]|(?:我们|咱们|我[跟和]你|你[跟和]我)(?:一起)?(?:现在|此刻)?(?:是|身处|位于|在)?|现在(?:是|在)?)'
        r'.{0,12}(?:哪[里儿]|哪[一]?个(?:地方|地点)|什么(?:地方|地点))'
        r'|(?:这[里儿边]|此[地处]|这(?:个|一带的)地方|所在的(?:地方|位置))(?:一般|平时|又|是)?'
        r'(?:叫(?:作|做)?(?:什么|啥)|怎么称呼|有(?:什么|啥)名)|(?:这个|的)地方.{0,3}叫(?:什么|啥)', question))


def reply_locates(place, response):
    # A completed utterance such as “这是我的X” could name a possession.
    # Look for ordinary locative use of the exact human-supplied name.
    name = re.escape(relative_place(place) or place)
    boundary = r'(?:[呀啊呢])?(?=[。！？，、!? ,]|$)'
    return bool(re.search(
        r'(?:身处|位于|(?:我们|咱们|原来|现在)(?:是)?在|回到|来到|这(?:个地方|里|儿)(?:原来)?(?:是|叫))'
        r'(?:(?:你|您|你们|咱们)的?)?' + name + boundary
        + r'|是(?:你|您)(?:们)?' + name + boundary, response))


# Ignore language that attributes a detail to a person, a carried object, an old
# view or an uncertain inference. There is no catalogue of permissible scenes.
_UNSUITABLE_DETAIL = re.compile(
    r'(?<![a-zA-Z0-9])F[0-9]+(?![a-zA-Z0-9])|未见|没有|看不清|不确定|似乎|可能|此前|先前|之前|人脸|面孔|五官|镜头前的人|人(?:正|站|坐|穿|戴|拿)|'
    r'有人|一(?:个|名|位)人|男子|女子|男人|女人|男孩|女孩|男士|女士|衣服|上衣|手中|手里|手持|拿着|举着|握着|穿着|戴着|人物|人影|'
    r'面部|男性|女性|脸|发型|头发|头部|肩部|着装|衣领|袖口|嘴唇|眼神|目光|视线|姿态|[他她][的在]|屏幕中|照片中|'
    r'(?:近景|远景|局部|特写)观察|参照旧场|拼图|对照图[AB]')
# Standalone descriptions of framing or a subject's orientation are not landmarks.
_VIEW_ONLY = re.compile(r'(?:呈|为|从|以)?(?:极?近距离|低角度|高角度|平视|俯视|仰视|特写|低位|高位|近景|远景|拍摄|视角|取景|角度|镜头|画面|的)+'
                        r'|(?:背对|面对|面向|朝向)(?:镜头|观察者)|(?:占据|占)(?:了)?(?:画面)?(?:的)?(?:主要|大部分|大半)(?:部分|视野|画幅|画面)?')
_DETAIL_FILLER = re.compile(
    r'画面[中里]?|镜头[中里]?|房间[内里中]?|可以看到|可以看见|能看到|能看见|可见|看见|看到|出现|'
    r'(?:仍然|依然|仍旧|还是|仍|也)?(?:放置|摆放|摆|放|有|是|可见|立)[着了]?|'
    r'一(?:张|排|个|面|把|盏|台|本|幅|处|组|块|根|件|座)|几(?:张|把|个)|[的了和与及、]|'
    r'桌椅|椅子|桌子|家具|物品|东西')
_SPATIAL_RELATION = re.compile(
    r'背景|周围|四周|[远近]处|[入出]口|尽头|[上下左右前后](?:方|侧|边|端)|'
    r'[上中下旁边内外间](?:有|是|装|镶|嵌|贴|挂|摆|放|立)|镶嵌|嵌入|悬挂|相连|连通|通向|延伸|'
    r'\b(?:background|beside|behind|beneath|above|entrance|surroundings)\b', re.I)


def _detail_text(clause):
    return _DETAIL_FILLER.sub('', clause).strip()


def _usable_clause(clause, *, allow_relative_person=False):
    # Keep a visible landmark even when the observer could not read its inscription.
    clause = re.split(r'[（(](?:疑似|依稀|可能|看不清|无法确认)',clause.strip(),maxsplit=1)[0].strip()
    probe = clause
    if allow_relative_person:
        # An unnamed figure can locate an object in the view without giving anyone an identity.
        probe = re.sub(r'(位于|处在|悬在|挂在|在)人物(?=的?[左右前后上下])',r'\1',probe)
    return clause if 4 <= len(clause) <= 160 and not (_UNSUITABLE_DETAIL.search(probe) or _VIEW_ONLY.fullmatch(probe)) else ''


def _current_details(description):
    description = re.split(r'[；;\n]\s*变化[：:]',description,maxsplit=1)[0]
    for part in re.split(r'[，,。；;！!？?\n]', description):
        if clause := _usable_clause(part):
            yield clause


def visual_details(description):
    """Ground open descriptive clauses, excluding personal and bare inventory evidence."""
    details = []
    for clause in _current_details(description):
        if len(clause)>120 or not _SPATIAL_RELATION.search(clause):
            continue
        content = _detail_text(clause)
        terms = {t for t in query_terms(content) if len(t) > 1}
        if len(terms) >= 3 and not re.fullmatch(r'.{0,5}(?:上|面)放着一(?:本|个|只|部).{1,8}', clause):
            details.append(clause)
    return details


def _observed_frame(snapshot):
    return bool(snapshot and snapshot.get('frame') and snapshot.get('description_frame') == snapshot['frame']
                and snapshot.get('captured') and snapshot.get('described_at') == snapshot['captured']
                and snapshot.get('model')
                and snapshot.get('reason') not in ('observation_result','recall_image','main_image','sample','local_detection')
                and (snapshot.get('envelope') or {}).get('source') != 'photo')


def recognized_place(snapshot):
    """A trusted binding on this live exposure can survive a sparse description."""
    experience = (snapshot or {}).get('environment_experience') or {}
    return bool(_observed_frame(snapshot) and snapshot['model'] != 'local' and snapshot.get('place_scope_id')
                and experience.get('status') in ('reported', 'consistent') and experience.get('place'))


def interaction_observation(snapshot):
    """A relation seen in the bound camera frame, independently from the decision to speak."""
    if not _observed_frame(snapshot) or (snapshot['model'] == 'local' and snapshot.get('reason') != 'brief_contact'):
        return ''
    contact = (snapshot.get('field') or {}).get('contact')
    return contact.strip() if isinstance(contact, str) and contact.strip().rstrip('。') not in ('无', '无明确招呼') else ''


def spatial_observation(snapshot):
    """Space visible in this independent live exposure, without guessing a place name."""
    if not _observed_frame(snapshot) or snapshot['model'] == 'local':
        return ''
    field = snapshot.get('field') or {}
    dedicated = field.get('spatial_observation')
    if isinstance(dedicated,str) and not dedicated.strip():
        return ''
    clauses = []
    if isinstance(dedicated,str):
        for sentence in re.split(r'[。；;！!？?\n]',dedicated):
            kept = []
            for part in re.split(r'[，,]',sentence):
                clause = _usable_clause(part,allow_relative_person=True)
                if (not clause or place_answer(clause) or re.match(r'^(?:无(?:法|可|明确)|未能|难以|尚无|待核|未知|不清楚)',clause)
                        or not kept and re.match(r'^(?:靠近|紧邻|与之|位于|处于|并且|呈现)',clause)):
                    continue
                kept.append(clause)
            if kept:
                clauses.append('，'.join(kept))
    if not clauses:
        clauses = visual_details(snapshot.get('description') or '')
    selected = []
    for clause in dict.fromkeys(clauses):
        if len('；'.join((*selected,clause))) <= 220:
            selected.append(clause)
    return '；'.join(selected)


def feature_key(feature, description):
    """Index one literal word or bigram. Full matching is against both independent observations."""
    for clause in visual_details(description):
        if feature and feature in clause:
            tokens = re.findall(r'[a-z0-9_]+|[\u4e00-\u9fff]', _detail_text(feature).lower())
            if len(tokens) >= 2 and re.fullmatch(r'[\u4e00-\u9fff]{2}', ''.join(tokens[-2:])):
                return ''.join(tokens[-2:])
            if tokens and len(tokens[-1]) > 1:
                return tokens[-1]
    return ''


def detail_terms(clause):
    return {term for term in query_terms(_detail_text(clause)) if len(term) > 1}


def detail_overlap(earlier, current):
    common = earlier & current
    return len(common) >= 3 and len(common) / len(earlier) >= .6 and len(common) / len(current) >= .4


def _same_detail(original, feature, current_clauses):
    for old in visual_details(original):
        if feature not in old:
            continue
        evidence = detail_terms(old)
        feature_terms = detail_terms(feature)
        for new in current_clauses:
            if len(feature_terms) >= 4 and feature in new:
                return True
            observed = detail_terms(new)
            if not feature_terms & observed:
                continue
            if detail_overlap(evidence, observed):
                return True
    return False


def view_pattern(c, asset):
    from PIL import Image, ImageStat
    row = c.execute('select data from assets where id=?', (asset,)).fetchone()
    if not row:
        return None
    with Image.open(BytesIO(row[0])) as image:
        small = image.convert('RGB').resize((12, 12), Image.Resampling.BOX)
        if max(ImageStat.Stat(small).stddev) >= 24:
            return small.tobytes()
    return None


def same_view_pattern(current, old):
    return bool(current and old and len(current)==len(old) and
                sum(abs(a-b) for a,b in zip(current,old))/len(current)<=12)


def new_place_id(subject, name, frame):
    """A named observation identifies a place until another observation supports continuity."""
    return f'{name}#{uuid5(NAMESPACE_URL, json.dumps([subject, name, frame], ensure_ascii=False)).hex}'


def place_name(key):
    name, _, suffix = key.rpartition('#')
    return name if name and re.fullmatch(r'[0-9a-f]{32}', suffix) else key


def current_place_id(snapshot):
    experience = (snapshot or {}).get('environment_experience') or {}
    if experience.get('review_pending'):
        return ''
    if experience.get('status') in ('reported', 'consistent'):
        return snapshot.get('place_scope_id', '')
    return (snapshot or {}).get('witnessed_place', '')


def returning_place(c, subject, frame, cells, earlier_visit=None):
    """Compare an independent live view to formerly named, source-attributed places."""
    current = c.execute("""select f.source,f.capture_id,f.captured,f.asset,s.description from frames f
        join snapshots s on s.frame=f.id and s.description_frame=f.id and s.described_at=f.captured
        where f.subject=? and f.id=? and f.source!='photo' and f.capture_id!='' and s.model not in ('','local')
        and s.reason not in ('recall_image','observation_result','main_image') order by s.completed desc limit 1""",
        (subject, frame)).fetchone()
    clauses = visual_details(current['description']) if current else []
    keys = {term for clause in clauses for term in query_terms(_detail_text(clause)) if len(term) > 1}
    if not keys:
        return None
    # Phone source IDs include an ephemeral pairing ID. The lens remains meaningful.
    phone = re.fullmatch(r'phone-[0-9a-f]+-(user|environment)', current['source'])
    phone_pattern = 'phone-*-'+phone[1] if phone else ''
    rows = c.execute("""with keys as (select value from json_each(?)), views as (
            select p.rowid as fact,p.feature,p.layout,p.feature_snapshot as snapshot,p.feature_pattern as pattern
            from place_facts p where p.subject=? and p.feature_key in keys
            union all select fact,feature,layout,snapshot,pattern from place_view_features where feature_key in keys)
        select p.place,p.place_id,v.feature,p.observation,p.speaker_label,p.spoken_at,p.captured,v.layout,
               p.basis as observation_source,v.snapshot as visual_source,
               s.captured as feature_captured,s.description,v.pattern as feature_pattern
        from views v join active_place_facts p on p.fact_order=v.fact join snapshots s on s.id=v.snapshot
        where p.subject=? and (p.source=? or (?!='' and p.source glob ?)) and (p.capture!=? or s.captured<?) and max(s.captured,p.captured)<?
        order by s.captured desc limit 65""", (json.dumps(sorted(keys)),subject,subject,
            current['source'],phone_pattern,phone_pattern,current['capture_id'],earlier_visit,current['captured'])).fetchall()
    if len(rows) > 64:
        return {'status':'unknown', 'references':[]}
    matched = None
    current_pattern = None
    for row in rows:
        if not _same_detail(row['description'], row['feature'], clauses):
            continue
        if _layout_matches(cells, row['layout']):
            basis = '此前明确命名地点的画面特征和布局与本帧相符'
        elif len(cells) >= 2 and len(json.loads(row['layout'])) >= 2:
            continue
        else:
            if current_pattern is None:
                current_pattern = view_pattern(c, current['asset']) or b''
            old = row['feature_pattern']
            if not same_view_pattern(current_pattern,old):
                continue
            basis = '此前明确命名地点的画面特征与本帧相符，两次全景的色块分布相近'
        if matched and row['place_id'] != matched['place_id']:
            return {'status':'unknown', 'references':[]}
        if not matched:
            reference = {k: row[k] for k in ('place','feature','observation','speaker_label','spoken_at','captured',
                                             'feature_captured','observation_source','visual_source')}
            matched = {'status':'candidate', 'place':row['place'], 'place_id':row['place_id'], 'basis':basis,
                       'references':[{**reference, 'feature_source':'visual'}], 'layout':sorted(cells)}
    return matched


def place_experience(c, subject, frame, detections):
    """Keep the last named place as history unless this frame supports it."""
    from .fixed_room import room_at

    primary = _place_from_features(c, subject, frame, detections)
    if primary['status'] == 'reported' or not (review := room_at(c, subject, frame)):
        return primary
    supported = primary['status'] in ('consistent','candidate')
    candidate = primary.get('place_id','') if supported else ''
    if review['status'] == 'confirmed' and (not supported or primary.get('place') == review['place']):
        return {'status':'consistent', 'place':review['place'], 'place_id':review['place_id'],
                'primary_candidate':candidate, 'basis':'；'.join(review['basis']), 'references':primary['references']}
    return {'status':'unknown', 'seen_place':review['seen'], 'review_pending':True,
            'primary_candidate':candidate, 'references':[]}


def _place_from_features(c, subject, frame, detections):
    cells = set(layout_signature(detections))
    anchor = c.execute("""select p.place, p.place_id, p.frame, p.captured, p.layout,
        exists(select 1 from place_view_features v where v.fact=p.fact_order and v.last_seen=current.captured) as learned_view,
        current.asset=attribution.asset as same_view,
        (select max(f.captured) from snapshots change join frames f on f.id=change.frame
            where f.subject=current.subject and f.capture_id=current.capture_id
            and f.source=current.source and coalesce(json_extract(change.field_record,'$.place_relation')!='same',
                change.change_degree='high' or json_extract(change.field_record,'$.scene_relation')='uncertain')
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
        elif (anchor['same_view'] or anchor['learned_view']) and not anchor['scene_break']:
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
    if (not anchor or anchor['scene_break'] and not place) and (
            known := returning_place(c, subject, frame, cells, anchor['scene_break'] if anchor else None)):
        if place and known.get('place') != place['place']:
            return {'status':'unknown', 'references':[]}
        return known
    if not anchor or place and place['place'] != anchor['place']:
        return {**(place or {'status':'unknown'}), 'references':[]}
    rows = c.execute("""select p.feature,p.observation,p.speaker_label,p.spoken_at,p.captured,p.place,s.captured as feature_captured,
        p.basis as observation_source,p.feature_snapshot as visual_source,
        case when p.feature='' then 'pending' when p.feature_snapshot!='' then 'visual' else 'speech' end as feature_source
        from active_place_facts p left join snapshots s on s.id=p.feature_snapshot
        join frames current on current.id=? and current.subject=p.subject
        where p.subject=? and p.place_id=? and p.captured<=current.captured
        order by p.captured desc,p.fact_order desc""", (frame,subject,anchor['place_id']))
    latest = {}
    for row in rows:
        latest.setdefault(row['feature'],dict(row))
        if len(latest)==4:
            break
    return {**(place or {'status':status}), 'place_id':anchor['place_id'], 'references':list(latest.values())}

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
    from .evidence import frame_faces, previous_face_observation
    notes = []
    for face in frame_faces(snapshot.get('analysis', ()), snapshot.get('frame'), snapshot.get('captured')):
        prior = previous_face_observation(face)
        if prior:
            notes.append(face['face'] + '（姓名未关联）：' + prior)
    if now:
        notes.append('当前图中的已关联面孔：' + '、'.join(sorted(now)))
    if candidates - now:
        notes.append('当前人体轨迹沿用先前身份候选，本帧未重新核对面孔：' + '、'.join(sorted(candidates - now)))
    if previous - now:
        notes.append('先前画面关联过、当前身份或在场情况待核实：' + '、'.join(sorted(previous - now)))
    return notes
