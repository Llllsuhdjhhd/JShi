"""Read the frozen scene as text for JEV, independently of background image processing."""
from time import time

from .contact_sheet import frame_context, sample_time
from .store import image_current


BRIEF_HEADINGS = {'scene': '本帧所见', 'change': '相较旧场的新观察', 'same': '相同采样图核对'}


def current_sample_material(field):
    """For a delayed review, present observations of the new sample only."""
    current = {k:field[k] for k in ('最新采样时间','最新采样距今秒数','最新本地检测') if k in field}
    if (field.get('背景依据') or {}).get('范围') == '包含本次最新采样':
        for key in (*BRIEF_HEADINGS.values(),'快看结果','背景依据'):
            if key in field:
                current[key] = field[key]
    for key in ('场内代表图','尚未入场的新图'):
        rows = [r for r in field.get(key,()) if r.get('距本次最新采样秒数') == 0]
        if rows:
            current[key] = rows
    return current


def has_current_observation(field):
    """Whether the frozen field offers something observed at the latest sample."""
    if not field:
        return False
    if field.get('最新本地检测'):
        return True
    cue = field.get('待判断的视觉线索') or {}
    if cue.get('引用') == 'V0' and (cue.get('观察') or cue.get('线索')):
        return True
    if any(field.get(heading) for heading in BRIEF_HEADINGS.values()):
        return True
    if field.get('快看结果') and (field.get('背景依据') or {}).get('范围') == '包含本次最新采样':
        return True
    for group in ('尚未入场的新图', '场内代表图'):
        for row in field.get(group, ()):
            if row.get('距本次最新采样秒数') != 0:
                continue
            description = row.get('本帧背景')
            if (row.get('人物') or '检出' in (row.get('本地检测线索') or '')
                    or description and description not in ('已有独立描述，本次未提供摘录', '尚无本帧独立描述')):
                return True
    return False


def has_current_face_history(snapshot):
    field = snapshot.get('visual_field')
    if field:
        return any(person.get('过往面孔记录')
                   for group in ('场内代表图','尚未入场的新图') for frame in field.get(group, ())
                   if frame.get('距本次最新采样秒数') == 0 for person in frame.get('人物', ()))
    observation = snapshot.get('environment')
    if not isinstance(observation, dict) or not observation.get('frame'):
        return False
    from .evidence import frame_faces, previous_face_observation
    faces = frame_faces(observation.get('analysis', ()), observation['frame'], observation.get('captured'))
    return any(previous_face_observation(face) for face in faces)


def _entry(row, label, cutoff, include_familiarity):
    item = {'图':label, **frame_context(row, description_limit=160),
            '距本次最新采样秒数':round(cutoff-row['captured'], 1)}
    if include_familiarity:
        for material, person in zip(item.get('人物', ()), row.get('people', ())):
            if person.get('prior_face_observation'):
                material['过往面孔记录'] = person['prior_face_observation']
    if include_familiarity and row.get('familiarity'):
        item['空间熟悉感'] = row['familiarity']
    if row.get('status'):
        item['处理状态'] = {'observing':'正在独立看图', 'queued':'等待独立看图'}.get(row['status'], '已采样')
    if row.get('observer_motion'):
        item['观察点'] = row['observer_motion']
        if row.get('observer_basis'):
            item['观察点依据'] = row['observer_basis']
    return item


def jev_field(vision, subject, anchor, *, label=None, include_familiarity=True):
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
    if vision.config.five_frame:
        from .five_frame import Sample, frame_time, sample_material
        material['最新采样时间'] = frame_time(cutoff)
        try:
            rows = store.evidence(anchor, subject)
        except KeyError:
            return {}, []
        if rows:
            material['最新本地检测'] = sample_material(Sample(anchor, cutoff, rows), store.known_visual_names())
        if worker := getattr(vision,'people',None):
            info = store.frame(anchor, subject)
            if people := worker.snapshot(subject, info['source'], info['capture_id'], cutoff, read_frame=anchor):
                names = store.known_visual_names()
                values = []
                for person in people['result'][:8]:
                    label = {'confirmed':'已确认','candidate':'候选','familiar':'熟悉但未认准',
                             'unknown':'未知','conflict':'冲突'}[person['identity_status']]
                    item = {'轨迹':f"T{person['track']}", '人体框':[round(v*100) for v in person['box']],
                            '在场':'现在在场' if person['presence']=='present' else '暂未看见',
                            '距末帧最后所见秒数':round(cutoff-person['last_seen'], 1), '身份状态':label}
                    if name := names.get(person['object_id']):
                        item['称呼' if label == '已确认' else '人物候选'] = name
                    if len(person['identity_evidence']) > 1:
                        item['独立直接比对次数'] = len(person['identity_evidence'])
                    values.append(item)
                material['最新人物轨迹'] = values
                if '最新本地检测' in material:
                    material['最新本地检测'].pop('人脸', None)
                    material['最新本地检测'].pop('人脸状态', None)
                    material['最新本地检测'].pop('YOLO人体', None)
    brief = store.jev_background(subject, anchor)
    def superseded(observation):
        return any(observation['captured'] <= at and term in observation['text']
                   for at, term in field.get('corrected_terms', ()))

    if brief and superseded(brief):
        brief = None
    if brief:
        current = brief['frame'] == anchor
        heading = BRIEF_HEADINGS.get(brief['kind'], '快看结果') if current else '较早采样的快看结果'
        material[heading] = brief['text'][:vision.config.brief_text_chars]
        if brief['kind'] in ('change', 'same'):
            slow_fresh = not boundary or (cutoff - boundary['captured']) <= 180.0
            if field['description'] and slow_fresh:
                material['慢看结果'] = field['description'][:vision.config.field_text_chars]
            if (prior := brief.get('prior')) and not superseded(prior):
                material['此前的视觉观察'] = {'采样时间':sample_time(prior['captured']), '描述':prior['text']}
        material['背景依据'] = {'来源':'相同采样图核对' if brief['kind'] == 'same' else '快看', '起始采样时间':sample_time(brief['since']),
                             '截止采样时间':sample_time(brief['captured']), '实际采用采样数':len(brief['frames']),
                             '距本次最新采样秒数':round(cutoff-brief['captured'],1),
                             '范围':'包含本次最新采样' if current else '截至较早采样'}
        if vision.config.five_frame and len(brief['frames']) == 5:
            material['背景依据']['来源'] = '千问五帧综合'
            material['背景依据']['起始采样时间'] = frame_time(brief['since'])
            material['背景依据']['截止采样时间'] = frame_time(brief['captured'])
        if brief['timing']:
            material['背景依据']['该次看图的时间依据'] = brief['timing']
    elif field['description']:
        material['慢看结果'] = field['description'][:vision.config.field_text_chars]
        material['背景依据'] = {'来源':'慢看结果，快看尚不可用',
                             '截止采样时间':sample_time(boundary['captured']) if boundary else '未知'}
    else:
        material['背景依据'] = {'来源':'仅有采样记录及本地线索，快看尚不可用'}

    if boundary:
        ref = next(((f'场图{i}',row) for i,row in enumerate(history,1) if row['frame']==boundary['frame']), None)
        name, row = ref or ('最近入场图', {})
        progress['最近入场图'] = name
        # Reuse the writer's account for earlier material. If it lags or the
        # current sample has its own description, keep that description separately.
        if (not brief or boundary['frame'] == anchor or row.get('people') or boundary['captured'] > brief['captured'] or
                boundary['captured'] == brief['captured'] and boundary['frame'] not in brief['frames']):
            material['场内代表图'] = [_entry({**row, **boundary}, name, cutoff, include_familiarity)]

    updates = []
    for i,row in enumerate(pending,1):
        # Simultaneous acquisitions can be distinct. Only the cached frame's
        # original membership can settle coverage when their clocks coincide.
        if brief and row['frame'] != anchor and row['frame'] in brief['frames']:
            continue
        updates.append(_entry(row,f'新图{i}',cutoff, include_familiarity))
    if updates:
        material['尚未入场的新图'] = updates
    progress['本次列出待入场数'] = len(updates)
    return material, []
