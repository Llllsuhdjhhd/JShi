import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest

from jshi.experienceledger import ConsumerKind, SqliteExperienceLedger
from jshi.memory import BackendIngestResult, InProcessMemoryBackend, MemoryShell
from jshi.memory.rems3 import Rems3MemoryBackend
from jshi.memorycontrol import InProcessMemoryControl
from jshi.subject.repository import SubjectRepository


def setup_control(tmp_path, *, backend=None, namespace=None):
    path = tmp_path / "subject.sqlite3"
    repo = SubjectRepository(path)
    ledger = SqliteExperienceLedger(path, memory_namespace=namespace)
    backend = backend or InProcessMemoryBackend(repo)
    control = InProcessMemoryControl(ledger, MemoryShell(backend), flush_max_segments=1)
    return repo, ledger, backend, control


def execute(path, statement):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement)


def cursor(repo):
    return SqliteExperienceLedger(repo.path).consumer_cursor("s", ConsumerKind.MEMORY)


@pytest.mark.parametrize("async_", [True, False])
def test_batch_insert_rollback_and_retry(tmp_path, async_):
    repo, ledger, backend, control = setup_control(tmp_path)
    for text in ("one", "two"):
        ledger.append_external("s", actor_object_id="p", text_raw=text)
    execute(repo.path, """CREATE TRIGGER fail BEFORE INSERT ON histories
        WHEN json_extract(NEW.content,'$.text')='two'
        BEGIN SELECT RAISE(ABORT,'second insert failed'); END""")
    if async_:
        control.run_async("s")
        control.close()
        result = control.drain("s")
    else:
        result = control.run_once("s")
    assert result.status == "failed" and "second insert failed" in result.error
    assert cursor(repo) == 0 and not repo.list_history("s")
    execute(repo.path, "DROP TRIGGER fail")
    control = InProcessMemoryControl(ledger, backend, flush_max_segments=1)
    assert control.run_once("s").status == "ingested"
    assert cursor(repo) == 2 and len(repo.list_history("s")) == 2


def test_replay_after_backend_commit_reuses_stable_receipts(tmp_path):
    repo, ledger, backend, control = setup_control(tmp_path, namespace="a:1")
    ledger.append_external("s", actor_object_id="p", text_raw="one")
    batch = control.build_batch("s")
    entry = ledger.register_ingest(batch)
    ledger.mark_ingesting(entry.ingest_id)
    receipt = backend.ingest_batch(batch)
    # Crash window. Only the fact reached the backend.
    _, other, _, second = setup_control(tmp_path, namespace="a:2")
    second.recover("s")
    assert other.list_ingest_entries("s")[0].status == "ingesting"
    repo, reopened, _, restarted = setup_control(tmp_path, namespace="a:1")
    restarted.recover("s")
    assert restarted.run_async("s").status == "ingesting"
    restarted.close()
    assert len(repo.list_history("s")) == 1
    assert reopened.consumer_cursor("s", ConsumerKind.MEMORY) == 1
    entries = reopened.list_ingest_entries("s")
    assert [e.status for e in entries] == ["failed", "ingested"]
    assert entries[-1].memory_event_ids == receipt.sealed_event_ids
    assert restarted.run_async("s").status == "skipped"


def test_cursor_failure_retries_only_local_commit(tmp_path, monkeypatch):
    repo, ledger, backend, control = setup_control(tmp_path)
    ledger.append_external("s", actor_object_id="p", text_raw="one")
    original = backend.ingest_batch
    calls = []

    def ingest(batch):
        calls.append(batch)
        result = original(batch)
        execute(repo.path, """CREATE TRIGGER fail BEFORE UPDATE ON experience_ledger
            BEGIN SELECT RAISE(ABORT, 'cursor blocked'); END""")
        return result

    monkeypatch.setattr(backend, "ingest_batch", ingest)
    assert control.run_once("s").status == "failed"
    assert cursor(repo) == ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 0
    assert ledger.list_ingest_entries("s")[0].status == "ingesting"
    execute(repo.path, "DROP TRIGGER fail")
    assert control.drain("s").status == "ingested"
    assert cursor(repo) == len(calls) == 1
    assert not control.drain("s")
    assert control.monitor("s").previous_status == "idle"


def test_async_completion_needs_no_next_turn_and_shutdown_waits(tmp_path):
    entered, release = Event(), Event()

    def ingest(batch):
        entered.set()
        assert release.wait(3)
        return BackendIngestResult("s", unclosed_count=1)

    repo, ledger, _, control = setup_control(tmp_path, backend=SimpleNamespace(ingest_batch=ingest))
    ledger.append_external("s", actor_object_id="p", text_raw="one")
    with ThreadPoolExecutor(1) as pool:
        try:
            control.run_async("s")
            assert entered.wait(3)
            assert control.run_once("s").status == "skipped"
            closing_control = pool.submit(control.close)
            assert cursor(repo) == 0 and not closing_control.done()
        finally:
            release.set()
        closing_control.result(timeout=5)
    assert cursor(repo) == 1
    assert ledger.list_ingest_entries("s")[0].status == "ingested"
    assert control.drain("s").status == "ingested"


@pytest.mark.parametrize("async_", [True, False])
def test_rems_batch_errors_are_not_receipts(tmp_path, async_):
    backend = Rems3MemoryBackend.__new__(Rems3MemoryBackend)
    backend._engine_types = None
    backend._pipeline = SimpleNamespace(ingest_batch=lambda batch: SimpleNamespace(
        subject_id="s", errors=["batch ingest: test"], stored_marks={}))
    repo, ledger, _, control = setup_control(tmp_path, backend=backend)
    ledger.append_external("s", actor_object_id="p", text_raw="one")
    if async_:
        control.run_async("s")
        control.close()
        outcome = control.drain("s")
    else:
        outcome = control.run_once("s")
    assert outcome.status == "failed" and cursor(repo) == 0
    assert ledger.list_ingest_entries("s")[0].status == "failed"


def test_index_and_marks_retry_do_not_repeat_ingestion(tmp_path):
    calls = []
    backend = Rems3MemoryBackend.__new__(Rems3MemoryBackend)
    backend._engine_types = None

    def ingest(batch):
        calls.append("send")
        segment = batch.experiences[0].segment_id
        return SimpleNamespace(subject_id="s", sealed_event_ids=["e"], stored_marks={segment: ["e"]},
                               errors=["index e: io", f"stored_marks {segment}: io"])

    backend._pipeline = SimpleNamespace(
        ingest_batch=ingest, event_repo=SimpleNamespace(get=lambda key: key),
        recall_pipeline=SimpleNamespace(index_event=calls.append),
        stored_marks_repo=SimpleNamespace(save=lambda *args: calls.append(args)),
    )
    repo, ledger, _, control = setup_control(tmp_path, backend=backend)
    row = ledger.append_external("s", actor_object_id="p", text_raw="one")
    assert control.run_once("s").status == "ingested"
    assert cursor(repo) == 1
    assert calls == ["send", "e", ("s", row.segment_id, ["e"])]


def test_partial_failure_only_acknowledges_contiguous_prefix(tmp_path):
    def ingest(batch):
        return BackendIngestResult("s", errors=("segment rejected",),
                                   stored_marks={item.segment_id: ["event"] for item in batch.experiences[::2]})
    repo, ledger, _, control = setup_control(tmp_path, backend=SimpleNamespace(ingest_batch=ingest))
    for text in ("one", "two", "three"):
        ledger.append_external("s", actor_object_id="p", text_raw=text)
    assert control.run_once("s").status == "failed"
    assert cursor(repo) == 1
    assert control.build_batch("s").sequences == (2,)
    repo, _, _, retry = setup_control(tmp_path)
    assert retry.build_batch("s").sequences == (2,)
    assert retry.run_once("s").status == "ingested"
    assert cursor(repo) == 3
    assert [r.content["text"] for r in repo.list_history("s")] == ["two"]


def test_unmanaged_history_writers_start_on_demand_and_retire(tmp_path):
    from jshi.subject.domain import HistoryKind, HistoryRecord

    repo = SubjectRepository(tmp_path / "history.sqlite3")
    assert repo._history.thread is None
    same = SubjectRepository(repo.path)
    assert same._history is repo._history
    for index in range(2):
        repo.add_history(HistoryRecord(subject_id="s", kind=HistoryKind.FACT,
                                       event_type="test", content={"n": index}))
        repo._history.thread.join(timeout=3)
        assert not repo._history.thread.is_alive()
    assert [row.content["n"] for row in same.list_history("s")] == [0, 1]


def test_synchronous_interruption_does_not_leave_unresolved_future(tmp_path):
    from jshi.subject.cancellation import TurnCancelled

    def cancel(batch):
        raise TurnCancelled()

    repo, ledger, _, control = setup_control(tmp_path, backend=SimpleNamespace(ingest_batch=cancel))
    ledger.append_external("s", actor_object_id="p", text_raw="one")
    with pytest.raises(TurnCancelled):
        control.run_once("s")
    assert control.monitor("s").previous_status == "failed"
    control.close()
    assert cursor(repo) == 0


@pytest.mark.parametrize("proof", [True, False])
def test_index_failure_requires_a_real_receipt_and_is_durable(tmp_path, proof):
    def ingest(batch):
        return BackendIngestResult("s", errors=("index e: timeout",), sealed_event_ids=("e",) if proof else ())

    repo, _, _, control = setup_control(tmp_path, backend=SimpleNamespace(ingest_batch=ingest))
    control._ledger.append_external("s", actor_object_id="p", text_raw="one")
    outcome = control.run_once("s")
    assert outcome.status == ("ingested" if proof else "failed")
    assert cursor(repo) == int(proof)
    assert "index e" in SqliteExperienceLedger(repo.path).list_ingest_entries("s")[0].reason


def test_sparse_confirmations_do_not_cross_memory_generations(tmp_path):
    def ingest(batch):
        return BackendIngestResult("s", errors=("first segment rejected",),
                                   stored_marks={batch.experiences[-1].segment_id: ["ok"]})

    repo, ledger, _, first = setup_control(tmp_path, backend=SimpleNamespace(ingest_batch=ingest), namespace="a:1")
    for text in ("one", "two"):
        ledger.append_external("s", actor_object_id="p", text_raw=text)
    assert first.run_once("s").status == "failed"
    assert ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 0
    assert first.build_batch("s").sequences == (1,)
    _, _, _, other = setup_control(tmp_path, namespace="a:2")
    assert other.build_batch("s").sequences == (1, 2)
    _, reopened, _, retry = setup_control(tmp_path, namespace="a:1")
    assert retry.run_once("s").status == "ingested"
    assert reopened.consumer_cursor("s", ConsumerKind.MEMORY) == 2
    from jshi.experienceledger.sqlite import unsettled_ingests
    with closing(sqlite3.connect(repo.path)) as db:
        assert unsettled_ingests(db) == 0


def test_rems_sealed_prefix_and_buffered_tail_are_accepted_once(tmp_path):
    def ingest(batch):
        return SimpleNamespace(subject_id="s", unclosed_count=1, sealed_event_ids=["event"],
                               stored_marks={batch.experiences[0].segment_id: ["event"]})

    backend = Rems3MemoryBackend(SimpleNamespace(ingest_batch=ingest), data_dir=tmp_path / "isolated")
    try:
        repo, ledger, _, control = setup_control(tmp_path, backend=backend)
        for text in ("sealed", "buffered"):
            ledger.append_external("s", actor_object_id="p", text_raw=text)
        assert control.run_once("s").status == "ingested"
        assert cursor(repo) == 2
        assert control.build_batch("s") is None
    finally:
        backend.close()


def test_close_keeps_store_open_until_last_refresh_exits(tmp_path):
    order = []

    class Worker:
        active = True

        def is_alive(self):
            return self.active

        def join(self, timeout=None):
            order.append("warn" if timeout is not None else "exit")
            if timeout is None:
                self.active = False

    backend = Rems3MemoryBackend(SimpleNamespace(close=lambda: order.append("close")), data_dir=tmp_path)
    backend._experience_refresh_worker = Worker()
    backend.close()
    backend.close()
    assert order == ["warn", "exit", "close"]
