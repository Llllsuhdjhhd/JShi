"""Deployment facts, material actually supplied to a model, and their role-specific views."""
from __future__ import annotations

import logging
import os
import tomllib
from importlib.util import find_spec
from dataclasses import replace
from pathlib import Path
from statistics import median

_DEFAULT = tomllib.loads(Path(__file__).with_name('deployment.toml').read_text(encoding='utf-8'))
_AUDIO_SPECS = ('microphones', 'sound_direction', 'noise_reduction')
_CAMERA_SPECS = ('camera_mount', 'field_of_view')
SCREEN_ACTIONS = ('屏幕微笑', '屏幕点头', '屏幕注视', '屏幕平静', '屏幕摇头', '屏幕疑惑', '屏幕关切')
SCREEN_AVATAR_RULE = ('当前网页可显示匠石的面部动作。结合现场和自己的态度，需要时在动作项原样选一个：'
                      + '、'.join(SCREEN_ACTIONS) + '。嘴型随实际播报。')


def deployment(data_dir=None):
    configured = os.getenv('JSHI_DEPLOYMENT_FILE')
    path = Path(data_dir) / 'deployment.toml' if data_dir else None
    if configured:
        path = Path(configured)
    values = _DEFAULT.copy()
    if path is not None and (configured or path.exists()):
        with path.open('rb') as handle:
            overrides = tomllib.load(handle)
        for key, value in overrides.items():
            if key not in values or type(value) is not type(values[key]) or isinstance(value, str) and not value.strip():
                raise ValueError(f'无效的载体配置项：{key}')
        for source, specs in overrides.get('sources', {}).items():
            kind, separator, device = source.partition(':')
            fields = _AUDIO_SPECS if kind == 'mic' else _AUDIO_SPECS + _CAMERA_SPECS
            if (not kind or separator and not device or kind == 'mic' and not device
                    or not isinstance(specs, dict) or any(
                        k not in fields or not isinstance(v, str) or not v.strip() for k, v in specs.items())):
                raise ValueError(f'无效的采集来源配置：{source}')
        values.update(overrides)
    return values


def scene_perspective(data_dir=None):
    d = deployment(data_dir)
    return (f"你是匠石。你的载体是{d['carrier']}。{d['camera_relation']}。"
            f"你的行动条件：{d['mobility']}，{d['manipulation']}。"
            "从自己的观察位置理解这一刻。区分看清的事实和对人物用意的猜想。照片按来源和采样时刻记述，"
            "若看见嘴部，只按可见口形描述。本次看图没有语音对齐证据。")


def _name(component):
    if component is None:
        return '未登记'
    return getattr(component, 'model_tag', '') or getattr(component, 'name', '') or type(component).__name__


def voice_interfaces(config, local, local_tts):
    """Installed/configured routes. Live connection and playback reports belong to the host."""
    local_asr = getattr(local, 'backend', 'local') if local is not None else None
    tts = 'local' if local_tts is not None else 'mlx' if config.tts_backend == 'mlx' else 'online'
    labels = {'local': '本地固定音色', 'mlx': '本机 MLX Vivian', 'online': '火山在线播报 · ' + config.template.speaker}
    return {'asr': local_asr or config.asr_backend, 'tts_backend': tts, 'tts': labels[tts],
            'local_available': local_asr == 'local', 'qwen_available': local_asr == 'qwen',
            'online_available': bool(config.api_key), 'deepgram_available': bool(config.deepgram_api_key),
            'bailian_available': bool(config.bailian_asr_api_key)}


def _models(process, vision, voice, routes):
    settings = getattr(process, 'model_settings', None)
    if settings:
        with settings.lock:
            models = [f"{slot} 配置 " + '、'.join(_name(model) for model in route.chain)
                      for slot, route in settings.routes.items()]
    else:
        models = [label+' '+_name(model) for label, model in (
            ('主认知', getattr(process, 'cognition', None)), ('入口', getattr(process, 'entry_model', None)),
            ('写场', getattr(process, 'write_zone', None)), ('自省', getattr(getattr(process, 'reflection_executor', None), 'model', None)))]
    if vision and (not settings or 'vision' not in settings.routes):
        models.append('视觉 '+vision.model)
    if voice:
        asr = routes.get('asr', voice.asr_backend)
        tts = routes.get('tts_backend', voice.tts_backend)
        speech_model = {
            'online': voice.asr_resource, 'bailian': voice.bailian_asr_model,
            'deepgram': voice.deepgram_model, 'qwen': voice.qwen_asr_model,
        }.get(asr)
        models.append('转写 ' + (speech_model or asr))
        models.append('合成 ' + (voice.tts_resource if tts == 'online' else tts))
    return models


def execution_capabilities(command_names):
    """The planner supplies its effective catalog, including host commands."""
    from jshi.tool.recording import COMMAND
    return {'future_dialogue_input': COMMAND in command_names}


def _tools(process):
    service = getattr(process, 'tool_service', None)
    planner = getattr(service, 'planner', None)
    engine = getattr(getattr(getattr(service, 'runner', None), 'module', None), 'engine', None)
    # Read the planner's existing catalog. Discovery can start an external engine.
    listed = (*getattr(planner, 'engine_tools', ()), *getattr(planner, 'extra_tools', ()))
    from jshi.tool.stub import StubEngine
    stub = isinstance(engine, StubEngine)
    if stub:
        listed += engine.list_commands()
    names = list(dict.fromkeys(str(row['name']) for row in listed if row.get('name')))
    description = _name(engine)
    if stub:
        description += '（占位引擎仅回显需求）'
    if execution_capabilities(names)['future_dialogue_input']:
        description += '，可按委托持续记录后续对话'
    if names:
        return description + '，已登记工具 ' + '、'.join(names[:12]) + ('等' if len(names) > 12 else '')
    return description + '，工具目录暂未载入'


def _host_deployment(process):
    root = getattr(getattr(process, 'repository', None), 'path', None)
    return deployment(root.parent if root else None)


def _input_capabilities(process, settings):
    captures = getattr(process, 'capture_sources', None)
    session = getattr(captures, 'active', None)
    live = session is not None and session.accepting
    source = session.source if live else None
    kind = source.kind if source else 'desktop'
    base = settings if kind == 'desktop' else _DEFAULT
    specs = {key: base[key] for key in (*_AUDIO_SPECS, *_CAMERA_SPECS)}
    profiles = settings['sources']
    specs.update(profiles.get(kind, {}))
    if source:
        specs.update(profiles.get(f'{kind}:{source.device_id}', {}))
        if session.microphone_id:
            specs.update(profiles.get(f'mic:{session.microphone_id}', {}))
    label = {'desktop': '本机', 'phone': '配对手机'}.get(kind, kind)
    return {'source': kind if live else None, 'label': label, **specs}


def video_review_capability(config):
    """Host capture and readout capabilities; the vision store reports actual recorded intervals."""
    count = getattr(config, 'video_history_samples', 0)
    enabled = bool(getattr(config, 'enabled', False) and count and find_spec('av'))
    delivery = None
    if enabled:
        if config.cognition_images:
            delivery = 'frames'
        elif config.cloud_enabled:
            delivery = 'description'
    from jshi.vision.sampling import QUICK_FRAME_INTERVAL
    return {'supported': enabled, 'sample_intervals': count,
            'review_delivery': delivery,
            'window_seconds': (QUICK_FRAME_INTERVAL if getattr(config,'five_frame',False) else config.sample_seconds) * count if enabled else 0}


def web_capabilities(process):
    """Configured interfaces and input specifications for the selected capture route."""
    settings = _host_deployment(process)
    return {'speaker': settings['speaker'], 'screen_actions': SCREEN_ACTIONS if settings['screen_avatar'] else (),
            'input': _input_capabilities(process, settings),
            'video_review': video_review_capability(getattr(getattr(process, 'vision', None), 'config', None))}


def available_screen_actions(process, visible):
    return web_capabilities(process)['screen_actions'] if visible else ()


def presentation_actions(process, visible, items):
    """Screen commands require a live display. Other embodied intents remain available as text."""
    allowed = available_screen_actions(process, visible)
    return [item.text for item in items if item.channel == 'embodied' and item.text.strip()
            and item.text.strip() != '无动作' and (item.text not in SCREEN_ACTIONS or item.text in allowed)]


def profile(process=None, *, purpose=''):
    d = _host_deployment(process)
    voice = getattr(process, 'voice_config', None)
    routes = getattr(process, 'voice_interfaces', {})
    vision = getattr(getattr(process, 'vision', None), 'config', None)
    face = bool(getattr(vision, 'face_enabled', False))
    inputs = _input_capabilities(process, d)
    label = inputs['label'] + '采集路径' if inputs['source'] else '本机登记（无活动采集连接）'
    hearing = f"{label}，{inputs['microphones']}，{inputs['sound_direction']}，{inputs['noise_reduction']}"
    if voice:
        hearing += f"，配置转写后端 {routes.get('asr', voice.asr_backend)}，{'按声纹比对' if voice.identity_mode == 'voiceprint' else '配置按说话人分段，分段本身不确认身份'}"
    else:
        hearing += '，本宿主未提供语音设置'
    sight = f"{label}，{inputs['camera_mount']}，{inputs['field_of_view']}"
    review = video_review_capability(vision)
    if vision:
        sight += f"，视觉配置{'开启' if vision.enabled else '关闭'}，配置采样间隔 {vision.sample_seconds:g} 秒，识脸配置{'开启' if face else '关闭'}"
        if review['supported']:
            delivery = {'frames':'可按时刻取帧交给主认知', 'description':'可按时刻取帧，由视觉模块描述给主认知',
                        None:'主认知回看接口未开启'}[review['review_delivery']]
            sight += f"，可暂存近期视频，配置窗口 {review['window_seconds']:g} 秒，{delivery}，实际范围见本轮材料"
    else:
        sight += '，本宿主未提供视觉设置'
    models = _models(process, vision, voice, routes)
    timing = getattr(process, '_jev_wait_ack_timing', None)
    wait = '常用等待时间暂无实测'
    if timing:
        from jshi.voice.wait_ack import model_key
        with timing.lock:
            key = model_key(process)
            observed = []
            for level in (1, 2, 3):
                samples = timing.rows.get(f'{key}:L{level}', ())
                if samples:
                    observed.append(f'L{level} {median(samples):.1f} 秒')
            if observed:
                wait = '当前主认知近期等待中位数 ' + '、'.join(observed)
    memory = getattr(process, 'memory', None)
    relation = d['camera_relation'] + '。' + d['speech_relation']
    if inputs['source'] == 'phone' and purpose in {
            'subject_activity', 'voice_jev', 'voice_jev_entry', 'voice_jev_handoff', 'voice_jev_prepare', 'voice_jev_reply'}:
        relation += f"。配对手机拍摄时，视角随手机移动。仅凭视角变化无法判断{d['carrier']}是否也移动了"
    return {
        '载体': d['carrier'], '听': hearing, '看': sight, '镜头关系': relation,
        '近期视频': review,
        '屏幕形象': d['screen_avatar'],
        '屏幕动作范围': '、'.join(SCREEN_ACTIONS) if d['screen_avatar'] else '未配置',
        '表达': '，'.join((d['speaker'], d['mobility'], d['manipulation'])),
        '计算': '，'.join([*models, wait, '同一主体的主认知串行，感知和后台任务可独立运行']),
        '记忆与工具': f"记忆后端 {_name(getattr(memory, '_backend', memory))}，{d['memory_limits']}；工具引擎 {_tools(process)}，{d['tool_limits']}",
        '所在': d['location']+'，'+d['audience'],
    }


def face_observation(observation, *, include_history=False):
    if not observation or not observation.get('frame') or observation.get('captured') is None:
        return ''
    rows = [r for r in observation.get('analysis', ()) if r.get('module') in ('face', 'face_review')
            and r.get('frame') == observation['frame'] and r.get('observed_at') == observation['captured']]
    completed = [r for r in rows if r.get('status') == 'completed']
    if not completed:
        if any(r.get('status') == 'failed' for r in rows):
            return '该帧识脸处理失败，身份未知'
        for row in rows:
            if row.get('status') == 'not_run':
                reason = (row.get('result') or {}).get('reason')
                return {'disabled': '该帧未运行识脸，识脸配置关闭',
                        'missing_models': '该帧未运行识脸，本机缺少识脸模型'}.get(reason, '该帧未运行识脸')
        return '该帧没有可核对的识脸结果'
    detections = [r['result']['faces'] for r in completed if r['module'] == 'face'
                  and isinstance((r.get('result') or {}).get('faces'), list)]
    from jshi.vision.evidence import FAMILIAR_FACE_TASK, face_basis, frame_faces, previous_face_observation
    faces = frame_faces(completed, observation['frame'], observation['captured'])
    if faces:
        notes = []
        has_history = False
        for index, face in enumerate(faces, 1):
            ref = face.get('face') if not face.get('ambiguous') else ''
            label = ref or f'本帧面孔{index}'
            item = f'{label}（{face_basis(face)}）'
            if include_history and (prior := previous_face_observation(face)):
                item += '，' + prior
                has_history = True
            notes.append(item)
        return '该帧识脸记录：' + '、'.join(notes) + ('\n' + FAMILIAR_FACE_TASK if has_history else '')
    if detections and not any(detections):
        return '该帧识脸结果为零张脸，未确认人物'
    return '该帧没有可确认身份的面孔检测结果'


def evidence(request):
    facts = list(request.perception_facts)
    if (request.purpose == 'subject_activity' and (request.deployment_profile.get('近期视频') or {}).get('supported')
            and not any(p.get('video_hint') or p.get('video_report') for p in request.input_parts)):
        facts.append('本次未提供可回看的视频时段')
    roles = set()
    reference_only = False
    for part in request.input_parts:
        if part.get('video_hint') or part.get('video_report'):
            facts.append(part['text'].split('。')[0])
        if part.get('video_description'):
            facts.append('本次视频取帧的视觉模块描述' if not part['text'].endswith('未取得描述') else '本次视频帧描述未取得')
        if part.get('kind') != 'image':
            continue
        url = part.get('image_url') or ''
        if url.startswith('data:image/') and ';base64,' in url and url.partition(';base64,')[2]:
            roles.add(part.get('role', 'current'))
        elif part.get('reference') or url:
            reference_only = True
    if reference_only:
        facts.append('有画面引用')
    if 'current' in roles:
        facts.append('请求含当前画面像素')
    other_roles = sorted(roles - {'current'})
    if other_roles:
        labels = {'recent': '前帧', 'memory_overview': '历史照片',
                  'memory_crop': '历史照片局部', 'focus_detail': '细看局部', 'video_detail': '近期原视频取帧'}
        facts.append('附图用途：' + '、'.join(labels.get(role, '参考图') for role in other_roles))
    if not roles:
        facts.append('请求未附画面像素')
    return '，'.join(facts)


def describe(request):
    d = request.deployment_profile or profile()
    if request.purpose in {'introspection', 'reflection'}:
        six = '\n'.join(f'{k}：{d[k]}' for k in ('听','看','表达','计算','记忆与工具','所在'))
        return (f"自省时的部署：{d['载体']}。{d['镜头关系']}。\n{six}\n"
                f"屏幕形象配置：{d['屏幕动作范围']}。\n回看当时："
                + (request.historical_capabilities or '没有关联到当时的能力记录，当时可知与可做的范围待核对。'))
    if request.boot or request.purpose in {'write_zone', 'voice_preparation'}:
        return (f"载体为{d['载体']}，{d['表达']}。{d['镜头关系']}。"
                "设备能力只说明可行范围，已经发生的事以本次提供的观察和交付记录为据。")
    if request.purpose.startswith('voice_jev'):
        summary = f"载体为{d['载体']}，{d['镜头关系']}。听与看：{d['听']}；{d['看']}。本次：{evidence(request)}；{d['表达']}。"
        if request.purpose == 'voice_jev_handoff':
            summary += f"主认知可使用的记忆与工具：{d['记忆与工具']}。"
        return summary
    return (f"载体为{d['载体']}，{d['表达']}。听与看：{d['听']}；{d['看']}。{d['镜头关系']}。所在：{d['所在']}。"
            f"记忆与工具：{d['记忆与工具']}。片场中以往的设备自述只作历史发言，本轮以部署与取材记录为准。"
            f"\n本轮取材：{evidence(request)}。"
            + ('\n'+SCREEN_AVATAR_RULE if d['屏幕形象'] and request.screen_avatar else '\n本轮没有可用的屏幕形象动作。'))


def bind(request, process=None, *, facts=(), observation=None):
    face = face_observation(observation, include_history=request.purpose == 'subject_activity')
    return replace(request, deployment_profile=profile(process, purpose='' if request.boot else request.purpose),
                   perception_facts=tuple(x for x in (*facts, face) if x))


def scene_refs(request, segments, source_ids, *, scoped=False):
    from jshi.core.evidence import CapabilitySource
    if request.entry_ref.startswith('activity:'):
        activity = request.entry_ref.removeprefix('activity:')
    else:
        activity = request.evidence.get('activity_id')
    if activity:
        return (CapabilitySource(activity, activity_only=True) if scoped else activity,)
    if request.entry_ref.startswith('segment:'):
        source_ids = (request.entry_ref.removeprefix('segment:'),)
    ids = set(source_ids)
    if scoped:
        # Memory event IDs and transport input IDs belong to different domains.
        # Only an actual segment may introduce its original source references.
        return tuple(CapabilitySource(ref, provenance=dict(getattr(segment, 'provenance', {})),
                                      originals=(segment.segment_id, *segment.source_ids))
                     for segment in segments if segment.segment_id in ids
                     and getattr(segment, 'subject_id', request.subject_id) == request.subject_id
                     and not (getattr(segment, 'state_delta', None) or {}).get('withdrawn')
                     for ref in segment.source_ids if ref)
    return (*ids, *(ref for segment in segments if segment.segment_id in ids for ref in segment.source_ids))


def historical(process, subject, refs, *, activity_only=False):
    from jshi.core.evidence import CapabilitySource
    store = getattr(process, 'step_inputs', None)
    if activity_only:
        refs = tuple(CapabilitySource(ref, activity_only=True) for ref in refs if ref)
    return store.capabilities_for(subject, refs) if store else ''


def bind_gate(request, gate, batch=(), delivery=None, *, facts=()):
    sources = {r.get('source') for r in batch}
    rows = list(facts)
    if sources & {'voice','microphone','audio'}:
        rows.append('语音转写')
    if sources & {'web_text','text'}:
        rows.append('输入文字')
    packet = (delivery or {}).get('envelope') or {}
    observation = packet.get('environment')
    field = packet.get('visual_field') or {}
    mode = getattr(gate, 'mode', '')
    chat_step = (request.purpose == 'voice_jev_handoff'
                 or request.purpose == 'voice_jev_entry' and mode in {'split', 'serial'}
                 or request.purpose == 'voice_jev' and mode == 'combined')
    if chat_step and field and not ('visual_environment' in sources or (observation or {}).get('description')
            or any(field.get(key) for key in ('本帧所见', '慢看结果', '相较旧场的新观察',
                                                '较早采样的快看结果', '相同采样图核对', '此前的视觉观察'))):
        rows.append('视觉采样及快慢看记录')
    elif field or 'visual_environment' in sources or (observation and observation.get('description')):
        rows.append('视觉观察文字')
    bound = bind(request, getattr(gate, 'capability_process', None), facts=rows or ('入口文字材料',),
                 observation=observation)
    if request.purpose in {'voice_jev','voice_jev_entry','voice_jev_reply','voice_jev_identity','voice_jev_scene'}:
        process = getattr(gate, 'capability_process', None)
        if getattr(process, 'repository', None):
            from jshi.recognition.face_register import ground_face_names
            bound = ground_face_names(process, request.subject_state.subject_id, bound)
    refs = tuple(r['input_id'] for r in batch if r.get('input_id')) or getattr(gate, 'capability_refs', ())
    return replace(bound, capability_refs=refs,
                   capability_session_id=getattr(gate, 'capability_session_id', ''))


def snapshot(request):
    d = request.deployment_profile
    if not d or request.boot or not (request.purpose == 'subject_activity' or request.purpose.startswith('voice_jev')):
        return None
    return {**d, '本轮材料': evidence(request),
            '本次请求允许屏幕动作': '是' if request.screen_avatar and d['屏幕形象'] else '否'}


def confirm(process, request, activity_id):
    store = getattr(process, 'step_inputs', None)
    if store is not None and activity_id and request.deployment_profile:
        try:
            store.confirm_capabilities(request.subject_state.subject_id, activity_id, request.purpose,
                                       snapshot(request), request.capability_refs,
                                       session_id=getattr(request, 'capability_session_id', ''))
        except OSError:
            logging.getLogger(__name__).exception('Could not retain capability evidence')
