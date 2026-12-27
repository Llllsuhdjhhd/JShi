"""Read-only, capture-time views of the person tracker's measurements."""
import json
from collections import defaultdict

from .slow_views import WINDOW

DELIVERY_INTERVAL = 2.0


def center(box):
    return [round(50 * (box[0] + box[2])), round(50 * (box[1] + box[3]))]


def record(store, item, run, people):
    """Keep recent measurements in the vision store; publishing never consumes them."""
    samples = [
        [p['track'], p['segment_start'], p['first_position'], center(p['box']),
         p['identity_status'], p['first_frame'], p.get('object_id') if p['identity_status']=='confirmed' else None,
         bool(p.get('identity_pending')), p.get('object_id') if p['identity_status']=='candidate' else None]
        for p in people if p['presence'] == 'present'
    ]
    with store.db() as db:
        db.execute('insert or replace into person_path_samples values(?,?,?,?,?)',
                   (item.subject, item.frame, run, item.captured, json.dumps(samples)))
        db.execute('delete from person_path_samples where subject=? and captured<?',
                   (item.subject, item.captured - WINDOW))


def read(store, subject, frame, since=None):
    """Return fragments for this observation, bounded above by its own frame."""
    with store.db() as db:
        db.execute('begin')
        anchor = db.execute('select captured,field_stream from frames where subject=? and id=?',
                            (subject, frame)).fetchone()
        if not anchor:
            return None
        at = anchor['captured']
        end = db.execute('''select p.run,p.captured from person_path_samples p
                            join frames f on f.id=p.frame where p.subject=? and f.field_stream=?
                            and p.captured<=? order by p.captured desc limit 1''',
                         (subject, anchor['field_stream'], at)).fetchone()
        if not end or at-end['captured'] > WINDOW:
            return None
        rows = db.execute('''select frame,captured,samples from person_path_samples
                             where subject=? and run=? and captured between ? and ? order by captured''',
                          (subject, end['run'], at-WINDOW, end['captured'])).fetchall()
    if not rows:
        return None
    visible = set()
    paths = defaultdict(list)
    cutoff = max(at-WINDOW, since if since is not None else end['captured']-DELIVERY_INTERVAL)
    for r in rows:
        visible = set()
        for sample in json.loads(r['samples']):
            track, start, origin, point, status, first_frame = sample[:6]
            owner = sample[6] if len(sample) > 6 else None
            pending = len(sample) > 7 and sample[7]
            candidate = sample[8] if len(sample) > 8 and status == 'candidate' else None
            key = (track, start)
            visible.add(key)
            paths[key].append((r['captured'], r['frame'], point, origin, status, first_frame, owner, pending, candidate))
    descriptions, refs, segments = [], [], []
    for (track, start), points in paths.items():
        last = points[-1]
        if last[0] < cutoff and (track, start) not in visible:
            continue
        # Preserve the start and an intermediate turn furthest from the start/end line.
        origin, finish = points[0][3], last[2]
        def deviation(sample):
            p = sample[2]
            dx, dy = finish[0]-origin[0], finish[1]-origin[1]
            ratio = max(0, min(1, ((p[0]-origin[0])*dx+(p[1]-origin[1])*dy) / max(1, dx*dx+dy*dy)))
            return (p[0]-origin[0]-ratio*dx)**2 + (p[1]-origin[1]-ratio*dy)**2
        turn = max(points, key=deviation)
        route = [origin]
        if deviation(turn) >= 25:
            route.append(turn[2])
            refs.append(turn[1])
        if finish != route[-1]:
            route.append(finish)
        refs.extend((points[0][5], last[1]))
        # Only bind the interval actually covered by this observation; a long-lived
        # track's original starting point remains available in the descriptive path.
        covered = [p for p in points if cutoff <= p[0] <= at]
        if covered:
            middle = max(covered, key=deviation)
            samples = [covered[0], middle, covered[-1]] if deviation(middle) >= 25 else [covered[0], covered[-1]]
            owners = {p[6] for p in covered if p[6]}
            # A segment often includes the preceding delivery. A fresh
            # downgrade must supersede that delivery's positive measurement.
            conflict = len(owners)>1 or any(p[4]=='conflict' for p in covered)
            pending = last[7] or last[4] == 'candidate'
            candidate = last[8] if not conflict and last[0] == at and (not owners or last[8] in owners) else None
            segments.append({'run':end['run'], 'track':track, 'start':start, 'from':covered[0][0],
                             'to':covered[-1][0], 'points':[p[2] for p in samples],
                             'frames':list(dict.fromkeys(p[1] for p in samples)),
                             'confirmed_owner':last[6] if last[4]=='confirmed' and len(owners)==1 and not pending else None,
                             **({'identity_pending':True} if pending else {}),
                             **({'candidate_owner':candidate} if candidate else {}),
                             'conflict':conflict})
        def region(point):
            x, y = point
            horizontal = '左侧' if x < 34 else '右侧' if x > 66 else '中部'
            return horizontal + ('偏上' if y < 34 else '偏下' if y > 66 else '')
        regions = [region(p) for p in route]
        direction = '→'.join(v for i,v in enumerate(regions) if i == 0 or v != regions[i-1])
        path = '→'.join(f'({x},{y})' for x,y in route)
        state = '取样时可见' if (track,start) in visible else '末见后未跟到'
        if last[4] == 'conflict':
            state += '，前后归属待核'
        descriptions.append(f'T{track} {start-at:+.1f}至{last[0]-at:+.1f}秒 {direction} {path} {state}')
    refs.append(rows[-1]['frame'])
    return {'text':'轨迹（相对观察末刻，画面中心百分比）：' + ('；'.join(descriptions) or '未检出可见人体') +
                   f'。测量截至{end["captured"]-at:+.1f}秒。',
            'evidence':list(dict.fromkeys(refs)), 'captured':end['captured'], 'segments':segments}


def compact_summary(store, subject, frame, since=None):
    """Concise human-readable trajectory & crossing summary for multimodal observers."""
    data = read(store, subject, frame, since=since)
    if not data or not data.get('segments'):
        return ''
    names = store.known_visual_names()
    at = data['captured']
    def side(point):
        x = point[0]
        return '左侧' if x < 34 else '右侧' if x > 66 else '中部'
    lines = []
    for seg in data['segments'][:6]:
        dirs = [side(p) for p in seg['points']]
        move = '→'.join(v for i, v in enumerate(dirs) if i == 0 or v != dirs[i - 1])
        owner = names.get(seg['confirmed_owner'], '') if seg.get('confirmed_owner') else ''
        who = f"已确认:{owner}" if owner else ('发生交叉待核' if seg.get('conflict') else '身份未知')
        if not owner and not seg.get('conflict') and (candidate := names.get(seg.get('candidate_owner'))):
            who = f"候选:{candidate}"
        note = '，发生交叉归属待核' if seg.get('conflict') and owner else ''
        lines.append(f"T{seg['track']}({seg['from']-at:+.1f}至{seg['to']-at:+.1f}秒 {move} {who}{note})")
    return '；'.join(lines)
