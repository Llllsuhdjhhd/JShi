"""JEV1_1 / JEV1_2, with an equivalent single-call combined protocol."""
from __future__ import annotations

from dataclasses import replace
from copy import copy
import json
import re
import unicodedata
from time import monotonic

from jshi.capabilities import bind_gate, confirm, describe
from jshi.core import SubjectState
from jshi.models import ModelRequest
from jshi.skill.base import parse_json_object, SkillError
from .jev_material import build_snapshot, entry_text, preparation_text, blocks, SHORT_REPLY_LEVELS, support_for_main
from .jev_prompts import ENTRY_INSTRUCTION, PREPARATION_INSTRUCTION, ENTRY_OUTPUT_RULES, PREPARATION_OUTPUT_RULES
from .jev_errors import JEVStaleError, failure_details


def short_reply_people_allowed(short, items, *, allow_unknown=False):
    # General replies carry no cached person material. Re-attribution by JEV
    # therefore need not force another main call; personal context stays bound.
    general = short.get('scope') == 'general' and short.get('person') is None and not short.get('recent')
    if allow_unknown and general and len(items) == 1 and items[0].speaker_level == '不确定':
        return True  # Single anonymous addressee, no personal facts; direction is checked separately.
    return bool(items) and all(i.speaker_level in SHORT_REPLY_LEVELS and
        (i.speaker_pick == short.get('person_code') or general) for i in items
    ) and len({i.speaker_pick for i in items}) == 1


def split_instruction():
    from .jev_prompts import SPLIT_FRONT_INSTRUCTION
    opening = ENTRY_INSTRUCTION.replace(
        '不生成回复；需要回应的内容交下一阶段准备。',
        '先独立完成入口结论；在下述front条件满足时给直接回答或主认知准备及短答，其余交下一阶段。')
    return opening + '\n\n' + SPLIT_FRONT_INSTRUCTION


def split_preparation_instruction():
    from .jev_prompts import SPLIT_MAIN_PREPARATION_INSTRUCTION
    return SPLIT_MAIN_PREPARATION_INSTRUCTION


def object_schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def text_schema(limit, *, minimum=0):
    return {'type': 'string', 'minLength': minimum, 'maxLength': limit}


def voice_interaction_origin(snapshot):
    """Independent material that can establish contact; never assistant output."""
    lines = [row for row in snapshot.get('lines', []) if row.get('source') != 'visual_environment']
    if not lines:
        return None
    names = [n for n in snapshot.get('state', {}).get('names', ['匠石']) if isinstance(n, str) and n.strip()]
    for row in lines:
        if row.get('source') not in {'voice', 'visual_environment'} or any(name in str(row.get('text', '')) for name in names):
            return {'text': str(row.get('text', ''))[:200], 'basis': '本批人类文字输入或称呼；仍须JEV判断是否在交往'}
    environment = snapshot.get('environment') or {}
    if (snapshot.get('availability', {}).get('image_available') or
            isinstance(environment, dict) and environment.get('status') not in {'description_stale', 'description_time_unknown'}
            and (environment.get('description') or environment.get('analysis'))):
        return {'text': '\n'.join(str(row.get('text', '')) for row in lines)[:200],
                'basis': '本批有有效视觉材料；仍须JEV核对是否面向设备交往'}
    return None


def voice_interaction_has_basis(snapshot):
    """A live ambient voice question alone cannot establish an addressee.

    This is a missing-evidence guard, not a positive wake-word decision. When
    any basis exists the model still compares side conversation and media.
    """
    lines = snapshot.get('lines', [])
    if not lines or any(row.get('source') != 'voice' for row in lines):
        return True
    state = snapshot.get('state', {})
    if voice_interaction_origin(snapshot) or state.get('interaction_origin'):
        return True
    names = [n for n in state.get('names', ['匠石']) if isinstance(n, str) and n.strip()]
    events = [r for r in snapshot.get('events', []) if r.get('scope') != 'previous_session']
    if any(name in str(row.get('text', '')) for name in names for row in events
           if row.get('p', row.get('who')) not in names
           and row.get('basis') in {'收到的原话', 'user_selected', 'voiceprint_match', 'unassigned_audio', 'jev_attribution', 'manual_annotation'}):
        return True
    return False


def preparation_schema():
    return object_schema({'route': {'enum': ['self_reply', 'main']},
                          'level': {'type': 'integer', 'enum': [1, 2, 3]},
                          'recall_memory': {'type': 'boolean'}, 'recall_query': text_schema(40),
                          'main_image': {'enum': ['omit', 'include']},
                          'reply': text_schema(160), 'waiting_reply': text_schema(16),
                          'reason': text_schema(100, minimum=1)})


def main_preparation_schema():
    # Stage two may acknowledge the wait, but cannot choose a direct answer.
    full = preparation_schema()['properties']
    return object_schema({key: full[key] for key in
                          ('level', 'recall_memory', 'recall_query', 'main_image', 'waiting_reply', 'reason')})


def waiting_speech_chars(text):
    # Punctuation expresses natural pauses; it is not additional spoken text.
    return sum(not c.isspace() and not unicodedata.category(c).startswith('P') for c in text)


def entry_schema(lines, refs):
    # Every code shown in the material is selectable; temporary voices are limited to tentative later.
    people = sorted({'unknown', *[r.get('p', 'unknown') for r in lines],
                     *[c['p'] for r in lines for c in r.get('candidates', [])]})
    item = object_schema({'i': {'type': 'integer', 'enum': [r['i'] for r in lines]},
                          'person': {'enum': people}, 'certainty': {'enum': ['confirmed', 'tentative', 'unknown']},
                          'why': text_schema(80, minimum=1)})
    item['properties']['score_override'] = {'type': 'boolean', 'description': '仅有现场反证需要修正三档分数确认时为true，why说明反证；短句、试用、旧门槛不足不是反证。'}
    current = [r['evidence_ref'] for r in lines]
    def references(values, minimum=0, maximum=None):
        return {'type': 'array', 'items': {'type': 'string', 'enum': values}, 'uniqueItems': True,
                'minItems': minimum, 'maxItems': maximum if maximum is not None else len(values)}
    result = object_schema({'interaction': {'enum': ['direct', 'uncertain', 'none'],
                                         'description': '是否向匠石交往，与姓名身份确定程度独立；不知道是谁也可以明确在呼唤匠石'},
                          'items': {'type': 'array', 'items': item, 'minItems': len(lines), 'maxItems': len(lines)},
                          'utterance_complete': {'enum': ['complete', 'incomplete', 'uncertain']},
                          'control': {'enum': ['keep', 'stop', 'redirect'],
                                      'description': '旧表达的处置。当前受话人接过话轮，无论是否说完都用redirect；附和、示意继续或无关旁聊用keep；明确制止或撤回参与用stop。'},
                          'route': {'enum': ['background', 'wait', 'prepare'],
                                    'description': '新发言的去向。接话已完整选prepare并在process_refs列出本句I引用；接话还需后文选wait并在pending_refs列出本句I引用；旁聊或无需应答的附和选background。'},
                          'process_refs': references(current), 'pending_refs': references(current),
                          'decision_reason': {**text_schema(120, minimum=1),
                                              'description': '有生成/播放时先说明原参与的外部依据是否仍成立，再说明本句去向；不能只写本句旁聊而省略原表达能否继续。'},
                          'decision_refs': references(sorted(refs), 1, 6)})
    result['properties'] = {'participation': object_schema({
        'basis': text_schema(160, minimum=1),
        'verdict': {'enum': ['continue', 'withdraw', 'uncertain', 'idle']}}), **result['properties']}
    result['required'].insert(0, 'participation')
    return result


def unlisted_people_unknown(data, schema):
    """An identity outside the shown candidates becomes unknown; other judgments stay."""
    try:
        allowed = set(schema['properties']['items']['items']['properties']['person']['enum'])
    except (KeyError, TypeError):
        return data, False
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        return data, False
    changed = False
    items = []
    for item in data['items']:
        if isinstance(item, dict) and isinstance(item.get('person'), str) and item['person'] not in allowed:
            item = {**item, 'person': 'unknown', 'certainty': 'unknown'}
            changed = True
        items.append(item)
    return ({**data, 'items': items}, True) if changed else (data, False)


def exact_identity_duplicates(data):
    """Only rows repeating the same judgement can be removed without inventing a choice.

    Rows differing only in the free-text reason keep the first reason.
    """
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        return data, False
    unique, seen = [], []
    for item in data['items']:
        key = {k: v for k, v in item.items() if k != 'why'} if isinstance(item, dict) else item
        if key not in seen:
            seen.append(key)
            unique.append(item)
    if len(unique) == len(data['items']):
        return data, False
    return {**data, 'items': unique}, True


def entry_route_conflicts(data, schema):
    """Remove a response-format echo and settle route conflicts that have one reading.

    Only interaction=none is settled: no-interaction input stays in the background.
    Conflicts for direct or uncertain input still fail validation.
    """
    if not isinstance(data, dict):
        return data, ()
    notes = []
    if data.get('decision_refs_note') == '' and 'decision_refs_note' not in schema['properties']:
        data = {k: v for k, v in data.items() if k != 'decision_refs_note'}
        notes.append('empty_reference_note')
    if data.get('type') in {'json_object', 'object'} and 'type' not in schema['properties']:
        data = {k: v for k, v in data.items() if k != 'type'}
        notes.append('response_format_echo')
    if data.get('interaction') == 'none':
        if data.get('route') == 'wait':
            data = {**data, 'route': 'background'}
            notes.append('none_not_waiting')
        if data.get('route') == 'background' and data.get('process_refs'):
            data = {**data, 'process_refs': []}
            notes.append('none_background_without_process')
    return data, tuple(notes)


def validate(value, schema, path='$'):
    """Validate the small exact schema used here, including booleans vs integers."""
    if 'anyOf' in schema:
        for option in schema['anyOf']:
            try:
                validate(value, option, path)
                return
            except ValueError:
                pass
        raise ValueError('JEV输出类型不符合Schema')
    kind = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool, 'null': type(None)}
    if kind and type(value) is not types[kind]:
        raise ValueError('JEV输出类型不符合Schema')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError('JEV输出枚举无效')
    if kind == 'object':
        if set(value) - set(schema['properties']) or set(schema.get('required', [])) - set(value):
            missing = sorted(set(schema.get('required', [])) - set(value))
            extra = sorted(set(value) - set(schema['properties']))
            raise ValueError(f'JEV输出字段缺失或多余：{path} missing={missing} extra={extra}')
        for key in value:
            validate(value[key], schema['properties'][key], f'{path}.{key}')
    elif kind in {'array', 'string'}:
        low, high = ('minItems', 'maxItems') if kind == 'array' else ('minLength', 'maxLength')
        if not schema.get(low, 0) <= len(value) <= schema.get(high, float('inf')):
            raise ValueError('JEV输出长度无效')
        if kind == 'array':
            if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
                raise ValueError('JEV引用重复')
            for index, v in enumerate(value):
                validate(v, schema['items'], f'{path}[{index}]')
        elif schema.get('minLength', 0) and not value.strip():
            raise ValueError('JEV依据为空')


def combined_instruction():
    # One output contract, not two complete instructions pasted together.
    from jshi.core.scene_updates import SCENE_UPDATE_READING
    def section(text, name, end):
        return text.split(f'【{name}】\n', 1)[1].split(f'【{end}】', 1)[0].strip()
    return ('【用途】\n你是匠石的JEV1合并判断。先完成入口判断，仅在route=prepare时完成回应准备。'
            '人物、交往和控制只判断一次；不调用工具、不修改档案。\n\n【先审查原表达】\n'
            + section(ENTRY_INSTRUCTION, '先审查原表达', '输入') + '\n\n【输入】\n'
            + section(ENTRY_INSTRUCTION, '输入', '目标任务') + '\n'
            + section(PREPARATION_INSTRUCTION, '输入', '目标任务').replace(
                'entry是本批入口结论', 'entry是你在本次请求内先完成的入口结论')
            + '\n\n【目标任务】\n入口判断：\n'
            + section(ENTRY_INSTRUCTION, '目标任务', '输出')
            + '\n\n仅当入口route=prepare时，使用其身份与范围继续回应准备：\n'
            + section(PREPARATION_INSTRUCTION, '目标任务', '输出')
            + '\n\n【输出】\n只输出Schema允许的一个JSON对象。顶层为入口结果；'
              'preparation仅在顶层route=prepare时填写回应准备对象，其余必须为null。'
              '两种route各属于自己的对象，不得互换。所有引用、人物范围及长度服从Schema。\n'
            + '入口字段关联约束：' + ENTRY_OUTPUT_RULES
            + '\n本合并对象另允许preparation字段，仍按上述条件填写或为null。'
            + '\n仅preparation内部的输出约束：' + PREPARATION_OUTPUT_RULES
            + '\n\n' + SCENE_UPDATE_READING)


def decide_serial(gate, subject_id, batch, context, delivery, *, overlap=False,
                  on_request=None, on_entry=None, is_current=None):
    from .jev import BatchDecision
    cooldown_owner = getattr(gate, '_cooldown_owner', gate)
    if gate.mode == 'decision':
        gate = copy(gate)
    stages, raw = [], ''
    current = is_current or (lambda: True)
    accepted = None
    entry = None
    mode = gate.mode if gate.mode in {'combined', 'decision'} else 'split'
    early_stop = None
    used_decision = False
    output_retry_used = False
    if mode == 'decision':
        gate._entry_deadline = monotonic() + 2 * gate.budget_s
    if monotonic() < cooldown_owner._unavailable_until:
        return BatchDecision(action='ignore', model_error=gate._unavailable_error,
            stage_records=({'stage': 'cooldown', 'mode': mode, 'status': 'failed',
                            'error_kind': 'cooldown', 'error': gate._unavailable_error},))
    if overlap:
        batch = [{**r, 'who': 'unknown', 'candidates': [], 'overlap': True,
                  'voice_evidence': {'strength': 'unavailable', 'basis': '重叠音频'}}
                 if r.get('overlap', True) else r for r in batch]
    contextual = set(re.findall(r'(?<![A-Za-z0-9_])P\d+(?![A-Za-z0-9_])', delivery.get('jev_scene', ''))) & set(delivery.get('people', {}))
    if contextual:
        batch = [{**r, 'candidates': [*r.get('candidates', []), *[
            {'who': p, 'source': 'scene', 'names': [delivery['people'][p]]} for p in sorted(contextual)
            if p not in {c['who'] for c in r.get('candidates', [])}]]}
            if r.get('person_scope') != 'unaligned_cloud_span' else r for r in batch]
    thin, payload, _, source_ids = gate._build_material(batch, context, delivery)
    snapshot = build_snapshot(payload, batch, delivery, source_ids=source_ids)
    main_support = support_for_main(snapshot)
    refs = {r['evidence_ref'] for r in thin}
    if (snapshot.get('visual_field') or {}).get('待判断的视觉线索'):
        refs.add('V0')
    refs.update(r.get('ref', r.get('evidence_ref')) for r in snapshot['events'])
    refs.update(r.get('ref') for r in snapshot['task_context'])
    refs.update(re.findall(r'(?<![A-Za-z0-9_])E\d+(?![A-Za-z0-9_])', snapshot['scene']))
    refs.discard(None)
    schema = entry_schema(thin, refs)
    if mode == 'split':
        schema['properties']['front'] = {'anyOf': [preparation_schema(), {'type': 'null'}]}
    if mode == 'combined':
        schema['properties']['preparation'] = {'anyOf': [preparation_schema(), {'type': 'null'}]}
        schema['required'].append('preparation')

    from jshi.core.person_names import PersonNames
    names = PersonNames(delivery.get('named_people', {}))

    def call(stage, system, user, output, *, retry_budget=None):
        nonlocal raw, output_retry_used
        raw = ''
        if not current():
            raise JEVStaleError('JEV材料或播放代次已失效')
        user = names.material(user)
        request = ModelRequest(purpose=stage, input_text=user, persona_user_text=user,
            subject_state=SubjectState(subject_id, '匠石', stage),
            system_extra=system + '\nJSON Schema：' + json.dumps(names.schema(output), ensure_ascii=False, separators=(',', ':')))
        request = bind_gate(request, gate, batch, delivery)
        started = monotonic()
        record = {'stage': stage, 'mode': mode, 'status': 'failed'}
        stages.append(record)
        phase = 'request_record'
        retry_control = False
        try:
            if on_request:
                on_request(request)
            phase = 'model_call'
            attempt_gate = gate
            if retry_budget is not None:
                attempt_gate = copy(gate)
                attempt_gate.budget_s = retry_budget
                record['attempt'] = 2
            response = attempt_gate._generate_gate(request)
            record['model'] = response.model
            metadata = getattr(response, 'metadata', {}) or {}
            record['finish_reason'] = metadata.get('finish_reason')
            record['response_format'] = metadata.get('response_format')
            raw = response.text
            phase = 'output_json'
            data = names.value(parse_json_object(raw), reverse=True)
            phase = 'output_schema'
            # Some JSON-mode responses echo the transport's format marker.
            # It carries no decision. Remove only this exact, undeclared marker;
            # validate every actual decision field as usual and retain raw text.
            if (isinstance(data, dict) and data.get('type') == 'json_object'
                    and 'type' not in output.get('properties', {})):
                data = {k:v for k,v in data.items() if k != 'type'}
                record['normalization'] = 'transport_json_object_marker'
            if isinstance(data, dict) and '_extra' in data and data['_extra'] is None and '_extra' not in output.get('properties', {}):
                data = {k: v for k, v in data.items() if k != '_extra'}
                record['normalization'] = ','.join(filter(None, (record.get('normalization'), 'empty_extra_marker')))
            if stage in {'voice_jev', 'voice_jev_entry', 'voice_jev_identity'}:
                data, repaired = exact_identity_duplicates(data)
                if repaired:
                    record['normalization'] = 'identical_identity_rows'
                data, unlisted = unlisted_people_unknown(data, output)
                if unlisted:
                    record['normalization'] = ','.join(filter(None, (record.get('normalization'), 'unlisted_person_unknown')))
            if stage in {'voice_jev', 'voice_jev_entry'}:
                # A split fast reply cannot speak over playback. Its wording
                # (including an overlong reply) must not veto the entry control.
                if (mode == 'split' and stage == 'voice_jev_entry' and isinstance(data, dict)
                        and data.get('route') == 'prepare' and isinstance(data.get('front'), dict)
                        and data['front'].get('route') == 'self_reply'
                        and delivery.get('state') in {'playing', 'paused', 'queued'}):
                    data = {**data, 'front': None}
                    record['front_deferred'] = 'active_playback'
                if isinstance(data, dict) and data.get('control') not in ('keep', 'stop', 'redirect'):
                    # Only control may be missing/invalid. Never guess identity,
                    # references, routes or a combined preparation result.
                    fallback = {**data, 'control': 'keep'}
                    validate(fallback, output)
                    record['control_fallback'] = {'original': data.get('control'), 'replacement': 'keep'}
                    if delivery.get('state') in {'idle', 'completed'}:
                        data = fallback
                        record['control_fallback']['applied'] = True
                    else:
                        retry_control = True
                        record['control_fallback']['applied'] = False
                        raise ValueError('JEV控制无效；当前非明确空闲，重新判断，不执行控制')
                data, notes = entry_route_conflicts(data, output)
                if notes:
                    record['normalization'] = ','.join(filter(None, (record.get('normalization'), *notes)))
                if isinstance(data, dict) and 'participation' not in data:
                    retry_control = True
                    raise ValueError('JEV缺少原表达参与依据判断，不能默认继续')
            validate(data, output)
            verdict = (data.get('participation') or {}).get('verdict')
            if (verdict == 'continue' and data.get('interaction') == 'direct'
                    and data.get('control') == 'redirect' and data.get('route') == 'prepare'
                    and data.get('utterance_complete') == 'incomplete'
                    and not data['process_refs'] and data['pending_refs']
                    and delivery.get('state') in {'playing', 'paused'}):
                # The listener took the floor, but selected nothing to answer.
                data['route'] = 'wait'
                for key in ('front', 'preparation'):
                    if key in data:
                        data[key] = None
                record['participation_control'] = 'redirect_wait'
            if (verdict == 'continue' and data.get('interaction') == 'none'
                    and data.get('control') == 'stop' and data.get('route') == 'prepare'):
                # Neither judgment supports stopping a valid answer or accepting
                # a third party's instruction. A withdrawal remains independent.
                data.update(control='keep', route='background', process_refs=[], pending_refs=[],
                            decision_reason='程序核对：原交往仍成立，本批未向匠石交往，保留背景。')
                for key in ('front', 'preparation'):
                    if key in data:
                        data[key] = None
                record['participation_control'] = 'continue_background'
            if stage in {'voice_jev', 'voice_jev_entry'} and (verdict == 'withdraw' or
                    verdict == 'uncertain' and delivery.get('state') in {'thinking', 'playing', 'paused', 'queued'}):
                # A semantic withdrawal cannot keep old generation/queue alive.
                data['control'] = 'stop'
                if data['route'] == 'wait':
                    data.update(route='background', pending_refs=[], process_refs=[])
                for key in ('front', 'preparation'):
                    if key in data and data['route'] != 'prepare':
                        data[key] = None
                record['participation_control'] = verdict + '_stop'
            if not current():
                raise JEVStaleError('JEV返回结果已过期')
            record.update(status='completed', raw=raw)
            return data
        except Exception as exc:
            record.update(failure_details(exc, phase), raw=raw)
            remaining = gate.budget_s - (monotonic() - started)
            if ((phase == 'output_json' and isinstance(exc, SkillError) or retry_control)
                    and not output_retry_used and remaining > .1 and current()):
                # One fresh generation, never string repair or schema coercion.
                # No controls have been applied at this point. Keep both attempts.
                output_retry_used = True
                record.update(status='retried', ms=round((monotonic()-started)*1000,1))
                return call(stage, system, user, output, retry_budget=remaining)
            raise
        finally:
            record.setdefault('ms', round((monotonic() - started) * 1000, 1))

    def native_decision(bridge, material, purpose, **options):
        request = bind_gate(ModelRequest(purpose=purpose, input_text=material,
                            subject_state=SubjectState(subject_id, '匠石', purpose)), gate, batch, delivery)
        state = {'material': names.material(material) + '\n\n【当前部署的身份与能力】\n' + describe(request)}
        if 'questions' not in options and len(json.dumps(state, ensure_ascii=False)) > 24000:
            raise ValueError('material_budget')
        result, config = bridge(state, deadline=gate._entry_deadline, **options)
        if result.status == 'success':
            confirm(getattr(gate, 'capability_process', None), request, getattr(gate, 'capability_activity', ''))
        return result, config

    def decision_entry():
        nonlocal early_stop, accepted, used_decision
        from jshi.decision.entry_policy import entry_action
        from .jev_prompts import identity_instruction
        fallback = 'unsupported_scope'
        # First release supports one expression only; never infer same person from track.
        bridge = delivery.get('_decision_entry')
        # An explicitly packed visual field supplies text to the decision bridge,
        # including when the host has a completed photo for main cognition.
        unsupported_media = ((snapshot['environment'] and not snapshot.get('visual_field')) or
                             any(p.get('kind') not in {'audio', 'text'} for p in snapshot['media']))
        if getattr(bridge, 'protocol', '') == 'native-v3':
            from jshi.decision.jev_native import entry_questions, decode_entry
            try:
                if unsupported_media or snapshot['scope'].get('unprovided_events'):
                    raise ValueError('unsupported_media_or_scope')
                named_lines = names.value(thin)
                questions = entry_questions(named_lines, names.schema(schema))
                result, config = native_decision(bridge, entry_text(snapshot), 'voice_jev_entry', questions=questions)
                stages.append({'stage': 'decision_entry', 'mode': mode, 'status': result.status,
                               'model': result.model, 'ms': result.elapsed_ms, 'answers': dict(result.answers)})
                if not current(): raise JEVStaleError('JEV决策返回已失效')
                fields = names.value(decode_entry(result, names.value(snapshot['lines']), questions, config['entry_thresholds'][config['provider']]['address']), reverse=True)
                validate(fields, schema)
                gate._from_current(fields['items'], batch, '')
                used_decision = True
                bridge.report('decision', '')
                return fields
            except JEVStaleError:
                raise
            except Exception as exc:
                stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                               'actual_mode': 'split', 'reason': type(exc).__name__ + ':' + str(exc)})
                bridge.report('split', type(exc).__name__)
                return call('voice_jev_entry', ENTRY_INSTRUCTION, entry_text(snapshot), schema)
        if len(batch) == 1 and not overlap and not unsupported_media and not snapshot['scope'].get('unprovided_events') and bridge:
            if not current():
                raise JEVStaleError('JEV决策材料已失效')
            state = {'material': names.material(entry_text(snapshot))}
            if len(json.dumps(state, ensure_ascii=False)) <= 24000:
                try:
                    result, config = native_decision(bridge, entry_text(snapshot), 'voice_jev_entry')
                    fields = entry_action(result, [r['evidence_ref'] for r in thin],
                                          config['entry_thresholds'][config['provider']])
                    fallback = result.reason or 'uncertain_or_conflicting'
                    stages.append({'stage': 'decision_entry', 'mode': mode, 'status': result.status,
                                   'provider': result.provider, 'model': result.model, 'ms': result.elapsed_ms,
                                   'answers': dict(result.answers), 'fallback_reason': fallback if fields is None else ''})
                    if not current():
                        raise JEVStaleError('JEV决策返回已失效')
                    if fields is not None:
                        # Stop promptly without waiting for name recognition. Host callback is the
                        # sole control owner; remember its receipt across identity and fallback.
                        if fields['control'] == 'stop' and on_entry:
                            provisional = BatchDecision(action='stop', control='stop', route='background')
                            receipt = on_entry(provisional)
                            if receipt is False:
                                raise JEVStaleError('停止许可已失效')
                            early_stop = receipt if receipt is not None else True
                            accepted = replace(provisional, control_applied=type(receipt) is int,
                                               applied_epoch=receipt if type(receipt) is int else None)
                        bound = {r['n']: gate._selected_text(r) for r in batch}
                        if all(bound.values()):
                            people = [{'i': n, 'person': p, 'certainty': 'confirmed',
                                       'why': '文字输入由用户选择人物'} for n, p in bound.items()]
                        else:
                            identity_schema = object_schema({'items': schema['properties']['items'],
                                                            'source_conflict': {'type': 'boolean'}})
                            identity = call('voice_jev_identity', identity_instruction(),
                                            entry_text(snapshot) + '\n\n' + blocks([('待核对的入口假设', fields)]), identity_schema)
                            # Validate per-sentence candidates before committing any identity.
                            gate._from_current(identity['items'], batch, '')
                            if identity['source_conflict']:
                                raise ValueError('人物或媒体来源改变交往判断')
                            people = identity['items']
                        assembled = dict(fields, items=people, participation={
                            'basis': '决策入口控制选择；实际证据见阶段记录',
                            'verdict': 'withdraw' if fields['control'] == 'stop' else 'continue'})
                        validate(assembled, schema)
                        used_decision = True
                        if hasattr(bridge, 'report'):
                            bridge.report('decision', '')
                        return assembled
                except JEVStaleError:
                    raise
                except Exception as exc:
                    fallback = type(exc).__name__
            else:
                fallback = 'material_budget'
        elif not bridge:
            fallback = 'host_bridge_unavailable'
        stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                       'actual_mode': 'split', 'reason': fallback})
        if hasattr(bridge, 'report'):
            bridge.report('split', fallback)
        value = call('voice_jev_entry', ENTRY_INSTRUCTION, entry_text(snapshot), schema)
        if early_stop is not None:
            value['control'] = 'stop'
            if value['route'] == 'wait':
                value['route'] = 'background'
            value['decision_reason'] = '已执行停止；' + value['decision_reason'][:110]
        return value

    try:
        if mode == 'decision':
            entry = decision_entry()
            preparation = None
        elif mode == 'combined':
            user = entry_text(snapshot) + '\n\n' + blocks([
                ('回应许可与材料可用性', {'short_chat': snapshot['short_chat'],
                 'waiting': snapshot['waiting'], **snapshot['availability']})])
            entry = call('voice_jev', combined_instruction(), user, schema)
            preparation = entry.pop('preparation')
        else:
            user = entry_text(snapshot) + '\n\n' + blocks([
                ('回应许可与材料可用性', {'short_chat': snapshot['short_chat'],
                 'waiting': snapshot['waiting'], **snapshot['availability']})])
            entry = call('voice_jev_entry', split_instruction(), user, schema)
            preparation = entry.pop('front', None)
        accepted = gate._from_current(entry['items'], batch, '')
        # Carry the program's acoustic confirmation to preparation and main,
        # rather than leaving a contradictory model identity in shared material.
        entry['items'] = [{'i': i.n, 'person': i.speaker_pick,
            'certainty': {'确定': 'confirmed', '可能': 'tentative', '不确定': 'unknown'}[i.speaker_level],
            'why': i.speaker_reason,
            **({'score_override': True} if any(r.get('i') == i.n and r.get('score_override') is True for r in entry['items']) else {})}
            for i in accepted.items]
        bound = {r['n']: gate._selected_text(r) for r in batch if gate._selected_text(r)}
        if bound:
            accepted = replace(accepted, items=tuple(replace(i, speaker_pick=bound[i.n],
                speaker_level='确定', speaker_reason='文字输入由用户选择人物',
                to_jiangshi='yes', relevance='related') if i.n in bound else i for i in accepted.items))
            entry['items'] = [{'i': i.n, 'person': i.speaker_pick,
                'certainty': {'确定': 'confirmed', '可能': 'tentative', '不确定': 'unknown'}[i.speaker_level],
                'why': i.speaker_reason} for i in accepted.items]
            if len(bound) == len(batch) and not used_decision:
                entry['interaction'] = 'direct'
                if entry['control'] != 'stop' and entry['route'] == 'background' and entry['utterance_complete'] != 'incomplete':
                    entry['route'] = 'prepare'
                    entry['process_refs'] = [f'I{r["n"]}' for r in batch]
                    if delivery.get('state') not in {'thinking', 'playing', 'paused', 'queued'}:
                        entry['control'] = 'redirect'
        # Playback control has its own validity boundary. A downstream routing
        # contradiction must not swallow a valid stop grounded in this batch.
        handoff_wait = entry['control'] == 'redirect' and entry['route'] == 'wait'
        if (entry['route'] == 'prepare' or handoff_wait) and entry['control'] != 'stop' and not voice_interaction_has_basis(snapshot):
            stages.append({'stage': 'interaction_grounding', 'mode': mode, 'status': 'background',
                           'reason': '环境语音只有对人提问，未提供称呼、有效视觉或既有匠石交往依据'})
            entry.update(interaction='none', route='background', control='keep', process_refs=[], pending_refs=[],
                         decision_reason='缺少与匠石交往的具体依据，保留原话为背景')
            preparation = None
        current_refs = {f'I{r["n"]}' for r in batch if r.get('source') != 'visual_environment'}
        if (early_stop is None and entry['control'] == 'stop'
                and current_refs.intersection(entry['decision_refs'])):
            if not current():
                raise JEVStaleError('停止许可已失效')
            stopping = replace(accepted, action='stop', control='stop', route='background',
                entry_route='background', interaction=entry['interaction'],
                utterance_complete=entry['utterance_complete'],
                reason=entry['decision_reason'], decision_reason=entry['decision_reason'],
                decision_refs=tuple(entry['decision_refs']))
            receipt = on_entry(stopping) if on_entry else None
            if receipt is False:
                raise JEVStaleError('停止许可已失效')
            early_stop = receipt if receipt is not None else True
            accepted = replace(stopping, control_applied=type(receipt) is int,
                               applied_epoch=receipt if type(receipt) is int else None)
        process, pending = tuple(entry['process_refs']), tuple(entry['pending_refs'])
        route, control = entry['route'], entry['control']
        if route == 'wait' and control == 'redirect':
            before = snapshot['state'].get('expression_under_review', {}).get('before_playback', ())
            if (snapshot['state'].get('state') not in {'playing', 'paused'}
                    or entry['interaction'] != 'direct' or entry['utterance_complete'] == 'complete' or process
                    or not ((set(pending) & current_refs & set(entry['decision_refs'])) - set(before))):
                raise ValueError('等待接话缺少当前播放中的直接插话依据')
        if (route == 'prepare' and not process or route == 'wait' and not pending
                or route == 'background' and process
                or entry['utterance_complete'] == 'incomplete' and route == 'prepare'
                or route == 'background' and control == 'redirect'
                or control == 'stop' and route == 'wait'
                or entry['interaction'] == 'none' and route == 'wait'
                or route == 'prepare' and entry['interaction'] == 'none' and control != 'stop'):
            raise ValueError('JEV入口范围、完整度或控制矛盾')
        accepted = replace(accepted, interaction=entry['interaction'], control=control,
            action='stop' if control == 'stop' and route != 'prepare' else 'respond' if route == 'prepare' else 'ignore',
            entry_route=route, route='main' if route == 'prepare' else route,
            utterance_complete=entry['utterance_complete'], process_refs=process, pending_refs=pending,
            decision_reason=entry['decision_reason'], decision_refs=tuple(entry['decision_refs']),
            reason=entry['decision_reason'], silent_operation=control == 'stop' and route == 'prepare')
        # Exclude unfinished inputs from downstream rendering; keep identity judgments intact.
        selected = set(process)
        accepted = replace(accepted, items=tuple(replace(i, to_jiangshi='no', relevance='unrelated')
                           if route == 'prepare' and f'I{i.n}' not in selected else i for i in accepted.items))
        if early_stop is not None:
            accepted = replace(accepted, control_applied=type(early_stop) is int,
                               applied_epoch=early_stop if type(early_stop) is int else None)
        if on_entry and early_stop is None:
            state = on_entry(accepted)
            if state is False:
                raise RuntimeError('JEV入口结果已失效')
            if type(state) is int:
                accepted = replace(accepted, control_applied=True, applied_epoch=state)
        if route != 'prepare':
            if preparation is not None:
                raise ValueError('背景或等待不能附带回应准备')
            return replace(accepted, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
        if mode == 'split' and preparation is not None:
            if (control == 'stop' or entry['interaction'] != 'direct'
                    or entry['utterance_complete'] != 'complete' or overlap or pending
                    or preparation['route'] == 'self_reply' and
                    snapshot['state'].get('state') in {'thinking', 'playing', 'paused', 'queued'}):
                preparation = None
                stages.append({'stage':'split_front','mode':mode,'status':'deferred',
                               'reason':'当前控制、完整度或忙碌状态需要继续准备'})
            else:
                stages.append({'stage':'split_front','mode':mode,'status':'accepted',
                               'route':preparation['route']})
        native_prepare = False
        bridge = delivery.get('_decision_entry')
        if mode == 'decision' and used_decision and getattr(bridge, 'protocol', '') == 'native-v3':
            from jshi.decision.jev_native import PREPARE, decode_prepare, REPLY_INSTRUCTION
            try:
                result, config = native_decision(bridge, preparation_text(snapshot, entry), 'voice_jev_prepare', questions=PREPARE)
                stages.append({'stage': 'decision_prepare', 'mode': mode, 'status': result.status,
                               'model': result.model, 'ms': result.elapsed_ms, 'answers': dict(result.answers)})
                if not current(): raise JEVStaleError('JEV准备返回已失效')
                preparation = decode_prepare(result, config['entry_thresholds'][config['provider']]['address'])
                if preparation['route'] == 'self_reply':
                    chosen = [i for i in accepted.items if f'I{i.n}' in selected]
                    short = snapshot['short_chat']
                    if not (short.get('allowed') is True and entry['interaction'] == 'direct'
                            and (control == 'redirect' or control == 'keep' and snapshot['state'].get('state') in {'completed', 'idle'})
                            and not overlap and not pending and chosen
                            and short_reply_people_allowed(short, chosen)
                            and all(r.get('source') != 'visual_environment' for r in batch)):
                        raise ValueError('short_reply_permission')
                    generated = call('voice_jev_reply', REPLY_INSTRUCTION,
                                     preparation_text(snapshot, entry), object_schema({'reply': text_schema(160, minimum=1)}))
                    preparation['reply'] = generated['reply']
                validate(preparation, preparation_schema())
                native_prepare = True
            except JEVStaleError:
                raise
            except Exception as exc:
                stages.append({'stage': 'decision_prepare_fallback', 'mode': mode, 'status': 'fallback',
                               'reason': type(exc).__name__ + ':' + str(exc)})
        if preparation is None and not native_prepare:
            preparation = call('voice_jev_prepare', split_preparation_instruction() if mode == 'split' else PREPARATION_INSTRUCTION,
                               preparation_text(snapshot, entry, main_only=mode == 'split'),
                               main_preparation_schema() if mode == 'split' else preparation_schema())
            if mode == 'split':
                preparation = {**preparation, 'route': 'main', 'reply': ''}
        if not isinstance(preparation, dict):
            raise ValueError('合并判断缺少回应准备')
        hint = {'level': preparation['level'], 'needs': [], 'recall_memory': preparation['recall_memory'],
                'main_image': preparation['main_image']}
        query = preparation.get('recall_query', '').strip()
        if preparation['recall_memory'] and query:
            hint['recall_query'] = query
        if not snapshot['availability']['image_available']:
            hint['main_image'] = 'omit'
        short, waiting = snapshot['short_chat'], snapshot['waiting']
        selected_items = [i for i in accepted.items if f'I{i.n}' in selected]
        person_allowed = short_reply_people_allowed(short, selected_items, allow_unknown=mode == 'split')
        direct_allowed = (short.get('allowed') is True and entry['interaction'] == 'direct'
            and (control == 'redirect' or control == 'keep' and snapshot['state'].get('state') in {'completed', 'idle'})
            and not overlap and not pending
            and all(r.get('source') != 'visual_environment' for r in batch)
            and person_allowed
            and {k: v for k, v in hint.items() if k != 'recall_query'}
                == {'level': 3, 'needs': [], 'recall_memory': False, 'main_image': 'omit'})
        direct = preparation['reply'].strip() if preparation['route'] == 'self_reply' and direct_allowed else ''
        if preparation['route'] == 'self_reply' and not direct_allowed:
            checks = {
                'short_chat_permission': short.get('allowed') is True,
                'direct_interaction': entry['interaction'] == 'direct',
                'playback_control': control == 'redirect' or control == 'keep' and snapshot['state'].get('state') in {'completed','idle'},
                'no_overlap': not overlap, 'no_pending_inputs': not pending,
                'not_visual_environment': all(r.get('source') != 'visual_environment' for r in batch),
                'selected_person_matches_permission': person_allowed,
                'simple_without_extra_material': {k:v for k,v in hint.items() if k != 'recall_query'} ==
                    {'level':3,'needs':[],'recall_memory':False,'main_image':'omit'}}
            stages.append({'stage':'short_reply_permission','mode':mode,'status':'blocked',
                           'reasons':[key for key,passed in checks.items() if not passed]})
        route = 'self_reply' if direct else 'main'
        brief = ''
        budget = waiting.get('levels', {}).get(f'L{hint["level"]}', {})
        if (route == 'main' and waiting.get('allowed') is True
                and (control == 'redirect' or control == 'keep' and snapshot['state'].get('state') in {'completed', 'idle'})
                and entry['interaction'] == 'direct' and not pending and not overlap
                and budget.get('expected_seconds', 0) >= 1.5
                and len(preparation['waiting_reply'].strip()) <= 16
                and 0 < waiting_speech_chars(preparation['waiting_reply']) <= budget.get('max_chars', 0)):
            brief = preparation['waiting_reply'].strip()
        if accepted.silent_operation:
            route, direct, brief = 'main', '', ''
            hint['level'] = 1
        if preparation.get('waiting_reply') and not brief:
            stages.append({'stage': 'waiting_reply_permission', 'mode': mode, 'status': 'blocked',
                           'reason': '短答不符合当前交往、播放许可或时长预算'})
        return replace(accepted, route=route, direct_reply=direct, waiting_reply=brief,
                       main_prompt_hint=hint, needs_main_review=route == 'main',
                       stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
    except Exception as exc:
        status = getattr(exc, 'status', None) or getattr(exc, 'code', None)
        if status in {401, 402, 403}:
            cooldown_owner._unavailable_until = monotonic() + 60
            cooldown_owner._unavailable_error = f'{type(exc).__name__}: HTTP {status}'
        details = failure_details(exc, 'routing')
        if not stages or stages[-1]['status'] != 'failed':
            stages.append(dict(stage='routing', mode=mode, status='failed', **details))
        message = details['error']
        if accepted is not None:
            # Keep valid identity and already-applied controls; a failed preparation never speaks.
            return replace(accepted, action='stop' if accepted.control == 'stop' else 'ignore',
                route='background', direct_reply='', waiting_reply='', main_prompt_hint=None,
                routing_error=message, model_error=message, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
        action, reason = gate._unavailable_hold(delivery, batch_reason='JEV1_1未能判断')
        items = gate._items_for(batch, 'no', reason)
        items = tuple(replace(i, speaker_pick=gate._selected_text(r), speaker_level='确定',
                              speaker_reason='文字输入由用户选择人物') if gate._selected_text(r) else i
                      for i, r in zip(items, batch))
        return BatchDecision(action=action, reason=reason, items=items, route='background', control='keep',
                             model_error=message, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
