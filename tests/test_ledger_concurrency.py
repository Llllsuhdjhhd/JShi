"""Concurrency, transactional memory receipts and bounded reads on isolated ledgers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Barrier

import pytest

from jshi.experienceledger import ConsumerKind, InProcessExperienceLedger, SqliteExperienceLedger
from jshi.experienceledger.sqlite import unsettled_ingests
from jshi.memorycontrol import InProcessMemoryControl
from jshi.subject.turn_prompt import TurnPromptMixin


@pytest.mark.parametrize("mode", ["memory", "one", "two"])
def test_concurrent_input_and_playback_keep_all_segments(tmp_path, mode):
    path = tmp_path / "ledger.db"
    a = InProcessExperienceLedger() if mode == "memory" else SqliteExperienceLedger(path)
    b = SqliteExperienceLedger(path) if mode == "two" else a
    assert a.head_sequence("s") == b.head_sequence("s") == 0
    barrier = Barrier(2, timeout=10)

    def append(ledger, incoming):
        results = []
        for n in range(30):
            barrier.wait()
            if incoming:
                row = ledger.append_external("s", actor_object_id="p", text_raw=f"input{n}")
            else:
                row = ledger.append_subject_reply("s", text_raw=f"played{n}")
            results.append(row)
        return results

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(append, a, True), pool.submit(append, b, False)
        expected = sorted(left.result() + right.result(), key=lambda r: r.sequence)
    assert [r.sequence for r in expected] == list(range(1, 61))
    assert len({r.segment_id for r in expected}) == 60
    assert a.head_sequence("s") == b.head_sequence("s") == 60
    reopened = a if mode == "memory" else SqliteExperienceLedger(path)
    assert reopened.list_experiences("s") == tuple(expected)
    assert reopened.list_experiences("s", after_sequence=57) == tuple(expected[-3:])
    assert reopened.apply_context_assessment("s").segment_refs == tuple(r.segment_id for r in expected)


def test_two_ledgers_preserve_newer_metadata_and_reassign_failed_append(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    a = SqliteExperienceLedger(path, memory_namespace="a")
    b = SqliteExperienceLedger(path, memory_namespace="b")
    a.append_internal("s", text_raw="first")
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("disk")
        patch.setattr(a, "_write", fail)
        with pytest.raises(OSError):
            a.append_internal("s", text_raw="retry")
    assert a.head_sequence("s") == 1
    b.append_internal("s", text_raw="second")
    b.advance_consumer_cursor("s", ConsumerKind.MEMORY, 2)
    b.save_rewritten_context("s", "scene", through_sequence=1)
    a.advance_consumer_cursor("s", ConsumerKind.MEMORY, 1)
    assert a.consumer_cursor("s", ConsumerKind.MEMORY) == 1
    assert b.consumer_cursor("s", ConsumerKind.MEMORY) == 2
    assert a.current_context_view("s").context_text == "scene"
    assert [r.text_raw for r in b.list_experiences("s")] == ["first", "second", "retry"]
    assert b.apply_context_assessment("s").context_text == "second\nretry"


@pytest.mark.parametrize("in_memory", [False, True])
def test_finish_ingest_rolls_back_both_changes_and_retries(tmp_path, monkeypatch, in_memory):
    path = tmp_path / "ledger.db"
    ledger = InProcessExperienceLedger() if in_memory else SqliteExperienceLedger(path)
    row = ledger.append_internal("s", text_raw="one")
    batch = InProcessMemoryControl(ledger, object()).build_batch("s")
    item = ledger.mark_ingesting(ledger.register_ingest(batch).ingest_id)
    marks = {row.segment_id: ["m1"]}
    with monkeypatch.context() as patch:
        if in_memory:
            def fail(*args):
                raise OSError("disk")
            patch.setattr(ledger, "_after_write", fail)
        else:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TRIGGER fail BEFORE UPDATE ON experience_ledger "
                           "BEGIN SELECT RAISE(ABORT, 'disk'); END")
        with pytest.raises((OSError, sqlite3.IntegrityError), match="disk"):
            ledger.finish_ingest("s", item.ingest_id, 1, stored_marks=marks)
        if not in_memory:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DROP TRIGGER fail")
    assert ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 0
    assert ledger.unfinished_ingests("s") == (item,)
    saved = ledger.finish_ingest("s", item.ingest_id, 1, stored_marks=marks)
    assert ledger.finish_ingest("s", item.ingest_id, 1, stored_marks=marks) == saved
    check = ledger if in_memory else SqliteExperienceLedger(path)
    assert check.consumer_cursor("s", ConsumerKind.MEMORY) == 1
    assert check.unfinished_ingests("s") == ()
    assert check.list_ingest_entries("s")[0].stored_marks == marks


def test_partial_receipt_reopen_and_recovery_are_generation_scoped(tmp_path):
    path = tmp_path / "ledger.db"
    a = SqliteExperienceLedger(path, memory_namespace="m:1")
    b = SqliteExperienceLedger(path, memory_namespace="m:2")
    rows = [a.append_internal("s", text_raw=str(i)) for i in range(4)]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE experience_segments SET payload=json_set(payload,'$.state_delta',"
                   "json('{\"withdrawn\":true}')) WHERE sequence=2")
    control = InProcessMemoryControl(a, object())
    batch = control.build_batch("s")
    assert batch.sequences == (1, 3, 4)
    first = a.register_ingest(batch)
    with pytest.raises(ValueError):
        b.finish_ingest("s", first.ingest_id, 4)
    with pytest.raises(ValueError):
        a.finish_ingest("other", first.ingest_id, 4)
    assert not b.unfinished_ingests("s")
    marks = {r.segment_id: ["m"] for r in (rows[0], rows[2])}
    partial = a.finish_ingest("s", first.ingest_id, 3, stored_marks=marks, failure_reason="partial")
    assert partial.status == "failed" and partial.reason == "partial" and partial.stored_marks == marks
    with closing(sqlite3.connect(path)) as db:
        assert unsettled_ingests(db) == 1
    tail = control.build_batch("s")
    assert tail.sequences == (4,)
    interrupted = a.mark_ingesting(a.register_ingest(tail).ingest_id)
    reopened = SqliteExperienceLedger(path, memory_namespace="m:1")
    assert reopened.unfinished_ingests("s") == (interrupted,)
    reopened.mark_failed(interrupted.ingest_id, reason="interrupted")
    assert not a.unfinished_ingests("s")
    a.finish_ingest("s", a.register_ingest(tail).ingest_id, 4)
    assert b.consumer_cursor("s", ConsumerKind.MEMORY) == 0
    with closing(sqlite3.connect(path)) as db:
        assert unsettled_ingests(db) == 0


def test_context_without_segment_refs_requires_no_history_reads(tmp_path, monkeypatch):
    from jshi.experienceledger import sqlite
    path = tmp_path / "ledger.db"
    ledger = SqliteExperienceLedger(path)
    ledger.append_internal("s", text_raw="one")
    view = ledger.save_rewritten_context("s", "current")
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected history read")
    monkeypatch.setattr(sqlite, "_segment_from_dict", unexpected)
    p = TurnPromptMixin()
    p.activity_ledger = SqliteExperienceLedger(path)
    assert p.activity_ledger.current_context_view("s") == view
    assert p.activity_ledger.head_sequence("s") == 1
    monkeypatch.setattr(p.activity_ledger, "source_segments", unexpected)
    output = p._model_context("s", (), (), view)
    assert output[0]["segments"][0]["text"] == "current"
