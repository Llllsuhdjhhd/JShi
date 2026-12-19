"""Aggregate local recall telemetry without running JShi or exporting content."""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import median

from .offline import weeks


SOURCES = {"event": "长期事件 EVT", "mem0": "近期原文 Mem0", "insight": "自省经验", "other": "其他"}
STATUSES = ("completed", "empty", "error", "partial_error", "disabled", "empty_query", "legacy")


def _source(ref):
    for prefix, label in (("EVT-", "event"), ("mem0:", "mem0"), ("insight:", "insight")):
        if ref.startswith(prefix):
            return label
    return "other"


def _rows(root, name, end, issues):
    path = root / (name + ".jsonl")
    if not path.is_file():
        issues[name + " 缺文件"] += 1
        return
    with path.open("rb") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                issues[name + " 坏行或时间不明"] += 1
                continue
            if stamp < end:
                yield stamp, row


def _index(root, name, start, end, issues, earlier=None):
    records = {}
    for stamp, row in _rows(root, name, end, issues):
        key = row.get("subject_id"), row.get("activity_id")
        if not all(isinstance(x, str) and x for x in key):
            issues[name + " 缺关联键"] += 1
            continue
        if stamp < start:
            if earlier is not None:
                earlier.add(key)
            continue
        if key in records:
            issues[name + " 同活动重复，取末行"] += 1
        records[key] = (stamp.astimezone(start.tzinfo), row)
    return records


def _ids(row, field, issues):
    items = row.get(field, [])
    if not isinstance(items, list) or any(not isinstance(ref, str) or not ref for ref in items):
        issues["无效引用列表"] += 1
        return set()
    refs = set(items)
    if len(refs) < len(items):
        issues["列表内重复引用，已去重"] += len(items) - len(refs)
    return refs


def _ratings_by_ref(row, loaded, issues):
    items = row.get("items", [])
    if not isinstance(items, list):
        issues["无效评分列表"] += 1
        return {}
    valid = {}
    for item in items:
        ref = item.get("ref") if isinstance(item, dict) else None
        if not isinstance(ref, str) or ref not in loaded:
            issues["评分未对应本轮装入"] += 1
            continue
        if ref in valid:
            issues["重复评分，取末条"] += 1
        valid[ref] = item
    return valid


def _policy(root, start, end, issues):
    reports = [r for stamp, r in _rows(root, "effectiveness_reports", end, issues)
               if stamp >= start and r.get("analyzer") == "memory_quality"]
    suggestions = [r for stamp, r in _rows(root, "tuning_suggestions", end, issues)
                   if stamp >= start and r.get("counter_id") == "ratings.unrelated_ratio"]
    return {
        "reports": len(reports),
        "heuristic_precision": sum(isinstance(r.get("strategy"), dict)
                                   and r["strategy"].get("basis") == "heuristic"
                                   and r["strategy"].get("recall_mode") == "precision" for r in reports),
        "suggestions": len(suggestions),
        "not_applied": sum(r.get("applied") is False for r in suggestions),
    }


def analyze(root: Path, start: datetime, end: datetime) -> dict:
    """Cohort by trace time. Feedback reflects the current projection of each rating."""
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValueError("召回分析需要带时区的非空时段")
    issues = Counter()
    earlier = set()
    traces = _index(root, "recall_traces", start, end, issues, earlier)
    ratings = _index(root, "memory_ratings", start, end, issues)
    count = Counter(traces=len(traces), ratings_in_window=len(ratings),
                    loaded=0, candidates=0, skipped=0, rated_turns=0, rated_items=0, dual_candidates=0, dual_loaded=0,
                    prior_turn_ratings=len((ratings.keys() - traces.keys()) & earlier),
                    unmatched_ratings=len(ratings.keys() - traces.keys() - earlier))
    periods = [Counter(label=label, traces=0, completed=0, loaded=0, rated_turns=0, rated_items=0)
               for _, _, label in weeks(start, end.astimezone(start.tzinfo))]
    statuses, coverage, relevance = Counter(), Counter(), Counter()
    sources = {s: Counter() for s in SOURCES}
    loaded_by_id = {s: Counter() for s in SOURCES}
    elapsed, delays, rated_dates = [], [], []

    for key, (stamp, row) in traces.items():
        week = periods[(stamp - start).days // 7]
        week["traces"] += 1
        status = row.get("status", "legacy")
        if status not in STATUSES:
            status = "other"
        statuses[status] += 1
        week[status] += 1
        if status != "completed":
            count["other_ratings"] += key in ratings
            continue

        ms = row.get("elapsed_ms")
        if type(ms) in (int, float) and 0 <= ms < math.inf:
            elapsed.append(ms)
        candidates, loaded, skipped, reused = (
            _ids(row, field, issues) for field in ("candidate_ids", "recalled_event_ids", "skipped_ids", "reused_ids")
        )
        if candidates != loaded | skipped or loaded & skipped:
            issues["候选与装入、跳过不守恒"] += 1
        count.update(candidates=len(candidates), loaded=len(loaded), skipped=len(skipped),
                     twelve=len(candidates) == 12, reused_turns=bool(reused), reused=len(reused),
                     reused_loaded=len(reused & loaded))
        for label, refs in (("candidates", candidates), ("loaded", loaded)):
            lanes = Counter(map(_source, refs))
            count["dual_" + label] += bool(lanes["event"] and lanes["mem0"])
            for source, n in lanes.items():
                sources[source][label] += n
                sources[source][label + "_turns"] += 1
        for ref in loaded:
            loaded_by_id[_source(ref)][key[0], ref] += 1
        week["loaded"] += len(loaded)
        if key not in ratings:
            continue

        stamp_r, rating = ratings[key]
        rated_dates.append(stamp)
        if stamp_r >= stamp:
            delays.append((stamp_r - stamp).total_seconds() / 3600)
        else:
            issues["评分时间早于轨迹"] += 1
        level = rating.get("coverage")
        coverage[level if level in ("thin", "missing", "sufficient") else "unknown"] += 1
        has_gap = bool(str(rating.get("gap_query") or "").strip())
        scored = _ratings_by_ref(rating, loaded, issues)
        count.update(rated_turns=1, rated_items=len(scored), loaded_in_rated=len(loaded),
                     gap=has_gap, consumed=has_gap and rating.get("gap_consumed") is True)
        week.update(rated_turns=1, rated_items=len(scored))
        hits = set()
        for ref, item in scored.items():
            source = _source(ref)
            label = item.get("relevance")
            if label not in ("related", "unrelated", "partial"):
                label = "unknown"
            relevance[label] += 1
            sources[source][label] += 1
            sources[source]["rated"] += 1
            sources[source]["misleading"] += item.get("misleading") is True
            count["unused"] += item.get("used_in_reply") == "unused"
            count["help_score"] += item.get("helps_understanding") is not None
            if label == "related":
                hits.add(source)
        count.update(with_related=bool(hits), thin_with_related=bool(hits) and level == "thin",
                     both_related={"event", "mem0"} <= hits)
        for source in sorted(hits):
            sources[source]["related_turns"] += 1
            sources[source]["sole_related_turns"] += len(hits) == 1

    for source, freq in loaded_by_id.items():
        sources[source].update(distinct=len(freq), peak=max(freq.values(), default=0))
    elapsed.sort()
    return {
        **dict(count), "completed": statuses["completed"], "statuses": dict(statuses),
        "coverage": dict(coverage), "relevance": dict(relevance), "weeks": list(map(dict, periods)),
        "sources": {s: dict(v) for s, v in sources.items()},
        "latency_n": len(elapsed), "p50_ms": round(elapsed[math.ceil(0.50 * len(elapsed)) - 1]) if elapsed else None,
        "p95_ms": round(elapsed[math.ceil(0.95 * len(elapsed)) - 1]) if elapsed else None,
        "median_feedback_hours": round(median(delays), 1) if delays else None,
        "latest_rated_turn": max(rated_dates).strftime("%m-%d %H:%M") if rated_dates else None,
        "policy": _policy(root, start, end, issues), "issues": dict(issues),
    }


def _pct(n, d):
    return f"{n / d:.1%}" if d else "—"


def render(stats: dict) -> str:
    s, status, levels, rel = (Counter(d) for d in (stats, stats["statuses"], stats["coverage"], stats["relevance"]))
    complete, rated, items = s["completed"], s["rated_turns"], s["rated_items"]
    out = [
        "## 主流程召回与质量反馈", "",
        f"按主体和活动关联 `recall_traces.jsonl` 与 `memory_ratings.jsonl`。{s['traces']} 轮轨迹中，{status['disabled']} 轮未启用，"
        f"{status['empty_query']} 轮已启用但查询为空，{complete} 轮完成，{status['empty']} 轮检索后为空，"
        f"{status['error']} 轮出错，{status['partial_error']} 轮部分出错，旧版或未知 {status['legacy'] + status['other']} 轮。"
        "未启用和空查询都无法用于判断漏召回。下文只分析 completed 轮。", "",
        "| 时段 | 轨迹 | 未启用 | 空查询 | 完成 | 装入片次 | 有反馈 / 完成轮 | 逐项评分 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for week in stats["weeks"]:
        w = Counter(week)
        out.append(f"| {w['label']} | {w['traces']} | {w['disabled']} | {w['empty_query']} | {w['completed']} "
                   f"| {w['loaded']} | {w['rated_turns']} / {w['completed']} | {w['rated_items']} |")
    out += [
        "", f"**双路材料。** {s['dual_candidates']} / {complete} 轮的候选同时含长期事件和 Mem0，"
        f"{s['dual_loaded']} / {complete} 轮装入后仍同时含两路。自省经验单列。"
        "这是合并、筛选后的材料来源，单路缺席不能断定后端故障。", "",
        f"候选 {s['candidates']} 片次（其中 {s['twelve']} 轮恰好 12 片，达到代码默认上限），"
        f"装入 {s['loaded']}，跳过 {s['skipped']}。工作集复用池涉及 {s['reused_turns']} 轮、"
        f"{s['reused']} 片次，最终有 {s['reused_loaded']} 片次进入装入列表。"
        "同轮同 ID 只计一次，跨轮重复计次。装入指组装报告中的已加载项，模型最终可见范围以请求记录为准。", "",
        "| 来源 | 候选 | 装入 | 装入占候选 | 装入轮 | 不同 ID | 单 ID 最多装入轮 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    rows = [(title, Counter(s["sources"][key])) for key, title in SOURCES.items()
            if key != "other" or s["sources"][key].get("candidates") or s["sources"][key].get("loaded")]
    for title, v in rows:
        out.append(f"| {title} | {v['candidates']} | {v['loaded']} | {_pct(v['loaded'], v['candidates'])} "
                   f"| {v['loaded_turns']} | {v['distinct']} | {v['peak']} |")
    if s["latency_n"]:
        out += ["", f"候选组装耗时（{s['latency_n']} 轮）P50 {s['p50_ms']} ms，P95 {s['p95_ms']} ms（最近秩）。"
                    "可与主流程其他工作并行，不能当作用户等待时长。"]
    out += [
        "", "### 哪些材料有帮助", "",
        f"窗口内 `memory_ratings.jsonl` 有 {s['ratings_in_window']} 轮反馈，其中 {s['prior_turn_ratings']} 轮"
        f"对应窗口前轨迹，{s['unmatched_ratings']} 轮找不到轨迹，{s['other_ratings']} 轮对应其他状态。"
        f"本期完成轮有反馈 {rated} / {complete}（{_pct(rated, complete)}）。"
        f"这些轮共装入 {s['loaded_in_rated']} 片次，能逐项对应 {items} 条评分。未评不计无关。",
    ]
    if rated:
        delay = f"{s['median_feedback_hours']} 小时" if s["median_feedback_hours"] is not None else "未知"
        out += [
            "", f"有评分的最晚召回发生在 {s['latest_rated_turn']}，从召回到首次登记评分的中位间隔为 {delay}。"
            "按召回时间归周，评分文件可覆盖更新并保留首次时间。越靠近截止日，反馈越可能尚未到达。", "",
            f"整轮判充分 {levels['sufficient']}、偏薄 {levels['thin']}、缺失 {levels['missing']}、未知 {levels['unknown']}。"
            f"有至少一条相关材料的 {s['with_related']} 轮中，{s['thin_with_related']} 轮仍偏薄。"
            f"两路都有相关项的共 {s['both_related']} 轮。{s['gap']} 轮提出补查，其中 {s['consumed']} 轮标为已执行。"
            "程序在补查返回空结果时也会标为已执行，无法据此认定缺口已补足。", "",
            "| 来源 | 已评片次 | 相关 | 无关 | 部分相关 | 标误导¹ | 已评中相关占比 | 有相关项的轮 | 仅此来源有相关项的轮 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for title, v in rows:
            out.append(f"| {title} | {v['rated']} | {v['related']} | {v['unrelated']} | {v['partial']} "
                       f"| {v['misleading']} | {_pct(v['related'], v['rated'])} "
                       f"| {v['related_turns']} | {v['sole_related_turns']} |")
        out += [
            "", f"¹ 标误导可与其他标签重叠。合计相关 {rel['related']}、无关 {rel['unrelated']}（{_pct(rel['unrelated'], items)}）、"
            f"部分相关 {rel['partial']}、未知 {rel['unknown']}。相关率仅反映获评材料，受问题和评审选择影响，不能当作全库准确率。", "",
            f"`used_in_reply=unused` 有 {s['unused']} 条，`helps_understanding` 有值 {s['help_score']} 条。"
            "`reflection/executor.py::export_ratings` 保留主认知评分，自省补评将有用和无关分别映射为相关和无关，将误导映射为部分相关并标误导。"
            "`models/base.py::MemoryRating` 默认未用且帮助分为空，无法从默认值推算回复采纳率。",
        ]
    p = s["policy"]
    out += [
        "", f"按报告生成时间，记忆质量分析 {p['reports']} 份，其中启发式建议提高精度 {p['heuristic_precision']} 份。"
        f"针对无关率的调优建议 {p['suggestions']} 份，标为未应用 {p['not_applied']} 份。"
        "它们汇总评分日志，不能再累计为独立评分。", "",
        "可核对 `src/jshi/` 下的 `memory/recall_flow.py::load_candidates`、"
        "`subject/process.py::_record_recall_trace` 与 `assemble_current_state`、"
        "`effectiveness/ratings.py::JsonlRatingStore`。"
    ]
    if s["issues"]:
        out += ["", "日志检查发现 " + "，".join(f"{k} {v}" for k, v in s["issues"].items()) + "。"]
    return "\n".join(out)
