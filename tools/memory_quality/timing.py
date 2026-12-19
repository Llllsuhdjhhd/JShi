"""只读汇总本地计时日志。批次、片场提交、模型调用和主流程步骤分开计数。"""
from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path

from .offline import weeks


def _read(path: Path, start: datetime, end: datetime, *, include_past=False) -> tuple[list[dict], dict]:
    """按开始时刻归窗。无时区时间不能可靠归日，不使用本机时区猜测。"""
    rows = []
    meta = {"missing": not path.is_file(), "invalid": 0}
    if meta["missing"]:
        return rows, meta
    with path.open("rb") as src:
        for line in src:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                stamp = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError
                row["at"] = stamp.astimezone(start.tzinfo)
            except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
                meta["invalid"] += 1
                continue
            if row["at"] < end and (include_past or row["at"] >= start):
                rows.append(row)
    meta["rows"] = sum(r["at"] >= start for r in rows)
    meta["days"] = len({r["at"].date() for r in rows if r["at"] >= start})
    return rows, meta


def _valid(n):
    return type(n) in (float, int) and 0 <= n < math.inf


def _times(rows, key="total_ms"):
    series = sorted(r[key] for r in rows if _valid(r.get(key)))

    def rank(p):
        return series[math.ceil(p * len(series)) - 1] if series else None

    return {"n": len(series), "p50": rank(.50), "p95": rank(.95), "max": rank(1)}


def _status(rows):
    return {
        "n": len(rows),
        "ok": sum(r["status"] == "succeeded" for r in rows),
        "ms": _times(rows),
    }


def _step_times(rows, field, name):
    found = []
    for row in rows:
        steps = row.get(field)
        if isinstance(steps, list):
            for pair in steps:
                if isinstance(pair, list) and len(pair) == 2 and pair[0] == name:
                    found.append({"total_ms": pair[1]})
                    break
    return _times(found)


def _summary(ingest, recall, writes, activity):
    return {
        "ingest": _status(ingest),
        "ingest_days": len({r["at"].date() for r in ingest}),
        "failed_ingest_ms": _times([r for r in ingest if r["status"] != "succeeded"]),
        "recall": _status(recall),
        "recall_12_ms": _times([r for r in recall if r.get("limit") == 12]),
        "recall_above_12_ms": _times([r for r in recall if _valid(r.get("limit")) and r["limit"] > 12]),
        "scene": _status(writes),
        "assembly_ms": _step_times(activity, "steps", "③组装"),
        "sources_ms": _step_times(activity, "substeps", "③装载源"),
        "handoff_ms": _step_times(activity, "steps", "30投递"),
    }


def _model_stats(models):
    # 报告仅输出已知模型族，避免把自定义端点、绝对路径等写入报告。
    def family(row):
        name = str(row.get("model", "")).lower().split("@")[0]
        if name == "mlx-community/qwen3.6-35b-a3b-4bit":
            return "Qwen3.6-35B-A3B-4bit"
        if name == "deepseek-v4-flash":
            return "DeepSeek V4 Flash"
        return "其他或未知"

    groups = {}
    for key in sorted({family(r) for r in models}):
        calls = [r for r in models if family(r) == key]
        groups[key] = {**_status(calls), "days": len({r["at"].date() for r in calls})}
    return groups


def _ingest_failures(ingest):
    failed = [r for r in ingest if r["status"] != "succeeded"]
    prepared = [r for r in failed if _valid(r.get("visual_prepare_ms"))]
    measured = [r for r in prepared if _valid(r.get("backend_ms"))]
    durations = [r for r in failed if _valid(r.get("total_ms"))]
    slowest = max(durations, key=lambda r: r["total_ms"], default=None)
    return {
        "no_prepare": len(failed) - len(prepared),
        "after_prepare_no_backend": len(prepared) - len(measured),
        "after_prepare_and_backend": len(measured),
        "lock_ms": _times(failed, "lock_wait_ms"),
        "prepare_ms": _times(prepared, "visual_prepare_ms"),
        "at_least_30s": sum(r["total_ms"] >= 30_000 for r in durations),
        "slowest_at": slowest["at"].strftime("%m-%d %H:%M") if slowest else None,
    }


def _write_balance(rows):
    """同一活动可多次写场，按阶段、开始时间和尝试次序核对首尾。"""
    def key(r):
        return (str(r.get("subject_id")), str(r.get("activity_id")), r["phase"], r["at"], str(r.get("attempt")))

    starts = Counter(key(r) for r in rows if r.get("status") == "started")
    stops = Counter(key(r) for r in rows if r.get("status") in ("succeeded", "failed", "error"))
    return {"no_end": sum((starts - stops).values()), "no_start": sum((stops - starts).values())}


def analyze(root: Path, start: datetime, end: datetime) -> dict:
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValueError("计时分析需要带时区的非空时段")
    files = {}
    # 仅为识别入库异常是否早于窗口，保留窗口前最后一次成功作参照。
    phases, files["memory_phase"] = _read(
        root / "memory_phase_timings.jsonl", start, end, include_past=True
    )
    ingests = [r for r in phases if r.get("operation") == "ingest"]
    last = max((r["at"] for r in ingests if r.get("status") == "succeeded"), default=None)
    since = [r["at"] for r in ingests if r.get("status") == "failed" and last and r["at"] > last]
    phases = [r for r in phases if r["at"] >= start]
    scene, files["write"] = _read(root / "write_timings.jsonl", start, end)
    activity, files["activity"] = _read(root / "activity_timings.jsonl", start, end)

    finals = ("succeeded", "failed", "error")
    ingest = [r for r in phases if r.get("operation") == "ingest" and r.get("status") in finals]
    recall = [r for r in phases if r.get("operation") == "recall" and r.get("status") in finals]
    writes = [r for r in scene if r.get("phase") == "write" and r.get("status") in finals]
    models = [r for r in scene if r.get("phase") == "model" and r.get("status") in finals]
    known = [r for r in scene if r.get("phase") in ("write", "model")]
    warnings = sum(r.get("status") == "running_slow" for r in phases)
    unclassified = (len(phases) - len(ingest) - len(recall) - warnings
                    + len(scene) - len(writes) - len(models) - sum(r.get("status") == "started" for r in known))
    groups = (ingest, recall, writes, activity)
    periods = []
    for left, right, label in weeks(start, end.astimezone(start.tzinfo)):
        week = _summary(*([r for r in group if left <= r["at"] < right] for group in groups))
        periods.append({"label": label, **week})
    failure_days = Counter(r["at"].date().isoformat() for r in writes if r["status"] != "succeeded")
    return {
        "files": files, "all": _summary(*groups), "weeks": periods,
        "slow_samples": warnings, "unclassified": unclassified,
        "ingest_failures": _ingest_failures(ingest),
        "last_success_before_window": (
            {"at": last.strftime("%Y-%m-%d %H:%M"), "failures_after": len(since),
             "first_failure": min(since).strftime("%m-%d %H:%M") if since else None}
            if last and last < start else None
        ),
        "write_balance": _write_balance(known),
        "scene_failures_by_day": dict(failure_days),
        "models": _model_stats(models),
        "retries": _status([r for r in models if r.get("attempt") == 2]),
    }


def _pair(ms):
    if not ms["n"]:
        return "—"
    return f"{ms['p50']:,.1f} / {ms['p95']:,.1f}"


def _ratio(s):
    return f"{s['ok']}/{s['n']}" if s["n"] else "—"


def render(stats: dict) -> str:
    total = stats["all"]
    lines = [
        "## 记忆处理的可靠性与耗时",
        "",
        "下表按开始时刻分组，成功数除以有终态的调用数。耗时均为毫秒，列出 P50 / P95，"
        "取排序后第 ⌈p×样本数⌉ 项。耗时缺失不会按零计。写场与检索含失败调用，摄入耗时单列失败样本。",
        "",
        "| 时段 | 摄入成功 | 失败返回 | 检索成功 | 检索耗时 | 写场成功 | 写场耗时 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in [*stats["weeks"], total]:
        lines.append(f"| {row.get('label', '全期')} | {_ratio(row['ingest'])} | {_pair(row['failed_ingest_ms'])} "
                     f"| {_ratio(row['recall'])} | {_pair(row['recall']['ms'])} "
                     f"| {_ratio(row['scene'])} | {_pair(row['scene']['ms'])} |")
    lines.append("")
    prior = stats["last_success_before_window"]
    if prior and prior["first_failure"]:
        lines.append(f"**窗口外定位。** 现存阶段日志最后一条摄入成功开始于 {prior['at']}，"
                     f"之后首条失败在 {prior['first_failure']}。从该成功之后到截止时点合计 "
                     f"{prior['failures_after']} 条失败，含窗口外记录。")
        lines.append("")
    fail = stats["ingest_failures"]
    if total["ingest"]["n"] > total["ingest"]["ok"]:
        lines.append(
            f"**摄入停在哪一步。** 有摄入终态的共 {total['ingest_days']} 天。失败记录中，"
            f"{fail['no_prepare']} 次缺视觉准备耗时，{fail['after_prepare_no_backend']} 次已有视觉准备耗时却缺后端耗时，"
            f"{fail['after_prepare_and_backend']} 次两项都有。按 `src/jshi/vision/memory.py`，"
            "只有后端正常返回才写入 `backend_ms`。缺值无法区分异常原因或判断是否已有部分写入。"
        )
        if fail["slowest_at"]:
            longest = total["failed_ingest_ms"]["max"]
            lines.append(
                f"失败返回至少 30 秒的有 {fail['at_least_30s']} 次，最长 {longest / 1000:.1f} 秒"
                f"（{fail['slowest_at']} 开始）。失败样本中视觉准备耗时为 {_pair(fail['prepare_ms'])} "
                f"（{fail['prepare_ms']['n']} 次）。"
                + (f"摄入锁等待最大 {fail['lock_ms']['max']:.3f} 毫秒。" if fail["lock_ms"]["n"] else "")
                + "应先核对摄入错误与消费游标。更快返回失败也会拉低耗时。"
            )
        lines.append("")
    lines.extend([
        "**读取与前台等待。** 检索分组按请求上限 `limit`，括号内为有耗时的调用数。"
        "上限取值受候选扩展、人物关联等因素影响，不能凭耗时差异推断因果。"
        "③装载源还包括其他来源，30投递包括有效性分析、条件检查和可能的异步提交，不含等待后台批次完成。",
        "",
        "| 时段 | 检索上限 12 | 检索上限大于 12 | ③装载源 | 30投递 |",
        "|---|---:|---:|---:|---:|",
    ])
    for row in [*stats["weeks"], total]:
        cells = [row[k] for k in ("recall_12_ms", "recall_above_12_ms", "sources_ms", "handoff_ms")]
        lines.append("| " + row.get("label", "全期") + " | " + " | ".join(
            f"{_pair(cell)} ({cell['n']})" for cell in cells) + " |")
    lines.append("")
    if stats["models"]:
        model_text = "，".join(f"{name} 成功 {_ratio(s)}（覆盖 {s['days']} 天）" for name, s in stats["models"].items())
        days = stats["scene_failures_by_day"]
        peak = max(days, key=days.get) if days else None
        lines.append(
            f"**片场写入。** 写场模型调用中，{model_text}。第二次尝试成功 {_ratio(stats['retries'])}。"
            + (f"写场失败最多的一天是 {peak}，占 {days[peak]}/{sum(days.values())} 次。" if peak else "")
            + "不同日期和模型的运行条件可能不同。调用成功后仍需校验和提交，同一活动可多次写场，片场提交也不代表双库已入库。"
        )
        lines.append("")
    coverage = "，".join(
        f"`{name}_timings.jsonl` " + ("缺失" if m["missing"] else f"{m['rows']} 行 / {m['days']} 天")
        for name, m in stats["files"].items()
    )
    invalid = sum(m["invalid"] for m in stats["files"].values())
    balance = stats["write_balance"]
    lines.append(f"**覆盖。** {coverage}。全文件无法解析或时间无效 {invalid} 行。窗口内慢调用采样 "
                 f"{stats['slow_samples']} 行、未分类阶段或写场记录 {stats['unclassified']} 行均不计入终态。"
                 f"写场及其模型调用缺结束记录 {balance['no_end']} 次、缺开始记录 {balance['no_start']} 次。"
                 "阶段日志仅观察经过 VisualMemory 包装的调用，不覆盖全部运行路径。")
    return "\n".join(lines)
