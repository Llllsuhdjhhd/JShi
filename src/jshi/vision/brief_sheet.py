"""Bounded visual inputs for the background writer. JEV only consumes its text."""
from .contact_sheet import contact_sheet, frame_context, sample_time, SHEET_SIZE
from .scene import encoded_view

MAX_BRIEF_BYTES = 256 * 1024
OLD_SIDE = 144
RECENT_SIDE = 384


def _load(store, subject, priority, limit):
    chosen = []
    for index, row in priority:
        try:
            pixels = store.image(row['frame'], subject)
        except KeyError:
            continue
        chosen.append((index, row, pixels))
        if len(chosen) == limit:
            break
    return sorted(chosen, key=lambda item: item[0])


def _render(samples, *, recent, cutoff, budget):
    """Shrink the page first. If it still cannot fit, preserve the latest sample."""
    if budget <= 0:
        return None
    samples = list(samples)
    while samples:
        tiles = [(pixels, round(cutoff-row['captured'], 1)) for _,row,pixels in samples]
        clocks = [sample_time(row['captured'])[11:19] or '?' for _,row,_ in samples]
        side = RECENT_SIDE if recent else OLD_SIDE
        while True:
            picture = (encoded_view(tiles[0][0], side=side) if len(tiles)==1 else
                       contact_sheet(tiles, side=side, captions=clocks))
            if len(picture) <= budget:
                return picture, samples
            if side <= 96:
                break
            side = max(96, side//2)
        if recent:
            samples.pop(0)
        else:
            samples.remove(max(samples, key=lambda item: item[1]['retention_rank']))
    return None


def prepare_brief_inputs(store, subject, field, anchor_frame=None, *, max_bytes=None):
    """Return the writer's public legend and JPEG pages with host-only original references."""
    history, pending = field['frames'], field['pending']
    cutoff = field['as_of']
    if cutoff is None or not (history or pending):
        return {}, []
    latest = pending[-1] if pending else history[-1]
    if anchor_frame is not None and anchor_frame != latest['frame']:
        return {}, []
    total_budget = min(store.config.max_image_bytes, MAX_BRIEF_BYTES)
    if max_bytes is not None:
        total_budget = min(total_budget, max(0, max_bytes))
    if not total_budget:
        return {}, []
    boundary = field['formed_through']
    candidates = pending or [latest]
    if not pending and boundary and boundary['frame'] == latest['frame']:
        candidates = [{**latest, **boundary}]
    newest_first = sorted(enumerate(candidates),
        key=lambda item: (item[1]['frame']==latest['frame'], item[1].get('status')=='observing', item[0]), reverse=True)
    recent = _load(store, subject, newest_first, min(3,store.config.field_capacity))
    if not recent or recent[-1][1]['frame'] != latest['frame']:
        return {}, []
    current_page = _render(recent, recent=True, cutoff=cutoff, budget=total_budget)
    if not current_page:
        return {}, []
    current_pixels, current_samples = current_page
    old_limit = min(SHEET_SIZE, store.config.field_capacity-len(current_samples))
    old_page = None
    if old_limit:
        old_candidates = [(i,row) for i,row in enumerate(history) if row['frame'] != latest['frame']]
        old = _load(store, subject, sorted(old_candidates,key=lambda item:item[1]['retention_rank']), old_limit)
        old_page = _render(old, recent=False, cutoff=cutoff, budget=total_budget-len(current_pixels))

    context = {'最新采样时间':sample_time(cutoff),
               '场整理至采样时间':sample_time(boundary['captured']) if boundary else '尚无已入场图',
               '场内代表图数':len(history), '待入场总数':field['pending_total'],
               '读图顺序':'各页按下列顺序；每页从左到右、从上到下，按采样先后排列。同一时刻按采集顺序排列。',
               '图页':[]}
    if field['description']:
        context['场的描述'] = field['description']
    images = []
    for name, page in [('旧场代表图', old_page), ('最新采样图', current_page)]:
        if not page:
            continue
        picture, samples = page
        rows, refs = [], []
        for cell, (_, row, _) in enumerate(samples, 1):
            entry = {'格号':cell, **frame_context(row), '距最新采样秒数':round(cutoff-row['captured'],1)}
            if row.get('observer_motion'):
                entry['观察点'] = row['observer_motion']
                if row.get('observer_basis'):
                    entry['观察点依据'] = row['observer_basis']
            entry['处理状态'] = {'queued':'等待独立看图','observing':'正在独立看图',
                               'sampled':'已采样，尚无独立描述'}.get(row.get('status'), '已入场')
            rows.append(entry)
            refs.append({'frame':row['frame'], 'captured':row['captured'], 'cell':cell})
        context['图页'].append({'附件':name, '张数':len(rows), '逐格':rows})
        images.append({'label':name, 'image':picture, 'source_frames':refs})
    context['附件数'] = len(images)
    return context, images
