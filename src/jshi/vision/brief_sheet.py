"""Build a dated reference sheet from the last formed visual field and one current view."""
from dataclasses import dataclass

from .contact import recent_presence
from .contact_sheet import contact_sheet, frame_person, sample_time, source_name
from .field import _clip, _frame_people
from .labels import frame_evidence
from .scene import encoded_view

MAX_BRIEF_BYTES = 256 * 1024
SAME_VIEW = '前后两次采样的画面相同。'


@dataclass
class BriefInputs:
    kind: str
    context: dict
    images: list
    frames: list
    since: float
    owners: set
    history_frame: str | None


def _references(store, subject, frame, scope, names, *, live_only, current_only):
    with store.db() as conn:
        conn.execute('begin')
        current = conn.execute('select id as frame, rowid as seq, * from frames where id=? and subject=?',
                               (frame, subject)).fetchone()
        if current is None:
            return None
        people = (_frame_people(frame_evidence(conn, subject, frame), current, names.get, {})
                  if store.config.face_enabled else [])
        if current_only:
            return current, people, None, None, None
        previous = history = None
        if current['source'] != 'photo':
            # A camera switch ends a stream, but its formed field can still be
            # compared as explicitly historical evidence. Standalone uploads
            # have no known exposure time and never serve as a live-camera field.
            earlier = """from frames f where f.subject=? and f.sample_ready=1 and f.source!='photo'
                and (f.captured,f.rowid)<(?,?)"""
            bounds = (subject, current['captured'], current['seq'])
            if live_only:
                earlier += ' and f.field_stream=? and f.capture_id=? and f.captured>=? and f.rowid>=?'
                bounds += (current['field_stream'], current['capture_id'],
                           current['captured'] - store.config.recent_scene_seconds, scope['start_seq'])
            latest = ' order by f.captured desc,f.rowid desc limit 1'
            previous = conn.execute('select f.* ' + earlier + latest, bounds).fetchone()
            history = conn.execute('select f.* ' + earlier + """ and f.rowid>=? and exists (
                select 1 from snapshots s where s.subject=f.subject and s.frame=f.id and s.description_frame=f.id
                and s.described_at>0 and s.model!='local' and s.reason not in
                ('recall_image','main_image','sample','local_detection','observation_result'))""" + latest,
                (*bounds, scope['start_seq'])).fetchone()
        presence = recent_presence(conn, subject, frame, store.config.sample_seconds)
        return current, people, previous, history, presence


def _excerpt(text, limit=240):
    if len(text) <= limit:
        return text
    # Keep the original time heading on each excerpt, including the middle change.
    lines = text.splitlines()
    if len(lines) == 1:
        return _clip(text, limit)
    positions = [0, len(lines)-1]
    if len(lines) > 2:
        middle = next((i for i in range(len(lines)-2, 0, -1) if '；变化：' in lines[i]), len(lines)//2)
        positions.insert(1, middle)
    separators = ['']
    for previous, current in zip(positions, positions[1:]):
        separators.append('\n' if current == previous+1 else '\n…\n')
    remaining = limit - sum(map(len, separators))
    excerpts = {}
    # Spend unused space from short observations on the longer ones.
    for count, pos in enumerate(sorted(positions, key=lambda p: len(lines[p]))):
        excerpts[pos] = _clip(lines[pos], remaining // (len(positions)-count))
        remaining -= len(excerpts[pos])
    return ''.join(sep + excerpts[pos] for sep, pos in zip(separators, positions))


def _interval(seconds):
    if seconds < 60:
        return f'{round(seconds, 1):g}秒'
    minutes = int(seconds // 60)
    if minutes < 60:
        return f'{minutes}分{int(seconds % 60)}秒'
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return (f'{days}天' if days else '') + f'{hours}小时{minutes}分'


def prepare_brief_inputs(store, subject, frame, scope, names, *, max_bytes=MAX_BRIEF_BYTES, live_only=False,
                         current_only=False):
    refs = _references(store, subject, frame, scope, names, live_only=live_only, current_only=current_only)
    if refs is None:
        return None
    current, people, previous, history, presence = refs
    captured = current['captured']
    history_frame = history['id'] if history else None
    owners = {p['object_id'] for p in people if p.get('object_id')}
    context = {'当前采样':sample_time(captured), '来源':source_name(current['source'])}
    if presence:
        context['相邻采样的人物检测变化'] = {'观察时间':sample_time(presence.captured), '所见':presence.text}
    if previous:
        gap = captured - previous['captured']
        context['距上次采样'] = _interval(gap)
        if current['field_stream'] != previous['field_stream'] or gap > 2 * store.config.sample_seconds:
            context['观察间断'] = '前后是两次独立所见，中间经过未知'
        if (current['field_stream'] == previous['field_stream'] and gap <= 2 * store.config.sample_seconds
                and previous['asset'] == previous['source_asset'] == current['asset'] == current['source_asset']):
            last = store.jev_background(subject, frame)
            if (last and last['frame'] == previous['id'] and last['history_frame'] == history_frame
                    and (last['kind'] != 'same' or last.get('prior'))):
                return BriefInputs('same', context, [], [previous['id'], frame], previous['captured'], owners, history_frame)
    if people:
        context['当前图人物线索'] = [frame_person(person, brief=True) for person in people]
    try:
        pixels = store.image(frame, subject)
    except KeyError:
        return None

    since = captured
    tiles, frames, clocks = [], [], []
    if history:
        field = store.recent_field(subject, anchor_frame=history_frame, label=names.get)
        if field['as_of'] is not None and field['label_revision'] != scope['revision']:
            return None
        text = _excerpt(field['description'])
        earliest = captured - store.config.recent_scene_seconds
        if live_only and (field['text_start'] is None or field['text_start'] < earliest):
            text = ''
        for row in field['frames']:
            if live_only and row['captured'] < earliest:
                continue
            try:
                image = store.image(row['frame'], subject)
            except KeyError:
                continue
            tiles.append((image, captured-row['captured']))
            frames.append(row['frame'])
            clocks.append(sample_time(row['captured']))
            since = min(since, row['captured'])
        if text:
            context['旧场文字（以旧场截止为准）'] = text
            if field['text_start'] is not None:
                since = min(since, field['text_start'])
            owners.update(o for o, name in names.items() if name and name in text)
        if text or tiles:
            context['旧场截止'] = sample_time(history['captured'])
            context['距旧场截止'] = _interval(captured-history['captured'])
            context['旧场来源'] = source_name(history['source'])
            if current['source'] != history['source']:
                context['取景'] = '镜头来源已切换'
            elif current['capture_id'] != history['capture_id']:
                context['取景'] = '采集已重新开始'
            elif current['field_stream'] != history['field_stream']:
                context['取景'] = '重新取得这一视角'
            if '取景' in context or captured-history['captured'] > store.config.recent_scene_seconds:
                context['观察间断'] = '前后是两次独立所见，中间经过未知'
        else:
            history_frame = None
    budget = min(store.config.max_image_bytes, MAX_BRIEF_BYTES, max_bytes)
    for side, tile_side in ((272, 88), (192, 72), (144, 64), (96, 48), (64, 32)):
        images = [{'label':'当前图（此刻的完整视野）', 'image':encoded_view(pixels, side=side)}]
        if tiles:
            sheet = contact_sheet(tiles, side=tile_side, captions=clocks, overview=True)
            images.append({'label':'旧场拼图（逐行从早到晚，每格标日期、时刻和距当前的秒数）', 'image':sheet})
        if sum(len(p['image']) for p in images) <= budget:
            return BriefInputs('change' if history_frame else 'scene', context, images, [*frames, frame],
                               since, owners, history_frame)
    return None
