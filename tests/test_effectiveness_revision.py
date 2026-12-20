"""400 的原批次修订、仅建议、跨运行隔离和撤回。"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from jshi.core.data_space import prepare_space
from jshi.core.withdrawal import apply_withdrawal
from jshi.effectiveness import InProcessEffectiveness, JsonlRatingStore, RatingRow
from jshi.effectiveness.port import utc_now
from jshi.memory.strategy import RecallStrategyStore
from jshi.models import MemoryRating, MemoryRatings


def service(root, *, recent=0):
    strategy = RecallStrategyStore(root / "recall_strategy.json")
    if not strategy.known_ids():
        strategy.apply("s", default_level=2)
    return InProcessEffectiveness(
        ratings=JsonlRatingStore(root / "memory_ratings.jsonl", recent=recent),
        reports_path=root / "effectiveness_reports.jsonl",
        suggestions_path=root / "tuning_suggestions.jsonl",
        strategy=strategy,
    )


def reports(root):
    return [json.loads(line) for line in
            (root / "effectiveness_reports.jsonl").read_text().splitlines()]


def rating(*, extra=False, ref="x", gap=""):
    items = (MemoryRating(ref, "unrelated"),)
    if extra:
        items += (MemoryRating("a", "related"), MemoryRating("b", "related"))
    return MemoryRatings(items=items, gap_query=gap)


def fill(eff, offset=0):
    for key in range(offset, offset + 8):
        eff.record_ratings("s", str(key), rating())


def test_corrections_recompute_only_original_batch_and_preserve_conclusions(tmp_path, monkeypatch):
    eff = service(tmp_path)
    fill(eff)
    eff.run_due("s")
    first, = reports(tmp_path)
    assert first["strategy"]["default_level"] == 1
    assert first["findings"]["sample"]["rated_items"] == 8
    assert first["findings"]["sample"]["coverage"]["unknown"] == 8
    suggestion, = eff.suggestions.rows
    assert suggestion["report_id"] == first["report_id"]
    assert not suggestion["applied"] and not suggestion["approved"]
    original = eff.ratings.list("s")
    eff.record_ratings("s", "next", rating())
    for key in range(8):
        eff.record_ratings("s", str(key), rating(extra=True))
    # 补评已持久化，但原批次大部分评分已归档，重启后须能续办。
    eff = service(tmp_path)
    monkeypatch.setattr(eff.ratings, "list", lambda *a, **k: pytest.fail("禁止全库重扫"))
    eff.run_due("s")
    old, updated = reports(tmp_path)
    assert old == first
    assert updated["activity_ids"] == old["activity_ids"]
    assert updated["rating_versions"] == [2] * 8
    assert updated["batch_id"] == old["batch_id"]
    assert updated["revises_report_id"] == old["report_id"]
    assert updated["revision"] == 2 and old["revision"] == 1
    assert updated["strategy"]["default_level"] == 2
    findings = updated["findings"]
    assert findings["features"]["unrelated_ratio"] == 0.3333
    assert findings["sample"]["rated_activities"] == 8
    assert findings["sample"]["rated_items"] == 24
    assert findings["sample"]["mixed_activities"] == 8
    assert findings["sample"]["opportunities"] is None
    assert findings["sample"]["cutoff_at"] == updated["created_at"]
    assert findings["decision"]["previous_level"] == 1
    assert findings["decision"]["supersedes_suggestion_id"] == suggestion["id"]
    assert findings["decision"]["improvement_verified"] is None
    assert [r.activity_id for r in eff.ratings.unanalyzed("s")] == ["next"]
    assert not eff.ratings.revisions("s")
    assert eff.ratings.batch("s", ("0",))[0].created_at == original[0].created_at
    assert eff.suggestions.rows == [suggestion]
    assert RecallStrategyStore(tmp_path / "recall_strategy.json").get("s").default_level == 2

    eff.record_ratings("s", "0", rating(extra=True))
    eff.run_due("s")
    assert len(reports(tmp_path)) == 2
    eff.record_ratings("s", "0", rating())
    eff.run_due("s")
    latest = reports(tmp_path)[-1]
    assert latest["revision"] == 3
    assert latest["revises_report_id"] == updated["report_id"]
    assert latest["findings"]["changed_activity_ids"] == ["0"]


def test_parallel_due_retry_and_restarts_are_idempotent(tmp_path, monkeypatch):
    eff = service(tmp_path)
    fill(eff)
    with monkeypatch.context() as patch:
        def interrupted(_):
            raise OSError("acknowledgement interrupted")
        patch.setattr(eff.ratings, "mark_analyzed", interrupted)
        eff.run_due("s")
    assert len(eff.ratings.unanalyzed("s")) == 8
    eff = service(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(eff.run_due, ["s"] * 8))
    assert not eff.ratings.unanalyzed("s")
    assert len(reports(tmp_path)) == 1
    fill(eff, 8)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(eff.run_due, ["s"] * 8))
    first, second = reports(tmp_path)
    assert first["batch_id"] != second["batch_id"]
    assert second["findings"]["decision"]["duplicate_of"] == eff.suggestions.rows[0]["id"]
    assert len(eff.suggestions.rows) == 1
    eff = service(tmp_path)
    eff.record_ratings("s", "2", rating(extra=True))
    eff.run_due("s")
    assert reports(tmp_path)[-1]["batch_id"] == first["batch_id"]
    assert reports(tmp_path)[-1]["findings"]["sample"]["rated_items"] == 10
    assert len(eff.suggestions.rows) == 1


def test_suggestion_interrupted_after_report_recovers_same_id(tmp_path, monkeypatch):
    eff = service(tmp_path)
    fill(eff)

    def interrupted(_):
        raise OSError("suggestion write interrupted")

    monkeypatch.setattr(eff.suggestions, "append", interrupted)
    eff.run_due("s")
    report, = reports(tmp_path)
    assert not eff.suggestions.rows
    assert len(eff.ratings.unanalyzed("s")) == 8
    restored = service(tmp_path)
    restored.run_due("s")
    restored.run_due("s")
    suggestion, = restored.suggestions.rows
    assert suggestion["id"] == report["findings"]["decision"]["suggestion_id"]
    assert suggestion["report_id"] == report["report_id"]
    assert not restored.ratings.unanalyzed("s")
    assert reports(tmp_path) == [report]


def test_restart_clock_ignores_late_revisions_and_counter_excludes_old_rows(tmp_path, monkeypatch):
    eff = service(tmp_path)
    # 已结清的旧样本即使时间戳夹在新样本之间，也不能进入新建议的分母。
    now = utc_now()
    for key in range(8):
        eff.ratings.append(RatingRow("s", str(key), items=[{"ref": "x", "relevance": "unrelated"}],
                                     created_at=now - timedelta(minutes=key + 1)))
    eff.ratings.append(RatingRow("s", "old", items=[{"ref": "other", "relevance": "related"}],
                                 created_at=now - timedelta(minutes=4), analyzed=True))
    monkeypatch.setattr("jshi.effectiveness.inprocess.utc_now", lambda: now)
    eff.run_due("s")
    assert eff.suggestions.rows[0]["count"] == 1.0
    eff.record_ratings("s", "3", rating(extra=True))
    monkeypatch.setattr("jshi.effectiveness.inprocess.utc_now", lambda: now + timedelta(hours=22))
    eff.run_due("s")
    eff.ratings.append(RatingRow("s", "recent", coverage="thin", created_at=now + timedelta(hours=23)))
    eff = service(tmp_path)
    monkeypatch.setattr("jshi.effectiveness.inprocess.utc_now", lambda: now + timedelta(hours=24))
    eff.run_due("s")
    assert reports(tmp_path)[-1]["activity_ids"] == ["recent"]


def test_unlinked_legacy_correction_preserves_gap_without_recount(tmp_path):
    eff = service(tmp_path)
    eff.ratings.append(RatingRow("s", "old", gap_query="question", analyzed=True))
    eff.consume_gap("s")
    eff.record_ratings("s", "old", rating(gap="question"))
    eff.run_due("s")
    assert not eff.reports()
    assert not eff.ratings.revisions("s")
    assert not eff.pending_gap_query("s")
    eff.record_ratings("s", "old", rating(gap="new question"))
    eff.run_due("s")
    assert eff.pending_gap_query("s") == "new question"


def test_future_registration_waits_until_cutoff(tmp_path, monkeypatch):
    eff = service(tmp_path)
    now = utc_now()
    for key in range(8):
        eff.ratings.append(RatingRow("s", str(key), coverage="thin",
                                     created_at=now + timedelta(seconds=key)))
    monkeypatch.setattr("jshi.effectiveness.inprocess.utc_now", lambda: now + timedelta(seconds=6))
    eff.run_due("s")
    assert not eff.reports()
    monkeypatch.setattr("jshi.effectiveness.inprocess.utc_now", lambda: now + timedelta(seconds=7))
    eff.run_due("s")
    assert len(eff.reports()) == 1


def test_legacy_report_with_activity_ids_revised_only_on_new_feedback(tmp_path):
    eff = service(tmp_path)
    for key in range(8):
        eff.ratings.append(RatingRow("s", str(key), analyzed=True, coverage="missing"))
    old = {"subject_id": "s", "report_id": "legacy", "analyzer": "memory_quality",
           "created_at": utc_now().isoformat(), "activity_ids": list(map(str, range(8))),
           "analyzer_version": "rules-v2", "strategy": {"default_level": 3}, "findings": {}}
    (tmp_path / "effectiveness_reports.jsonl").write_text(json.dumps(old) + "\n")
    restored = service(tmp_path)
    restored.run_due("s")
    assert reports(tmp_path) == [old]
    restored.record_ratings("s", "2", MemoryRatings(coverage="sufficient"))
    restored.run_due("s")
    original, revision = reports(tmp_path)
    assert original == old
    assert revision["revises_report_id"] == "legacy"
    assert revision["findings"]["changed_activity_ids"] == ["2"]
    assert not revision["findings"]["decision"]["comparable"]
    assert not restored.suggestions.rows


def test_managed_restart_checks_origin_and_rejects_unverifiable_pending_rows(tmp_path):
    root = tmp_path / "run"
    with prepare_space(root, run_purpose="test", subject_id="s") as first:
        eff = service(root)
        fill(eff)
        eff.run_due("s")
        eff.record_ratings("s", "pending", rating())
        path = root / "memory_ratings.jsonl"
        payload = json.loads(path.read_text())
        payload["source"]["run_id"] = "0" * 32
        path.write_text(json.dumps(payload) + "\n")
    with prepare_space(root, run_purpose="test", subject_id="s") as second:
        restored = service(root)
        assert not restored.ratings.unanalyzed("s")
        restored.record_ratings("s", "0", rating(extra=True))
        restored.run_due("s")
        original, correction = reports(root)
        assert correction["revises_report_id"] == original["report_id"]
        assert correction["source"]["run_id"] == second.run_id
        assert correction["findings"]["sample"]["run_ids"] == [first.run_id]
        row, = restored.ratings.batch("s", ("0",))
        assert row.source["run_id"] == first.run_id
        assert row.revision_source["run_id"] == second.run_id


@pytest.mark.parametrize("backend,status", [("inprocess", "ineffective"), ("rems3", "unverified")])
def test_bound_backend_investigates_without_proposing_or_applying(tmp_path, backend, status):
    with prepare_space(tmp_path / "run", run_purpose="test") as space:
        space.manifest.update(active_store="test", stores={"test": {"backend": backend}})
        eff = service(space.root)
        fill(eff)
        eff.run_due("s")
        report, = eff.reports()
        assert report.findings["mechanism"]["status"] == status
        assert report.findings["decision"]["status"] == "investigate"
        assert not report.findings["decision"]["applied"]
        assert not eff.suggestions.rows
        assert eff.strategy.get("s").default_level == 2


def test_subject_scope_and_rejection_of_cross_space_reports(tmp_path):
    with prepare_space(tmp_path / "one", run_purpose="test") as first:
        with prepare_space(tmp_path / "two", run_purpose="test") as second:
            eff = service(first.root)
            with pytest.raises(ValueError):
                InProcessEffectiveness(ratings=eff.ratings,
                                       reports_path=second.root / "effectiveness_reports.jsonl")
            for key in range(8):
                eff.record_ratings("other", str(key), MemoryRatings(coverage="missing"))
            fill(eff)
            eff.run_due("s")
            assert not eff.reports("other")
            assert len(eff.ratings.unanalyzed("other")) == 8
            eff.run_due("other")
            assert len(eff.suggestions.rows) == 2


@pytest.mark.parametrize("recent", [0, 512])
def test_withdrawal_removes_affected_batch_and_all_revisions(tmp_path, recent):
    eff = service(tmp_path, recent=recent)
    for key in range(7):
        eff.record_ratings("s", str(key), rating())
    eff.record_ratings("s", "7", MemoryRatings(items=(MemoryRating("memory:victim", "related"),)))
    eff.run_due("s")
    assert "7" not in eff.suggestions.rows[0]["sample_activity_ids"]
    eff.record_ratings("s", "0", rating(extra=True))
    eff.run_due("s")
    assert len(reports(tmp_path)) == 2
    fill(eff, 8)
    eff.run_due("s")
    apply_withdrawal(tmp_path, "s", "memory", "victim", "derived")
    retained, = reports(tmp_path)
    assert retained["activity_ids"] == list(map(str, range(8, 16)))
    restored = service(tmp_path, recent=recent)
    assert not restored.suggestions.rows
    assert not restored.ratings.batch("s", ("7",))
    restored.record_ratings("s", "1", rating(extra=True))
    restored.run_due("s")
    assert reports(tmp_path) == [retained]
    with pytest.raises(ValueError):
        restored.ratings.append(RatingRow("s", "new", items=[{"ref": "memory:victim"}]))
