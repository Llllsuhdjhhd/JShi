"""Read retained evidence from an offline copy. Never register or open a runtime."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from jshi.core import data_space, diagnostics, withdrawal

STREAMS = ("recall_traces", "memory_phase_timings", "write_timings", "activity_timings")
BUSINESS = ("memory_ratings", "effectiveness_reports", "tuning_suggestions")
ARCHIVE = "memory_ratings.archive.sqlite3"
DETAIL = {name + suffix for name in (*STREAMS, "errors") for suffix in (".jsonl", ".previous.jsonl")}


def require_legacy(root, dual=None):
    for path in (root / data_space.MANIFEST, (dual or root) / data_space.STORE_MARKER,
                 root / withdrawal.MANIFEST, root / "runs"):
        if path.exists() or path.is_symlink():
            raise ValueError("受管档案或身份不完整，禁止按旧版游标核查或补写")


def layout(root, entry):
    """Resolve storage inside the copy. Never follow the manifest back to its original root."""
    profile = data_space._read(root)
    original = Path(profile["root"])
    if (root == original or original in root.parents or profile["run_purpose"] != "live" or profile.get("source_space_id")
            or profile.get("subject_id") != "stone" or not profile.get("owner_id")):
        raise ValueError("只支持独立的 stone 正式档案离线副本，不可直接检查原档或混用试用记录")
    data_space.check_tree(root)
    if withdrawal.withdrawal_status(root)["entries"]:
        raise ValueError("涉及撤回记录，当前离线报告不支持此档案")
    store = profile["stores"].get("dual", {})
    relative = Path(store.get("path", "."))
    if (not store.get("initialized") or store.get("backend") != "rems3"
            or entry.get("backend", "rems3") != "rems3" or relative.is_absolute()
            or relative == Path(".") or ".." in relative.parts
            or Path(entry["data_dir"]) not in (relative, original / relative)):
        raise ValueError("dual 库未初始化或目录与清单不一致")
    dual = root / relative
    binding = dict(space_id=profile["space_id"], storage_id=store["storage_id"], generation=store["generation"])
    if json.loads((dual / data_space.STORE_MARKER).read_text(encoding="utf-8")) != binding:
        raise ValueError("dual 库身份或代际不匹配")
    recent = Path(store.get("recent_path", relative / "recent_memory"))
    configured = entry.get("settings", {}).get("REMS_RECENT_MEMORY__PATH")
    if (".." in recent.parts or not recent.is_relative_to(relative) or recent == relative
            or configured and Path(configured) not in (recent, original / recent)):
        raise ValueError("近期库不在对应的 dual 目录或与清单不符")
    return profile, dual, root / recent


def inputs(root, profile, dual):
    """Include only matching runs. Repeat the inventory after copying to detect rotation."""
    store = profile["stores"]["dual"]
    binding = dict(module="dual", storage_id=store["storage_id"], generation=store["generation"])
    files = {root / data_space.MANIFEST, dual / data_space.STORE_MARKER}
    for name in (withdrawal.MANIFEST, ARCHIVE, *(s + ".jsonl" for s in BUSINESS)):
        if (root / name).exists():
            files.add(root / name)
    for path in (root / "runs").glob("*/run_manifest.json"):
        run_id = path.parent.name
        if not re.fullmatch("[0-9a-f]{32}", run_id):
            continue
        run = json.loads(path.read_text(encoding="utf-8"))
        if (run.get("schema_version") != 1 or run.get("run_id") != run_id or run.get("subject_id") != "stone"
                or run.get("space_id") != profile["space_id"] or run.get("run_purpose") != "live"
                or run.get("memory_store") != binding or run.get("status") not in ("completed", "failed")):
            continue
        files.add(path)
        directory = root / "diagnostics" / run_id
        if directory.is_dir():
            files.update(p for p in directory.iterdir()
                         if p.name in DETAIL or re.fullmatch(r"window-[0-9]{1,12}\.jsonl", p.name))
    return files


def _rows(copy, name):
    archive = copy / ARCHIVE
    if name == "memory_ratings" and archive.exists():
        with closing(sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for payload, in db.execute("SELECT payload FROM ratings"):
                yield json.loads(payload)
    path = copy / (name + ".jsonl")
    if path.is_file():
        with path.open("rb") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)


def report_logs(copy, profile):
    """Project verified evidence to the legacy analyzers, without inventing missing samples."""
    runs = {p.parent.name for p in (copy / "runs").glob("*/run_manifest.json")}
    result = copy / "report"
    result.mkdir()

    def belongs(row, key):
        source = row.get(key)
        return (row.get("subject_id", "stone") == "stone" and isinstance(source, dict)
                and source.get("space_id") == profile["space_id"] and source.get("run_id") in runs
                and source.get("run_purpose") == "live")

    for name in (*STREAMS, *BUSINESS):
        target = result / (name + ".jsonl")
        if name in STREAMS:
            rows = (row for row in diagnostics.iter_diagnostics(copy / target.name, include_samples=True)
                    if belongs(row, "_diagnostic") and row["_diagnostic"].get("stream") == name)
        else:
            records = _rows(copy, name)
            if name == "memory_ratings":
                # Apply hot overrides before filtering by run, so stale archive rows stay hidden.
                records = {(r["subject_id"], r["activity_id"]): r for r in records}.values()
            rows = (row for row in records if belongs(row, "source"))
        first = next(rows, None)
        if first is not None:
            with target.open("x", encoding="utf-8") as out:
                print(json.dumps(first, ensure_ascii=False), file=out)
                for row in rows:
                    print(json.dumps(row, ensure_ascii=False), file=out)
    return result
