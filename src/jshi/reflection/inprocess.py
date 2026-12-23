"""300 引擎（进程内）：探测器 → 判定气口 → 入队 → 现场 → 六问 → 落记录。

一次触发 = 一条自己的 04 ``kind=internal`` 活动，彼此不等待，也不等主流程（设计 §3.4）。

- ``enqueue_from_sources``：只入队，**不跑模型**（主流程钩子只调它）；
- ``drain``：同步执行口，由宿主在**两拍之间**调用（CLI 每轮之后 / ``introspect-idle`` / 测试）；
  常驻 daemon worker 见《方案 300》§5.10；
- ``reflect``：人工同步入口（CLI / 旧测试），直接跑完并返回 ``CognitiveContent``；
- ``assess``：**判定层气口**（投入 × 及时性由个人世界 + 心智决定，机制待完善，设计 §11-C15）；
  为 ``None`` 时用触发源默认值。
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any, Callable, Sequence

from jshi.core.contracts import Provenance, SubjectState
from jshi.core.params import introspection_enabled
from jshi.models import ModelPort, ModelRequest

from .port import (
    MOMENT_IDLE,
    NOT_EVALUATED,
    NO_MATERIAL,
    IntrospectionAnswer,
    IntrospectionLevel,
    IntrospectionPort,
    IntrospectionRequest,
    IntrospectionRun,
    IntrospectionScene,
    IntrospectionStatus,
    IntrospectionTrigger,
    IntrospectionUrgency,
    SourceContext,
    level_rank,
    utc_now,
)
from .queue import IntrospectionQueue
from jshi.models.review_budget import ReviewDeferred
from .runner import run_introspection
from .scene import build_scene, freeze_question_materials, person_codes, render_scene
from .sources import default_sources, detect

logger = logging.getLogger(__name__)

AssessFn = Callable[[IntrospectionRequest], IntrospectionRequest]


class InProcessReflection(IntrospectionPort):
    """300 的最小完整实现（本刀：三个代表性源 + 六问 + 候选占位）。"""

    name = "in-process-reflection"

    def __init__(
        self,
        process: object,
        *,
        model: ModelPort | None = None,
        skill: object | None = None,
        sources: Sequence[object] | None = None,
        enabled: bool | None = None,
        queue: IntrospectionQueue | None = None,
        subject_state_factory: Callable[[str], SubjectState] | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._process = process
        self.repository = process.repository
        self.ledger = process.activity_ledger
        self.memory = getattr(process, "memory", None)
        self.hang_store = getattr(process, "hang_store", None)
        self._activity_close = process.activity_close
        self._owners = getattr(getattr(process, 'reflection_memory', None), 'questions', None)
        self._enabled = introspection_enabled() if enabled is None else bool(enabled)
        self._now = now
        self._model = model if model is not None else getattr(process, "cognition", None)
        self._skill = skill
        if self._skill is None and self._model is not None:
            # 懒导入：避免 reflection ↔ jshi.skill 的模块级环
            from jshi.skill import IntrospectionSkill

            self._skill = IntrospectionSkill(self._model)
        self._sources: tuple[object, ...] = (
            tuple(sources) if sources is not None else default_sources()
        )
        self.queue = queue or IntrospectionQueue(now=now)
        self._subject_state_factory = subject_state_factory
        # 判定层气口：为 None 时用触发源默认值（设计 §11-C15）
        self.assess: AssessFn | None = None
        self.should_yield = lambda: False

    # ------------------------------------------------------------------
    # 入队（主流程钩子只走这里，不跑模型）
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    def detect(
        self,
        moment: str,
        subject_id: str,
        *,
        activity: object | None = None,
        plan: object | None = None,
        action_id: str = "",
        object_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[IntrospectionRequest, ...]:
        context = SourceContext(
            subject_id=subject_id,
            moment=moment,
            now=now or self._now(),
            repository=self.repository,
            ledger=self.ledger,
            memory=self.memory,
            hang_store=self.hang_store,
            activity=activity,
            plan=plan,
            action_id=action_id,
            object_id=object_id,
            source_owners=self._owners,
        )
        try:
            return detect(tuple(self._sources), moment, context)
        except Exception:
            logger.exception("introspection detect failed")
            return ()

    def enqueue(self, request: IntrospectionRequest) -> IntrospectionStatus:
        if not self._enabled:
            self._record_dropped(request, "disabled")
            return IntrospectionStatus.DROPPED
        request = self._assess(request)
        if self._owners is not None:
            result = self._owners.enqueue_legacy(request, self.queue)
        else:
            result = self.queue.enqueue(request)
        if result.status is IntrospectionStatus.QUEUED:
            self._record_queued(request)
            if result.evicted is not None:
                self._record_dropped(result.evicted, "queue_full")
        else:
            self._record_dropped(request, result.reason or "dropped")
        return result.status

    def enqueue_from_sources(
        self,
        moment: str,
        subject_id: str,
        **context: Any,
    ) -> tuple[IntrospectionRequest, ...]:
        accepted: list[IntrospectionRequest] = []
        for request in self.detect(moment, subject_id, **context):
            if self.enqueue(request) is IntrospectionStatus.QUEUED:
                accepted.append(request)
        return tuple(accepted)

    def enqueue_idle(
        self, subject_id: str, *, object_id: str | None = None
    ) -> IntrospectionRequest | None:
        accepted = self.enqueue_from_sources(
            MOMENT_IDLE, subject_id, object_id=object_id
        )
        return accepted[0] if accepted else None

    # ------------------------------------------------------------------
    # 执行（宿主在两拍之间调）
    # ------------------------------------------------------------------

    def drain(
        self, subject_id: str | None = None, *, limit: int = 1
    ) -> tuple[IntrospectionRun, ...]:
        runs: list[IntrospectionRun] = []
        for _ in range(max(1, int(limit))):
            request = self.queue.pop_next(subject_id)
            if self._owners is not None:
                if request is not None:
                    adopted = self._owners.enqueue_legacy(request, self.queue, already_queued=True)
                    tracked = adopted is not None
                else:
                    tracked = True
                if tracked:
                    work = self._owners.claim_legacy(subject_id, request)
                    if work is None:
                        continue
                    request, token = work
                    done = False
                    try:
                        run = self._run(request, job_key='legacy:' + request.request_id)
                        done = run.status in (IntrospectionStatus.DONE, IntrospectionStatus.DROPPED)
                        runs.append(run)
                    finally:
                        self._owners.finish_legacy(request, token, done=done)
                    continue
            if request is None:
                break
            runs.append(self._run(request))
        return tuple(runs)

    def reflect(self, subject_id: str, prompt: str, *, knowledge_gap: str = '') -> Any:
        """人工触发：同步跑完，返回 ``CognitiveContent``（CLI / 旧测试入口）。"""
        text = (prompt or "").strip()
        request = IntrospectionRequest(
            subject_id=subject_id,
            trigger=IntrospectionTrigger.MANUAL,
            entry_ref=f"manual:{text[:40] or 'introspection'}",
            entry_at=self._now(),
            entry_text=text,
            level=IntrospectionLevel.HIGH,
            urgency=IntrospectionUrgency.URGENT,
            origin="cli",
            evidence={'knowledge_gap': knowledge_gap} if knowledge_gap else {},
        )
        self._record_queued(request)
        run = self._run(request)
        if not run.cognitive_content_id:
            raise RuntimeError(f"introspection produced no content: {run.reason}")
        return self.repository.get_cognitive_content(run.cognitive_content_id)

    # ------------------------------------------------------------------
    # 内部：一次自省
    # ------------------------------------------------------------------

    def _run(self, request: IntrospectionRequest, *, job_key=None) -> IntrospectionRun:
        scene = build_scene(
            request,
            ledger=self.ledger,
            memory=self.memory,
        )
        if scene is None and not _allows_empty_material(request):
            self.queue.finish(request)
            self._record_dropped(request, "no_material")
            return IntrospectionRun(
                request=request,
                scene_source_ids=(),
                answer=IntrospectionAnswer(what=NO_MATERIAL, mode="rule"),
                activity_id="",
                cognitive_content_id="",
                status=IntrospectionStatus.DROPPED,
                reason="no_material",
            )
        if scene is None:
            scene = _empty_scene(request)

        if self.should_yield():
            return self._defer(request, scene)
        try:
            answer = self._answer(request, scene)
        except ReviewDeferred:
            return self._defer(request, scene)
        if self.should_yield():
            return self._defer(request, scene)
        try:
            run = run_introspection(
                request=request,
                scene=scene,
                answer=answer,
                repository=self.repository,
                activity_close=self._activity_close,
                model_tag=self._model_tag(answer),
                job_key=job_key,
                result_evaluator=getattr(self._process, 'reflection_result_evaluator', None),
            )
        except Exception:
            logger.exception("introspection run failed")
            self.queue.finish(request)
            return IntrospectionRun(
                request=request,
                scene_source_ids=scene.source_ids,
                answer=answer,
                activity_id="",
                cognitive_content_id="",
                status=IntrospectionStatus.FAILED,
                reason="run_failed",
            )
        self.queue.finish(request)
        executor = getattr(self._process, 'reflection_executor', None)
        if executor is not None and 'learn' in run.outlets:
            executor.queue_behavior_result(run, scene)
        return run

    def _defer(self, request, scene):
        self.queue.defer(request)
        return IntrospectionRun(request=request, scene_source_ids=scene.source_ids,
            answer=IntrospectionAnswer(mode='deferred'), activity_id='', cognitive_content_id='',
            status=IntrospectionStatus.QUEUED, reason='conversation_priority')

    def collect_question(self, request: IntrospectionRequest) -> dict:
        frozen = freeze_question_materials(request, self.ledger, self.memory, self.repository)
        from jshi.capabilities import historical, scene_refs
        ids = [row[0] for row in frozen['references'].values()]
        lookup = getattr(self.ledger, 'source_segments', None)
        selected_ids = [request.entry_ref[8:]] if request.entry_ref.startswith('segment:') else ids
        segments = (lookup(request.subject_id, selected_ids) if lookup
                    else self.ledger.list_experiences(request.subject_id))
        refs = scene_refs(request, segments, ids, scoped=True)
        frozen['historical_capabilities'] = historical(self._process, request.subject_id, refs)
        return frozen

    def prepare_question(self, request: IntrospectionRequest, *, collected=None) -> dict:
        """Compute a replayable answer without publishing any candidate or subject history."""
        if collected is None:
            collected = self.collect_question(request)
        if collected["subject"] != request.subject_id or collected["request_id"] != request.request_id:
            raise ValueError("question snapshot does not match the request")
        refs = collected["references"]
        scene = IntrospectionScene(request=request, window=(request.entry_at, request.entry_at),
                                   text=collected["text"], source_ids=tuple(row[0] for row in refs.values()),
                                   historical_capabilities=collected.get("historical_capabilities", ""))
        counts = collected["counts"]
        recall_question = request.origin == "recall_reprocess"
        insufficient = request.evidence.get("knowledge_rejected") or (recall_question and not counts["M"]) or (
            not refs and request.trigger != IntrospectionTrigger.MANUAL)
        if insufficient:
            answer = IntrospectionAnswer(what=NO_MATERIAL, mode="rule", waiting_for="可核对的原始材料")
        elif self._skill is None or request.level == IntrospectionLevel.LOW:
            answer = replace(_rule_answer(request, scene), what=(
                f"{request.entry_text}；现场 {counts['E']} 段，回溯 {counts['M']} 条，工具回报 {counts['T']} 条。"))
        else:
            answer = self._model_answer(request, scene, collected["actors"])
        # Only cited conclusions proceed to evaluation. Open questions stay in the history.
        pending = {answer.open_question.strip(), answer.waiting_for.strip(), ""}
        candidates = tuple(
            item for item in answer.candidates
            if isinstance(item.get("content"), str) and item["content"].strip() not in pending
            and isinstance(item.get("source_refs"), list) and item["source_refs"]
            and all(isinstance(code, str) and code in refs for code in item["source_refs"])
            and (not recall_question or any(code.startswith("M") for code in item["source_refs"]))
        )
        answer = replace(answer, candidates=candidates)
        if collected["missing"] and not answer.waiting_for:
            answer = replace(answer, waiting_for="未呈现的指定原件")
        person_refs = collected["actors"]
        cited_people = {person for people in collected.get("participants", {}).values() for person in people}
        cited_people.update(row[2] for row in refs.values() if row[2])
        if answer.interaction_need and answer.interaction_need.get("object_id") not in set(person_refs) & cited_people:
            answer = replace(answer, interaction_need=None)
        evaluator = getattr(self._process, "reflection_result_evaluator", None)
        executor = getattr(self._process, "reflection_executor", None)
        proposals = []
        if request.evidence.get('knowledge_gap'):
            answer = replace(answer, waiting_for=answer.waiting_for or "待补充背景知识")
        elif executor and evaluator and "learn" in evaluator.behavior_outlets(answer):
            proposals = executor.behavior_proposals(request, answer, refs)
        return {
            "request_id": request.request_id, "subject": request.subject_id,
            "knowledge_blocked": bool(request.evidence.get("knowledge_gap")),
            "answer": asdict(answer), "proposals": proposals, "model_tag": self._model_tag(answer),
            "source_ids": list(scene.source_ids), "state": "waiting" if answer.open_question or answer.waiting_for else "done",
            "coverage": {"request_id": request.request_id, "segments": counts["E"],
                         **{k: request.evidence[k] for k in ("knowledge_resolution", "knowledge_rejected")
                            if k in request.evidence},
                         "recalled": counts["M"], "tool_results": counts["T"],
                         "references": {code: row[0] for code, row in refs.items()}, "missing": collected["missing"],
                         "partial": collected.get("partial", []),
                         "open_question": answer.open_question, "waiting_for": answer.waiting_for,
                         "model_visible_refs": list(refs) if answer.mode in {"model", "fallback"} else []},
        }

    def publish_question(self, request, frozen, *, job_key):
        if frozen["subject"] != request.subject_id or frozen["request_id"] != request.request_id:
            raise ValueError("frozen answer does not match the request")
        scene = IntrospectionScene(request=request, window=(request.entry_at, request.entry_at),
                                   source_ids=tuple(frozen["source_ids"]))
        return run_introspection(
            request=request, scene=scene, answer=IntrospectionAnswer(**frozen["answer"]),
            repository=self.repository, activity_close=self._activity_close, model_tag=frozen["model_tag"],
            result_evaluator=getattr(self._process, "reflection_result_evaluator", None),
            job_key=job_key, coverage=frozen["coverage"],
        )

    def _answer(
        self, request: IntrospectionRequest, scene: IntrospectionScene
    ) -> IntrospectionAnswer:
        if self._skill is None or level_rank(request.level) <= level_rank(
            IntrospectionLevel.LOW
        ):
            return _rule_answer(request, scene)
        try:
            return self._model_answer(request, scene, person_codes(request, scene.segments, scene.recalled),
                                      accept_legacy_ids=True)
        except ReviewDeferred:
            raise
        except Exception:
            logger.exception("introspection skill failed")
            return IntrospectionAnswer(
                what="（自省失败：模型调用出错）",
                degraded=True,
                mode="fallback",
            )

    def _model_answer(self, request, scene, codes, *, accept_legacy_ids=False):
        answer = self._skill.run(self._model_request(request, scene))
        interaction = answer.interaction_need
        if interaction and interaction.get("object_id"):
            actors = {code: person for person, code in codes.items()}
            target = interaction["object_id"]
            if target in actors:
                answer = replace(answer, interaction_need=dict(interaction, object_id=actors[target]))
            elif not accept_legacy_ids or target not in codes:
                answer = replace(answer, interaction_need=None)
        return answer

    def _model_request(
        self, request: IntrospectionRequest, scene: IntrospectionScene
    ) -> ModelRequest:
        from jshi.capabilities import bind, historical, scene_refs
        past = scene.historical_capabilities
        if past is None:
            refs = scene_refs(request, scene.segments, scene.source_ids, scoped=True)
            past = historical(self._process, request.subject_id, refs)
        return bind(ModelRequest(
            purpose="introspection", historical_capabilities=past,
            input_text=scene.text,
            subject_state=self._subject_state(request.subject_id),
        ), self._process)

    def _subject_state(self, subject_id: str) -> SubjectState:
        if self._subject_state_factory is not None:
            return self._subject_state_factory(subject_id)
        return SubjectState(
            subject_id=subject_id,
            identity_summary="",
            current_stance="",
            provenance=Provenance(source="introspection"),
        )

    def _assess(self, request: IntrospectionRequest) -> IntrospectionRequest:
        if self.assess is None:
            return request
        try:
            assessed = self.assess(request)
        except Exception:
            logger.exception("introspection assess failed")
            return request
        return assessed or request

    def _model_tag(self, answer: IntrospectionAnswer) -> str:
        if answer.mode != "model" or self._skill is None:
            return ""
        return str(getattr(self._skill, "model_tag", "") or "")

    # ------------------------------------------------------------------
    # 内部：历史记录
    # ------------------------------------------------------------------

    def _record_queued(self, request: IntrospectionRequest) -> None:
        self._record("introspection_queued", request, extra=None)

    def _record_dropped(self, request: IntrospectionRequest, reason: str) -> None:
        self._record("introspection_dropped", request, extra={"reason": reason})

    def _record(
        self,
        event_type: str,
        request: IntrospectionRequest,
        *,
        extra: dict[str, Any] | None,
    ) -> None:
        # 延迟导入：避免 reflection → jshi.subject.__init__ → process → reflection 的环
        from jshi.subject.domain import HistoryKind, HistoryRecord

        content: dict[str, Any] = {
            "request_id": request.request_id,
            "trigger": request.trigger.value,
            "entry_ref": request.entry_ref,
            "entry_at": request.entry_at.isoformat(),
            "level": request.level.value,
            "urgency": request.urgency.value,
            "object_id": request.object_id,
            "origin": request.origin,
            "evidence": _json_safe(dict(request.evidence)),
        }
        if extra:
            content.update(extra)
        self.repository.add_history(
            HistoryRecord(
                subject_id=request.subject_id,
                kind=HistoryKind.SUBJECT,
                event_type=event_type,
                content=content,
                source_ids=(request.request_id,),
            )
        )


def _allows_empty_material(request: IntrospectionRequest) -> bool:
    """材料不足时还跑不跑：人工/急件跑（降级），其余不做（设计 §4.1：不硬编）。"""
    return request.trigger is IntrospectionTrigger.MANUAL or (
        request.urgency is IntrospectionUrgency.URGENT
    )


def _empty_scene(request: IntrospectionRequest) -> IntrospectionScene:
    window = (request.entry_at, request.entry_at)
    return IntrospectionScene(
        request=request,
        window=window,
        text=render_scene(request, (), (), window) + "\n（材料不足：本条没有可用经历与召回）",
    )


def _rule_answer(
    request: IntrospectionRequest, scene: IntrospectionScene
) -> IntrospectionAnswer:
    """低档（不调模型）：步骤不减、深度可变 —— ①② 给规则摘要，其余标未评。"""
    summary = (
        f"条目 {request.entry_ref}：{request.entry_text or '（无条目文本）'}；"
        f"现场 {len(scene.segments)} 段、回溯 {len(scene.recalled)} 条。"
    )
    return IntrospectionAnswer(
        what=summary,
        choice_and_result=NOT_EVALUATED,
        why=NOT_EVALUATED,
        better=NOT_EVALUATED,
        next_time=NOT_EVALUATED,
        mode="rule",
        degraded=False,
    )


def _json_safe(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)
