from __future__ import annotations

import json
import logging
import re
from .cognition_runtime import serialized
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Mapping, Sequence
from jshi.core.envelope import InputEnvelope

from jshi.activezone import (
    ActiveZonePort,
    InProcessActiveZone,
)
from jshi.action import (
    InProcessActionRouter,
    PlaceholderRobotAction,
    PlaceholderSpeech,
)
from jshi.activityclose import InProcessActivityClose
from jshi.responsemark import InProcessResponseMark
from jshi.experienceledger import (
    ContextViewState,
    ExperienceLedgerPort,
    InProcessExperienceLedger,
)
from jshi.evaluation import EvaluationEvent, InProcessEvaluationSystem, new_id
from jshi.assembly import (
    ActivityWindowSource,
    AssemblyContext,
    AssemblyFragment,
    AssemblySpeaker,
    CurrentStateAssembler,
    IdentitySource,
    MemorySource,
    ManualInputSource,
    ObjectSource,
    PersonExperienceSource,
    PersonPortraitSource,
    PersonalWorldSource,
    SourceLoadReport,
    ToolSource,
)
from jshi.attention import ChancePort, PlaceholderChance
from jshi.core import SubjectState
from jshi.feedback import PlaceholderResultFeedback, ResultFeedbackPort
from jshi.governance import (
    ContinuityCheckPort,
    ContinuityFinding,
    PlaceholderContinuityCheck,
)
from jshi.identity import IdentityRepository
from jshi.intent import IntentPort, PlaceholderIntent
from jshi.effectiveness import EffectivenessPort, InProcessEffectiveness
from jshi.effectiveness.step_inputs import StepInputStore
from jshi.effectiveness.timings import append_timing
from jshi.memory import (
    InProcessMemoryBackend,
    MemoryPort,
    MemoryShell,
    RecallCoordinator,
    RecallEvaluatorPort,
    RecalledFragment,
    RecallStrategyStore,
    RuleBasedRecallEvaluator,
)
from jshi.memorycontrol import InProcessMemoryControl
from jshi.memory.contracts import RecallRequestContext, RecallCandidateBatch
from jshi.longtermexperience import LongTermExperiencePort
from jshi.objects import InProcessObjectSystem, ObjectSystemPort
from jshi.models import (
    ModelPort,
    ModelRequest,
    ModelResponse,
    ModelSpeaker,
    ObjectAssessment,
    RecallRequest,
    ResponsePlan,
    format_speech_with_action,
    format_unsaid_zone_block,
    format_turn_input,
    STIMULUS_IDLE,
    STIMULUS_SPEECH,
)
from jshi.recognition import (
    CarrierEntry,
    MIN_OBJECT_CONFIDENCE,
    ObjectProfile,
    ObjectProfileRepository,
    ObjectRecognitionPort,
    ProfileObjectRecognition,
    SpeakerCandidate,
)
from jshi.reflection import (
    MOMENT_AFTER_ACTIVITY,
    InProcessReflection,
    IntrospectionRequest,
    IntrospectionRun,
    PlaceholderReflection,
    ReflectionPort,
)
from jshi.privilege import PromptRuleStore
from jshi.style import (
    StylePackStore,
    ZoneBlock,
    ZoneStore,
    format_zone_budget_note,
    is_first_style_turn,
    is_persona,
    reply_instruction_for,
    reply_schema_for,
    zone_chars_for,
)
from jshi.memory.traces import JsonlRecallTraceStore, RecallTrace
from jshi.tool import (
    StubEngine,
    ToolModule,
    ToolRunner,
    ToolService,
)
from jshi.tool.hang import HangStore

from .domain import (
    ALLOWED_EPISTEMIC_TRANSITIONS,
    Activity,
    ActivityKind,
    ActivityStatus,
    CognitiveContent,
    CognitiveKind,
    EpistemicStatus,
    EvidenceKind,
    HistoryKind,
    HistoryRecord,
    PersonalItem,
    PersonalKind,
    PersonalStatus,
    StateTransition,
    utc_now,
)
from .repository import SubjectRepository
from .turn import (ActivityTiming, StepClock, Turn, SubjectTurnMixin, verbal_text, should_trigger_embodied,
                   _speaker_object_mapping, _mentioned_with_speaker)
from .turn_prompt import TurnPromptMixin
from .scene_writing import SceneWritingMixin, _plain_turn_input, _scene_input, _scene_turn

if TYPE_CHECKING:
    from jshi.personalworld import PersonalWorldPort


logger = logging.getLogger(__name__)



def should_emit_language_action(plan: ResponsePlan) -> bool:
    """对外说话才落 language_action。think/ignore/wait 不说话。"""
    return bool(plan.verbal_text())






@dataclass(frozen=True)
class AssembledCurrentState:
    """Pre-model working set. Never invents subject-facing open matter."""

    input_text: str
    subject_state: SubjectState
    personal_items: tuple[PersonalItem, ...]
    context_view: ContextViewState
    active_segment_ids: tuple[str, ...]
    recalled: tuple[RecalledFragment, ...]
    fragments: tuple[AssemblyFragment, ...] = ()
    source_report: tuple[SourceLoadReport, ...] = ()
    speaker: AssemblySpeaker | None = None
    tool_input: str = ""
    tool_hot_state: str = ""
    stimulus: str = STIMULUS_SPEECH
    cognition_mode: str = "conversation"
    wake_context: str = ""
    transport_context: str = ""
    audio_delivery: bool = False
    input_review_text: str = ""
    object_codes: tuple[tuple[str, str], ...] = ()
    tool_codes: tuple[tuple[str, str], ...] = ()
    work_codes: tuple[tuple[str, str], ...] = ()
    processing_modes: tuple[str, ...] = ("interaction",)
    input_items: tuple[Mapping[str, object], ...] = ()
    input_parts: tuple[Mapping[str, object], ...] = ()
    pending_write_text: str = ""
    pending_write_ids: tuple[str, ...] = ()
    pending_write_blocks: tuple[str, ...] = ()
    pending_write_block_times: tuple[str, ...] = ()
    pending_through_sequence: int = 0
    prompt_level: int = 1
    recall_memory: bool = True
    main_image: str = "omit"
    media_context: str = ""
    media_source_ids: tuple[str, ...] = ()
    force_image_review: bool = False
    prompt_modules: tuple[str, ...] = ()
    interaction_scene: str = ""
    visual_snapshot: Mapping | None = None
    recall_batch: RecallCandidateBatch | None = None
    preparation_context: str = ''
    light_finalize: bool = False
    on_reconsider: Callable | None = None
    screen_avatar: bool = False
    visual_material_note: str = ""
    source_session_id: str = ""
    current_place_note: str = ""
    situation_snapshot: Mapping | None = None
    question_snapshot: Mapping | None = None
    tool_versions: tuple[tuple[str, int], ...] = ()  # Receipt metadata only, never sent to the model.


@dataclass(frozen=True)
class SubjectPreview:
    """preview-state 输出：对象解析 + 活跃区装载 + 组装快照（只读，不落库）。"""

    speaker: SpeakerCandidate
    context_view: ContextViewState
    assembled: AssembledCurrentState




@dataclass(frozen=True)
class SubjectActivityResult:
    activity: Activity
    perception: CognitiveContent
    response_plan: ResponsePlan
    action_text: str
    current_state: AssembledCurrentState
    speaker: SpeakerCandidate = field(
        default_factory=lambda: SpeakerCandidate(subject_id="", actor_object_id="")
    )
    timing: ActivityTiming | None = None
    selected_tool_ids: tuple[str, ...] = ()


def _recall_context_projection(view: ContextViewState) -> ContextViewState:
    """Legacy excerpt footers are budgeted separately; never mutate the ledger."""
    suffix = '\n'.join(f'[回忆 {ref}] {text}' for ref, text in view.recall_excerpts if text)
    if suffix and view.context_text.endswith(suffix):
        return replace(view, context_text=view.context_text[:-len(suffix)].rstrip())
    return view


@dataclass
class CognitionMedia:
    photo_refs: dict
    media_context: str
    media_tokens: tuple
    media_references: tuple
    delivered_overviews: list
    delivered_recent: list
    focus_frames: dict
    video_window: object = None
    pictures: dict = field(default_factory=dict)

    def record_attempt(self, store, current, activity_id, attempt, request, status):
        """Attach receipts to individual attempts, even if a later call fails or drops the pixels."""
        if not self.pictures:
            return
        try:
            record = getattr(store, 'record_cognition_images', None)
            if callable(record):
                from jshi.vision.main_media import sent_pictures
                pictures = list(sent_pictures(request.input_parts, self.pictures))
                if pictures:
                    record(current.subject_state.subject_id, current.media_source_ids,
                           activity_id, attempt, pictures, status=status)
        except Exception:
            # Keep the original model outcome (including its exception) authoritative.
            logger.exception('Could not record cognition images for attempt %s', attempt)


class SubjectProcess(SceneWritingMixin, TurnPromptMixin, SubjectTurnMixin):
    """最小主体循环：识别→落位→读取上一活跃区→组装→活动→认知（一次）→行动→按方案编活跃区→收尾。

    各系统可独立替换为真实实现，不改主流程顺序。
    """

    def __init__(
        self,
        repository: SubjectRepository,
        identities: IdentityRepository,
        cognition: ModelPort,
        memory: MemoryPort | None = None,
        personal_world: PersonalWorldPort | None = None,
        recognition: ObjectRecognitionPort | None = None,
        attribution: object | None = None,  # 已废弃：仅保留位置兼容，主流程不再使用
        active_zone: ActiveZonePort | None = None,
        intent: IntentPort | None = None,
        feedback: ResultFeedbackPort | None = None,
        governance: ContinuityCheckPort | None = None,
        chance: ChancePort | None = None,
        reflection: ReflectionPort | None = None,
        assembler: CurrentStateAssembler | None = None,
        recall_evaluator: RecallEvaluatorPort | None = None,
        activity_ledger: ExperienceLedgerPort | None = None,
        object_system: ObjectSystemPort | None = None,
        prompt_rules: PromptRuleStore | None = None,
        recall_strategy: RecallStrategyStore | None = None,
        effectiveness: EffectivenessPort | None = None,
        style_packs: StylePackStore | None = None,
        recall_traces: JsonlRecallTraceStore | None = None,
        zone_store: ZoneStore | None = None,
        write_zone: ModelPort | None = None,
        hang_store: HangStore | None = None,
        tool_runner: ToolRunner | None = None,
        tool_service: ToolService | None = None,
        introspection_model: ModelPort | None = None,
        long_term_experience: LongTermExperiencePort | None = None,
        person_review_model: ModelPort | None = None,
        vision=None,
        reflection_result_evaluator=None,
        discovery_assistant=None,
    ) -> None:
        self.repository = repository
        from jshi.situation import SituationStore
        self.situation = SituationStore(repository.path)
        self.field_writers = self.situation.writers
        from jshi.situation.questions import QuestionLedger
        self.situation_questions = QuestionLedger(repository.path)
        self.vision = vision
        from jshi.vision.main_media import MainImageGate
        from uuid import uuid4
        self._main_images = MainImageGate()
        self._media_context = uuid4().hex
        self.profiles = ObjectProfileRepository(repository.path)
        self.situation.profiles = self.profiles
        if vision is not None and hasattr(vision,'on_field_material'):
            from jshi.situation.field import record_observation
            self.visual_field_session = lambda at: self._media_context
            if getattr(vision, 'room_review', None) or (getattr(getattr(vision, 'config', None), 'cloud_enabled', False) and hasattr(getattr(vision, 'model', None), 'background_json')):
                from jshi.situation.environment import EnvironmentField
                def slow_review(subject, instruction, *, material, response_schema):
                    import json
                    from jshi.core.contracts import SubjectState
                    from jshi.models import ModelRequest
                    from jshi.skill.base import parse_json_object
                    body = json.dumps(material,ensure_ascii=False,separators=(',',':'))
                    request = ModelRequest(purpose='field_dispute_review',input_text=body,persona_user_text=body,
                        system_extra=instruction + '\n输出格式：' + json.dumps(response_schema['schema'],ensure_ascii=False,separators=(',',':')),
                        subject_state=SubjectState(subject,'',''),
                        json_output=True,output_schema=response_schema['schema'])
                    return parse_json_object(cognition.generate(request).text)
                def _compact_schema_text(schema):
                    """Losslessly deduplicate repeated E1..En anyOf branches via $defs so cloud prompts stay ~2-4k tokens."""
                    raw = json.dumps(schema, ensure_ascii=False, separators=(',', ':'))
                    if len(raw) <= 3500:
                        return raw
                    props = schema.get('properties') or {}
                    keys = [k for k in props if k != '地点指认']
                    if not keys:
                        return raw
                    sample = props[keys[0]]
                    branches = ((sample.get('items') or {}).get('anyOf') if isinstance(sample, dict) else None)
                    if not isinstance(branches, list) or len(branches) < 2:
                        return raw
                    # Factor when all keys share identical anyOf branches (experience_schema) or
                    # identical branches[:-1] with a per-key skip branch (field_schema).
                    all_identical = all(
                        isinstance(props[k], dict)
                        and isinstance((props[k].get('items') or {}).get('anyOf'), list)
                        and props[k]['items']['anyOf'] == branches
                        for k in keys[1:]
                    )
                    shared = branches if all_identical else branches[:-1]
                    if not all_identical and not all(
                        isinstance(props[k], dict)
                        and isinstance((props[k].get('items') or {}).get('anyOf'), list)
                        and props[k]['items']['anyOf'][:-1] == shared
                        for k in keys[1:]
                    ):
                        return raw
                    defs = {}
                    # Factor repeated large field specs across branches losslessly.
                    factored_shared = []
                    for branch in shared:
                        bp = dict(branch.get('properties') or {})
                        for fname, def_name in (
                            ('依据', 'evidence'), ('关联经过', 'event_refs'), ('接续前段', 'predecessors'),
                            ('档案', 'owners'), ('上级', 'parents'), ('替换地点', 'places'),
                            ('目标', 'targets'), ('类别', 'kinds'),
                        ):
                            if fname in bp:
                                spec = bp[fname]
                                if def_name not in defs:
                                    defs[def_name] = spec
                                if defs[def_name] == spec:
                                    bp[fname] = {'$ref': f'#/$defs/{def_name}'}
                        factored_shared.append({**branch, 'properties': bp})
                    defs['action'] = {'anyOf': factored_shared}
                    compact_props = {}
                    for k in keys:
                        spec = props[k]
                        if all_identical:
                            item_spec = {'$ref': '#/$defs/action'}
                        else:
                            skip_branch = spec['items']['anyOf'][-1]
                            item_spec = {'anyOf': [{'$ref': '#/$defs/action'}, skip_branch]}
                        compact_props[k] = {
                            'type': 'array',
                            'minItems': spec.get('minItems', 1),
                            'maxItems': spec.get('maxItems', 8),
                            'items': item_spec,
                        }
                    if '地点指认' in props:
                        compact_props = {'地点指认':props['地点指认'], **compact_props}
                    compact = {
                        'type': 'object',
                        '$defs': defs,
                        'properties': compact_props,
                        'required': schema.get('required', keys),
                        'additionalProperties': False,
                    }
                    return json.dumps(compact, ensure_ascii=False, separators=(',', ':'))

                from jshi.models.call_log import field_trace
                archive_workers = getattr(vision.model, 'archive_workers', {})

                def field_ask(instruction, *, material, response_schema, images=()):
                    with field_trace(schema=(response_schema or {}).get('name', ''), budget_review='字数复核' in material):
                        return run_field_request(instruction, material, response_schema, images)

                def run_field_request(instruction, material, response_schema, images):
                    worker = archive_workers.get('image' if images else 'text')
                    if worker is not None:
                        return worker.background_json(instruction, material=material,
                                                      response_schema=response_schema, images=images)
                    # Pure-text field organization (P10-29.0) runs on the configured online model
                    # with thinking disabled (effort='off') to free the local MLX GPU for vision;
                    # A failed online batch is retried by its durable inbox. Do not
                    # hand an expired request to the local camera's inference queue.
                    if not images and response_schema:
                        from jshi.models.routing import ProviderFailure, ProviderModel
                        online = online_text_models()
                        if online:
                            import json
                            from jshi.core.contracts import SubjectState
                            from jshi.models import ModelRequest
                            from jshi.simplified import LANGUAGE_RULE, simplify_data
                            from jshi.skill.base import parse_json_object
                            from jshi.models.schema_check import validate
                            from jshi.situation.field_protocol import coerce_to_schema, visual_enum_hint
                            body = json.dumps(material, ensure_ascii=False, separators=(',', ':'))
                            schema = response_schema['schema']
                            schema_name = response_schema.get('name', '')
                            if schema_name == 'environment_visual_facts':
                                schema_guide = (
                                    '顶层必须包含全部栏目键，无新增或无变化的栏目必须填 []（空数组），严禁填“不写”对象；'
                                    '每条元素必须按Schema填齐全部required字段（可留空的字段填""或[]，勿填null）且不增多余字段：\n'
                                )
                            elif schema_name == 'environment_field':
                                schema_guide = (
                                    '每个顶层键(required)都必须输出非空数组(1-8条)；不写该条时输出[{"操作":"不写","依据":["本条键名"]}]；'
                                    '写入动作必须填齐该分支required全部字段且不增多余字段，非人物现况/关系类别的细项必须为{}：\n'
                                )
                            else:
                                schema_guide = '严格按以下 JSON Schema 填齐全部 required 字段且不增多余字段，数组无内容时填 []：\n'
                            if schema_name == 'environment_field' and '地点指认' in schema.get('properties', {}):
                                schema_guide = (
                                    '先按各发言E号填写地点指认对象。普通材料E号每项至少1条操作，不超过各自数组上限，'
                                    '不写时输出[{"操作":"不写","依据":["本条键名"]}]。按各自分支填写全部必填项，不增多余字段。\n'
                                )
                            sys_text = (
                                instruction + '\n' + LANGUAGE_RULE
                                + '\n只输出符合以下 JSON Schema 的单个 JSON 对象，不要输出任何额外解释。'
                                + schema_guide
                                + _compact_schema_text(schema)
                            )
                            req = ModelRequest(purpose='field_organizer', input_text=body, persona_user_text=body,
                                               system_extra=sys_text, subject_state=SubjectState('', '', ''),
                                               json_output=True, output_schema=schema)
                            deadline = time.monotonic() + 9.0
                            for base_model in online:
                                proto = (base_model.service or {}).get('protocol')
                                fast_effort = (('low' if base_model.name == 'gemini-3.8-flash' else 'minimal')
                                               if proto == 'gemini' and base_model.name.startswith('gemini-3') else 'off')
                                cur_req = req
                                for attempt in range(2):
                                    remaining = deadline - time.monotonic()
                                    if remaining <= 0:
                                        raise TimeoutError('环境场在线整理已超过本轮时限')
                                    worker = ProviderModel(base_model.service, base_model.name, fast_effort,
                                                           max_tokens=3000, timeout=min(base_model.timeout, remaining),
                                                           route='field_organizer')
                                    try:
                                        with field_trace(schema_retry=attempt > 0):
                                            generated = worker.generate(cur_req)
                                        raw_text = generated.text
                                    except (ProviderFailure, OSError, RuntimeError):
                                        if base_model is online[-1]:
                                            raise
                                        break
                                    if (getattr(generated, 'metadata', None) or {}).get('finish_reason') in ('length', 'MAX_TOKENS'):
                                        # Never accept a repaired prefix as a completed batch.
                                        from jshi.skill.base import SkillError
                                        raise SkillError('环境场输出达到长度上限，未提交截断结果')
                                    parsed = None
                                    try:
                                        parsed = coerce_to_schema(
                                            simplify_data(parse_json_object(raw_text)),
                                            schema, schema_name=schema_name,
                                        )
                                        validate(parsed, schema)
                                        return parsed
                                    except ValueError as exc:
                                        if attempt == 0:
                                            if schema_name == 'environment_visual_facts':
                                                field_hint = visual_enum_hint(parsed, schema) if str(exc) == 'schema_enum' else ''
                                                hint = (
                                                    f'\n\n【上一次输出未通过严格Schema校验：{exc}】{field_hint}'
                                                    f'请严格核对：1)顶层必须包含全部键{list((schema.get("properties") or {}).keys())}，无内容填[]（不要填不写对象）；'
                                                    '2)每条必须填齐required全部字段且不要多余字段，缺口/位置/活动无内容填""，关联经过无内容填[]。请直接重新输出合法JSON。'
                                                )
                                            elif schema_name == 'environment_field':
                                                hint = (
                                                    f'\n\n【上一次输出未通过严格Schema校验：{exc}】'
                                                    f'请严格核对：1)顶层必须包含全部键{list((schema.get("properties") or {}).keys())}且每个普通E号至少1条操作，不超过各自数组上限；地点指认若有此键，逐句填写对象；'
                                                    '2)不写只填{"操作":"不写","依据":["该E号"]}；'
                                                    '3)操作=新增时目标只能为"新"，操作=补充/修正/刷新/撤回/已解决时目标只能为对应类别的已有F/Q代号；'
                                                    '4)必须填齐分支所有required字段且无多余字段。请直接重新输出合法JSON。'
                                                )
                                            else:
                                                hint = (
                                                    f'\n\n【上一次输出未通过严格Schema校验：{exc}】'
                                                    '请严格按JSON Schema核对全部required键、数组类型和枚举值，直接重新输出合法JSON。'
                                                )
                                            cur_req = ModelRequest(
                                                purpose='field_organizer', input_text=body, persona_user_text=body,
                                                system_extra=sys_text + hint, subject_state=SubjectState('', '', ''),
                                                json_output=True, output_schema=schema,
                                            )
                                            continue
                                        # Validation failure on online model must not slam local MLX GPU.
                                        raise
                    return vision.model.background_json(instruction, material=material,
                                                        response_schema=response_schema, images=images)

                field_ask._local_mlx = 'text' in archive_workers or bool(
                    getattr(getattr(vision.model, 'config', None), 'local_mlx', False))

                def online_text_models():
                    from jshi.models.routing import ProviderModel, RoutedModel
                    routed = getattr(getattr(cognition, '_skill', None), '_model', None)
                    chain = routed._snapshot() if isinstance(routed, RoutedModel) else ()
                    return [m for m in chain if isinstance(m, ProviderModel)
                            and (m.service or {}).get('protocol') != 'mlx']

                # Model settings can replace the chain after the camera starts.
                field_ask._local_archive_text = lambda: 'text' in archive_workers or (
                    field_ask._local_mlx and not online_text_models())

                def bind_identified_face(person_subject, frame, face, object_id):
                    vision.associate_face(
                        person_subject, frame, face, object_id,
                        basis='field_identity_confirmation', reason='环境场身份认定',
                    )

                vision.field_organizer = EnvironmentField(self.situation, field_ask, slow_review,
                                                         original=vision.store.field_original, on_error=vision.store.error,
                                                         trajectory_reader=getattr(vision, 'read_person_trajectory', None),
                                                         session_for_time=lambda at:self.visual_field_session(at),
                                                         profile_repo=self.profiles, bind_face=bind_identified_face)
                if vision.brief_worker:
                    vision.brief_worker.field_summary = vision.field_organizer.vision_summary
            def record_field(subject, frame, at, source, material, *, place=''):
                if getattr(vision, 'field_organizer', None):
                    if source in ('慢看','固定场景'):
                        from jshi.vision.scene import place_name
                        material = {**material,'room_anchor':bool(place),'place':place,
                                    'place_name':material.get('place_name') or place_name(place)}
                    vision.field_organizer.submit(subject,self.visual_field_session(at),source,frame,at,material)
                else:
                    record_observation(self.situation,self.situation_questions,subject,self.visual_field_session(at),
                                       source,frame,at,material,place=place)
            vision.on_field_material = record_field
        self.identities = identities
        self.cognition = cognition
        self.person_review_model = person_review_model or (cognition if hasattr(cognition, '_skill') else None)
        # 写场（②）独立端口：注入时走两调用；未注入退回单调用（保旧契约可跑）。
        self.write_zone = write_zone
        self._write_lock = threading.RLock()
        self._deferred_write = None
        self._scene_writer_lock = threading.Lock()
        self._write_payloads = {}
        self._latest_write_payloads = {}
        self._scene_wakeup = threading.Event()
        self._scene_subjects = set()
        self._scene_thread = None
        self._unknown_inputs = None
        from .pending_scene import PendingScene
        self.pending_scene = PendingScene(repository.path.parent / "pending_scene.json")
        self._voice_party_ids: tuple[str, ...] = ()
        self._code_restore: Callable[[str], str] | None = None
        data_dir = repository.path.parent
        self.step_inputs = StepInputStore(data_dir / "step_inputs.jsonl")
        self._timings_path = data_dir / "activity_timings.jsonl"
        self._write_timings_path = data_dir / "write_timings.jsonl"
        self._write_timing_lock = threading.Lock()
        if tool_service is not None:
            self.tool_service = tool_service
        else:
            store = hang_store or HangStore(data_dir / "hang.jsonl")
            runner = tool_runner or ToolRunner(ToolModule(StubEngine()), store)
            self.tool_service = ToolService(
                hang_store=store,
                runner=runner,
                intake_path=data_dir / "tool.jsonl",
            )
        self.hang_store = self.tool_service.hang_store
        self.tool_runner = self.tool_service.runner
        self.last_activity_timing: ActivityTiming | None = None
        self.last_model_response = None
        self.last_write_response = None
        self.last_boot: str = "否"
        self.last_memory_control = None
        # 本轮组装真正装上的记挂 id（写场后回写用），每轮重置。
        self._turn_tool_ids: tuple[str, ...] = ()
        self._segment_short_map: dict[str, str] = {}
        self._memory_short_map: dict[str, str] = {}
        self.memory = memory or MemoryShell(InProcessMemoryBackend(repository))
        self.long_term_experience = long_term_experience
        from jshi.recognition.acquaintance import acquaintance_store
        links=acquaintance_store(self)
        self.memory.person_links=links
        if self.long_term_experience is not None:
            self.long_term_experience.person_links=links
        self.tool_service.hang_store.person_links=links
        self.tool_service.intake_store.person_links=links
        def work_owner(row):
            tasks=[self.tool_service.hang_store.get(t) for t in row['tasks'].values()]
            if not tasks or any(t is None for t in tasks): return row['object_id']
            owners={t.object_id for t in tasks}
            return next(iter(owners)) if len(owners)==1 else row['object_id']
        self.tool_service.work_index.person_owner=work_owner


        self.recall_coordinator = RecallCoordinator(repository, self.memory)
        self.recall_evaluator = recall_evaluator or RuleBasedRecallEvaluator()
        self.activity_ledger = activity_ledger or InProcessExperienceLedger()
        self.prompt_rules = prompt_rules
        self.activity_close = InProcessActivityClose(repository)
        self.response_mark = InProcessResponseMark(repository)
        self.action_router = InProcessActionRouter(
            repository,
            PlaceholderRobotAction(),
            PlaceholderSpeech(),
        )
        self.evaluation = InProcessEvaluationSystem()
        from jshi.memorycontrol.filter import SessionFilter
        self.memory_control = InProcessMemoryControl(
            self.activity_ledger,
            self.memory,
            subject_name=self._subject_display_name,
            session_filter=SessionFilter(),
        )
        from jshi.reflection.memory_store import ReflectionMemoryStore
        self.reflection_memory = ReflectionMemoryStore(data_dir / 'reflection_memory.sqlite3')
        self.reflection_memory.situation = self.situation
        self.reflection_memory.experience_process = self
        self.situation.place_experiences = self.reflection_memory
        if personal_world is None:
            from jshi.personalworld import InProcessPersonalWorld

            personal_world = InProcessPersonalWorld(repository, reflection_store=self.reflection_memory)
        self.personal_world = personal_world
        self.values = getattr(personal_world, "values", None)
        self.situation.bound_face_owners = getattr(getattr(vision, 'faces', None), 'bound_objects', None)
        self.situation.active_place_sources = getattr(getattr(vision, 'store', None), 'active_place_sources', None)
        self.object_system = object_system or InProcessObjectSystem(self.profiles)
        self.recognition = recognition or ProfileObjectRecognition(
            self.profiles, memory_matcher=self._match_object_by_memory
        )
        self.active_zone = active_zone or InProcessActiveZone(self.activity_ledger)
        self.intent = intent or PlaceholderIntent()
        self.feedback = feedback or PlaceholderResultFeedback()
        self.governance = governance or PlaceholderContinuityCheck()
        self.chance = chance or PlaceholderChance()
        self.assembler = assembler or CurrentStateAssembler(
            sources=(
                IdentitySource(self.identities),
                ObjectSource(),
                ActivityWindowSource(),
                PersonalWorldSource(self.personal_world),
                PersonExperienceSource(self.long_term_experience, reflection_store=self.reflection_memory),
                PersonPortraitSource(self.memory),
                MemorySource(
                    repository, memory=self.memory, profiles=self.profiles
                ),
                ManualInputSource(data_dir / "unknown_inputs.sqlite3", links_path=repository.path),
                ToolSource(self.tool_service),
            ),
            chance=self.chance,
        )
        self.recall_strategy = recall_strategy or RecallStrategyStore()
        self.effectiveness = effectiveness or InProcessEffectiveness(
            strategy=self.recall_strategy
        )
        self.style_packs = style_packs or StylePackStore()
        self.recall_traces = recall_traces or JsonlRecallTraceStore()
        self.zone_store = zone_store or ZoneStore()
        self._bind_tool_scene_loader()
        from jshi.reflection.result_evaluation import ReflectionResultEvaluator
        self.reflection_result_evaluator = (ReflectionResultEvaluator() if reflection_result_evaluator is None
                                            else reflection_result_evaluator)
        self.reflection: ReflectionPort = reflection or InProcessReflection(
            self, model=introspection_model or cognition
        )
        from jshi.reflection.executor import ReflectionExecutor
        from jshi.memory.working_set import RecallWorkingSetStore
        from jshi.memory.recall_flow import RecallFlow
        self.recall_flow = RecallFlow(self.memory, self.reflection_memory,
                                     RecallWorkingSetStore(self.reflection_memory))
        for source in self.assembler.sources:
            if isinstance(source, MemorySource):
                source.recall_flow = self.recall_flow
        if isinstance(self.memory, MemoryShell):
            self.memory.reflection_store = self.reflection_memory
            self.memory.situation = self.situation
        self.reflection_executor = ReflectionExecutor(
            self, self.reflection, self.reflection_memory, introspection_model or cognition,
            discovery_assistant=discovery_assistant)
        listen = getattr(self.hang_store, "add_result_listener", None)
        if callable(listen) and self.reflection_executor.inner.supported:
            listen(self.reflection_executor.inner.note_tool_result)
        self.sayhello = None
        repo_path = getattr(self.repository, "path", None)
        if repo_path is not None:
            try:
                import os
                from jshi.sayhello import SayHelloCoordinator
                shadow = os.getenv("JSHI_SAYHELLO_SHADOW", "0").strip().lower() in ("1", "true", "yes")
                self.sayhello = SayHelloCoordinator(repo_path, shadow_mode=shadow)
            except Exception:
                self.sayhello = None
        if self.sayhello is not None:
            if self.vision is not None and getattr(self.vision, "sayhello", None) is None:
                self.vision.sayhello = self.sayhello
            organizer = getattr(self.vision, "field_organizer", None) if self.vision is not None else None
            if organizer is not None and getattr(organizer, "sayhello", None) is None:
                organizer.sayhello = self.sayhello
            if callable(listen):
                listen(self.sayhello.note_tool_result)

    # ------------------------------------------------------------------
    # 阶段②/③ 前置：活跃区装载与单一路径组装
    # ------------------------------------------------------------------

    def assemble_current_state(
        self,
        subject_id: str,
        input_text: str,
        view: ContextViewState | None = None,
        *,
        speaker: SpeakerCandidate | None = None,
        object_id: str | None = None,
        stimulus: str = STIMULUS_SPEECH,
        prompt_profile=None,
        recall_request: RecallRequestContext | None = None,
        recall_prefetch=None,
        consume_gap: bool = False,
        clock: StepClock | None = None,
        tool_event_ids: Sequence[str] = (),
    ) -> AssembledCurrentState:
        """单一路径组装（只读已有记录）：
        委托组装器收集各装载源，源内去重、生成快照与报告；
        不调用模型、不写长期记录、不再解析对象。
        """
        mark = clock.sub if clock is not None else (lambda name: None)
        view = view or self.active_zone.load(subject_id)
        if recall_request is not None and recall_request.mode == 2:
            view = _recall_context_projection(view)
        from jshi.core.prompt_profile import PromptProfile
        profile = prompt_profile or PromptProfile()
        assembly_speaker = self._assembly_speaker(speaker, object_id)
        strategy = self.recall_strategy.get(subject_id)
        gap = (self.effectiveness.pending_gap_query(subject_id) or "").strip()
        mark("③召回策略与缺口")
        # 【工具相关】每次组装只选一次：ToolSource 的报告与送进 05 的是同一份。
        speaker_oid = (
            assembly_speaker.object_id if assembly_speaker is not None else ""
        )
        tool_entries: tuple[Mapping[str, object], ...] = ()
        tool_versions = ()
        if speaker_oid and profile.includes("tool"):
            from jshi.sayhello import SayHelloCoordinator
            # The selected task ids and their versions must come from the same read.
            # A result arriving during generation belongs to a later delivery.
            store = self.tool_service.hang_store
            with store.read_snapshot(subject_id):
                tool_entries = self.tool_service.list_tool_related_entries(
                    subject_id, speaker_oid, query=input_text, **({'required_ids': tool_event_ids} if tool_event_ids else {})
                )
                tool_versions = tuple(
                    (str(entry["id"]), SayHelloCoordinator.tool_result_version(store.get(str(entry["id"]))))
                    for entry in tool_entries
                )
        mark("③工具相关")
        ctx = AssemblyContext(
            subject_id=subject_id,
            input_text=input_text,
            speaker=assembly_speaker,
            context_view=view,
            recall_level=strategy.default_level,
            recall_limit=strategy.limit,
            extra_queries=(gap,) if gap and profile.recall_memory else (),
            tool_entries=tool_entries,
            recall_enabled=profile.recall_memory,
            portrait_budget_chars={1:800, 2:400, 3:200}[profile.level],
            recall_request=recall_request,
            recall_prefetch=recall_prefetch,
        )
        working_set = self.assembler.assemble(ctx)
        mark("③装载源")
        batch = working_set.recall_batch
        gap_executed = (any(q['query'] == gap and q['status'] in {'completed', 'empty'} for q in batch.query_runs)
                        if batch is not None else not any(r.source == 'memory' and r.error for r in working_set.report))
        if consume_gap and gap and profile.recall_memory and gap_executed:
            self.effectiveness.consume_gap(subject_id)
        from jshi.tool.service import format_tool_related

        self._turn_tool_ids = tuple(str(item["id"]) for item in tool_entries)
        tool_codes = tuple((f"T{i}", str(item["id"])) for i, item in enumerate(tool_entries, 1))
        work_ids = tuple(dict.fromkeys(wid for item in tool_entries for wid in item.get('work_ids', ())))
        work_codes = tuple((f'W{i}', wid) for i, wid in enumerate(work_ids, 1))
        tool_related = format_tool_related(tool_entries, task_codes={oid:code for code,oid in tool_codes},
                                          work_codes={wid:code for code,wid in work_codes})
        return AssembledCurrentState(
            input_text=input_text,
            speaker=working_set.speaker,
            subject_state=working_set.subject_state,
            personal_items=tuple(working_set.personal_items),
            context_view=view,
            active_segment_ids=tuple(view.segment_refs),
            recalled=(),
            fragments=working_set.fragments,
            recall_batch=batch,
            source_report=working_set.report,
            # 主路径只呈现【工具相关】；裸 tool_input / 热状态标题不再分两路贴。
            tool_input=tool_related,
            tool_codes=tool_codes,
            tool_versions=tool_versions,
            work_codes=work_codes,
            tool_hot_state="",
            prompt_level=profile.level,
            recall_memory=profile.recall_memory,
            main_image=profile.main_image,
            stimulus=stimulus if stimulus == STIMULUS_IDLE else STIMULUS_SPEECH,
        )

    def preview_state(
        self,
        subject_id: str,
        input_text: str,
        *,
        object_ref: str | None = None,
        channel: str | None = None,
        carriers: tuple[CarrierEntry, ...] = (),
    ) -> SubjectPreview:
        """预览进模型前的当前状态（只读，不落库、不调用模型）。"""
        self._require_object_source(object_ref, channel, carriers)
        speaker = self.recognition.resolve(
            subject_id, input_text, object_ref, channel, carriers
        )
        view = self.active_zone.load(subject_id)
        assembled = self.assemble_current_state(
            subject_id, input_text, view, speaker=speaker
        )
        return SubjectPreview(speaker=speaker, context_view=view, assembled=assembled)

    # ------------------------------------------------------------------
    # 外部活动主流程
    # ------------------------------------------------------------------

    def experience_tool_results(self, subject_id: str, object_id: str, task_ids: Sequence[str],
                                *, envelope: InputEnvelope | None = None, delivery_context: str = '', **kwargs):
        """Internal trigger: the recipient is not a newly observed speaker."""
        from jshi.core.envelope import SpeakerEvidence
        from jshi.core.envelope_sources import DEFAULT_TOOL_NOTE, tool_envelope
        profile = self.profiles.get(object_id)
        if profile is None:
            raise ValueError('tool recipient no longer exists')
        for task_id in task_ids:
            record = self.tool_service.hang_store.get(task_id) or self.tool_service.intake_store.get(task_id)
            if record is None or record.subject_id != subject_id or record.object_id != object_id:
                raise ValueError('tool event owner mismatch')
            if not self.tool_service.notice_available(task_id):
                raise ValueError('tool event no longer available')
        if not task_ids:
            raise ValueError('tool event requires result references')
        from jshi.tool.service import HOT_STATE_CAP
        if len(task_ids) > HOT_STATE_CAP:
            raise ValueError('too many tool event results')
        if envelope is None:
            recipient = SpeakerEvidence('tool-recipient', object_id, profile.label, 'recognized', 'tool_recipient')
            envelope = tool_envelope('tool-events', recipient, note=DEFAULT_TOOL_NOTE,
                                     delivery_context=delivery_context)
        if envelope.source != 'tool_event' or envelope.speaker.object_id != object_id:
            raise ValueError('invalid internal tool envelope')
        self.tool_service.work_index.attempt_notices(task_ids)
        from .cancellation import TurnCancelled
        try:
            result = self.experience(subject_id, envelope.text, envelope=envelope,
                                     _tool_event_ids=tuple(task_ids), **kwargs)
        except TurnCancelled:
            self.tool_service.work_index.retry_interrupted_notices(task_ids)
            raise
        # Interactive clients acknowledge the actual evidence once displayed/played.
        if not envelope.voice_delivery and envelope.session_id != 'web-initiative':
            self.tool_service.work_index.acknowledge_notices(task_ids)
        return result

    @serialized
    def experience(
        self,
        subject_id: str,
        text: str,
        *,
        object_ref: str | None = None,
        channel: str | None = None,
        carriers: tuple[CarrierEntry, ...] = (),
        objects: Mapping[str, str] | None = None,
        on_reply: Callable[[str], None] | None = None,
        stimulus: str = STIMULUS_SPEECH,
        envelope: InputEnvelope | None = None,
        resolved_speaker: SpeakerCandidate | None = None,
        on_verbal: Callable[[str], None] | None = None,
        on_voice_plan: Callable[[ResponsePlan], None] | None = None,
        on_phase: Callable[[str], None] | None = None,
        defer_write: bool = False,
        code_restore: Callable[[str], str] | None = None,
        action_allowed: Callable[[], bool] | None = None,
        on_conversation_review: Callable | None = None,
        object_codes: Mapping[str, str] | None = None,
        processing_modes: Sequence[str] = ("interaction",),
        visual_snapshot=None,
        preparation_context: str = '',
        light_finalize: bool = False,
        cognition_mode: str = "conversation",
        wake_context: str = "",
        _tool_event_ids: Sequence[str] = (),
    ) -> SubjectActivityResult:
        turn = Turn(
            subject_id=subject_id, text=text, object_ref=object_ref, channel=channel, carriers=carriers,
            objects=objects, on_reply=on_reply, stimulus=stimulus, envelope=envelope,
            resolved_speaker=resolved_speaker, on_verbal=on_verbal, on_voice_plan=on_voice_plan,
            on_phase=on_phase, defer_write=defer_write, code_restore=code_restore,
            action_allowed=action_allowed, on_conversation_review=on_conversation_review,
            object_codes=object_codes, processing_modes=processing_modes, visual_snapshot=visual_snapshot,
            preparation_context=preparation_context, light_finalize=light_finalize,
            cognition_mode=cognition_mode, wake_context=wake_context, _tool_event_ids=_tool_event_ids,
        )
        stage = "open"
        try:
            self._turn_open(turn)
            stage = "gather"
            self._turn_gather(turn)
            stage = "think"
            self._turn_think(turn)
            stage = "deliver"
            self._turn_deliver(turn)
            stage = "close"
            return self._turn_close(turn)
        except Exception as exc:
            if hasattr(turn, "activity"):
                try:
                    self._mark_activity_interrupted(turn.activity.id, failure={
                        "stage": stage, "error_type": type(exc).__name__,
                        "verbal_callback_started": turn.verbal_delivered,
                        "action_id": getattr(turn, "action_id", None),
                    })
                except Exception:
                    logging.getLogger(__name__).exception("活动异常收尾失败 %s", turn.activity.id)
            raise

    def _turn_close(self, turn: Turn):
        subject_id = turn.subject_id
        clock = turn.clock
        envelope = turn.envelope
        activity = turn.activity
        close_result = self.activity_close.close(
            subject_id,
            activity.id,
            final_response_statuses=turn.final_statuses,
            action_id=turn.action_id,
            reason=(
                "external_activity_finished_after_action"
                if turn.spoke
                else f"external_activity_finished_mode_{turn.response.response_plan.mode}"
            ),
        )
        completed = self.repository.get_activity(close_result.activity_id)
        clock.mark("⑦收尾")
        try:
            if not self.reflection_executor.schedule_ratings(subject_id):
                self.effectiveness.run_due(subject_id)
        except Exception:
            logger.exception("effectiveness run_due failed")
        if close_result.handoff_to_memory_control:
            memory_result = self.memory_control.run_async(subject_id)
            self.last_memory_control = memory_result
            self.evaluation.emit(
                EvaluationEvent(
                    event_id=f"eval-memory-{activity.id}",
                    subject_id=subject_id,
                    activity_id=activity.id,
                    event_type="memory_control_attempted",
                    payload={
                        "status": memory_result.status,
                        "ingest_id": memory_result.ingest_id,
                        "error": memory_result.error,
                    },
                    source_ids=(activity.id,),
                )
            )
        clock.mark("30投递")
        findings = self.governance.check(subject_id, completed, turn.fact, None)
        if findings:
            self.repository.add_history(
                HistoryRecord(
                    subject_id=subject_id,
                    kind=HistoryKind.SUBJECT,
                    event_type="continuity_check",
                    content={
                        "findings": [
                            {
                                "severity": finding.severity,
                                "message": finding.message,
                                "evidence_ids": list(finding.evidence_ids),
                            }
                            for finding in findings
                        ]
                    },
                    source_ids=(turn.fact.id,),
                )
            )
        clock.mark("连续性检查")
        # Detection may read recent history even though model execution is only
        # queued. Include that work before declaring the main process complete.
        self._maybe_introspect_after_activity(
            subject_id, completed, turn.plan, turn.action_id, turn.speaker
        )
        clock.mark("300自省入队")
        timing = clock.finish(completed.id)
        entry = envelope.entry_timing if envelope is not None else {}
        if entry.get('received_mono') is not None:
            start = entry['received_mono']
            end_to_end = {k: v for k, v in entry.items() if not k.endswith('_mono')}
            end_to_end.update(
                scope='server_received_to_main_complete',
                entry_total_ms=round((clock.monotonic_started - start) * 1000, 1),
                reply_ready_ms=round((turn.reply_ready_mono - start) * 1000, 1),
                complete_ms=round((time.monotonic() - start) * 1000, 1),
                main_process_ms=timing.total_ms,
                main_cognition_ms=next((ms for name, ms in timing.steps if name == '⑤认知'), None),
                background_write_included=False,
                browser_display_included=False,
            )
            if envelope is not None and envelope.jev_calls:
                end_to_end['jev_prompt_activity_ids'] = list(dict.fromkeys(
                    call['prompt_activity_id'] for call in envelope.jev_calls
                    if call.get('prompt_activity_id')))
            timing = replace(timing, end_to_end=end_to_end)
        self.last_activity_timing = timing
        try:
            append_timing(
                self._timings_path,
                subject_id=subject_id,
                activity_id=timing.activity_id,
                started_at=timing.started_at,
                total_ms=timing.total_ms,
                steps=timing.steps,
                end_to_end=timing.end_to_end,
                substeps=timing.substeps,
            )
        except Exception:
            logger.exception("activity timing persist failed")
        return SubjectActivityResult(
            completed,
            turn.perception,
            turn.plan,
            turn.spoken_text,
            turn.current,
            speaker=turn.speaker,
            timing=timing,
            selected_tool_ids=turn.turn_tool_ids,
        )

    def _record_recall_trace(
        self,
        subject_id: str,
        activity_id: str,
        current: AssembledCurrentState,
        *,
        input_segment_id: str,
        query: str,
        object_id: str,
    ) -> None:
        memory_report = next(
            (item for item in current.source_report if item.source == "memory"),
            None,
        )
        recalled = tuple(
            item.split(":", 1)[-1]
            for item in (memory_report.loaded_ids if memory_report is not None else ())
        )
        skipped = tuple(
            item.split(":", 1)[-1]
            for item in (memory_report.skipped_ids if memory_report is not None else ())
        )
        try:
            self.recall_traces.append(
                RecallTrace(
                    subject_id=subject_id,
                    activity_id=activity_id,
                    query=current.recall_batch.request.query_text if current.recall_batch else query,
                    object_id=object_id,
                    input_segment_id=input_segment_id,
                    level=self.recall_strategy.get(subject_id).default_level,
                    recalled_event_ids=recalled,
                    skipped_ids=skipped,
                    run_id=current.recall_batch.request.run_id if current.recall_batch else '',
                    status=current.recall_batch.status if current.recall_batch else 'legacy',
                    candidate_ids=tuple(i.event_id for i in current.recall_batch.candidates) if current.recall_batch else (),
                    reused_ids=current.recall_batch.reused_ids if current.recall_batch else (),
                    elapsed_ms=current.recall_batch.elapsed_ms if current.recall_batch else 0,
                )
            )
        except Exception:
            logger.exception("recall_trace persist failed")

    @staticmethod
    def _prompt_profile(current):
        from jshi.core.prompt_profile import PromptProfile, valid_level
        level = valid_level(current.prompt_level)
        return PromptProfile(level, recall_memory=current.recall_memory)

    def _apply_visual_associations(self, subject_id, current, response, *, allowed=True, envelope=None):
        visible = []
        recorded_place = False
        associated_face = False
        for item in response.response_plan.items:
            if item.channel == 'embodied' and item.text.strip().partition(' ')[0] in ('细看视觉焦点', '细看前帧焦点', '细看前图'):
                continue  # Inspection was handled before the final external response.
            if item.channel == 'embodied' and item.text.startswith('回看照片 '):
                if allowed and self.vision:
                    self.vision.request_action(subject_id, item.text)
                continue
            if item.channel == 'embodied' and item.text.startswith(('保留前帧焦点 ', '保留前图 ')):
                metadata = response.metadata or {}
                action = item.text
                if action.startswith('保留前图 '):
                    code, _, args = action.removeprefix('保留前图 ').strip().partition(' ')
                    prior = metadata.get('presented_prior_frames', {}).get(code)
                    action = '保留前帧焦点 ' + args
                else:
                    prior = metadata.get('presented_prior_frame')
                if allowed and self.vision and prior:
                    snapshot = self.vision.store.prior_observation(subject_id,prior)
                    if snapshot:
                        self.vision.remember_scene_action(subject_id,snapshot,action,current.media_source_ids,
                                                         current.input_text,presented_prior=True)
                continue
            if item.channel == 'embodied' and item.text.startswith(('保留视觉焦点 ', '记录地点 ')):
                if allowed and self.vision and current.visual_snapshot:
                    if item.text.startswith('保留视觉焦点 ') and (
                        (response.metadata or {}).get('presented_current_frame') != current.visual_snapshot['frame']
                    ):
                        continue
                    saved = self.vision.remember_scene_action(subject_id, current.visual_snapshot, item.text,
                        current.media_source_ids, current.input_text, envelope=envelope)
                    recorded_place |= bool(saved and item.text.startswith('记录地点 '))
                continue
            match = re.fullmatch(r'关联面孔\s+(F\d+)\s+(P\d+)[：:]\s*(\S.*)', item.text.strip()) if item.channel == 'embodied' else None
            if not match:
                visible.append(item)
                continue
            # Internal reference bookkeeping must never become spoken robot actions.
            if not allowed or not self.vision or not current.visual_snapshot:
                continue
            if envelope and any(check.get('face_ref') == match[1] and any(
                    u.input_id == check.get('input_id') for u in envelope.current_utterances)
                    for call in envelope.jev_calls if (check := call.get('spoken_face_check'))):
                # The spoken confirmation has already checked the question and answer frames.
                continue
            if envelope and envelope.source == 'microphone':
                from jshi.voice.jev import explicit_name
                from jshi.vision.evidence import contemporaneous_faces
                # A first-person name claim can register a face only through the
                # original-image and speaker checks for that utterance.
                if any(explicit_name(u.text) for u in envelope.current_utterances):
                    continue
                if not any(not u.overlap and contemporaneous_faces(current.visual_snapshot, u)
                           for u in envelope.current_utterances):
                    self.vision.store.error(subject_id, '本轮原话与面孔画面的采样时间不对应，未关联人物。')
                    continue
            object_id = next((oid for oid, code in current.object_codes if code == match[2]), None)
            if not object_id or not self.profiles.get(object_id):
                continue
            try:
                self.vision.associate_face(subject_id, current.visual_snapshot['frame'], match[1], object_id,
                                           reason=match[3][:160])
                associated_face = True
                self.repository.add_history(HistoryRecord(subject_id=subject_id, kind=HistoryKind.SUBJECT,
                    event_type='visual_identity_association', content={'frame':current.visual_snapshot['frame'],
                        'face':match[1], 'object_id':object_id, 'basis':match[3][:160]}))
            except (ValueError, KeyError) as exc:
                self.vision.store.error(subject_id, str(exc))
        if not associated_face and allowed and current.visual_snapshot:
            reply_text = ''.join(i.text for i in response.response_plan.items if i.channel == 'verbal')
            associated_face = self.maybe_auto_bind_face(
                subject_id, current.visual_snapshot, envelope, reply_text=reply_text,
            )
        if (not recorded_place and allowed and envelope and envelope.source == 'microphone' and current.visual_snapshot
                and callable(complete := getattr(self.vision, 'complete_spoken_place', None))):
            from jshi.voice.dialogue import dialogue_state
            recorded_place = bool(complete(subject_id, current.visual_snapshot, envelope, response, lambda: dialogue_state(self)))
        if recorded_place:
            from .situation import link_spoken_place
            link_spoken_place(self, subject_id, current, envelope)
        return replace(response,response_plan=replace(response.response_plan,items=tuple(visible)))

    def maybe_auto_bind_face(self, subject_id, snapshot, envelope, *, reply_text='', utterances=None):
        """Bind a lone unbound face when one contemporaneous non-overlapping speaker is confirmed."""
        if (not self.vision or not snapshot or not envelope
                or not getattr(getattr(self.vision, 'config', None), 'face_enabled', False)
                or not getattr(getattr(self.vision, 'config', None), 'portrait_enabled', False)
                or getattr(envelope, 'source', None) not in ('microphone', 'voice')):
            return False
        from jshi.vision.evidence import contemporaneous_faces
        analysis = snapshot.get('analysis') or ()
        face_rows = [
            f for mod in analysis
            if mod.get('module') == 'face'
            for f in ((mod.get('result') or {}).get('faces') or ())
            if isinstance(f, dict) and f.get('face')
        ]
        single_body = all(
            ((mod.get('result') or {}).get('raw_person_count') or 0) <= 1
            for mod in analysis
            if mod.get('module') == 'local_detection'
        )
        if len(face_rows) != 1 or face_rows[0].get('object_id') or not single_body:
            return False
        rows = tuple(utterances if utterances is not None else (getattr(envelope, 'current_utterances', ()) or ()))
        confirmed_u = [
            u for u in rows
            if getattr(u, 'speaker', None) is not None
            and not getattr(u, 'overlap', False)
            and getattr(u.speaker, 'status', '') in ('recognized', 'introduced')
            and getattr(u.speaker, 'method', '') not in ('unassigned_audio', 'voice_scene', 'context_attribution')
            and getattr(u.speaker, 'object_id', '')
            and self.profiles.get(u.speaker.object_id) is not None
            and contemporaneous_faces(snapshot, u)
        ]
        if len(confirmed_u) != 1 or len(rows) != 1:
            return False
        u = confirmed_u[0]
        # A known voice may be introducing the only visible face from off
        # camera. An explicit identity check owns its answer, even on defer.
        from jshi.voice.interaction import explicit_person_review
        if (explicit_person_review(u.text or '') or re.search(r'他|她|这位|那位|[这那]个人', u.text or '')
                or any(call.get('spoken_face_check') or call.get('early_speech_degraded')
                       for call in getattr(envelope, 'jev_calls', ()))):
            return False
        oid = u.speaker.object_id
        profile = self.profiles.get(oid)
        names = {getattr(u.speaker, 'label', ''), getattr(profile, 'label', ''), *(getattr(profile, 'aliases', ()) or ())} - {''}
        cue_words = ('认得', '我是', '叫我', '没认错', '对上了', '记住我')
        voice_confirmed = getattr(u.speaker, 'status', '') == 'recognized'
        dialogue_confirmed = (
            any(w in (u.text or '') or w in reply_text for w in cue_words)
            and any(name in reply_text for name in names)
            and '认错' not in reply_text.replace('没认错', '')
            and '不是' not in reply_text
        )
        if not (voice_confirmed or dialogue_confirmed):
            return False
        try:
            self.vision.associate_face(
                subject_id, snapshot['frame'], face_rows[0]['face'], oid,
                basis='spoken_identity_confirmation', reason='单人正面在场且经声纹与对话确认身份',
            )
            self.repository.add_history(HistoryRecord(
                subject_id=subject_id, kind=HistoryKind.SUBJECT,
                event_type='visual_identity_association',
                content={'frame': snapshot['frame'], 'face': face_rows[0]['face'],
                         'object_id': oid, 'basis': 'spoken_identity_confirmation'},
            ))
            return True
        except (ValueError, KeyError) as exc:
            self.vision.store.error(subject_id, str(exc))
            return False

    def _material_chars(self, current: AssembledCurrentState) -> int:
        """木头攒下的素材字数：账本原文(活跃区) + 回忆 + 价值。"""
        total = 0
        subject_id = current.subject_state.subject_id
        count = getattr(self.activity_ledger, 'material_chars', None)
        if count:
            total = count(subject_id)
        else:
            total = sum(len(s.text_raw or '') for s in self.activity_ledger.list_experiences(subject_id))
        for fragment in current.fragments:
            if getattr(fragment, "source", None) == "memory":
                total += len(str(getattr(fragment, "content", "") or ""))
        for value in current.subject_state.salient_values:
            total += len(str(value or ""))
        return total

    def _persona_ready(self, subject_id: str, current: AssembledCurrentState) -> bool:
        """人格本轮该不该生效：已有片场，或素材量已达预算一半。"""
        if not self.zone_store.empty(subject_id):
            return True
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        zone_chars = zone_chars_for(pack_id, registry=registry)
        return self._material_chars(current) >= zone_chars // 2

    def _tool_reap_stale(self, subject_id: str, object_id: str | None) -> None:
        service = getattr(self, "tool_service", None)
        if service is None or not object_id:
            return
        try:
            service.reap_stale(subject_id, object_id)
        except Exception:
            logger.exception("tool reap failed")

    def _tool_mark_main_seen(
        self, subject_id: str, object_id: str, item_ids: tuple[str, ...] = ()
    ) -> None:
        """本轮认知已看到【工具相关】：标记可见句已送入主流程，不写片场。"""
        if not object_id:
            return
        service = getattr(self, "tool_service", None)
        if service is None:
            return
        service.mark_main_seen(subject_id, object_id, item_ids=item_ids)

    def _tool_scene_blocks(
        self, subject_id: str, object_id: str
    ) -> tuple[tuple[ZoneBlock, ...], tuple[str, ...]]:
        """兼容旧调用：不再把工具结果写成片场「（我知道）」块。"""
        if not object_id:
            return (), ()
        service = getattr(self, "tool_service", None)
        if service is None:
            return (), ()
        delivered = service.mark_main_seen(subject_id, object_id)
        return (), delivered

    def _revoke_tool_delivery(self, task_ids: tuple[str, ...]) -> None:
        """撤销「已送入主流程」标记。"""
        if not task_ids:
            return
        service = getattr(self, "tool_service", None)
        if service is None:
            return
        for task_id in task_ids:
            service.revoke_delivery(task_id)

    def _tool_block_chars(self, subject_id: str) -> int:
        """片场里工具块的已用字数（单独一档预算；按正文算，不含时间标签）。"""
        from jshi.tool.service import SCENE_BLOCK_PREFIX

        return sum(
            len(block.text)
            for block in self.zone_store.blocks(subject_id)
            if block.text.startswith(SCENE_BLOCK_PREFIX)
        )

    @staticmethod
    def _tool_block_cap() -> int:
        """工具块这一档的总预算：单条上限 × 同场条数上限。"""
        from jshi.tool.service import SCENE_BLOCK_CAP, SCENE_BLOCK_CHARS

        return SCENE_BLOCK_CHARS * SCENE_BLOCK_CAP

    def _tool_write_back(self, task_ids: tuple[str, ...], plan) -> None:
        """回写：本轮回应进入这几本记挂（回应可以完全不提工具）。"""
        if not task_ids:
            return
        service = getattr(self, "tool_service", None)
        if service is None:
            return
        reply = plan.verbal_text().strip()
        action = plan.embodied_text().strip()
        response = {
            "mode": str(getattr(plan, "mode", "") or ""),
            "reply": reply,
            "action": action if action != "无动作" else "",
            "text": " ".join(item for item in (reply, action) if item and item != "无动作"),
        }
        try:
            service.write_back_response(task_ids, response)
        except Exception:
            logger.exception("tool response write-back failed")

    def _record_step_input(
        self,
        request: ModelRequest,
        model: object,
        *,
        subject_id: str,
        activity_id: str,
        request_visibility=None,
    ) -> None:
        """存渲染后的系统提示词和用户提示词。失败不挡说话。"""
        try:
            rendered = request
            skill = getattr(model, "_skill", None)
            apply_to = getattr(model, "_apply_to", ())
            if skill is not None and request.purpose in apply_to:
                rendered = replace(request, system_extra=skill.system_extra(request))
            from jshi.models.prompt import build_system, build_user

            from jshi.capabilities import snapshot
            model_name = str(getattr(model, "name", "") or "")
            self.step_inputs.append_call(
                subject_id=subject_id,
                activity_id=activity_id,
                purpose=request.purpose,
                model=model_name,
                system_text=build_system(rendered, model_name=model_name) if self.step_inputs.enabled else '',
                user_text=build_user(rendered) if self.step_inputs.enabled else '',
                capability=snapshot(request) if request.purpose != 'introspection' else None,
                source_refs=request.capability_refs,
                session_id=getattr(request, "capability_session_id", ""),
                visibility=({
                    'recall_ids': (list(dict.fromkeys(request_visibility.values()))
                                   if request_visibility is not None else None),
                    'field_version': (request.situation_refs or {}).get('field_version'),
                    'image_refs': [p.get('reference') for p in request.input_parts
                                   if p.get('kind') == 'image' and p.get('reference')],
                } if request.purpose == 'subject_activity' else None),
            )
        except Exception:
            logger.exception("step input persist failed")

    def _recall_media(self, current, photo_refs=None):
        if not self.vision:
            return current
        from jshi.vision.recall import followup_view, select_recall_views

        memory = [f for f in current.fragments if f.source == 'memory']
        subject = current.subject_state.subject_id
        enabled = self.vision.config.cognition_images
        store = self.vision.store
        requests = [(f.source_ids, f.id.removeprefix('memory:')) for f in memory]
        groups = store.associated_many(subject, requests, images_only=True) if requests else []
        notes, images, refs = select_recall_views(
            groups, store, subject, current.input_text, self._prompt_profile(current).level,
            self.vision.config.recall_photo_limit, enabled)
        archives = getattr(self.vision, 'archive_experience', None)
        if archives:
            for index, fragment in enumerate(memory):
                if groups[index]:
                    archived = archives.note(subject,'event',fragment.id.removeprefix('memory:'))
                    if archived:
                        notes[index] += '\n经历照片归纳：' + archived
        enriched = {f.id: replace(f, content=f.content+'\n'+note)
                    for f, note in zip(memory, notes) if note}
        if not refs and enabled and current.media_context:
            key = (subject, current.media_context, getattr(current.speaker, 'object_id', ''))
            previous, match = followup_view(self._main_images.recall_followups(key), store, subject, current.input_text)
            if previous:
                overview = {**previous, 'label': '图片1（R1）'}
                refs['R1'] = overview['reference']
                images.append(overview)
                if match:
                    target, box = match
                    images.append({**overview, 'role': 'memory_crop',
                                   'label': '图片1的局部 ' + target, 'target': target, 'region': box})
        if photo_refs is not None:
            photo_refs.update(refs)
        return replace(current, fragments=tuple(enriched.get(f.id, f) for f in current.fragments),
                       input_parts=(*current.input_parts, *images))

    def _cognize_once(
        self,
        current: AssembledCurrentState,
        working_recalled: Sequence[RecalledFragment],
        *,
        activity_id: str,
        on_reply: Callable[[str], None] | None = None,
    ) -> object:
        """05 认知层：一次模型调用，只产出回应与上下文方案，不执行记忆。

        当底层模型支持流式且调用方给了 ``on_reply`` 时，走 ``generate_stream``:
        ``response_plan`` 一旦完整且 mode=respond 就先回调 ``on_reply``(提前开口),
        其余段(活跃区/打分)继续收、最终返回完整 ``ModelResponse``。
        """
        current, media = self._prepare_media(current)
        current, request, visible, reference_map = self._build_request(current, working_recalled, activity_id)
        request, response = self._invoke_cognition(current, request, media, activity_id, on_reply)
        from jshi.capabilities import confirm
        confirm(self, request, activity_id)
        return self._finish_cognition(current, request, response, media, activity_id, visible, reference_map)

    def _prepare_media(self, current):
        from jshi.situation.place_read import sight_scope
        from .situation import current_sample, inspect_unattached_sample, question_text
        photo_refs = {}
        pictures = {}
        scope = (sight_scope(question_text(current)) if self.vision
                 and 'field_state' in (current.situation_snapshot or {}) else '')
        sample = None
        if scope in ('current', 'mixed'):
            current, sample = current_sample(self, current)
        if scope != 'current':
            current = self._recall_media(current, photo_refs)
        media_context = current.media_context or self._media_context
        media_tokens, media_references = (), ()
        delivered_overviews, delivered_recent = [], []
        focus_frames = {}
        video_window = None
        if self.vision:
            parts = list(current.input_parts)
            anchor = next((p.get('reference') for p in reversed(parts) if 'handoff_at' in p), None)
            if not anchor and current.visual_snapshot:
                anchor = current.visual_snapshot['frame']
            if (scope != 'current' and anchor and getattr(self.vision.store, 'video_window', None)
                    and (self.vision.config.cognition_images or getattr(self.vision, 'describe_pixels', None)
                         and self.vision.config.cloud_enabled)):
                video_window = self.vision.store.video_window(current.subject_state.subject_id, anchor)
            handoff = any('handoff_at' in p for p in parts)
            if handoff:
                from time import time
                from jshi.vision.store import image_current
                now = time()
                parts = [p for p in parts if 'handoff_at' not in p or image_current({'captured': p['handoff_at']}, now)]
            if not handoff and current.visual_snapshot and not any(p.get('kind') == 'image' and p.get('reference') == current.visual_snapshot['frame'] and p.get('role','current')=='current' for p in parts):
                parts.insert(0, {'kind':'image', 'reference':current.visual_snapshot['frame'],
                                 'captured':current.visual_snapshot.get('captured')})
            parts, media_tokens, media_references = self._main_images.prepare(
                parts, subject=current.subject_state.subject_id, context=media_context,
                allowed=current.main_image == 'include' and self.vision.config.cognition_images,
                store=self.vision.store, force=current.force_image_review, recalled_allowed=self.vision.config.cognition_images,
                max_images=2 if handoff else None,
                delivered_overviews=delivered_overviews, delivered_recent=delivered_recent,
                pictures=pictures)
            if sample and current.situation_snapshot['visual_anchor'] not in media_references:
                current = inspect_unattached_sample(self, current, sample)
            if (current.visual_snapshot and current.visual_snapshot['frame'] in media_references
                    and sum(part.get('role') == 'current' for part in parts) == 1):
                focus_frames['细看视觉焦点'] = current.visual_snapshot['frame']
            for prior in delivered_recent:
                focus_frames['细看前图 ' + prior['view_code']] = prior['reference']
                if prior.get('focus_anchor'):
                    focus_frames['细看前帧焦点'] = prior['reference']
            if handoff and sum(p.get('kind') == 'image' for p in parts) >= 2:
                focus_frames.clear()
            if focus_frames:
                from jshi.vision.main_media import focus_hint
                parts = (*parts, focus_hint(focus_frames))
            if video_window:
                parts = (*parts, video_window.hint())
            current = replace(current, input_parts=parts)
        return current, CognitionMedia(photo_refs, media_context, media_tokens, media_references,
                                       delivered_overviews, delivered_recent, focus_frames, video_window, pictures)

    def _build_request(self, current, working_recalled, activity_id):
        speaker = None
        if current.speaker is not None:
            speaker = ModelSpeaker(
                object_id=current.speaker.object_id,
                label=current.speaker.label,
                aliases=current.speaker.aliases,
                status=current.speaker.status,
                reason=current.speaker.reason,
            )
        style_instruction, style_first = self._style_fields(
            current.subject_state.subject_id, current.context_view
        )
        persona_instruction, persona_schema, _boot, _zone_chars = self._persona_fields(
            current.subject_state.subject_id, current
        )
        now = datetime.now().astimezone()
        with self._write_lock:
            self._reconcile_pending_scene(current.subject_state.subject_id)
            pending_rows = self.pending_scene.snapshot(current.subject_state.subject_id)
            current = self._scope_old_utterances(current, pending_rows)
            current = replace(current, context_view=self.active_zone.load(current.subject_state.subject_id))
            if current.recall_batch is not None and current.recall_batch.request.mode == 2:
                current = replace(current, context_view=_recall_context_projection(current.context_view))
            persona_user_text = (
                self._persona_user_text(current, boot=False, now=now) if persona_instruction else ""
            )
            pending_text = self.pending_scene.render(current.subject_state.subject_id, session_id=current.source_session_id)
        extra_context = ({"kind": "pending_scene", "content": pending_text},) if pending_text and not persona_instruction else ()
        if not persona_instruction:
            extra_context += tuple({'source': 'person_portrait', 'label': '人物称呼', 'content': note}
                                   for note in self._address_notes(current))
        if current.interaction_scene and not persona_instruction:
            extra_context += ({'kind': 'jev_scene', 'content': current.interaction_scene},)
        from jshi.core.person_names import known_names
        person_names = known_names({code: oid for oid, code in current.object_codes}, self.profiles)
        from jshi.core.scene_updates import shared_update_context
        from .situation import freeze_situation, situation_material
        if current.situation_snapshot is None and getattr(self, 'situation', None) is not None:
            current = freeze_situation(self, current)
        scene_corrections = shared_update_context(
            (e for e in self.pending_scene.shared_events(current.subject_state.subject_id)
             if not e.get('situation_revision')), now.timestamp() * 1000)
        request = ModelRequest(
            person_name_codes=tuple((name, code) for code, name in person_names.items()),
            purpose="subject_activity",
            preparation_context=current.preparation_context,
            light_finalize=current.light_finalize,
            screen_avatar=current.screen_avatar,
            thinking_off=self._prompt_profile(current).level == 3,
            input_text=current.input_text,
            subject_state=current.subject_state,
            speaker=speaker,
            now=now,
            governing_rules=self._governing_rules(
                current.subject_state.subject_id
            ),
            style_instruction=style_instruction,
            style_first=style_first,
            persona_instruction=persona_instruction,
            persona_schema=persona_schema,
            persona_user_text=persona_user_text,
            tool_input=current.tool_input,
            transport_context='\n\n'.join(filter(None, (
                situation_material(self, current) if current.situation_snapshot is not None else '',
                scene_corrections, current.transport_context))),
            current_place_note=current.current_place_note,
            question_refs=tuple(current.question_snapshot['refs']) if current.question_snapshot is not None else None,
            tool_hot_state=current.tool_hot_state,
            input_review_text=current.input_review_text,
            processing_modes=current.processing_modes,
            input_items=current.input_items,
            input_parts=current.input_parts,
            stimulus=current.stimulus,
            cognition_mode=current.cognition_mode,
            wake_context=current.wake_context,
            context=self._model_context(
                current.subject_state.subject_id,
                working_recalled,
                current.fragments,
                current.context_view,
            ) + extra_context,
        )
        from jshi.capabilities import bind
        sources = {item.get('source') for item in request.input_items}
        facts = []
        if 'audio' in sources:
            facts.append('语音转写文字，未附原始声音')
        if 'text' in sources or (request.input_text and not sources):
            facts.append('本轮文字')
        if current.visual_material_note:
            facts.append(current.visual_material_note)
        if '视觉观察' in sources:
            facts.append('视觉观察文字')
        if 'tool' in sources or request.tool_input:
            facts.append('本轮工具材料')
        request = bind(request, self, facts=facts, observation=current.visual_snapshot)
        # A bare text turn has no envelope. Its recall input revision is the original fact ID.
        fact_id = current.recall_batch.request.input_revision if current.recall_batch else ""
        request = replace(request, capability_session_id=current.source_session_id,
                          capability_refs=tuple(dict.fromkeys(filter(None, (
                              *current.media_source_ids, fact_id,
                              *(i['input_id'] for i in request.input_items if i.get('input_id')))))))
        if getattr(self, 'voice_dialogue', None) is not None:
            request = self.voice_dialogue.request(request)
        visible, reference_map = (), {}
        from jshi.recognition.face_register import ground_face_names
        request = ground_face_names(self, current.subject_state.subject_id, request)
        memory_fragments = [f for f in current.fragments if f.source == 'memory' and f.content.strip()]
        if memory_fragments:
            from jshi.models.prompt import build_user
            rendered = build_user(request)
            shown_codes = set(re.findall(r'(?m)^(?:\[)?(M\d+)(?:\]|[（:\[：])', rendered))
            reference_map = {f'M{i}': f.id.removeprefix('memory:') for i, f in enumerate(memory_fragments, 1)
                             if f'M{i}' in shown_codes}
        if current.situation_snapshot is not None:
            from .situation import numbered_inputs
            evidence = [code for code,item in numbered_inputs(current) if item.get('input_id')]
            if (current.visual_snapshot or {}).get('id'):
                evidence.append('V1')
            evidence.extend(current.situation_snapshot.get('field_state', {}).get('pending_refs', {}))
            from jshi.situation.field import open_refs
            field_version = current.situation_snapshot.get('field_feedback_version')
            request = replace(request, situation_refs={'four_sections':open_refs(current.question_snapshot['context']), 'scopes':tuple(current.situation_snapshot.get('scope_refs',())),
                'reviews':tuple(current.situation_snapshot.get('review_refs',())),
                **({'field_version':field_version,'native_field':'field_state' in current.situation_snapshot, 'feedback_evidence':tuple(dict.fromkeys(evidence)),
                    'field_facts':current.situation_snapshot.get('environment_fact_refs',()),
                    'field_watches':tuple((current.situation_snapshot.get('field_state') or {}).get('watches', ()))} if field_version is not None else {}),
                'evidence':tuple(dict.fromkeys((*evidence,*reference_map)))})
        if current.recall_batch is not None:
            visible_ids = set(reference_map.values())
            visible = tuple(item for item in current.recall_batch.candidates if item.event_id in visible_ids)
            try:
                self.recall_flow.record_visible(current.recall_batch, visible)
            except Exception:
                logger.exception('recall visibility recording failed')
        self._record_step_input(
            request,
            self.cognition,
            subject_id=current.subject_state.subject_id,
            activity_id=activity_id,
            request_visibility=reference_map,
        )
        if persona_instruction and self.style_packs.get(current.subject_state.subject_id) == "smith":
            profile = self._prompt_profile(current)
            self.repository.add_history(HistoryRecord(
                subject_id=current.subject_state.subject_id, kind=HistoryKind.SUBJECT,
                event_type="main_prompt_profile", content={
                    "activity_id": activity_id, "level": profile.level, "prompt_policy_version": 3,
                    "suggested_level": current.prompt_level,
                    "upgrade_reason": "",
                    "recall_memory": profile.recall_memory,
                    "modules": [n for n in ("tool", "memory", "person") if profile.includes(n)],
                    "scene_view": profile.scene_view,
                    "instruction_chars": len(persona_instruction), "user_chars": len(persona_user_text),
                }))
        return current, request, visible, reference_map

    def _invoke_cognition(self, current, request, media, activity_id, on_reply):
        from .cancellation import invoke
        from .preparation import NeedDeep
        from jshi.models.base import ImageInputUnsupported
        streamed = False
        store = self.vision.store if self.vision else None
        attempt = 0

        def stream_reply(value):
            nonlocal streamed
            if value.strip():
                streamed = True
            on_reply(value)

        def invoke_once():
            nonlocal attempt
            attempt += 1
            status = 'unknown'
            try:
                response = invoke(self.cognition, request, on_reply=stream_reply if on_reply else None)
                status = 'accepted'
                return response
            except NeedDeep:
                # The model responded to the lightweight request and asked for a full pass.
                status = 'accepted'
                raise
            except ImageInputUnsupported:
                status = 'rejected'
                raise
            finally:
                media.record_attempt(store, current, activity_id, attempt, request, status)

        try:
            while True:
                try:
                    response = invoke_once()
                    if streamed or not (media.focus_frames or media.video_window):
                        break
                    items = response.response_plan.items
                    if (media.video_window and len(items) == 1 and items[0].channel == 'embodied'
                            and items[0].text.split()[:1] == ['回看近期视频'] and not response.tool_intent):
                        describe = None
                        if not self.vision.config.cognition_images:
                            def describe(data):
                                return self.vision.describe_pixels(current.subject_state.subject_id, data, current.input_text)
                        # Video frames replace previous images and restart their short numbers.
                        media.pictures = {}
                        feedback = media.video_window.feedback(items[0].text, request.input_parts, self.vision.config.main_image_bytes,
                                                               describe=describe, pictures=media.pictures)
                    else:
                        from jshi.vision.main_media import focus_feedback
                        feedback = focus_feedback(request.input_parts, response, media.focus_frames,
                                                  self.vision.store, current.subject_state.subject_id,
                                                  pictures=media.pictures)
                    if feedback is None:
                        break
                    # A second inspection request cannot trigger another invocation.
                    media.focus_frames.clear()
                    media.video_window = None
                    request = replace(request, input_parts=tuple(p for p in feedback if not p.get('video_hint')))
                except NeedDeep:
                    if streamed or not request.light_finalize:
                        raise
                    if current.on_reconsider:
                        current.on_reconsider()
                    request = replace(request, preparation_context='', light_finalize=False)
                except ImageInputUnsupported:
                    if streamed or not any(p.get('kind')=='image' for p in request.input_parts):
                        raise
                    media.focus_frames.clear()
                    media.video_window = None
                    text_parts = tuple(p for p in request.input_parts if p.get('kind')!='image' and not p.get('focus_hint') and not p.get('focus_feedback') and not p.get('video_hint'))
                    request = replace(request, input_parts=(*text_parts, {
                        'kind':'media_status','text':'当前主认知模型不支持图片，本轮只有文字材料。'}))
                    media.media_references,media.media_tokens = (),()
                    media.pictures.clear()
                    media.delivered_overviews.clear()
                    media.delivered_recent.clear()
                self._record_step_input(request, self.cognition,
                    subject_id=current.subject_state.subject_id, activity_id=activity_id)
            from .cancellation import check
            check()
        except Exception as exc:
            if current.recall_batch is not None:
                try:
                    self.reflection_memory.fail_run(current.recall_batch.request.run_id, type(exc).__name__)
                except Exception:
                    logger.exception('recall failure recording failed')
            raise
        return request, response

    def _finish_cognition(self, current, request, response, media, activity_id, visible, reference_map):
        if current.recall_batch is not None:
            try:
                ratings = self.recall_flow.complete(current.recall_batch, visible, response, reference_map)
                # The quote belongs only to recall feedback. Keep the priority signal for scene scheduling.
                if response.memory_ratings.previous_correction:
                    response = replace(response, metadata={**(response.metadata or {}), 'has_previous_correction': True})
                response = replace(response, memory_ratings=ratings)
            except Exception:
                logger.exception('recall working set completion failed')
        if self.vision and current.media_context:
            # Only retain a reference to pixels actually delivered on this turn.
            key = (current.subject_state.subject_id, current.media_context, getattr(current.speaker,'object_id',''))
            self._main_images.remember_recall(key, media.delivered_overviews)
        if self.vision and media.media_tokens:
            self._main_images.commit(current.subject_state.subject_id, media.media_context, media.media_tokens)
            if not callable(getattr(self.vision.store, 'record_cognition_images', None)):
                try:
                    self.vision.store.record_main_images(current.subject_state.subject_id, current.media_source_ids,
                                                         media.media_references)
                except Exception:
                    logger.exception('Cognition succeeded but visual memory association failed')
        if self._prompt_profile(current).level != 1:
            if response.tool_intent or response.tool_handling or response.tool_consumed:
                self.repository.add_history(HistoryRecord(subject_id=current.subject_state.subject_id,
                    kind=HistoryKind.SUBJECT, event_type="unexpected_tool_output",
                    content={"activity_id": activity_id, "level": self._prompt_profile(current).level}))
                intent = None
                # The first verbal plan may already have streamed. Never replace
                # it with a second, unplayed answer or claim its results delivered.
                response = replace(response, tool_intent=intent, tool_handling=(), tool_consumed=())
        metadata = dict(response.metadata or {})
        from .situation import cited_memories
        linked = cited_memories(request, current, response.scene_updates)
        metadata.pop('situation_cited_memories', None)
        if linked:
            metadata['situation_cited_memories'] = linked
        metadata.pop('presented_current_frame', None)
        if (current.visual_snapshot and current.visual_snapshot['frame'] in media.media_references
                and sum(part.get('role') == 'current' for part in request.input_parts) == 1):
            metadata['presented_current_frame'] = current.visual_snapshot['frame']
        metadata.pop('presented_prior_frame', None)
        metadata.pop('presented_prior_frames', None)
        if media.delivered_recent:
            metadata['presented_prior_frames'] = {part['view_code']: part['reference'] for part in media.delivered_recent}
        for prior in media.delivered_recent:
            if prior.get('focus_anchor'):
                metadata['presented_prior_frame'] = prior['reference']
                break
        if metadata != (response.metadata or {}):
            response = replace(response, metadata=metadata)
        items = []
        for item in response.response_plan.items:
            if item.channel == 'embodied' and item.text.split()[:1] == ['回看近期视频']:
                continue  # Internal inspection never becomes a screen or device action.
            if item.channel == 'embodied' and item.text.lstrip().startswith('回看照片'):
                match = re.fullmatch(r'回看照片\s+(R[0-9]+)[：:]\s*(.+)', item.text.strip())
                if match is None or match[1] not in media.photo_refs:
                    if self.vision:
                        self.vision.store.error(current.subject_state.subject_id, '历史照片不可用：本轮没有对应的回看代号。')
                    continue
                item = replace(item, text=f'回看照片 {media.photo_refs[match[1]]}：{match[2]}')
            items.append(item)
        if tuple(items) != response.response_plan.items:
            response = replace(response, response_plan=replace(response.response_plan, items=tuple(items)))
        return response

    @property
    def unknown_inputs(self):
        with self._write_lock:
            if self._unknown_inputs is None:
                from jshi.core.unknown_inputs import UnknownInputs
                self._unknown_inputs = UnknownInputs(self.repository.path.parent / "unknown_inputs.sqlite3",
                                                     links_path=self.repository.path)
            return self._unknown_inputs

    def _record_tool_intent(self, activity: Activity, response: ModelResponse) -> None:
        """05 标了「要用工具」时，把这一拍的工具指示落一条历史（只读回看用，不进 08/09）。

        200 的交接里只有 need / verbal；「这一拍到底有没有标 use_tool」只在内存里，
        CLI 看不到，所以在这里留一份到 `activity_response_marked`。
        没标「要用」就不落，避免每轮都往历史里塞一条。
        """
        intent = getattr(response, "tool_intent", None)
        if intent is None:
            return
        plan = getattr(response, "response_plan", None)
        self.repository.add_history(
            HistoryRecord(
                subject_id=activity.subject_id,
                kind=HistoryKind.FACT,
                event_type="activity_response_marked",
                content={
                    "use_tool": True,
                    "need": getattr(intent, "need", "") or "",
                    "mode": str(getattr(plan, "mode", "") or ""),
                    "reply": (plan.verbal_text() if plan is not None else "") or "",
                },
                source_ids=(activity.id,),
            )
        )

    def _bind_tool_scene_loader(self) -> None:
        """主流程的 205 按指针现读现场；调用方已注入 loader 则不覆盖。"""
        planner = getattr(self.tool_service, "planner", None)
        if planner is None or not hasattr(planner, "scene_loader"):
            return
        if planner.scene_loader is not None:
            return
        from jshi.tool.scene import bind_scene_loader

        planner.scene_loader = bind_scene_loader(self.active_zone, self.zone_store)

    def _mark_activity_interrupted(self, activity_id, *, failure=None):
        from .domain import ActivityStatus
        activity = self.repository.get_activity(activity_id)
        if activity.status != ActivityStatus.OPEN:
            return
        reason = 'turn_failed' if failure else 'turn_interrupted'
        self.repository.update_activity(activity_id, status=ActivityStatus.ABANDONED, reason=reason)
        self.repository.add_history(HistoryRecord(subject_id=activity.subject_id,
            kind=HistoryKind.SUBJECT, event_type='activity_interrupted',
            content={'activity_id': activity_id, 'reason': reason, **(failure or {}),
                     'to': 'abandoned', 'tool_work_cancelled': False}, source_ids=(activity_id,)))

    def _intake_tool_if_requested(
        self,
        subject_id: str,
        activity: Activity,
        speaker: SpeakerCandidate | None,
        response: ModelResponse,
        input_text: str = "",
        *,
        envelope: InputEnvelope | None = None,
    ) -> None:
        """有工具指示则交接给 200；不等策划、不等执行。"""
        intent = getattr(response, "tool_intent", None)
        if intent is None:
            return
        object_id = (speaker.object_id if speaker is not None else "") or ""
        if not object_id:
            return
        if envelope is not None:
            if envelope.source in {"tool", "tool_event", "initiative"}:
                input_text = ""
            elif envelope.current_utterances:
                # Planner authorization comes from this owner's actual words,
                # never entry-model annotations or another person's speech.
                input_text = "\n".join(u.text for u in envelope.current_utterances
                                       if u.speaker.object_id == object_id)
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        persona = is_persona(pack_id, registry=registry)
        if persona:
            zone_kind = "persona"
            zone_rev = activity.id
        else:
            zone_kind = "wood"
            view = self.active_zone.load(subject_id)
            zone_rev = str(view.version) if getattr(view, "version", 0) else activity.id
        self.tool_service.intake(
            subject_id=subject_id,
            object_id=object_id,
            activity_id=activity.id,
            need=intent.need or "",
            user_input=input_text,
            verbal=verbal_text(response.response_plan),
            field_ref={
                "activity_id": activity.id,
                "zone_kind": zone_kind,
                "zone_rev": str(zone_rev),
            },
            origin="external_05",
            refresh_reason=intent.refresh_reason or (
                input_text if any(word in input_text for word in ("重新查", "重查", "刷新", "更新数据")) else ""
            ),
            work_id=intent.work_id,
            waiting_for=intent.waiting_for, expires_at=intent.expires_at,
            step_id=intent.step_id,
        )

    def _cognize(
        self,
        subject_id: str,
        activity: Activity,
        current: AssembledCurrentState,
        perception: CognitiveContent,
        clock: StepClock | None = None,
        *,
        on_reply: Callable[[str], None] | None = None,
    ) -> tuple[object, list[RecalledFragment]]:
        """主流程认知编排：05 一次产出方案。同轮不执行 recall_requests。"""
        working_recalled: list[RecalledFragment] = list(current.recalled)
        response = self._cognize_once(
            current, working_recalled, activity_id=activity.id, on_reply=on_reply
        )
        try:
            if current.recall_batch is None:
                self.reflection_memory.link_outcome(subject_id, activity.created_at.timestamp(),
                [fragment.id.removeprefix('memory:') for fragment in current.fragments if fragment.source == 'memory'],
                activity.id, [{'channel': item.channel, 'text': item.text} for item in response.response_plan.items])
        except Exception:
            logger.exception('reflection outcome association failed')
        if clock is not None:
            clock.mark("⑤认知")
        if getattr(response, "recall_requests", ()):
            logger.debug(
                "ignored recall_requests count=%s",
                len(response.recall_requests),
            )
        ratings = getattr(response, "memory_ratings", None)
        if ratings is not None and ratings.has_content():
            try:
                self.effectiveness.record_ratings(subject_id, activity.id, ratings)
            except Exception:
                logger.exception("memory_ratings persist failed")

        self.evaluation.emit(
            EvaluationEvent(
                event_id=new_id(),
                subject_id=subject_id,
                activity_id=activity.id,
                event_type="response_plan_ready",
                payload={
                    "mode": response.response_plan.mode,
                    "reason": response.response_plan.reason,
                    **(
                        {"skill_fallback": response.metadata.get("skill_fallback")}
                        if response.metadata and response.metadata.get("skill_fallback")
                        else {}
                    ),
                },
                source_ids=(activity.id, perception.id),
            )
        )
        return response, working_recalled

    def mark_activity_response_status(
        self,
        subject_id: str,
        activity: Activity,
        response_plan: ResponsePlan,
        *,
        human_override: Sequence[str] | None = None,
    ) -> tuple[Activity, tuple[str, ...], tuple[str, ...]]:
        """06：校验并标记 response_plan。不写经历、不改活跃区、不投递记忆。"""
        marked = self.response_mark.mark(
            subject_id,
            activity.id,
            response_plan,
            human_override=human_override,
        )
        updated = self.repository.get_activity(activity.id)
        return updated, marked.final, marked.unknown

    def note_recall_delivery(self, activity_id: str, status: str) -> None:
        """Transport evidence only; delivery never means the answer was helpful."""
        try:
            self.reflection_memory.link_delivery(activity_id, status)
        except Exception:
            logger.exception('recall delivery association failed')

    def _apply_object_assessment(
        self,
        subject_id: str,
        speaker: SpeakerCandidate,
        fact: HistoryRecord,
        activity_id: str,
        assessment: ObjectAssessment,
    ) -> SpeakerCandidate:
        """认知确认：记录判定并更新对象档案状态（追加记录，不改写事实原文）。"""
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="object_identity_assessed",
                content={
                    "candidate_label": assessment.label or speaker.label,
                    "object_id": assessment.object_id or speaker.object_id,
                    "conclusion": assessment.conclusion,
                    "reason": assessment.reason,
                    "activity_id": activity_id,
                },
                source_ids=(activity_id, fact.id),
            )
        )
        updated = speaker
        if assessment.conclusion == "confirm":
            self.object_system.confirm(speaker.object_id)
            updated = replace(
                speaker, status="confirmed", confidence=max(speaker.confidence, 0.85)
            )
        elif assessment.conclusion == "deny":
            self.object_system.deny(speaker.object_id)
            updated = replace(speaker, status="rejected", confidence=0.0)
        return updated

    def _match_object_by_memory(
        self,
        subject_id: str,
        text: str,
        candidates: tuple[ObjectProfile, ...],
    ) -> tuple[ObjectProfile, float] | None:
        """重名消歧占位：按对象过滤事实历史，词重叠打分；须显著领先才返回。"""
        facts = self.repository.list_history(subject_id, kind=HistoryKind.FACT)
        bigrams = {
            text.lower()[index : index + 2]
            for index in range(max(0, len(text) - 1))
        }
        scored: list[tuple[float, ObjectProfile]] = []
        for candidate in candidates:
            related = [
                record
                for record in facts
                if record.content.get("object_id") == candidate.object_id
            ]
            hay = " ".join(
                str(record.content.get("text", "")) for record in related
            ).lower()
            score = float(sum(1 for gram in bigrams if gram in hay))
            scored.append((score, candidate))
        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best_score <= 0:
            return None
        if second > 0 and best_score < second * 2:
            return None
        return best, best_score

    def _recall_request(self, subject_id, text, speaker, envelope, profile, activity_id, input_revision):
        from jshi.core.params import reflection_param
        if int(reflection_param('RECALL_FLOW_MODE')) < 1:
            return None
        known = speaker.status == 'confirmed' or bool(envelope and envelope.speaker.method == 'user_selected')
        scope = tuple(dict.fromkeys((
            *((speaker.object_id,) if known else ()),
            *(getattr(speaker, 'mentioned_object_ids', ()) or ()),
            *self._voice_party_ids,
        )))
        if envelope and envelope.current_utterances:
            multi_actor = len({u.speaker.object_id for u in envelope.current_utterances}) > 1
            raw_query = '\n'.join(f'{u.speaker.label}：{u.text}' if multi_actor else u.text
                                  for u in envelope.current_utterances)
        else:
            raw_query = '\n'.join(line for line in text.splitlines()
                                  if not line.startswith('JEV 初判：人物归属见标注')).strip()
        strategy = self.recall_strategy.get(subject_id)
        return RecallRequestContext(
            subject_id=subject_id, activity_id=activity_id,
            session_id=envelope.session_id if envelope and envelope.session_id else 'text',
            query_text=profile.recall_query or raw_query, object_ids=scope, original_input=raw_query,
            interlocutor_object_id=speaker.object_id if known else None,
            level=strategy.default_level,
            candidate_limit=int(reflection_param('RECALL_CANDIDATE_LIMIT')),
            enabled=profile.recall_memory, input_revision=input_revision, created_at=time.time(),
            mode=int(reflection_param('RECALL_FLOW_MODE')), selected_limit=strategy.limit)

    def _start_recall_prefetch(self, subject_id, speaker, profile, request):
        """Run recall alongside placement; assembly reuses it only if its inputs are unchanged."""
        if request is None or request.mode != 2 or not request.enabled or not request.query_text.strip():
            return None
        try:
            from jshi.memory.recall_flow import RecallPrefetch
            gap = (self.effectiveness.pending_gap_query(subject_id) or "").strip()
            view = self.active_zone.load(subject_id)
            assembly_speaker = self._assembly_speaker(speaker, None)
            legacy = (view.recall_excerpts if assembly_speaker is not None
                      and view.speaker_object_id == assembly_speaker.object_id else ())
            return RecallPrefetch(self.recall_flow, request, (gap,) if gap else (), legacy)
        except Exception:
            logger.exception('recall prefetch could not start')
            return None

    def _assembly_speaker(
        self,
        speaker: SpeakerCandidate | None,
        object_id: str | None,
    ) -> AssemblySpeaker | None:
        if speaker is not None:
            label = speaker.label
            aliases = speaker.aliases
            status = speaker.status
            if self.profiles is not None:
                profile = self.profiles.get(speaker.object_id)
                if profile is not None:
                    label = label or profile.label
                    aliases = aliases or profile.aliases
                    status = status or profile.status
            return AssemblySpeaker(
                object_id=speaker.object_id,
                label=label,
                aliases=tuple(aliases),
                status=status,
                reason=speaker.reason,
                mentioned_object_ids=tuple(speaker.mentioned_object_ids),
            )
        if not object_id:
            return None
        profile = self.profiles.get(object_id) if self.profiles is not None else None
        if profile is None:
            return AssemblySpeaker(object_id=object_id, label="", aliases=())
        return AssemblySpeaker(
            object_id=object_id,
            label=profile.label,
            aliases=profile.aliases,
            status=profile.status,
        )

    @staticmethod
    def _require_object_source(
        object_ref: str | None,
        channel: str | None,
        carriers: tuple[CarrierEntry, ...] = (),
    ) -> None:
        if (
            not (object_ref and object_ref.strip())
            and not channel
            and not carriers
        ):
            raise ValueError(
                "invalid input envelope: external input requires an object "
                "reference (object_ref / channel / carriers)"
            )

    def _subject_display_name(self, subject_id: str) -> str:
        try:
            profile = self.identities.get(subject_id)
        except KeyError:
            return "匠石"
        return (profile.name or "").strip() or "匠石"

    def _object_display(self, object_id: str | None) -> str:
        if not object_id:
            return "匠石"
        profile = self.profiles.get(object_id) if self.profiles is not None else None
        if profile is None:
            return object_id
        if profile.label:
            if profile.aliases:
                return f"{profile.label}（{'、'.join(profile.aliases)}）"
            return profile.label
        return object_id

    def _unshorten_context_assessment(self, assessment):
        if assessment is None:
            return None
        reverse = {**self._segment_short_map, **self._memory_short_map}
        return replace(
            assessment,
            remove=tuple(reverse.get(item, item) for item in assessment.remove),
            drop_recall=tuple(reverse.get(item, item) for item in assessment.drop_recall),
            focus=tuple(reverse.get(item, item) for item in assessment.focus),
        )

    def _bind_recall_object_ids(
        self,
        requests: Sequence[RecallRequest],
        *,
        speaker_object_id: str | None,
    ) -> tuple[RecallRequest, ...]:
        """只读档案补全召回对象。不新建；模型已填且不是误用说话人 id 则不动。"""
        return tuple(
            self._bind_one_recall(request, speaker_object_id) for request in requests
        )

    def _bind_one_recall(
        self,
        request: RecallRequest,
        speaker_object_id: str | None,
    ) -> RecallRequest:
        existing = self._resolve_recall_object_ids(request.object_ids)
        if existing != request.object_ids:
            request = replace(request, object_ids=existing)
        hit = self._profile_named_in_query(request.query)
        if hit is None:
            return request
        if not existing:
            return replace(request, object_ids=(hit.object_id,))
        if (
            speaker_object_id
            and existing == (speaker_object_id,)
            and hit.object_id != speaker_object_id
        ):
            return replace(request, object_ids=(hit.object_id,))
        return request

    def _resolve_recall_object_ids(self, tokens: Sequence[str]) -> tuple[str, ...]:
        """模型填名字或档案 id 都收；重名名字丢掉，改由 query 绑定。"""
        if self.profiles is None:
            return tuple(str(item).strip() for item in tokens if str(item).strip())
        resolved: list[str] = []
        seen: set[str] = set()
        for raw in tokens:
            text = str(raw or "").strip()
            if not text:
                continue
            profile = self.profiles.get(text)
            if profile is None:
                named = self.profiles.find_by_names(text)
                if len(named) == 1:
                    profile = named[0]
                elif len(named) > 1:
                    continue
            object_id = profile.object_id if profile is not None else text
            if object_id in seen:
                continue
            seen.add(object_id)
            resolved.append(object_id)
        return tuple(resolved)

    def _profile_named_in_query(self, query: str) -> ObjectProfile | None:
        text = (query or "").strip()
        if not text:
            return None
        exact = self.profiles.find_by_names(text)
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            return None
        hay = text.casefold()
        hits: dict[str, ObjectProfile] = {}
        for profile in self.profiles.list():
            names = (profile.label, *profile.aliases)
            for name in names:
                key = name.strip()
                if len(key) < 2:
                    continue
                if key.casefold() in hay:
                    hits[profile.object_id] = profile
                    break
        if len(hits) == 1:
            return next(iter(hits.values()))
        return None

    # ------------------------------------------------------------------
    # 反思（内部活动，委托给反思系统）
    # ------------------------------------------------------------------

    def reflect(self, subject_id: str, prompt: str, *, knowledge_gap: str = '',
                object_id: str | None = None) -> CognitiveContent:
        inner = self.reflection_executor.inner
        if object_id is not None and (not object_id.strip() or not knowledge_gap.strip()):
            raise ValueError("指定人物需要明确的待证缺口和有效的人物编号")
        if knowledge_gap.strip():
            # Explicit pending questions need the durable revision chain even in
            # legacy or shadow mode. Automatic discovery keeps its existing mode.
            if inner.enabled:
                return inner.reflect(subject_id, prompt, knowledge_gap=knowledge_gap.strip(),
                                     object_id=object_id.strip() if object_id is not None else None)
            if object_id is not None:
                raise ValueError("当前自省入口不支持按人物续办")
            return self.reflection.reflect(subject_id, prompt, knowledge_gap=knowledge_gap.strip())
        target = inner if inner.mode() == 2 else self.reflection
        return target.reflect(subject_id, prompt)

    def revisit_introspection(self, subject_id: str, request_id: str, segment_id: str, *,
                              stage: str = 'evidence', suggestion: str | None = None,
                              resolve_knowledge_gap: bool = False) -> IntrospectionRequest:
        """把实际经历交回原题，按需登记为某条建议的采用或观察结果。"""
        return self.reflection_executor.inner.revisit(subject_id, request_id, segment_id,
                                                     stage=stage, suggestion=suggestion,
                                                     resolve_knowledge_gap=resolve_knowledge_gap)

    # -- 300 自省的宿主接口 -------------------------------------------------
    # 钩子只入队；真正跑模型的动作（drain）由宿主在两拍之间调，不进本轮关键路径。

    def introspect_idle(
        self, subject_id: str, *, object_id: str | None = None
    ) -> IntrospectionRequest | None:
        """闲时回顾入口：只入队，不跑模型（何时 drain 由宿主决定）。"""
        inner = self.reflection_executor.inner
        fn = getattr(self.reflection, "enqueue_idle", None)
        try:
            mode = inner.mode()
            if mode == 2:
                requests = inner.scan(subject_id, object_id=object_id)
                return requests[0] if requests else None
            if mode == 1:
                try:
                    inner.scan(subject_id, object_id=object_id, shadow=True)
                except Exception:
                    logger.exception("shadow discovery failed")
            return fn(subject_id, object_id=object_id) if callable(fn) else None
        except Exception:
            logger.exception("introspect_idle failed")
            return None

    def drain_introspection(
        self, subject_id: str | None = None, *, limit: int = 1
    ) -> tuple[IntrospectionRun, ...]:
        """执行已入队的自省（宿主在两拍之间调用；失败不影响正常活动）。"""
        inner = self.reflection_executor.inner
        runs = ()
        fn = getattr(self.reflection, "drain", None)
        try:
            if inner.enabled:
                runs = inner.drain(subject_id, limit=limit)
            if len(runs) < max(1, limit) and callable(fn):
                runs += tuple(fn(subject_id, limit=max(1, limit) - len(runs)) or ())
        except Exception:
            logger.exception("drain_introspection failed")
        return runs

    def _maybe_introspect_after_activity(
        self,
        subject_id: str,
        activity: Activity,
        plan: ResponsePlan,
        action_id: str,
        speaker: SpeakerCandidate | None,
    ) -> None:
        """事件结果钩子：只入队，不等待；自省坏了不能影响本轮。"""
        fn = getattr(self.reflection, "enqueue_from_sources", None)
        if not callable(fn):
            return
        inner = self.reflection_executor.inner
        try:
            mode = inner.mode()
            if mode == 2:
                inner.note_activity(subject_id, activity, plan, action_id, speaker, shadow=False)
                return
            if mode == 1:
                try:
                    inner.note_activity(subject_id, activity, plan, action_id, speaker, shadow=True)
                except Exception:
                    logger.exception("shadow activity discovery failed")
            fn(
                MOMENT_AFTER_ACTIVITY,
                subject_id,
                activity=activity,
                plan=plan,
                action_id=action_id,
                object_id=(speaker.object_id if speaker is not None else None),
            )
        except Exception:
            logger.exception("introspection trigger failed")

    def _reflect_internal(self, subject_id: str, prompt: str) -> CognitiveContent:
        current = self.assemble_current_state(subject_id, prompt)
        recent_history = self.repository.list_history(subject_id, limit=20)
        activity = Activity(
            subject_id=subject_id,
            kind=ActivityKind.INTERNAL,
            trigger=prompt,
        )
        self.repository.add_activity(activity)
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="activity_created",
                content={
                    "activity_id": activity.id,
                    "kind": activity.kind.value,
                    "trigger": activity.trigger,
                    "status": activity.status.value,
                },
                source_ids=(),
            )
        )
        # History now also contains per-input receipts, internal identifiers
        # and confirmation evidence. Keep those out of the legacy prompt.
        def history_line(item):
            details = {k: v for k, v in item.content.items()
                       if k in ('text', 'content', 'label', 'mode', 'status', 'state', 'channel',
                                'medium', 'route', 'response_mode', 'recall_status', 'epistemic_status',
                                'open_question', 'waiting_for') and isinstance(v, str) and v}
            if item.event_type == 'external_input' and isinstance(item.content.get('source'), str):
                details['source'] = item.content['source']
            return f"{item.kind.value}:{item.event_type}:{details}"

        history_text = "\n".join(map(history_line, recent_history))
        from jshi.capabilities import bind, historical
        refs = [row.content.get('activity_id') for row in recent_history]
        response = self.cognition.generate(
            bind(ModelRequest(
                purpose="reflection",
                historical_capabilities=historical(self, subject_id, refs, activity_only=True),
                input_text=f"{prompt}\n近期历史：\n{history_text}",
                subject_state=current.subject_state,
                context=tuple(
                    {"kind": item.kind.value, "content": item.content}
                    for item in current.personal_items
                ),
            ), self)
        )
        reflection = CognitiveContent(
            subject_id=subject_id,
            activity_id=activity.id,
            kind=CognitiveKind.EVALUATION,
            content=response.text,
            epistemic_status=EpistemicStatus.CONSIDERING,
            evidence_kind=EvidenceKind.COGNITIVE_REASONING,
            source_ids=tuple(item.id for item in recent_history),
            model=response.model,
        )
        self.repository.add_cognitive_content(reflection)
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="reflection",
                content={
                    "activity_id": activity.id,
                    "cognitive_content_id": reflection.id,
                    "content": reflection.content,
                    "epistemic_status": reflection.epistemic_status.value,
                },
                source_ids=reflection.source_ids,
            )
        )
        self.activity_close.close(
            subject_id,
            activity.id,
            final_response_statuses=(),
            action_id="",
            reason="internal_activity_finished",
        )
        return reflection

    # ------------------------------------------------------------------
    # 状态迁移与个人内容
    # ------------------------------------------------------------------

    def transition_cognition(
        self,
        content_id: str,
        to_status: EpistemicStatus,
        reason: str,
        source_ids: tuple[str, ...] = (),
    ) -> CognitiveContent:
        current = self.repository.get_cognitive_content(content_id)
        allowed = ALLOWED_EPISTEMIC_TRANSITIONS[current.epistemic_status]
        if to_status not in allowed:
            raise ValueError(
                f"Invalid epistemic transition: "
                f"{current.epistemic_status.value} -> {to_status.value}"
            )
        transition = StateTransition(
            subject_id=current.subject_id,
            target_type="cognitive_content",
            target_id=current.id,
            from_state=current.epistemic_status.value,
            to_state=to_status.value,
            reason=reason,
            source_ids=source_ids,
        )
        updated = self.repository.update_epistemic_status(content_id, to_status)
        self.repository.add_transition(transition)
        delta = {"cognitive_content_id": content_id, "from": transition.from_state,
                 "to": transition.to_state, "reason": reason}
        refs = (transition.id, *source_ids)
        segment = self.activity_ledger.append_subject_state(current.subject_id, state_delta=delta, source_ids=refs)
        record = HistoryRecord(
            subject_id=current.subject_id, kind=HistoryKind.SUBJECT, event_type="epistemic_transition",
            content=dict(delta, segment_id=segment.segment_id), source_ids=refs, created_at=transition.created_at,
        )
        self.repository.add_history(record)
        try:
            self.reflection_executor.inner.note_revision(record, current)
        except Exception:
            logger.exception("failed to record revised cognition for discovery")
        return updated

    def add_personal_item(
        self,
        subject_id: str,
        kind: PersonalKind,
        content: str,
        source_ids: tuple[str, ...] = (),
        importance: float = 1.0,
        *,
        level: str = "中",
        entry_type: str = "",
    ) -> PersonalItem:
        if kind is PersonalKind.VALUE:
            raise ValueError(
                "价值观与边界须走 100（import-values / propose-value），"
                "不要用 add-personal"
            )
        metadata: dict[str, object] = {}
        if importance != 1.0:
            metadata["importance"] = importance
        item = PersonalItem(
            subject_id=subject_id,
            kind=kind,
            content=content,
            source_ids=source_ids,
            metadata=metadata,
            level=level,
            entry_type=entry_type,
        )
        self.repository.add_personal_item(item)
        self.repository.add_history(
            HistoryRecord(
                subject_id=subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="personal_item_created",
                content={
                    "personal_item_id": item.id,
                    "kind": item.kind.value,
                    "content": item.content,
                },
                source_ids=source_ids,
            )
        )
        return item

    def close_personal_item(
        self, item_id: str, status: PersonalStatus, reason: str
    ) -> PersonalItem:
        if status is PersonalStatus.ACTIVE:
            raise ValueError("Closing a personal item requires a non-active status")
        current = self.repository.get_personal_item(item_id)
        updated = self.repository.update_personal_status(item_id, status)
        transition = StateTransition(
            subject_id=current.subject_id,
            target_type="personal_item",
            target_id=item_id,
            from_state=current.status.value,
            to_state=status.value,
            reason=reason,
        )
        self.repository.add_transition(transition)
        self.repository.add_history(
            HistoryRecord(
                subject_id=current.subject_id,
                kind=HistoryKind.SUBJECT,
                event_type="personal_item_closed",
                content={
                    "personal_item_id": item_id,
                    "kind": current.kind.value,
                    "to": status.value,
                    "reason": reason,
                },
                source_ids=(transition.id,),
            )
        )
        return updated
