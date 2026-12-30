"""Compare different directions inside one verified return to a known view.

An endpoint match is evidence of a return, not proof of where the intervening
images were taken. Require an independent witness per angle AND a visual
decision. This work runs after confirmation, outside the conversation lane.
"""
from dataclasses import dataclass
from math import dist

from . import place_gallery, place_learning, place_recall, place_resolution as resolution
from . import place_segments as segments, place_view_audit as audit
from .field_protocol import checked, choices, contract, string

LIMIT = 5
TASK = (
    '这是同一台相机转动后回到起点的照片。首尾是起点，中间按图号排列。'
    '观察是否有穿过出入口、经过通道到达另一处的证据。转身后物体不同、看见门、看不到起点都不代表跨界。'
    '逐图只判断画面：能看清一组物体与周围环境的位置关系、结构或布局，填背景可辨，即使完全看不到起点。'
    '屏幕或孤立物品特写、人物遮挡、隔门远景或模糊填不足。简述途中所见，限40字。只输出JSON。'
)
UNGUIDED = '这次没有人说明带看同一处。只对能通过共同背景细节接回首尾的图填背景可辨，其他均填不足。'



def initialize(db):
    db.execute("""create table if not exists field_place_sweeps(
        subject text not null, origin integer not null, input_id integer not null,
        version integer not null, statement integer, guided integer not null,
        attempts integer not null default 0, retry real not null default 0,
        primary key(version,input_id))""")


def queue(db, subject, origin, endpoint, *, statement=None, guided=False):
    root = resolution.observation(db, subject, origin)
    end = resolution.observation(db, subject, endpoint)
    if (not root or not end or not place_learning._same_camera(root, end)
            or not 6 <= abs(root['captured'] - end['captured']) <= resolution.HORIZON):
        return
    ref = segments._latest(db, subject, origin)
    if not ref or ref['tentative'] or ref['reason'] == segments.GROWTH:
        return
    # Coalesce the burst at the end of a pan. A subsequent sweep needs
    # fresh intervening views, not merely more photos of the endpoint.
    if not statement and end['captured'] <= root['captured']:
        return
    if not statement and db.execute("""select 1 from field_place_observations o
            join field_place_assignments a on a.input_id=o.input_id and a.subject=o.subject
            where o.subject=? and o.session=? and o.captured>? and o.captured<?
              and a.reason=? and json_extract(a.basis,'$[0]')=? and json_array_length(a.basis)=2
              limit 1""", (subject, root['session'], end['captured']-6, end['captured'],
                            segments.GROWTH, origin)).fetchone():
        return
    db.execute("""insert or ignore into field_place_sweeps(subject,origin,input_id,version,statement,guided)
                  values(?,?,?,?,?,?)""", (subject, origin, endpoint, ref['revision'], statement, int(guided)))


@dataclass(frozen=True)
class Window:
    root: place_learning.View
    end: place_learning.View
    samples: tuple


def _window(db, subject, job):
    root, end = (resolution.observation(db, subject, job[k]) for k in ('origin','input_id'))
    if (not root or not end or not place_learning._same_camera(root, end)
            or not resolution._uninterrupted(db, subject, root, end)):
        return
    ref = segments._latest(db, subject, job['origin'])
    room = ref and ref['profile']
    if (not room or ref['revision'] != job['version'] or ref['reason'] == segments.GROWTH
            or ref['tentative'] or room in audit.profile_flags(db, subject)):
        return
    if job['statement'] and not db.execute("""select 1 from field_place_visits v
            join field_place_statements s on s.subject=v.subject and s.input_id=v.last_input
            where v.subject=? and v.last_input=? and v.room=? and s.target=? and s.other=0
              and v.boundary=0 and v.conflict=''""", (subject,job['statement'],room,job['origin'])).fetchone():
        return
    a, b = (place_learning._state(db, subject, r, room) for r in (root,end))
    if (not a or a.room != room or not b or b.room != room or b.tentative or a.digest == b.digest):
        return
    start, stop = sorted((root['captured'], end['captured']))
    rows = db.execute("""select o.* from field_place_observations o where subject=? and session=?
             and captured>? and captured<? order by captured,input_id limit 97""",
             (subject,root['session'],start,stop)).fetchall()
    if len(rows)>96:
        return
    seen = {a.digest,b.digest}
    samples = []
    last = start
    for row in rows:
        if not place_learning._same_camera(root, row):
            return
        owner = segments.owner(db, subject, row['input_id'])
        if owner['held'] or owner['room'] not in (None,room) or owner['home'] and not owner['room']:
            return
        if row['source'] != '慢看' or not row['original']:
            continue
        state = place_learning._state(db, subject, row, room)
        if not state or state.digest in seen:
            continue
        if state.guess not in ('',a.anchor) or row['captured'] - last > 12:
            return
        last = row['captured']
        seen.add(state.digest)
        samples.append((last,state))
    if len(samples) >= 2 and stop-last <= 12:
        return Window(a,b,tuple(samples))


def _select(db, subject, window):
    """Order by background detail within a segment, then maximize coverage across segments."""
    import cv2
    import numpy as np
    room = window.root.room
    current = [r for r in audit.references(db,subject,profile=room) if not r['reasons'] and r['profile']==room]
    options = {}
    for at, v in window.samples:
        if v.revision or v.guess or not place_gallery.adds_background(db,subject,v.frame,v.boxes,current):
            continue
        photo = place_recall.image(db,subject,v.frame)
        gray = cv2.imdecode(np.frombuffer(photo,np.uint8),cv2.IMREAD_GRAYSCALE)
        if gray is None:
            continue
        gray = cv2.resize(gray,(320,180),interpolation=cv2.INTER_AREA)
        detail = cv2.Laplacian(gray,cv2.CV_32F)
        for l,t,r,b in v.boxes:
            detail[int(t*180):int(b*180)+1,int(l*320):int(r*320)+1] = 0
        options.setdefault(v.segment,[]).append((float(detail.var()),at,v))
    paired = []
    # Try the two clearest views of each direction. Corroboration always
    # comes from distinct pixels and cannot be another model's guess.
    budget = 24
    for group in options.values():
        if not budget:
            break
        for _,at,v in sorted(group,key=lambda x:-x[0])[:2]:
            nearby = sorted(((abs(t-at),u) for t,u in window.samples
                             if 0<abs(t-at)<=12 and not u.revision and not u.guess),
                             key=lambda x:(x[1].segment!=v.segment,x[0]))
            for _,u in nearby[:min(3,budget)]:
                budget -= 1
                if resolution.strong_overlap(db,subject,v.frame,u.frame):
                    paired.append((at,v,u))
                    break
            else:
                continue
            break
    if len(paired)>LIMIT:
        vectors = {v.ident:place_recall.vector(place_recall.image(db,subject,v.frame),side=8)
                   for v in [window.root,*(p[1] for p in paired)]}
        selected = [vectors[window.root.ident]]
        keep = []
        while len(keep)<LIMIT:
            best = max(paired,key=lambda p:min(dist(vectors[p[1].ident],s) for s in selected))
            keep.append(best)
            paired.remove(best)
            selected.append(vectors[best[1].ident])
        paired = keep
    return sorted(paired,key=lambda p:p[0])


def _request(db, subject, job, window, pairs):
    from jshi.vision.scene import encoded_view
    first,last = window.root,window.end
    if job['statement']:
        first,last = last,first
    codes = {f'图{n}': (v,w) for n,(_,v,w) in enumerate(pairs,1)}
    photos = {'起点':first,**{k:v for k,(v,_) in codes.items()},'回到起点':last}
    images = [(k,encoded_view(place_recall.image(db,subject,v.frame),side=352)) for k,v in photos.items()]
    schema = contract('place_sweep_review', {
        '画面依据':string(60), '跨界':choices(('未见','穿过','不确定')),
        **{k:choices(('背景可辨','不足')) for k in codes}})
    return codes, images, schema


def process(store, subject, job, ask):
    request = None
    with store._transaction() as db:
        window = _window(db,subject,job)
        if (window and ask and resolution.strong_overlap(db,subject,window.root.frame,window.end.frame)
                and (pairs := _select(db,subject,window))):
            request = _request(db,subject,job,window,pairs)
    additions = []
    if request:
        codes,images,schema = request
        result = checked(lambda p,**kw: ask(p,images=images,**kw),TASK if job['guided'] else TASK+UNGUIDED,
                         {'带看':'已确认同一处' if job['guided'] else '无说明'},schema)
        if result['跨界']=='未见' and result['画面依据'].strip():
            additions = [pair for k,pair in codes.items() if result[k]=='背景可辨']
    with store._transaction(write=True) as db:
        claimed = db.execute('delete from field_place_sweeps where subject=? and version=? and input_id=?',
                             (subject,job['version'],job['input_id']))
        if not claimed.rowcount or not additions or _window(db,subject,job)!=window:
            return
        for view,witness in additions:
            basis = [window.root.ident,view.ident]
            if job['statement']:
                basis.append(job['statement'])
            basis.extend([window.end.ident,witness.ident])
            segments.revise(db,subject,{view.ident:view.revision},window.root.room,basis,segments.GROWTH)


PAN = (
    '同一相机按时间拍摄的起点、过渡、图1。仅在相邻画面有固定结构衔接，能判断相机仍在起点房间，'
    '且图1清楚展示本房新布局时，填跨界未见、图1背景可辨。隔门远景、镜中景、特写或遮挡填不足。'
    '穿过出入口填穿过，无法判断是否换处填不确定。简述固定结构依据，只输出JSON。'
)


def pan_schema():
    return contract('place_sweep_review', {
        '画面依据':string(60), '跨界':choices(('未见','穿过','不确定')),
        '图1':choices(('背景可辨','不足'))})


def pan_images(db, subject, start, middle, end):
    from jshi.vision.scene import encoded_view
    return [(label, encoded_view(place_recall.image(db,subject,v.frame),side=352))
            for label,v in zip(('起点','过渡','图1'),(start,middle,end))]


def check_pan(ask, images):
    result = checked(lambda p,**kw: ask(p,images=images,**kw), PAN, {'带看':'单向转动'}, pan_schema())
    return (result['跨界']=='未见' and result['图1']=='背景可辨' and bool(result['画面依据'].strip()))
