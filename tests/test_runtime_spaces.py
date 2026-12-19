"""Synthetic profiles only. No network, Qdrant, user settings or background services."""
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from jshi.app import cli
from jshi.core.data_space import (
    DataSpaceError, MANIFEST, STORE_MARKER, context_for, offline_lock,
    prepare_space, relocate_space,
)
from jshi.experienceledger import ConsumerKind, SqliteExperienceLedger
from jshi.memory.modules import open_runtime_space, _legacy_key
from jshi.tool.recording import DialogueRecorder


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_context_lease_status_and_late_callback(tmp_path, monkeypatch):
    root = tmp_path / "profile"
    monkeypatch.setenv("JSHI_MODEL_API_KEY", "never-save-this")
    with prepare_space(root, entrypoint="first", subject_id="a") as first:
        assert context_for(root / "subdir" / "events.jsonl") is first
        assert "never-save-this" not in first.run_path.read_text()
        assert read(first.run_path)["status"] == "running"
        with pytest.raises(DataSpaceError), offline_lock(root):
            pytest.fail("offline lease must not overlap a runtime")
        with pytest.raises(DataSpaceError):
            first.assert_writable(root / "../peer")
    assert context_for(root) is None
    assert read(first.run_path)["status"] == "completed"
    with offline_lock(root):
        with pytest.raises(DataSpaceError, match="正在使用"):
            prepare_space(root)
    with pytest.raises(RuntimeError), prepare_space(root, entrypoint="second") as second:
        assert first.run_id != second.run_id
        assert first.space_id == second.space_id
        with pytest.raises(DataSpaceError, match="迟到"):
            first.assert_writable(root / "test")
        raise RuntimeError("aborted")
    assert read(second.run_path)["status"] == "failed"
    with pytest.raises(DataSpaceError, match="主体"):
        prepare_space(root, subject_id="b")


@pytest.mark.parametrize("purpose", ["test", "benchmark", "trial", "replay"])
def test_nonlive_cannot_take_over_or_nest_in_profile(tmp_path, purpose):
    root = tmp_path / "profile"
    with prepare_space(root):
        pass
    before = (root / MANIFEST).read_bytes()
    for location in (root, root / "test", tmp_path, tmp_path / ".jshi" / "sub"):
        with pytest.raises(DataSpaceError):
            prepare_space(location, run_purpose=purpose)
    assert before == (root / MANIFEST).read_bytes()
    assert not (tmp_path / ".jshi").exists()


@pytest.mark.parametrize("variable", [
    "JSHI_REMS_DATA_DIR", "JSHI_INPROCESS_MEMORY_DATA_DIR", "REMS_RECENT_MEMORY__PATH",
    "REMS_LOG_DIR", "JSHI_VOICE_LOCAL_DIR", "JSHI_PI_HOME",
])
def test_inherited_storage_blocked_before_open(tmp_path, monkeypatch, variable):
    base = tmp_path / "bench"
    monkeypatch.setenv(variable, str(tmp_path / "profile"))
    with pytest.raises(DataSpaceError, match=variable):
        open_runtime_space(base, purpose="benchmark", entrypoint="test")
    assert not base.exists()


def test_registry_cannot_escape_space_with_alias(tmp_path):
    base = tmp_path / "bench"
    registry = {"modules": {"local": {"backend": "inprocess", "data_dir": "outside", "aliases": ["alias"]}}}
    source = tmp_path / "module.json"
    source.write_text(json.dumps(registry))
    with pytest.raises(DataSpaceError, match="模块"):
        open_runtime_space(base, purpose="benchmark", entrypoint="test",
                           registry_path=source, module="ALIAS")
    assert not base.exists() and not (tmp_path / "outside").exists()


def test_legacy_unknown_cannot_be_an_experiment(tmp_path):
    root = tmp_path / "old"
    root.mkdir()
    (root / "subject.sqlite3").write_bytes(b"sentinel")
    with pytest.raises(DataSpaceError):
        open_runtime_space(root, purpose="benchmark", entrypoint="resume", allow_legacy=True)
    assert sorted(root.iterdir()) == [root / "subject.sqlite3"]


def test_link_and_late_link_cannot_redirect_to_formal_storage(tmp_path):
    trial = tmp_path / "trial"
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "subject.sqlite3").write_bytes(b"sentinel")
    with prepare_space(trial, run_purpose="trial"):
        try:
            (trial / "redirect").symlink_to(formal, target_is_directory=True)
        except OSError:
            pytest.skip("cannot create a symlink on this platform")
        with pytest.raises(DataSpaceError):
            context_for(trial / "redirect" / "events.jsonl")
    with pytest.raises(DataSpaceError):
        prepare_space(trial, run_purpose="trial")
    assert (formal / "subject.sqlite3").read_bytes() == b"sentinel"


def test_trial_copy_and_memory_generation(tmp_path):
    profile = tmp_path / "old"
    with open_runtime_space(profile, purpose="live", entrypoint="create") as original:
        SqliteExperienceLedger(profile / "subject.sqlite3")
        old_key = os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"]
    snapshot = tmp_path / "snapshot"
    trial = tmp_path / "trial"
    shutil.copytree(profile, snapshot)
    moved = relocate_space(snapshot, trial=True, destination=trial)
    snapshot.rename(trial)
    assert moved["space_id"] != original.space_id
    assert moved["source_space_id"] == original.space_id
    assert read(profile / STORE_MARKER)["space_id"] == original.space_id
    with open_runtime_space(trial, purpose="trial", entrypoint="run"):
        assert os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"] == old_key
    marker = read(trial / STORE_MARKER)
    marker["generation"] += 1
    (trial / STORE_MARKER).write_text(json.dumps(marker))
    with pytest.raises(DataSpaceError, match="代际"):
        open_runtime_space(trial, purpose="trial", entrypoint="run")
    assert context_for(trial) is None


def test_legacy_exact_cursor_migrates_then_relocates_without_reseeding(tmp_path):
    root = tmp_path / "old"
    root.mkdir()
    entry = {"backend": "inprocess", "data_dir": "mem", "bootstrap_cursor": 0}
    (root / "memory-modules.json").write_text(json.dumps({"default": "one", "modules": {"one": entry}}))
    key = _legacy_key("one", entry, root)
    ledger = SqliteExperienceLedger(root / "subject.sqlite3", memory_namespace=key)
    for number in range(3):
        ledger.append_external("s", actor_object_id="who", text_raw=str(number))
    ledger.advance_consumer_cursor("s", ConsumerKind.MEMORY, 2)
    (root / "mem").mkdir()
    (root / "mem" / "memory.sqlite3").touch()
    with open_runtime_space(root, purpose="live", entrypoint="test", allow_legacy=True):
        stable = os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"]
        assert stable != key
        ledger = SqliteExperienceLedger(root / "subject.sqlite3", memory_namespace=stable)
        assert ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 2
    moved = tmp_path / "moved"
    shutil.copytree(root, moved)
    relocate_space(moved)
    with open_runtime_space(moved, purpose="live", entrypoint="test"):
        assert os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"] == stable
        ledger = SqliteExperienceLedger(moved / "subject.sqlite3", memory_namespace=stable)
        assert ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 2
        assert list(ledger._state("s").memory_cursors) == [stable]


def test_external_store_is_exclusive_and_must_be_present(tmp_path, monkeypatch):
    root = tmp_path / "live"
    store = tmp_path / "owned"
    monkeypatch.setenv("JSHI_INPROCESS_MEMORY_DATA_DIR", str(store))
    kwargs = dict(purpose="live", entrypoint="test", allow_external=True)
    with open_runtime_space(root, **kwargs):
        (store / "memory.sqlite3").touch()
    with pytest.raises(DataSpaceError):
        open_runtime_space(tmp_path / "other", **kwargs)
    (store / "memory.sqlite3").unlink()
    with pytest.raises(DataSpaceError, match="缺失"):
        open_runtime_space(root, **kwargs)
    assert not (store / "memory.sqlite3").exists()


def test_trial_recorder_blocks_external_output_even_for_an_inherited_job(tmp_path):
    profile = tmp_path / "live"
    target = tmp_path / "outside.txt"
    recorder = DialogueRecorder(profile / "jobs.sqlite3")
    recorder.command("s", "who", "w", {"action": "start", "path": str(target)})
    prior = target.read_bytes()
    with prepare_space(tmp_path / "trial", run_purpose="trial") as trial:
        shutil.copyfile(profile / "jobs.sqlite3", trial.root / "jobs.sqlite3")
        duplicate = DialogueRecorder(trial.root / "jobs.sqlite3")
        duplicate.observe("s", "who", "evt", "sentinel")
        with pytest.raises(DataSpaceError):
            duplicate.command("s", "other", "work", {"action": "start", "path": str(tmp_path / "new.txt")})
    assert target.read_bytes() == prior and not (tmp_path / "new.txt").exists()


def test_real_tools_are_not_selected_for_test_or_trial(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_tool_engine", lambda: pytest.fail("real tool selected"))
    monkeypatch.setattr(sys, "argv", ["jshi", "--data-dir", str(tmp_path / "new"),
                                     "--run-purpose", "trial", "create", "stone"])
    cli.main()
    assert read(tmp_path / "new" / MANIFEST)["run_purpose"] == "trial"


def test_rebuild_requires_offline_verified_seed_and_keeps_prior_db(tmp_path, monkeypatch):
    from jshi.memory.modules import register_rebuilt_store
    from jshi.subject import SubjectRepository
    root = tmp_path / "profile"
    first, second = root / "original", root / "rebuilt"
    monkeypatch.setenv("JSHI_INPROCESS_MEMORY_DATA_DIR", str(first))
    opts = dict(purpose="live", entrypoint="synthetic", subject_id="s")
    with open_runtime_space(root, **opts):
        original = os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"]
        ledger = SqliteExperienceLedger(root / "subject.sqlite3", memory_namespace=original)
        for idx in range(4):
            ledger.append_external("s", actor_object_id="person", text_raw=str(idx))
        ledger.advance_consumer_cursor("s", ConsumerKind.MEMORY, 3)
        SubjectRepository(first / "memory.sqlite3")
        with pytest.raises(DataSpaceError, match="正在使用"):
            register_rebuilt_store(root, "@default", data_dir=second, seed=1)
    SubjectRepository(second / "memory.sqlite3")
    original_db = (first / "memory.sqlite3").read_bytes()
    target_db = (second / "memory.sqlite3").read_bytes()
    def register(seed, apply=False):
        return register_rebuilt_store(root, "@default", data_dir="rebuilt", seed=seed, apply=apply)
    with pytest.raises(DataSpaceError, match="超过"):
        register(4, True)
    assert register(1)["preview"]
    assert not (second / STORE_MARKER).exists()
    assert register(1, True)["generation"] == 2
    assert original_db == (first / "memory.sqlite3").read_bytes()
    assert target_db == (second / "memory.sqlite3").read_bytes()
    with pytest.raises(DataSpaceError, match="路径"):
        open_runtime_space(root, **opts)
    monkeypatch.setenv("JSHI_INPROCESS_MEMORY_DATA_DIR", str(second))
    with open_runtime_space(root, **opts):
        stable = os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"]
        seeds = json.loads(os.environ["JSHI_MEMORY_CURSOR_SEEDS"])
        assert stable == original.removesuffix(":1") + ":2"
        ledger = SqliteExperienceLedger(root / "subject.sqlite3", memory_namespace=stable, memory_initial_cursors=seeds)
        assert ledger.consumer_cursor("s", ConsumerKind.MEMORY) == 1
        assert ledger._state("s").memory_cursors[original] == 3


def test_portable_config_keeps_only_policy_and_verifies_recent_storage(tmp_path):
    from jshi.memory.modules import portable_config
    root, stage = tmp_path / "source", tmp_path / "copy"
    base = root / "backend"
    recent = base / "recent"
    recent.mkdir(parents=True)
    (recent / "data").write_text("synthetic")
    (base / "rems.db").write_bytes(b"synthetic")
    code = tmp_path / "module" / "src" / "rems"
    code.mkdir(parents=True)
    (code / "port.py").touch()
    settings = {
        "REMS_LLM__API_KEY": "super-secret",
        "REMS_RECENT_MEMORY__ENABLED": True,
        "REMS_RECENT_MEMORY__PATH": str(recent),
        "REMS_RECALL_EVENT_INDEX_LEVEL": "L1",
    }
    config = {"default": "dual", "modules": {"dual": {
        "backend": "rems3", "source_root": str(tmp_path / "module"), "data_dir": str(base),
        "description": "not for export", "settings": settings,
    }}}
    (root / "memory-modules.json").write_text(json.dumps(config))
    with open_runtime_space(root, purpose="live", entrypoint="test", allow_legacy=True):
        pass
    shutil.copytree(root, stage)
    manifest = read(root / MANIFEST)
    removed = portable_config(root, stage, manifest)
    assert "dual.source_root" in removed and "dual.local_settings" in removed
    assert read(root / "memory-modules.json") == config
    copied = (stage / "memory-modules.json").read_text()
    assert "super-secret" not in copied and str(tmp_path) not in copied
    assert "not for export" not in copied
    entry = json.loads(copied)["modules"]["dual"]
    assert entry["data_dir"] == "backend"
    assert entry["settings"]["REMS_RECENT_MEMORY__PATH"] == "backend/recent"
    assert entry["settings"]["REMS_RECALL_EVENT_INDEX_LEVEL"] == "L1"
    relocate_space(stage, trial=True)
    with pytest.raises(ValueError, match="source_root"):
        open_runtime_space(stage, purpose="trial", entrypoint="test")
    (stage / "backend" / "recent" / "data").unlink()
    with pytest.raises(DataSpaceError, match="近期记忆"):
        portable_config(root, stage, manifest)


def test_nonselected_module_cursor_stays_stable_on_relocation(tmp_path):
    from jshi.core.archive import trial
    from jshi.subject import SubjectRepository
    root, dest = tmp_path / "old", tmp_path / "moved"
    root.mkdir()
    config = {"default": "a", "modules": {
        key: {"backend": "inprocess", "data_dir": str(root / key), "bootstrap_cursor": 0}
        for key in ("a", "b")
    }}
    (root / "memory-modules.json").write_text(json.dumps(config))
    with open_runtime_space(root, purpose="live", entrypoint="test", subject_id="s") as space:
        SubjectRepository(root / "a" / "memory.sqlite3")
        expected = space.manifest["stores"]["b"]["cursor_namespace"]
        assert expected in json.loads(os.environ["JSHI_MEMORY_CURSOR_SEEDS"])
    trial(root, dest)
    with open_runtime_space(dest, purpose="trial", entrypoint="test", module="b") as copy:
        assert copy.space_id != space.space_id
        assert os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"] == expected
        assert os.environ["JSHI_INPROCESS_MEMORY_DATA_DIR"] == str(dest / "b")


