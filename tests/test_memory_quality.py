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
