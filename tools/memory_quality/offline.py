"""Read a quiescent dual data directory without opening a live database or a memory client."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

BEIJING = timezone(timedelta(hours=8))
LOGS = ("recall_traces", "memory_ratings", "effectiveness_reports", "tuning_suggestions",
        "memory_phase_timings", "write_timings", "activity_timings")


def local(stamp: str) -> datetime:
    # REMS stores local naive datetimes. Ledger and Mem0 use explicit offsets.
    value = datetime.fromisoformat(stamp)
    return value.astimezone(BEIJING) if value.tzinfo else value.replace(tzinfo=BEIJING)


def weeks(start, end):
    while start < end:
        right = min(end, start + timedelta(days=7))
        yield start, right, f"{start:%m-%d} 至 {right - timedelta(microseconds=1):%m-%d}"
        start = right


def cursor_key(root: Path, entry: dict) -> str:
    # Same identity as jshi.memory.modules.select_module, without mutating the environment.
    identity = [entry.get("backend", "rems3"),
                os.path.normcase(str((root / entry["data_dir"]).resolve())),
                os.path.normcase(str((root / entry["source_root"]).resolve()))]
    return "dual:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]


def fingerprint(path: Path):
    for suffix in ("-wal", "-journal"):
        if Path(str(path) + suffix).exists():
            raise ValueError(f"{path.name} 有日志文件，请使用已一致导出的离线副本")
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@contextmanager
def snapshot(root: Path):
    """Use file copies only. Fail closed on WAL, concurrent edits or missing evidence."""
    root = root.resolve()
    registry = root / "memory-modules.json"
    original = fingerprint(registry)
    config = json.loads(registry.read_text(encoding="utf-8"))
    entry = config["modules"]["dual"]
    dual = (root / entry["data_dir"]).resolve()
    if dual.parent != root or not dual.name.startswith("rems-dual-"):
        raise ValueError("仅支持数据目录中独立的 rems-dual-* 库")
    files = {
        "subject": root / "subject.sqlite3",
        "events": dual / "rems.db",
        "history": dual / "recent_memory/history.db",
        "points": dual / "recent_memory/qdrant/collection/recent/storage.sqlite",
        "reflection": root / "reflection_memory.sqlite3",
        "vision": root / "vision/vision.sqlite3",
    }
    logs = [root / (name + ".jsonl") for name in LOGS]
    sources = [*files.values(), *logs]
    if any(p.resolve() != p for p in sources):
        raise ValueError("请使用不含符号链接的数据副本")
    before = {p: fingerprint(p) for p in sources}
    with TemporaryDirectory(prefix="jshi-audit-") as tmp, ExitStack() as stack:
        dest = Path(tmp)
        for path in sources:
            shutil.copyfile(path, dest / path.name)
        if fingerprint(registry) != original or any(fingerprint(p) != before[p] for p in sources):
            raise ValueError("数据在复制期间变化，已放弃本次统计")
        db = {}
        for name, path in files.items():
            uri = (dest / path.name).as_uri() + "?mode=ro&immutable=1"
            conn = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            db[name] = conn
        settings = entry["settings"]
        module = {
            "default_dual": config.get("default") == "dual",
            "old_days": Path(entry["source_root"]).name == "JShi_memory_old_days",
            "l1": settings.get("REMS_RECALL_EVENT_INDEX_LEVEL") == "L1",
            "recent": settings.get("REMS_RECENT_MEMORY__ENABLED") is True,
            "isolated": settings.get("REMS_RECENT_MEMORY__PROCESS_ISOLATION") is True,
        }
        yield db, dest, cursor_key(root, entry), module
