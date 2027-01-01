"""Judge an incoming batch and settle its response or handoff."""
from __future__ import annotations

from dataclasses import replace
from copy import copy, deepcopy
import json
import math
import re
import unicodedata
from time import monotonic

from jshi.capabilities import bind_gate, confirm, describe
from jshi.core import SubjectState
from jshi.models import ModelRequest
from jshi.skill.base import parse_json_object, SkillError
from .jev_material import build_snapshot, entry_text, preparation_text, blocks, SHORT_REPLY_LEVELS, support_for_main
from .jev_work import THINKING_TURN, handoff_instruction, handoff_material, read_work, reconcile_wait
from .jev_prompts import ENTRY_INSTRUCTION
from .jev_combined import (COMPACT_DIRECT, can_stream_reply, combined_instruction, entry_field, entry_snapshot,
                           expand_preparation, explicit_deferral, introduction_invitation, place_confirmed,
                           unfinished_selection, related_tasks)
from .jev_errors import JEVStaleError, failure_details
from .interaction import (current_place_question, explicit_person_review, remember_previous,
                          requires_visual_grounding, unverified_record_claim)
from jshi.situation.place_read import room_recall_kind


def short_reply_people_allowed(short, items, *, allow_unknown=False):
    # General replies carry no cached person material. Re-attribution by JEV
    # therefore need not force another main call; personal context stays bound.
    general = short.get('scope') == 'general' and short.get('person') is None and not short.get('recent')
    if allow_unknown and general and len(items) == 1 and items[0].speaker_level == '不确定':
        return True  # Single anonymous addressee, no personal facts; direction is checked separately.
    return bool(items) and all(i.speaker_level in SHORT_REPLY_LEVELS and
        (i.speaker_pick == short.get('person_code') or general) for i in items
    ) and len({i.speaker_pick for i in items}) == 1


def split_instruction(*, compact=False):
    from .jev_prompts import split_entry_instruction
    return split_entry_instruction(compact=compact)


def object_schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def text_schema(limit, *, minimum=0):
    return {'type': 'string', 'minLength': minimum, 'maxLength': limit}


def observed_speech(batch, refs):
    return [row['text'] for row in batch if row.get('_has_speech_observation') and f"I{row['n']}" in refs]


def voice_interaction_origin(snapshot, *, text_only=False, observed=()):
    """Independent material that can establish contact; never assistant output."""
    lines = [row for row in snapshot.get('lines', []) if row.get('source') != 'visual_environment']
    if not lines:
        return None
    names = [n for n in snapshot.get('state', {}).get('names', ['匠石']) if isinstance(n, str) and n.strip()]
    for row in lines:
        if row.get('source') not in {'voice', 'visual_environment'} or any(name in str(row.get('text', '')) for name in names):
            return {'text': str(row.get('text', ''))[:200], 'basis': '本批人类文字输入或称呼；仍须JEV判断是否在交往'}
    if snapshot.get('current_image') and len(lines) == 1:
        return {'text': str(lines[0].get('text', ''))[:200], 'basis': '本句已结合当轮原图判断交往方向'}
    if observed:
        return {'text': '\n'.join(observed)[:200], 'basis': '本句有同期独立画面描述，交往方向由快思考结合原话判断'}
    environment = snapshot.get('environment') or {}
    current_environment = (isinstance(environment, dict) and environment.get('status')
                           not in {'description_stale', 'description_time_unknown'})
    analysis = (environment.get('analysis') or ()) if current_environment else ()
    if text_only:
        from jshi.vision.jev_field import has_current_observation
        has_visual_evidence = has_current_observation(snapshot.get('visual_field'))
        analysis = any(row.get('status') == 'completed' and row.get('result')
                       for row in analysis if isinstance(row, dict))
    else:
        has_visual_evidence = snapshot.get('availability', {}).get('image_available')
    if has_visual_evidence or current_environment and (environment.get('description') or analysis):
        return {'text': '\n'.join(str(row.get('text', '')) for row in lines)[:200],
                'basis': '本批有有效视觉材料；仍须JEV核对是否面向设备交往'}
    return None


def voice_interaction_has_basis(snapshot, *, text_only=False, observed=()):
    """A live ambient voice question alone cannot establish an addressee.

    This is a missing-evidence guard, not a positive wake-word decision. When
    any basis exists the model still compares side conversation and media.
    """
    lines = snapshot.get('lines', [])
    if not lines or any(row.get('source') != 'voice' for row in lines):
        return True
    state = snapshot.get('state', {})
    if voice_interaction_origin(snapshot, text_only=text_only, observed=observed) or state.get('interaction_origin'):
        return True
    names = [n for n in state.get('names', ['匠石']) if isinstance(n, str) and n.strip()]
    events = [r for r in snapshot.get('events', []) if r.get('scope') != 'previous_session']
    if any(name in str(row.get('text', '')) for name in names for row in events
           if row.get('p', row.get('who')) not in names
           and row.get('basis') in {'收到的原话', 'user_selected', 'voiceprint_match', 'unassigned_audio', 'jev_attribution', 'manual_annotation'}):
        return True
    return False


def preparation_schema(*, embedded=False):
    # route then reply, so a stream can speak once the sentence closes and keep writing the rest.
    schema = object_schema({'route': {'enum': ['self_reply', 'main']},
                            'reply': text_schema(160), 'waiting_reply': text_schema(16),
                            'level': {'type': 'integer', 'enum': [1, 2, 3]},
                            'recall_memory': {'type': 'boolean'}, 'recall_query': text_schema(40),
                            'main_image': {'enum': ['omit', 'include']},
                            'reason': text_schema(100, minimum=0 if embedded else 1)})
    if embedded:
        # The entry already requires decision_reason. Older replies may also carry this note.
        schema['required'].remove('reason')
    return schema


def handoff_schema():
    fields = preparation_schema()['properties']
    return object_schema({key: value for key, value in fields.items() if key not in {'route', 'reply'}})


def waiting_speech_chars(text):
    # Punctuation expresses natural pauses; it is not additional spoken text.
    return sum(not c.isspace() and not unicodedata.category(c).startswith('P') for c in text)


def has_visual_alternative(lines):
    for line in lines:
        joint = line.get('joint_evidence') or {}
        confirmed = (joint.get('confirmation') or {}).get('p')
        if confirmed and not joint.get('confirmation_conflict') and any(
                c.get('source') == 'visual_presence' and c.get('p') not in (None, '', 'unknown', confirmed)
                for c in line.get('candidates', ())):
            return True
    return False


FACE_BINDING_TASK = (
    '这轮还有一项单独决定：是否把面孔长期绑定到人物档案。先通读本句 text，再看已播原话和同期观察。'
    '辨清两个问题：称呼指谁？答话者对“这就是我”的态度是什么？'
    '即使声纹吻合、眼前人看着镜头指向自己，也只能帮助确定谁在说话。'
    '对方把名字归给他人、纠正猜测或拒绝承认时选 decline。原话含混可选 ask 或 defer。'
    '只有名字指答话者本人且他承认这层身份时才选 bind；逐字引用本句表达这一含义的完整分句作为 quote，'
    '保留否定、转折和归属对象。判断整句意思，允许自然的间接承认。')


def entry_schema(lines, refs, *, why_limit=120):
    # Every code shown in the material is selectable; temporary voices are limited to tentative later.
    people = sorted({'unknown', *[r.get('p', 'unknown') for r in lines],
                     *[c['p'] for r in lines for c in r.get('candidates', [])]})
    item = object_schema({'i': {'type': 'integer', 'enum': [r['i'] for r in lines]},
                          'person': {'enum': people}, 'certainty': {'enum': ['confirmed', 'tentative', 'unknown']},
                          'why': text_schema(why_limit, minimum=1)})
    item['properties']['score_override'] = {'type': 'boolean', 'description': '有本句独立反证时填true，选independent_basis并在why说明。'}
    evidence_count = max((len(r.get('speaker_evidence', ())) for r in lines), default=0)
    if evidence_count:
        item['properties']['independent_basis'] = {'type':'integer','minimum':1,'maximum':evidence_count,
            'description':'复核本句人物所用的独立依据，选择本句speaker_evidence中从1数起的序号；结合内容判断是否真正说明谁在说话。'}
    if has_visual_alternative(lines):
        item['properties']['score_override']['description'] = (
            '有分数确认及其他在场者。若确有交往依据支持另一个本句可见候选，直接在 person 选他，'
            '在 why 写明谁在说话的依据。有本句独立反证时选 independent_basis，按实际证据给确定度。'
            '没有可核对的发言依据时最多暂定。仅仅入镜不能说明在说话。')
    if exchange := next((line['face_name_exchange'] for line in lines if line.get('face_name_exchange')), None):
        played = bool(exchange.get('played'))
        context = ('结合匠石实际播出的原话 played、可能的上文、当前答话及发言人依据，判断本人是否在确认身份或自报称呼。'
                   if played else '本句没有前置身份问答。判断说话者是否在主动介绍自己，并核对声音和画面能否归给同一人。')
        timing = bool(exchange.get('timing'))
        basis_rule = ('录音前后各有一张静帧。只有两帧的具体变化能支持发言归属才可绑定，basis 填 [1,2]。'
                      if timing else 'basis 选 observations 中支持这句原话归属的观察序号，从 1 数起。')
        basis_schema = ({'type':'array', 'enum':[[1, 2]], 'items':{'type':'integer'}} if timing else
                        {'type':'integer', 'enum':list(range(1,len(exchange['observations'])+1))})
        source_rule = (' 若本人确认的是已播问话中的身份，name_source 选 question，引用已问的名字或对应候选称呼。'
                       if played else '')
        item['properties']['face_name_answer'] = {
            'description': ('面孔绑定由你判定。' + context + '区分本人回答、画外代答、转述和否定。'
                '结合当时所见、对话对象及独立身份线索。仅一人入镜、面孔编号相同或声音得分均不足以认名。'
                '证据明确选 bind 并说明 reason。本人自报时 name_source 选 answer，name 逐字引用原话中的称呼。'
                + source_rule + basis_rule + '有具体缺口可向本人核实时选 ask 并给出问题，暂缺证据选 defer，'
                '本人否认或拒绝选 decline，与身份核实无关填 null。'),
            'anyOf': [
                object_schema({'decision':{'enum':['defer','decline']}}),
                object_schema({'decision':{'const':'ask'}, 'question':text_schema(100, minimum=1)}),
                object_schema({'referent':{'enum':['他人','不明','答话者本人']},
                               'stance':{'enum':['否认','未表态','承认']}, 'quote':text_schema(160, minimum=1),
                               'decision':{'const':'bind'}, 'name':text_schema(32, minimum=1),
                               'name_source':{'enum':['answer','question'] if played else ['answer']},
                               'basis':basis_schema, 'reason':text_schema(160, minimum=1)}),
                {'enum':['unconfirmed', None]}]}
        item['required'].append('face_name_answer')
    current = [r['evidence_ref'] for r in lines]
    def references(values, minimum=0, maximum=None):
        return {'type': 'array', 'items': {'type': 'string', 'enum': values}, 'uniqueItems': True,
                'minItems': minimum, 'maxItems': maximum if maximum is not None else len(values)}
    result = object_schema({'interaction': {'enum': ['direct', 'uncertain', 'none'],
                                         'description': '是否向匠石交往，与姓名身份确定程度独立；不知道是谁也可以明确在呼唤匠石'},
                          'items': {'type': 'array', 'items': item, 'minItems': len(lines), 'maxItems': len(lines)},
                          'utterance_complete': {'enum': ['complete', 'incomplete', 'uncertain']},
                          'control': {'enum': ['keep', 'stop', 'redirect'],
                                      'description': '旧表达的处置。已经播完或空闲时等人说完用keep+wait；待播、播放中或暂停中受话人直接接过话轮、仍待后文用redirect+wait。附和、示意继续或旁聊用keep；明确制止或撤回参与用stop。'},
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


def unlisted_people_unknown(data, schema, batch=None):
    """An identity outside the shown candidates becomes unknown; other judgments stay."""
    try:
        allowed = set(schema['properties']['items']['items']['properties']['person']['enum'])
    except (KeyError, TypeError):
        return data, False
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        return data, False
    by_n = {}
    if batch is not None:
        by_n = {int(r['n']): r for r in batch if isinstance(r, dict) and 'n' in r}
    changed = False
    items = []
    for item in data['items']:
        if isinstance(item, dict) and isinstance(item.get('person'), str):
            source = by_n.get(item.get('i')) if (batch is not None and type(item.get('i')) is int) else None
            if source is not None:
                who = str(source.get('who') or '').split('（', 1)[0]
                if (source.get('source') == 'web_text'
                        and (source.get('speaker') or {}).get('method') == 'user_selected'
                        and re.fullmatch(r'P\d+', who)):
                    items.append(item)
                    continue
                row_allowed = {'unknown'} | {
                    c['who'] for c in source.get('candidates', ()) if isinstance(c, dict) and c.get('who')
                }
                if re.fullmatch(r'P\d+', who):
                    row_allowed.add(who)
                    if source.get('who'):
                        row_allowed.add(source['who'])
            else:
                row_allowed = allowed
            if item['person'] not in row_allowed:
                item = {k: v for k, v in item.items() if k not in {'score_override', 'independent_basis', 'media_playback'}}
                item.update(person='unknown', certainty='unknown')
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


def check_identity_citations(data, lines):
    """A malformed optional speaker citation cannot decide who spoke or cancel contact."""
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        return
    by_number = {line['i']: line for line in lines}
    for item in data['items']:
        if not isinstance(item, dict) or type(item.get('i')) is not int or item['i'] not in by_number:
            continue
        if 'decision_reason' in data and 'why' in item:
            item.pop('decision_reason', None)
        if 'independent_basis' not in item:
            continue
        basis = item['independent_basis']
        available = by_number[item['i']].get('speaker_evidence', ())
        if isinstance(basis, str) and re.fullmatch(r'[1-9][0-9]?', basis):
            basis = int(basis)
        if type(basis) is int and 1 <= basis <= len(available):
            item['independent_basis'] = basis
        else:
            item.pop('independent_basis')
            item.pop('score_override', None)
            item.update(person='unknown', certainty='unknown', why='本句所引人物依据无法核对，暂不署名')


def _strip_empty_unknown(value, subschema):
    """Recursively drop undeclared keys whose values are empty (None, '', [], {})."""
    if not isinstance(subschema, dict):
        return value, False
    if 'anyOf' in subschema and isinstance(value, dict):
        for option in subschema['anyOf']:
            if isinstance(option, dict) and option.get('type') == 'object':
                return _strip_empty_unknown(value, option)
        return value, False
    kind = subschema.get('type')
    if kind == 'object' and isinstance(value, dict) and isinstance(subschema.get('properties'), dict):
        props = subschema['properties']
        changed = False
        cleaned = {}
        for k, v in value.items():
            if k not in props:
                if v in (None, '', [], {}):
                    changed = True
                    continue
                cleaned[k] = v
                continue
            nv, sub_changed = _strip_empty_unknown(v, props[k])
            if sub_changed:
                changed = True
            cleaned[k] = nv
        return (cleaned, True) if changed else (value, False)
    if kind == 'array' and isinstance(value, list) and isinstance(subschema.get('items'), dict):
        changed = False
        cleaned = []
        for elem in value:
            ne, sub_changed = _strip_empty_unknown(elem, subschema['items'])
            if sub_changed:
                changed = True
            cleaned.append(ne)
        return (cleaned, True) if changed else (value, False)
    return value, False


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
    if 'situation_update' in schema['properties'] and data.get('changes') == []:
        data = {k: v for k, v in data.items() if k != 'changes'}
        notes.append('empty_unscoped_changes')
    if data.get('properties') == {} and type(data.get('additionalProperties')) is bool:
        data = {k: v for k, v in data.items() if k not in {'properties', 'additionalProperties'}}
        notes.append('empty_schema_echo')
    declared = schema.get('properties', {})
    extras = {k: v for k, v in data.items() if k not in declared}
    if extras and all(v in (None, '', [], {}) for v in extras.values()):
        data = {k: v for k, v in data.items() if k in declared}
        notes.append('empty_unknown_fields')
    nested_updates = {}
    for key, prop in declared.items():
        if key in data:
            cleaned, sub_changed = _strip_empty_unknown(data[key], prop)
            if sub_changed:
                nested_updates[key] = cleaned
    if nested_updates:
        data = {**data, **nested_updates}
        if 'empty_unknown_fields' not in notes:
            notes.append('empty_unknown_fields')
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
        raise ValueError(f'JEV输出类型不符合Schema：{path}')
    kind = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool, 'null': type(None)}
    if kind == 'number':
        if type(value) not in (int, float) or type(value) is float and not math.isfinite(value):
            raise ValueError(f'JEV输出类型不符合Schema：{path}')
        if not schema.get('minimum', -math.inf) <= value <= schema.get('maximum', math.inf):
            raise ValueError(f'JEV输出数值越界：{path}')
    elif kind and type(value) is not types[kind]:
        raise ValueError(f'JEV输出类型不符合Schema：{path}')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError(f'JEV输出枚举无效：{path}')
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
            raise ValueError(f'JEV输出长度无效：{path} length={len(value)}')
        if kind == 'array':
            if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
                raise ValueError('JEV引用重复')
            for index, v in enumerate(value):
                validate(v, schema['items'], f'{path}[{index}]')
        elif schema.get('minLength', 0) and not value.strip():
            raise ValueError('JEV依据为空')


def decide_serial(gate, subject_id, batch, context, delivery, *, overlap=False,
                  on_request=None, on_entry=None, is_current=None, on_spoken=None, retract_unplayed=None):
    from .jev import BatchDecision, EarlyReplyReceipt
    cooldown_owner = getattr(gate, '_cooldown_owner', gate)
    gate = copy(gate)  # Streaming callbacks belong to one batch only.
    stages, raw = [], ''
    speech_claimed = False

    def claim_speech(text):
        nonlocal speech_claimed
        if other_address or (mode == 'combined' and (arrival or not can_stream_reply(gate, batch, snapshot, handoff))):
            return
        if (not place_lookup and not review_refs and not unverified_record_claim(text)
                and (not visual_check_refs or jev_saw_image)
                and not output_retry_used and not speech_claimed
                and snapshot['short_chat'].get('allowed') is True and not overlap
                and voice_interaction_has_basis(snapshot, text_only=chat_mode,
                                                observed=observed_speech(batch, input_refs))
                and on_spoken(text) is not False):
            speech_claimed = True

    gate._on_spoken = claim_speech if on_spoken else None
    current = is_current or (lambda: True)
    accepted = None
    entry = None
    mode = gate.mode if gate.mode in {'combined', 'decision'} else 'split'
    chat_mode = mode in {'split', 'combined'}
    early_stop = None
    used_decision = False
    preparing_handoff = False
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
            if not r.get('overlap') and r.get('source') != 'visual_environment' and r.get('person_scope') != 'unaligned_cloud_span' else r for r in batch]
    thin, payload, _, source_ids = gate._build_material(batch, context, delivery)
    snapshot = build_snapshot(payload, batch, delivery, source_ids=source_ids, combined=mode == 'combined')
    field_reading = delivery.get('_situation_material')
    if mode == 'split' and field_reading and '当前环境场' in field_reading:
        field_reading = deepcopy(field_reading)
        snapshot['split_field'] = field_reading
    if chat_mode and getattr(gate, 'capability_process', None) is not None:
        from .jev_material import apply_split_image_policy
        apply_split_image_policy(snapshot, gate.capability_process)
    if mode == 'combined' and snapshot['task_context']:
        snapshot['task_context'] = related_tasks(snapshot)
    main_support = support_for_main(snapshot)
    input_refs = tuple(r['evidence_ref'] for r in thin)
    refs = set(input_refs)
    if (snapshot.get('visual_field') or {}).get('待判断的视觉线索'):
        refs.add('V0')
    refs.update(r.get('ref', r.get('evidence_ref')) for r in snapshot['events'])
    refs.update(r.get('ref') for r in snapshot['task_context'])
    refs.update(re.findall(r'(?<![A-Za-z0-9_])E\d+(?![A-Za-z0-9_])', snapshot['scene']))
    refs.discard(None)
    schema = entry_schema(thin, refs, why_limit=160 if mode == 'split' else 120)
    if chat_mode and any(row.get('source') == 'voice' for row in batch):
        schema['properties']['items']['items']['properties']['media_playback'] = {
            'type': 'boolean',
            'description': '仅明确来自电视、录音等播放设备的原声填true，在why说明节目上下文或同期声画依据，'
                           'person和certainty填unknown。播放声不归给现场人，不打断、不待答。旁聊、画外说话、读引文或单帧闭嘴均不足以判定。'}
    handoff = handoff_material(delivery)
    # The user finished before this unsolicited visual remark started.
    # Preserve a candidate for validation only; the host still has to confirm
    # that it redirected the exact playback reviewed for this input.
    late_visual = (chat_mode and on_entry is not None and delivery.get('_late_visual_playback')
                   and delivery.get('state') in {'playing', 'paused'} and len(input_refs) == 1
                   and not delivery.get('slow_work') and not overlap)
    # This only selects the wire format. The normal semantic and speaker gates
    # still decide if the utterance was addressed to the subject and may be answered.
    names_in_scene = snapshot['state'].get('names') or ()
    utterance = str(batch[0].get('text') or '').strip(' ，,。.!！?？：:、') if len(batch) == 1 else ''
    from .conditional_greeting import arrival_request, newcomer_watch
    arrival = (arrival_request(utterance) if mode == 'combined' and utterance
               and batch[0].get('source') != 'visual_environment' else '')
    # No speculative answer for a standalone question whose location is still
    # unresolved. This never grants permission to respond to an ambient voice.
    field = (field_reading or {}).get('当前环境场') or {}
    # An unfinished prefix may be included as a separate evidence row.
    # Never combine people to infer a location request.
    place_refs = {f'I{r["n"]}' for r in batch if r.get('source') != 'visual_environment'
                  and current_place_question(r.get('text') or '', names_in_scene, include_speaker=True)
                  } if mode == 'combined' else set()
    asking_place = bool(place_refs) if mode == 'combined' else (
        bool(utterance) and batch[0].get('source') != 'visual_environment'
        and current_place_question(utterance, names_in_scene))
    place_lookup = asking_place and not (place_confirmed(field) if mode == 'combined' else
                                         field.get('现场清晰度', '').startswith('地点：已确认'))
    history_refs = {f'I{r["n"]}': kind for r in batch if r.get('source') != 'visual_environment'
                    and (kind := room_recall_kind(r.get('text')))}
    if history_refs:
        # A room name alone cannot answer questions about earlier visits.
        place_refs = history_refs.keys() | (place_refs if place_lookup else set())
        place_lookup = True
    followup_refs = {f'I{r["n"]}' for r in batch if r.get('source') != 'visual_environment'
                     and remember_previous(r.get('text'))}
    person_review_refs = {f'I{row["n"]}' for row in batch if row.get('source') != 'visual_environment'
                          and explicit_person_review(row.get('text') or '', names_in_scene)}
    review_refs = person_review_refs | followup_refs
    visual_check_refs = {f'I{row["n"]}' for row in batch if row.get('source') != 'visual_environment'
                         and not (mode == 'combined' and introduction_invitation(utterance))
                         and not (asking_place and not place_lookup and len(batch) == 1)
                         and (mode == 'combined' and place_lookup and f'I{row["n"]}' in place_refs
                              or requires_visual_grounding(row.get('text') or '', names_in_scene))}
    vision_cfg = getattr(getattr(getattr(gate, 'capability_process', None), 'vision', None), 'config', None)
    jev_images_enabled = bool(getattr(vision_cfg, 'jev_images', False))
    jev_image_parts = tuple(
        p for p in ((delivery.get('envelope') or {}).get('parts') or ())
        if isinstance(p, dict) and p.get('kind') == 'image'
    )[:1]
    jev_saw_image = bool(jev_images_enabled and jev_image_parts)
    called = any(isinstance(name, str) and name and re.search(
        r'(?:^|[，,。.!！?？：:、\s])' + re.escape(name) + r'(?:$|[，,。.!！?？：:、\s])', utterance)
        for name in names_in_scene)
    # A familiar speaker can be addressing somebody else. Wait for the full
    # interaction decision, without treating a name or a watch as identity proof.
    other_address = False
    if chat_mode and utterance and not called and batch[0].get('source') == 'voice':
        head, _, rest = utterance.replace('，', ',').partition(',')
        head = head.strip()
        if head and rest.strip():
            watches = field.get('当前留心事项') or {}
            other_address = (head in (delivery.get('named_people') or {}).values()
                             or any(isinstance(w, dict) and w.get('对象') == head for w in watches.values()))
            if other_address:
                snapshot['lines'][0]['句首称呼线索'] = '与已知人名或留心对象同名，核对是在叫对方，还是在向你谈起对方。'
    compact_reply = (chat_mode and called and snapshot['short_chat'].get('allowed') is True
                     and (not visual_check_refs or place_lookup)
                     and delivery.get('state') in ('idle', 'completed', 'stopped')
                     and not handoff.get('在途慢思考') and not handoff.get('仍需重新判断的原话'))

    if mode == 'combined':
        gate._combined_compact = compact_reply

    from jshi.core.person_names import PersonNames
    names = PersonNames(delivery.get('named_people', {}))

    def call(stage, system, user, output, *, retry_budget=None, correction=''):
        nonlocal raw, output_retry_used, speech_claimed
        raw = ''
        original_system, original_user = system, user
        if not current():
            raise JEVStaleError('JEV材料或播放代次已失效')
        if stage in {'voice_jev', 'voice_jev_entry', 'voice_jev_identity'} and has_visual_alternative(thin):
            from .jev_prompts import visual_score_instruction
            system = visual_score_instruction(system)
        if stage in {'voice_jev', 'voice_jev_entry', 'voice_jev_reply'}:
            from jshi.vision.evidence import FAMILIAR_FACE_TASK
            from jshi.vision.jev_field import has_current_face_history
            if has_current_face_history(snapshot):
                system += '\n' + FAMILIAR_FACE_TASK
        user = names.material(user)
        if correction:
            system += '\n上次输出未通过校验（' + correction + '）。请依据原材料重新判断，只返回符合下方 Schema 的完整 JSON 对象。'
        wire_schema = names.schema(output)
        if stage == 'voice_jev_entry' and mode == 'split' and not compact_reply:
            # Keep the ordinary prompt and its cached prefix identical. A slightly
            # overlong explanation may still be accepted by the host without a retry.
            wire_schema['properties']['items']['items']['properties']['why']['maxLength'] = 120
        if stage == 'voice_jev':
            # Only the wire form is sparse. Validate the expanded result against
            # the original full contract before letting it affect playback.
            wire_schema = deepcopy(wire_schema)
            wire_schema['properties']['preparation']['anyOf'][0]['required'] = ['route']
        attach_parts = jev_image_parts if (stage in {'voice_jev', 'voice_jev_entry', 'voice_jev_reply'} and visual_check_refs and jev_saw_image) else ()
        request = ModelRequest(purpose=stage, input_text=user, persona_user_text=user,
            subject_state=SubjectState(subject_id, '匠石', stage),
            system_extra=system + '\nJSON Schema：' + json.dumps(wire_schema, ensure_ascii=False, separators=(',', ':')),
            input_parts=attach_parts)
        if chat_mode:
            scoped = batch
            if stage == 'voice_jev_handoff':
                refs = set(entry['process_refs']) | (set(entry['decision_refs']) - set(entry['pending_refs']))
                scoped = [row for row in batch if f"I{row['n']}" in refs]
            frozen = {key: snapshot.get(key) for key in ('environment', 'visual_field', 'environment_scene')}
            request = bind_gate(request, gate, scoped, {'envelope': frozen})
        else:
            request = bind_gate(request, gate, batch, delivery)
        started = monotonic()
        record = {'stage': stage, 'mode': mode, 'status': 'failed'}
        stages.append(record)
        phase = 'request_record'
        retry_control = False
        nonempty_output = False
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
            nonempty_output = bool(data)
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
            from .situation import optional_updates
            optional_updates(data,output['properties'])
            if stage in {'voice_jev', 'voice_jev_entry', 'voice_jev_identity'}:
                check_identity_citations(data, thin)
                data, repaired = exact_identity_duplicates(data)
                if repaired:
                    record['normalization'] = 'identical_identity_rows'
                data, unlisted = unlisted_people_unknown(data, output, batch=batch)
                if unlisted:
                    record['normalization'] = ','.join(filter(None, (record.get('normalization'), 'unlisted_person_unknown')))
            speech_key = 'preparation' if stage == 'voice_jev' else 'front'
            if (stage in {'voice_jev_entry', 'voice_jev'} and compact_reply
                    and isinstance(data, dict) and isinstance(data.get(speech_key), str)):
                # Expand before checking work coverage, permissions and the accepted scope.
                # No compact form can request private recall, a picture or player control.
                reply = data[speech_key]
                codes = set(re.findall(r'(?<![A-Za-z0-9_])[PS]\d+(?![A-Za-z0-9_])', reply))
                unverified_code = False
                if codes:
                    rows = data.get('items')
                    confirmed = {r['person'] for r in (rows if isinstance(rows, list) else ()) if isinstance(r, dict)
                                 and r.get('certainty') == 'confirmed' and isinstance(r.get('person'), str)}
                    if not codes <= confirmed.intersection(names.aliases):
                        # A historic or invented local code cannot be spoken as the
                        # current person's name. Keep the input for the main response.
                        record['normalization'] = 'unverified_reply_person_deferred'
                        unverified_code = True
                        reply = ''
                data = {**data, speech_key: {'route': 'main' if unverified_code else 'self_reply', 'level': 3,
                        'recall_memory': False, 'recall_query': '', 'main_image': 'omit',
                        'reply': reply, 'waiting_reply': ''}}
            if stage == 'voice_jev' and isinstance(data, dict) and 'preparation' in data:
                data['preparation'] = expand_preparation(data['preparation'])
            validation_schema = output
            if stage in {'voice_jev', 'voice_jev_entry'}:
                if isinstance(data, dict):
                    part_val = data.get('participation')
                    if (isinstance(part_val, dict) and part_val.get('verdict') == 'keep'
                            and isinstance(part_val.get('basis'), str) and part_val['basis'].strip()):
                        if delivery.get('state') in {'completed', 'idle'}:
                            data = {**data, 'participation': {**part_val, 'verdict': 'idle'}}
                            record['normalization'] = 'participation_verdict_keep'
                        elif data.get('control') == 'keep':
                            data = {**data, 'participation': {**part_val, 'verdict': 'continue'}}
                            record['normalization'] = 'participation_verdict_keep'
                    elif (isinstance(part_val, str) and part_val in {'continue', 'withdraw', 'uncertain'}
                            and isinstance(data.get('decision_reason'), str) and data['decision_reason'].strip()):
                        data = {**data, 'participation': {'verdict': part_val, 'basis': data['decision_reason'][:160]}}
                        record['normalization'] = 'participation_shorthand'
                    elif (part_val == 'idle' and data.get('control') == 'keep'
                            and delivery.get('state') in {'completed', 'idle'}
                            and isinstance(data.get('decision_reason'), str) and data['decision_reason'].strip()):
                        data = {**data, 'participation': {'verdict':'idle', 'basis':data['decision_reason']}}
                        record['normalization'] = 'idle_participation_shorthand'
                    # Soft-fallback: on a normal prepare turn that already cites valid evidence,
                    # strip stray out-of-range non-visual refs (e.g. extra C*/I* index) instead of dropping the turn.
                    refs_spec = (output.get('properties') or {}).get('decision_refs', {}).get('items', {})
                    allowed_refs = set(refs_spec.get('enum') or ())
                    raw_refs = data.get('decision_refs')
                    if (allowed_refs and isinstance(raw_refs, list)
                            and data.get('route') == 'prepare' and data.get('control') != 'stop'):
                        invalid_refs = [r for r in raw_refs if not (isinstance(r, str) and r in allowed_refs)]
                        valid_refs = list(dict.fromkeys(r for r in raw_refs if isinstance(r, str) and r in allowed_refs))
                        if invalid_refs and valid_refs and not any(isinstance(r, str) and r.startswith('V') for r in invalid_refs):
                            data = {**data, 'decision_refs': valid_refs[:6]}
                            record['normalization'] = 'filtered_invalid_decision_refs'
                    # Never consume out-of-contract decisions as annotations. Legacy
                    # question updates have their own schema below.
                    reserved = {'type', 'properties', 'additionalProperties', 'changes', 'extra', '_extra',
                                'front', 'preparation', 'reply', 'waiting_reply', 'action', 'level',
                                'main_image', 'recall_memory', 'recall_query',
                                'work_updates', 'work_links', 'work_coverage', 'work_target', 'work_playback',
                                'question_update', 'situation_update', '反馈', '留心'}
                    ignored = [k for k in data if k not in output['properties'] and k not in reserved]
                    if ignored:
                        data = {k: v for k, v in data.items() if k not in ignored}
                        record['discarded_annotations'] = ignored
                if (stage == 'voice_jev' and mode == 'combined' and isinstance(data, dict) and not overlap
                        and batch[0].get('source') != 'visual_environment'):
                    corrected = unfinished_selection(data, input_refs, delivery.get('state'))
                    if corrected is not data:
                        data = corrected
                        record['discarded_preparation'] = '同一原话被选作待续且明确未完，暂缓作答'
                if isinstance(data, dict) and 'work_updates' in output['properties']:
                    detail_key = 'preparation' if stage == 'voice_jev' else 'front'
                    detail = data.get(detail_key)
                    candidate = (detail.get('reply' if detail.get('route') == 'self_reply' else 'waiting_reply')
                                 if isinstance(detail, dict) and data.get('route') == 'prepare' else None)
                    speaking = isinstance(candidate, str) and bool(candidate.strip())
                    cards = handoff.get('在途慢思考', {})
                    target, coverage = data.get('work_target'), data.get('work_coverage')
                    # One owner for the answer. A revision goes to main. Only a
                    # separately accounted waiting acknowledgement can precede it.
                    # Discarding a draft never completes or redirects the old work.
                    if (speaking and isinstance(target, str) and target in cards
                            and (detail.get('route') == 'self_reply' or not coverage
                                 or isinstance(coverage, dict) and isinstance(coverage.get(target), dict)
                                 and coverage[target].get('scope') == 'partial')):
                        if detail.get('route') == 'main':
                            record['discarded_waiting_reply'] = '续修事项缺少有效的答复覆盖说明'
                        detail = {**detail, 'route':'main', 'reply':'', 'waiting_reply':''}
                        data = {**data, detail_key:detail, 'work_coverage':{}}
                        record['normalization'] = 'linked_revision_deferred_to_main'
                        speaking = False
                    updates = data.get('work_updates')
                    links = data.get('work_links')
                    selected = data.get('process_refs') if data.get('route') == 'prepare' else data.get('pending_refs')
                    if (chat_mode and data.get('interaction') == 'direct'
                            and data.get('route') == 'prepare' and data.get('utterance_complete') == 'complete'
                            and data.get('control') in ('keep', 'redirect') and data.get('work_target') == ''
                            and data.get('work_playback') == 'pause' and '待判断的播放状态' in handoff
                            and speaking and detail.get('route') == 'self_reply'
                            and isinstance(updates, dict) and updates == dict.fromkeys(cards, 'hold')
                            and isinstance(links, dict) and links and isinstance(selected, list)
                            and all(ref in input_refs and ref in selected and isinstance(card, str) and card in cards
                                    for ref, card in links.items())
                            and isinstance(coverage, dict) and coverage.keys() == cards.keys()
                            and all(isinstance(v, dict) and v.get('scope') == 'none' for v in coverage.values())):
                        # A fully independent answer cannot simultaneously wait
                        # for the paused work. Keep all coverage checks below.
                        data = {**data, 'work_links': {}}
                        links = {}
                        record['normalization'] = 'independent_answer_during_pause'
                    whole_question = (chat_mode and not overlap and data.get('interaction') == 'direct'
                                      and data.get('route') == 'prepare' and data.get('utterance_complete') == 'complete'
                                      and selected == list(input_refs) and not data.get('pending_refs')
                                      and isinstance(data.get('decision_refs'), list)
                                      and all(ref in data['decision_refs'] for ref in input_refs)
                                      and all(r.get('source') != 'visual_environment' for r in batch))
                    # A redundant target on a held card is not permission to
                    # revise it. Only detach it when the whole new question has
                    # already been explicitly assigned to main cognition.
                    held_target = (whole_question and not speaking and not coverage
                                   and isinstance(detail, dict) and detail.get('route') == 'main'
                                   and isinstance(target, str) and target in cards
                                   and links == dict.fromkeys(input_refs, target))
                    if (chat_mode and data.get('control') == 'keep' and data.get('interaction') == 'direct'
                            and data.get('route') in ('prepare', 'wait') and (target == '' or held_target)
                            and data.get('work_playback') in (None, 'continue')
                            and isinstance(updates, dict) and updates.keys() == cards.keys()
                            and all(value == 'hold' for value in updates.values())
                            and isinstance(links, dict) and links and isinstance(selected, list)
                            and all(ref in input_refs and ref in selected and isinstance(card, str) and card in cards
                                    for ref, card in links.items())
                            and (coverage in (None, {}) or isinstance(coverage, dict) and coverage.keys() == cards.keys()
                                 and all(value == {'scope':'none'} for value in coverage.values()))):
                        # A held answer cannot own new speech. Preserve every hold and the
                        # model's selection of complete/pending speech. Defer any expression
                        # so that it cannot cover an ambiguous old goal.
                        data = {**data, 'work_target': '', 'work_links': {}, 'work_coverage': {}}
                        if speaking:
                            detail = {**detail, 'route': 'main', 'reply': '', 'waiting_reply': ''}
                            data[detail_key] = detail
                            speaking = False
                        record['normalization'] = 'held_links_returned_to_current_input'
                    # A fast answer cannot settle a subset of the work without
                    # accounting for the other cards. Keep the explicit pause
                    # and owner, but send the input to main without a claim.
                    if (whole_question and speaking and data.get('control') == 'redirect'
                            and data.get('work_playback') == 'pause' and '待判断的播放状态' in handoff
                            and target == '' and isinstance(updates, dict) and updates.keys() == cards.keys()
                            and isinstance(coverage, dict) and coverage and coverage.keys() < cards.keys()
                            and all(value == ('keep' if card in coverage else 'hold') for card, value in updates.items())
                            and isinstance(links, dict) and links.keys() == set(input_refs)
                            and all(isinstance(card, str) and card in coverage for card in links.values())
                            and all(value == {'scope': 'full'} for value in coverage.values())):
                        detail = {**detail, 'route': 'main', 'reply': '', 'waiting_reply': ''}
                        data = {**data, detail_key: detail, 'work_coverage': {}}
                        record['normalization'] = 'incomplete_coverage_deferred_to_main'
                        speaking = False
                    if (speaking and cards and isinstance(updates, dict) and updates.keys() == cards.keys()
                            and all(value in ('keep','hold') for value in updates.values())
                            and data.get('work_target') == '' and not data.get('work_links')
                            and data.get('work_coverage') in (None, {}) and data.get('process_refs')
                            and detail.get('route') in ('main', 'self_reply')):
                        # Retain old tasks with their explicit keep/hold decisions. Drop
                        # the unaccounted expression and hand off the independent input.
                        detail = {**detail, 'route': 'main', 'reply': '', 'waiting_reply': ''}
                        data = {**data, detail_key: detail, 'work_coverage': {}}
                        record['normalization'] = 'uncovered_expression_deferred_to_main'
                        speaking = False
                    original_route = data
                    if (chat_mode and data.get('route') == 'wait' and detail is None
                            and not overlap and all(r.get('source') != 'visual_environment' for r in batch)):
                        expression = snapshot['state'].get('expression_under_review', {})
                        data, resolved = reconcile_wait(data, handoff, input_refs,
                            before=expression.get('before_playback', ()), playing_work=expression.get('work'))
                        if resolved:
                            record['normalization'] = resolved
                    links, pending = data.get('work_links'), data.get('pending_refs')
                    if (not speaking and data.get('route') == 'wait' and data.get('control') in ('keep', 'redirect')
                            and data.get('utterance_complete') == 'complete' and not data.get('process_refs')
                            and isinstance(links, dict) and isinstance(pending, list) and pending
                            and all(isinstance(ref, str) and ref in links for ref in pending)):
                        # A completed utterance can wait on an existing result, or
                        # it can explicitly revise one. Only the latter needs main.
                        if (data.get('interaction') == 'direct' and data['control'] == 'redirect'
                                and not overlap and detail is None and coverage in (None, {})
                                and data.get('work_playback') == 'stop' and '待判断的播放状态' in handoff
                                and isinstance(target, str) and target in cards and isinstance(updates, dict)
                                and updates.get(target) == 'revise' and list(input_refs) == pending
                                and links == dict.fromkeys(pending, target)
                                and isinstance(data.get('decision_refs'), list)
                                and all(ref in data['decision_refs'] for ref in pending)
                                and all(r.get('source') != 'visual_environment' for r in batch)):
                            data = {**data, 'process_refs': pending, 'pending_refs': [], 'route': 'prepare'}
                            record['normalization'] = 'complete_inputs_revise_work'
                        else:
                            data = {**data, 'pending_refs': [], 'route': 'background', 'control': 'keep'}
                            record['normalization'] = 'complete_inputs_wait_on_work'
                    if (not speaking and data.get('route') == 'wait' and data.get('control') in ('keep', 'redirect')
                            and data.get('utterance_complete') == 'incomplete' and not data.get('process_refs')
                            and cards and isinstance(updates, dict) and updates.keys() == cards.keys()
                            and all(value in ('keep', 'hold') for value in updates.values())
                            and data.get('work_target') == '' and isinstance(links, dict) and links
                            and isinstance(pending, list) and all(ref in pending and isinstance(work, str)
                            and work in cards for ref, work in links.items())):
                        # Keep the unfinished utterance in the listening queue. Its continuation
                        # can establish which previous answer, if any, it is waiting for.
                        data = {**data, 'work_links': {}}
                        record['normalization'] = 'unfinished_inputs_wait_for_speech'
                    if data.get('work_coverage') and not speaking:
                        record['discarded_coverage'] = '本轮没有拟交付的快答，保留原事项和等待关系'
                        data = {**data, 'work_coverage': {}}
                    try:
                        read_work(data, handoff, can_target=data.get('route') == 'prepare', input_refs=input_refs, speaking=speaking)
                    except ValueError as exc:
                        record['work_error'] = str(exc)
                        if record.get('normalization') in ('complete_inputs_wait_on_work', 'complete_inputs_revise_work'):
                            record.pop('normalization')
                            data = original_route
                        fields = {'work_updates', 'work_target', 'work_playback', 'work_links', 'work_coverage'}
                        data = {key: value for key, value in data.items() if key not in fields}
                        validation_schema = {**output, 'required': [key for key in output['required'] if key not in fields]}
                face_schema = output['properties']['items']['items']['properties'].get('face_name_answer')
                if face_schema and isinstance(data, dict) and isinstance(data.get('items'), list):
                    for row in data['items']:
                        if isinstance(row, dict):
                            try:
                                validate(row.get('face_name_answer'), face_schema)
                            except ValueError:
                                row['face_name_answer'] = 'unconfirmed'
                # Validate the optional answer separately. A bad answer cannot
                # erase a valid interruption, speaker judgment or input scope.
                field = 'preparation' if stage == 'voice_jev' else 'front'
                if (isinstance(data, dict) and data.get('route') in ('wait', 'background')
                        and data.get(field) is not None):
                    data = {**data, field: None}
                    record['discarded_preparation'] = '本轮留作背景或等待，不采用回答内容'
                elif isinstance(data, dict) and data.get('route') == 'prepare':
                    detail = data.get(field)
                    if ((field == 'front' or mode == 'combined') and isinstance(detail, dict) and detail.get('route') == 'self_reply'
                            and delivery.get('state') in {'playing', 'paused', 'queued'}
                            and not (late_visual and data.get('control') == 'redirect')
                            and data.get('work_playback') not in ('pause', 'stop')):
                        detail = None
                        record['front_deferred'] = 'active_playback'
                    if detail is not None:
                        try:
                            validate(detail, output['properties'][field]['anyOf'][0])
                        except ValueError as exc:
                            detail = None
                            record['discarded_preparation'] = str(exc)
                    data = {**data, field: detail}
                if isinstance(data, dict) and data.get('control') not in ('keep', 'stop', 'redirect'):
                    # Only control may be missing/invalid. Never guess identity,
                    # references, routes or a combined preparation result.
                    fallback = {**data, 'control': 'keep'}
                    validate(fallback, validation_schema)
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
            # Older clients can return a spoken question tied to a playback receipt.
            # Keep that delivery contract without advertising another field-writing route.
            if ('反馈' in output['properties'] and isinstance(data.get('question_update'),dict)
                    and data['question_update'].get('action')=='ask'):
                from jshi.situation.questions import question_schema
                material = field_reading or {}
                displayed = material.get('当前环境场',material.get('环境场四部分',{})).get('未解疑问',{})
                legacy = question_schema(displayed,materials=material.get('本轮可引用材料',()))
                validation_schema = {**validation_schema,'properties':{**validation_schema['properties'],'question_update':legacy}}
            # A streamed answer can survive a length overrun in explanatory prose
            # only. All decision fields still pass the ordinary schema and routing.
            if speech_claimed and stage in {'voice_jev', 'voice_jev_entry'}:
                for obj, key, spec in (
                    (data, 'decision_reason', validation_schema['properties']['decision_reason']),
                    (data.get('participation'), 'basis', validation_schema['properties']['participation']['properties']['basis']),
                ):
                    if isinstance(obj, dict) and isinstance(obj.get(key), str) and len(obj[key]) > spec['maxLength']:
                        obj[key] = obj[key][:spec['maxLength']]
                        record.setdefault('overlong_explanations', []).append(key)
            validate(data, validation_schema)
            if stage == 'voice_jev_handoff' and data['recall_memory'] != bool(data['recall_query'].strip()):
                raise ValueError('交接的记忆需求与检索意图不一致')
            # A playback source is per utterance. It can veto automatic
            # attribution, never reassign someone or suppress a mixed batch.
            if stage in {'voice_jev', 'voice_jev_entry'}:
                for item in data['items']:
                    if item.get('media_playback'):
                        ref = f"I{item['i']}"
                        linked = data.get('work_links')
                        if (item['person'] != 'unknown' or item['certainty'] != 'unknown'
                                or ref in data['process_refs'] or ref in data['pending_refs']
                                or isinstance(linked, dict) and ref in linked):
                            item.pop('media_playback')
            verdict = (data.get('participation') or {}).get('verdict')
            if (verdict == 'continue' and data.get('interaction') == 'direct'
                    and data.get('control') == 'redirect' and data.get('route') == 'prepare'
                    and data.get('utterance_complete') == 'incomplete'
                    and not data['process_refs'] and data['pending_refs']
                    and delivery.get('state') in {'playing', 'paused', 'queued'}):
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
            if (stage == 'voice_jev' and attach_parts and len(batch) == 1
                    and data.get('interaction') == 'direct' and data.get('route') == 'prepare'
                    and visual_check_refs.intersection(data['process_refs'], data['decision_refs'])):
                # Do not use a mere availability flag or grant speculative playback.
                snapshot['current_image'] = record['current_image'] = True
            record.update(status='completed', raw=raw)
            return data
        except Exception as exc:
            record.update(failure_details(exc, phase), raw=raw)
            remaining = gate.budget_s - (monotonic() - started)
            schema_retry = (stage in {'voice_jev', 'voice_jev_entry'} and phase == 'output_schema'
                            and isinstance(exc, ValueError) and nonempty_output
                            and any(row.get('source') == 'voice' for row in batch))
            if (stage != 'voice_jev_handoff' and early_stop is None
                    and (phase == 'output_json' and isinstance(exc, SkillError) or retry_control or schema_retry)
                    and not output_retry_used and remaining > .1 and current()):
                if speech_claimed:
                    if not retract_unplayed or not retract_unplayed():
                        raise
                    speech_claimed = False
                    remaining = gate.budget_s - (monotonic() - started)
                    if remaining <= .1 or not current():
                        raise
                # One fresh generation, never string repair or schema coercion.
                # No controls have been applied at this point. Keep both attempts.
                output_retry_used = True
                record.update(status='retried', ms=round((monotonic()-started)*1000,1))
                # Only send known field paths, never raw provider text or invented keys.
                path = re.search(r'：(\$[.a-zA-Z0-9_\[\]]*)', str(exc))
                correction = ''
                if stage == 'voice_jev' and mode == 'combined' and phase == 'output_json':
                    # Deterministic decoding otherwise repeats the same malformed
                    # response. Keep the original one-retry time budget.
                    correction = 'JSON 对象未能解析。每个字段只写一次，简短填写理由，检查引号和括号'
                elif schema_retry:
                    problem = str(exc).partition('：')[0]
                    if problem not in {'JEV输出枚举无效', 'JEV输出长度无效', 'JEV输出字段缺失或多余', 'JEV输出类型不符合Schema'}:
                        problem = '字段格式错误'
                    correction = problem + (' ' + path[1] if path else '')
                return call(stage, original_system, original_user, output, retry_budget=remaining, correction=correction)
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

    def chat_entry(*, combined=False):
        field = 'preparation' if combined else 'front'
        speech = {'anyOf': [preparation_schema(embedded=True), {'type': 'null'}]}
        output = {**schema, 'properties': {field: speech, **schema['properties']}}
        if compact_reply:
            # A string means the same self-contained direct reply as the full object.
            # The full form remains valid for previously configured clients and for main.
            output['properties'][field]['anyOf'].append(text_schema(160))
        if combined:
            output['required'] = [field, *schema['required']]
        extension = entry_field(field_reading) if combined else field_reading
        def with_situation(stage, system, user):
            if 'face_name_answer' in output['properties']['items']['items']['properties']:
                system += '\n\n' + FACE_BINDING_TASK
            if extension:
                from .situation import instructions, output_properties
                output['properties'].update(output_properties(extension))
                # Only the entry selects decision references. V1 identifies the current
                # observation; V0 independently acknowledges a pending visual cue.
                citations = output['properties']['decision_refs']
                allowed = set(citations['items']['enum']) | set(extension['本轮可引用材料'])
                output['properties']['decision_refs'] = {**citations, 'items': {**citations['items'], 'enum': sorted(allowed)}}
                system += '\n\n' + instructions(extension)
                user += '\n\n' + blocks([('环境场与本轮依据', extension)])
            system += handoff_instruction(handoff, output, input_refs=input_refs, speech=True)
            if handoff:
                user += '\n\n' + blocks(handoff.items())
            return call(stage, system, user, output)
        has_env_field = bool(extension and extension.get('当前环境场'))
        if chat_mode:
            from .jev_material import split_entry_text
            if combined:
                system = combined_instruction() + ('\n' + COMPACT_DIRECT if compact_reply else '')
                return with_situation('voice_jev', system,
                                      split_entry_text(entry_snapshot(snapshot), has_environment_field=has_env_field))
            return with_situation('voice_jev_entry', split_instruction(compact=compact_reply),
                                  split_entry_text(snapshot, has_environment_field=has_env_field))
        from .jev_prompts import SPLIT_FRONT_INSTRUCTION
        user = entry_text(snapshot, has_environment_field=has_env_field) + '\n\n' + blocks([('回应许可与材料可用性', {
            'short_chat': snapshot['short_chat'], 'waiting': snapshot['waiting'], **snapshot['availability']})])
        return with_situation('voice_jev_entry', ENTRY_INSTRUCTION + '\n\n' + SPLIT_FRONT_INSTRUCTION, user)

    def silent_handoff(reason):
        stages.append({'stage': 'main_handoff', 'mode': mode, 'status': 'accepted', 'reason': reason})
        return replace(accepted.handoff_without_preparation(), stage_records=tuple(stages), model_raw=raw)

    def decision_entry():
        nonlocal early_stop, accepted, used_decision
        from jshi.decision.entry_policy import entry_action
        from .jev_prompts import identity_instruction
        fallback = 'unsupported_scope'
        # First release supports one expression only; never infer same person from track.
        bridge = delivery.get('_decision_entry')
        native_snapshot = snapshot
        if getattr(bridge, 'protocol', '') != 'native-v3':
            native_snapshot = {**snapshot, 'lines': [
                {k: v for k, v in line.items() if k not in {'人物档案核对', '此前听写'}} for line in snapshot['lines']]}
        native_material = entry_text(native_snapshot)
        if delivery.get('_situation_material'):
            native_material += '\n\n' + blocks([('环境场与本轮依据',delivery['_situation_material'])])
        field_material = delivery.get('_situation_material') or {}
        field = field_material.get('当前环境场', {})
        if (field.get('未解疑问') or (field.get('现场人物') and
                any(item.get('引用') for item in field_material.get('待整理证据', ())))):
            reason = 'field_feedback_requires_chat'
            stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                           'actual_mode': 'split', 'reason': reason})
            if bridge:
                bridge.report('split', reason)
            return chat_entry()
        if handoff.get('在途慢思考') or handoff.get('仍需重新判断的原话'):
            reason = ('waiter_recheck_requires_chat' if '仍需重新判断的原话' in handoff
                      else 'work_disposition_requires_chat')
            stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                           'actual_mode': 'split', 'reason': reason})
            if bridge:
                bridge.report('split', reason)
            return chat_entry()
        if handoff:
            native_material += handoff_instruction(handoff, schema, input_refs=input_refs, speech=True)
            native_material += '\n' + blocks(handoff.items())
        if any(line.get('face_name_exchange') for line in thin):
            # Closed-choice decision protocols cannot quote a name or its visual basis.
            stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                           'actual_mode': 'split', 'reason': 'spoken_name_requires_quotation'})
            if bridge:
                bridge.report('split', 'spoken_name_requires_quotation')
            return chat_entry()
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
                result, config = native_decision(bridge, native_material, 'voice_jev_entry', questions=questions)
                stages.append({'stage': 'decision_entry', 'mode': mode, 'status': result.status,
                               'model': result.model, 'ms': result.elapsed_ms, 'answers': dict(result.answers)})
                if not current(): raise JEVStaleError('JEV决策返回已失效')
                fields = names.value(decode_entry(result, names.value(snapshot['lines']), questions, config['entry_thresholds'][config['provider']]['address']), reverse=True)
                validate(fields, schema)
                gate._from_current(fields['items'], batch, '', model_explained=False)
                used_decision = True
                bridge.report('decision', '')
                return fields
            except JEVStaleError:
                raise
            except Exception as exc:
                stages.append({'stage': 'decision_fallback', 'mode': mode, 'status': 'fallback',
                               'actual_mode': 'split', 'reason': type(exc).__name__ + ':' + str(exc)})
                bridge.report('split', type(exc).__name__)
                return chat_entry()
        if len(batch) == 1 and not overlap and not unsupported_media and not snapshot['scope'].get('unprovided_events') and bridge:
            if not current():
                raise JEVStaleError('JEV决策材料已失效')
            state = {'material': names.material(native_material)}
            if len(json.dumps(state, ensure_ascii=False)) <= 24000:
                try:
                    result, config = native_decision(bridge, native_material, 'voice_jev_entry')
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
        value = chat_entry()
        if early_stop is not None:
            value['control'] = 'stop'
            if value['route'] == 'wait':
                value['route'] = 'background'
            value['decision_reason'] = '已执行停止；' + value['decision_reason'][:110]
        return value

    try:
        if mode == 'decision':
            entry = decision_entry()
        else:
            entry = chat_entry(combined=mode == 'combined')
        uses_front = mode != 'combined' and not used_decision
        if mode == 'combined':
            # A candidate label can be copied from the input even when the
            # model expressly abstains. Keep the abstention, never promote the
            # candidate. Bindings and independent acoustic evidence still pass
            # through the normal per-utterance checks below.
            abstained = [row for row in entry['items']
                         if row['certainty'] == 'unknown' and row['person'] != 'unknown']
            if abstained:
                stages[-1]['abstained_speakers'] = [row['i'] for row in abstained]
                for row in abstained:
                    row['person'] = 'unknown'
        preparation = entry.pop('preparation' if mode == 'combined' else 'front', None)
        if mode == 'combined' and entry['route'] == 'prepare':
            # Keep the budget and candidate status even if a later check
            # forces a silent handoff. No additional transcript is needed.
            level = preparation.get('level') if preparation else None
            wait = snapshot['waiting']
            budget = wait.get('levels', {}).get(f'L{level}', {})
            stages[-1]['waiting_offer'] = {
                'allowed': wait.get('allowed') is True, 'level': level,
                'expected_seconds': budget.get('expected_seconds'), 'max_chars': budget.get('max_chars'),
                'proposed': bool(stages[-1].get('discarded_waiting_reply') or
                                 preparation and preparation.get('waiting_reply', '').strip())}
        reviewed_expression = ''
        if isinstance(preparation, dict) and entry['route'] == 'prepare':
            text_field = 'reply' if preparation.get('route') == 'self_reply' else 'waiting_reply'
            reviewed_expression = (preparation.get(text_field) or '').strip()
        work_error = ''
        try:
            updates, target, work_playback, links, coverage = read_work(
                entry, handoff, can_target=entry['route'] == 'prepare', input_refs=input_refs, speaking=bool(reviewed_expression))
        except ValueError as exc:
            work_error = str(exc)
            stages[-1].setdefault('work_error', work_error)
            updates, target, work_playback, links, coverage = {}, '', '', {}, {}
        for key in ('work_updates', 'work_target', 'work_playback', 'work_links', 'work_coverage'):
            entry.pop(key, None)
        native_choices_only = used_decision and getattr(delivery.get('_decision_entry'), 'protocol', '') == 'native-v3'
        try:
            accepted = gate._from_current(entry['items'], batch, '', model_explained=not native_choices_only,
                                          why_limit=160 if mode == 'split' else 120)
        except ValueError as exc:
            stages.append(dict(stage='identity', mode=mode, status='failed', **failure_details(exc, 'identity')))
            raise
        raw_watches = entry.pop('留心', ())
        if mode == 'combined' and raw_watches and handoff.get('在途慢思考'):
            # Both protocols use W numbers. A work ticket alone is never a
            # reference to an environment watch, including on create.
            watches = field.get('当前留心事项') or {}
            filtered = [w for w in raw_watches
                        if w.get('编号') not in handoff['在途慢思考']
                        or (w['操作'] != '新增' and w['编号'] in watches)]
            if len(filtered) != len(raw_watches):
                stages[-1]['discarded_work_refs_in_watches'] = len(raw_watches) - len(filtered)
                raw_watches = filtered
        accepted = replace(accepted, field_feedback=tuple(entry.pop('反馈', ())),
                           watch_updates=tuple(raw_watches) if isinstance(raw_watches, (list, tuple)) else (),
                           situation_update=entry.pop('situation_update', None),
                           question_update=entry.pop('question_update',None))
        from .situation import pending_question_material
        snapshot['open_questions'] = pending_question_material(field_reading, accepted.question_update,
                                                              guard=getattr(gate, '_situation_guard', None))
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
                if (entry['control'] != 'stop' and entry['route'] == 'background' and entry['utterance_complete'] != 'incomplete'
                        and not set(input_refs) <= links.keys()):
                    entry['route'] = 'prepare'
                    entry['process_refs'] = [f'I{r["n"]}' for r in batch]
                    if delivery.get('state') not in {'thinking', 'playing', 'paused', 'queued'}:
                        entry['control'] = 'redirect'
        # The listener explicitly deferred an answer to a just-played
        # question. Do not start a new watch to solicit that information.
        if (mode == 'combined' and delivery.get('_answered_question') and explicit_deferral(utterance)
                and entry['interaction'] == 'direct' and entry['utterance_complete'] == 'complete'
                and entry['control'] == 'keep' and entry['participation']['verdict'] == 'continue'
                and not overlap and not entry['pending_refs'] and input_refs[0] in entry['decision_refs']
                and batch[0].get('source') == 'voice' and accepted.items[0].speaker_level == '确定'
                and not str(batch[0].get('text') or '').rstrip().endswith(('?', '？'))
                and snapshot['state'].get('state') == 'completed' and not handoff.get('在途慢思考')
                and not handoff.get('仍需重新判断的原话')):
            accepted = replace(accepted, watch_updates=tuple(w for w in accepted.watch_updates
                               if w.get('操作') in ('取消', '兑现')))
            short = snapshot['short_chat']
            if (entry['route'] == 'background' and not entry['process_refs'] and preparation is None
                    and short.get('allowed') is True and short_reply_people_allowed(short, accepted.items)
                    and voice_interaction_has_basis(snapshot, text_only=True,
                                                   observed=observed_speech(batch, input_refs))):
                entry.update(route='prepare', process_refs=list(input_refs),
                             decision_reason='直接回应刚播完的提问并明确推迟，简短确认后结束话题')
                reviewed_expression = '好，下次再聊。'
                preparation = expand_preparation({'route': 'self_reply', 'reply': reviewed_expression})
                stages[-1]['deferred_question_ack'] = True
        # A correction can retire the old audio without ending the conversation.
        # Route it through the usual turn-taking checks before publishing any stop.
        playback = snapshot['state'].get('state')
        if (chat_mode and entry['route'] == 'wait' and entry['control'] == 'stop'
                and entry['utterance_complete'] == 'incomplete' and not entry['process_refs']
                and entry['pending_refs']):
            if entry['interaction'] == 'direct' and entry['participation']['verdict'] == 'continue':
                entry['control'] = 'redirect'
                stages[-1]['participation_control'] = 'redirect_wait'
            elif playback in {'stopped', 'completed', 'idle'} and entry['interaction'] == 'uncertain':
                entry.update(control='keep', route='background', pending_refs=[])
                stages[-1]['participation_control'] = 'idle_background'
        # Playback control has its own validity boundary. A downstream routing
        # contradiction must not swallow a valid stop grounded in this batch.
        handoff_wait = entry['control'] == 'redirect' and entry['route'] == 'wait'
        observed = observed_speech(batch, set(entry['process_refs'] + entry['pending_refs']).intersection(
            entry['decision_refs'])) if entry['interaction'] == 'direct' else ()
        if ((entry['route'] == 'prepare' or handoff_wait) and entry['control'] != 'stop'
                and not voice_interaction_has_basis(snapshot, text_only=chat_mode, observed=observed)):
            stages.append({'stage': 'interaction_grounding', 'mode': mode, 'status': 'background',
                           'reason': '环境语音只有对人提问，未提供称呼、有效视觉或既有匠石交往依据'})
            entry.update(interaction='none', route='background', control='keep', process_refs=[], pending_refs=[],
                         decision_reason='缺少与匠石交往的具体依据，保留原话为背景')
            preparation = None
            updates, target, work_playback, links, coverage = {}, '', '', {}, {}
        current_refs = {f'I{r["n"]}' for r in batch if r.get('source') != 'visual_environment'}
        # A valid stop+operation is published below as a single full entry. If its
        # route is malformed, still honor an independently grounded stop.
        # Only validated routing may affect work from another turn.
        stop_with_scope = (chat_mode and entry['route'] == 'prepare' and entry['process_refs']
                           and entry['utterance_complete'] != 'incomplete')
        if (early_stop is None and entry['control'] == 'stop' and not stop_with_scope
                and current_refs.intersection(entry['decision_refs'])):
            if not current():
                raise JEVStaleError('停止许可已失效')
            stopping = replace(accepted, action='stop', control='stop', route='background',
                entry_route='background', interaction=entry['interaction'],
                utterance_complete=entry['utterance_complete'],
                reason=entry['decision_reason'], decision_reason=entry['decision_reason'],
                decision_refs=tuple(entry['decision_refs']))
            if entry['route'] == 'background' and not entry['process_refs']:
                stopping = replace(stopping, work_updates=updates, work_target=target, work_playback=work_playback,
                                   work_links=links, work_coverage=coverage)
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
            # The speaker can finish a short interjection while taking the
            # floor. Do not turn the conflicting completion signal into a
            # resume or an answer. Retain the explicit yield and listen.
            if (chat_mode and playback == 'paused' and not handoff.get('在途慢思考')
                    and entry['participation']['verdict'] == 'continue' and entry['interaction'] == 'direct'
                    and entry['utterance_complete'] == 'complete' and not overlap
                    and len(batch) == 1 and batch[0].get('source') == 'voice'
                    and not process and pending == input_refs and pending[0] in entry['decision_refs']
                    and pending[0] not in before):
                entry['utterance_complete'] = 'uncertain'
                stages.append({'stage': 'playback_control', 'status': 'normalized', 'mode': mode,
                               'reason': '暂停中明确让话并等后文，完整度矛盾，保留原话待续'})
            grounded_wait = (entry['interaction'] == 'direct' and entry['utterance_complete'] != 'complete'
                             and not process and bool(set(pending) & current_refs & set(entry['decision_refs'])))
            # The previous answer has already finished. Only redirect a complete,
            # independently grounded continuation, never an ambiguous interruption.
            if (chat_mode and playback == 'completed' and not overlap and not handoff.get('在途慢思考')
                    and entry['interaction'] == 'direct' and entry['participation']['verdict'] == 'continue'
                    and entry['utterance_complete'] == 'complete' and not process and pending == input_refs
                    and set(pending) <= set(entry['decision_refs']) and not set(before).intersection(pending)
                    and (snapshot['state'].get('interaction_origin') or observed)
                    and all(r.get('source') == 'voice' for r in batch)):
                control, route, process, pending = 'keep', 'prepare', pending, ()
                entry.update(control=control, route=route, process_refs=list(process), pending_refs=[])
                stages.append({'stage': 'playback_control', 'status': 'normalized', 'mode': mode,
                               'reason': '原表达已结束，完整直接发言转为正常处理'})
            elif grounded_wait and (playback in {'completed', 'idle', 'stopped'}
                                  or playback == 'thinking'
                                  and all(v in ('keep', 'hold') for v in updates.values())):
                control = 'keep'
                stages.append({'stage':'playback_control', 'status':'normalized', 'mode':mode,
                               'reason':'原表达未在播放，保留本批待续原话，无须打断'})
            elif grounded_wait and playback == 'queued':
                # All speech precedes playback in a queue. Only yield the queued
                # reply, leaving independent slow work under its own updates.
                if updates:
                    work_playback = 'stop'
            elif (not grounded_wait or playback not in {'playing', 'paused'}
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
        complete_direct = (route == 'prepare' and entry['interaction'] == 'direct'
                           and entry['utterance_complete'] == 'complete' and control != 'stop'
                           and not overlap and not pending and process == input_refs)
        recall_place = place_lookup and (complete_direct or
            bool(place_refs.intersection(process)) and route == 'prepare' and control != 'stop'
            and entry['interaction'] == 'direct' and entry['utterance_complete'] == 'complete' and not overlap)
        needs_context_review = route == 'prepare' and control != 'stop' and bool(review_refs.intersection(process))
        if needs_context_review and len(process) == 1 and process[0] in followup_refs:
            # Preserve the original verdict in model_raw, but don't prime the next
            # turn with a potentially invented person or a write receipt.
            entry['decision_reason'] = '本句省略了要记住的对象，需结合此前原话、已播答复和刚才所见核对。'
        review_claim = unverified_record_claim(reviewed_expression)
        if preparation and (needs_context_review or review_claim or recall_place and preparation['route'] == 'self_reply'):
            # Do this before publishing the entry. The discarded expression
            # cannot settle earlier work or claim its playback slot.
            coverage, reviewed_expression = {}, ''
            preparation = {**preparation, 'route': 'main', 'reply': '', 'waiting_reply': ''}
        # A fresh direct reply may take the turn from an unspoken idle review.
        # The host confirms the actual interruption before admitting its text.
        yield_idle = (chat_mode and on_entry is not None and delivery.get('_idle_review') is True
                      and snapshot['state'].get('state') == 'thinking' and control in {'keep','redirect'}
                      and route == 'prepare' and entry['interaction'] == 'direct'
                      and entry['utterance_complete'] == 'complete' and not pending and not overlap
                      and preparation and preparation.get('route') == 'self_reply')
        if yield_idle:
            control = 'redirect'
        accepted = replace(accepted, interaction=entry['interaction'], control=control,
            work_updates=updates, work_target=target, work_playback=work_playback, work_links=links, work_coverage=coverage,
            action='stop' if control == 'stop' and route != 'prepare' else 'respond' if route == 'prepare' else 'ignore',
            entry_route=route, route='main' if route == 'prepare' else route,
            utterance_complete=entry['utterance_complete'], process_refs=process, pending_refs=pending,
            decision_reason=entry['decision_reason'], decision_refs=tuple(entry['decision_refs']),
            reason=entry['decision_reason'], silent_operation=control == 'stop' and route == 'prepare',
            entry_support=main_support, stage_records=tuple(stages))
        # Exclude unfinished inputs from downstream rendering; keep identity judgments intact.
        selected = set(process)
        accepted = replace(accepted, items=tuple(replace(i, to_jiangshi='no', relevance='unrelated')
                           if route == 'prepare' and f'I{i.n}' not in selected else i for i in accepted.items))
        if early_stop is not None:
            accepted = replace(accepted, control_applied=type(early_stop) is int,
                               applied_epoch=early_stop if type(early_stop) is int else None)
        short, waiting = snapshot['short_chat'], snapshot['waiting']
        selected_items = [i for i in accepted.items if f'I{i.n}' in selected]

        # A malformed handoff over an unrelated background card must not leave
        # a direct simple invitation/greeting muted while the old card stays untouched.
        floor_available = ((bool(updates) or bool(work_error) and control == 'keep' and entry['interaction'] == 'direct')
                           and snapshot['state'].get('state') == 'thinking'
                           or work_playback in ('pause', 'stop'))

        needs_visual_check = bool(visual_check_refs & selected)

        def direct_blockers(detail, *, own_playback=False):
            checks = {
                'short_chat_permission': short.get('allowed') is True,
                'direct_interaction': entry['interaction'] == 'direct',
                'playback_control': work_playback != 'continue' and (own_playback or control == 'redirect' or control == 'keep' and
                    (floor_available or snapshot['state'].get('state') in {'completed', 'idle'})),
                'no_overlap': not overlap, 'no_pending_inputs': not pending,
                'not_visual_environment': all(r.get('source') != 'visual_environment' for r in batch),
                'selected_person_matches_permission': short_reply_people_allowed(short, selected_items, allow_unknown=uses_front or mode == 'combined'),
                'visual_grounding_satisfied': (not needs_visual_check) or jev_saw_image,
                'simple_without_extra_material': (detail['level'] == 3 or own_playback and detail['level'] == 2)
                    and not detail['recall_memory'] and
                    (detail['main_image'] == 'omit' or not snapshot['availability']['image_available'])
                    and (not chat_mode or not detail.get('recall_query', '').strip()),
            }
            return [key for key, passed in checks.items() if not passed]

        if arrival and route == 'prepare' and control != 'stop':
            # No audio has been released. The forecast is not an observation.
            # Do not let the draft's "already here" claim reach the field or
            # pay off an existing watch. The ordinary contact checks still apply.
            # Named, negated and compound requests also need review. A draft
            # creating a generic watch must not survive that handoff.
            accepted = replace(accepted, field_feedback=(), watch_updates=())
            isolated = not handoff.get('在途慢思考') or (
                updates.keys() == handoff['在途慢思考'].keys()
                and all(value == 'hold' for value in updates.values()))
            if (arrival == 'newcomer' and complete_direct and field and not work_error
                    and not coverage and not target and not links and isolated
                    and not accepted.silent_operation
                    and input_refs[0] in entry['decision_refs']
                    and selected_items and selected_items[0].speaker_level == '确定'
                    and not direct_blockers(expand_preparation({'route': 'self_reply', 'reply': '好。'}))):
                reviewed_expression = '好，等人进来我再打招呼。'
                preparation = expand_preparation({'route': 'self_reply', 'reply': reviewed_expression})
                accepted = replace(accepted, watch_updates=(newcomer_watch(),),
                                   reason='确认未来约定，等见到来人再问候',
                                   decision_reason='确认未来约定，等见到来人再问候')
                stages[-1]['greeting_on_arrival'] = 'watch'
            else:
                # Let main cognition handle a named visitor or an ambiguous
                # instruction. Never use a premature salutation as a filler.
                coverage, reviewed_expression = {}, ''
                accepted = replace(accepted, work_coverage={})
                if preparation and preparation['route'] == 'main':
                    preparation = {**preparation, 'reply': '', 'waiting_reply': ''}
                else:
                    preparation = expand_preparation({'route': 'main', 'level': 1})
                stages[-1]['greeting_on_arrival'] = 'review'

        # An isolated salutation can arrive in the reply field of an otherwise
        # empty handoff. Never convert an actual question, task or recall.
        if (chat_mode and complete_direct and len(batch) == 1 and preparation
                and preparation['route'] == 'main' and not preparation['waiting_reply'].strip()
                and preparation['main_image'] == 'omit' and not handoff.get('在途慢思考')
                and not target and not updates and not links and not direct_blockers(preparation)
                and all(re.fullmatch(r'(?:你好呀?|您好|嗨|哈喽|hello|hi)[。.!！～~\s]*', value.strip(), re.I)
                        for value in (batch[0].get('text', ''), preparation['reply']))):
            preparation = {**preparation, 'route': 'self_reply'}
            stages.append({'stage':'greeting', 'status':'normalized', 'mode':mode})

        delivered_front = False
        if on_entry and early_stop is None:
            if not current():
                raise JEVStaleError('入口材料已失效，不执行旧控制')
            # A control for an idle player cannot target this entry's own later
            # answer. Reconcile late metadata only against that actual delivery.
            own_front = (chat_mode and speech_claimed and route == 'prepare'
                         and snapshot['state'].get('state') in {'completed', 'idle'}
                         and entry['participation']['verdict'] in {'continue', 'idle'}
                         and entry['utterance_complete'] == 'complete' and process == input_refs and len(process) == 1
                         and not (target or updates or links or work_playback)
                         and preparation and preparation['route'] == 'self_reply' and reviewed_expression
                         and preparation['main_image'] == 'omit' and not direct_blockers(preparation, own_playback=True))
            ack = preparation['waiting_reply'].strip() if own_front else ''
            candidate = own_front and control == 'stop' and preparation['level'] == 3 and not ack
            # An acknowledgement alone is not an answer. Preserve the original
            # level, and only suppress an exact duplicate opening followed by an answer.
            redundant = (own_front and complete_direct and control == 'keep' and preparation['level'] == 2
                         and ack and reviewed_expression.startswith(ack)
                         and reviewed_expression[len(ack):].strip(' ，。！？.!?'))
            state = on_entry(replace(accepted, early_reply_candidate=reviewed_expression)
                             if candidate or redundant else accepted)
            if state is False:
                raise JEVStaleError('JEV入口结果已失效')
            if (candidate or redundant) and isinstance(state, EarlyReplyReceipt):
                accepted = replace(accepted, silent_operation=False, played_early_reply_id=state.reply_id)
                delivered_front = True
                if redundant:
                    preparation = {**preparation, 'waiting_reply':''}
                    stages.append({'stage':'played_front', 'status':'retained', 'mode':mode})
                    state = None
                else:
                    state = state.epoch
            if type(state) is int:
                accepted = replace(accepted, control_applied=True, applied_epoch=state)
        if route != 'prepare':
            if preparation is not None:
                raise ValueError('背景或等待不能附带回应准备')
            return replace(accepted, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
        # Both chat protocols must clear the same playback guard. Only split
        # defers the *choice of materials* to a separate model.
        if preparation is not None and (uses_front or mode == 'combined' and preparation['route'] == 'self_reply'):
            deferred = (control == 'stop' and not delivered_front or entry['interaction'] != 'direct'
                        or entry['utterance_complete'] != 'complete' or overlap or pending
                        or preparation['route'] == 'self_reply' and
                        snapshot['state'].get('state') in {'thinking', 'playing', 'paused', 'queued'}
                        and not (floor_available or yield_idle and accepted.control_applied
                                 or late_visual and control == 'redirect' and accepted.control_applied))
            if chat_mode and not deferred:
                if preparation['route'] == 'self_reply':
                    blocked = direct_blockers(preparation, own_playback=delivered_front)
                    deferred = bool(blocked or not preparation['reply'].strip() or preparation['waiting_reply'].strip()
                                    or preparation['main_image'] != 'omit')
                    if blocked:
                        stages.append({'stage':'short_reply_permission','mode':mode,'status':'blocked','reasons':blocked})
                else:
                    deferred = bool(preparation['reply'].strip() or
                                    preparation['recall_memory'] != bool(preparation['recall_query'].strip()))
            stage = 'combined_reply' if mode == 'combined' else 'split_front'
            if deferred:
                preparation = None
                stages.append({'stage':stage,'mode':mode,'status':'deferred',
                               'reason':'入口未取得可直接采用的回答或交接条件'})
            else:
                stages.append({'stage':stage,'mode':mode,'status':'accepted','route':preparation['route']})
        if (chat_mode and preparation is None and complete_direct and control == 'keep'
                and not target and not coverage and not work_error and not reviewed_expression
                and not (recall_place or needs_context_review or review_claim)
                and links and set(process) == links.keys() and all(updates.get(ref) == 'keep' for ref in links.values())
                and not handoff.get('仍需重新判断的原话')):
            # These utterances already have a named answer in flight. The host
            # waits for its actual receipt and checks semantic coverage then.
            # No separate main turn is scheduled, so an extra material-selection
            # call would only delay that answer (and could lose it on timeout).
            if not current():
                raise JEVStaleError('关联原答时入口材料已失效')
            preparation = {'route':'main', 'reply':'', 'waiting_reply':'', 'level':1,
                           'recall_memory':False, 'recall_query':'', 'main_image':'include'
                           if snapshot['availability']['image_available'] else 'omit'}
            stages.append({'stage':'linked_answer', 'mode':mode, 'status':'accepted'})
        if mode == 'split' and preparation is None:
            from .jev_material import split_handoff_text
            from .jev_prompts import SPLIT_HANDOFF_INSTRUCTION
            preparing_handoff = True
            instruction = SPLIT_HANDOFF_INSTRUCTION + ('\n' + THINKING_TURN if floor_available else '')
            detail = call('voice_jev_handoff', instruction,
                          split_handoff_text(snapshot, entry, floor_available=floor_available), handoff_schema())
            preparation = {**detail, 'route': 'main', 'reply': ''}
            preparing_handoff = False
        bridge = delivery.get('_decision_entry')
        if mode == 'decision' and used_decision and getattr(bridge, 'protocol', '') == 'native-v3':
            from jshi.decision.jev_native import PREPARE, decode_prepare, REPLY_INSTRUCTION
            try:
                result, config = native_decision(bridge, preparation_text(snapshot, entry), 'voice_jev_prepare', questions=PREPARE)
                stages.append({'stage': 'decision_prepare', 'mode': mode, 'status': result.status,
                               'model': result.model, 'ms': result.elapsed_ms, 'answers': dict(result.answers)})
                if not current(): raise JEVStaleError('JEV准备返回已失效')
                preparation = decode_prepare(result, config['entry_thresholds'][config['provider']]['address'])
                if target and preparation['route'] == 'self_reply':
                    preparation['route'] = 'main'
                if preparation['route'] == 'self_reply' and not (recall_place or needs_context_review):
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
            except JEVStaleError:
                raise
            except Exception as exc:
                stages.append({'stage': 'decision_prepare_fallback', 'mode': mode, 'status': 'fallback',
                               'reason': type(exc).__name__ + ':' + str(exc)})
                preparation = None
        if not current():
            raise JEVStaleError('交接主认知时入口材料已失效')
        if mode == 'combined' and preparation is None and (recall_place or needs_context_review or needs_visual_check):
            # Do not lose an independently established visual/identity check
            # when the combined model omitted or malformed the handoff.
            preparation = expand_preparation({'route': 'main', 'level': 1})
        if preparation is None:
            return silent_handoff('入口已选定交接原话，本轮未取得可直接采用的回应或材料选择')
        if not needs_context_review and (review_claim or unverified_record_claim(preparation.get('reply'))
                                         or unverified_record_claim(preparation.get('waiting_reply'))):
            # Keep the model's query when supplied. With no query, main already
            # uses the selected original utterance, never the rejected claim.
            preparation = {**preparation, 'route':'main', 'reply':'', 'waiting_reply':'',
                           'level':min(preparation['level'], 2),
                           'recall_memory':complete_direct or preparation['recall_memory']}
            stages.append({'stage':'record_claim', 'mode':mode, 'status':'normalized',
                           'reason':'快答没有检索或保存回执，交主认知核对原问题'})
        if needs_context_review:
            preparation = {**preparation, 'route': 'main', 'reply': '', 'waiting_reply': '', 'level': 1}
            if person_review_refs.intersection(process):
                stages.append({'stage': 'person_review', 'mode': mode, 'status': 'accepted',
                               'reason': '人物指认或记人请求交主认知核对，保留原说话人归属'})
            if followup_refs.intersection(process):
                stages.append({'stage': 'context_review', 'mode': mode, 'status': 'accepted',
                               'reason': '记住的对象省略，交主认知核对前文和刚才所见'})
        room_contents = any(history_refs.get(ref) == 'contents' for ref in process)
        if recall_place and (preparation['route'] == 'self_reply' or not preparation['recall_memory']
                             or (room_contents and not preparation['recall_query'].strip())
                             or (snapshot['availability']['image_available'] and preparation['main_image'] != 'include')):
            fallback_query = ('这个房间以前见过或介绍过的陈设、物品和布局' if room_contents
                              else '当前场所的名称、以往确认的地点和可核对的环境特征')
            preparation = {**preparation, 'route': 'main', 'reply': '', 'recall_memory': True,
                           'main_image': 'include' if snapshot['availability']['image_available'] else preparation['main_image'],
                           'recall_query': preparation['recall_query'] if preparation['recall_memory']
                           and preparation['recall_query'].strip() else fallback_query}
            stages.append({'stage': 'place_recall', 'mode': mode, 'status': 'normalized',
                           'reason': '当前地点待核或询问房间过往，交主认知核对地点经验'})
        if needs_visual_check and not jev_saw_image and (preparation['route'] == 'self_reply' or (snapshot['availability']['image_available'] and preparation['main_image'] != 'include')):
            preparation = {**preparation, 'route': 'main', 'reply': '', 'waiting_reply': '',
                           'main_image': 'include' if snapshot['availability']['image_available'] else preparation['main_image']}
            stages.append({'stage': 'visual_grounding', 'mode': mode, 'status': 'normalized',
                           'reason': '涉及画面、地点或视觉核实且快思考未看图，交主认知带图核对'})
        hint = {'level': preparation['level'], 'needs': [], 'recall_memory': preparation['recall_memory'],
                'main_image': preparation['main_image']}
        query = preparation.get('recall_query', '').strip()
        if preparation['recall_memory'] and query:
            hint['recall_query'] = query
        if not snapshot['availability']['image_available']:
            hint['main_image'] = 'omit'
        direct = ''
        if preparation['route'] == 'self_reply':
            blocked = direct_blockers(preparation, own_playback=delivered_front)
            if blocked:
                stages.append({'stage':'short_reply_permission','mode':mode,'status':'blocked','reasons':blocked})
            else:
                direct = preparation['reply'].strip()
        if preparation['route'] == 'self_reply' and not direct:
            return silent_handoff('本轮直接回答未通过许可或没有可交付正文')
        route = 'self_reply' if direct else 'main'
        brief = ''
        budget = waiting.get('levels', {}).get(f'L{hint["level"]}', {})
        if (route == 'main' and waiting.get('allowed') is True and work_playback != 'continue'
                and (not handoff.get('在途慢思考') or preparation['waiting_reply'].strip() == reviewed_expression)
                and (control == 'redirect' or control == 'keep' and
                     (floor_available or snapshot['state'].get('state') in {'completed', 'idle'}))
                and entry['interaction'] == 'direct' and not pending and not overlap
                and (not chat_mode or entry['utterance_complete'] == 'complete'
                     and (floor_available or snapshot['state'].get('state') not in {'thinking', 'playing', 'paused', 'queued'}))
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
        from .jev_errors import local_cooldown_status
        if status := local_cooldown_status(exc):
            cooldown_owner._unavailable_until = monotonic() + 60
            cooldown_owner._unavailable_error = f'{type(exc).__name__}: HTTP {status}'
        details = failure_details(exc, 'routing')
        if not stages or stages[-1]['status'] != 'failed':
            stages.append(dict(stage='routing', mode=mode, status='failed', **details))
        message = details['error']
        if preparing_handoff and not isinstance(exc, JEVStaleError):
            if current():
                # A failed second call cannot erase accepted control or scope.
                return silent_handoff('交接材料未完成，按已确认原话范围静默交主认知')
            # Preserve both the provider's failure and the reason not to act on it.
            stale = failure_details(JEVStaleError('交接失败时原输入已失效'))
            stages.append(dict(stage='handoff_validity', mode=mode, status='failed', **stale))
            message = stale['error']
        if accepted is not None:
            # Keep valid identity and already-applied controls; a failed preparation never speaks.
            return replace(accepted, action='stop' if accepted.control == 'stop' else 'ignore',
                route='background', direct_reply='', waiting_reply='', main_prompt_hint=None,
                routing_error=message, model_error=message, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
        action, reason = gate._unavailable_hold(delivery, batch_reason='快思考未能判断')
        items = gate._items_for(batch, 'no', reason)
        items = tuple(replace(i, speaker_pick=gate._selected_text(r), speaker_level='确定',
                              speaker_reason='文字输入由用户选择人物') if gate._selected_text(r) else i
                      for i, r in zip(items, batch))
        return BatchDecision(action=action, reason=reason, items=items, route='background', control='keep',
                             model_error=message, stage_records=tuple(stages), model_raw=raw, entry_support=main_support)
