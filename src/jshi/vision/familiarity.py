"""Weak visual familiarity across captures, independent of named places and people."""
import json
from statistics import pstdev

from .scene import _layout_matches, detail_overlap, detail_terms, layout_signature, view_pattern, visual_details


def _details(text):
    return [(clause, detail_terms(clause)) for clause in visual_details(text)]


def _similar_surroundings(current, previous):
    if not current or not previous or len(current) != len(previous):
        return False
    # Compare the periphery of the view, not the face a front-facing camera commonly centers.
    for start in (0,9):
        indices = [3*(12*y + x) + ch for y in range(12) for x in range(start,start+3) for ch in range(3)]
        a = bytes(current[i] for i in indices)
        b = bytes(previous[i] for i in indices)
        if min(max(pstdev(side[ch::3]) for ch in range(3)) for side in (a,b)) < 24:
            return False
        if sum(abs(x-y) for x,y in zip(a,b)) / len(a) > 12:
            return False
    return True


def match_previous_view(c, subject, frame, description, detections, described_at, field=None):
    """Compare bounded retained independent observations once when the current description completes."""
    current = c.execute('select asset,capture_id,captured,source,field_stream from frames where subject=? and id=?',
                        (subject,frame)).fetchone()
    if (not current or not current['capture_id'] or current['source'] == 'photo'
            or described_at is not None and described_at != current['captured']):
        return None
    dedicated = (field or {}).get('spatial_observation')
    clauses = _details(dedicated if isinstance(dedicated,str) else description)
    if not clauses:
        return None
    cells = set(layout_signature(detections))
    prior = c.execute("""select s.id,s.description,s.detections,s.witnessed_place,f.asset from snapshots s
        join frames f on f.id=s.frame and f.subject=s.subject
        where s.subject=? and s.captured<(select min(captured) from frames where field_stream=?)
          and f.capture_id!='' and f.capture_id!=? and f.source!='photo'
          and s.frame=s.description_frame and s.described_at=s.captured and s.model not in ('','local')
          and s.reason not in ('observation_result','recall_image','main_image','sample','local_detection')
        order by s.captured desc limit 48""", (subject,current['field_stream'],current['capture_id']))
    pattern = None
    def pixels():
        nonlocal pattern
        if pattern is None:
            pattern = view_pattern(c,current['asset']) or b''
        return pattern

    # A durable observation keeps a small peripheral signature after the original
    # photos expire. Different places satisfying the same evidence stay ambiguous.
    terms = {term for _, words in clauses for term in words}
    stored = c.execute("""with matches as (select snapshot from witnessed_place_terms
            where subject=? and term in (select value from json_each(?)) group by snapshot having count(*)>=3)
        select v.*, coalesce((select named from witnessed_place_names n where
            n.subject=v.subject and n.visit=v.visit and n.at<? order by at desc limit 1),v.visit) as place_key
        from matches m join witnessed_place_views v on v.subject=? and v.snapshot=m.snapshot
        where v.capture!=? and v.seen<? order by v.seen desc limit 65""",
        (subject,json.dumps(sorted(terms)),current['captured'],subject,current['capture_id'],current['captured'])).fetchall()
    matched = None
    for row in stored:
        result = _visual_match(clauses,cells,_details(row['description']),set(json.loads(row['layout'])))
        if not result or not _similar_surroundings(pixels(),row['pattern']):
            continue
        if matched and matched['place_key']!=row['place_key']:
            return None
        if not matched:
            matched = {**result,'snapshot':row['snapshot'],'place_key':row['place_key']}
    if matched:
        if len(stored)>64:
            matched.pop('place_key',None)
        return matched
    comparisons = 0
    fallback = None
    keys = set()
    truncated = False
    for row in prior:
        layout = set(layout_signature(json.loads(row['detections'] or '[]')))
        result = _visual_match(clauses,cells,_details(row['description']),layout)
        if not result:
            continue
        if comparisons>=3 or not pixels():
            truncated = True
            break
        comparisons += 1
        if _similar_surroundings(pixels(),view_pattern(c,row['asset'])):
            if fallback is None:
                fallback = {**result,'snapshot':row['id']}
            if row['witnessed_place']:
                keys.add(row['witnessed_place'])
    if fallback and len(keys)==1 and len(stored)<=64 and not truncated:
        fallback['place_key'] = keys.pop()
    return fallback


def _visual_match(clauses, cells, old, layout):
    hits = []
    for clause, terms in clauses:
        if hits and detail_overlap(hits[0][1], terms):
            continue
        match = next((i for i, (_, earlier) in enumerate(old) if detail_overlap(earlier, terms)), None)
        if match is not None:
            hits.append((clause, terms))
            old.pop(match)
        if len(hits) == 2:
            break
    if not hits:
        return
    common = cells & layout
    corroborated = (len({cell.split('@')[0] for cell in common}) >= 2 and
                    _layout_matches(cells, json.dumps(sorted(layout))))
    if (cells and layout and not common) or (min(len(cells), len(layout)) >= 2 and not corroborated):
        return
    if not corroborated and len(hits) < 2:
        return
    basis = '画面两侧的色彩分布也相近'
    if corroborated:
        basis += '，可见设施的相对位置也相符'
    return {'feature':hits[0][0],'basis':basis}



def observation_note(encoded):
    if not encoded:
        return ''
    item = json.loads(encoded)
    return f"眼前的“{item['feature']}”与此前另一次采集的画面相似，{item['basis']}。是否同一地点待核实。"
