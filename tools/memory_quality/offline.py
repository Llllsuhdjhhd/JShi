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

from jshi.core.data_space import MANIFEST

from . import managed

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


def cursor_key(root: Path, entry: dict, *, offline_copy=False) -> str:
    # For managed copies, normalize the recorded paths lexically. Never visit the original.
    def identity_path(value):
        path = root / value
        return os.path.normcase(os.path.normpath(path) if offline_copy else str(path.resolve()))

    identity = [entry.get("backend", "rems3"), identity_path(entry["data_dir"]),
                identity_path(entry["source_root"]) if entry.get("source_root") else None]
    return "dual:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]


def fingerprint(path: Path):
    for suffix in ("-wal", "-journal"):
        if Path(str(path) + suffix).exists():
            raise ValueError(f"{path.name} 有日志文件，请使用已一致导出的离线副本")
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@contextmanager
def snapshot(root: Path, *, report_only=False):
    """Use file copies only. Fail closed on WAL, concurrent edits or missing evidence."""
    if root.is_symlink():
        raise ValueError("请使用不含符号链接的数据副本")
    root = root.resolve()
    registry = root / "memory-modules.json"
    if registry.is_symlink():
        raise ValueError("注册表不可为链接")
    original = fingerprint(registry)
    config = json.loads(registry.read_text(encoding="utf-8"))
    entry = config["modules"]["dual"]
    profile = None
    marker = root / MANIFEST
    if report_only and marker.is_file() and not marker.is_symlink():
        profile, dual, recent = managed.layout(root, entry)
        key = profile["stores"]["dual"]["cursor_namespace"]
    else:
        dual = root / entry["data_dir"]
        if dual.parent != root or not dual.name.startswith("rems-dual-") or dual.is_symlink():
            raise ValueError("仅支持数据目录中独立的 rems-dual-* 库")
        managed.require_legacy(root, dual)
        recent = dual / "recent_memory"
        key = cursor_key(root, entry)
    files = {
        "subject": root / "subject.sqlite3",
        "events": dual / "rems.db",
        "history": recent / "history.db",
        "points": recent / "qdrant/collection/recent/storage.sqlite",
        "reflection": root / "reflection_memory.sqlite3",
        "vision": root / "vision/vision.sqlite3",
    }

    def inventory():
        if profile:
            logs = managed.inputs(root, profile, dual)
        else:
            managed.require_legacy(root, dual)
            logs = {root / (name + ".jsonl") for name in LOGS}
        paths = set(files.values()) | logs
        if any(p.resolve() != p or not p.is_file() or p.stat().st_nlink != 1 for p in paths):
            raise ValueError("请使用不含链接且文件完整的数据副本")
        return {p: fingerprint(p) for p in paths}

    before = inventory()
    with TemporaryDirectory(prefix="jshi-audit-") as tmp, ExitStack() as stack:
        dest = Path(tmp)
        for path in before:
            target = dest / path.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if fingerprint(registry) != original or inventory() != before:
            raise ValueError("数据在复制期间变化，已放弃本次统计")
        if profile and managed.layout(dest, entry)[0] != profile:
            raise ValueError("复制的库身份与清单不符")
        db = {}
        for name, path in files.items():
            uri = (dest / path.relative_to(root)).as_uri() + "?mode=ro&immutable=1"
            conn = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            db[name] = conn
        settings = entry.get("settings", {})
        module = {
            "default_dual": config.get("default") == "dual",
            "old_days": Path(entry.get("source_root") or "").name == "JShi_memory_old_days",
            "l1": settings.get("REMS_RECALL_EVENT_INDEX_LEVEL") == "L1",
            "recent": settings.get("REMS_RECENT_MEMORY__ENABLED") is True,
            "isolated": settings.get("REMS_RECENT_MEMORY__PROCESS_ISOLATION") is True,
        }
        if profile:
            # As in _migrate_cursors, earlier stores may have unrelated path keys.
            old = cursor_key(Path(profile["root"]), entry, offline_copy=True)
            row = db["subject"].execute(
                "SELECT payload FROM experience_ledger WHERE subject_id=?", ("stone",)).fetchone()
            cursors = json.loads(row[0])["memory_cursors"] if row else {}
            if old in cursors and key in cursors and cursors[old] != cursors[key]:
                raise ValueError("同一 dual 库的新旧游标冲突，需核实迁移状态")
            module.update(managed=True, coverage="retained_details_only")
            dest = managed.report_logs(dest, profile)
        yield db, dest, key, module
