"""The ordered pictures actually admitted to a slow camera observation."""
import json
from uuid import uuid4

from .field import _labels, _local_cues, _member_rows
from .scene import encoded_view

WINDOW_SECONDS = 90
CAPACITY = 12


def prepare_window(store, subject, anchor, current):
    """Read the last committed group. Publication commits the next group and its choice together."""
    captured, stream = current['captured'], current['field_stream']
    names = store.known_visual_names()
    with store.db() as conn:
        conn.execute('begin')
        rows = conn.execute("""select frame,captured,video,evict from slow_views
            where subject=? and stream=? and captured>=? order by captured,rowid""",
            (subject, stream, captured - WINDOW_SECONDS)).fetchall()
        if rows and rows[-1]['captured'] > captured:
            return []
        history = [row for row in rows if row['frame'] != anchor and row['captured'] < captured]
        if len(history) == CAPACITY:
            history = [row for row in history if not row['evict']]
        frames = [row['frame'] for row in history if row['video'] is None] + [anchor]
        samples = {row['frame']: row for row in _member_rows(conn, subject, frames)}
        aliases = {}
        views = []
        for entry in [*history, {'frame': anchor, 'captured': captured, 'video': None}]:
            frame = entry['frame']
            item = {'frame': frame, 'captured': entry['captured'], 'source': current['source']}
            if entry['video'] is not None:
                item.update(image=entry['video'], video=True)
            elif frame in samples:
                sample = samples[frame]
                pixels = conn.execute('select data from assets where id=?', (sample['asset'],)).fetchone()
                if not pixels:
                    continue
                item.update(image=pixels[0], description=sample['description'] or '',
                            local_cues=_local_cues(conn, sample),
                            **_labels(conn, subject, sample, names.get, aliases, store.config.face_enabled))
            else:
                continue
            views.append(item)
    if not views or views[-1]['frame'] != anchor:
        raise KeyError('慢看最新图的像素已不可用')
    if not history and not rows and current['source'] != 'photo':
        recording = store.video_window(subject, anchor)
        if recording:
            old = [{'frame': 'video-' + uuid4().hex, 'captured': at, 'source': current['source'],
                    'video': True, 'image': encoded_view(pixels, side=448)}
                   for at, pixels in recording.uniform_history(WINDOW_SECONDS, CAPACITY - 1)]
            views = old + views
    return views


def save_window(conn, subject, stream, views, candidate):
    ids = [view['frame'] for view in views]
    conn.execute('delete from slow_views where subject=? and (stream!=? or frame not in (select value from json_each(?)))',
                 (subject, stream, json.dumps(ids)))
    conn.executemany("""insert into slow_views(subject,stream,frame,captured,video,evict) values(?,?,?,?,?,?)
        on conflict(subject,frame) do update set evict=excluded.evict""",
        [(subject, stream, v['frame'], v['captured'], v['image'] if v.get('video') else None, i == candidate)
         for i, v in enumerate(views, 1)])
