"""Print a content-free report from a stable JShi dual snapshot."""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from . import events, ledger, recall, timing
from .offline import BEIJING, local, snapshot


def analyze(root: Path, start: datetime, end: datetime) -> dict:
    if not start.tzinfo or not end.tzinfo or start >= end:
        raise ValueError("请指定带时区的非空时段")
    start, end = start.astimezone(BEIJING), end.astimezone(BEIJING)
    with snapshot(root, report_only=True) as (db, logs, key, module):
        segments, created, times, no_actions = ledger.analyze(
            db, start, end, key, managed=module.get("managed", False))
        return {
            "start": start.isoformat(), "end": end.isoformat(), "module": module,
            "ledger": segments,
            "events": events.analyze(db, logs, start, end, created, times, no_actions),
            "recall": recall.analyze(logs, start, end),
            "timing": timing.analyze(logs, start, end),
        }


def render(report: dict) -> str:
    settings = report["module"]
    flags = {"default_dual": "默认 dual", "old_days": "实现目录 JShi_memory_old_days",
             "l1": "L1 索引", "recent": "启用 Mem0", "isolated": "近期库进程隔离"}
    config = "、".join(name if settings[key] else f"未确认「{name}」" for key, name in flags.items())
    scope = ("受管离线副本的日志和投递失败只统计 stone 当前 dual 库代际可核实的留存明细。"
             "轮转、采样、缺失或仅有汇总的时段无法推断总量和全量成功率。"
             if settings.get("managed") else "日志统计覆盖该目录全部主体。")
    return "\n\n".join([
        "## 统计范围与配置",
        f"北京时间从 {report['start']} 到 {report['end']}，含起点、不含终点。"
        "台账、事件、派生记忆和后端轨迹限定主体 stone。"
        f"{scope}"
        "时间窗口约束带时间的记录，游标、缓冲、近期库点、存量失败和待评阶段取采集时快照。",
        f"模块注册表核对项为{config}。实际双路返回以 REMS 轨迹为准。",
        ledger.render(report["ledger"]),
        events.render(report["events"]),
        recall.render(report["recall"]),
        timing.render(report["timing"]),
    ])


def main():
    parser = argparse.ArgumentParser(description="离线核对本机 dual 记忆质量，输出脱敏汇总。请提供静止的独立离线副本。")
    parser.add_argument("--data-dir", type=Path, required=True, help="含 memory-modules.json 的数据目录")
    parser.add_argument("--start", type=local, required=True, help="起点，ISO 时间，省略时区按北京时间")
    parser.add_argument("--end", type=local, required=True, help="终点，不含此刻")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    try:
        report = analyze(args.data_dir, args.start, args.end)
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == "json" else render(report))


if __name__ == "__main__":
    main()
