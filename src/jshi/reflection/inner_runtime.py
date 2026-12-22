"""Discovery and six-question handoff inside the existing reflection executor."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from time import perf_counter

from jshi.core.evidence import origin
from jshi.core.scene_text import BEIJING, observation_text
from jshi.core.params import introspection_enabled
from jshi.experienceledger.port import (
    DELIVERY_PLANNED_AUDIO, ActorKind, OutputKind, SegmentStatus, segment_delivery, segment_view_text,
)
from .discovery import (
    RuleDiscoveryAssistant, read_discovery_context, requests_for_tool_record, signal_context,
)
from .sources.epistemic import EpistemicRevisedSource
from .port import (
    IntrospectionLevel, IntrospectionRequest, IntrospectionTrigger, IntrospectionUrgency,
    MOMENT_AFTER_ACTIVITY, new_id, utc_now,
)


class InnerActivityRuntime:
    def __init__(self, process, reflection, store, assistant=None):
        self.process = process
        self.reflection = reflection
        self.store = store
        self.questions = store.questions
        self.assistant = RuleDiscoveryAssistant() if assistant is None else assistant
        self.supported = all(callable(getattr(reflection, name, None)) for name in
                             ('collect_question', 'prepare_question', 'publish_question', 'detect'))
        self.store.discovery_supported = self.supported

    def mode(self):
        if not self.enabled:
            return 0
        return self.store.discovery_mode()

    @property
    def enabled(self):
        return self.supported and getattr(self.reflection, 'enabled', True) and introspection_enabled()

    def _adopt_legacy(self, subject):
        self.questions.import_legacy(subject, self.process.repository)
        queue = getattr(self.reflection, 'queue', None)
        if queue is not None:
            for request in queue.pending():
                if request.subject_id == subject:
                    self.questions.enqueue_legacy(request, queue, already_queued=True)

    def note_activity(self, subject, activity, plan, action_id, speaker, *, shadow):
        # The foreground records references only. An injected assistant may be expensive.
        requests = self.reflection.detect(
            MOMENT_AFTER_ACTIVITY, subject, activity=activity, plan=plan, action_id=action_id,
            object_id=speaker.object_id if speaker is not None else None)
        if requests:
            self.questions.put_signals(subject, requests, shadow=shadow)

    def note_tool_result(self, record, items):
        mode = self.mode()
        if mode:
            requests = requests_for_tool_record(record.subject_id, record, items)
            if requests:
                self.questions.put_signals(record.subject_id, requests, shadow=mode == 1)

    def note_revision(self, record, cognition):
        if record.content['to'] in EpistemicRevisedSource.target_states:
            mode = self.mode()
            if mode:
                request = EpistemicRevisedSource.from_record(record, cognition)
                self.questions.put_signals(record.subject_id, (request,), shadow=mode == 1)
            # 人工修订有确定的原活动，回忆调查不依赖发现助手是否开启。
            self.store.link_cognition_revision(record, cognition)

    def _original_segment(self, subject, segment_id):
        reader = getattr(self.process.activity_ledger, 'experiences_by_ids', None)
        rows = reader(subject, (segment_id,)) if callable(reader) else ()
        if (not rows or len(rows) != 1 or rows[0].segment_id != segment_id or rows[0].subject_id != subject
                or rows[0].status not in (SegmentStatus.ACCEPTED, SegmentStatus.CONSUMED)):
            raise ValueError("当前主体没有这段可用经历")
        segment = rows[0]
        if (segment.output_kind not in (OutputKind.EXTERNAL_INPUT, OutputKind.SUBJECT_REPLY)
                or not (segment.text_raw or '').strip()):
            raise ValueError("请指定有原文的交谈或实际回应")
        if segment_delivery(segment) == DELIVERY_PLANNED_AUDIO:
            raise ValueError("这段语音还没有实际播出的记录")
        if ((segment.state_delta or {}).get('withdrawn')
                or self.store.withdrawal_policy.intersects(subject, (segment_id, segment.source_ids))):
            raise ValueError("这段经历已撤回")
        return segment

    def _check_knowledge_scope(self, question, segment):
        scope = origin(self.store.path)
        for source in (question.evidence.get('knowledge_origin', {}), segment.provenance):
            if any(source.get(field) != scope.get(field) for field in ('space_id', 'run_purpose')):
                raise ValueError("原题或原段不属于当前数据空间")

    def _confirmation_basis(self, question, segment, cognition_id):
        if (segment.actor_kind != ActorKind.EXTERNAL or segment.output_kind != OutputKind.EXTERNAL_INPUT
                or not (segment.actor_object_id or '').strip()):
            raise ValueError("确认缺口需要可核对发言人的外部原话")
        if question.object_id and question.object_id != segment.actor_object_id:
            raise ValueError("这段发言的对象与原题不一致")
        self._check_knowledge_scope(question, segment)
        try:
            cognition = self.process.repository.get_cognitive_content(cognition_id)
        except KeyError as exc:
            raise ValueError("找不到原题的认知记录") from exc
        if (cognition.subject_id != question.subject_id or self.store.withdrawal_policy.intersects(
                question.subject_id, (question.entry_ref, cognition.id, cognition.activity_id, cognition.source_ids))):
            raise ValueError("原题记录不可用或已撤回")
        if (segment.occurred_at.utcoffset() is None or cognition.created_at.utcoffset() is None
                or not cognition.created_at < segment.occurred_at <= utc_now()
                or segment.segment_id in cognition.source_ids):
            raise ValueError("确认缺口需要本版认知形成以后的新原段")
        return dict(cognition_id=cognition_id, segment_id=segment.segment_id,
                    actor_object_id=segment.actor_object_id, occurred_at=segment.occurred_at.isoformat(),
                    source_ids=list(segment.source_ids), text_digest=sha256(segment.text_raw.encode()).hexdigest())

    def revisit(self, subject, request_id, segment_id, *, stage='evidence', suggestion=None,
                resolve_knowledge_gap=False):
        original = self.questions.lookup(subject, request_id)
        if original is None:
            raise ValueError("当前主体没有这道内在认知题")
        gap = original.evidence.get('knowledge_gap')
        if self.mode() != 2 and not (
                self.enabled and stage == 'evidence' and original.trigger == IntrospectionTrigger.MANUAL
                and original.origin == 'cli' and gap and 'knowledge_origin' in original.evidence):
            raise ValueError("关联新证据需要启用内在活动模式 2 或指定明确的人工待证题")
        if original.evidence.get('knowledge_confirmation'):
            raise ValueError("这道题的人工确认仍待复查")
        if type(resolve_knowledge_gap) is not bool or (resolve_knowledge_gap and (
                not gap or stage != 'evidence' or suggestion is not None)):
            raise ValueError("只能在待证题的普通补证阶段明确确认缺口")
        segment = self._original_segment(subject, segment_id)
        person = original.object_id
        if stage in ('adopted', 'outcome'):
            source = self.questions.suggestion_source(subject, request_id)
            suggestion = self.questions.select_suggestion(source, stage, suggestion)
            cognition = self.process.repository.get_cognitive_content(source['cognition_id'])
            if segment.occurred_at.utcoffset() is None or segment.occurred_at < cognition.created_at:
                raise ValueError("采用或结果的原段必须发生在建议形成以后")
            if suggestion == 'interaction':
                person = source['suggestions'][suggestion]['object_id']
        if person:
            actor = segment.actor_object_id
            if segment.output_kind == OutputKind.SUBJECT_REPLY:
                previous = self.process.activity_ledger.read_experience_page(
                    subject, after_sequence=max(0, segment.sequence - 2), limit=1)
                actor = (previous[0].actor_object_id if previous and previous[0].sequence == segment.sequence - 1
                         and previous[0].output_kind == OutputKind.EXTERNAL_INPUT else None)
            if actor != person:
                raise ValueError("这段发言的对象与原题不一致")
        evidence = dict(original.evidence, segment_ids=[segment_id], source_versions=['segment:' + segment_id])
        if resolve_knowledge_gap:
            source = self.questions.suggestion_source(subject, request_id)
            basis = self._confirmation_basis(original, segment, source['cognition_id'])
            evidence['knowledge_confirmation'] = dict(method='operator', basis=basis, confirmed_at=utc_now().isoformat())
        elif gap and 'knowledge_origin' in original.evidence:
            self._check_knowledge_scope(original, segment)
        request = replace(original, request_id=new_id(), evidence=evidence, entry_at_also=segment.occurred_at)
        self.questions.attach_followup(subject, request_id, request, segment, stage=stage, suggestion=suggestion,
                                       resolve_knowledge_gap=resolve_knowledge_gap, expected_id=original.request_id)
        return self.questions.lookup(subject, request_id)

    def _review_confirmation(self, request, collected):
        """Only an intact original in this review's evidence can lift the block."""
        evidence = dict(request.evidence)
        confirmation = evidence.pop('knowledge_confirmation')
        basis = confirmation['basis']
        try:
            segment = self._original_segment(request.subject_id, basis['segment_id'])
            current = self._confirmation_basis(request, segment, basis['cognition_id'])
            expected = [segment.segment_id, observation_text(segment_view_text(segment)), segment.actor_object_id]
            if current != basis or not any(
                    code.startswith('E') and row == expected and code not in collected.get('partial', ())
                    for code, row in collected['references'].items()):
                raise ValueError("核实原段未完整呈现或内容已变化")
        except ValueError as exc:
            evidence['knowledge_rejected'] = dict(confirmation, reason=str(exc))
        else:
            evidence.pop('knowledge_gap')
            evidence['knowledge_resolution'] = confirmation
        return replace(request, evidence=evidence)

    def candidates(self, context):
        started = perf_counter()
        batch = self.assistant.discover(context)
        requests = tuple(batch.requests)
        if any(not isinstance(r, IntrospectionRequest) or r.subject_id != context.subject_id
               for r in requests):
            raise ValueError("discovery returned a question outside the requested subject")
        summary = {"source": context.source, "candidates": len(requests),
                   "discovery_ms": round((perf_counter() - started) * 1000, 1)}
        return requests, (*batch.coverage, summary)

    def scan_signals(self, subject, *, shadow=False, checkpoint=lambda: None):
        if not shadow:
            self._adopt_legacy(subject)
        key = 'signals'
        cursor = self.questions.cursor(subject, key, shadow=shadow)
        signals, end = self.questions.next_signals(subject, shadow=shadow, after=cursor)
        if not signals:
            return ()
        context = signal_context(subject, signals, hang_store=self.process.hang_store)
        requests, coverage = self.candidates(context)
        checkpoint()
        admitted = []
        self.questions.submit(subject, requests, shadow=shadow, cursor_key=key, accepted=admitted,
                              expected_cursor=cursor, cursor=end, coverage=coverage)
        return tuple(admitted)

    def scan(self, subject, *, shadow=False, object_id=None, checkpoint=lambda: None, now=None):
        """Read one bounded page per input source. An empty result can still advance coverage."""
        if not shadow:
            self._adopt_legacy(subject)
        accepted = []
        now = now or datetime.now(BEIJING)
        for source in ('ledger', 'tools'):
            checkpoint()
            key = source if object_id is None else f'{source}/person/{object_id}'
            cursor = self.questions.cursor(subject, key, shadow=shadow)
            due = (self.questions.due_segments(subject, key, shadow=shadow, now=now.timestamp())
                   if source == 'ledger' else ())
            context = read_discovery_context(self.process, subject, source, cursor, now=now,
                                             object_id=object_id, due_segment_ids=due)
            if context.next_cursor == cursor and not due:
                continue
            excluded = set()
            if context.segments and not shadow:
                excluded = self.questions.covered(subject, ['segment:' + s.segment_id for s in context.segments],
                                                  owner='legacy')
                # A neighboring fresh segment may still merit its own question.
                context = replace(context, segments=tuple(s for s in context.segments
                                                          if 'segment:' + s.segment_id not in excluded))
            requests, coverage = self.candidates(context)
            if excluded:
                coverage = (*coverage, {'source':'ledger', 'covered_by_legacy': sorted(excluded)})
            if object_id is not None and any(r.object_id != object_id for r in requests):
                raise ValueError("discovery returned a question outside the requested person")
            checkpoint()
            self.questions.submit(subject, requests, shadow=shadow, cursor_key=key, accepted=accepted,
                                  expected_cursor=cursor, cursor=context.next_cursor, coverage=coverage,
                                  deferred=context.deferred_segments, resolved=context.resolved_segments)
        return tuple(accepted)

    def recall_question(self, subject, task, materials, reason):
        """Only a visible original event can seed a deeper reinterpretation."""
        visible = set(materials['main_cognition'].get('model_visible_ids', ()))
        events = [event for event in materials['events']
                  if event.get('event_id') in visible and event.get('kind') != 'reflection_insight'
                  and not event['event_id'].startswith('insight:')
                  and str(event.get('content') or event.get('text') or '').strip()]
        if not events:
            return None
        followup = materials['main_cognition'].get('recall_followup') or {}
        if followup.get('kind') == 'previous_correction':
            later = self.store.followup_event(task)
            if not later or later['event_id'] in visible:
                return None
            events.append(later)
        ref = 'recall:' + task['run_id']
        evidence = {'reason': reason, 'recall_events': events,
                    'source_versions': [ref, *(e['event_id'] for e in events)]}
        request = IntrospectionRequest(
            subject_id=subject, trigger=IntrospectionTrigger.EVENT_RESULT, entry_ref=ref,
            entry_at=datetime.fromtimestamp(task['created'], timezone.utc), entry_text=reason,
            object_id=task.get('object_id') or None, level=IntrospectionLevel.MEDIUM,
            evidence=evidence, dedup_key=ref, origin='recall_reprocess')
        questions, _ = self.candidates(signal_context(subject, (request,)))
        if not questions:
            return None
        # One owner per observation. The evaluator's visible originals stay authoritative.
        return replace(request, entry_text=questions[0].entry_text)

    @contextmanager
    def internal_read(self):
        local = getattr(getattr(self.process, 'memory', None), '_reflection_local', None)
        if local is None:
            yield
            return
        previous = getattr(local, 'internal', False)
        local.internal = True
        try:
            yield
        finally:
            local.internal = previous

    def run(self, job, *, checkpoint=lambda: None):
        """Freeze inputs before the model call, then publish the saved answer idempotently."""
        request = job['request']
        try:
            checkpoint()
            frozen = job['frozen']
            collected = job['input']
            confirming = bool(request.evidence.get('knowledge_confirmation'))
            if frozen is None:
                if collected is None:
                    started = perf_counter()
                    with self.internal_read():
                        collected = self.reflection.collect_question(request)
                    collected = dict(collected, collect_ms=round((perf_counter() - started) * 1000, 1))
                    checkpoint()
                    if not self.questions.freeze_input(job, collected):
                        return None
                checkpoint()
                started = perf_counter()
                if confirming:
                    request = self._review_confirmation(request, collected)
                frozen = self.reflection.prepare_question(request, collected=collected)
                frozen = dict(frozen, coverage=dict(frozen.get('coverage', {}),
                    collect_ms=collected.get('collect_ms'), six_ms=round((perf_counter() - started) * 1000, 1)))
                checkpoint()
                if not self.questions.freeze(job, frozen):
                    return None
            checkpoint()
            if confirming:
                # A retry can resume after a model call. Never replay a released
                # answer if its supporting original changed or disappeared.
                if frozen['knowledge_blocked']:
                    evidence = dict(job['request'].evidence, knowledge_rejected=frozen['coverage']['knowledge_rejected'])
                    evidence.pop('knowledge_confirmation')
                    request = replace(request, evidence=evidence)
                else:
                    request = self._review_confirmation(job['request'], collected)
                    if request.evidence.get('knowledge_gap'):
                        frozen = self.reflection.prepare_question(request, collected=collected)
            run = self.reflection.publish_question(request, frozen, job_key=job['job_key'])
            if self.questions.complete(job, state=frozen['state'], proposals=frozen.get('proposals', ()),
                                       reviewed=(request, frozen) if confirming else None,
                                       activity_id=run.activity_id, cognitive_content_id=run.cognitive_content_id):
                return run
            return None
        finally:
            self.questions.release(job)

    def drain(self, subject, *, limit=1, checkpoint=lambda: None):
        runs = []
        for _ in range(max(1, limit)):
            selected = subject if subject is not None else self.questions.next_subject()
            if selected is None:
                break
            job = self.questions.claim(selected)
            if job is None:
                break
            run = self.run(job, checkpoint=checkpoint)
            if run is None:
                break
            runs.append(run)
        return tuple(runs)

    def reflect(self, subject, prompt, *, knowledge_gap='', object_id=None):
        # Two identical explicit commands are separate user actions.
        request_id = new_id()
        ref = 'manual:' + request_id
        request = IntrospectionRequest(
            subject_id=subject, trigger=IntrospectionTrigger.MANUAL, entry_ref=ref,
            entry_at=utc_now(), entry_text=(prompt or '').strip(), level=IntrospectionLevel.HIGH,
            urgency=IntrospectionUrgency.URGENT, origin='cli', request_id=request_id, object_id=object_id,
            evidence={'reason': '人工指定回看主题', 'source_versions': [ref],
                      **({'knowledge_gap': knowledge_gap, 'knowledge_origin': origin(self.store.path)}
                         if knowledge_gap else {})})
        job = self.questions.submit_and_claim(request)
        run = self.run(job)
        if run is None or not run.cognitive_content_id:
            raise RuntimeError("manual introspection did not commit its result")
        return self.process.repository.get_cognitive_content(run.cognitive_content_id)
