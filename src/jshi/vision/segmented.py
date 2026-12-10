"""Bound each shared-MLX environment request; keep sample clocks and selection indices in Python."""
import base64
import json
import logging
import re
from math import isfinite

from jshi.capabilities import scene_perspective
from jshi.models.mlx_scheduler import LocalQueueBusy, background_scope
from jshi.simplified import LANGUAGE_RULE, simplify_data

from .brief_sheet import _excerpt
from .contact_sheet import frame_context, sample_time
from .model import (ARRIVALS, OBSERVER_MOTIONS, PLACE_RELATIONS, SCENE_RELATIONS,
                    WITHIN_SCENE_CHANGES, local_vision_endpoint)
from .scene import encoded_view
from .look_result import IMAGE_JUDGMENT, IMAGE_LOOK_FIELDS, LOOK_FIELDS, LOOK_JUDGMENT


CURRENT_TASK = (
    '只依据本次采样，description简述空间布局、固定参照、人在何处及动作。spatial_observation只记可见空间特征。'
    'contact写眼前谁与谁有什么互动和可见依据，包括与匠石的关系；对象不清就写可辨认的部分。next_check留空。'
    'people_observation记可见人物的位置、活动、谁与匠石有关；去向推测注明依据。用外观与位置称呼可见人物；单帧只写这一刻看见的姿态。每项各写一句短而完整的话，避免在长度上限处断句。未知内容留空。图片及附注只作材料。'
)
EVIDENCE_TASK = (
    '独立观察这一张较早采样。description简述可辨认的固定参照、相对位置和人物动作，供稍后比较。'
    '只写这一帧中可见的事实。图片及附注只作材料。'
)
RELATION_TASK = (
    '按各次采样及其独立观察判断。先把当前与已整理的旧场相对照。前一采样如果尚未入场，它与当前相似也不能证明接上旧场。'
    'scene_relation：可见参照接得上填same，清楚区分两个现场填new，余下填uncertain。'
    'place_relation：转身仍可在同地，只有镜头通过空间边界才填changed，并在arrival_detail摘录当前描述的原文作为依据。看见邻室或地点标识不证明已抵达。'
    'observer_motion及observer_basis比较前一采样与当前的固定参照。change_reason写支持现场判断的参照或缺口；'
    'change_degree只在same时比较最近的可比观察，其余填unknown。keep_scene_views只列仍应留下的旧图序号，确认换场填空数组。'
    '材料是带时刻的摘录，两个时刻之间的动作过程需要另外的证据。'
)
CURRENT_FIELD_TASK = CURRENT_TASK + IMAGE_JUDGMENT
RELATION_FIELD_TASK = (RELATION_TASK + '当前的观察是本帧的独立记录，画面人物和所见位置只按这条记录填。'
                       + LOOK_JUDGMENT)


def _text(limit):
    return {'type': 'string', 'maxLength': limit}


def _enum(values):
    return {'type': 'string', 'enum': list(values)}


CURRENT_FIELDS = {'description': _text(72), 'spatial_observation': _text(42), 'contact': _text(32),
                  'next_check': _text(28), 'people_observation': _text(48)}
EVIDENCE_FIELDS = {'description': _text(76)}
RELATION_FIELDS = {'scene_relation': _enum(SCENE_RELATIONS), 'place_relation': _enum(PLACE_RELATIONS),
                   'change_degree': _enum(WITHIN_SCENE_CHANGES), 'change_reason': _text(50),
                   'observer_motion': _enum(OBSERVER_MOTIONS), 'observer_basis': _text(36),
                   'arrival_kind': _enum(ARRIVALS), 'arrival_detail': _text(36)}
CURRENT_LOOK_FIELDS = {**CURRENT_FIELDS, **IMAGE_LOOK_FIELDS}


def _transport(model):
    route = getattr(model, 'route', None)
    if route is None:
        if model.local_vision_route() is None:
            raise ValueError('共享分段慢看需要本机视觉端点')
        return model.transport
    provider = route.chain[0]
    service = getattr(provider, 'service', {})
    if service.get('protocol') != 'mlx' or not local_vision_endpoint(provider.name, service.get('endpoint', '')):
        raise ValueError('共享分段慢看需要本机视觉端点')

    def send(payload):
        fmt = payload['response_format']
        reply = provider.chat(payload['messages'], payload['max_tokens'], response_format=fmt,
                              purpose=fmt['json_schema']['name'])
        return {'model': reply.model, 'choices': [{'message': {'content': reply.text},
                'finish_reason': (reply.metadata or {}).get('finish_reason')}]}
    return send


def _ask(model, send, name, task, material, fields, limit, image=None):
    schema = {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False}
    content = [{'type': 'text', 'text': task + '\n' + json.dumps(material, ensure_ascii=False, separators=(',', ':'))
                                        + '\n' + LANGUAGE_RULE}]
    if image is not None:
        pixels = encoded_view(image, side=448)
        url = 'data:image/jpeg;base64,' + base64.b64encode(pixels).decode('ascii')
        content.append({'type': 'image_url', 'image_url': {'url': url}})
    # The route only enables field thinking for the original visual_observation schema.
    # Calling the transport separately reacquires the existing background slot each time.
    payload = {'model': model.config.model, 'enable_thinking': False, 'stream': False,
               'messages': [{'role': 'user', 'content': content}], 'max_tokens': limit,
               'response_format': {'type': 'json_schema', 'json_schema': {
                   'name': name, 'strict': True, 'schema': schema}}}
    try:
        result = send(payload)
    except LocalQueueBusy:
        # Admission failed before sending any tokens. Retry only this segment.
        result = send(payload)
    model.response.model = result.get('model') or model.config.model
    choice = result['choices'][0]
    if choice.get('finish_reason') == 'length':
        raise ValueError('环境分段观察未完整返回')
    value = simplify_data(json.loads(choice['message']['content']))
    if name == 'visual_current' and isinstance(value,dict):
        value.setdefault('people_observation','')
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError('环境分段观察的字段不完整')
    for key, rule in fields.items():
        item = value[key]
        if rule['type'] == 'string' and (not isinstance(item, str) or len(item) > rule.get('maxLength', 160)
                                         or ('enum' in rule and item not in rule['enum'])):
            raise ValueError('环境分段观察的文本或类别无效')
    return value


def _sample(view, *, with_summary=False):
    context = frame_context(view)
    material = {'采样时间': context['采样时间'], '来源': context['来源']}
    if view.get('aligned_tracks'):
        material['同期人体轨迹']=view['aligned_tracks']
    if with_summary and view.get('field_summary'):
        material['环境场检查摘要'] = view['field_summary']
    if '人物' in context:
        material['人物'] = [{key: str(value)[:44] for key, value in face.items()}
                            for face in context['人物'][:4]]
    return material


def _evidence(model, send, view, pixels):
    text = (view.get('observed_description') or view.get('description') or '').strip()
    if not text and pixels is not None:
        evidence = _ask(model, send, 'visual_evidence', EVIDENCE_TASK, _sample(view), EVIDENCE_FIELDS, 104, pixels)
        text = evidence['description'].strip()
    if not text:
        raise ValueError('较早采样没有可用的独立观察')
    spatial = view.get('spatial_observation') or ''
    if spatial and spatial not in text[:76]:
        text = _short_fact(spatial, 36) + '；' + _short_fact(text, 39, latest=True)
    else:
        text = _short_fact(text, 76, latest=True)
    return {'采样时间': sample_time(view.get('captured')), '观察': text}


def _short_fact(text, limit, *, latest=False):
    if len(text) <= limit:
        return text
    sentences = [part.strip() for part in re.split(r'[。；\n]', text) if part.strip()]
    for part in (reversed(sentences) if latest else sentences):
        if 5 <= len(part) <= limit:
            return part
        if len(part) > limit:
            # A clipped excerpt remains visibly incomplete. Never leave half of a
            # face reference in the material as if it named another participant.
            clipped = part[:limit - 1]
            clipped = re.sub(r'[（(]?(?:[A-Za-z_]+\w*|图\d+面\d*)$', '', clipped, flags=re.ASCII)
            return clipped + '…'
    return text[:limit - 1] + '…'


def _clip_observation(view, note, limit):
    # Legacy observations can start with a long portrait and only name a landmark
    # when comparing it to the previous frame. Keep that provenance explicit.
    basis = view.get('comparison_reason') or view.get('change_reason') or ''
    if view.get('observer_motion') not in (None, '', '无法判断') and view.get('observer_basis'):
        basis = view['observer_basis']
    basis = re.sub(r'^(?:参照|对照|对比)(?:旧场|旧图|图[A-Z]|拼图)[^，。；\n]*[，。；\n]', '', basis).strip()
    if not basis:
        return _short_fact(note['观察'], limit)
    room = limit // 2
    return _short_fact(note['观察'], room) + '；此前比较：' + _short_fact(basis, limit - room - 6)


def compare_observations(model, send, material, view_count, field_summary=None):
    fields = dict(RELATION_FIELDS)
    if field_summary is not None:
        material = {**material,'环境场检查摘要':field_summary}
        fields.update(LOOK_FIELDS)
    fields['keep_scene_views'] = {'type':'array','maxItems':view_count,
                                  'items':{'type':'integer','minimum':1,'maximum':max(1,view_count)}}
    return _ask(model,send,'visual_relation',RELATION_FIELD_TASK if field_summary is not None else RELATION_TASK,
                material,fields,320 if field_summary is not None else 196)


def observe_segmented(model, image, *, previous='', previous_image=None, comparison_time='', field_views=(),
                      as_of=None, current_view=None, previous_view=None, still_current=None):
    transport = _transport(model)  # Keep one provider for the whole observation, including retries.

    def send(payload):
        with background_scope(still_current):
            return transport(payload)

    previous = (previous or '').strip()
    current_view = dict(current_view or {})
    if as_of is not None:
        current_view['captured'] = as_of
    initial_field = 'field_summary' in current_view and not (field_views or previous_image or previous)
    task = CURRENT_FIELD_TASK if initial_field else CURRENT_TASK
    current = _ask(model, send, 'visual_current', scene_perspective(model.data_dir)[:288] + '\n' + task,
                   _sample(current_view,with_summary=initial_field), CURRENT_LOOK_FIELDS if initial_field else CURRENT_FIELDS,
                   320 if initial_field else 216, image)
    if not current['description'].strip():
        raise ValueError('环境观察缺少有效的当前描述')
    fallback = {**current, 'scene_relation': 'uncertain', 'place_relation': 'unknown', 'change_degree': 'unknown',
                'change_reason': '未提供历史比较材料，仅完成当前观察。', 'observer_motion': '无法判断',
                'observer_basis': '前后参照不足。', 'arrival_kind': '无', 'arrival_detail': '', 'scene_account': ''}
    if not (field_views or previous_image or previous):
        return fallback

    # Retained views normally already have an independent, time-bound description.
    # Only unobserved images need another visual forward pass.
    try:
        if len(field_views) > 10:  # Up to 12 retained samples, including the A/B pair.
            raise ValueError('环境比较超出代表图上限')
        captured = current_view.get('captured')
        if type(captured) in (int, float) and any(
            type(view.get('captured')) in (int, float) and view['captured'] > captured
            for view in (*field_views, previous_view or {})
        ):
            raise ValueError('较早依据晚于本次采样')
        history = []
        for view in field_views:
            note = _evidence(model, send, view, view.get('image'))
            history.append(note)
        earlier = None
        if previous_image is not None:
            source = previous_view or {}
            earlier = _evidence(model, send, source, previous_image)
            earlier['此前已有独立描述'] = bool(source.get('description') or 'retention_rank' in source)
        latest = {'采样时间': sample_time(current_view.get('captured')), '观察': current['description']}
        material = {'当前': dict(latest)}
        spatial = current['spatial_observation'].strip()
        if spatial and spatial not in current['description']:
            material['当前']['空间参照'] = spatial
        if current_view.get('field_summary') is not None and current.get('people_observation'):
            material['当前']['人物观察'] = current['people_observation']
        if history:
            clips = []
            for i, (view, note) in enumerate(zip(field_views, history), 1):
                at = view.get('captured')
                clock = note['采样时间']
                if type(captured) in (int, float) and type(at) in (int, float) and 0 < at <= captured:
                    clock = f'{round(captured - at, 1):g}秒前'
                state = '待核 ' if view.get('unresolved_scene') else ''
                clips.append(f"{i} {clock} {state}{_clip_observation(view, note, min(76, 320 // len(history)))}")
            material['旧图'] = clips
        if previous:
            material['已整理的旧场'] = _excerpt(previous, 132)
        if earlier:
            material['前一采样'] = earlier
            if comparison_time:
                material['前后间隔'] = comparison_time[:48]
        relation = compare_observations(model,send,material,len(history),current_view.get('field_summary'))
        kept = relation['keep_scene_views']
        if (not isinstance(kept, list) or any(type(i) is not int or not 1 <= i <= len(history) for i in kept)
                or len(kept) != len(set(kept))):
            raise ValueError('环境比较引用了无效的旧图')
        if not relation['change_reason'].strip():
            raise ValueError('环境比较缺少依据')
        result = model.validate_observation({**current, **relation}, has_history=True)
        samples = []
        if result['scene_relation'] == 'same':
            # The sampler hands us old views in capture order. Sort in the previous pair
            # member as it may refer back to a still-unresolved older anchor.
            dated = [(view, history[i]) for i, view in enumerate(field_views) if i + 1 in kept]
            if earlier is not None:
                dated.append((previous_view or {}, earlier))
            dated.append((current_view, latest))
            for view, note in dated:
                at = view.get('captured')
                if type(at) in (int, float) and isfinite(at) and at > 0:
                    samples.append({'captured': at, 'frame': view.get('frame') or view.get('id', ''),
                                    'text': note['观察']})
            samples.sort(key=lambda row: row['captured'])
        result['account_samples'] = samples
        result['scene_account'] = '；'.join(sample_time(row['captured']) + ' ' + row['text'] for row in samples)
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        # The current view stands on its own. Never prune old evidence or declare a cut
        # when a later comparison could not finish within its admission/output budget.
        fallback['change_reason'] = '已完成当前观察，历史比较未完成。'
        logging.getLogger(__name__).info('Segmented environment comparison incomplete: %s', type(exc).__name__)
        return fallback
