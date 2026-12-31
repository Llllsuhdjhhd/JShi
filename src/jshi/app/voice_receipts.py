"""Match model-declared actions to actual voice segments or a displayed text block."""
from __future__ import annotations

import re
from dataclasses import dataclass

from jshi.core.tool_handling import parse_tool_handling
from jshi.sayhello import PrivacyLevel, SayHelloCoordinator
from jshi.sayhello.delivery import ITEM_CONFIRMED, ITEM_PROMPTED
from jshi.sayhello.newcomer import greeting_segment, newcomer_greeting
from jshi.situation.field_watches import parse_watch_id, speech_actions


class WatchRefs(dict):
    """A wake-up alone is not a claim that the model fulfilled a commitment."""

    def __init__(self, versions, actions=(), *, late=False, port=None, expected='', conversational=False):
        super().__init__((wid, version) for wid, version in versions.items() if wid and version)
        self.port = port
        self.expected = expected
        self.late = late
        self.conversational = conversational
        self.arrival_at = None
        self.explicit = {parse_watch_id(a.get('编号')) for a in actions or ()
                         if isinstance(a, dict) and str(a.get('操作') or '').strip() == '兑现'}

    @classmethod
    def from_main(cls, process, result, response, envelope, *, original=None, late=False):
        from jshi.situation.environment import field_port
        from jshi.voice.delivery import sentences
        snap = result.current_state.situation_snapshot
        actions = getattr(response, 'watch_updates', ())
        _, refs = speech_actions(actions, snap, envelope.wake_context)
        refs.update(original or {})
        if not refs:
            return cls({})
        words = ''.join(sentences(result.response_plan.verbal_text()))
        return cls(refs, actions, late=late, port=field_port(process, snap), expected=words,
                   conversational=envelope.source in {'microphone', 'voice', 'text', 'web_text'})


def watch_versions(batch):
    """Merged cues do not repeat version metadata in the model's text."""
    return {parse_watch_id(opp.source_ref): opp.source_version
            for signal in batch for opp in signal.opportunities if opp.source_kind == 'watch'}


def visual_recipient_ids(sample, material):
    """Only expose face refs that the model could select and this very frame confirmed."""
    from jshi.vision.evidence import confirmed_object_ids, frame_faces
    args = sample.get('analysis') or (), sample.get('frame'), sample.get('captured')
    confirmed = set(confirmed_object_ids(*args))
    offered = material.get('受话对象依据') or {}
    return {face['face']: face['object_id'] for face in frame_faces(*args)
            if face.get('face') in offered and face.get('object_id') in confirmed}


def return_greeting(text):
    return bool(re.search(r'回来[啦了喽啊哟]|欢迎回来|又见面|嗨[，！!。]|你好[，！!。]', text)
                and not re.search(r'等你|等他|下次|等会|到时|回来再', text))


def lone_greeting_recipient(sample, offered):
    from jshi.vision.evidence import frame_faces
    analysis = sample.get('analysis') or ()
    faces = list(frame_faces(analysis, sample.get('frame'), sample.get('captured')))
    if len(faces) != 1 or len(offered) != 1:
        return None
    for row in analysis:
        if (row.get('module') == 'local_detection' and row.get('status') == 'completed'
                and row.get('frame') == sample.get('frame') and row.get('observed_at') == sample.get('captured')):
            body = row.get('result') or {}
            people = [d for d in body.get('detections', ()) if d.get('class') == 'person']
            if len(people) == 1 and body.get('raw_person_count', 1) == 1:
                return offered.get(faces[0]['face'])
    return None


def _covering_indices(texts, evidence):
    """Require one unambiguous, verbatim span and include EVERY segment it crosses."""
    if not evidence or not evidence.strip():
        return ()
    words = ''.join(texts)
    start = words.find(evidence)
    if start < 0 or start != words.rfind(evidence):
        return ()
    end = start + len(evidence)
    indices = []
    offset = 0
    for i, text in enumerate(texts):
        if offset < end and offset + len(text) > start:
            indices.append(i)
        offset += len(text)
    return tuple(indices)


def _targets(snapshot):
    default = (snapshot['object_id'],) if snapshot.get('object_id') else ()
    return [tuple(ids or default) for ids in snapshot.get('targets') or
            [default] * len(snapshot['segment_texts'])]


def _bind_and_settle(coordinator, subject, snapshot, tags, *, watch_refs=None, tool_refs=None):
    """Do both operations on the same worker, after streaming has frozen segment boundaries."""
    rid = snapshot['reply_id']
    if coordinator is None or not any(tags):
        return ()
    bound = coordinator.bind_turn_delivery(subject, rid, (), watch_refs=watch_refs,
                                           tool_refs=tool_refs, segment_matters=tags)
    if not bound:
        return ()
    targets = _targets(snapshot)
    actual = () if snapshot.get('recipient_pending') else tuple({t for row in targets for t in row})
    receipt = dict(snapshot, targets=targets, segment_matters=tags)
    return coordinator.settle_delivery(rid, receipt, actual_target_ids=actual).items


def settle_speech(process, coordinator, subject, session, snapshot, refs, *, web=False):
    """Do not use a whole-reply ACK to complete unspoken or unaddressed watches."""
    organizer = getattr(refs, 'port', None) or getattr(getattr(process, 'vision', None), 'field_organizer', None)
    rid = snapshot['reply_id']
    texts = snapshot['segment_texts']
    tags = [list(ids) for ids in snapshot.get('segment_matters') or [()] * len(texts)]
    if not refs or not organizer:
        # A late/repeated segment receipt may still have raw watch tags. It no
        # longer owns a watch revision, so never bind those tags by ID alone.
        return _bind_and_settle(coordinator, subject, snapshot, tags, watch_refs={})
    confirmed, prompted = [], []
    try:
        if (web or getattr(refs, 'late', False)) and not organizer.reserve_watch_speech(subject, session, refs, rid):
            return
        rows = organizer.watch_speech_rows(subject, session, refs, rid)
        targets = _targets(snapshot)
        prompted_opportunities = set()
        validated = {}
        for wid, row in rows.items():
            # Owner can be a stable id or a display name. Require a unique profile
            # for a name and only attach it to its own recipient's segments.
            owner = row['owner']
            anonymous = False
            if owner and process.profiles.get(owner) is None:
                matches = [p for p in process.profiles.find_by_names(owner)
                           if p.status != 'rejected' and p.source != 'voice_scene']
                anonymous = not matches
                if len(matches) == 1:
                    targets = [(*ids, owner) if matches[0].object_id in ids else ids for ids in targets]
            opp = coordinator.sync_watch_row(subject, session, row) if coordinator else None
            if not opp or opp.source_version != refs[wid] or opp.session_id != session:
                continue
            indices = [i for i, ids in enumerate(tags)
                       if opp.opportunity_id in ids or opp.source_ref in ids or str(wid) in ids]
            # The scene has no profile ID for an unnamed newcomer. Authorize
            # this role for one verified greeting segment only. Never map it
            # to the speaker, infer an identity, or widen the actual audience.
            arrival = getattr(refs, 'arrival_at', None)
            if (anonymous and not web and not snapshot.get('recipient_pending')
                    and arrival and row.get('created_at') and arrival > row['created_at']
                    and opp.privacy != PrivacyLevel.SENSITIVE and opp.target_object_id == owner
                    and opp.goal == row['goal']
                    and len(refs) == 1 and wid in refs.explicit and newcomer_greeting(row)):
                greetings = [i for i, text in enumerate(texts) if greeting_segment(text)]
                if (len(greetings) == 1 and (not indices or indices == greetings)
                        and targets[greetings[0]] == ('scene:' + subject,)):
                    indices = greetings
                    targets[indices[0]] = (*targets[indices[0]], owner)
            goal = row['goal'].strip().rstrip('。！？!?')
            is_greeting_watch = bool(re.search(r'招呼|问候|问好$', goal))
            returning = is_greeting_watch and re.search(r'回来|返回|回到|重新出现|复见', row.get('condition', '') + goal)
            if returning and row.get('trigger_kinds') == ['视觉'] and getattr(refs, 'conversational', False):
                # A reply to incoming speech cannot prove that we took the initiative
                # on a visual return. Even explicit matter tags need a real greeting.
                if indices and not any(return_greeting(texts[i]) for i in indices):
                    continue
                prompted_opportunities.add(opp.opportunity_id)
            if not indices:
                # A cue is context, never a fulfillment. Accept a complete quoted
                # goal, or a single explicit model fulfillment covering the reply.
                matches = [i for i, text in enumerate(texts)
                           if goal and text.strip().rstrip('。！？!?') == goal]
                if returning:
                    # Do not let a later "先这样" ACK an earlier, undelivered greeting.
                    greetings = [i for i, text in enumerate(texts) if return_greeting(text)]
                    if len(greetings) == 1 and len(refs) == 1 and wid in getattr(refs, 'explicit', ()):
                        indices = greetings
                elif len(matches) == 1:
                    indices = matches
                elif (len(refs) == 1 and wid in getattr(refs, 'explicit', ())
                      and (web or not refs.expected or refs.expected == ''.join(texts))):
                    # Do not let a pure greeting/welcome-back reply close a
                    # non-greeting watch (e.g. verifying a moved computer).
                    played = ''.join(texts)
                    if not is_greeting_watch and return_greeting(played):
                        goal_terms = {
                            m.group(0)
                            for m in re.finditer(r'[\u4e00-\u9fff]{2,}', goal)
                            if m.group(0) not in ('核对', '确认', '看看', '回复', '回答', '提醒', '告知', '说明', '继续', '回来')
                        }
                        if goal_terms and not any(
                            term[i:i+2] in played
                            for term in goal_terms
                            for i in range(max(1, len(term) - 1))
                        ):
                            continue
                    indices = range(len(texts))
            if indices:
                validated[wid] = refs[wid]
            for i in indices:
                tags[i].append(opp.opportunity_id)
        receipt = dict(snapshot, targets=targets, prompted_opportunities=tuple(prompted_opportunities))
        outcomes = _bind_and_settle(coordinator, subject, receipt, tags, watch_refs=validated)
        for item in outcomes:
            if item.source_kind == 'watch' and item.status in (ITEM_CONFIRMED, ITEM_PROMPTED):
                ids = prompted if item.status == ITEM_PROMPTED else confirmed
                ids.append(parse_watch_id(item.source_ref))
    finally:
        extra = {'prompted_ids': prompted} if prompted else {}
        organizer.settle_watch_speech(subject, session, rid, confirmed, snapshot['played_text'][:80], **extra)


@dataclass(frozen=True)
class ToolDelivery:
    owner: str
    handling: tuple
    selected: tuple
    need: str
    versions: dict

    @classmethod
    def for_response(cls, owner, response, result):
        selected = result.selected_tool_ids
        versions = dict(result.current_state.tool_versions)
        handling = parse_tool_handling(response.tool_handling)
        if not handling and response.tool_consumed and not response.response_plan.unsaid_text():
            handling = tuple({'task_id': tid, 'disposition': 'answered',
                              'evidence': response.response_plan.verbal_text(), 'work_complete': True}
                             for tid in response.tool_consumed)
        answers = tuple(h for h in handling if h['task_id'] in selected and h['disposition'] == 'answered')
        return cls(owner, answers, tuple(selected), response.tool_intent.need if response.tool_intent else '', versions)

    def settle(self, service, coordinator, subject, snapshot):
        if snapshot.get('recipient_pending'):
            return
        texts = snapshot['segment_texts']
        targets = _targets(snapshot)
        tags = [[] for _ in texts]
        complete = []
        for item in self.handling:
            task = item['task_id']
            record = service.hang_store.get(task) or service.intake_store.get(task)
            if (not record or record.subject_id != subject or record.object_id != self.owner
                    or SayHelloCoordinator.tool_result_version(record) != self.versions.get(task)
                    or not service.notice_available(task) or record.status in {'open', 'received'}):
                continue
            indices = _covering_indices(texts, item['evidence'])
            if not indices or any(self.owner not in targets[i] for i in indices):
                continue
            if coordinator:
                opp = coordinator.registry.get(f'tool:{subject}:{task}')
                if not opp:
                    opp = coordinator.register_tool_opportunity(subject, task_id=task, version=self.versions[task],
                        goal=record.need or item['evidence'], target_object_id=self.owner)
                if opp.source_version != self.versions[task] or opp.target_object_id != self.owner:
                    continue
                for i in indices:
                    tags[i].append(opp.opportunity_id)
            if all(i in snapshot['completed'] for i in indices):
                complete.append(item)
        if coordinator:
            outcomes = _bind_and_settle(coordinator, subject, snapshot, tags, tool_refs=self.versions)
            confirmed = {item.source_ref for item in outcomes
                         if item.source_kind == 'tool' and item.status == 'confirmed'}
            complete = [item for item in complete if item['task_id'] in confirmed]
        if complete:
            accepted = service.handle_results(subject, self.owner, complete, selected_ids=self.selected,
                reply=snapshot['played_text'], unsaid=snapshot['pending_text'], new_need=self.need)
            service.work_index.acknowledge_notices(accepted)


@dataclass(frozen=True)
class PageDelivery:
    """Only a matching page callback can turn an offered response into a receipt."""
    owner: str
    words: str
    refs: WatchRefs
    session: str
    matters: tuple
    tools: ToolDelivery | None

    @classmethod
    def prepare(cls, process, result, envelope, owner, words):
        refs = getattr(result, 'watch_refs', None)
        if refs is None and getattr(result, 'current_state', None) is not None:
            refs = WatchRefs.from_main(process, result, process.last_model_response, envelope)
        selected = getattr(result, 'selected_tool_ids', ())
        items = [i for i in result.response_plan.items if i.channel == 'verbal' and i.text.strip()]
        if any(i.target_ids and owner not in i.target_ids for i in items):
            refs, selected, items = {}, (), []
        matters = tuple(token for item in items for token in item.matter_ids)
        tools = ToolDelivery.for_response(owner, process.last_model_response, result) if selected else None
        return cls(owner, words, refs or WatchRefs({}), envelope.session_id, matters, tools)

    def confirm(self, process, subject, activity):
        coordinator = getattr(process, 'sayhello', None)
        snapshot = dict(reply_id=activity, state='completed', played_text=self.words,
                        pending_text='', partial_text='', object_id=self.owner, completed=[0],
                        targets=[(self.owner,)], segment_texts=(self.words,), segment_matters=(self.matters,))
        if self.tools:
            self.tools.settle(process.tool_service, coordinator, subject, snapshot)
        if self.refs or self.matters:
            settle_speech(process, coordinator, subject, self.session, snapshot, self.refs, web=True)
