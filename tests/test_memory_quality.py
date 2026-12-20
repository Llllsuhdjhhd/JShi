"""No runtime clients. The complete dual layout below is synthetic and disposable."""
from contextlib import closing
import hashlib
import json
import sqlite3

import pytest

from tools.memory_quality import events, ledger, offline
from tools.memory_quality.__main__ import analyze, render


def create(path, schema, *inserts):
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(schema)
        for table, values in inserts:
            db.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", values)


def item(seq, text, delivery="played"):
    return dict(subject_id="stone", segment_id=f"00000000-0000-0000-0000-{seq:012}",
                sequence=seq, output_kind="subject_reply", text_raw=text,
                state_delta={"delivery": delivery}, source_ids=[],
                occurred_at=f"2026-11-28T16:00:0{seq}Z")


def blob(sid):
    return b"\x8c\x02id\x94\x8c$" + b"f" * 36 + b"\x94\x8c\x0crems_segment\x94\x8c$" + sid.encode() + b"\x94"


@pytest.fixture
def fixture_root(tmp_path):
    entry = dict(data_dir="rems-dual-example", source_root="../JShi_memory_old_days",
                 settings={"REMS_RECENT_MEMORY__ENABLED": True})
    (tmp_path / "memory-modules.json").write_text(json.dumps({"default": "dual", "modules": {"dual": entry}}))
    cursors = {offline.cursor_key(tmp_path, entry): 1, "dual:stale": 42}
    dual = tmp_path / entry["data_dir"]
    recent = dual / "recent_memory"
    planned, sealed, pending, missing = segments = [
        item(1, "secret-plan", "planned_audio"), item(2, "secret-a。"), item(3, "secret-b。"), item(4, "secret-c。")
    ]
    create(tmp_path / "subject.sqlite3", """
        CREATE TABLE experience_segments(subject_id,sequence,segment_id,payload);
        CREATE TABLE experience_ledger(subject_id,payload);
        CREATE TABLE experience_ingest(subject_id,payload);
        CREATE TABLE activities(subject_id,trigger,created_at);
    """, ("experience_ledger", ("stone", json.dumps({"memory_cursors": cursors}))),
        ("experience_ingest", ("stone", json.dumps({"status": "failed", "reason":
            "Existing segment has different raw text secret-error 超时"}))),
        *(("experience_segments", ("stone", x["sequence"], x["segment_id"], json.dumps(x))) for x in segments))
    fid, = ledger.fragments(sealed, ledger.base_text(sealed))
    buffered, = ledger.fragments(pending, ledger.base_text(pending))
    meta = {"source_dates": ["2026-11-29T00:00:02"], "refinement": {"source_fragment_ids": [fid]},
            "interlocutor_attributions": [{"segment_id": missing["segment_id"], "object_id": "secret-person"}]}
    create(dual / "rems.db", """
        CREATE TABLE events(subject_id,event_id,create_time,recall_metadata,is_tombstoned,seal_reason,
                            content_raw,summaries,role_list,source_ids);
        CREATE TABLE stored_marks(subject_id,input_id,event_ids);
        CREATE TABLE unclosed_events(subject_id,buffer_items);
        CREATE TABLE recall_traces(subject_id,created_at,items);
        CREATE TABLE white_painting_entries(subject_id,event_id,role_id,create_time);
        CREATE TABLE portrait_summaries(subject_id,created_at);
        CREATE TABLE person_experience_evidence(subject_id,created_at);
        CREATE TABLE person_experience_revisions(subject_id,created_at);
    """, ("events", ("stone", "EVT-secret", "2026-11-29 00:02", json.dumps(meta), 0, "closed", "secret",
                    '{"L1":"secret"}', "[]", "[]")),
        ("stored_marks", ("stone", missing["segment_id"], '["EVT-secret"]')),
        ("unclosed_events", ("stone", json.dumps([{"fragment_id": buffered}]))),
        ("recall_traces", ("stone", "2026-11-29 00:03", json.dumps([
            dict(event_id="EVT-secret", object_id="secret-person", occurred_at=sealed["occurred_at"], summary_level="L3"),
            dict(event_id="mem0:secret", occurred_at="2026-10-01T00:00:00Z")]))))
    create(recent / "history.db", "CREATE TABLE history(event,created_at,memory_id,new_memory);",
           ("history", ("ADD", sealed["occurred_at"], "f"*36, "secret")))
    create(recent / "qdrant/collection/recent/storage.sqlite", "CREATE TABLE points(point BLOB);",
           ("points", (blob(sealed["segment_id"]),)))
    create(tmp_path / "reflection_memory.sqlite3", """
        CREATE TABLE observations(subject,run_id,activity_id,outcome,stage,status);
        CREATE TABLE insights(subject,created);
    """)
    create(tmp_path / "vision/vision.sqlite3", "CREATE TABLE delivered(subject,snapshot);")
    for name in offline.LOGS:
        (tmp_path / (name + ".jsonl")).touch()
    return tmp_path


def test_full_report_read_only_and_content_free(fixture_root):
    def state():
        return {p: offline.fingerprint(p) for p in fixture_root.rglob("*") if p.is_file()}

    before = state()
    result = analyze(fixture_root, offline.local("2026-11-29"), offline.local("2026-11-30"))
    assert before == state()
    data = result["ledger"]
    assert (data["cursor"], data["pending"], data["pending_points"]) == (1, 3, 1)
    assert data["all"] == dict(n=4, base=3, blank=1, sealed=1, buffered=1, partial=0, unmatched=1,
                               marked=1, recent=1)
    assert data["mark_outside"] == data["failures"]["both"] == 1
    back = result["events"]["backend"]
    assert back["dual"] == back["flagged"] == back["levels"]["L3"] == 1
    assert back["ages"]["mem0"]["under7"] == 0
    assert "secret" not in render(result) + json.dumps(result)


def test_snapshot_refuses_wal_and_releases_on_error(fixture_root):
    with pytest.raises(RuntimeError):
        with offline.snapshot(fixture_root) as (db, folder, *_):
            with pytest.raises(sqlite3.OperationalError):
                db["subject"].execute("CREATE TABLE bad(id)")
            raise RuntimeError("stop")
    assert not folder.exists()
    with pytest.raises(sqlite3.ProgrammingError):
        db["events"].execute("SELECT 1")
    (fixture_root / "subject.sqlite3-wal").touch()
    with pytest.raises(ValueError, match="日志文件"):
        with offline.snapshot(fixture_root):
            pytest.fail("WAL snapshot must be rejected")


def test_fragment_source_offset_and_planned_speech():
    planned = item(1, "unplayed", "planned_audio")
    assert ledger.base_text(planned) == ""
    planned["state_delta"]["embodied"] = "点头"
    assert ledger.base_text(planned) == "匠石：（动作：点头）"
    planned["source_ids"] = ["upstream"]
    ids = list(ledger.fragments(planned, "好。 好。"))
    assert ids == [hashlib.sha256(json.dumps(["stone", ["upstream"], offset, "好。"],
                                             ensure_ascii=False).encode()).hexdigest() for offset in (0, 3)]


def test_unknown_attribution_is_not_assumed_wrong():
    meta = {"source_dates": ["2026-11-29 00:00"], "interlocutor_attributions": [
        {"segment_id": "a", "object_id": "x"}, {"segment_id": "b", "object_id": "x"},
        {"segment_id": "c", "object_id": "y"}]}
    times = {"a": offline.local("2026-11-28 23:59"), "c": offline.local("2026-11-28T16:00:00Z")}
    assert events.attributes(meta, times) == (3, 1, 1, set())


def test_unrecognized_point_is_not_silently_counted_as_missing():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE points(point BLOB)")
        db.execute("INSERT INTO points VALUES (?)", (b"unknown",))
        with pytest.raises(ValueError, match="格式不兼容"):
            ledger.point_map(db)


def test_no_observations_in_window(fixture_root):
    report = analyze(fixture_root, offline.local("2026-12-07"), offline.local("2026-12-08"))
    assert report["ledger"]["all"]["n"] == 0
    assert report["events"]["total"]["samples"] == []
    assert "无记录" in render(report)


def test_disjoint_sources_can_still_share_irrelevant_action_link():
    times = {"empty-action": offline.local("2026-11-29 00:01:00")}
    pairs = [
        ({"source_ids": json.dumps([n]), "content_raw": "匠石：（动作：无动作）"},
         {"source_dates": [f"2026-11-29 00:0{n}:00"], "refinement": {"source_fragment_ids": [str(n)]},
          "interlocutor_attributions": [{"segment_id": "empty-action", "object_id": "person"}]})
        for n in (2, 3)
    ]
    assert events.cross_check(pairs, times, set(times)) == {
        "adjacent": 1, "no_action_outside": 2, "same_action": 2,
    }
    pairs[1][0]["source_ids"] = pairs[0][0]["source_ids"]
    assert "adjacent" not in events.cross_check(pairs, times, set(times))


def test_snapshot_rejects_concurrent_change(fixture_root, monkeypatch):
    copy = offline.shutil.copyfile

    def copy_then_modify(src, dst):
        copy(src, dst)
        if src.name == "subject.sqlite3":
            with (fixture_root / "memory_ratings.jsonl").open("a") as out:
                out.write("{}\n")

    monkeypatch.setattr(offline.shutil, "copyfile", copy_then_modify)
    with pytest.raises(ValueError, match="复制期间变化"):
        with offline.snapshot(fixture_root):
            pytest.fail("Concurrent edit must be detected")


def _managed_cursors(root, cursors):
    with closing(sqlite3.connect(root / "subject.sqlite3")) as db, db:
        db.execute("UPDATE experience_ledger SET payload=? WHERE subject_id='stone'",
                   (json.dumps({"memory_cursors": cursors}),))


@pytest.fixture
def managed_copy(fixture_root):
    root = fixture_root
    dual = root / "rems-dual-example"
    binding = dict(storage_id="b" * 32, generation=2)
    store = dict(**binding, backend="rems3", path=dual.name, initialized=True,
                 cursor_namespace=binding["storage_id"] + ":2", recent_initialized=True,
                 recent_path=dual.name + "/recent_memory")
    manifest = dict(schema_version=1, space_id="a" * 32, owner_id="owner", subject_id="stone",
                    root=str(root.parent / "original"), run_purpose="live", active_store="dual",
                    stores={"dual": store})
    (root / "space_manifest.json").write_text(json.dumps(manifest))
    (dual / ".jshi-store.json").write_text(json.dumps(dict(**binding, space_id=manifest["space_id"])))
    _managed_cursors(root, {store["cursor_namespace"]: 1, binding["storage_id"] + ":1": 3, "dual:stale": 42})
    for stream in ("recall_traces", "memory_phase_timings", "write_timings", "activity_timings"):
        (root / (stream + ".jsonl")).unlink()  # Only the empty placeholders from fixture_root.
    return root


def _managed_report(root):
    return analyze(root, offline.local("2026-11-29"), offline.local("2026-11-30"))


def test_managed_report_counts_only_retained_dual_samples_and_current_ratings(managed_copy):
    root = managed_copy
    stamp = "2026-11-29T00:03:00+08:00"

    def rows(path, *items):
        path.write_text("".join(json.dumps(row) + "\n" for row in items))

    def emit(run_id, generation):
        source = dict(space_id="a" * 32, run_id=run_id, run_purpose="live")
        run = dict(**source, schema_version=1, subject_id="stone", status="completed", started_at=stamp,
                   memory_store=dict(module="dual", storage_id="b" * 32, generation=generation))
        path = root / "runs" / run_id / "run_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(run))
        logs = root / "diagnostics" / run_id
        logs.mkdir(parents=True)
        trace = dict(subject_id="stone", created_at=stamp, status="completed", query="secret",
                     candidate_ids=["EVT-secret"], recalled_event_ids=["EVT-secret"])
        first, second = [dict(**trace, activity_id=f"{generation}-{n}",
                              _diagnostic=dict(**source, stream="recall_traces", sequence=n)) for n in (1, 2)]
        phase = dict(subject_id="stone", started_at=stamp, operation="ingest", status="succeeded",
                     _diagnostic=dict(**source, stream="memory_phase_timings", sequence=3))
        rows(logs / "recall_traces.jsonl", first)
        rows(logs / "memory_phase_timings.jsonl", phase)
        minute = int(offline.local(stamp).timestamp() // 60)
        rows(logs / f"window-{minute}.jsonl", first, second, phase)
        return source

    source = emit("c" * 32, 2)
    prior = emit("d" * 32, 1)
    rating = dict(subject_id="stone", created_at=stamp, source=source, coverage="thin")
    create(root / "memory_ratings.archive.sqlite3", """
        CREATE TABLE ratings(subject_id, activity_id, created_at REAL, payload, PRIMARY KEY(subject_id,activity_id));
    """, *(("ratings", ("stone", key, offline.local(stamp).timestamp(), json.dumps(dict(rating, activity_id=key))))
           for key in ("2-1", "2-2")))
    rows(root / "memory_ratings.jsonl", dict(rating, activity_id="2-1", coverage="sufficient"),
         dict(rating, activity_id="1-1", source=prior), dict(rating, activity_id="old", source={}))
    report_row = dict(subject_id="stone", created_at=stamp, analyzer="memory_quality")
    rows(root / "effectiveness_reports.jsonl", report_row, dict(report_row, source=source))

    def state():
        return {p: offline.fingerprint(p) for p in root.rglob("*") if p.is_file()}

    before = state()
    report = _managed_report(root)
    assert state() == before
    assert report["module"]["managed"] is True and report["ledger"]["cursor"] == 1
    recall = report["recall"]
    assert recall["traces"] == recall["ratings_in_window"] == recall["rated_turns"] == 2
    assert "recall_traces 同活动重复，取末行" not in recall["issues"]
    assert recall["coverage"] == {"sufficient": 1, "thin": 1}
    assert recall["policy"]["reports"] == 1
    assert report["timing"]["all"]["ingest"]["n"] == 1
    assert "留存明细" in render(report)
    assert "secret" not in render(report) + json.dumps(report)


@pytest.mark.parametrize("fault", ["marker", "cursor"])
def test_managed_report_rejects_wrong_identity_or_missing_exact_cursor(managed_copy, fault):
    if fault == "marker":
        path = managed_copy / "rems-dual-example" / ".jshi-store.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), generation=1)))
    else:
        _managed_cursors(managed_copy, {"b" * 32 + ":1": 3, "dual:stale": 1})
    with pytest.raises(ValueError):
        _managed_report(managed_copy)


def test_managed_copy_does_not_enable_legacy_recovery_or_infer_missing_samples(managed_copy):
    with pytest.raises(ValueError, match="受管"):
        with offline.snapshot(managed_copy):
            pytest.fail("The recovery snapshot must not open a registered space")
    report = _managed_report(managed_copy)
    assert report["module"]["coverage"] == "retained_details_only"
    assert report["timing"]["files"]["memory_phase"]["missing"]
    assert report["recall"]["traces"] == 0
    assert not any(report["ledger"]["failures"].values())  # Unscoped historical failure.


@pytest.mark.parametrize("fault", ["original", "withdrawal", "partial", "mixed", "link"])
def test_managed_copy_fails_closed(managed_copy, fault):
    root = managed_copy
    path = root / "space_manifest.json"
    if fault == "original":
        path.write_text(json.dumps(dict(json.loads(path.read_text()), root=str(root))))
    elif fault == "withdrawal":
        path.write_text(json.dumps(dict(json.loads(path.read_text()), withdrawal_watermark={"count": 1})))
    elif fault == "partial":
        path.rename(root / "missing-manifest")
    elif fault == "mixed":
        entry = json.loads((root / "memory-modules.json").read_text())["modules"]["dual"]
        old = offline.cursor_key(root.parent / "original", entry)
        _managed_cursors(root, {"b" * 32 + ":2": 1, old: 2})
    else:
        (root / "diagnostics").symlink_to(root / "vision", target_is_directory=True)
    with pytest.raises(ValueError):
        _managed_report(root)
