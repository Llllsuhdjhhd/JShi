"""Shared, immutable model materials for both JEV1 execution modes."""
from __future__ import annotations

from copy import deepcopy
import json
import math
import re


SUPPORT_BANDS = ('强不支持', '不支持', '区分不明显', '支持', '强支持')
# Short replies use only current speech and general knowledge when the person is tentative.
SHORT_REPLY_LEVELS = frozenset({'确定', '可能'})
TASK_MATERIAL_SCOPE = ('以下仅为任务执行与采用状态，不含工具结果正文。'
                       'waiting_for为待补信息，expires_at为带时区的原任务适用截止；任务待补不等于发言未完，过期不续办。'
                       'result_available表示程序侧有结果，不表示本次已提供其内容；completion_verified仅表示提供了产物核验依据，整项需求是否满足仍需主认知结合正文判断；'
                       '匠石已播的具体说法未与结果正文核对时，保留“已说、依据未核实”，不概括成任务结果已交付。')


def support_evidence(candidate):
    """Only validated, version-matched boundaries may turn a score into a band."""
    score = candidate.get('score', candidate.get('classification_score', candidate.get('similarity')))
    calibration = candidate.get('support_calibration') or {}
    edges = calibration.get('boundaries', [])
    valid = (calibration.get('validated') is True and candidate.get('model_version')
             and calibration.get('model_version') == candidate['model_version']
             and calibration.get('source') == candidate.get('source')
             and isinstance(edges, list) and len(edges) == 4
             and all(type(v) in (int, float) and math.isfinite(v) for v in edges)
             and all(a < b for a, b in zip(edges, edges[1:])))
    numeric = type(score) in (int, float) and math.isfinite(score)
    support = (SUPPORT_BANDS[sum(score >= v for v in edges)] if valid and numeric
               else '未分档' if numeric else '无有效证据')
    result = {'p': candidate.get('who', candidate.get('p', 'unknown')),
              'source': candidate.get('source', 'voice'), 'support': support}
    if candidate.get('source') in {'recent_speaker', 'recent', 'scene'}:
        result['support'] = '此前交往人物，本句归属待判断'
    if candidate.get('source') == 'partial_audio':
        result['support'] = '局部录音支持，本句最多暂定'
    if candidate.get('source') == 'partial_audio_conflict':
        result['support'] = '局部录音两项比较分歧'
    if candidate.get('source') == 'visual_presence':
        result['support'] = '支持在场，发言归属待综合判断'
    if numeric and candidate.get('source') in {'voiceprint', 'voiceprint_match', 'repeated_short_audio'}:
        result['similarity'] = round(score, 3)  # Similarity, never identity probability.
    if type(candidate.get('verified')) is bool:
        result['validation'] = 'cross_session' if candidate['verified'] is True else 'limited'
    elif 'validation' in candidate:
        result['validation'] = candidate['validation']
    for key in ('names', 'applicability', 'visible_continuity', 'sample_limited', 'stale_labels'):
        if key in candidate:
            result[key] = deepcopy(candidate[key])
    return result


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def blocks(parts):
    return '\n\n'.join(f'【{title}】\n{value if isinstance(value, str) else json_text(value)}'
                        for title, value in parts if value not in (None, '', [], {}))


def _visual_for_question(snapshot, delivery):
    """Project once, before entry, handoff and preparation read the frozen sample."""
    if '当前环境场' not in (delivery.get('_situation_material') or {}):
        return
    from jshi.situation.place_read import sight_scope
    text = ' '.join(row.get('text') or '' for row in snapshot['lines']
                    if row.get('source') != 'visual_environment')
    if not sight_scope(text):
        return
    visual = snapshot.get('visual_field') or {}
    allowed = ('最新采样时间', '最新采样距今秒数', '最新本地检测', '最新人物轨迹', '本轮可供主认知核对的采样')
    snapshot['visual_field'] = {k: visual[k] for k in allowed if k in visual}
    for row in snapshot.get('evidence', ()):
        row.get('voice', {}).pop('frame_observation', None)
    # Never fall back to a completed description of an earlier picture while
    # waiting for this anchor. The organizer supplied the exact frame evidence.
    if isinstance(snapshot.get('environment'), dict):
        env = snapshot['environment']
        snapshot['environment'] = {k: env[k] for k in ('status', 'image_available') if k in env}


def _played_context(candidates, lines):
    """Reserve a recent played question relevant to a follow-up, even after a greeting."""
    def terms(text):
        words = re.findall(r'[\u3400-\u9fff]{2,}|[a-z0-9]{2,}', text.lower())
        return {w[i:i+2] for w in words for i in range(len(w)-1)}

    spoken = terms(' '.join(str(line.get('text') or '') for line in lines))
    questions = []
    for row, _ in candidates:
        if (row.get('scope') == 'previous_session' or row.get('basis') not in
                ('已播', '已播出', 'JEV回复已播出') or row.get('who', row.get('p')) != '匠石'):
            continue
        words = row.get('text') or ''
        if len(words) > 300 or not any(q in words for q in ('?', '？')):
            continue
        at = row.get('at')
        if type(at) in (int, float) and math.isfinite(at):
            questions.append((len(terms(words) & spoken), at, words))
    if not questions:
        return set()
    # Lexical overlap is a ranking signal only. It cannot establish who spoke,
    # whether the user is addressing us, or whether they answered a question.
    latest = max(questions, key=lambda x: x[1])
    best = max(questions)
    return {(latest[1], latest[2]), (best[1], best[2])}


def build_snapshot(payload, batch, delivery, *, source_ids=None, combined=False):
    """Payload has already been compacted ONCE; both stages reuse its aliases."""
    lines, evidence, shared, first_of = [], [], {}, {}
    for row, original in zip(payload['input']['lines'], batch):
        lines.append({k: deepcopy(v) for k, v in row.items()
                      if k not in {'voice', 'candidates', 'voice_ranking', 'joint_evidence'}})
        voice = row.get('voice', {})
        candidates = original.get('candidates', [])
        for c in candidates:
            if c.get('source') == 'scene':
                shared.setdefault(c.get('who', c.get('p')), support_evidence(c))
        brief = {k: voice[k] for k in ('pick', 'strength', 'basis') if k in voice}
        brief.update({k: round(voice[k], 3) for k in ('score', 'gap')
                      if type(voice.get(k)) in (int, float) and math.isfinite(voice[k])})
        if observation := (original.get('voice_evidence') or {}).get('frame_observation'):
            brief['frame_observation'] = observation
        item = {'ref': row['evidence_ref'], 'voice': brief,
                'candidates': [support_evidence(c) for c in candidates if c.get('source') != 'scene']}
        joint = row.get('joint_evidence', {})
        if joint:
            item['joint'] = {k: joint[k] for k in ('state', 'voice_reliable', 'mlp_high', 'mlp_priority', 'confirmation_conflict') if k in joint}
            if joint.get('confirmation'):
                item['joint']['confirmation'] = deepcopy(joint['confirmation'])
            for kind in ('voice', 'mlp'):
                if joint.get(kind, {}).get('p'):
                    item['joint'][kind] = {'p': joint[kind]['p']}
        key = json_text({k: v for k, v in item.items() if k != 'ref'})
        if key in first_of:
            item = {'ref': item['ref'], 'same_as': first_of[key]}
        else:
            first_of[key] = item['ref']
        evidence.append(item)
    if shared:
        evidence.insert(0, {'scope': 'batch', 'basis': '片场提到的人物，各句共用；不是本句声音证据',
                            'candidates': list(shared.values())})
    # Keep each real event once. Stable E references win over local C references.
    events, seen, unidentified, identified, size, correction_size, deferred = [], set(), set(), set(), 0, 0, 0
    name_codes = {name: code for code, name in delivery.get('named_people', {}).items()}
    source_ids = source_ids or {}
    candidates = [(row, source_ids.get((view, i)))
                  for view, rows in (('unwritten', payload['input'].get('unwritten', [])),
                                     ('conversation', payload.get('conversation', [])))
                  for i, row in enumerate(rows)]
    # Reserve new corrections, then the nearest event neighborhood. Filling
    # from oldest first used to retain an old assistant question but drop the
    # recent human exchange that explains the current addressee.
    reserved = _played_context(candidates, lines) if combined else set()
    def priority(row):
        from .scene_material import mark_evidence_role
        at = row.get('at')
        timed = type(at) in (int, float) and math.isfinite(at)
        keep = (reserved and timed and isinstance(row.get('text'), str)
                and (at, row['text']) in reserved and row.get('basis') in ('已播', '已播出', 'JEV回复已播出'))
        return (row.get('kind') != 'understanding_update', not keep,
                mark_evidence_role(row).get('evidence_role') == 'self_output',
                not timed, -at if timed else 0)
    candidates.sort(key=lambda item: priority(item[0]))
    for row, input_id in candidates:
        person = row.get('p', row.get('speaker', row.get('who')))
        if isinstance(person, str):
            person = name_codes.get(person, person)
        key = (row.get('at'), row.get('text'), json_text(person))
        if row.get('at') is None:
            key = (*key, row.get('ref', row.get('evidence_ref', len(events))))
        identity_key = (input_id, row.get('text'))
        if ((input_id and (identity_key in identified or key in unidentified))
                or not input_id and key in seen):
            continue
        seen.add(key)
        if input_id:
            identified.add(identity_key)
        else:
            unidentified.add(key)
        cost = len(json_text(row))
        correction = row.get('kind') == 'understanding_update'
        # Keep room for recent human exchange while bounding prompt token growth.
        if size + cost > 2400 or correction and correction_size + cost > 800:
            deferred += 1
            continue
        size += cost
        if correction:
            correction_size += cost
        from .scene_material import mark_evidence_role
        events.append(mark_evidence_role(row))
    # Store events and dialogue are two views, not two chronological blocks.
    # Otherwise an old assistant question appended from dialogue appears after
    # the latest human-to-human question and invites a spurious continuation.
    events.sort(key=lambda row: (not (type(row.get('at')) in (int,float) and math.isfinite(row['at'])),
                                row['at'] if type(row.get('at')) in (int,float) and math.isfinite(row['at']) else 0))
    short = deepcopy(payload.get('short_chat', {'allowed': False}))
    waiting = deepcopy(payload.get('waiting', {'allowed': False}))
    if short.get('allowed') is not True:
        short = {'allowed': False}
    elif len(lines) == 1 and lines[0].get('person_scope') in ('scene_only', 'unaligned_cloud_span'):
        # This recording cannot carry the cached person's private replies.
        # A single addressee can still receive a general answer if contact is established.
        short = {'allowed':True, 'scope':'general', 'reason':'声音归属待核对，仅用本次现场作通用回答'}
    if waiting.get('allowed') is not True:
        waiting = {'allowed': False}
    envelope = payload['input'].get('envelope', {})
    availability = {'memory': '本次入口未预先召回',
                    'image_available': any(p.get('kind') == 'image' for p in (delivery.get('envelope') or {}).get('parts', []))}
    environment = payload.get('environment') or envelope.get('environment')
    if isinstance(environment, dict) and 'image_available' in environment:
        availability['image_available'] = bool(environment['image_available'])
    if envelope.get('handoff_image_available'):
        availability['image_available'] = True
    snapshot = {'lines': lines, 'scene': payload.get('scene', ''), 'events': events,
                'state': {**payload.get('playback', {}), 'names': payload['input'].get('names', ['匠石']),
                          'now': payload.get('now'), 'time_basis': payload['input'].get('time_basis', ''),
                          'event_time_unit': payload['input'].get('event_time_unit')},
                'environment_scene': envelope.get('environment_scene'),
                'evidence': evidence, 'environment': environment, 'visual_field': envelope.get('visual_field'),
                'people': deepcopy(delivery.get('named_people', {})),
                'acquaintance': deepcopy(delivery.get('acquaintance', {})),
                'media': envelope.get('parts', []), 'availability': availability,
                'short_chat': short, 'waiting': waiting,
                'task_context': deepcopy(payload.get('task_context', [])),
                'scope': deepcopy(delivery.get('jev_material_scope', {}))}
    if deferred:
        snapshot['scope']['unprovided_events'] = deferred
        snapshot['scope']['note'] = '超预算事件仍保留程序队列，未据此声称已经理解'
    if payload.get('utterance_context'):
        snapshot['state']['utterance_context'] = deepcopy(payload['utterance_context'])
    if delivery.get('answer_handling'):
        snapshot['state']['answer_handling'] = delivery['answer_handling']
    if delivery.get('interaction_origin'):
        origin = delivery['interaction_origin']
        snapshot['state']['interaction_origin'] = {k: origin[k] for k in ('text', 'basis') if k in origin}
        now, at = delivery.get('now'), origin.get('at_ms')
        if type(now) in (int, float) and type(at) in (int, float):
            snapshot['state']['interaction_origin']['age_seconds'] = round(max(0, now-at)/1000)
    _visual_for_question(snapshot, delivery)
    return snapshot


def task_context(process, subject_id, speakers, *, code_of=None):
    from contextlib import nullcontext
    store = getattr(getattr(process, 'tool_service', None), 'hang_store', None)
    snapshot = getattr(store, 'read_snapshot', None)
    with snapshot(subject_id) if callable(snapshot) else nullcontext():
        return _task_context(process, subject_id, speakers, code_of=code_of)


def _task_context(process, subject_id, speakers, *, code_of=None):
    """Read only tasks of actually bound/recognized participants, never a guessed owner."""
    service = getattr(process, 'tool_service', None)
    if service is None or not hasattr(service, 'hang_store'):
        return []
    owners = {s.object_id for s in speakers if s.object_id and
              (s.method == 'user_selected' or s.status == 'recognized')}
    rows = []
    for owner in sorted(owners):
        for hang in service.hang_store.list_for(subject_id, owner):
            if str(hang.meta.get('invalidated') or '').strip().lower() in {'1', 'true', 'yes'}:
                continue
            rows.append((owner, hang))
    rows.sort(key=lambda pair: pair[1].updated_at, reverse=True)
    result = []
    for owner, hang in rows[:6]:
        work = service.work_index.for_task(hang.task_id)
        # A wrapper summary can describe progress or failure. Neither it nor
        # "notified" proves a successful result or delivery to the listener.
        terminal = next((f.result for f in reversed(hang.feedback)
                         if str(f.kind) == 'result' and f.result is not None), None)
        outcome = str(terminal.status) if terminal is not None else ''
        state = ('已取消' if hang.status == 'cancelled' else
                 '执行已结束' if terminal is not None else
                 '执行中' if hang.status == 'open' else '执行状态未核实')
        handling = [w.get('handling', {}).get(hang.task_id, {}) for w in work]
        adopted = any(h.get('disposition') == 'answered' and h.get('evidence') for h in handling)
        deferred = any(h.get('disposition') == 'deferred' for h in handling)
        delivery = ('已记录答复采用；是否实际送达须核对交付记录' if adopted else
                    '暂存待交付' if deferred else '交付情况未核实')
        result.append({'ref': f'Q{len(result)+1}', 'owner': code_of(owner) if code_of else '当前已绑定人物',
                       'purpose': hang.need[:200], 'state': state,
                       'updated_at': hang.updated_at.timestamp(),
                       'result': {'ok': '执行结束', 'partial': '部分完成', 'failed': '失败',
                                  'aborted': '中止', 'rejected': '拒绝',
                                  'budget_exceeded': '预算不足'}.get(outcome, '尚无终态结果'),
                       'result_available': terminal is not None and outcome in {'ok', 'partial'},
                       'completion_verified': any(r.get('kind') == 'verification' and r.get('verdict') == 'passed' for r in terminal.execution) if terminal else False,
                       'failure_reason': (terminal.error or terminal.summary or terminal.ideal_note)[:400] if terminal and outcome != 'ok' else '',
                       'running': terminal is None and hang.status == 'open',
                       'entered_main': hang.delivered_at is not None,
                       'delivery': delivery,
                       'closed': bool(work) and all(w.get('closed') for w in work)})
    intake_store = getattr(service, 'intake_store', None)
    if intake_store is not None:
        for owner in sorted(owners):
            for intake in intake_store.list_for(subject_id, owner):
                if intake.status not in {'failed', 'waiting', 'expired'}:
                    continue
                works = service.work_index.for_task(intake.intake_id)
                if works and all(w.get('closed') for w in works):
                    continue
                result.append({'owner': code_of(owner) if code_of else '当前已绑定人物',
                    'purpose': intake.need[:200], 'state': {'waiting':'待补信息，尚未执行', 'expired':'适用时段已过，不再续办'}.get(intake.status, '策划未完成，尚未执行'),
                    'waiting_for': list(dict.fromkeys(q for w in works for q in w.get('waiting_for', ()))),
                    'expires_at': next((w.get('expires_at') for w in works if w.get('expires_at')), ''),
                    'updated_at': intake.updated_at.timestamp(), 'result': intake.plan_error[:160],
                    'result_available': False, 'completion_verified': False,
                    'entered_main': bool(intake.delivered_at), 'delivery': '按交付记录核对', 'closed': False})
    result.sort(key=lambda r: r['updated_at'], reverse=True)
    return [{**row, 'ref': f'Q{i}'} for i, row in enumerate(result[:6], 1)]


def scene_task_context(process, subject_id, events, codes):
    """Use only confirmed people in the scene writer's actually selected events."""
    from jshi.core.envelope import SpeakerEvidence
    speakers = []
    for event in events:
        identity = event.get('identity') or {}
        certain = identity.get('certainty') in {'confirmed', '确定'}
        person = identity.get('person') if certain else event.get('p')
        owner = codes.get(person)
        if owner and (certain or event.get('status') == 'recognized'):
            speakers.append(SpeakerEvidence(track_id='', object_id=owner, status='recognized'))
    reverse = {owner: code for code, owner in codes.items()}
    return task_context(process, subject_id, speakers, code_of=reverse.get)


def entry_tasks(tasks):
    """Old work is selectable by its original Q ref; the handoff retains its details."""
    return [{k: row[k] for k in ('ref','owner','purpose','state','result_available','closed','updated_at') if k in row}
            if isinstance(row.get('updated_at'), (int, float)) and row['updated_at'] < -86400 else row
            for row in tasks]


def entry_text(snapshot, *, has_environment_field=False):
    from jshi.core.environment_scene import dedup_envelope_scene
    from jshi.core.scene_context import KNOWN_PERSON_TASK, has_name_material, scene_cautions
    updates = [r for r in snapshot['events'] if r.get('kind') == 'understanding_update']
    events = [r for r in snapshot['events'] if r.get('kind') != 'understanding_update']
    activity = {'thinking': '匠石正在生成回应，尚未等于已经说出。',
                'playing': '匠石正在播放；需判断当前这段表达是否仍适合继续。',
                'paused': '匠石的表达已暂停，仍有未完成的表达。',
                'queued': '匠石有已生成的待播表达，尚未等于已经说出。',
                'idle': '当前没有进行中的生成或播放，不需撤回已结束的旧表达。',
                'completed': '当前表达已完成，不需撤回已结束的旧表达。',
                'stopped': '此前表达已停止；新的交往须按当前外部证据判断。'}.get(
                    snapshot['state'].get('state'), '当前生成或播放状态未提供，不猜测正在说话。')
    acquaintance = snapshot.get('acquaintance', {})
    has_names = any(has_name_material(state) for state in acquaintance.values())
    state_view = dict(snapshot['state'])
    if isinstance(state_view.get('spoken'), str):
        spoken_lines = [line for line in state_view['spoken'].splitlines() if line.strip()]
        if len(spoken_lines) > 4:
            state_view['spoken'] = '\n'.join(spoken_lines[-4:])
    env_view = snapshot['environment']
    if isinstance(env_view, dict) and isinstance(env_view.get('analysis'), list):
        slim_analysis = []
        for mod in env_view['analysis']:
            if not isinstance(mod, dict):
                continue
            if mod.get('module') == 'local_detection':
                continue
            if mod.get('module') == 'fixed_room' and isinstance(mod.get('result'), dict) and 'views' in mod['result']:
                mod = {**mod, 'result': {k: v for k, v in mod['result'].items() if k != 'views'}}
            slim_analysis.append(mod)
        env_view = {**env_view, 'analysis': slim_analysis}
    raw_scene = snapshot.get('scene')
    if isinstance(raw_scene, str):
        scene_texts = (raw_scene,) if raw_scene.strip() else ()
    elif isinstance(raw_scene, (list, tuple)):
        scene_texts = tuple(
            item if isinstance(item, str) else (item.get('text') or item.get('原话') or '')
            for item in raw_scene
            if isinstance(item, (str, dict))
        )
    else:
        scene_texts = ()
    env_scene = dedup_envelope_scene(
        snapshot.get('environment_scene'),
        has_environment_field=has_environment_field,
        scene_texts=scene_texts,
    )
    visual_view = snapshot.get('visual_field')
    if has_environment_field and isinstance(visual_view, dict):
        vf = visual_view
        slim_vf = {
            k: vf[k]
            for k in ('最新采样时间', '最新采样距今秒数', '最新本地检测', '最新人物轨迹', '待判断的视觉线索', '本轮可供主认知核对的采样')
            if k in vf
        }
        if (vf.get('背景依据') or {}).get('范围') == '包含本次最新采样':
            for k in ('本帧所见', '相较旧场的新观察', '相同采样图核对', '快看结果', '背景依据'):
                if k in vf:
                    slim_vf[k] = vf[k]
        visual_view = slim_vf or None
    return blocks([('当前表达状态', activity), ('当前状态', state_view),
                   ('当前输入', snapshot['lines']), ('现场认识更新·有范围的解释', updates),
                   ('本轮信封现场材料', env_scene or None),
                   ('有效观察', None if has_environment_field else env_view),
                   ('视觉观察与新采样', visual_view), ('交往片场', snapshot['scene']),
                   ('近期原话与事件', events), ('本批材料用法', scene_cautions(snapshot['lines'], snapshot['environment'])),
                   ('相识情况', acquaintance), ('如何使用已有称呼', KNOWN_PERSON_TASK if has_names else None),
                   ('人物证据', snapshot['evidence']),
                   ('媒体关联', snapshot['media']),
                   ('任务材料范围', TASK_MATERIAL_SCOPE if snapshot['task_context'] else None),
                   ('相关任务', entry_tasks(snapshot['task_context'])),
                   ('材料范围', snapshot['scope'])])


def _waiting_budget(waiting):
    """Expose the decision budget; its calibration and samples stay with the host."""
    if waiting.get('allowed') is not True:
        return {'allowed': False}
    budgets = {level: {k: values[k] for k in ('expected_seconds', 'max_chars', 'recommendation') if k in values}
               for level, values in waiting.get('levels', {}).items()}
    return {'allowed': True, 'levels': budgets}


def apply_split_image_policy(snapshot, process):
    """Constrain the frozen image choice to the host that will serve main cognition."""
    if process is None:
        return
    config = getattr(getattr(process, 'vision', None), 'config', None)
    if not getattr(config, 'cognition_images', False):
        availability = snapshot['availability']
        if availability['image_available']:
            availability['原图范围'] = '本轮有关联采样，主认知未配置接收原图'
        availability['image_available'] = False


def split_entry_text(snapshot, *, has_environment_field=False):
    permissions = {'short_chat': snapshot['short_chat'], 'waiting': _waiting_budget(snapshot['waiting']),
                   **snapshot['availability']}
    return entry_text(snapshot, has_environment_field=has_environment_field) + '\n\n' + blocks([('回应许可与材料可用性', permissions)])


def split_handoff_text(snapshot, entry, *, floor_available=False):
    """Use the frozen first-step evidence and its accepted scope, without re-attributing anyone."""
    from jshi.core.environment_scene import ADDITIONS, HISTORY

    process = set(entry['process_refs'])
    pending = set(entry['pending_refs'])
    cited = set(entry['decision_refs'])
    relevant = process | pending
    referenced_inputs = relevant | cited
    lines = []
    supporting = []
    for row in snapshot['lines']:
        ref = row['evidence_ref']
        # The first step already adopted or corrected the initial speaker guess.
        words = {k: row[k] for k in ('i', 'evidence_ref', 'text', 'source', 'at', 'overlap',
                                     'asr_previous', 'person_scope', 'audio_delivery') if k in row}
        if ref in process:
            lines.append(words)
        elif ref in cited and ref not in pending:
            supporting.append(words)
    conclusion = {**entry, 'items': [{k: v for k, v in item.items() if k != 'face_name_answer'
                                      or isinstance(v, dict) and v.get('decision') == 'ask'}
                                     for item in entry['items'] if f"I{item['i']}" in relevant]}
    events = [r for r in snapshot['events'] if r.get('ref', r.get('evidence_ref')) in cited]
    tasks = [r for r in snapshot['task_context'] if r.get('ref') in cited]
    field = dict(snapshot.get('environment_scene') or {})
    for section in (HISTORY, ADDITIONS):
        if section in field:
            # Each ordinal belongs to this frozen envelope. Previous utterances
            # without a current ordinal remain in the scene or referenced events.
            field[section] = [r for r in field[section] if f"I{r.get('本批序号')}" in referenced_inputs]
            if not field[section]:
                del field[section]
    state = snapshot.get('state', {})
    timing = {k: state[k] for k in ('state', 'now', 'event_time_unit', 'time_basis', 'spoken',
                                     'expression_under_review', 'interaction_origin') if k in state}
    if state.get('pending') and not state.get('expression_under_review'):
        timing['pending'] = state['pending']
    may_acknowledge = (entry.get('interaction') == 'direct' and entry.get('control') != 'stop'
                       and entry.get('utterance_complete') == 'complete' and not pending
                       and not any(row.get('overlap') for row in snapshot['lines'])
                       and (floor_available or state.get('state') not in {'thinking', 'playing', 'queued', 'paused'}))
    waiting = snapshot['waiting'] if may_acknowledge else {}
    # Use the first step's working view. Output permissions and feedback evidence
    # codes belong to the first decision, not the handoff.
    reading = {key: value for key, value in snapshot.get('split_field', {}).items()
               if key != '本轮可引用材料'}
    return blocks([('本次处理原话', lines), ('第一步已采纳的结论', conclusion),
                   ('环境场的待解疑问', snapshot.get('open_questions')),
                   ('第一步冻结的环境场依据', reading),
                   ('本批引用的旁证', supporting), ('本轮信封现场材料', field),
                   ('交往片场', snapshot['scene']), ('第一步引用的现场记录', events),
                   ('表达状态与时间依据', timing),
                   ('有效观察', None if reading else snapshot['environment']),
                   ('视觉观察与新采样', snapshot.get('visual_field')),
                   ('第一步引用的任务', tasks), ('任务材料范围', TASK_MATERIAL_SCOPE if tasks else None),
                   ('交接许可与材料可用性', {'waiting': _waiting_budget(waiting), **snapshot['availability']})])


def support_for_main(snapshot):
    """Small provenance delta, not another copy of the scene or classifier table."""
    result = []
    for line in snapshot.get('lines', []):
        if line.get('source') in {'web_text', 'visual_environment'}:
            continue  # No missing voice evidence in an explicitly non-audio input.
        evidence = next((r for r in snapshot['evidence'] if r.get('ref') == line.get('evidence_ref')), {})
        if evidence.get('same_as'):
            evidence = next((r for r in snapshot['evidence'] if r.get('ref') == evidence['same_as']), {})
        voice = evidence.get('voice', {})
        notes = []
        basis = voice.get('basis', '')
        if isinstance(basis, str) and basis:
            notes.append(basis.replace('本句候选比较见candidates；', ''))
        if voice.get('frame_observation'):
            notes.append(voice['frame_observation'])
        candidates = evidence.get('candidates', ())
        names = {c['p']: c['names'][0] for c in candidates if c.get('p') and c.get('names')}
        joint = evidence.get('joint', {})
        for channel, title in (('voice', '声纹首选'), ('mlp', '个人声音分类首选')):
            person = names.get(joint.get(channel, {}).get('p'))
            if person:
                notes.append(f'{title}为{person}')
        for candidate in candidates:
            if candidate.get('source') == 'partial_audio_conflict':
                notes.append(candidate['applicability'])
            if candidate.get('visible_continuity') and candidate.get('names'):
                notes.append(candidate['names'][0] + '：' + candidate['visible_continuity'])
            if candidate.get('source') == 'partial_audio' and candidate.get('names'):
                notes.append('局部录音的两项声音比较均指向' + candidate['names'][0] + '，整句归属最多暂定')
            if candidate.get('source') == 'visual_presence' and candidate.get('names'):
                notes.append('画面中的候选为' + candidate['names'][0] + '。' + candidate.get('applicability', '仅支持在场'))
        if line.get('short_voice_hint'):
            notes.append(line['short_voice_hint'])
        if line.get('continuity'):
            notes.append('声音连续性只支持同一声音，不确认姓名')
        if line.get('overlap'):
            notes.append('本句含叠音，不据转写补造清楚的意图')
        if line.get('person_scope') == 'unaligned_cloud_span':
            notes.append('整句声音未可靠分人，不能把局部人物扩展到整句')
        if line.get('asr_previous'):
            notes.append('同一音频此前转写：'+ ' / '.join(line['asr_previous'])+
                         '；与当前文字是不同识别版本，不是重复发言；后到不保证更准确，意思冲突仍须核对')
        delay = (line.get('audio_delivery') or {}).get('recognition_delay_seconds')
        if type(delay) is int and delay >= 1:
            notes.append(f'本次转写在对应音频末尾实际收包约{delay}秒后才到达；这是识别处理间隔，不是本句时长。'
                         '间隔本身不证明内容过时；核对原事件及其后是否已回应或转向，未答的明确请求仍须处理')
        if notes:
            result.append({'n': line['i'], 'notes': list(dict.fromkeys(notes))})
    recent = _recent_event_rows_for_main(snapshot)
    if recent and snapshot.get('lines'):
        first = snapshot['lines'][0]['i']
        support = next((row for row in result if row['n'] == first), None)
        if support is None:
            support = {'n': first, 'notes': []}
            result.append(support)
        support['recent_events'] = recent
    return tuple(result)


def recent_context_for_main(snapshot, *, limit=6, cap=1200):
    return '\n'.join(_recent_event_rows_for_main(snapshot, limit=limit, cap=cap))


def _recent_event_rows_for_main(snapshot, *, limit=6, cap=1200):
    """Preserve nearby original exchanges that a stale scene may not yet cover."""
    current = {(row.get('p'), row.get('text'), row['at']) for row in snapshot.get('lines', [])
               if type(row.get('at')) in (int, float) and math.isfinite(row['at'])}
    people = snapshot.get('people', {})
    state = snapshot.get('state', {})
    unit = state.get('event_time_unit')
    if not unit and '整数毫秒' in state.get('time_basis', ''):
        unit = 'milliseconds'
    result, size = [], 0
    for row in reversed(snapshot.get('events', [])):
        if row.get('kind') == 'understanding_update' or not row.get('text'):
            continue  # Corrections already have their own bounded shared projection.
        person = row.get('p', row.get('who', row.get('speaker', '归属未明')))
        if not isinstance(person, str) or (person, row['text'], row.get('at')) in current:
            continue
        label = people.get(person, person) or '归属未明'
        if label == person:
            import re
            if re.fullmatch(r'[PS]\d+', person):
                label = f'入口临时对象{person}（仅该入口内的代号）'
        at = row.get('at')
        known = type(at) in (int, float) and math.isfinite(at) and unit in {'seconds', 'milliseconds'}
        if known and at > 0:
            continue
        age = abs(at) / (1000 if unit == 'milliseconds' else 1) if known else None
        when = f'入口判断前约{round(age)}秒' if known else '事件时间未知'
        visual = row.get('source') == 'visual_environment' or bool(row.get('environment'))
        if visual:
            label = '现场观察（非人物发言）'
        basis = row.get('basis') or ('视觉观察' if visual else '事件原文，交付状态未提供')
        from .scene_material import mark_evidence_role
        role = mark_evidence_role(row).get('evidence_role')
        if role == 'self_output':
            basis = '自身输出，仅记录已说，不证明交往成立；' + basis
        elif role == 'external_input' and not visual:
            basis = '外部原话，受话对象待结合问答判断；' + basis
        identity = (row.get('identity') or {}).get('certainty') or row.get('status') or '未提供'
        item = f'{when}，{label}（{basis}；人物可靠性：{identity}）：{row["text"]}'
        if size + len(item) > cap:
            continue  # Keep whole utterances, including qualifications.
        result.insert(0, item)
        size += len(item)
        if len(result) >= limit:
            break
    return tuple(result)


def preparation_text(snapshot, entry):
    selected = set(entry['process_refs'])
    # Keep pending participants for continuation safety, but do not send unrelated
    # identity decisions. Full entry and raw evidence remain with the caller.
    relevant = selected | set(entry['pending_refs'])
    preparation_entry = {**entry, 'items': [
        item for item in entry['items'] if f'I{item["i"]}' in relevant]}
    # No voice evidence, candidates or initial guesses cross the identity boundary.
    lines = [{k: v for k, v in row.items() if k not in
              {'p', 'name', 'continuity', 'recent_confirmed', 'identity', 'binding', 'short_voice_hint', '人物档案核对', '此前听写'}}
             for row in snapshot['lines'] if row['evidence_ref'] in selected]
    addresses = [{'person': item['person'], 'name': row.get('name', '')}
                 for item in preparation_entry['items'] for row in snapshot['lines']
                 if row['evidence_ref'] == f"I{item['i']}" and item.get('certainty') == 'confirmed'
                 and row.get('p') == item['person'] and row.get('name')]
    direct = entry.get('interaction') == 'direct'
    short = snapshot['short_chat'] if direct else {'allowed': False}
    if short.get('person') and any(item.get('certainty') != 'confirmed' for item in preparation_entry['items']
                                   if f'I{item["i"]}' in selected):
        short = {**{k: v for k, v in short.items() if k != 'person'},
                 'person': None, 'reason': '人物暂定，仅可用当前材料或通用知识短答，不用人物材料'}
    updates = [r for r in snapshot['events'] if r.get('kind') == 'understanding_update']
    events = [r for r in snapshot['events'] if r.get('kind') != 'understanding_update']
    return blocks([('可用称呼', addresses), ('本次处理原话', lines),
                   ('现场认识更新·有范围的解释', updates),
                   ('当前现场与新事件', {'scene': snapshot['scene'], 'events': events,
                    **({'answer_handling': snapshot['state']['answer_handling']}
                       if snapshot.get('state', {}).get('answer_handling') else {}),
                    **({'utterance_context': snapshot['state']['utterance_context']}
                       if snapshot.get('state', {}).get('utterance_context') else {})}),
                   ('入口结论', preparation_entry), ('环境场的待解疑问', snapshot.get('open_questions')),
                   ('处理许可与材料可用性', {'short_chat': short,
                    'waiting': snapshot['waiting'] if direct else {'allowed': False}, 'activity_state': snapshot.get('state', {}).get('state', 'unknown'),
                    **snapshot['availability']}),
                   ('有效观察', snapshot['environment']), ('入口视觉观察与新采样·附件状态按入口记录', snapshot.get('visual_field')),
                   ('任务材料范围', TASK_MATERIAL_SCOPE if snapshot['task_context'] else None),
                   ('相关任务', snapshot['task_context']),
                   ('材料范围', snapshot['scope'])])
