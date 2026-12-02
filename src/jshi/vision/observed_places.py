"""Compact landmarks for a continuously witnessed place, including places without names."""
import json

from .scene import detail_terms, layout_signature, new_place_id, spatial_observation, view_pattern, visual_details


def scene_at(c, subject, frame, *, witness=False):
    """The same spatial boundary as live_spatial_scope, limited to what had happened by this frame."""
    column = 'witness_start' if witness else 'place_start'
    row = c.execute(f"""select f.field_stream, coalesce(fs.{column},max(fs.start_seq, coalesce((
            select max(v.rowid) from frames v join snapshots s on s.frame=v.id
            where v.field_stream=f.field_stream and v.rowid between fs.start_seq and f.rowid
            and s.description_frame=v.id and s.model not in ('','local')
            and json_extract(s.field_record,'$.scene_relation') in ('new','uncertain')), 0))) as boundary
        from frames f join field_selections fs on fs.frame=(select s.frame from field_selections s
            where s.stream=f.field_stream and (s.captured,s.seq)<=(f.captured,f.rowid)
            order by s.captured desc,s.seq desc limit 1)
        where f.subject=? and f.id=? and f.source!='photo' and f.capture_id!='' and f.sample_ready=1""",
        (subject, frame)).fetchone()
    if row:
        return tuple(row)


def visit_key(subject, scene):
    return new_place_id(subject, '未命名地点', list(scene))


def remember(c, subject, snapshot, config):
    row = c.execute("""select s.*,f.asset,f.capture_id from snapshots s join frames f on f.id=s.frame
        where s.id=? and s.subject=?""",(snapshot,subject)).fetchone()
    field = json.loads(row['field_record'] or '{}')
    description = spatial_observation({**row, 'field':field})
    relation = field.get('place_relation', field.get('scene_relation') if row['change_degree']!='high' else None)
    if not description or relation!='same':
        return
    frame = row['frame']
    scene = scene_at(c,subject,frame,witness=True)
    previous = field.get('previous_frame')
    if not scene or not previous or previous==frame or scene_at(c,subject,previous,witness=True)!=scene:
        return
    if not c.execute('select 1 from frames where id=? and captured>=? and captured<?',
                     (previous,row['captured']-config.recent_scene_seconds,row['captured'])).fetchone():
        return
    earlier = c.execute("""select s.*,f.asset from snapshots s join frames f on f.id=s.frame
        join field_selections fs on fs.frame=f.id
        where s.subject=? and f.field_stream=? and f.rowid>=? and s.captured>=?
        and (fs.witness_start is null or fs.witness_start=?)
        and (f.id=? or coalesce(json_extract(s.field_record,'$.place_relation'),'same')!='unknown')
        and s.frame=s.description_frame and s.captured=s.described_at and s.model not in ('','local')
        and s.reason not in ('observation_result','recall_image','main_image','sample','local_detection')
        and s.captured<? order by s.captured desc limit 1""",
        (subject,*scene,row['captured']-config.recent_scene_seconds,scene[1],previous,row['captured'])).fetchone()
    if not earlier:
        return
    first_text = spatial_observation({**earlier, 'field':json.loads(earlier['field_record'] or '{}')})
    if not first_text:
        return
    key = visit_key(subject,scene)
    c.execute("update snapshots set witnessed_place=? where id=?", (key,snapshot))
    for view, text in ((earlier,first_text),(row,description)):
        if c.execute('select 1 from witnessed_place_views where subject=? and visit=? and snapshot=?',
                     (subject,key,view['id'])).fetchone():
            continue
        pattern = view_pattern(c,view['asset'])
        cells = json.dumps(layout_signature(json.loads(view['detections'])))
        saved = c.execute('select pattern from witnessed_place_views where subject=? and visit=? and description=? and layout=?',
                          (subject,key,text,cells))
        if any(_near_duplicate(pattern, old[0]) for old in saved):
            continue
        c.execute('insert into witnessed_place_views values(?,?,?,?,?,?,?,?)',
                  (subject,key,row['capture_id'],view['id'],view['captured'],text,cells,pattern))
        terms = {term for clause in visual_details(text) for term in detail_terms(clause)}
        c.executemany('insert or ignore into witnessed_place_terms values(?,?,?)',
                      ((subject,term,view['id']) for term in terms))
    # Keep the first view and the newest distinct viewpoints. No camera photos are pinned.
    c.execute("""delete from witnessed_place_views where subject=? and visit=? and snapshot not in (
        select snapshot from witnessed_place_views where subject=? and visit=? order by seen,snapshot limit 1)
        and snapshot not in (select snapshot from (select snapshot,seen,row_number() over
        (partition by description order by seen desc,snapshot desc) as example from witnessed_place_views
        where subject=? and visit=?) order by example,seen desc,snapshot desc limit ?)""", (subject,key,subject,key,subject,key,max(1,config.field_capacity-1)))


def _near_duplicate(pattern, earlier):
    # Retain views whose peripheral pixels differ even if the caption repeats.
    if pattern is None or earlier is None:
        return pattern is earlier
    pixels = [3*(y*12+x)+ch for y in range(12) for x in (0,1,2,9,10,11) for ch in range(3)]
    return sum(abs(pattern[i]-earlier[i]) for i in pixels) <= len(pixels)*2


def link_name(c, subject, frame, key):
    scene = scene_at(c,subject,frame,witness=True)
    if scene:
        at = c.execute('select captured from frames where id=?',(frame,)).fetchone()[0]
        c.execute('insert or replace into witnessed_place_names values(?,?,?,?)',
                  (subject,visit_key(subject,scene),at,key))
