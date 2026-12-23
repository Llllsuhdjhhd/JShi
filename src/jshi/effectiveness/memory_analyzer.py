"""记忆质量分析器：规则汇总，本期不调大模型。

触发条件 ``should_run`` 与旧规则一致；无基准（示例库为空）时用启发式
``heuristic_strategy`` 兜底，有基准时由 ``baseline.MemoryQualityEvaluator``
给出更具依据的策略。分析器只负责“何时跑”与“无基准兜底”，策略本身在
``baseline`` / ``strategy`` 模块。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Mapping

from jshi.memory.port import recall_level_limit

from .ratings import RatingRow
from .strategy import MemoryRecallStrategy, utc_now

ANALYZER_NAME = "memory_quality"
ANALYZER_VERSION = "rules-v3"
MIN_UNANALYZED_ROWS = 8
REPORT_INTERVAL = timedelta(hours=24)
UNRELATED_RATIO = 0.5
MISSING_COVERAGE_COUNT = 3


def sample_summary(rows: list[RatingRow], cutoff: datetime) -> dict:
    """分清已评分活动、已评分条目与独立的召回机会。评分缺失不能补成成功。"""
    coverage = Counter(row.coverage for row in rows)
    counts = {key: coverage[key] for key in ("sufficient", "thin", "missing")}
    counts["unknown"] = len(rows) - sum(counts.values())
    items = [item for row in rows for item in row.items]
    return {
        "scope": "rated_activities_only",
        "cutoff_at": cutoff.isoformat(),
        "first_rating_at": min(row.created_at for row in rows).isoformat(),
        "last_rating_at": max(row.created_at for row in rows).isoformat(),
        "last_update_at": max(row.revised_at or row.created_at for row in rows).isoformat(),
        "rated_activities": len(rows),
        "with_item_ratings": sum(bool(row.items) for row in rows),
        "coverage": counts,
        "rated_items": len(items),
        "unrelated_items": sum(item.get("relevance") == "unrelated" for item in items),
        "mixed_activities": sum(
            any(item.get("relevance") == "unrelated" for item in row.items)
            and any(item.get("relevance") == "related" for item in row.items) for row in rows
        ),
        "revised_activities": sum(row.version > 1 for row in rows),
        "run_ids": sorted({row.source["run_id"] for row in rows if row.source.get("run_id")}),
        "revision_run_ids": sorted({row.revision_source["run_id"] for row in rows
                                    if row.revision_source.get("run_id")}),
        "code_versions": sorted({row.source["code_version"] for row in rows if row.source.get("code_version")}),
        "config_versions": sorted({row.source["config_version"] for row in rows if row.source.get("config_version")}),
        "unknown_origin": sum(not row.source.get("run_id") for row in rows),
        "opportunities": None,
        "pending": None,
        "skipped": None,
        "uncertainty": "仅统计收到评分的活动。时间按登记计，未覆盖全部召回机会，不能推断整体发生率或调档效果。",
    }


def level_mechanism(space, old: int, new: int) -> dict:
    """核对当前登记的检索路径。配置只能说明当前路径，不能复原历史调用。"""
    manifest = space.manifest if space else {}
    module = manifest.get("active_store")
    backend = manifest.get("stores", {}).get(module, {}).get("backend")
    result = {"parameter": "recall.default_level", "backend": backend, "module": module,
              "reference_level": old, "hypothesis_level": new, "scope": "current_configuration"}
    if old == new:
        return {**result, "status": "unchanged", "reason": "没有拟比较的档位变化。"}
    if backend == "inprocess":
        equivalent = recall_level_limit(old) == recall_level_limit(new)
        return {**result, "status": "ineffective" if equivalent else "unverified",
                "reason": ("内置检索在这两个档位的默认条数相同，显式条数也优先于档位。"
                           if equivalent else "候选检索显式传条数，只有未传条数时档位才可能改变上限。")}
    if backend:
        return {**result, "status": "unverified",
                "reason": "仅能确认适配器传递档位，尚不能确认当前后端据此改变选材。需固定查询和预算对照候选。"}
    return {**result, "status": "unbound",
            "reason": "未绑定运行后端，仅留待核实的离线假设。"}


def should_run(
    unanalyzed: list[RatingRow],
    *,
    last_report_at: datetime | None,
    now: datetime,
) -> bool:
    if len(unanalyzed) >= MIN_UNANALYZED_ROWS:
        return True
    if not unanalyzed:
        return False
    oldest = min(row.created_at for row in unanalyzed)
    if last_report_at is None:
        return now - oldest >= REPORT_INTERVAL
    return now - last_report_at >= REPORT_INTERVAL


def suggest_level(
    unanalyzed: list[RatingRow],
    current_level: int,
) -> tuple[int, Mapping[str, object]]:
    items = [item for row in unanalyzed for item in row.items]
    unrelated = sum(1 for item in items if item.get("relevance") == "unrelated")
    missing = sum(1 for row in unanalyzed if row.coverage == "missing")
    level = current_level
    findings: dict[str, object] = {
        "rated_items": len(items),
        "unrelated": unrelated,
        "missing_coverage": missing,
    }
    if items and unrelated / len(items) >= UNRELATED_RATIO:
        level -= 1
        findings["level_delta_unrelated"] = -1
    if missing >= MISSING_COVERAGE_COUNT:
        level += 1
        findings["level_delta_missing"] = 1
    return min(max(level, 1), 9), findings


def heuristic_strategy(
    unanalyzed: list[RatingRow],
    current_level: int,
) -> MemoryRecallStrategy:
    """无基准回退：仍用旧规则定档位，但输出统一为“策略”而非分数。

    有 ``baseline`` 时请让位给 ``baseline.MemoryQualityEvaluator``。
    """
    level, findings = suggest_level(unanalyzed, current_level)
    delta = level - current_level
    mode = "precision" if delta < 0 else ("coverage" if delta > 0 else "balanced")
    if delta < 0:
        reason = "已评分条目中无关项占比达到一半。需核查检索、重排和展示环节。"
    elif delta > 0:
        reason = "多轮明确报告材料缺失。需核查有无检索、候选是否命中及是否展示。"
    else:
        reason = "按当前评分规则没有净调档信号，不能据此判断所有机会都已得到充分回忆。"
    return MemoryRecallStrategy(
        default_level=level,
        recall_mode=mode,
        confidence=0.0,
        reason=reason,
        evidence=(dict(findings),),
        basis="heuristic",
        updated_at=utc_now(),
    )
