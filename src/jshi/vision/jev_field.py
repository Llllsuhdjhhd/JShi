"""Read the frozen scene as text for JEV, independently of background image processing."""
from time import time

from .contact_sheet import frame_context, sample_time
from .store import image_current


def _entry(row, label, cutoff):
    item = {'图':label, **frame_context(row, description_limit=160),
            '距本次最新采样秒数':round(cutoff-row['captured'], 1)}
    if row.get('status'):
        item['处理状态'] = {'observing':'正在独立看图', 'queued':'等待独立看图'}.get(row['status'], '已采样')
    if row.get('observer_motion'):
        item['观察点'] = row['observer_motion']
        if row.get('observer_basis'):
            item['观察点依据'] = row['observer_basis']
    return item


def jev_field(vision, subject, anchor, *, label=None):
    """Return text and an empty attachment list, including for legacy image preferences."""
    if not anchor:
        return {}, []
    store = vision.store
    field = store.recent_field(subject, anchor_frame=anchor, label=label)
    cutoff, boundary = field['as_of'], field['formed_through']
    if not image_current({'captured':cutoff}, time()) or not (boundary or field['pending']):
        return {}, []

    history, pending = field['frames'], field['pending']
    progress = {'最近入场采样时间':sample_time(boundary['captured']) if boundary else '尚无已入场图',
                '场内代表图数':len(history), '待入场总数':field['pending_total'], '本次列出待入场数':0}
    material = {'最新采样时间':sample_time(cutoff), '最新采样距今秒数':round(time()-cutoff,1), '场整理进度':progress}
    brief = store.jev_background(subject, anchor)
    if brief:
        material['场的描述'] = brief['text'][:vision.config.brief_text_chars]
        material['背景依据'] = {'来源':'快速视觉归纳', '起始采样时间':sample_time(brief['since']),
                             '截止采样时间':sample_time(brief['captured']), '实际采用采样数':len(brief['frames']),
                             '距本次最新采样秒数':round(cutoff-brief['captured'],1),
                             '范围':'包含本次最新采样' if brief['frame'] == anchor else '截至较早采样'}
    elif field['description']:
        material['场的描述'] = field['description'][:vision.config.field_text_chars]
        material['背景依据'] = {'来源':'已整理场的文字，快速视觉归纳尚不可用',
                             '截止采样时间':sample_time(boundary['captured']) if boundary else '未知'}
    else:
        material['背景依据'] = {'来源':'仅有采样记录及本地线索，快速视觉归纳尚不可用'}

    if boundary:
        ref = next(((f'场图{i}',row) for i,row in enumerate(history,1) if row['frame']==boundary['frame']), None)
        name, row = ref or ('最近入场图', {})
        progress['最近入场图'] = name
        # Reuse the writer's account for earlier material. If it lags or the
        # current sample has its own description, keep that description separately.
        if (not brief or boundary['frame'] == anchor or boundary['captured'] > brief['captured'] or
                boundary['captured'] == brief['captured'] and boundary['frame'] not in brief['frames']):
            material['场内代表图'] = [_entry({**row, **boundary}, name, cutoff)]

    updates = []
    for i,row in enumerate(pending,1):
        # Simultaneous acquisitions can be distinct. Only the cached frame's
        # original membership can settle coverage when their clocks coincide.
        if brief and row['frame'] != anchor and (row['captured'] < brief['captured'] or
                row['captured'] == brief['captured'] and row['frame'] in brief['frames']):
            continue
        updates.append(_entry(row,f'新图{i}',cutoff))
    if updates:
        material['尚未入场的新图'] = updates
    progress['本次列出待入场数'] = len(updates)
    return material, []
