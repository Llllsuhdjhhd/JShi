"""Recovery must prove coverage without writing the long-term store."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.memory import MemoryBatch, MemoryExperience, Rems3MemoryBackend
from jshi.memory.rems3 import batch_payload
from tools.memory_quality import backfill, ledger, offline


def row(seq, raw="正文。"):
    return dict(subject_id="stone", sequence=seq, segment_id=f"seg-{seq}", actor_kind="subject",
                output_kind="subject_reply", text_raw=raw, source_ids=[f"input-{seq}"],
                occurred_at="2026-11-25T10:00:00+08:00")


def experience(source):
    return MemoryExperience("stone", ledger.base_text(source), segment_id=source["segment_id"])


def test_historical_visual_line_needs_one_proven_match_outside_raw_text():
    source = row(1)
    item = experience(source)
    prefix = item.text + "\n"
    historical = "【视觉模块证据】[1]"
    fresh = "【视觉模块证据】[2]"
    enriched = replace(item, text=prefix + fresh)
    owned = set(ledger.fragments(source, prefix + historical))
    recovered, covered = backfill.recover(source, enriched, owned, {historical, fresh})
    assert covered and recovered.text == prefix + historical and recovered.ledger_text_chars == len(item.text)
    with pytest.raises(ValueError, match="无法唯一"):
        backfill.recover(source, enriched, owned, {fresh})
    other = "【视觉模块证据】[3]"
    with pytest.raises(ValueError, match="无法唯一"):
        backfill.recover(source, enriched, owned | set(ledger.fragments(source, prefix + other)), {historical, other})
    with pytest.raises(ValueError, match="部分来源"):
        backfill.recover(source, MemoryExperience("stone", enriched.text), owned, {historical})
    assert backfill.recover(row(2), enriched, owned, {historical}) == (enriched, False)


def test_effective_shadow_precedes_older_unclosed_buffer():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE events(subject_id, recall_metadata, content_raw, is_tombstoned);
            CREATE TABLE unclosed_events(subject_id, id, buffer_items);
            CREATE TABLE shadow(subject_id, buffer_items);
        """)
        def fragment(fid, residual):
            return dict(text="附件", fragment_id=fid, residual_id=residual)
        db.execute("INSERT INTO unclosed_events VALUES ('stone','live',?)",
                   (json.dumps([fragment("fallback", "live")]),))
        assert backfill.long_evidence(db)[0] == {"fallback"}
        db.execute("INSERT INTO shadow VALUES ('stone',?)",
                   (json.dumps([fragment("old", "closed"), fragment("new", "live")]),))
        assert backfill.long_evidence(db)[0] == {"new"}


@pytest.fixture
def stores(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE experience_ledger(subject_id, payload);
            CREATE TABLE experience_segments(subject_id, sequence, payload);
        """)
        cursors = {"memory_cursors": {"dual:local": 0, "dual:other": 42}}
        db.execute("INSERT INTO experience_ledger VALUES ('stone',?)", (json.dumps(cursors),))
        sources = [row(1), row(2, None), row(3, "另一句。"), row(4, "尾句。")]
        db.executemany("INSERT INTO experience_segments VALUES ('stone',?,?)",
                       [(r["sequence"], json.dumps(r)) for r in sources])
        owned = {fid for r in sources[:3] for fid in ledger.fragments(r, ledger.base_text(r))}
        monkeypatch.setattr(ledger, "point_map", lambda _: {"seg-1": "existing"})
        monkeypatch.setattr(backfill, "long_evidence", lambda _: (owned, set()))
        monkeypatch.setattr(backfill, "materialize", lambda db, rows, now: tuple(map(experience, rows)))
        db.execute("PRAGMA query_only=ON")
        yield {"subject": db, "points": None, "events": None}, sources, owned


def test_plan_skips_existing_and_blank_but_backfills_pending_tail(stores):
    db, _, _ = stores
    items, retry, resume, report = backfill.plan(db, "dual:local", offline.local("2026-11-25"))
    assert items == retry and [i.segment_id for i in items] == ["seg-1", "seg-3", "seg-4"]
    assert [i.segment_id for i in resume] == ["seg-4"]
    assert (report["through"], report["head"]) == (3, 4)
    assert (report["existing"], report["empty"], report["missing"]) == (1, 1, 2)


def test_plan_cannot_advance_across_hole_or_out_of_scope_history(stores):
    db, sources, owned = stores
    owned.difference_update(ledger.fragments(sources[0], ledger.base_text(sources[0])))
    with pytest.raises(ValueError, match="不能跨越"):
        backfill.plan(db, "dual:local", offline.local("2026-11-25"))
    with pytest.raises(ValueError, match="窗口外"):
        backfill.plan(db, "dual:local", offline.local("2026-11-26"))


def test_adapter_keeps_boundary_before_model_signature_resolves_and_supports_old_engines():
    class EarlyModel:
        model_fields = {"text": None, "ledger_text_chars": None}

        def __init__(self, **data):
            self.data = data

    class Legacy:
        def __init__(self, *, subject_id, text, objects, interlocutor, source_ids, occurred_at, segment_id, origin):
            self.text = text

    item = replace(MemoryExperience("stone", "", media=({"frame": "f"},)), text="【匠石当时已有的现场认识】位置 · 书房")
    payload = batch_payload(MemoryBatch("b", "stone", (item,), 1, 1))
    for model in (EarlyModel, Legacy):
        backend = SimpleNamespace(_engine_types=(SimpleNamespace, model))
        converted, = Rems3MemoryBackend._to_engine_batch(backend, payload).experiences
        if model is EarlyModel:
            assert converted.data["ledger_text_chars"] == 0 and "media" not in converted.data
        else:
            assert converted.text == item.text


def test_preservation_detects_mutation_even_when_size_is_unchanged(tmp_path):
    path = tmp_path / backfill.POINTS
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(":memory:")) as old, closing(sqlite3.connect(path)) as new:
        for conn, value in ((old, "原有记录"), (new, "被修改了")):
            conn.execute("CREATE TABLE points(id PRIMARY KEY, point)")
            conn.execute("INSERT INTO points VALUES (1,?)", (value,))
            conn.commit()
        with pytest.raises(ValueError, match="原有记录发生变化"):
            backfill.verify_preserved({"points": old}, tmp_path, 0)


def test_candidate_output_must_be_outside_all_archives(tmp_path):
    source, other = tmp_path / "source", tmp_path / "other"
    other.mkdir()
    (other / "space_manifest.json").write_text("{}")
    for destination in (source / "candidate", other / "nested" / "candidate"):
        with pytest.raises(ValueError):
            backfill.check_output(source, destination)
        assert not destination.exists()
    backfill.check_output(source, tmp_path / "separate")


def test_plan_stops_before_materializing_withdrawn_segments(stores):
    db, _, _ = stores
    subject = db["subject"]
    subject.execute("PRAGMA query_only=OFF")
    subject.execute("UPDATE experience_segments SET payload=? WHERE sequence=1",
                    (json.dumps(dict(row(1), state_delta={"withdrawn": True})),))
    subject.execute("PRAGMA query_only=ON")
    with pytest.raises(ValueError, match="撤回"):
        backfill.plan(db, "dual:local", offline.local("2026-11-25"))
