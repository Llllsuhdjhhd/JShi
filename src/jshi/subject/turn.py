"""Execution stages and state of one subject activity."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Callable, Mapping, Sequence
from jshi.core.envelope import InputEnvelope
from jshi.experienceledger import ContextViewState
from jshi.evaluation import EvaluationEvent, new_id
from jshi.models.review_budget import resource_snapshot
from jshi.models import ModelResponse, ResponsePlan, format_speech_with_action, format_unsaid_zone_block, STIMULUS_IDLE, STIMULUS_SPEECH
from jshi.recognition import CarrierEntry, MIN_OBJECT_CONFIDENCE, SpeakerCandidate
from .domain import Activity, ActivityKind, CognitiveContent, CognitiveKind, EpistemicStatus, EvidenceKind, HistoryKind, HistoryRecord, utc_now
from .scene_writing import _plain_turn_input, _scene_turn
from jshi.core.prompt_profile import PromptProfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .process import AssembledCurrentState


def verbal_text(plan: ResponsePlan) -> str:
    """说话文本只来自 respond 下的 verbal item。"""
    return plan.verbal_text()

def should_trigger_embodied(plan: ResponsePlan) -> bool:
    """embodied 可与四个 mode 组合。"""
    return plan.has_embodied()

def _speaker_object_mapping(
    speaker: SpeakerCandidate,
    supplied: Mapping[str, str] | None,
    extra_aliases: Sequence[str] = (),
) -> dict[str, str]:
    """信封映射表 + 本轮说话人的名字/称呼 → 档案 id。说话人名字以 01 为准。"""
    mapping = {
        str(key).strip(): str(value).strip()
        for key, value in dict(supplied or {}).items()
        if str(key).strip() and str(value).strip()
    }
    oid = (speaker.object_id or "").strip()
    if not oid:
        return mapping
    for name in (speaker.label, *speaker.aliases, *extra_aliases):
        key = str(name).strip()
        if key:
            mapping[key] = oid
    return mapping

def _mentioned_with_speaker(speaker: SpeakerCandidate) -> tuple[str, ...]:
    oid = (speaker.object_id or "").strip()
    return tuple(
        dict.fromkeys(item for item in (*speaker.mentioned_object_ids, oid) if item)
    )

@dataclass(frozen=True)
class ActivityTiming:
    """一轮活动各步耗时。旁路观测，不进经历、不进模型。"""

    activity_id: str
    started_at: str
    steps: tuple[tuple[str, float], ...]
    total_ms: float
    end_to_end: dict = field(default_factory=dict)
    substeps: tuple[tuple[str, float], ...] = ()

class StepClock:
    def __init__(self) -> None:
        self.started_at = utc_now()
        self.monotonic_started = time.monotonic()
        self._last = time.perf_counter()
        self._started = self._last
        self._sub_last = self._last
        self.steps: list[tuple[str, float]] = []
        self.substeps: list[tuple[str, float]] = []

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self.steps.append((name, round((now - self._last) * 1000, 1)))
        self._last = now
        self._sub_last = now

    def sub(self, name: str) -> None:
        """Part of the current step; the step total is unchanged."""
        now = time.perf_counter()
        self.substeps.append((name, round((now - self._sub_last) * 1000, 1)))
        self._sub_last = now

    def finish(self, activity_id: str) -> ActivityTiming:
        return ActivityTiming(
            activity_id=activity_id,
            started_at=self.started_at.isoformat(),
            steps=tuple(self.steps),
            total_ms=round((time.perf_counter() - self._started) * 1000, 1),
            substeps=tuple(self.substeps),
        )

@dataclass
class Turn:
    subject_id: str
    text: str
    object_ref: str | None
    channel: str | None
    carriers: tuple[CarrierEntry, ...]
    objects: Mapping[str, str] | None
    on_reply: Callable[[str], None] | None
    stimulus: str
    envelope: InputEnvelope | None
    resolved_speaker: SpeakerCandidate | None
    on_verbal: Callable[[str], None] | None
    on_voice_plan: Callable[[ResponsePlan], None] | None
    on_phase: Callable[[str], None] | None
    defer_write: bool
    code_restore: Callable[[str], str] | None
    action_allowed: Callable[[], bool] | None
    on_conversation_review: Callable | None
    object_codes: Mapping[str, str] | None
    processing_modes: Sequence[str]
    visual_snapshot: dict | None
    preparation_context: str
    light_finalize: bool
    cognition_mode: str
    wake_context: str
    _tool_event_ids: Sequence[str]
    clock: StepClock = field(init=False)
    internal_tool: bool = field(init=False)
    internal_revision: bool = field(init=False)
    idle: bool = field(init=False)
    speaker: SpeakerCandidate = field(init=False)
    mentioned_object_ids: tuple = field(init=False)
    fact: HistoryRecord = field(init=False)
    profile: PromptProfile = field(init=False)
    activity_id: str = field(init=False)
    recall_request: object = field(init=False)
    recall_prefetch: object = field(init=False)
    observed_environment: dict | None = field(init=False)
    retained: bool = field(init=False)
    inbound: object = field(init=False)
    view: ContextViewState = field(init=False)
    recorded_text: str = field(init=False)
    current: AssembledCurrentState = field(init=False)
    activity: Activity = field(init=False)
    perception: CognitiveContent = field(init=False)
    turn_tool_ids: tuple = field(init=False)
    silent_operation: bool = field(init=False)
    response: ModelResponse = field(init=False)
    working_recalled: tuple = field(init=False)
    reply_ready_mono: float = field(init=False)
    final_statuses: tuple = field(init=False)
    plan: ResponsePlan = field(init=False)
    spoken_text: str = field(init=False)
    spoke: bool = field(init=False)
    action_id: str = field(init=False)
    verbal_delivered: bool = False

    def phase(self, stage):
        from .cancellation import check
        check()
        if self.on_phase is not None:
            self.on_phase(stage)

    def deliver_verbal(self, value):
        if not self.verbal_delivered and not self.silent_operation and self.on_verbal is not None and value.strip():
            self.verbal_delivered = True
            self.on_verbal(value)


class SubjectTurnMixin:
    def _turn_open(self, turn: Turn):
        subject_id = turn.subject_id
        turn.phase('resolve')
        turn.internal_tool = bool(turn._tool_event_ids)
        turn.internal_revision = bool(turn.envelope and turn.envelope.source == 'slow_revision')
        if turn.internal_tool and (turn.envelope is None or turn.envelope.source != 'tool_event'):
            raise ValueError('tool events require an internal envelope')
        self.reflection_executor.note_input()
        self._deferred_write = None
        self._code_restore = turn.code_restore
        if turn.envelope is not None and (not turn.envelope.final or turn.envelope.text != turn.text.strip()):
            raise ValueError("only final envelopes with matching text enter cognition")
        from jshi.simplified import simplify_text
        simplified = simplify_text(turn.text)
        if simplified != turn.text:
            self.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.FACT,
                event_type='original_text_evidence', content={'source':'experience','text':turn.text}, source_ids=()))
            turn.text = simplified
            if turn.envelope is not None:
                turn.envelope = replace(turn.envelope, parts=tuple(replace(p, text=simplify_text(p.text))
                    if p.kind == 'text' else p for p in turn.envelope.parts),
                    utterances=tuple(replace(u,text=simplify_text(u.text)) for u in turn.envelope.utterances),
                    current_utterances=tuple(replace(u,text=simplify_text(u.text)) for u in turn.envelope.current_utterances))
        turn.clock = StepClock()
        self.last_boot = "否"
        self.last_memory_control = None
        self._turn_tool_ids = ()
        turn.cognition_mode = turn.envelope.cognition_mode if turn.envelope else turn.cognition_mode
        turn.wake_context = turn.envelope.wake_context if turn.envelope else turn.wake_context
        if turn.stimulus == STIMULUS_IDLE:
            turn.cognition_mode = "initiative"
        if turn.cognition_mode not in {"conversation", "initiative"}:
            raise ValueError("invalid cognition mode")
        if turn.envelope and turn.envelope.source == "initiative":
            turn.stimulus = STIMULUS_IDLE
        turn.idle = turn.stimulus == STIMULUS_IDLE
        if turn.idle:
            turn.text = ""
        # 阶段① 对象必填校验 → 对象解析 → 置信度门禁 → 落位
        if turn.resolved_speaker is None and turn.envelope is not None:
            evidence = turn.envelope.speaker
            speaker_profile = self.profiles.get(evidence.object_id)
            turn.resolved_speaker = SpeakerCandidate(subject_id, evidence.object_id, evidence.label,
                confidence=evidence.confidence or 0.0,
                status=speaker_profile.status if speaker_profile and evidence.status not in {"unknown", "provisional"} else "provisional",
                reason="voice_unknown" if evidence.status == "unknown" else evidence.method)
        if turn.resolved_speaker is not None:
            if (turn.envelope is None or turn.resolved_speaker.subject_id != subject_id
                    or turn.resolved_speaker.object_id != turn.envelope.speaker.object_id):
                raise ValueError("resolved speaker requires an envelope for this subject")
        else:
            self._require_object_source(turn.object_ref, turn.channel, turn.carriers)
        turn.speaker = turn.resolved_speaker or self.recognition.resolve(
            subject_id, turn.text, turn.object_ref, turn.channel, turn.carriers
        )
        turn.clock.sub("①对象解析")
        if not turn.speaker.object_id:
            raise ValueError("object candidate must be referenceable (object_id)")
        if turn.envelope is None and turn.speaker.confidence < MIN_OBJECT_CONFIDENCE:
            self.repository.add_history(
                HistoryRecord(
                    subject_id=subject_id,
                    kind=HistoryKind.SUBJECT,
                    event_type="object_rejected",
                    content={
                        "object_ref": turn.object_ref,
                        "confidence": turn.speaker.confidence,
                        "reason": turn.speaker.reason
                        or (
                            f"object confidence {turn.speaker.confidence:.2f} "
                            f"below threshold {MIN_OBJECT_CONFIDENCE}"
                        ),
                    },
                    source_ids=(),
                )
            )
            raise ValueError(
                f"object confidence too low: {turn.speaker.confidence:.2f}"
            )
        extra_aliases: tuple[str, ...] = ()
        if self.profiles is not None:
            speaker_profile = self.profiles.get(turn.speaker.object_id)
            if speaker_profile is not None:
                extra_aliases = speaker_profile.aliases
        turn.objects = _speaker_object_mapping(turn.speaker, turn.objects, extra_aliases)
        turn.mentioned_object_ids = _mentioned_with_speaker(turn.speaker)
        self._voice_party_ids = ()
        if turn.envelope is not None:
            turn.mentioned_object_ids = tuple(dict.fromkeys((*turn.mentioned_object_ids,
                *(u.speaker.object_id for u in turn.envelope.current_utterances
                  if u.speaker.status in {"introduced", "recognized"}))))
            self._voice_party_ids = tuple(dict.fromkeys(
                u.speaker.object_id for u in turn.envelope.current_utterances
                if u.speaker.object_id and u.speaker.method not in {"unassigned_audio", "voice_scene", "context_attribution"}
                and u.speaker.status in {"introduced", "recognized"}
            ))
        if turn.envelope is not None and turn.envelope.current_utterances:
            # The raw envelope may still carry legacy entry notes or history.
            # Only this batch's original statements become the input fact.
            turn.recorded_text = '\n'.join(f'{u.speaker.label}：{u.text}' for u in turn.envelope.current_utterances)
        else:
            turn.recorded_text = (turn.code_restore(_plain_turn_input(turn.text)) if turn.code_restore else turn.text)
        source_event = ('tool_event' if turn.internal_tool else 'slow_revision' if turn.internal_revision
                        else 'initiative_stimulus' if turn.envelope and turn.envelope.source == 'initiative'
                        else 'idle_stimulus' if turn.idle else 'external_input')
        revision_sources = (tuple(turn.envelope.jev_calls[-1].get('input_ids', ()))
                            if turn.internal_revision and turn.envelope.jev_calls else ())
        turn.fact = HistoryRecord(
            subject_id=subject_id,
            kind=HistoryKind.FACT,
            event_type=source_event,
            source_ids=revision_sources,
            content={
                **({'resources': resource_snapshot()} if source_event == 'external_input' and not turn.envelope else {}),
                "text": turn.recorded_text,
                **({"envelope": turn.envelope.to_dict()} if turn.envelope else {}),
                "stimulus": "slow_revision" if turn.internal_revision else STIMULUS_IDLE if turn.idle else STIMULUS_SPEECH,
                "objects": dict(turn.objects),
                "source": "匠石续办" if turn.internal_revision else "tool" if turn.internal_tool else "idle" if turn.idle else turn.speaker.label,
                **({'tool_task_ids': list(turn._tool_event_ids), 'owner_id': turn.speaker.object_id} if turn.internal_tool else {}),
                "object_id": turn.speaker.object_id,
                "object_status": turn.speaker.status,
                "object_confidence": turn.speaker.confidence,
                "object_ref": turn.object_ref,
                "channel": turn.channel,
            },
        )
        self.repository.add_history(turn.fact)
        if turn.fact.event_type == 'external_input':
            if turn.envelope is not None:
                self.tool_service.observe_envelope(subject_id, turn.envelope)
            else:
                self.tool_service.recorder.observe(subject_id, turn.speaker.object_id, turn.fact.id,
                                                   turn.recorded_text, turn.speaker.label)
        turn.clock.sub("①输入事实")
        from jshi.core.prompt_profile import select_profile, PromptProfile
        turn.profile = select_profile((u.input_id for u in turn.envelope.current_utterances), turn.envelope.jev_calls) if turn.envelope is not None else PromptProfile()
        # The rendered voice handoff contains attribution and JEV annotations.
        # Use the same selected words here as in the later field and media reads.
        question = turn.text
        if (turn.envelope and len(turn.envelope.current_utterances) == 1
                and turn.envelope.source in ('microphone', 'voice', 'web_text', 'text', 'cli')):
            question = turn.envelope.current_utterances[0].text or question
        if turn.internal_tool:
            turn.profile = PromptProfile(level=1, recall_memory=False)
        elif getattr(self.vision, 'field_organizer', None):
            from jshi.situation.place_read import sight_scope
            if sight_scope(question) == 'current':
                turn.profile = replace(turn.profile, recall_memory=False, recall_query='')
        turn.activity_id = new_id()
        turn.recall_request = self._recall_request(subject_id, turn.text, turn.speaker, turn.envelope, turn.profile, turn.activity_id, turn.fact.id)
        if turn.recall_request is not None:
            utterances = turn.envelope.current_utterances if turn.envelope else ()
            turn.recall_request = replace(turn.recall_request, single_speaker_input=(
                source_event == 'external_input' and all(u.speaker.object_id == turn.speaker.object_id
                                                        for u in utterances)))
        turn.recall_prefetch = self._start_recall_prefetch(subject_id, turn.speaker, turn.profile, turn.recall_request)
        if turn.envelope is not None and not turn.internal_tool and not turn.internal_revision:
            from jshi.recognition.acquaintance import acquaintance_store
            ids=[u.input_id for u in turn.envelope.current_utterances if u.input_id]
            acquaintance_store(self).provenance(subject_id,turn.fact.id,ids or (turn.envelope.input_id,))
            turn.clock.sub("①相识来源")
        turn.retained = False
        turn.observed_environment = turn.visual_snapshot
        if self.vision and turn.observed_environment is None:
            if turn.envelope and turn.envelope.visual_snapshot_id:
                turn.observed_environment = self.vision.store.snapshot(turn.envelope.visual_snapshot_id, subject_id)
            elif not (turn.envelope and turn.envelope.visual_context_fixed):
                from jshi.situation.place_read import sight_scope
                if (getattr(self.vision, 'field_organizer', None)
                        and sight_scope(question) in ('current', 'mixed')):
                    turn.observed_environment = self.vision.store.latest_sample(subject_id, read_only=True)
                else:
                    turn.observed_environment = self.vision.store.latest_completed(subject_id)
        explicit_photo = bool(
            (turn.observed_environment and (
                turn.observed_environment.get('reason') == 'main_image'
                or (turn.observed_environment.get('envelope') or {}).get('source') == 'photo'
            ))
            or (turn.envelope and any(p.kind == 'image' for p in turn.envelope.parts))
        )
        if turn.observed_environment and self.vision and explicit_photo and turn.observed_environment.get('reason') != 'recall_image':
            turn.retained = self.vision.store.bind(
                subject_id, turn.fact.id, turn.observed_environment['id'], photo_candidate=True
            )
            if not turn.retained and turn.observed_environment.get('change_degree') in ('medium', 'high'):
                self.vision.store.error(subject_id, '记忆照片预算已满或媒体不可用，本轮未新增照片关联')
        turn.clock.sub("①视觉关联")
        turn.inbound = None
        if source_event == 'external_input':
            turn.inbound = self.activity_ledger.append_external(
                subject_id,
                actor_object_id=turn.speaker.actor_object_id,
                text_raw=turn.recorded_text,
                objects=turn.objects,
                source_ids=(turn.fact.id,),
                mentioned_object_ids=turn.mentioned_object_ids,
            )
        turn.clock.sub("①活动账本")

        # 新对象落库（通过门禁后）：暂定档案，来源 = 输入事实 id
        if not turn.internal_tool and not turn.internal_revision and self.profiles.get(turn.speaker.object_id) is None and turn.speaker.reason != "voice_pending" and not (turn.envelope and turn.envelope.speaker.status == "unknown"):
            self.object_system.ensure_provisional(
                object_id=turn.speaker.object_id,
                label=turn.speaker.label,
                source=turn.fact.id,
                carriers=turn.speaker.carriers,
            )
            self.repository.add_history(
                HistoryRecord(
                    subject_id=subject_id,
                    kind=HistoryKind.SUBJECT,
                    event_type="object_resolved",
                    content={
                        "object_id": turn.speaker.object_id,
                        "label": turn.speaker.label,
                        "source": turn.fact.id,
                        "status": "provisional",
                    },
                    source_ids=(turn.fact.id,),
                )
            )

        turn.clock.mark("①落位")
        # 阶段② 读取既往上下文：只读 16 当前 ContextViewState
        turn.view = self.active_zone.load(subject_id)
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="context_window_loaded",
                content={
                    "input": turn.text,
                    "version": turn.view.version,
                    "chars": len(turn.view.context_text or ""),
                    "style_pack_id": turn.view.style_pack_id,
                    "last_applied_sequence": turn.view.last_applied_sequence,
                },
                source_ids=(turn.fact.id, *turn.view.segment_refs),
            )
        )

        turn.clock.mark("②活跃区")

    def _turn_gather(self, turn: Turn):
        subject_id = turn.subject_id
        clock = turn.clock
        speaker = turn.speaker
        fact = turn.fact
        envelope = turn.envelope
        turn.phase('assemble')
        # 组装只读；清理超时策划与僵尸记挂放在组装之前，由主流程显式做。
        self._tool_reap_stale(subject_id, speaker.object_id)
        clock.sub("③工具清理")
        # 阶段③ 当前状态组装（单一路径，只读已有记录）
        turn.current = self.assemble_current_state(
            subject_id, turn.text, turn.view, speaker=speaker, stimulus=turn.stimulus, prompt_profile=turn.profile,
            recall_request=turn.recall_request, recall_prefetch=turn.recall_prefetch,
            consume_gap=True, clock=clock, tool_event_ids=turn._tool_event_ids,
        )
        clock.sub("③组装收尾")
        turn.current = replace(turn.current, cognition_mode=turn.cognition_mode, wake_context=turn.wake_context, preparation_context=turn.preparation_context, light_finalize=turn.light_finalize,
                          on_reconsider=(lambda: turn.on_phase('reconsider')) if turn.on_phase else None)
        # A just-recorded input can be returned by the memory source. It is
        # already in input_items, so don't present it as an additional memory.
        turn.current = replace(turn.current, fragments=tuple(fragment for fragment in turn.current.fragments
            if fact.id not in fragment.source_ids))
        turn.current = self._input_items(turn.current, envelope, speaker, turn.text, fact, turn.object_codes, turn.internal_tool, turn.idle)
        if envelope and envelope.source == "initiative":
            turn.current = replace(turn.current, input_items=(), input_text="", speaker=None)
        modes = tuple(dict.fromkeys(str(mode).strip() for mode in turn.processing_modes if str(mode).strip()))
        turn.current = replace(turn.current, processing_modes=modes or ("interaction",),
                          screen_avatar=bool(envelope and envelope.screen_avatar))
        # Freeze the field before rendering the camera view. A frame supplies
        # observations, but must not override the field's place or person state.
        visual = turn.observed_environment
        if self.vision and visual and visual.get('reason') != 'recall_image':
            from jshi.vision.store import image_current
            if image_current(visual, time.time()):
                turn.current = replace(turn.current, visual_snapshot=visual)
        if envelope is not None:
            # Keep the exact profile that determined this turn's recall and prefetch.
            turn.current = replace(turn.current, source_session_id=envelope.session_id,
                              object_codes=tuple((turn.object_codes or {}).items()),
                              prompt_level=turn.profile.level, prompt_modules=turn.profile.modules,
                              recall_memory=turn.profile.recall_memory, main_image=turn.profile.main_image,
                              media_context=envelope.session_id,
                              media_source_ids=(fact.id,), force_image_review=bool(re.search(r'(?:重新|重|再)(?:看|检查|观察).{0,12}(?:图|照片|画面)|(?:图|照片|画面).{0,12}(?:重新|再)(?:看|检查|观察)', turn.text)))
        from .situation import freeze_situation
        visual_initiative = bool(envelope and envelope.source == 'initiative'
                                 and (envelope.visual_snapshot_id or envelope.visual_field_anchor))
        turn.current = freeze_situation(self, turn.current, visual_initiative=visual_initiative,
            recall_query=turn.profile.recall_query,
            visual_frame=envelope.visual_field_anchor if envelope else None)
        turn.current = self._visual_material(turn.current, turn.observed_environment, subject_id, turn.text,
                                             turn.profile, turn.object_codes, turn.retained,
                                             visual_anchor=envelope.visual_field_anchor if envelope else None)
        archives = getattr(self.vision, 'archive_experience', None)
        if archives and speaker.status=='confirmed' and speaker.object_id:
            archived = archives.note(subject_id,'person',speaker.object_id)
            if archived:
                turn.current = replace(turn.current, transport_context=turn.current.transport_context +
                                  f'\n历史人物视觉经验（{speaker.label}）：' + archived)
        if envelope is not None:
            # 信封只留在入口和记录里。主流程看到的是已经整理好的文字。
            from jshi.core.main_input import entry_assessments
            entry_context = entry_assessments(envelope.jev_calls,
                [u.input_id for u in envelope.current_utterances])
            scene_note = ''
            if envelope.environment_scene:
                from json import dumps
                from jshi.core.environment_scene import dedup_envelope_scene, subject_quick_look_scope, subject_scene
                scene = subject_scene(envelope.environment_scene)
                if scope := subject_quick_look_scope(scene.get('视觉观察文字') or {}):
                    turn.current = replace(turn.current, visual_material_note='，'.join(
                        filter(None, (turn.current.visual_material_note, scope))))
                if getattr(getattr(self, 'vision', None), 'field_organizer', None) is not None:
                    scene.pop('视觉观察文字', None)
                    scene = dedup_envelope_scene(scene, has_environment_field=True)
                if scene:
                    scene_note = '【输入当时的信封现场材料】\n' + dumps(
                        scene, ensure_ascii=False, separators=(',', ':'))
            turn.current = replace(turn.current, audio_delivery=envelope.voice_delivery or any(p.kind == "audio" for p in envelope.parts), input_review_text='',
                              transport_context='\n'.join(filter(None, (turn.current.transport_context, envelope.delivery_context, entry_context, scene_note))),
                              interaction_scene=envelope.interaction_scene)
        clock.sub("③输入与视觉整理")
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="current_state_assembled",
                content={
                    "resources": resource_snapshot(),
                    "activity_id": turn.activity_id,
                    "input": turn.text,
                    "segment_ids": list(turn.current.active_segment_ids),
                    "version": turn.view.version,
                    "object_id": speaker.object_id,
                    "label": speaker.label,
                    "tool_codes": dict(turn.current.tool_codes),
                    "work_codes": dict(turn.current.work_codes),
                    "value_count": len(turn.current.subject_state.salient_values),
                    "commitment_count": len(turn.current.subject_state.commitments),
                    "recalled_event_ids": [
                        f.id.removeprefix('memory:') for f in turn.current.fragments if f.source == 'memory'
                    ],
                    "recall_run_id": turn.current.recall_batch.request.run_id if turn.current.recall_batch else '',
                    "recall_status": turn.current.recall_batch.status if turn.current.recall_batch else 'legacy',
                    "recall_candidates": len(turn.current.recall_batch.candidates) if turn.current.recall_batch else None,
                    "sources": [
                        {
                            "source": report.source,
                            "status": report.status,
                            "count": len(report.loaded_ids),
                            "budget": report.budget,
                            "ids": list(report.loaded_ids),
                            "skipped": list(report.skipped_ids),
                            "error": report.error,
                            "elapsed_ms": report.elapsed_ms,
                            "skipped_reasons": list(report.skipped_reasons),
                        }
                        for report in turn.current.source_report
                    ],
                },
                source_ids=(fact.id, *turn.current.active_segment_ids),
            )
        )

        clock.mark("③组装")
        # 阶段④ 活动建立
        turn.activity = Activity(
            id=turn.activity_id,
            subject_id=subject_id,
            kind=ActivityKind.INTERNAL if turn.internal_tool or turn.internal_revision else ActivityKind.EXTERNAL,
            trigger=fact.id,
        )
        self.repository.add_activity(turn.activity)
        from .cognition_runtime import on_cancel
        on_cancel(lambda: self._mark_activity_interrupted(turn.activity.id))
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="activity_created",
                content={
                    "activity_id": turn.activity.id,
                    "kind": turn.activity.kind.value,
                    "trigger": turn.activity.trigger,
                    "status": turn.activity.status.value,
                },
                source_ids=(fact.id,),
            )
        )
        self.intent.begin(turn.activity)
        intent_ids = self.intent.resolve(turn.activity, turn.text, ())
        if intent_ids:
            turn.activity = self.repository.update_activity(
                turn.activity.id, intention_ids=intent_ids
            )
        self._record_recall_trace(
            subject_id,
            turn.activity.id,
            turn.current,
            input_segment_id=turn.inbound.segment_id if turn.inbound is not None else "",
            query=turn.text,
            object_id=speaker.object_id,
        )

        # 感知（已接受的他人报告）
        turn.perception = CognitiveContent(
            subject_id=subject_id,
            activity_id=turn.activity.id,
            kind=CognitiveKind.PERCEPTION,
            content=(
                ("工具内部事件：" + turn.recorded_text) if turn.internal_tool else
                ("匠石续办原事项：" + turn.recorded_text) if turn.internal_revision else
                ("自主审视：无新原话，当前在场情况按现场材料判断" if turn.idle else f"对方表达：{turn.recorded_text}")
            ),
            epistemic_status=EpistemicStatus.ACCEPTED,
            evidence_kind=EvidenceKind.REPORT,
            source_ids=(fact.id,),
        )
        self.repository.add_cognitive_content(turn.perception)

        clock.mark("④建活动")
        # 这一拍真正装上的记挂 id：组装之后立即快照——写场会再次组装，
        # 不能依赖 self._turn_tool_ids（会被后来的组装覆盖）。
        turn.turn_tool_ids = tuple(getattr(self, "_turn_tool_ids", ()) or ())
        # 阶段④.5：非木头人格首次（无片场）→ boot 写场景
        self._maybe_boot(subject_id, turn.current, turn.activity.id)

    def _turn_think(self, turn: Turn):
        subject_id = turn.subject_id
        # 阶段⑤ 认知活动（一次调用；不执行同轮补召回）
        # 语音可先交付不受后续校订影响的完整句。动作和最终计划仍只提交一次。
        turn.silent_operation = bool(turn.envelope and any(call.get('silent_operation') for call in turn.envelope.jev_calls))
        from jshi.voice.name_spelling import spelling_recipient
        from jshi.recognition.acquaintance import acquaintance_store
        person = spelling_recipient(turn.envelope)
        spelling = acquaintance_store(self).spelling_options(subject_id, person) if person else ()
        from jshi.voice.speech_stream import current_main_speech
        feed = current_main_speech() if turn.on_verbal is not None else None
        refs = (turn.current.question_snapshot or {}).get('refs')
        on_reply = turn.deliver_verbal if turn.on_verbal and not (spelling or refs) else None
        if feed is not None:
            def safe_prefix(text):
                # A later spelling question can change the opening vocative as
                # well as the question. Hold both until apply_question has run.
                if (spelling or refs) and ('?' in text or '？' in text):
                    return False
                if spelling:
                    words = turn.code_restore(text) if turn.code_restore else text
                    if words.lstrip().startswith(tuple(spelling)):
                        return False
                return not turn.silent_operation

            feed.guard = safe_prefix

            def preview(text):
                # Only the current persona protocol strips legacy question_update.
                # Whole-plan callbacks without a feed still need the original check.
                if safe_prefix(text) and (not refs or feed.first and turn.current.situation_snapshot is not None):
                    turn.deliver_verbal(text)
            on_reply = preview

        turn.phase('cognition')
        snap = turn.current.situation_snapshot or {}
        ids = ([u.input_id for u in turn.envelope.current_utterances] +
               list(filter(None, (turn.envelope.input_id, turn.envelope.visual_snapshot_id,
                                  turn.envelope.visual_field_anchor)))) if turn.envelope else []
        with self.field_writers.writing(subject_id, '主任知作答，可提议更新环境场', ids,
                                       turn.text, base=snap.get('revision')):
            turn.response, turn.working_recalled = self._cognize(
                subject_id, turn.activity, turn.current, turn.perception, clock=turn.clock,
                on_reply=on_reply,
            )
        tool_ids = dict(turn.current.tool_codes)
        if turn.response.tool_intent is not None:
            work_ids = dict(turn.current.work_codes)
            turn.response = replace(turn.response, tool_intent=replace(turn.response.tool_intent,
                work_id=work_ids.get(turn.response.tool_intent.work_id, turn.response.tool_intent.work_id)))
        from .cancellation import check
        check()
        turn.response = replace(turn.response,
            tool_consumed=tuple(tool_ids.get(token, token) for token in turn.response.tool_consumed),
            tool_handling=tuple({**item, "task_id": tool_ids.get(item.get("task_id"), item.get("task_id"))}
                                for item in turn.response.tool_handling))
        turn.response = replace(turn.response, speaker_judgments=(), next_jev_note='', object_assessment=None)
        if turn.internal_tool:
            # Phase one is delivery only; existing plan scheduling owns execution.
            # A failed notification must not create an autonomous retry loop.
            turn.response = replace(turn.response, tool_intent=None, object_assessment=None, speaker_judgments=())
        from .situation import apply_main_updates, apply_question
        receipt = apply_main_updates(self, turn)
        if turn.response.scene_updates:
            applied = receipt.get('applied_fields', []) if receipt else []
            status = receipt['status'] if receipt else 'rejected'
            if status == 'applied' and len(applied) < len(turn.response.scene_updates):
                status = 'partial'
            turn.response = replace(turn.response, metadata={**(turn.response.metadata or {}),
                'situation_update_result': {'status':status, 'applied_fields':applied}})
        apply_question(self, turn, receipt, spelling=spelling, recipient=person)
        if turn.on_conversation_review is not None and turn.envelope is not None:
            turn.response, turn.envelope, reviewed_speaker = turn.on_conversation_review(turn.response, turn.envelope)
            if reviewed_speaker is not None:
                turn.speaker = reviewed_speaker
                turn.objects = _speaker_object_mapping(turn.speaker, turn.objects, turn.speaker.aliases)
            turn.current = replace(turn.current, input_text=turn.envelope.text, input_review_text='',
                              speaker=self._assembly_speaker(speaker=turn.speaker, object_id=None))
        turn.response = self._apply_visual_associations(subject_id, turn.current, turn.response,
            allowed=turn.action_allowed is None or turn.action_allowed(), envelope=turn.envelope)
        if turn.silent_operation:
            turn.response = replace(turn.response, response_plan=replace(turn.response.response_plan, mode='ignore', items=()))

    def _turn_deliver(self, turn: Turn):
        subject_id = turn.subject_id
        speaker = turn.speaker
        current = turn.current
        response = turn.response
        code_restore = turn.code_restore
        turn.phase('action')
        turn.deliver_verbal(verbal_text(response.response_plan))
        turn.reply_ready_mono = time.monotonic()
        if turn.on_voice_plan is not None:
            turn.on_voice_plan(response.response_plan)
        self.last_model_response = response
        if turn.on_reply is not None:
            early = format_speech_with_action(
                verbal_text(response.response_plan),
                response.response_plan.embodied_text(),
            )
            turn.on_reply(early)
        turn.activity, turn.final_statuses, _ = self.mark_activity_response_status(
            subject_id,
            turn.activity,
            response.response_plan,
        )
        self.evaluation.emit(
            EvaluationEvent(
                event_id=f"eval-response-{turn.activity.id}",
                subject_id=subject_id,
                activity_id=turn.activity.id,
                event_type="activity_response_marked",
                payload={"response_statuses": list(turn.final_statuses)},
                source_ids=(turn.activity.id,),
            )
        )

        turn.clock.mark("06标记")
        # 阶段⑥：10 按 item 分发。verbal 落记录并走独立语音占位；embodied 走肢体占位。
        # think/ignore/wait 不说话、不发音，活动仍结束。结果反馈与语言同级。
        turn.plan = response.response_plan
        turn.spoken_text = verbal_text(turn.plan)
        turn.spoke = bool(turn.spoken_text)
        embodied = should_trigger_embodied(turn.plan)
        turn.action_id = ""
        if (turn.spoke or embodied) and (turn.action_allowed is None or turn.action_allowed()):
            action_result = self.action_router.dispatch(
                subject_id=subject_id,
                activity_id=turn.activity.id,
                action_text=turn.spoken_text,
                model=response.model,
                source_id=turn.activity.id,
                response_plan=turn.plan,
            )
            turn.action_id = action_result.action_id
            if self.vision:
                for item in turn.plan.items:
                    if item.channel == 'embodied':
                        self.vision.request_action(subject_id, item.text)
            self.evaluation.emit(
                EvaluationEvent(
                    event_id=f"eval-action-{turn.activity.id}",
                    subject_id=subject_id,
                    activity_id=turn.activity.id,
                    event_type="action_dispatched",
                    payload={
                        "action_id": turn.action_id,
                        "spoke": turn.spoke,
                        "speech_triggered": action_result.speech_triggered,
                        "robot_action_triggered": action_result.robot_action_triggered,
                    },
                    source_ids=(turn.activity.id, *(item for item in (turn.action_id,) if item)),
                )
            )
            self.feedback.ingest_result(
                subject_id,
                turn.activity.id,
                turn.spoken_text
                or next(
                    (item.text for item in turn.plan.items if item.channel == "embodied"),
                    turn.plan.reason,
                ),
            )
        plan_payload = {
            "mode": turn.plan.mode,
            "reason": turn.plan.reason,
            "items": [
                {"channel": item.channel, "text": item.text} for item in turn.plan.items
            ],
        }
        if turn.spoke:
            reply_text = turn.spoken_text
            embodied_text = turn.plan.embodied_text().strip()
            if embodied_text:
                reply_text = f"{reply_text}（动作：{embodied_text}）"
            from jshi.experienceledger.port import DELIVERY_PLANNED_AUDIO
            delivery_state = ({"delivery": DELIVERY_PLANNED_AUDIO,
                               **({"embodied": embodied_text} if embodied_text else {})}
                              if current.audio_delivery else None)
            self.activity_ledger.append_subject_reply(
                subject_id,
                text_raw=code_restore(reply_text) if code_restore else reply_text,
                objects=turn.objects,
                mentioned_object_ids=turn.mentioned_object_ids,
                source_ids=(turn.activity.id, *(item for item in (turn.action_id,) if item)),
                state_delta=delivery_state,
                response_plan=plan_payload,
                response_statuses=turn.final_statuses,
            )
            if turn.action_id and not current.audio_delivery and turn.recall_request is not None:
                # 文字已经分发。语音另等播放回执，生成答语本身不算交付。
                self.note_recall_delivery(turn.activity.id, 'text_dispatched')
        else:
            self.activity_ledger.append_subject_state(
                subject_id,
                state_delta={
                    "mode": turn.plan.mode,
                    "reason": turn.plan.reason,
                    "embodied": [
                        item.text for item in turn.plan.items if item.channel == "embodied"
                    ],
                },
                objects=turn.objects,
                mentioned_object_ids=turn.mentioned_object_ids,
                source_ids=(turn.activity.id,),
                response_plan=plan_payload,
                response_statuses=turn.final_statuses,
            )
        turn.clock.mark("⑥行动")
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        # Always save the input/output before returning. Failed writing retains it.
        label = speaker.label if speaker else "未知来源"
        plain = _plain_turn_input(current.input_text)
        event_blocks = ["（空闲观察，距上次交往已过3分钟，没有新发言）"] if turn.idle else [_scene_turn(current, label, code_restore)]
        if turn.spoken_text and (not current.audio_delivery or getattr(self, 'voice_dialogue', None) is None or self.voice_dialogue.include_unplayed):
            prefix = "我准备说（尚未确认播放）" if current.audio_delivery else "我说"
            for item in turn.plan.items:
                if item.channel == "verbal" and item.text.strip():
                    block = f'{prefix}：“{item.text}”'
                    if item.target_ids:
                        block += "（回应对象：" + "、".join(self._object_display(oid) for oid in item.target_ids) + "）"
                    event_blocks.append(block)
        if turn.plan.embodied_text().strip() and turn.plan.embodied_text().strip() != "无动作":
            action = "（动作计划：" + turn.plan.embodied_text() + "）"
            if turn.spoken_text:
                event_blocks[-1] += action
            else:
                event_blocks.append(action)
        if turn.plan.unsaid_text().strip():
            event_blocks.append(format_unsaid_zone_block(turn.plan.unsaid_text()))
        if code_restore:
            event_blocks = [code_restore(block) for block in event_blocks]
        event_text = f"[{turn.activity.created_at.isoformat()}] " + "\n".join(event_blocks)
        with self._write_lock:
            self.pending_scene.append(subject_id, turn.activity.id, event_text, blocks=event_blocks,
                sequence=self.activity_ledger.head_sequence(subject_id),
                input_ids=tuple(u.input_id for u in turn.envelope.current_utterances) if turn.envelope else (turn.fact.id,),
                prompt_level=self._prompt_profile(current).level, session_id=current.source_session_id)
            self._write_payloads[turn.activity.id] = (
                subject_id, turn.activity, current, response, speaker, turn.working_recalled,
                code_restore, pack_id, registry,
            )
        self._latest_write_payloads[subject_id] = self._write_payloads[turn.activity.id]
        self._deferred_write = lambda: self._flush_pending_scene(subject_id)
        if not turn.defer_write:
            self._deferred_write()
            self._deferred_write = None
            turn.clock.mark("16编排")
        # 落库 05 的工具指示：CLI 里 `jshi tool-log --turn` 靠它回看主流程这一拍交给 200 的是什么。
        if turn.action_allowed is None or turn.action_allowed():
            self._record_tool_intent(turn.activity, response)
        # 只有 05 标明已消化的条目才算送达并回写；其余下一轮仍作为未消化材料出现。
        consumed = tuple(
            item for item in response.tool_consumed if item in set(turn.turn_tool_ids)
        )
        handling = response.tool_handling
        if not handling and consumed:
            # Legacy responses retain their old contract, but unsaid must stay
            # attached to an open work item rather than vanish from context.
            handling = tuple({"task_id": task_id,
                              "disposition": "deferred" if response.response_plan.unsaid_text() else "answered",
                              "evidence": response.response_plan.verbal_text(),
                              "work_complete": True} for task_id in consumed)
        page_delivery = turn.envelope and turn.envelope.session_id in {'web-initiative', 'web-text'}
        if current.audio_delivery or page_delivery or turn.silent_operation:
            # The host confirms only evidence actually played or displayed.
            handling = tuple({**item, "disposition": "deferred", "work_complete": False,
                              "reason": ("silent_operation_not_delivered" if turn.silent_operation else
                                         "awaiting_page_display" if page_delivery else "awaiting_voice_delivery")}
                             if item.get("disposition") == "answered" else item for item in handling)
        if turn.action_allowed is not None and not turn.action_allowed():
            handling, consumed = (), ()
        if handling:
            consumed = self.tool_service.handle_results(
                subject_id, speaker.object_id if speaker else "", handling,
                selected_ids=turn.turn_tool_ids, reply=response.response_plan.verbal_text(),
                unsaid=response.response_plan.unsaid_text(),
                new_need=response.tool_intent.need if response.tool_intent else "",
            )
        handled_ids = tuple(dict.fromkeys(
            (*consumed, *(str(item.get("task_id")) for item in handling
                          if item.get("task_id") in set(turn.turn_tool_ids)))
        ))
        self._tool_write_back(handled_ids, response.response_plan)
        self._tool_mark_main_seen(
            subject_id,
            speaker.object_id if speaker is not None else "",
            handled_ids,
        )
        from jshi.recognition.acquaintance import acquaintance_store
        if not turn.internal_tool and not turn.internal_revision:
            acquaintance_store(self).provenance(subject_id,turn.activity.id,
                [item['input_id'] for item in current.input_items if item.get('input_id')])
        if hasattr(self.tool_service, 'work_index'):
            if current.audio_delivery or page_delivery:
                self.tool_service.work_index.attempt_notices(handled_ids)
            else:
                self.tool_service.work_index.acknowledge_notices(handled_ids)
        if turn.action_allowed is None or turn.action_allowed():
            self._intake_tool_if_requested(subject_id, turn.activity, speaker, response,
                                           current.input_text, envelope=turn.envelope)
        # 阶段⑦ 收尾：关闭本活动。30 失败不影响完成。
