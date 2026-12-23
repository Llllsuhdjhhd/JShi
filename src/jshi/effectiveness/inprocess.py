"""进程内有效性分析。反馈可修订原批次，只报告和建议，不授权或修改策略。"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import RLock

from jshi.core.data_space import context_for
from jshi.core.evidence import origin
from jshi.memory.strategy import RecallStrategyStore
from jshi.models import MemoryRatings

from .baseline import BaselineStats, MemoryQualityEvaluator, calibrate
from .counters import CountWindow, run_counter
from .precheck import Change, Proposal, precheck
from .suggestions import CODE_REF, Suggestion, SuggestionStore
from .examples import (
    candidate_from_ratings,
    features_from_rows,
    read_examples,
    write_examples,
)
from .memory_analyzer import (
    ANALYZER_NAME,
    ANALYZER_VERSION,
    heuristic_strategy,
    level_mechanism,
    sample_summary,
    should_run,
)
from .port import EffectivenessReport, new_id, utc_now
from .ratings import IneligibleRating, JsonlRatingStore, RatingRow, row_from_ratings
from .reporting import Batch, ReportHistory
from .strategy import MemoryRecallStrategy, strategy_to_report

logger = logging.getLogger(__name__)


class InProcessEffectiveness:
    def __init__(
        self,
        *,
        ratings: JsonlRatingStore | None = None,
        strategy: RecallStrategyStore | None = None,
        reports_path: Path | str | None = None,
        baseline: BaselineStats | None = None,
        examples_path: Path | str | None = None,
        candidate_path: Path | str | None = None,
        suggestions_path: Path | str | None = None,
        evaluator: MemoryQualityEvaluator | None = None,
    ) -> None:
        self._record_lock = RLock()
        paths = [path for path in (reports_path, candidate_path, suggestions_path) if path is not None]
        self.ratings = ratings or JsonlRatingStore(space=context_for(paths[0]) if paths else None)
        self.strategy = strategy or RecallStrategyStore()
        self._reports_path = Path(reports_path) if reports_path is not None else None
        self._candidate_path = Path(candidate_path) if candidate_path is not None else None
        for path in paths:
            if context_for(path) is not self.ratings.space:
                raise ValueError("评分、候选、报告和建议须属于同一数据空间")
        self.suggestions = SuggestionStore(suggestions_path)
        self._reports: list[EffectivenessReport] = []
        self._history = ReportHistory(self._reports_path, self.ratings)
        # 有基准则用它出策略；无基准回退启发式（见 memory_analyzer.heuristic_strategy）。
        if baseline is None and examples_path is not None:
            baseline = calibrate(read_examples(examples_path))
        self._baseline = baseline
        if evaluator is not None:
            self._evaluator = evaluator
        elif baseline is not None:
            self._evaluator = MemoryQualityEvaluator(baseline)
        else:
            self._evaluator = None

    def record_ratings(
        self,
        subject_id: str,
        activity_id: str,
        ratings: MemoryRatings,
    ) -> None:
        if not ratings.has_content():
            return
        with self._record_lock:
            try:
                self.ratings.append(row_from_ratings(subject_id, activity_id, ratings))
            except IneligibleRating as exc:
                logger.warning("忽略不可用评分，%s", exc)
                return
            if self._candidate_path is not None:
                self._write_candidate(subject_id, activity_id, ratings)

    def _write_candidate(
        self, subject_id: str, activity_id: str, ratings: MemoryRatings
    ) -> None:
        example = candidate_from_ratings(subject_id, activity_id, ratings)
        if source := origin(self._candidate_path):
            example = replace(example, context={**example.context, "source": source})
        existing = [item for item in read_examples(self._candidate_path)
                    if not (item.subject_id == subject_id and item.context.get('activity_id') == activity_id)]
        write_examples(self._candidate_path, (*existing, example))

    def pending_gap_query(self, subject_id: str) -> str:
        row = self.ratings.pending_gap(subject_id)
        if row is None:
            return ""
        return (row.gap_query or "").strip()

    def consume_gap(self, subject_id: str) -> None:
        self.ratings.consume_gap(subject_id)

    def reports(self, subject_id: str | None = None) -> tuple[EffectivenessReport, ...]:
        with self._record_lock:
            return tuple(row for row in self._reports if subject_id is None or row.subject_id == subject_id)

    def run_due(self, subject_id: str) -> str:
        try:
            with self._record_lock:
                return self._run(subject_id)
        except Exception:
            logger.exception("effectiveness run_due failed")
            return "failed"

    def _run(self, subject_id: str) -> str:
        pending = self.ratings.unanalyzed(subject_id) + self.ratings.revisions(subject_id)
        if not pending:
            return "ok"
        status = "ok"
        now = utc_now()
        fresh, settled = [], []
        corrections: dict[str, Batch] = {}
        interrupted: dict[str, Batch] = {}
        for row in pending:
            if row.created_at > now or (row.revised_at and row.revised_at > now):
                continue
            prior = self._history.by_activity.get((subject_id, row.activity_id))
            if prior:
                if prior.versions[row.activity_id] == row.version:
                    # 上次在报告持久化后中断，补齐未完成的步骤。
                    settled.append(row)
                    if prior.suggestion_id:
                        interrupted[prior.report_id] = prior
                else:
                    corrections[prior.report_id] = prior
            elif row.analyzed:
                # 撤回后不拼凑原批次；没有清单的旧档只保留更正后的明细。
                logger.warning("缺少可复核的原报告，补评仅更新评分明细")
                status = "incomplete"
                settled.append(row)
            else:
                fresh.append(row)
        for report_id, prior in interrupted.items():
            if report_id not in corrections:
                self._recover_suggestion(subject_id, prior)
        if settled:
            self.ratings.mark_analyzed(settled)
        if should_run(fresh, last_report_at=self._history.last_regular.get(subject_id), now=now):
            self._analyze(subject_id, fresh, now)
        for prior in corrections.values():
            rows = self.ratings.batch(subject_id, tuple(prior.versions))
            if any(row.created_at > now or (row.revised_at and row.revised_at > now)
                   for row in rows):
                continue
            if len(rows) != len(prior.versions):
                logger.warning("原报告缺少可用评分，停止该批修订")
                status = "incomplete"
                self.ratings.mark_analyzed(rows)
                continue
            self._analyze(subject_id, rows, now, prior)
        return status

    def _recover_suggestion(self, subject_id: str, prior: Batch) -> None:
        """报告、建议、标记三步之间被打断时，只恢复同一份尚未写出的建议。"""
        if (not prior.reference_level or not prior.level or prior.level == prior.reference_level
                or self.strategy.get(subject_id).default_level != prior.reference_level
                or any(row.get("id") == prior.suggestion_id for row in self.suggestions.rows)
                or level_mechanism(self.ratings.space, prior.reference_level, prior.level)["status"] != "unbound"):
            return
        rows = self.ratings.batch(subject_id, tuple(prior.versions))
        if {row.activity_id: row.version for row in rows} != prior.versions:
            return
        strategy = MemoryRecallStrategy(default_level=prior.level, reason=prior.reason)
        proposal = self._proposal(subject_id, rows, prior.reference_level, strategy, prior.report_id)
        if proposal and not self.suggestions.duplicate(proposal):
            self.suggestions.append(replace(proposal, id=prior.suggestion_id))

    def _analyze(self, subject_id: str, rows: list[RatingRow], now: datetime,
                 prior: Batch | None = None) -> None:
        current = self.strategy.get(subject_id).default_level
        reference = prior.reference_level if prior and prior.reference_level is not None else current
        features = features_from_rows(rows)
        if self._evaluator is not None:
            strategy = self._evaluator.evaluate(features, reference)
        else:
            strategy = heuristic_strategy(rows, reference)

        evaluation = {"version": ANALYZER_VERSION, "basis": strategy.basis}
        if self._baseline:
            evaluation["baseline"] = {key: value for key, value in self._baseline.to_dict().items()
                                      if key != "calibrated_at"}
        report_id = new_id()
        mechanism = level_mechanism(self.ratings.space, reference, strategy.default_level)
        decision = {"status": "observe", "approved": False, "applied": False,
                    "improvement_verified": None}
        suggestion = None
        comparable = not prior or (prior.reference_level is not None and prior.evaluation == evaluation)
        if prior:
            decision.update(previous_level=prior.level, comparable=comparable)
            if prior.suggestion_id and (not comparable or prior.level != strategy.default_level):
                decision["supersedes_suggestion_id"] = prior.suggestion_id
        if strategy.default_level != reference:
            if not comparable or current != reference:
                decision.update(status="investigate", reason="基准、评价版本或参考档位不同，不能直接沿用建议。")
            elif mechanism["status"] != "unbound":
                decision.update(status="investigate", reason=mechanism["reason"])
            else:
                suggestion = self._proposal(subject_id, rows, reference, strategy, report_id)
                if suggestion:
                    duplicate = self.suggestions.duplicate(suggestion)
                    if duplicate:
                        decision.update(status="duplicate", duplicate_of=duplicate)
                        if prior and prior.suggestion_id == duplicate:
                            decision["suggestion_id"] = duplicate
                        suggestion = None
                    else:
                        decision.update(status=suggestion.status, suggestion_id=suggestion.id)
                else:
                    decision.update(status="investigate", reason="没有支持该方向的已登记计数器样例。")

        changed = [row.activity_id for row in rows if prior and
                   (row.revision_pending or prior.versions[row.activity_id] not in (0, row.version))]
        report = EffectivenessReport(
            report_id=report_id,
            subject_id=subject_id,
            analyzer=ANALYZER_NAME,
            created_at=now,
            materials_ref=f"ratings:{len(rows)}",
            findings={
                "batch_id": prior.batch_id if prior else report_id,
                "revision": prior.revision + 1 if prior else 1,
                "revises_report_id": prior.report_id if prior else "",
                "changed_activity_ids": changed,
                "sample": sample_summary(rows, now),
                "evaluation": evaluation,
                "reference_level": reference,
                "mechanism": mechanism,
                "decision": decision,
                "features": features.to_dict(),
                "mode": strategy.recall_mode,
                "confidence": strategy.confidence,
                "reason": strategy.reason,
                "evidence": [dict(entry) for entry in strategy.evidence],
            },
            strategy={**strategy_to_report(strategy.with_saved_ref(report_id)),
                      "status": "hypothesis", "applied": False},
            model_tag="",
            analyzer_version=ANALYZER_VERSION,
        )
        self._history.append(report, rows)
        self._reports.append(report)
        if suggestion:
            self.suggestions.append(suggestion)
        self.ratings.mark_analyzed(rows)

    @staticmethod
    def _proposal(subject_id: str, rows: list[RatingRow], current_level: int,
                  strategy: MemoryRecallStrategy, report_id: str) -> Suggestion | None:
        # 档位和条数同时变化时，本条只留档位，条数留给以后另一批评分。
        counter_id = (
            "ratings.unrelated_ratio"
            if strategy.default_level < current_level
            else "ratings.missing_coverage"
        )
        start = min(row.created_at for row in rows)
        end = max(row.created_at for row in rows)
        window = CountWindow(start=start, end=end)
        counted = run_counter(counter_id, rows, window)
        if not counted.activity_ids:
            return None
        proposed = Change(
            name="recall.default_level",
            old=current_level,
            new=strategy.default_level,
            store="recall_strategy",
        )
        reason = (strategy.reason or "").strip()
        cause = f"{reason} 参数：recall.default_level" if reason else ""
        proposal = Proposal(
            counter_id=counter_id,
            sample_activity_ids=counted.activity_ids,
            cause=cause,
            window_start=start.isoformat(),
            window_end=end.isoformat(),
            proposed=proposed,
        )
        result = precheck(proposal)
        return Suggestion(
            report_id=report_id,
            constraint="仅供离线核查，未确认后端采用该参数。以最新修订报告为准。",
            status="suggestion" if result.ok else "rejected",
            subject_id=subject_id,
            counter_id=counter_id,
            window_start=proposal.window_start,
            window_end=proposal.window_end,
            count=counted.count,
            sample_activity_ids=counted.activity_ids,
            cause=cause,
            code_ref=CODE_REF,
            proposed={
                "name": proposed.name,
                "old": proposed.old,
                "new": proposed.new,
                "store": proposed.store,
            },
            applied=False,
            reject_reason="" if result.ok else result.reason,
        )
