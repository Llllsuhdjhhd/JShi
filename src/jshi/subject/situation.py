"""Material a main cognition actually saw and can contribute to the shared situation."""
import re
import json
from dataclasses import replace
from jshi.situation import SPATIAL_SCOPE, SUMMARY_SCOPE, question_context, thinking_fields
from jshi.situation.place_read import field_for_question, recall_clarification, room_recall_request, sight_scope
from jshi.core.scene_context import SITUATION_OVERVIEW_TASK

SITUATION_INSTRUCTION = ('【逐渐熟悉眼前的事】\n' + SITUATION_OVERVIEW_TASK +
    '有空间依据时用独立的“所处空间”接续先前布局、位置和当事人的说明。地名未知也可熟悉一处地方；换视角接着原处写，受挡保留最后知道的位置，确有移动才把上一处压成经过。重访时用眼前见闻核对既有经验。')
SCOPE_INSTRUCTION = '更新原栏目可填scope_ref的知号。过去确认过的认识也可由新证据纠正。'
SUPERSEDES_INSTRUCTION = '若是原断言被独立依据推翻，以知号指明范围、supersedes填true；普通进展只更新当前状态。'
RECHECK_INSTRUCTION = ('核号表示尚有异议，结合两边依据写recheck_ref与decision：'
                      'accept采用异议，keep保留原判，unknown暂撤定论。')
EVIDENCE_INSTRUCTION = 'evidence_refs只引实际用到的本轮材料，按本次可选代号填写。'


def situation_instruction(refs):
    return ''.join((SITUATION_INSTRUCTION, SCOPE_INSTRUCTION if refs.get('scopes') else '',
                    SUPERSEDES_INSTRUCTION if refs.get('scopes') and refs.get('evidence') else '',
                    RECHECK_INSTRUCTION if refs.get('reviews') else '',
                    EVIDENCE_INSTRUCTION if refs.get('evidence') else ''))


def current_anchors(current):
    speaker = current.speaker
    people = ()
    human = [i for i in current.input_items if i.get('source') in ('text', 'audio')]
    if (speaker and speaker.status == 'confirmed' and speaker.object_id and human
            and all(i.get('actor_id') == speaker.object_id and i.get('identity_level') == '确定' for i in human)):
        people = (speaker.object_id,)
    from jshi.vision.scene import current_place_id
    visual = current.visual_snapshot or {}
    place = current_place_id(visual)
    if snap := getattr(current, 'situation_snapshot', None):
        from jshi.situation.spatial import reported_place
        place = reported_place(snap, place, visual.get('captured', 0))
    return people, place


def link_spoken_place(process, subject, current, envelope):
    """Join the visual store's accepted report to the live, already observed spatial field."""
    from jshi.vision.scene import place_answer
    snap = getattr(current, 'situation_snapshot', None)
    if (not snap or not envelope or envelope.source != 'microphone'
            or not envelope.visual_context_fixed or not envelope.visual_field_anchor
            or snap['session_id'] != envelope.session_id or len(envelope.current_utterances) != 1):
        return
    line = envelope.current_utterances[0]
    if line.overlap or not line.input_id or line.speaker.method == 'visual_scene' or not place_answer(line.text):
        return
    return _link_place_frame(process, subject, snap, current.visual_snapshot, envelope.visual_field_anchor, line)


def _link_place_frame(process, subject, snap, view, anchor, line):
    start, end = line.recorded_start_at_ms, line.recorded_end_at_ms
    store = process.vision.store
    fact = store.place_report(subject, line.input_id)
    if (not fact or fact['observation'].strip() != line.text.strip() or not start or not end or end < start
            or fact['spoken_at'] != start / 1000):
        return
    frame = fact['frame']
    if not fact['feature_snapshot'] and not start/1000-2 <= store.frame(frame, subject)['captured'] <= end/1000+2:
        return
    scene = store.live_spatial_scope(subject, frame, fact['capture'])
    if not scene or (anchor != frame and scene != store.live_spatial_scope(subject, anchor, fact['capture'])):
        return
    # Credit a particular description only when it actually described the named frame.
    snapshot = (view or {}).get('id', '') if view and view['frame'] == frame and view.get('description_frame') == frame else ''
    space = snap['fields'].get(SPATIAL_SCOPE, {}).get('support', {}).get('space', {})
    comparison = ''
    latest = space.get('pending') or space.get('latest') or {}
    if (space.get('scene') == list(scene) and latest.get('refs')
            and not {frame, snapshot}.intersection(latest['refs'])
            and (not space.get('label') or space.get('place_id') == fact['place_id'])):
        comparison = store.preceding_place_frame(subject, frame, fact['capture'], fact['place_id'], latest['refs'])
    return process.situation.name_observed_space(subject, snap, scene=scene, label=fact['place'],
        place_id=fact['place_id'], quote=fact['observation'], input_id=line.input_id,
        snapshot=snapshot or frame, frame=frame, at=end/1000, compared_frame=comparison)


def remember_place_statement(process, subject, session, line, *, anchor, snapshot_id, dialogue, named_here=False):
    """A location explicitly reported to the subject is usable even on a silent turn."""
    from jshi.core.envelope_sources import speech_envelope
    from jshi.situation.spatial import report_key
    from jshi.vision.service import VisionService
    label = VisionService.spoken_place_name(subject, session, line, dialogue, named_here=named_here)
    if not label:
        return
    frozen = process.situation.current(subject, session)
    store = getattr(process.vision, 'store', None)
    fact = None
    if store and anchor:
        envelope = replace(speech_envelope(session, (line,), (line,), line.speaker, line.text, ()),
            visual_snapshot_id=snapshot_id, visual_field_anchor=anchor, visual_context_fixed=True)
        view = store.snapshot(snapshot_id, subject) if snapshot_id else None
        process.vision.complete_spoken_place(subject, view, envelope, None, dialogue, named_here=named_here)
        fact = store.place_report(subject, line.input_id)
        if fact and fact['observation'] == line.text and fact['place'] == label:
            linked = _link_place_frame(process, subject, frozen, view, anchor, line)
            if linked and SPATIAL_SCOPE in linked['applied_fields']:
                return linked
        else:
            fact = None
    # Preserve the testimony independently of camera availability. A speech-only
    # key can continue a grounded report in this session.
    field = '地点陈述' if SPATIAL_SCOPE in frozen['fields'] else SPATIAL_SCOPE
    at = line.recorded_end_at_ms/1000
    proposal = process.situation.propose(subject, session_id=session, process_id=frozen['process_id'],
        base_revision=frozen['revision'], source='place_statement', source_id=line.input_id, occurred_at=at,
        changes={field: f'眼下在{label}。对方说：“{line.text}”'}, evidence=(line.input_id,),
        place_id=fact['place_id'] if fact else report_key(subject, frozen, label, line.input_id), live_fields=(field,))
    return process.situation.apply(proposal)


def question_text(current):
    # A voice envelope may prefix its rendered text with an attributed speaker.
    # Interpret the selected utterance itself, never a guessed name prefix.
    if len(current.input_items) == 1 and current.input_items[0].get('source') in ('audio', 'text'):
        return current.input_items[0].get('text') or current.input_text
    return current.input_text


def freeze_situation(process, current, *, visual_initiative=False, visual_frame=None, recall_query=''):
    sid = current.subject_state.subject_id
    people, place = current_anchors(current)
    visual = current.visual_snapshot or {}
    reviewed_sample = None
    if visual_initiative and visual_frame and visual_frame != visual.get('frame'):
        # A delayed handoff may carry only text about the reviewed frame.
        # Its face evidence remains usable without attaching a historical image.
        vision = getattr(process,'vision',None)
        scope = vision.store._brief_scope(sid,visual_frame) if vision else None
        place = ''
        visual = {}
        if scope:
            visual = {'id':visual_frame, 'frame':visual_frame, 'captured':scope['captured']}
            if vision.config.face_enabled:
                visual['analysis'] = vision.store.evidence(visual_frame,sid)
    if current.cognition_mode == 'initiative' and visual.get('frame') and visual.get('captured'):
        from jshi.vision.evidence import visible_people
        from jshi.vision.store import image_current
        from time import time
        if image_current(visual, time()) and visual.get('reason') not in ('recall_image','observation_result'):
            direct = visible_people(visual,direct_only=True)
            people = tuple(dict.fromkeys((*people, *(oid for oid in direct if
                (profile := process.profiles.get(oid)) and profile.status != 'rejected'))))
            if visual_initiative and not current.visual_snapshot:
                reviewed_sample = {'id':visual['frame'], 'captured':visual['captured']}
    short = current.prompt_level == 3
    session = current.source_session_id or process._media_context
    question = question_text(current)
    snap = process.situation.current(sid, session,
        room_history=room_recall_request(recall_query if recall_query and recall_clarification(question) else question),
        people=people, places=(place,) if place else (), field_chars=520 if short else 1000,
        review_chars=750 if short else 1350, visual_initiative=visual_initiative,
        interaction_frame=(visual_frame or visual.get('frame','')) if visual_initiative else None)
    if visual_frame:
        snap['visual_anchor'] = visual_frame
    if reviewed_sample:
        snap['reviewed_sample'] = reviewed_sample
    frozen = process.situation_questions.read(sid, snap['process_id'], people, chars=540,
        visual_session=session if visual_initiative else None)
    from jshi.situation.budget import freeze_view, SHORT_VIEW_CHARS, VIEW_CHARS
    labels = dict(current.object_codes)
    if current.speaker and current.speaker.object_id and current.speaker.label:
        labels[current.speaker.object_id] = current.speaker.label
    snap, frozen = freeze_view(snap, frozen, chars=SHORT_VIEW_CHARS if short else VIEW_CHARS, labels=labels)
    from jshi.situation.environment import field_port
    if organizer := field_port(process,snap):
        represented = set(snap.get('environment_assessment',{}).get('evidence', ()))
        if visual.get('frame'):
            represented.add(visual['frame'])
        represented.update(item['input_id'] for item in current.input_items if item.get('input_id'))
        snap['environment_live'] = organizer.live(sid,session=session,exclude=represented)
        snap['field_feedback_version'] = snap.get('field_state',snap.get('environment_assessment',{})).get('version',0)
    return replace(current, situation_snapshot=snap, question_snapshot=frozen)


def live_sample(process, subject, anchor):
    """Check the capture and the field's withdrawal record before using its pixels or text."""
    from time import time
    from jshi.situation.place_evidence import withdrawn
    from jshi.vision.store import image_current
    store = process.vision.store
    try:
        sample = store.frame(anchor, subject)
        if not image_current(sample, time()) or not store.frame_is_live(subject, anchor, sample['capture_id']):
            return None
    except KeyError:
        return None
    if getattr(process, 'situation', None):
        with process.situation._transaction() as db:
            if withdrawn(db, subject, anchor):
                return None
    return sample


def current_sample(process, current):
    """Select the frozen shot, including a handoff that overtook the last slow snapshot."""
    snapshot = current.situation_snapshot
    subject = current.subject_state.subject_id
    visual = current.visual_snapshot or {}
    anchor = snapshot.get('visual_anchor') or visual.get('frame') or next((
        p['reference'] for p in reversed(current.input_parts) if 'handoff_at' in p and p.get('reference')), '')
    if not anchor:
        return current, None
    sample = live_sample(process, subject, anchor)
    live = sample is not None
    if not live:
        state = dict(snapshot['field_state'])
        for key in ('current_view', 'earlier_views'):
            state[key] = [r for r in state.get(key, ()) if r.get('frame') != anchor]
        snapshot = {**snapshot, 'field_state': state}

    def keep(parts):
        return tuple(p for p in parts if p.get('kind') != 'image' or live and p.get('reference') == anchor)

    parts = keep(current.input_parts)
    items = tuple({**r, 'parts': keep(r['parts'])} if 'parts' in r else r for r in current.input_items)
    if live and not any(p.get('kind') == 'image' for p in parts):
        parts = ({'kind': 'image', 'reference': anchor, 'captured': sample['captured']}, *parts)
    current = replace(current, input_parts=parts, input_items=items,
                      situation_snapshot={**snapshot, 'visual_anchor': anchor},
                      visual_snapshot=visual if live and visual.get('frame') == anchor else None,
                      main_image='include' if live else 'omit', force_image_review=bool(live))
    return current, sample


def inspect_unattached_sample(process, current, sample):
    """Text-only main cognition can ask the visual worker once, outside the field transaction."""
    import logging
    snap = current.situation_snapshot
    anchor, state = snap['visual_anchor'], snap['field_state']
    visual = current.visual_snapshot or {}
    if visual.get('independent_view') is True and visual.get('description'):
        return current
    for row in (*state.get('current_view', ()), *state.get('earlier_views', ())):
        if row.get('frame') == anchor and row.get('independent') is True and row.get('text'):
            return current
    # Reuse a very recent independent single-frame view (<=3s) unless the frame
    # reports a major scene change, avoiding a duplicate synchronous 4B call.
    if visual.get('change_degree') != 'major':
        sample_at = sample.get('captured') or 0
        for row in state.get('current_view', ()):
            row_at = row.get('captured') or 0
            if (row.get('independent') is True and row.get('text')
                    and row_at > 0 and 0 <= sample_at - row_at <= 3.0):
                return current
    inspect = getattr(process.vision, 'inspect_sample', None)
    if not inspect:
        return current
    try:
        text = inspect(current.subject_state.subject_id, anchor, current.input_text)
    except Exception:
        logging.getLogger(__name__).debug('Single-frame inspection unavailable', exc_info=True)
        return current
    if not text or not live_sample(process, current.subject_state.subject_id, anchor):
        return current
    seen = dict(source='单图核对', frame=anchor, text=text, captured=sample['captured'], independent=True)
    earlier = [r for r in (*state.get('current_view', ()), *state.get('earlier_views', ()))
               if r.get('captured', 0) < sample['captured']]
    projected = {**state, 'current_view': [seen], 'earlier_views': earlier}
    return replace(current, situation_snapshot={**snap, 'field_state': projected},
                   visual_material_note='本轮采样的独立单图核对')


def situation_material(process, current):
    snap = current.situation_snapshot
    native = snap is not None and 'field_state' in snap
    visual_scope = sight_scope(question_text(current)) if native else ''
    inputs = {i['input_id']:i['text'] for i in current.input_items if i.get('input_id') and i.get('text')}
    groups = thinking_fields(snap or {}, scene_text=current.interaction_scene, inputs=inputs)
    labels = dict(current.object_codes)
    if current.speaker and current.speaker.object_id and current.speaker.label:
        labels.setdefault(current.speaker.object_id, current.speaker.label)
    questions = question_context(current.question_snapshot, labels)
    core, supporting = [], []
    for group, items in groups.items():
        summary_lines, other_lines = [], []
        for name, value in items.items():
            lines = summary_lines if name in (SPATIAL_SCOPE, SUMMARY_SCOPE) else other_lines
            lines.append(f'{name}：{value}')
        if summary_lines:
            core.append(group + '\n' + '\n'.join(summary_lines))
        if other_lines:
            supporting.append(group + '\n' + '\n'.join(other_lines))
    sections = core + supporting
    text = []
    if questions:
        if core:
            text.append('【当前环境场】\n' + '\n'.join(core))
        text.append('【我想弄清的事】\n' + json.dumps(questions, ensure_ascii=False, separators=(',', ':')))
        if supporting:
            text.append('【相关现场线索】\n' + '\n'.join(supporting))
    elif sections:
        text.append('【当前环境场】\n' + '\n'.join(sections))
    if snap and snap.get('review_context'):
        text.append('【可复核的认识】\n' + json.dumps(snap['review_context'], ensure_ascii=False, separators=(',', ':')))
    if text and snap and snap.get('view_limit'):
        text.insert(0, f"环境场可读预算 {snap['view_limit']} 字符")
    if snap and snap.get('view_limit'):
        from jshi.situation.field import sections as field_sections
        selected = {**snap, 'context': groups}
        observations = {}
        if native:
            anchor = snap.get('visual_anchor') or (current.visual_snapshot or {}).get('frame', '')
            selected['field_state'], observations = field_for_question(snap['field_state'], visual_scope, anchor)
        view = field_sections(selected,questions,limit=snap['view_limit'])
        text = ['【当前环境场】\n'+json.dumps(view,ensure_ascii=False,separators=(',',':'))]
        if native:
            from jshi.situation.field_journal import uncovered
            state = selected['field_state']
            for label, rows in observations.items():
                text.append(f'【{label}】' + json.dumps(rows,ensure_ascii=False,separators=(',',':')))
            pending = uncovered(state, ((current.visual_snapshot or {}).get('frame'),))
            text.append('【已收到的待整理证据】'+json.dumps(pending,ensure_ascii=False))
            if visual_scope and state.get('pending_refs') and 'field_feedback_version' in snap:
                # The response schema must not accept a D code for a hidden observation.
                shown = {row.get('引用') for row in pending}
                snap['field_state'] = {**snap['field_state'], 'pending_refs': {
                    key: value for key, value in state['pending_refs'].items() if key in shown}}
            if state.get('period', {}).get('变化'):
                text.append('【近半小时变化】'+json.dumps(state['period'],ensure_ascii=False,separators=(',',':')))
            if state.get('experience'):
                text.append('【人物与地点历史经验】'+json.dumps(state['experience'],ensure_ascii=False))
        if 'field_feedback_version' in snap:
            from jshi.situation.field import visible_facts
            snap['environment_fact_refs'] = visible_facts(view)
            text.append('环境场版本 ' + str(snap['field_feedback_version']))
            # Some personas render the conversational turn themselves. Bind the displayed
            # source order even when the generic numbered-input template isn't used.
            binding = [f'{code}＝本轮第{i}条' for i,(code,item) in enumerate(numbered_inputs(current),1)
                       if item.get('input_id')]
            if binding:
                text.append('原话引用 ' + '、'.join(binding))
    people, place = current_anchors(current)
    # A legacy place_id cannot establish that its reflection still refers to
    # the current field profile after a correction, split or withdrawal.
    keys = [('place', place)] if place and not native else []
    keys.extend(('person', p) for p in people)
    if (visual_scope not in ('current', 'recent') and snap and snap.get('process_id')
            and any(row['session_id'] == snap['session_id'] for row in snap['fields'].values())):
        keys.append(('journey', snap['process_id']))
    labels = {'person': '与这位说话者相处', 'place': '在这个地点', 'journey': '此前的这段过程'}
    visual = current.visual_snapshot or {}
    candidate = visual.get('previous_place_candidate') or (
        visual.get('place_scope_id') if (visual.get('environment_experience') or {}).get('status')=='candidate' else '')
    if not native and candidate and candidate != place:
        keys.append(('candidate',candidate))
    labels['candidate'] = '画面相似的旧地点，供核对'
    from jshi.longtermexperience.view import experience_text
    from jshi.reflection.experience_intake import for_turn
    grade = {2:'L1', 3:'L2'}.get(getattr(current, 'prompt_level', 1), 'L0')
    groups, witnessed = [], []
    self_group = ['我自己的判断与行动：' + f.content for f in current.fragments
                  if f.source == 'personal' and f.variant == 'personal_experience' and f.content]
    if self_group:
        groups.append(self_group)
    delivered = '\n'.join((*sections, *text))
    supplied_text = {f.content for f in current.fragments if f.source == 'person_experience'}
    for scope, key in keys:
        checking = scope == 'candidate'
        allowed_places = (key,) if checking else tuple(filter(None, (place,)))
        items = process.reflection_memory.situation_experiences(current.subject_state.subject_id,
            'place' if checking else scope, key, people=() if checking else people,
            places=allowed_places, limit=12)
        group = []
        matched_items = for_turn(items, current.input_text)
        used_view = False
        if (scope in ('place', 'person') and matched_items
                and hasattr(process.reflection_memory, 'object_experience_view')):
            from jshi.longtermexperience.view import object_view_level, select_object_view
            view = process.reflection_memory.object_experience_view(
                current.subject_state.subject_id, scope, key, active_rows=items
            )
            if view:
                cap = 279 - len(labels[scope])
                value, _ = select_object_view(view, object_view_level(cap), cap)
                dup_person = scope == 'person' and any(
                    view.get(k) in supplied_text for k in ('l0', 'l1', 'l2', 'l3', 'l4') if view.get(k)
                )
                dup_place = scope == 'place' and any(
                    view.get(k) and view[k] in delivered for k in ('l0', 'l1', 'l2', 'l3', 'l4')
                )
                if value and not dup_person and not dup_place:
                    group.append(f'{labels[scope]}：{value}')
                    used_view = True
                    if hasattr(process.reflection_memory, 'touch_experience_view'):
                        process.reflection_memory.touch_experience_view(
                            current.subject_state.subject_id, scope, key
                        )
        for item in ([] if used_view else matched_items[:3]):
            content = item['content'].strip()
            if scope == 'person' and any(item.get(k) in supplied_text for k in ('content','brief','essence')):
                continue
            if scope == 'place' and any(item.get(k) and item[k] in delivered
                                        for k in ('content','brief','essence')):
                continue
            if content and item.get('kind') in ('observation', 'historical_presence'):
                details = []
                for feature in re.split(r'[。；]', content):
                    if feature and len('；'.join((*details, feature))) <= 180:
                        details.append(feature)
                if details:
                    witnessed.append(f'{labels[scope]}：' + '；'.join(details))
            elif content:
                value = experience_text(item, grade, 279 - len(labels[scope]))
                if value:
                    group.append(f'{labels[scope]}：{value}')
        if group:
            groups.append(group)
    # Give each grounded scope a first chance, then use the rest for other complete accounts.
    from itertools import zip_longest
    lines = []
    budget = 280
    share = budget // max(1, len(groups))
    first = [next((line for line in group if len(line) <= share), None) for group in groups]
    for candidates in [first, *zip_longest(*groups)]:
        for line in candidates:
            if line and line not in lines and len(line) + bool(lines) <= budget:
                lines.append(line)
                budget -= len(line) + (len(lines) > 1)
    if visual.get('frame') and visual.get('reason') not in ('recall_image', 'observation_result', 'main_image'):
        from time import time
        from jshi.vision.evidence import visible_people
        from jshi.vision.store import image_current
        from jshi.longtermexperience.port import stored_person_brief
        if image_current(visual, time()):
            supplied = {f.object_id for f in current.fragments if f.source == 'person_experience' and f.content}
            observed = []
            for owner in visible_people(visual, direct_only=True):
                profile = process.profiles.get(owner)
                if owner in supplied or not profile or profile.status == 'rejected':
                    continue
                if brief := stored_person_brief(process, current.subject_state.subject_id, owner, query=current.input_text):
                    observed.append(profile.label + '：' + brief)
                    if len(observed) == 2:
                        break
            if observed:
                text.append('【与本帧已认出的人以往的相处经验】\n' + '\n'.join(observed))
    if witnessed:
        text.append('【有观察依据的地点经验】\n' + '\n'.join(witnessed))
    if lines:
        text.append('【此前反思的经验，可修订】\n' + '\n'.join(lines))
    return '\n\n'.join(text)


def cited_memories(request, current, updates):
    """Only link memory codes actually visible as a memory in this request."""
    cited = {code for row in updates for code in (*row.get('evidence_refs', ()),
             *re.findall(r'(?<![A-Za-z0-9])M[1-9]\d*(?![A-Za-z0-9])', row['basis']))}
    cited = {code for code in cited if code.startswith('M')}
    if not cited:
        return {}
    from jshi.models.prompt import build_user
    visible = set(re.findall(r'(?m)^\[?(M\d+)(?:\]|[（:\[：])', build_user(request)))
    rows = [f for f in current.fragments if f.source == 'memory' and f.content.strip()]
    return {f'M{i}': f.id.removeprefix('memory:') for i, f in enumerate(rows, 1) if f'M{i}' in cited & visible}


def numbered_inputs(current):
    """Bind this request's visible input numbers, including a subset with nonconsecutive numbers."""
    return [('N' + str(item.get('number') or i).removeprefix('N'), item)
            for i,item in enumerate(current.input_items,1)]


def enduring_text(text, turn):
    """Expand only references actually allocated in this turn; keep the original model output in its trace."""
    snap = turn.current.situation_snapshot or {}
    question = turn.current.question_snapshot or {}
    labels = {key: '“' + name + '”' for key,name in snap.get('scope_refs', {}).items()}
    labels.update({key:'关于“' + ref['field'] + '”的异议' for key,ref in snap.get('review_refs', {}).items()})
    labels.update({key:'当时的疑问“' + row['疑问'] + '”' for key,row in question.get('context',{}).items()})
    labels.update({code:f'当时第{code[1:]}条输入' for code,_ in numbered_inputs(turn.current)})
    if turn.current.visual_snapshot:
        labels['V1'] = '当时的同期观察'
    labels.update({key:'当时调取的回忆' for key in (turn.response.metadata or {}).get('situation_cited_memories', {})})
    text = turn.code_restore(text) if turn.code_restore else text
    return re.sub(r'(?<![A-Za-z0-9_])(?:知|核|[QNMV])[1-9]\d*(?![A-Za-z0-9_])',
                  lambda match:labels.get(match[0],match[0]),text)


def apply_main_updates(process, turn):
    from jshi.situation.environment import field_port
    snap = getattr(turn.current, 'situation_snapshot', None)
    organizer = field_port(process, snap) if snap else None
    if organizer and snap and snap.get('session_id'):
        actions = turn.response.watch_updates or ()
        envelope = getattr(turn, 'envelope', None)
        if (getattr(turn.current, 'audio_delivery', False)
                or getattr(envelope, 'session_id', '') in {'web-text', 'web-initiative'}):
            # Keep edits immediate. Spoken commitments require an actual player/page receipt.
            from jshi.situation.field_watches import speech_actions
            actions, _ = speech_actions(actions, snap)
        if actions:
            organizer.apply_watches(
                turn.subject_id,
                snap['session_id'],
                actions,
                origin='主认知',
            )
    if turn.response.field_feedback:
        from jshi.situation.field import register
        snap = turn.current.situation_snapshot
        organizer = organizer or field_port(process,snap)
        if organizer and 'field_feedback_version' in snap:
            from jshi.voice.situation import Evidence
            clocks = {u.input_id:(u.recorded_end_at_ms or u.recorded_start_at_ms or u.received_at_ms or 0)/1000
                      for u in turn.envelope.current_utterances} if turn.envelope else {}
            if turn.envelope and turn.envelope.entry_timing.get('received_at_ms'):
                clocks.setdefault(turn.envelope.input_id,turn.envelope.entry_timing['received_at_ms']/1000)
            from jshi.voice.situation import utterance_refs
            quotes={r.material_id:r for r in utterance_refs(turn.envelope.current_utterances).values()} if turn.envelope else {}
            refs = {code:quotes.get(item['input_id']) or Evidence(item['input_id'],clocks[item['input_id']],text=item.get('text','')) for code,item in numbered_inputs(turn.current)
                    if item.get('input_id') in clocks and clocks[item['input_id']] > 0}
            visual = turn.current.visual_snapshot or {}
            if visual.get('id') and visual.get('captured') and visual.get('frame'):
                refs['V1'] = Evidence(visual['id'],visual['captured'],related=(visual['frame'],),visual=True,text=visual.get('description',''))
            from jshi.situation.field_journal import pending_evidence
            refs.update(pending_evidence(snap.get('field_state', {})))
            organizer.feedback(turn.subject_id,snap['session_id'],'慢思考',turn.activity.id,snap,
                               turn.current.question_snapshot,refs,turn.response.field_feedback)
        else:
            register(process.situation,process.situation_questions,turn.subject_id,snap,turn.current.question_snapshot,
                     turn.response.field_feedback,source='慢思考',event=turn.activity.id,at=turn.clock.started_at.timestamp(),
                     evidence=[u.input_id for u in turn.envelope.current_utterances] if turn.envelope else ())
    updates = turn.response.scene_updates
    if not updates:
        return
    snap = turn.current.situation_snapshot
    source = turn.envelope
    input_ids = tuple(u.input_id for u in source.current_utterances if u.input_id) if source else ()
    evidence = [*input_ids] or [source.input_id if source else turn.fact.id]
    observation = turn.current.visual_snapshot or snap.get('reviewed_sample') or {}
    if observation.get('id'):
        evidence.append(observation['id'])
    meta = turn.response.metadata or {}
    evidence.extend(meta.get('situation_cited_memories', {}).values())
    if meta.get('presented_current_frame'):
        evidence.append(meta['presented_current_frame'])
    evidence.extend(meta.get('presented_prior_frames', {}).values())
    timestamps = [u.recorded_end_at_ms or u.recorded_start_at_ms or u.received_at_ms
                  for u in source.current_utterances] if source else []
    observed_at = max((n for n in timestamps if n and n > 0), default=0) / 1000
    if not observed_at and source and source.source == 'initiative' and observation.get('captured'):
        observed_at = observation['captured']
    times_by_id = {u.input_id: (at or 0)/1000 for u,at in zip(source.current_utterances,timestamps)} if source else {}
    refs = {code: (item['input_id'],times_by_id.get(item['input_id'],0)) for code,item in numbered_inputs(turn.current)
            if item.get('input_id')}
    if observation.get('id'):
        refs['V1'] = (observation['id'], observation.get('captured') or 0)
    people, place = current_anchors(turn.current)
    people_for = {item['input_id']: (item['actor_id'],) for item in turn.current.input_items
                  if item.get('identity_level') == '确定' and item.get('actor_id')
                  and item.get('source') in ('audio','text')}
    known_utterances = {(u.input_id,u.speaker.object_id) for u in (source.current_utterances if source else ())
                        if not u.overlap and u.speaker.status in ('recognized','confirmed')
                        and u.speaker.method not in ('context_attribution','self_report','voice_continuity')}
    people_for = {iid:oids for iid,oids in people_for.items() if (iid,oids[0]) in known_utterances or
                  (not source or not source.current_utterances) and oids == people}
    for f in turn.current.fragments:
        if f.source == 'memory' and f.interlocutor_object_ids:
            people_for[f.id.removeprefix('memory:')] = f.interlocutor_object_ids
    for code, memory_id in meta.get('situation_cited_memories', {}).items():
        refs[code] = (memory_id, 0)
    changes, rows, field_sources, live_fields = {}, {}, {}, []
    for row in updates:
        scope, understanding, basis = (enduring_text(row[k],turn) for k in ('scope', 'understanding', 'basis'))
        if scope in rows:
            continue
        picks = row.get('evidence_refs', ())
        if any(code not in refs for code in picks):
            continue
        field = {'reason':basis, 'person_ids':list(people) if not picks and len(input_ids) <= 1 else [],
                 'place_id':place if 'V1' in picks or not picks and not input_ids else ''}
        if 'kind' in row:
            field['kind'] = row['kind']
        if not picks and len(input_ids) > 1:
            field['evidence'] = [turn.activity.id]
        if picks:
            field.update(evidence=[refs[c][0] for c in picks],
                         person_ids=list(dict.fromkeys(p for c in picks for p in people_for.get(refs[c][0], ()))),
                         occurred_at=max((refs[c][1] for c in picks), default=0) or observed_at or turn.clock.started_at.timestamp())
        if 'scope_ref' in row:
            resolved = snap.get('scope_refs', {}).get(row['scope_ref'])
            if not resolved:
                continue
            field['scope_ref'] = resolved
        reviews = snap.get('review_refs', {})
        # Some models also say "accept" when correcting an existing field directly.
        # There is no pending dispute to confuse it with in this one case.
        direct_accept = (not snap.get('has_pending_reviews',bool(reviews)) and row.get('decision') == 'accept'
                         and row.get('supersedes') and picks and field.get('scope_ref'))
        if ('recheck_ref' in row or 'decision' in row) and not direct_accept:
            token = reviews.get(row.get('recheck_ref'))
            if not token or not row.get('decision'):
                continue
            field.update(recheck=token, decision=row['decision'])
        if row.get('supersedes'):
            if not picks or not field.get('scope_ref'):
                continue
            field['supersedes'] = True
        field_sources[scope] = field
        changes[scope] = None if row.get('operation') == 'clear' else understanding + '（依据：' + basis + '）'
        rows[scope] = dict(scope=scope, understanding=understanding, basis=basis)
        if not row.get('ongoing'):
            live_fields.append(scope)
    transitions = {row['operation'] for row in updates if row.get('operation') in ('start', 'end')
                   and enduring_text(row['scope'],turn) in rows}
    if len(transitions) > 1:
        return  # Mutually inconsistent boundaries do not replace the current process.
    if not changes:
        return
    material_time = max([observed_at or turn.clock.started_at.timestamp(),
                         *(s['occurred_at'] for s in field_sources.values() if 'occurred_at' in s)])
    proposal = process.situation.propose(turn.subject_id, session_id=snap['session_id'],
        source='main_cognition', source_id=turn.activity.id, occurred_at=material_time,
        changes=changes, process_id=snap['process_id'], base_revision=snap['revision'],
        person_ids=people, place_id=place, evidence=tuple(dict.fromkeys(evidence)),
        live_fields=live_fields, start_new='start' in transitions, end='end' in transitions, field_sources=field_sources)
    receipt = process.situation.apply(proposal)
    if receipt.get('duplicate'):
        return receipt
    accepted = []
    for name in receipt['applied_fields']:
        row = rows[name]
        final = receipt.get('field_results', {}).get(name, {})
        if final.get('decision') in ('accept','keep','unknown'):
            conclusion = (final.get('value') or '此前的确定判断已撤回，目前待核。').split('（依据：',1)[0]
            row = {**row, 'understanding': conclusion if len(conclusion) <= 180 else '已按所引依据完成复核，详见当前环境场。'}
        accepted.append({**row, 'scope': final.get('field') or name})
    process.pending_scene.append_updates(turn.subject_id, turn.activity.id, accepted,
        input_ids=input_ids or (turn.fact.id,), session_id=turn.current.source_session_id,
        situation_revision=receipt['revision'])
    return receipt


def apply_question(process, turn, receipt, *, spelling=(), recipient=''):
    update = turn.response.question_update
    if not update and not spelling:
        return
    snap, frozen = turn.current.situation_snapshot, turn.current.question_snapshot
    from jshi.situation.questions import question_items, repeated_ask, without_repeated_question
    for index, additional in enumerate(list(question_items(update))[1:], 1):
        _record_question(process, turn, receipt, additional, event_id=f'{turn.activity.id}:question:{index}')
    update = next(question_items(update), None)
    if repeated_ask(frozen, update):
        plan = turn.response.response_plan
        items = []
        verbal_count = sum(item.channel == 'verbal' for item in plan.items)
        wording = update.get('wording') or update.get('question') or ''
        for item in plan.items:
            if (item.channel != 'verbal' or verbal_count > 1 and not
                    (wording and wording in item.text or '?' in item.text or '？' in item.text)):
                items.append(item)
                continue
            retained = without_repeated_question(item.text, update)
            if retained:
                items.append(replace(item,text=retained))
        mode = plan.mode if any(i.channel == 'verbal' for i in items) else 'wait'
        turn.response = replace(turn.response, response_plan=replace(plan,mode=mode,items=tuple(items)),
                                question_update=None)
        return
    if spelling:
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.voice.name_spelling import finish_spelling_question
        spelling = acquaintance_store(process).spelling_options(turn.subject_id, recipient)
        plan = turn.response.response_plan
        target = {recipient, (turn.object_codes or {}).get(recipient), turn.envelope.speaker.label}
        spoken_items = [i for i,item in enumerate(plan.items) if item.channel == 'verbal' and
                        (not item.target_ids or set(item.target_ids) <= target)]
        parts = [plan.items[i].text for i in spoken_items]
        finished = finish_spelling_question(parts, spelling)
        if finished != parts:
            replacements = dict(zip(spoken_items, finished))
            items = tuple(replace(item, text=replacements[i]) if i in replacements else item
                          for i,item in enumerate(plan.items) if i not in replacements or replacements[i].strip())
            turn.response = replace(turn.response, response_plan=replace(plan, items=items))
    if not update:
        return
    _record_question(process, turn, receipt, update, event_id=turn.activity.id, primary=True)


def _record_question(process, turn, receipt, update, *, event_id, primary=False):
    snap, frozen = turn.current.situation_snapshot, turn.current.question_snapshot
    people, place = current_anchors(turn.current)
    at = turn.clock.started_at.timestamp()
    if update.get('action') == 'answered' and turn.envelope:
        times = [u.recorded_start_at_ms or u.received_at_ms for u in turn.envelope.current_utterances]
        at = max((stamp/1000 for stamp in times if stamp and stamp > 0), default=at)
    visual = turn.current.visual_snapshot or snap.get('reviewed_sample') or {}
    if update.get('action') == 'observed':
        at = visual.get('captured') or at
    if receipt and receipt['status'] == 'ended':
        return
    recheck_process = bool(receipt and receipt['status'] == 'stale')
    if recheck_process and any(r.get('operation') in ('start','end') for r in turn.response.scene_updates):
        return
    pid = receipt['process_id'] if receipt else snap['process_id']
    # Validate the frozen process separately if the overview lost a concurrent write.
    # Only a new question can be recorded here. An old conclusion stays rejected.
    if not pid or recheck_process:
        if update.get('ref') != 'new' or update.get('action') not in ('retain','ask','defer','leave'):
            return
        from jshi.models.schema_check import validate
        from jshi.situation.questions import question_schema
        try:
            validate(update, question_schema(frozen['refs']))
        except (TypeError,ValueError):
            return
        opened = process.situation.ensure_process(turn.subject_id, session_id=snap['session_id'], source='main_question',
            source_id=event_id, occurred_at=at, process_id=snap['process_id'], base_revision=snap['revision'],
            evidence=(turn.fact.id,), person_ids=people,place_id=place)
        if opened['status'] == 'stale':
            return
        pid = opened['process_id']
    if frozen['process_id'] and frozen['process_id'] != pid and update.get('ref') == 'new':
        frozen = {**frozen,'process_id':pid,'refs':{},'versions':{}}
    spoken = turn.response.response_plan.verbal_text() if not turn.silent_operation and update.get('action') == 'ask' else ''
    update = {**update, **{k:enduring_text(update[k],turn) for k in ('question','basis') if isinstance(update.get(k),str)}}
    evidence = [turn.fact.id, *(i['input_id'] for i in turn.current.input_items if i.get('input_id'))]
    visual_id = visual.get('id')
    if visual_id:
        evidence.append(visual_id)
    key = process.situation_questions.accept(turn.subject_id, pid, frozen, update, evidence_id=event_id,
        occurred_at=at,target_ids=frozen['targets'],session_id=snap['session_id'],spoken=spoken,evidence_refs=evidence)
    if key and primary:
        turn.response = replace(turn.response, metadata={**(turn.response.metadata or {}),
            'situation_question_id':key, 'situation_question_ask':bool(spoken)})
