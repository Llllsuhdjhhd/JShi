"""Build and check a private Mem0 candidate. Never install it or call long-term ingest."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jshi.experienceledger.sqlite import _segment_from_dict
from jshi.memory.contracts import MemoryBatch, MemoryExperience
from jshi.memory.rems3 import experience_payload
from jshi.memory.shell import MemoryShell
from jshi.memorycontrol.inprocess import _experience_text, _interlocutor_for, _origin_for
from jshi.situation.store import SituationStore
from jshi.vision.memory import VisualMemory
from jshi.vision.store import VisionStore

from . import ledger, managed, offline

SUBJECT = "stone"
POINTS = "qdrant/collection/recent/storage.sqlite"


def require(condition, message):
    if not condition:
        raise ValueError(message)


class _VisionReader(VisionStore):
    def __init__(self, db):
        self.connection = db

    def db(self):
        return nullcontext(self.connection)


class _SceneReader(SituationStore):
    def __init__(self, db):
        self.connection = db

    def _transaction(self, *, write=False):
        require(not write, "只允许读取现场材料")
        return nullcontext(self.connection)


def materialize(db, rows, now):
    # Same order as JShi: ledger -> situation -> visual associations. No writes or LLM.
    items = []
    for row in rows:
        seg = _segment_from_dict(row)
        items.append(MemoryExperience(
            subject_id=seg.subject_id, text=_experience_text(seg, "匠石"),
            objects=dict(seg.objects or {}), source_ids=seg.source_ids, segment_id=seg.segment_id,
            occurred_at=seg.occurred_at, origin=_origin_for(seg.output_kind),
            interlocutor=_interlocutor_for(seg, seg.subject_id)))
    batch = MemoryBatch("offline", SUBJECT, tuple(items), rows[0]["sequence"], rows[-1]["sequence"],
                        created_at=now)
    shell = MemoryShell(None)
    shell.situation = _SceneReader(db["subject"])
    annotated = tuple(shell._with_situation(batch, item) for item in items)
    visual = VisualMemory(None, _VisionReader(db["vision"]))
    prepared, _ = visual.prepare_batch(replace(batch, experiences=annotated))
    return prepared.experiences


def long_evidence(db):
    owned, visual = set(), set()
    for meta, text in db.execute(
        "SELECT recall_metadata,content_raw FROM events WHERE subject_id=? AND NOT is_tombstoned", (SUBJECT,)
    ):
        data = json.loads(meta or "{}") or {}
        owned.update(data.get("refinement", {}).get("source_fragment_ids", []))
        visual.update(line.strip() for line in text.splitlines() if line.startswith("【视觉模块证据】["))
    # Match old_days._load_buffer: only the live part of shadow is authoritative.
    residuals = {key: json.loads(raw or "[]") for key, raw in db.execute(
        "SELECT id,buffer_items FROM unclosed_events WHERE subject_id=?", (SUBJECT,))}
    shadow = db.execute("SELECT subject_id,buffer_items FROM shadow").fetchall()
    require(len(shadow) <= 1, "存在多份启动缓冲")
    live = []
    if shadow:
        subject, raw = shadow[0]
        require(subject == SUBJECT or not json.loads(raw or "[]"), "启动缓冲主体不一致")
        live = [i for i in json.loads(raw or "[]") if i.get("text")
                and (i.get("residual_id") is None or i["residual_id"] in residuals)]
    for item in live or [i for group in residuals.values() for i in group]:
        if item.get("fragment_id"):
            owned.add(item["fragment_id"])
            if item["text"].startswith("【视觉模块证据】["):
                visual.add(item["text"])
    return owned, visual


def recover(row, item, owned, visual):
    """Use a historical visual line only if its exact source and offset prove ownership."""
    ids = set(ledger.fragments(row, item.text))
    if ids <= owned:
        return item, True
    if not ids & owned:
        return item, False
    offset = item.text.rfind("\n【视觉模块证据】[")
    require(offset >= item.ledger_text_chars, f"第 {row['sequence']} 段只有部分来源可核验")
    prefix = item.text[:offset+1]
    matches = [prefix + line for line in visual if set(ledger.fragments(row, prefix + line)) <= owned]
    require(len(matches) == 1, f"第 {row['sequence']} 段的历史画面附注无法唯一确定")
    return replace(item, text=matches[0]), True


def plan(db, key, start):
    s = db["subject"]
    original = s.execute("SELECT payload FROM experience_ledger WHERE subject_id=?", (SUBJECT,)).fetchone()[0]
    cursor = json.loads(original)["memory_cursors"][key]
    now = datetime.now(offline.BEIJING)
    rows = [json.loads(p) for p, in s.execute(
        "SELECT payload FROM experience_segments WHERE subject_id=? ORDER BY sequence", (SUBJECT,))]
    require(not any((r.get("state_delta") or {}).get("withdrawn") for r in rows),
            "台账含撤回或待复核记录，拒绝建立候选库")
    points = ledger.point_map(db["points"])
    pending = [r for r in rows if r["sequence"] > cursor]
    require(all(start <= offline.local(r["occurred_at"]) <= now for r in pending), "游标后有窗口外经历")
    prior = [r for r in rows if r["sequence"] <= cursor and offline.local(r["occurred_at"]) >= start]
    if prior:
        require(all(i.segment_id in points or not i.text.strip() for i in materialize(db, prior, now)),
                "游标前有未处理的原文或现场材料，需另行核对")
    if not pending:
        return [], [], (), dict(cursor=cursor, through=cursor, head=cursor,
                                pending=0, prior=len(prior), missing=0, categories={})
    owned, visual = long_evidence(db["events"])
    prepared = materialize(db, pending, now)
    through = cursor
    counts, categories = Counter(), Counter()
    items, retry = [], []
    for seq, (row, item) in enumerate(zip(pending, prepared, strict=True), cursor + 1):
        require(row["sequence"] == seq and item.segment_id == row["segment_id"], "段号不连续或配对错误")
        if not item.text.strip():
            require(not ledger.base_text(row).strip(), "有基础原文未投递")
            covered = True
            counts["empty"] += 1
        else:
            restored, covered = recover(row, item, owned, visual)
            if not covered and item.segment_id not in points:
                require(item.text == ledger.base_text(row), "未封存的尾段含未经核验的附加材料")
            retry.append(item)
            items.append(restored)
            counts["restored_visual"] += restored.text != item.text
            if item.segment_id in points:
                counts["existing"] += 1
            else:
                categories[ledger.category(row)] += 1
                counts["scene_only"] += not item.ledger_text_chars
        if covered:
            require(seq == through + 1, "长期未接管的段位于中间，不能跨越")
            through = seq
    segment_ids = {i.segment_id for i in items}
    require(len(segment_ids) == len(items), "段号重复")
    report = dict(cursor=cursor, through=through, head=pending[-1]["sequence"], pending=len(pending),
                  prior=len(prior), missing=sum(categories.values()), categories=dict(categories), **counts)
    # The first flush after a cursor change starts with a fresh visual deduplication set.
    tail = pending[through - cursor:]
    resume = materialize(db, tail, now) if tail else ()
    require(all(not i.text.strip() or i.segment_id in segment_ids for i in resume),
            "恢复后的首批含新增段，需另行核对")
    return items, retry, resume, report


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(root, dual):
    paths = [root / name for name in ("subject.sqlite3", "vision/vision.sqlite3", "memory-modules.json")]
    paths.append(dual / "rems.db")
    paths.extend(p for p in (dual / "recent_memory").rglob("*") if p.is_file() and p.name != ".lock")
    data = {}
    for path in paths:
        require(path.resolve() == path, "不接受符号链接")
        stamp = offline.fingerprint(path)
        data[str(path.relative_to(root))] = digest(path)
        require(offline.fingerprint(path) == stamp, "复制时文件发生变化")
    return data


def verify_preserved(db, candidate, expected):
    """Compare each old SQLite record byte-for-byte to its counterpart on the closed copy."""
    for name, rel, table in [("points", POINTS, "points"), ("history", "history.db", "history")]:
        path = candidate / rel
        offline.fingerprint(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            require(con.execute("PRAGMA quick_check").fetchall() == [("ok",)], "候选库完整性检查失败")
            old = {row[0]: tuple(row) for row in db[name].execute(f"SELECT * FROM {table}")}
            added = 0
            for record in con.execute(f"SELECT * FROM {table}"):
                if record[0] in old:
                    require(record == old.pop(record[0]), "原有记录发生变化")
                else:
                    added += 1
            require(not old and added == expected, f"{name} 新旧记录数不符")


def verify_item(row, item):
    p = row.payload
    require(p["rems_subject"] == item.subject_id and p["rems_segment"] == item.segment_id
            and p["rems_sources"] == list(item.source_ids) and p["rems_time"] == item.occurred_at.timestamp()
            and p["rems_origin"] == item.origin and p.get("rems_interlocutor") == item.interlocutor
            and set(p["rems_objects"]) == (set(item.objects.values()) | ({item.interlocutor} if item.interlocutor else set())),
            "来源、时间或人物归属不匹配")


def build_candidate(db, candidate, items, retry, resume, report):
    from rems.config import REMSConfig
    from rems.port import MemoryBatch as Batch, MemoryExperience as Experience
    from rems.services.recent_memory import Mem0RecentMemory
    import torch

    class AppendOnly(Mem0RecentMemory):
        # Backfill must neither expire other memories nor compact or reset history.
        def maintain(self, *, force=False):
            require(not force and self.disk_bytes() < self.policy.cleanup_trigger_bytes, "需要清理时停止补写")
            return {}

        def _compact(self, *, initialize=False, clear_history=False):
            require(initialize and not clear_history, "禁止清理历史记录")

    require("ledger_text_chars" in Experience.model_fields, "需使用修复后的 old_days")
    config = REMSConfig(_env_file=None)
    config.storage.database_url = "sqlite:///:memory:"
    config.recent_memory.path = str(candidate)
    config.recent_memory.process_isolation = False
    config.recent_memory.cleanup_batch_size = 16384
    config.embedding.device = "cpu"
    torch.set_num_threads(min(torch.get_num_threads(), 4))

    def batch(chunk):
        return Batch(subject_id=SUBJECT, experiences=tuple(Experience(**experience_payload(i)) for i in chunk))

    existing = ledger.point_map(db["points"])
    missing = [i for i in items if i.segment_id not in existing]
    require(len(missing) == report["missing"], "补写计划不一致")
    with closing(AppendOnly(config, background=False)) as recent:
        # No dual pipeline is constructed. Mem0 alone owns all writes and embeddings.
        for idx in range(0, len(missing), 128):
            recent.ingest_batch(batch(missing[idx:idx+128]))
            print(f"副本已补 {min(idx + 128, len(missing))}/{len(missing)}", file=sys.stderr, flush=True)
    verify_preserved(db, candidate, len(missing))
    with closing(AppendOnly(config, background=False)) as recent:
        # Retry with today's actual projection, including the pre-existing enriched records.
        recent.ingest_batch(batch(retry))
        if resume:
            recent.ingest_batch(batch(resume))
            # Also exercise callers that predate the optional ledger boundary.
            legacy = [dict(experience_payload(i)) for i in resume]
            for payload in legacy:
                payload.pop("ledger_text_chars")
            recent.ingest_batch(Batch(subject_id=SUBJECT, experiences=tuple(Experience(**p) for p in legacy)))
        report["resume_checked"] = len(resume)
        records = {}
        for row in recent._records():
            sid = row.payload["rems_segment"]
            require(sid not in records, "重开后发现重复段号")
            records[sid] = row
        require(len(records) == len(existing) + len(missing), "重投后记录数不一致")
        for item in items:
            row = records[item.segment_id]
            verify_item(row, item)
            if item.segment_id in existing:
                require(str(row.id) == existing[item.segment_id], "原始编号变动")
            else:
                require(row.payload["data"] == item.text, "新增原文不符")
        report.update(before=len(existing), after=len(records), checked=len(items))
        samples = [i for i in missing if i.ledger_text_chars and len(i.text) >= 16 and "无动作" not in i.text]
        queries = [samples[k] for k in sorted({0, len(samples)//2, len(samples)-1})] if samples else []
        for item in queries:
            result = recent.recall(SUBJECT, item.text)
            require(any(r.event_id == "mem0:" + str(records[item.segment_id].id) for r in result),
                    "检索样本未返回对应原文")
        report["queries"] = len(queries)
    verify_preserved(db, candidate, len(missing))


def check_output(root, output):
    require(not output.is_relative_to(root), "候选目录必须位于输入档案之外")
    for parent in output.parents:
        for name in ("space_manifest.json", ".jshi-store.json", "subject.sqlite3", "rems.db"):
            marker = parent / name
            require(not marker.is_symlink() and not marker.exists(), "禁止在其他档案或记忆库内生成候选副本")
    require(not output.exists(), "候选目录已存在")


def stage(root, start, output):
    root, output = root.resolve(), output.resolve()
    managed.require_legacy(root)
    entry = json.loads((root / "memory-modules.json").read_text())["modules"]["dual"]
    dual = (root / entry["data_dir"]).resolve()
    require(dual.parent == root and dual.name.startswith("rems-dual-"), "仅支持独立 dual 目录")
    managed.require_legacy(root, dual)
    check_output(root, output)
    state = inventory(root, dual)
    with offline.snapshot(root) as (db, _, key, module):
        require(all(module.values()), "模块配置与本次恢复方案不符")
        items, retry, resume, report = plan(db, key, start)
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr, flush=True)
        if not report["missing"]:
            require(inventory(root, dual) == state, "核对期间源库发生变化")
            return report
        check_output(root, output)
        output.mkdir(mode=0o700, parents=False, exist_ok=False)
        candidate = output / "candidate"
        shutil.copytree(dual / "recent_memory", candidate)
        require(inventory(root, dual) == state, "源库发生变化")
        build_candidate(db, candidate, items, retry, resume, report)
    require(inventory(root, dual) == state, "补写期间源库有变动，禁止切换")
    hashes = {str(p.relative_to(candidate)): digest(p) for p in candidate.rglob("*")
              if p.is_file() and p.name != ".lock"}
    (output / "verified.json").write_text(json.dumps(
        dict(source=state, candidate=hashes, report=report), ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--since", type=offline.local, required=True)
    parser.add_argument("--output", type=Path, required=True, help="全新的私有目录，仅保存候选副本及校验结果")
    args = parser.parse_args()
    print(f"Mem0 离线候选库 PID {os.getpid()}", file=sys.stderr, flush=True)
    cache = str(Path.home() / ".cache/huggingface")
    with TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HOME": tmp, "HF_HOME": cache, "HF_HUB_OFFLINE": "1", "MEM0_DIR": tmp,
        "MEM0_TELEMETRY": "false", "HF_HUB_DISABLE_PROGRESS_BARS": "1", "TOKENIZERS_PARALLELISM": "false",
    }, clear=True):
        print(json.dumps(stage(args.data_dir, args.since, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
