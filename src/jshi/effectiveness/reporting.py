"""报告只追加。启动时重建活动与最近报告的对应，不扫描或重评归档评分。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from jshi.core.evidence import origin

from .memory_analyzer import ANALYZER_NAME
from .port import EffectivenessReport
from .ratings import JsonlRatingStore, RatingRow


def append_jsonl(path: Path, record: dict) -> None:
    """先落盘再确认评分。上次异常中断留下的残行不得吞掉本次完整记录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell():
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        handle.write((json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode())
        handle.flush()
        os.fsync(handle.fileno())


@dataclass(frozen=True)
class Batch:
    report_id: str
    batch_id: str
    revision: int
    versions: dict[str, int]
    level: int | None
    reference_level: int | None
    evaluation: dict
    suggestion_id: str
    reason: str


class ReportHistory:
    def __init__(self, path: Path | None, ratings: JsonlRatingStore):
        self.path = path
        self.ratings = ratings
        self.last_regular: dict[str, datetime] = {}
        self.by_activity: dict[tuple[str, str], Batch] = {}
        if path and path.exists():
            self._check()
            with path.open("rb") as handle:
                for line in handle:
                    try:
                        self._index(json.loads(line))
                    except (AttributeError, ValueError, TypeError, KeyError, UnicodeError):
                        logging.getLogger(__name__).warning("跳过无法核对的评分报告")

    def _check(self) -> None:
        if self.ratings.space:
            self.ratings.space.assert_writable(self.path)
        if self.path.is_symlink() or (self.path.exists() and self.path.stat().st_nlink != 1):
            raise ValueError("拒绝共享的报告文件")

    def _index(self, record: dict) -> None:
        if record.get("analyzer") != ANALYZER_NAME:
            return
        subject = record["subject_id"]
        if not self.ratings.in_scope(subject, record.get("source") or {}):
            return
        ids = record.get("activity_ids")
        if (not isinstance(ids, list) or not ids or len(ids) != len(set(ids))
                or not all(isinstance(key, str) and key for key in ids)):
            # 无法确定样本边界的旧报告不能靠时间窗猜测。
            return
        policy = self.ratings.withdrawals
        if policy and policy.intersects(subject, ids):
            return
        findings = record["findings"]
        report_id = record["report_id"]
        created = datetime.fromisoformat(record["created_at"])
        versions = record.get("rating_versions", [0] * len(ids))
        if (not isinstance(report_id, str) or not report_id or not isinstance(versions, list)
                or not all(type(version) is int and version >= 0 for version in versions)):
            return
        batch = Batch(
            report_id=report_id, batch_id=record.get("batch_id", report_id),
            revision=int(record.get("revision", 1)),
            versions=dict(zip(ids, versions, strict=True)),
            level=record.get("strategy", {}).get("default_level"),
            reference_level=findings.get("reference_level"),
            evaluation=findings.get("evaluation", {}),
            suggestion_id=findings.get("decision", {}).get("suggestion_id", ""),
            reason=findings.get("reason", ""),
        )
        if batch.revision == 1 and created.tzinfo:
            self.last_regular[subject] = created
        for key in ids:
            self.by_activity[subject, key] = batch

    def append(self, report: EffectivenessReport, rows: list[RatingRow]) -> None:
        source = origin(self.path) if self.path else {}
        if not self.path and (space := self.ratings.space):
            source = origin(space.root)
        record = {
            "report_id": report.report_id,
            "source": source,
            "subject_id": report.subject_id,
            "activity_ids": [row.activity_id for row in rows],
            "rating_versions": [row.version for row in rows],
            "batch_id": report.findings["batch_id"],
            "revision": report.findings["revision"],
            "revises_report_id": report.findings["revises_report_id"],
            "analyzer": report.analyzer,
            "created_at": report.created_at.isoformat(),
            "materials_ref": report.materials_ref,
            "findings": dict(report.findings),
            "strategy": dict(report.strategy),
            "model_tag": report.model_tag,
            "analyzer_version": report.analyzer_version,
        }
        if self.path:
            self._check()
            append_jsonl(self.path, record)
        self._index(record)
