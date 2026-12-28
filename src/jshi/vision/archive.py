"""Evidence-backed recollections assembled from dated, retained photographs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from threading import Lock
from time import monotonic
import json
import sqlite3
from contextlib import closing

from jshi.recognition.photos import PersonPhotos


TRACK_CONTEXT = '连续观察素材（身份待核）'
IMPORTANT_ONLY = frozenset({'候选参考照', TRACK_CONTEXT})


def photo_date(timestamp):
    return datetime.fromtimestamp(timestamp).astimezone().strftime('%Y-%m-%d %H:%M') if timestamp else '拍摄时间未知'


def archive_cards(store, subject, kind, owner):
    """Only a frame's own independent observation may describe its pixels."""
    cards = []
    context = []
    if kind == 'person':
        photos = PersonPhotos(store.root.parent)
        for row in photos.list(subject, owner):
            if row['status'] == 'candidate' and row['basis'] == 'withdrawn_face_match':
                continue
            if row['status'] == 'candidate' and row['basis'] == 'track_context':
                # The adjacent sightings identify the track, not this crop.
                # Never attach a full-scene description or a past attribution to it.
                context.append(dict(key='portrait:'+row['id'], frame=row['frame'], captured=row['captured'],
                                    kind=TRACK_CONTEXT, description='前后画面均认出同一人。这张图仅供核对，不能单独确认身份。'))
                continue
            cards.append(dict(key='portrait:'+row['id'], frame=row['frame'], captured=row['captured'],
                              kind=('参考照' if row['status']=='confirmed' else
                                    '跨期匹配照（人物待核对）' if row['basis']=='period_face_match' else '候选参考照'),
                              description=('已确认关联人物的面孔参考照片。' if row['status']=='confirmed' and row['frame'] else
                                           '人工选取的人物参考照片。' if row['status']=='confirmed' else '面孔匹配候选。')))
        # Original whole-frame observations remain distinct from descriptions of an aligned face crop.
        for path, table in ((photos.path,'photo_scene'), (store.root.parent/'face_references.sqlite3','sample_observations')):
            if not path.is_file():
                continue
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as library:
                if not library.execute("select 1 from sqlite_master where type='table' and name=?",(table,)).fetchone():
                    continue
                for card in cards:
                    if not card['frame']:
                        continue
                    row = library.execute(f'select description from {table} where subject=? and frame=?',
                                          (subject,card['frame'])).fetchone()
                    if row:
                        card['description'] = '拍摄该局部的全景观察：' + row[0]
    if kind == 'event':
        frames = [s['frame'] for s in store.associated_many(subject, [((), owner)], images_only=True)[0]]
    else:
        frames = store.archive_frames(subject, kind, owner)
    with store.db() as c:
        for card in cards:
            if not card['frame'] or card['description'].startswith('拍摄该局部的全景观察：'):
                continue
            observed = c.execute("""select description from snapshots where subject=? and frame=? and frame=description_frame
                and described_at>0 and model!='local' and reason not in ('main_image','observation_result','recall_image')
                order by completed desc limit 1""",(subject,card['frame'])).fetchone()
            if observed:
                card['description'] = '拍摄该局部的全景观察：' + observed[0]
        for frame in dict.fromkeys(frames):
            photo = c.execute('select captured from frames where subject=? and id=?',(subject,frame)).fetchone()
            if photo is None:
                continue
            observation = c.execute("""select description from snapshots where subject=? and frame=?
                and description_frame=frame and described_at>0 and model!='local'
                and reason not in ('main_image','observation_result','recall_image')
                order by completed desc limit 1""",(subject,frame)).fetchone()
            cards.append(dict(key='frame:'+frame,frame=frame,captured=photo[0],
                              kind={'place':'地点全景','event':'经历照片','person':'共同经历'}[kind],
                              description=observation[0] if observation else ''))
    return sorted(cards + context,key=lambda row:(row['captured'] or 0,row['key']))


def representative_cards(cards, limit):
    eligible = [card for card in cards if card['kind'] not in IMPORTANT_ONLY]
    if limit==1:
        return eligible[-1:]
    if len(eligible)<=limit:
        return eligible
    # Preserve both temporal ends. For a person, prefer identified crops of the person.
    portraits = [card for card in eligible if card['kind'] in ('参考照','跨期匹配照（人物待核对）')]
    others = [card for card in eligible if card not in portraits]
    if portraits and others:
        count = min(len(portraits),limit-1)
        selected = spread(portraits,count) + spread(others,limit-count)
        return sorted(selected,key=lambda card:card['captured'] or 0)
    return spread(eligible,limit)


def spread(cards, count):
    if count==1:
        return cards[-1:]
    return cards if len(cards)<=count else [cards[round(i*(len(cards)-1)/(count-1))] for i in range(count)]


def validate_review(value, count):
    if not isinstance(value,dict):
        raise ValueError('视觉档案归纳须返回对象')
    descriptions = value.get('descriptions')
    if not isinstance(descriptions,list) or len(descriptions)!=count or not all(
            isinstance(s,str) and 0<len(s.strip())<=200 for s in descriptions):
        raise ValueError('逐图描述缺失或过长')
    findings = value.get('findings')
    if not isinstance(findings,list) or len(findings)>5:
        raise ValueError('视觉归纳条目无效')
    for item in findings:
        if not isinstance(item,dict) or item.get('scope') not in ('局部','整体'):
            raise ValueError('视觉归纳层次无效')
        refs = item.get('photos')
        if (not isinstance(item.get('text'),str) or not 0<len(item['text'].strip())<=180 or
                not isinstance(refs,list) or not refs or any(type(n) is not int or not 1<=n<=count for n in refs)
                or len(refs)!=len(set(refs)) or (item['scope']=='整体' and len(refs)<2)):
            raise ValueError('视觉归纳缺少有效的来源照片')
    return {'descriptions':descriptions,'findings':findings}


class ArchiveExperience:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.lock = Lock()
        self.jobs = {}
        self.worker = ThreadPoolExecutor(max_workers=1,thread_name_prefix='vision-archive')

    def read(self, subject, kind, owner, *, wait=False):
        cards = archive_cards(self.store,subject,kind,owner)
        limit = min(4, self.store.config.recall_photo_limit)
        selected = representative_cards(cards, limit)
        if not selected:
            return cards, []
        digest = sha256(json.dumps(selected,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        key = (subject,kind,owner,digest)
        with self.store.db() as c:
            captions = dict(c.execute('select photo,caption from archive_captions where subject=? and kind=? and owner=?',key[:3]))
            cached = c.execute('select review from archive_reviews where subject=? and kind=? and owner=? and digest=?',key).fetchone()
        for card in cards:
            if card['kind'] not in IMPORTANT_ONLY and card['key'] in captions:
                card['archive_description'] = captions[card['key']]
        if cached:
            review = json.loads(cached[0])
        elif self.service.config.cloud_enabled and hasattr(self.service.model,'review_archive'):
            with self.lock:
                job = self.jobs.get(key)
                # A failed inference can retry after the cooldown. Never duplicate an active job.
                if job is None or job[0].done() and monotonic()-job[1]>=30:
                    self.jobs = {k:v for k,v in self.jobs.items() if not v[0].done() or monotonic()-v[1]<30}
                    if len(self.jobs)>=16 or self.service.closed:
                        return cards, []
                    job = (self.worker.submit(self._review,key,selected),monotonic())
                    self.jobs[key] = job
            if not wait:
                return cards, []
            try:
                review = job[0].result()
            except Exception:
                return cards, []
            # A reattribution during inference invalidates the pending association.
            current = representative_cards(archive_cards(self.store,subject,kind,owner),limit)
            if sha256(json.dumps(current,sort_keys=True,ensure_ascii=False).encode()).hexdigest()!=digest:
                return self.read(subject,kind,owner,wait=False)
        else:
            return cards, []
        for card, description in zip(selected, review['descriptions']):
            card['archive_description'] = description
        findings = [{**f, 'photos':[selected[i-1]['key'] for i in f['photos']]} for f in review['findings']]
        return cards, findings

    def note(self, subject, kind, owner):
        cards, findings = self.read(subject,kind,owner)
        dates = {card['key']:photo_date(card['captured']) for card in cards}
        lines = []
        for finding in findings[:3]:
            sources = '、'.join(dict.fromkeys(dates[key] for key in finding['photos']))
            lines.append(f"{finding['scope']}（{sources}）：{finding['text']}")
        return '；'.join(lines)

    def _review(self, key, selected):
        subject,kind,owner,_ = key
        try:
            inputs = []
            from .scene import encoded_view
            for card in selected:
                if card['key'].startswith('portrait:'):
                    raw = PersonPhotos(self.store.root.parent).image(subject,owner,card['key'].removeprefix('portrait:'))
                else:
                    raw = self.store.memory_view(subject,card['frame'])
                if not raw:
                    raise KeyError('档案照片已不可用')
                inputs.append((card['kind'],photo_date(card['captured']),card['description'][:320],encoded_view(raw,side=512)))
            if not self.service.local_model and not self.store.claim_call(subject):
                raise RuntimeError('视觉模型达到每小时调用上限')
            value = validate_review(self.service.model.review_archive(kind,inputs),len(inputs))
            for finding in value['findings']:
                sources = {selected[n-1]['frame'] or selected[n-1]['key'] for n in finding['photos']}
                if finding['scope']=='整体' and len(sources)<2:
                    raise ValueError('同一拍摄的裁片不能作为两次独立观察')
            with self.store.db() as c:
                c.executemany('insert or replace into archive_captions values(?,?,?,?,?)',(
                    (*key[:3],card['key'],text) for card,text in zip(selected,value['descriptions'])))
                c.execute('insert or replace into archive_reviews(subject,kind,owner,digest,review) values(?,?,?,?,?)',
                          (*key,json.dumps(value,ensure_ascii=False)))
            return value
        except Exception as exc:
            self.store.error(subject,exc)
            raise

    def close(self):
        self.worker.shutdown(wait=True,cancel_futures=True)
