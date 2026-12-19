"""Tests use isolated timing traces only."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools.memory_quality import timing


class TimingTests(TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.start = datetime.fromisoformat("2026-11-29T00:00:00+08:00")
        self.end = self.start + timedelta(days=8)

    def write(self, name, rows):
        path = self.root / (name + "_timings.jsonl")
        with path.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        return path

    def analyze(self):
        return timing.analyze(self.root, self.start, self.end)

    def test_start_inclusive_end_exclusive_and_slow_call_is_only_a_sample(self):
        self.write("memory_phase", [
            dict(started_at="2026-11-28T13:00:00Z", operation="ingest", status="succeeded"),
            dict(started_at="2026-11-28T15:59:59Z", operation="ingest", status="failed"),
            dict(started_at="2026-11-28T16:00:00Z", operation="ingest", status="failed",
                 visual_prepare_ms=5, lock_wait_ms=0, total_ms=30_000),
            dict(started_at="2026-11-28T17:00:00Z", operation="recall", status="running_slow", total_ms=5000),
            dict(started_at="2026-11-28T17:00:00Z", operation="recall", status="succeeded", limit=12, total_ms=6000),
            dict(started_at="2026-12-05T16:00:00Z", operation="ingest", status="failed", total_ms=7),
            dict(started_at=self.end.isoformat(), operation="ingest", status="succeeded"),
        ])
        data = self.analyze()
        self.assertEqual([w["ingest"]["n"] for w in data["weeks"]], [1, 1])
        self.assertEqual(data["all"]["ingest"]["ok"], 0)
        self.assertEqual(data["last_success_before_window"]["failures_after"], 3)
        self.assertEqual(data["ingest_failures"]["no_prepare"], 1)
        self.assertEqual(data["ingest_failures"]["after_prepare_no_backend"], 1)
        self.assertEqual(data["ingest_failures"]["at_least_30s"], 1)
        self.assertEqual(data["all"]["recall"]["n"], 1)
        self.assertEqual(data["all"]["recall_12_ms"]["p50"], 6000)
        self.assertEqual(data["slow_samples"], 1)
        self.assertIn("0/2", timing.render(data))

    def test_write_attempts_are_separate_from_commits_and_missing_pairs(self):
        def row(phase, status, sec, **kwargs):
            return dict(started_at=(self.start + timedelta(seconds=sec)).isoformat(),
                        activity_id="private_id", phase=phase, status=status, **kwargs)

        self.write("write", [
            row("write", "started", 0),
            row("model", "started", 1, attempt=1),
            row("model", "error", 1, attempt=1, total_ms=20),
            row("model", "started", 2, attempt=2),
            row("model", "succeeded", 2, attempt=2, total_ms=30, model="private_name"),
            row("write", "failed", 0, total_ms=60),
            row("write", "started", 3),
            row("write", "succeeded", 4, total_ms=50),
        ])
        data = self.analyze()
        self.assertEqual(data["all"]["scene"]["n"], 2)
        self.assertEqual(data["all"]["scene"]["ok"], 1)
        self.assertEqual(data["all"]["scene"]["ms"]["p95"], 60)
        self.assertEqual(data["write_balance"], {"no_end": 1, "no_start": 1})
        self.assertEqual(data["retries"]["ok"], 1)
        self.assertNotIn("private", json.dumps(data) + timing.render(data))

    def test_invalid_rows_missing_sources_and_empty_activity_steps(self):
        path = self.write("activity", [
            dict(started_at=self.start.isoformat(), steps=[]),
            dict(started_at=self.start.isoformat(), steps=[["30投递", 0]], substeps=[["③装载源", 1]]),
            dict(started_at="2026-11-29T08:00:00", steps=[["30投递", 999]]),
            dict(started_at=self.start.isoformat(), steps=[["30投递", -1]], substeps=[["③装载源", True]]),
        ])
        with path.open("ab") as stream:
            stream.write(b"{")
        data = self.analyze()
        self.assertEqual(data["files"]["activity"]["invalid"], 2)
        self.assertEqual(data["all"]["handoff_ms"]["n"], 1)
        self.assertEqual(data["all"]["handoff_ms"]["p95"], 0)
        self.assertEqual(data["all"]["sources_ms"]["n"], 1)
        self.assertTrue(data["files"]["memory_phase"]["missing"])
        self.assertIn("缺失", timing.render(data))
        self.assertIsNone(data["all"]["failed_ingest_ms"]["p95"])

    def test_invalid_window(self):
        with self.assertRaises(ValueError):
            timing.analyze(self.root, self.end, self.start)
        with self.assertRaises(ValueError):
            timing.analyze(self.root, self.start.replace(tzinfo=None), self.end)
