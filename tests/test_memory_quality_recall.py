"""The recall audit operates only on isolated JSONL fixtures."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tools.memory_quality import recall


class RecallTests(TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.start = datetime.fromisoformat("2026-11-29T00:00:00+08:00")
        self.end = self.start + timedelta(days=8)
        for log in ("recall_traces", "memory_ratings", "effectiveness_reports", "tuning_suggestions"):
            (self.root / (log + ".jsonl")).touch()

    def add(self, name, activity, *, subject="private_user", at="2026-11-28T16:00:00Z", **fields):
        row = dict(subject_id=subject, activity_id=activity, created_at=at, **fields)
        with (self.root / (name + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def analyze(self):
        data = recall.analyze(self.root, self.start, self.end)
        self.assertNotIn("private", json.dumps(data) + recall.render(data))
        return data

    def test_trace_cohort_and_delayed_feedback(self):
        self.add("recall_traces", "before", at="2026-11-28T15:59:59Z", status="completed")
        self.add("recall_traces", "current", status="completed", elapsed_ms=9)
        self.add("recall_traces", "late", at="2026-12-05T16:00:00Z", status="completed", elapsed_ms=19)
        self.add("recall_traces", "after", at=self.end.isoformat(), status="completed")
        self.add("memory_ratings", "before", coverage="missing")
        self.add("memory_ratings", "current", subject="another_user", coverage="sufficient")
        self.add("memory_ratings", "current", at="2026-12-05T16:00:00Z", coverage="thin")
        self.add("memory_ratings", "late", at=self.end.isoformat(), coverage="thin")
        s = self.analyze()
        self.assertEqual(s["traces"], 2)
        self.assertEqual((s["p50_ms"], s["p95_ms"]), (9, 19))
        self.assertEqual(s["prior_turn_ratings"], 1)
        self.assertEqual(s["unmatched_ratings"], 1)
        self.assertEqual(s["coverage"], {"thin": 1})
        self.assertEqual([w["rated_turns"] for w in s["weeks"]], [1, 0])
        self.assertEqual(s["median_feedback_hours"], 168)

    def test_source_funnel_and_partial_ratings(self):
        loaded = ["EVT-private", "mem0:private", "insight:private", "private_other"]
        self.add("recall_traces", "p", status="completed", query="private_query", candidate_ids=loaded,
                 recalled_event_ids=loaded, reused_ids=["mem0:private", "EVT-unused"])
        self.add("recall_traces", "q", status="completed", candidate_ids=loaded[:2],
                 recalled_event_ids=loaded[:1], skipped_ids=loaded[1:2])
        self.add("memory_ratings", "p", coverage="thin", gap_query="private_gap", gap_consumed=True, items=[
            dict(ref=loaded[0], relevance="related", helps_understanding=0),
            dict(ref=loaded[1], relevance="related", used_in_reply="unused"),
            dict(ref=loaded[2], relevance="partial", misleading=True),
        ])
        self.add("memory_ratings", "q", coverage="missing", items=[
            dict(ref=loaded[0], relevance="unrelated"),
            dict(ref=loaded[1], relevance="related"),
        ])
        s = self.analyze()
        self.assertEqual((s["dual_candidates"], s["dual_loaded"]), (2, 1))
        self.assertEqual((s["loaded_in_rated"], s["rated_items"]), (5, 4))
        self.assertEqual(s["relevance"], {"related": 2, "partial": 1, "unrelated": 1})
        self.assertEqual((s["consumed"], s["help_score"], s["unused"]), (1, 1, 1))
        self.assertEqual((s["with_related"], s["both_related"], s["thin_with_related"]), (1, 1, 1))
        self.assertEqual((s["reused"], s["reused_loaded"]), (2, 1))
        self.assertEqual(s["sources"]["insight"]["misleading"], 1)
        self.assertEqual(s["sources"]["other"]["loaded"], 1)
        self.assertEqual(s["sources"]["event"]["peak"], 2)
        self.assertEqual(s["issues"], {"评分未对应本轮装入": 1})

    def test_missing_fields_unknown_values_and_corrupt_input(self):
        self.add("recall_traces", "p", status="disabled", elapsed_ms=0)
        self.add("recall_traces", "q", status="empty_query")
        self.add("recall_traces", "r", status="partial_error", elapsed_ms=10)
        self.add("recall_traces", "s", status="private_unknown")
        self.add("recall_traces", "t", at="2026-11-29T00:00:00")
        with (self.root / "recall_traces.jsonl").open("ab") as f:
            f.write(b"{")
        s = self.analyze()
        self.assertEqual(s["statuses"], {"disabled": 1, "empty_query": 1, "partial_error": 1, "other": 1})
        self.assertEqual(s["completed"], 0)
        self.assertIsNone(s["p95_ms"])
        self.assertEqual(sum(s["issues"].values()), 2)

    def test_duplicate_ids_and_separate_policy_reports(self):
        self.add("recall_traces", "p", status="completed", candidate_ids=["EVT-1"],
                 recalled_event_ids=["EVT-1", "EVT-1"])
        self.add("memory_ratings", "p", coverage="missing")
        self.add("memory_ratings", "p", items=[dict(ref="EVT-1", relevance="unrelated"),
                                               dict(ref="EVT-1", relevance="related")])
        self.add("effectiveness_reports", "p", analyzer="memory_quality",
                 strategy=dict(basis="heuristic", recall_mode="precision"))
        self.add("tuning_suggestions", "p", counter_id="ratings.unrelated_ratio", applied=False)
        s = self.analyze()
        self.assertEqual(s["loaded"], 1)
        self.assertEqual(s["rated_turns"], 1)
        self.assertEqual(s["relevance"], {"related": 1})
        self.assertEqual(s["sources"]["event"]["sole_related_turns"], 1)
        self.assertEqual(sum(s["issues"].values()), 3)
        self.assertEqual(s["policy"], {"reports": 1, "heuristic_precision": 1, "suggestions": 1, "not_applied": 1})

    def test_invalid_window(self):
        with self.assertRaises(ValueError):
            recall.analyze(self.root, self.end, self.start)
        with self.assertRaises(ValueError):
            recall.analyze(self.root, self.start.replace(tzinfo=None), self.end)
