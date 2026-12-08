"""Several independently observed viewpoints can support one explicitly named place."""
import json
from io import BytesIO

from .scene import _layout_matches, _same_detail, feature_key, layout_signature, same_view_pattern, view_pattern, visual_details


_VIEW = """select s.id,s.description,s.detections,s.captured,f.id as frame,f.field_stream,f.asset,
    coalesce(json_extract(s.field_record,'$.place_relation'),
        case when s.change_degree='high' then 'changed' else json_extract(s.field_record,'$.scene_relation') end) as relation,
    (select prior.id from frames prior where prior.id=json_extract(s.field_record,'$.previous_frame')
        and prior.field_stream=f.field_stream and prior.captured<f.captured) as comparison from snapshots s
    join frames f on s.frame=f.id and f.id=s.description_frame and f.captured=s.described_at
    where f.subject=? and f.source!='photo' and f.capture_id!='' and s.model not in ('','local')
    and s.reason not in ('observation_result','recall_image','main_image','sample','local_detection')"""


def _last_name(c, subject, view):
    return c.execute("""select p.fact_order,p.captured,p.place_id,p.frame,p.feature_snapshot from active_place_facts p
        join frames f on f.id=p.frame and f.subject=p.subject where p.subject=? and f.field_stream=?
        and p.captured<=? order by p.captured desc,p.fact_order desc limit 1""",
        (subject,view['field_stream'],view['captured'])).fetchone()


def _continuous(c, stream, start, end, max_gap):
    if end<=start:
        return False
    previous = start
    rows = c.execute("""select f.captured,s.change_degree,coalesce(json_extract(s.field_record,'$.place_relation'),
        case when s.change_degree='high' then 'changed' else json_extract(s.field_record,'$.scene_relation') end) as relation,
        json_extract(s.field_record,'$.previous_frame') as comparison from frames f
        join snapshots s on s.frame=f.id and s.description_frame=f.id and s.described_at=f.captured
        where f.field_stream=? and f.captured>? and f.captured<=? and s.model not in ('','local') and
        s.reason not in ('observation_result','recall_image','main_image','sample','local_detection')
        order by f.captured,f.rowid""", (stream,start,end))
    for row in rows:
        if row['relation'] in ('changed','unknown','new','uncertain'):
            return False
        if row['captured']-previous>max_gap:
            return False
        if row['relation']=='same' and row['comparison']:
            previous = row['captured']
    return end-previous<=max_gap


def _remember(c, subject, fact, row, config):
    limit = config.field_capacity
    features = visual_details(row['description'])
    if not features:
        return
    layout = layout_signature(json.loads(row['detections']))
    pattern = view_pattern(c,row['asset'])
    if not pattern and len(layout)<2:
        return
    saved = c.execute("""select v.snapshot,v.feature,v.layout,v.pattern,s.description from place_view_features v
        join snapshots s on s.id=v.snapshot where v.fact=? order by v.last_seen,v.snapshot""",
        (fact,)).fetchall()
    for item in saved:
        if len(layout)>=2 and len(json.loads(item['layout']))>=2:
            same_view = _layout_matches(set(layout), item['layout'])
        else:
            same_view = same_view_pattern(pattern, item['pattern'])
        if same_view and _same_detail(item['description'], item['feature'], features):
            c.execute('update place_view_features set last_seen=max(last_seen,?) where fact=? and snapshot=?',
                      (row['captured'],fact,item['snapshot']))
            return
    feature = features[0]
    key = feature_key(feature,row['description'])
    if not key:
        return
    c.execute('insert or ignore into place_view_features values(?,?,?,?,?,?,?)',
              (fact,row['id'],feature,key,json.dumps(layout),pattern,row['captured']))
    _retain_original(c, subject, fact, row, config)
    if len(saved)>=limit:
        c.execute('delete from place_view_features where fact=? and snapshot=?',(fact,saved[0]['snapshot']))


def clear_reference(data):
    from PIL import Image, ImageFilter, ImageStat

    with Image.open(BytesIO(data)) as image:
        gray = image.convert('L')
    gray.thumbnail((256,256))
    w, h = gray.size
    if min(w,h) < 16:
        return False
    # Clear fixed boundaries have a measurable second derivative even when
    # most of the room is a plain wall. Exclude the convolution border.
    edges = gray.filter(ImageFilter.Kernel((3,3),(0,-1,0,-1,4,-1,0,-1,0),scale=1,offset=128))
    return ImageStat.Stat(edges.crop((1,1,w-1,h-1))).stddev[0] >= 2


def _retain_original(c, subject, fact, row, config):
    place = c.execute('select place_id,place from active_place_facts where fact_order=? and subject=?',
                      (fact, subject)).fetchone()
    asset = c.execute('select a.size,a.data from frames f join assets a on a.id=f.source_asset '
                      'where f.id=? and f.asset=f.source_asset', (row['frame'],)).fetchone()
    if not place or not asset or not clear_reference(asset['data']):
        return
    prefix = '@room:' + place['place_id'] + ':'
    saved = c.execute("""select v.signature, f.source_asset from place_views v join frames f on f.id=v.frame
        where v.subject=? and substr(v.signature,1,?)=? order by f.captured""", (subject,len(prefix),prefix)).fetchall()
    pattern = view_pattern(c, row['asset'])
    if any(old['source_asset'] == row['asset'] or same_view_pattern(pattern, view_pattern(c, old['source_asset']))
           for old in saved):
        return
    used = c.execute('select coalesce(sum(size),0) from assets where id in (select asset from visual_views)').fetchone()[0]
    if used + asset[0] > config.memory_bytes:
        return
    if len(saved) >= min(4, config.field_capacity):
        oldest = saved[0]
        c.execute("""delete from visual_views where subject=? and target=? and frame in
            (select frame from place_views where subject=? and signature=?)""",
            (subject, prefix, subject, oldest['signature']))
        c.execute('delete from place_views where subject=? and signature=?', (subject, oldest['signature']))
    c.execute('insert or ignore into visual_views values(?,?,?,?,?)', (subject,row['frame'],prefix,'null',row['asset']))
    c.execute('insert or ignore into place_views values(?,?,?,?)', (subject,place['place'],prefix+row['asset'],row['frame']))


def learn_current_view(c, subject, snapshot, config):
    row = c.execute(_VIEW+' and s.id=?',(subject,snapshot)).fetchone()
    if not row or row['relation']!='same' or not row['comparison'] or row['comparison']==row['frame']:
        return
    name = _last_name(c,subject,row)
    if not name or not name['feature_snapshot'] or name['frame']==row['frame']:
        return
    last = c.execute('select max(last_seen) from place_view_features where fact=? and last_seen<?',
                     (name['fact_order'],row['captured'])).fetchone()[0]
    since = max(name['captured'],last or name['captured'])
    if _continuous(c,row['field_stream'],since,row['captured'],config.recent_scene_seconds):
        _remember(c,subject,name['fact_order'],row,config)


def learn_preceding_views(c, subject, frame, config):
    """The name may arrive after the camera has already observed several sides of the room."""
    anchor = c.execute(_VIEW+' and f.id=? order by s.completed desc limit 1',(subject,frame)).fetchone()
    if not anchor or anchor['relation']!='same' or not anchor['comparison'] or anchor['comparison']==frame:
        return
    name = _last_name(c,subject,anchor)
    if not name or not name['feature_snapshot'] or name['frame']!=frame:
        return
    picked = c.execute('select members,witness_start from field_selections where frame=?',(frame,)).fetchone()
    if not picked:
        return
    members = json.loads(picked['members'])
    if picked['witness_start'] is not None:
        # The optical comparison sheet can already have turned to another wall.
        # Include earlier viewpoints that belong to this witnessed place.
        members.extend(v[0] for v in c.execute('''select frame from field_selections
            where stream=? and witness_start=? and captured<? order by captured desc,seq desc limit ?''',
            (anchor['field_stream'],picked['witness_start'],anchor['captured'],config.field_capacity)))
    for row in c.execute(_VIEW+""" and f.field_stream=? and f.id in (select value from json_each(?))
            and f.captured<? order by s.captured desc""",(subject,anchor['field_stream'],json.dumps(members),anchor['captured'])):
        if _continuous(c,anchor['field_stream'],row['captured'],anchor['captured'],config.recent_scene_seconds):
            earlier_name = _last_name(c,subject,row)
            if not earlier_name or earlier_name['place_id']==name['place_id']:
                _remember(c,subject,name['fact_order'],row,config)
