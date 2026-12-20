"""记挂账本（210）：建任务、写反馈、按对象列出、注销。

只收阶段性事实，不包装、不策划。``visible`` / ``summary`` 由 200 写回。
读旧键 ``notify_caller`` 当作 ``visible``。存储与 ``subject.sqlite3`` 分开。
"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
from contextvars import ContextVar

import json
import logging
import os
import threading
import time
from weakref import WeakMethod
from uuid import NAMESPACE_URL, uuid5
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .contract import (
    FeedbackKind,
    ToolEstimate,
    ToolFeedback,
    ToolProgress,
    ToolResult,
    ToolStatus,
    new_id,
    utc_now,
)
from .stage import ToolStageEvent

logger = logging.getLogger(__name__)

OPEN_LIST_CAP = 8
# 账本文件上限；超过一半就压缩成每本一行，压缩后仍超上限则丢最旧的已结束记挂。
HANG_FILE_MAX_BYTES = 300 * 1024 * 1024
# 每本记挂保留的 05 回应条数（只留最近的）。
HANG_MAX_RESPONSES = 20
NOTE_MAX_CHARS = 80
PROGRESS_NOTE_MAX_CHARS = 30
NEED_MIN_CHARS = 2


@dataclass(frozen=True)
class HangRecord:
    task_id: str
    request_id: str
    subject_id: str
    object_id: str
    origin: str = "external_05"
    status: str = "open"  # open | notified（终态可见包装后）| cancelled
    need: str = ""
    template: str = ""
    command: str = ""
    kind: str = "use"  # use | create | propose
    field_ref: Mapping[str, str] = field(default_factory=dict)
    # 这次调用的参数。判断「同一件事是否已经跑过」要靠它；
    # 不看参数就只剩 need 文本可比，措辞一变就判不出来。
    params: Mapping[str, Any] = field(default_factory=dict)
    # 多工具计划身份（单工具为空）。计划态本身只在 200 内存里，不落盘；
    # 这几个字段是给包装、调试与「这一步是计划里的第几步」用的。
    plan_id: str = ""
    step_id: str = ""
    plan_mode: str = ""
    depends_on: tuple[str, ...] = ()
    plan_index: int = 0
    plan_total: int = 0
    note: str = ""
    feedback: tuple[ToolFeedback, ...] = ()
    stages: tuple[ToolStageEvent, ...] = ()
    visible: bool = False
    summary: str = ""
    wrap_meta: Mapping[str, str] = field(default_factory=dict)
    meta: Mapping[str, str] = field(default_factory=dict)
    # 送达标记：该条工具材料已进入对象主流程，避免同一进度重复作为新信息呈现。
    delivered_at: datetime | None = None
    # 送入主流程时的正文；当前主路径不写片场，因此通常为空。
    delivered_block: str = ""
    # 05 对这一次工具反馈的回应（回写，只增）：{"turn", "mode", "reply", "action", "text"}。
    responses: tuple[Mapping[str, Any], ...] = ()
    # 最近一次工具侧变化（反馈、阶段、包装、注销）；回写与送达标记不改它。
    updated_at: datetime = field(default_factory=utc_now)
    created_at: datetime = field(default_factory=utc_now)
    # Journal positions for committed RESULT feedback, keyed by its index in feedback.
    result_positions: Mapping[str, int] = field(default_factory=dict, compare=False, repr=False)


def truncate_note(need: str, limit: int = NOTE_MAX_CHARS) -> str:
    text = (need or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit]


def is_stage_fact(item: ToolFeedback) -> bool:
    """有内容的阶段性成果或终态。无文本的 start 心跳不算。"""
    if item.kind is FeedbackKind.RESULT and item.result is not None:
        return True
    if item.kind is FeedbackKind.PROGRESS and item.progress is not None:
        return bool((item.progress.partial or "").strip())
    return False


def rule_wrap_from_item(item: ToolFeedback) -> tuple[bool, str] | None:
    """无包装 skill 时的占位：非拒绝的 RESULT → 完整可见结果。

    只留功能性内容，不附加耗时 / token 等技术参数。终态结果不能截断，
    否则它会成为下游唯一看得见的内容。
    """
    if item.kind is not FeedbackKind.RESULT or item.result is None:
        return None
    if item.result.status is ToolStatus.REJECTED:
        return None
    raw = item.result.result
    content = raw.get("content") if isinstance(raw, Mapping) else None
    if isinstance(content, str):
        text = content.strip()
    elif content is not None:
        text = json.dumps(content, ensure_ascii=False, default=str)
    elif raw:
        text = json.dumps(dict(raw), ensure_ascii=False, default=str)
    else:
        text = (item.result.summary or item.result.error or "").strip()
    if not text:
        text = item.result.status.value
    return True, text


def _feedback_to_dict(item: ToolFeedback) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": item.event_id,
        "request_id": item.request_id,
        "kind": item.kind.value,
        "at": item.at.isoformat(),
        "version": item.version,
        "meta": dict(item.meta),
    }
    if item.estimate is not None:
        estimate = item.estimate
        payload["estimate"] = {
            "cost_est": estimate.cost_est,
            "time_est_ms": estimate.time_est_ms,
            "resource_est": dict(estimate.resource_est),
            "benefit": estimate.benefit,
            "downside": estimate.downside,
            "need_confirm": estimate.need_confirm,
        }
    if item.progress is not None:
        progress = item.progress
        payload["progress"] = {
            "stage": progress.stage,
            "step": progress.step,
            "partial": progress.partial,
            "cost_used": progress.cost_used,
            "time_used_ms": progress.time_used_ms,
            "resource_used": dict(progress.resource_used),
            "note": progress.note,
        }
    if item.result is not None:
        result = item.result
        payload["result"] = {
            "status": result.status.value,
            "result": dict(result.result),
            "summary": result.summary,
            "ideal": result.ideal,
            "ideal_note": result.ideal_note,
            "cost": result.cost,
            "time_ms": result.time_ms,
            "resource": dict(result.resource),
            "execution": [dict(step) for step in result.execution],
            "error": result.error,
        }
    return payload


def _dt(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw
    text = str(raw or "").strip()
    if not text:
        return utc_now()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return utc_now()


def _feedback_from_dict(data: Mapping[str, Any], fallback_identity: str = "") -> ToolFeedback:
    estimate = None
    raw_est = data.get("estimate")
    if isinstance(raw_est, Mapping):
        estimate = ToolEstimate(
            cost_est=raw_est.get("cost_est"),
            time_est_ms=raw_est.get("time_est_ms"),
            resource_est=dict(raw_est.get("resource_est") or {}),
            benefit=str(raw_est.get("benefit") or ""),
            downside=str(raw_est.get("downside") or ""),
            need_confirm=bool(raw_est.get("need_confirm", False)),
        )
    progress = None
    raw_prog = data.get("progress")
    if isinstance(raw_prog, Mapping):
        progress = ToolProgress(
            stage=str(raw_prog.get("stage") or ""),
            step=str(raw_prog.get("step") or ""),
            partial=str(raw_prog.get("partial") or ""),
            cost_used=raw_prog.get("cost_used"),
            time_used_ms=raw_prog.get("time_used_ms"),
            resource_used=dict(raw_prog.get("resource_used") or {}),
            note=str(raw_prog.get("note") or ""),
        )
    result = None
    raw_res = data.get("result")
    if isinstance(raw_res, Mapping):
        status_raw = str(raw_res.get("status") or ToolStatus.FAILED.value)
        try:
            status = ToolStatus(status_raw)
        except ValueError:
            status = ToolStatus.FAILED
        result = ToolResult(
            status=status,
            result=dict(raw_res.get("result") or {}),
            summary=str(raw_res.get("summary") or ""),
            ideal=bool(raw_res.get("ideal", False)),
            ideal_note=str(raw_res.get("ideal_note") or ""),
            cost=raw_res.get("cost"),
            time_ms=raw_res.get("time_ms"),
            resource=dict(raw_res.get("resource") or {}),
            execution=tuple(
                dict(step) for step in (raw_res.get("execution") or ()) if isinstance(step, Mapping)
            ),
            error=str(raw_res.get("error") or ""),
        )
    kind_raw = str(data.get("kind") or FeedbackKind.RESULT.value)
    try:
        kind = FeedbackKind(kind_raw)
    except ValueError:
        kind = FeedbackKind.RESULT
    meta = dict(data["meta"]) if isinstance(data.get("meta"), Mapping) else {}
    try:
        known_time = datetime.fromisoformat(str(data.get("at") or "")).utcoffset() is not None
    except ValueError:
        known_time = False
    if not known_time:
        meta["recorded_time_unknown"] = True
    return ToolFeedback(
        event_id=str(data.get("event_id") or uuid5(NAMESPACE_URL, fallback_identity)),
        request_id=str(data.get("request_id") or ""),
        kind=kind,
        at=_dt(data.get("at")),
        version=str(data.get("version") or "v1"),
        estimate=estimate,
        progress=progress,
        result=result,
        meta=meta,
    )


def _record_to_dict(record: HangRecord) -> dict[str, Any]:
    return {
        "task_id": record.task_id,
        "request_id": record.request_id,
        "subject_id": record.subject_id,
        "object_id": record.object_id,
        "origin": record.origin,
        "status": record.status,
        "need": record.need,
        "template": record.template,
        "command": record.command,
        "kind": record.kind,
        "field_ref": dict(record.field_ref),
        "params": dict(record.params),
        "plan_id": record.plan_id,
        "step_id": record.step_id,
        "plan_mode": record.plan_mode,
        "depends_on": list(record.depends_on),
        "plan_index": record.plan_index,
        "plan_total": record.plan_total,
        "note": record.note,
        "feedback": [_feedback_to_dict(item) for item in record.feedback],
        "result_positions": dict(record.result_positions),
        "stages": [stage.as_dict() for stage in record.stages],
        "visible": record.visible,
        "summary": record.summary,
        "wrap_meta": dict(record.wrap_meta),
        "meta": dict(record.meta),
        "delivered_at": record.delivered_at.isoformat() if record.delivered_at else "",
        "delivered_block": record.delivered_block,
        "responses": [dict(item) for item in record.responses],
        "updated_at": record.updated_at.isoformat(),
        "created_at": record.created_at.isoformat(),
    }


def _record_from_dict(data: Mapping[str, Any]) -> HangRecord:
    feedback = tuple(
        _feedback_from_dict(item, f"jshi/tool-feedback/{data.get('task_id')}/{i}")
        for i, item in enumerate(data.get("feedback") or ())
        if isinstance(item, Mapping)
    )
    stages = tuple(
        ToolStageEvent.from_dict(item)
        for item in (data.get("stages") or ())
        if isinstance(item, Mapping)
    )
    field_ref = data.get("field_ref") or {}
    if not isinstance(field_ref, Mapping):
        field_ref = {}
    params = data.get("params") or {}
    if not isinstance(params, Mapping):
        params = {}
    wrap_meta = data.get("wrap_meta") or {}
    if not isinstance(wrap_meta, Mapping):
        wrap_meta = {}
    meta = data.get("meta") or {}
    if not isinstance(meta, Mapping):
        meta = {}
    visible = bool(data.get("visible", data.get("notify_caller", False)))
    return HangRecord(
        task_id=str(data.get("task_id") or new_id()),
        request_id=str(data.get("request_id") or ""),
        subject_id=str(data.get("subject_id") or ""),
        object_id=str(data.get("object_id") or ""),
        origin=str(data.get("origin") or "external_05"),
        status=str(data.get("status") or "open"),
        need=str(data.get("need") or ""),
        template=str(data.get("template") or ""),
        command=str(data.get("command") or ""),
        kind=str(data.get("kind") or "use"),
        field_ref={str(key): str(value) for key, value in field_ref.items()},
        params=dict(params),
        plan_id=str(data.get("plan_id") or ""),
        step_id=str(data.get("step_id") or ""),
        plan_mode=str(data.get("plan_mode") or ""),
        depends_on=tuple(
            str(item) for item in (data.get("depends_on") or ()) if str(item or "").strip()
        ),
        plan_index=int(data.get("plan_index") or 0),
        plan_total=int(data.get("plan_total") or 0),
        note=str(data.get("note") or ""),
        feedback=feedback,
        stages=stages,
        visible=visible,
        summary=str(data.get("summary") or ""),
        wrap_meta={str(key): str(value) for key, value in wrap_meta.items()},
        meta={str(key): str(value) for key, value in meta.items()},
        delivered_at=(
            _dt(data["delivered_at"]) if str(data.get("delivered_at") or "").strip() else None
        ),
        delivered_block=str(data.get("delivered_block") or ""),
        responses=tuple(
            {str(key): value for key, value in item.items()}
            for item in (data.get("responses") or ())
            if isinstance(item, Mapping)
        ),
        updated_at=_dt(data.get("updated_at")),
        created_at=_created_at(data),
        result_positions=dict(data.get("result_positions") or {}),
    )


def _created_at(data: Mapping[str, Any]) -> datetime:
    """旧行没有 created_at：取最早的阶段/反馈时间，再退到 updated_at。"""
    if str(data.get("created_at") or "").strip():
        return _dt(data["created_at"])
    stamps = [
        _dt(item.get(field_name))
        for key, field_name in (("stages", "created_at"), ("feedback", "at"))
        for item in (data.get(key) or ())
        if isinstance(item, Mapping) and str(item.get(field_name) or "").strip()
    ]
    return min(stamps) if stamps else _dt(data.get("updated_at"))


class HangStore:
    """jsonl 记挂账本。崩溃可丢进行中的子进程，账本行仍在。"""

    def __init__(
        self,
        path: str | Path,
        *,
        max_bytes: int = HANG_FILE_MAX_BYTES,
        max_responses: int = HANG_MAX_RESPONSES,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._records: dict[str, HangRecord] = {}
        self._owner_projection = ContextVar(f"hang_owner_{id(self)}", default=None)
        self._read_snapshot = ContextVar(f"hang_snapshot_{id(self)}", default=None)
        self._max_bytes = max(1, int(max_bytes))
        self._max_responses = max(1, int(max_responses))
        self._lines = 0
        self._bytes = 0
        self._result_index: dict[str, list[tuple[int, str, int]]] = {}
        self._last_result_position = 0
        self._result_listeners = []
        self._load()
        self._index_existing_results()
        if self._needs_compaction():
            with self._lock:
                self._compact()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        text = self.path.read_text(encoding="utf-8")
        for line in text.splitlines():
            raw = line.strip()
            if not raw:
                continue
            self._lines += 1
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            record = _record_from_dict(data)
            self._records[record.task_id] = record
        self._bytes = self.path.stat().st_size

    def _index_existing_results(self):
        # Legacy feedback has no receipt cursor. Assign it in stable order once on
        # load; ordinary subsequent writes/compaction persist those positions too.
        legacy = []
        reserved = set()
        for task, record in self._records.items():
            for i, item in enumerate(record.feedback):
                if item.kind != FeedbackKind.RESULT or item.result is None:
                    continue
                pos = record.result_positions.get(str(i))
                if not pos:
                    stamp = 0 if item.meta.get("recorded_time_unknown") else item.at.timestamp()
                    legacy.append((stamp, task, i))
                    continue
                reserved.add(pos)
                self._last_result_position = max(self._last_result_position, pos)
                self._result_index.setdefault(record.subject_id, []).append((pos, task, i))
        positions_by_task: dict[str,dict[str,int]] = {}
        previous = 0
        for stamp, task, i in sorted(legacy):
            pos = max(previous + 1, int(stamp * 1_000_000) * 1000)
            while pos in reserved:
                pos += 1
            record = self._records[task]
            if task not in positions_by_task:
                positions_by_task[task] = dict(record.result_positions)
            positions_by_task[task][str(i)] = pos
            self._result_index.setdefault(record.subject_id, []).append((pos, task, i))
            previous = pos
        self._last_result_position = max(self._last_result_position, previous)
        for task, positions in positions_by_task.items():
            self._records[task] = replace(self._records[task], result_positions=positions)
        for rows in self._result_index.values():
            rows.sort()

    def add_result_listener(self, listener):
        """Observe committed results without taking ownership of notifications."""
        ref = WeakMethod(listener)
        with self._lock:
            self._result_listeners = [item for item in self._result_listeners if item() is not None]
            if ref not in self._result_listeners:
                self._result_listeners.append(ref)

    def result_records_for_activity(self, subject_id, activity_id, object_id):
        with self._lock:
            return tuple(r for r in self._records.values()
                         if r.subject_id == subject_id and r.field_ref.get("activity_id") == activity_id
                         and (r.object_id == object_id or self._linked_owner(r) == object_id))

    def read_result_page(self, subject_id, *, after=0, limit=8, object_id=None):
        """Read durable results by arrival, independently of notification delivery."""
        if limit <= 0:
            return ()
        with self._lock:
            rows = self._result_index.get(subject_id, ())
            start = bisect_right(rows, after, key=lambda row: row[0])
            result = []
            for index in range(start, len(rows)):
                pos, task, i = rows[index]
                record = self._records.get(task)
                if record is None or (object_id is not None and record.object_id != object_id):
                    continue
                result.append((pos, record, record.feedback[i]))
                if len(result) == limit:
                    break
            return tuple(result)

    def _append(self, record: HangRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(_record_to_dict(record), ensure_ascii=False) + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        self._lines += 1
        self._bytes += len(line.encode("utf-8"))
        if self._needs_compaction():
            self._compact()

    def _needs_compaction(self) -> bool:
        """旧版本行远多于现存记录，或文件超过上限。"""
        stale = self._lines - len(self._records)
        return stale > max(64, 2 * len(self._records)) or self._bytes > self._max_bytes

    def _compact(self) -> None:
        """只留每本记挂的最新一行，原子替换。

        文件超过上限时，再丢最旧的已结束记挂，压到上限的一半以下，
        免得每次追加都重新压缩。调用方持锁。
        """
        lines = {
            task_id: json.dumps(_record_to_dict(record), ensure_ascii=False) + "\n"
            for task_id, record in self._records.items()
        }
        sizes = {task_id: len(text.encode("utf-8")) for task_id, text in lines.items()}
        total = sum(sizes.values())
        if self._bytes > self._max_bytes or total > self._max_bytes:
            target = self._max_bytes // 2
            ended = sorted(
                (r for r in self._records.values() if r.status != "open"),
                key=lambda r: r.updated_at,
            )
            for record in ended:
                if total <= target:
                    break
                total -= sizes.pop(record.task_id)
                lines.pop(record.task_id)
        ordered = sorted(lines, key=lambda task_id: self._records[task_id].updated_at)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".compact")
        try:
            with temp.open("w", encoding="utf-8") as handle:
                for task_id in ordered:
                    handle.write(lines[task_id])
            os.replace(temp, self.path)
        except OSError:
            logger.warning("记挂账本压缩失败，继续追加：%s", self.path, exc_info=True)
            temp.unlink(missing_ok=True)
            return
        removed = set(self._records) - set(lines)
        for task_id in removed:
            self._records.pop(task_id, None)
        if removed:
            for subject, rows in self._result_index.items():
                self._result_index[subject] = [row for row in rows if row[1] not in removed]
        self._lines = len(ordered)
        self._bytes = total

    def is_open(self, task_id: str) -> bool:
        """Dispatch must see live cancellation even during a material snapshot."""
        with self._lock:
            record = self._records.get(task_id)
            return record is not None and record.status == "open"

    def get(self, task_id: str) -> HangRecord | None:
        snapshot = self._read_snapshot.get()
        if snapshot is not None and task_id in snapshot[1]:
            return snapshot[1][task_id]
        with self._lock:
            record=self._records.get(task_id)
            if snapshot is not None and record and record.subject_id == snapshot[0]:
                return None  # Added after this read began; visible on the next read.
            return replace(record,object_id=self._linked_owner(record)) if record else None

    @contextmanager
    def owner_projection(self, subject_id):
        """Reuse identity links while keeping task records live during mutations."""
        links = getattr(self, 'person_links', None)
        project = links.projector(subject_id) if hasattr(links, 'projector') else None
        token = self._owner_projection.set((subject_id, project))
        try:
            yield
        finally:
            self._owner_projection.reset(token)

    @contextmanager
    def read_snapshot(self, subject_id: str):
        """One task/identity view per brief, also used by work-owner lookups.

        Scoped to the current context, never shared with writers or retained
        across turns. Identity corrections and new feedback appear next read.
        """
        existing = self._read_snapshot.get()
        if existing is not None and existing[0] == subject_id:
            yield
            return
        links = getattr(self, 'person_links', None)
        project = links.projector(subject_id) if hasattr(links, 'projector') else None
        with self._lock:
            records = tuple(r for r in self._records.values() if r.subject_id == subject_id)
        snapshot = {r.task_id: replace(r, object_id=self._linked_owner(r, project)) for r in records}
        token = self._read_snapshot.set((subject_id, snapshot))
        try:
            yield
        finally:
            self._read_snapshot.reset(token)

    def create(
        self,
        *,
        subject_id: str,
        object_id: str,
        need: str,
        template: str = "",
        command: str = "",
        kind: str = "use",
        field_ref: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        plan_id: str = "",
        step_id: str = "",
        plan_mode: str = "",
        depends_on: Sequence[str] = (),
        plan_index: int = 0,
        plan_total: int = 0,
        origin: str = "external_05",
        request_id: str = "",
        task_id: str = "",
        meta: Mapping[str, str] | None = None,
    ) -> HangRecord:
        record = HangRecord(
            task_id=task_id or new_id(),
            request_id=request_id or new_id(),
            subject_id=subject_id,
            object_id=object_id,
            origin=origin or "external_05",
            status="open",
            need=need,
            template=template,
            command=command,
            kind=kind or "use",
            field_ref=dict(field_ref or {}),
            params=dict(params or {}),
            plan_id=plan_id,
            step_id=step_id,
            plan_mode=plan_mode,
            depends_on=tuple(str(item) for item in depends_on if str(item or "").strip()),
            plan_index=int(plan_index or 0),
            plan_total=int(plan_total or 0),
            note=truncate_note(need),
            feedback=(),
            visible=False,
            summary="",
            wrap_meta={},
            meta=dict(meta or {}),
        )
        record = replace(record, created_at=record.updated_at)
        with self._lock:
            self._records[record.task_id] = record
            self._append(record)
        return record

    def append_feedback(
        self, task_id: str, items: Sequence[ToolFeedback]
    ) -> HangRecord | None:
        incoming = tuple(items)
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.status in {"cancelled", "notified"}:
                return None
            merged = record.feedback + incoming
            positions = dict(record.result_positions)
            new_results = []
            for i, item in enumerate(incoming, start=len(record.feedback)):
                if item.kind == FeedbackKind.RESULT and item.result is not None:
                    self._last_result_position = max(time.time_ns(), self._last_result_position + 1)
                    positions[str(i)] = self._last_result_position
                    new_results.append((self._last_result_position, task_id, i))
            updated = replace(record, feedback=merged, updated_at=utc_now(), result_positions=positions)
            self._records[task_id] = updated
            try:
                self._append(updated)
            except OSError:
                self._records[task_id] = record
                raise
            self._result_index.setdefault(record.subject_id, []).extend(new_results)
            listeners = tuple(self._result_listeners) if new_results else ()
        if listeners:
            terminal = tuple(merged[i] for _, _, i in new_results)
            for ref in listeners:
                listener = ref()
                if listener is not None:
                    try:
                        listener(updated, terminal)
                    except Exception:
                        logger.exception("tool result listener failed; result remains available for a later scan")
        return updated

    def append_stage(
        self, task_id: str, stage: ToolStageEvent
    ) -> HangRecord | None:
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.status == "cancelled":
                return None
            updated = replace(
                record,
                stages=record.stages + (stage,),
                updated_at=utc_now(),
            )
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def set_wrap(
        self,
        task_id: str,
        *,
        visible: bool,
        summary: str,
        wrap_meta: Mapping[str, str] | None = None,
        terminal: bool = False,
        summary_limit: int | None = None,
    ) -> HangRecord | None:
        summary = (
            truncate_note(summary, limit=summary_limit)
            if summary_limit is not None
            else (summary or "").strip()
        )
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.status == "cancelled":
                updated = replace(
                    record,
                    summary=summary,
                    wrap_meta=dict(wrap_meta or record.wrap_meta),
                    updated_at=utc_now(),
                )
            else:
                status = record.status
                # 终态包装一律收口为 notified，不依赖 visible。
                # 否则 wrap 判不可见时记挂一直 open，像「挂空」，205 也当成还在办。
                if terminal:
                    status = "notified"
                # 新进度或终态都是新的材料；此前只送过进度不能吞掉最终结果。
                clear_seen = bool(
                    terminal
                    or (
                        visible
                        and (summary or "").strip()
                        and (summary or "").strip() != (record.summary or "").strip()
                    )
                )
                # 终态即使 visible=false，也写入 summary，供【工具相关】近期完成使用。
                next_summary = record.summary
                if (visible or terminal) and (summary or "").strip():
                    next_summary = summary
                updated = replace(
                    record,
                    visible=visible,
                    summary=next_summary,
                    wrap_meta=dict(wrap_meta or {}),
                    status=status,
                    delivered_at=None if clear_seen else record.delivered_at,
                    delivered_block="" if clear_seen else record.delivered_block,
                    updated_at=utc_now(),
                )
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def set_delivered(
        self, task_id: str, *, block: str = ""
    ) -> HangRecord | None:
        """记：这句已送入主流程（【工具相关】）。之后不再作为「新的信息」出现。"""
        text = (block or "").strip()
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            updated = replace(
                record,
                delivered_at=utc_now(),
                delivered_block=text or record.delivered_block,
            )
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def clear_delivered(self, task_id: str) -> HangRecord | None:
        """撤销「已送入主流程」标记，让它下一轮仍可作为「新的信息」。"""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.delivered_at is None:
                return record
            updated = replace(record, delivered_at=None)
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def set_response(
        self, task_id: str, response: Mapping[str, Any]
    ) -> HangRecord | None:
        """回写 05 对这一本工具反馈的回应（只增）。"""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            merged = (record.responses + (dict(response),))[-self._max_responses :]
            updated = replace(record, responses=merged)
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def _linked_owner(self, record, project=None):
        links=getattr(self,'person_links',None)
        if links is None: return record.object_id
        refs=[str(v) for k,v in record.field_ref.items() if k in {'input_id','source_input_id','activity_id'} and v]
        cached = self._owner_projection.get()
        if project is None and cached is not None and cached[0] == record.subject_id:
            project = cached[1]
        if project is not None: return project(record.object_id,refs)
        return links.project(record.subject_id,record.object_id,refs)

    def list_for(self, subject_id: str, object_id: str) -> tuple[HangRecord, ...]:
        snapshot = self._read_snapshot.get()
        if snapshot is not None and snapshot[0] == subject_id:
            return tuple(sorted((r for r in snapshot[1].values() if r.object_id == object_id),
                                key=lambda r: r.updated_at, reverse=True))
        links=getattr(self,'person_links',None)
        project=links.projector(subject_id) if hasattr(links,'projector') else None
        with self._lock:
            items = [
                record
                for record in self._records.values()
                if record.subject_id == subject_id and self._linked_owner(record, project) == object_id
            ]
        items.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(replace(item,object_id=object_id) for item in items)

    def list_open(self, subject_id: str, object_id: str) -> tuple[HangRecord, ...]:
        """未终态（status=open）的记挂，供 200 硬闸与 205 in_flight。"""
        return tuple(
            item
            for item in self.list_for(subject_id, object_id)
            if item.status == "open"
        )

    def find_open_by_need(
        self, subject_id: str, object_id: str, need: str
    ) -> HangRecord | None:
        key = (need or "").strip()
        if not key:
            return None
        for item in self.list_open(subject_id, object_id):
            if (item.need or "").strip() == key:
                return item
        return None

    def find_open_by_command(
        self,
        subject_id: str,
        object_id: str,
        command: str,
        *,
        kind: str = "",
        need: str = "",
        params: Mapping[str, Any] | None = None,
        exclude_plan_id: str = "",
    ) -> HangRecord | None:
        key = (command or "").strip()
        if not key:
            return None
        exclude = (exclude_plan_id or "").strip()
        need_key = " ".join((need or "").split()).casefold()
        wanted_params = dict(params or {})
        for item in self.list_open(subject_id, object_id):
            if exclude and (item.plan_id or "").strip() == exclude:
                continue
            if (item.command or "").strip() != key:
                continue
            if kind and item.kind != kind:
                continue
            if kind and kind != "create" and (
                " ".join((item.need or "").split()).casefold() != need_key
                or dict(item.params) != wanted_params
            ):
                continue
            return item
        return None

    def list_for_subject(self, subject_id: str) -> tuple[HangRecord, ...]:
        with self._lock:
            items = [
                record
                for record in self._records.values()
                if record.subject_id == subject_id
            ]
        items.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(items)

    def patch_meta(
        self, task_id: str, meta: Mapping[str, str]
    ) -> HangRecord | None:
        """覆盖写 meta（失效标记等）；只增账本行。"""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            updated = replace(
                record,
                meta={str(key): str(value) for key, value in meta.items()},
                updated_at=utc_now(),
            )
            self._records[task_id] = updated
            self._append(updated)
            return updated

    def cancel(self, task_id: str) -> HangRecord | None:
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            updated = replace(record, status="cancelled", updated_at=utc_now())
            self._records[task_id] = updated
            self._append(updated)
            return updated
