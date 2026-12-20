"""Capability history is bound to the original activity, source, run and session."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
from shutil import copytree
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.capabilities import bind_gate, confirm, historical, scene_refs
from jshi.core import SubjectState
from jshi.core.data_space import prepare_space, relocate_space
from jshi.core.evidence import origin
from jshi.core.withdrawal import apply_withdrawal
from jshi.effectiveness.step_inputs import StepInputStore
from jshi.models import ModelRequest
from jshi.models.prompt import build_system, build_user
from jshi.subject import HistoryKind, HistoryRecord, SubjectRepository


def record(store, fact, *, session="", activity="jev-1", ref="1", purpose="voice_jev_entry",
           visibility=None, subject="stone"):
    capability = {"载体": fact}
    store.append_call(subject_id=subject, activity_id=activity, purpose=purpose,
                      model="test", system_text="sys", user_text="text", capability=capability,
                      source_refs=[ref], session_id=session, visibility=visibility)
    store.confirm_capabilities(subject, activity, purpose, capability, [ref], session_id=session)


def segment_source(ref, provenance):
    request = SimpleNamespace(entry_ref="segment:original", subject_id="stone", evidence={})
    segment = SimpleNamespace(segment_id="original", subject_id="stone", provenance=provenance,
                              source_ids=(ref,))
    return scene_refs(request, [segment], ["original"], scoped=True)


@pytest.mark.parametrize("mode", ["full", "off"])
def test_later_runs_do_not_replace_original_or_starve_the_lookup(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("JSHI_DIAGNOSTICS", mode)
    root = tmp_path / "isolated"
    with prepare_space(root, run_purpose="test", subject_id="stone") as first:
        store = StepInputStore(root / "step_inputs.jsonl")
        record(store, "旧终端", session="same")
        source = segment_source("1", origin(root))
    with prepare_space(root, run_purpose="test", subject_id="stone") as second:
        store = StepInputStore(root / "step_inputs.jsonl")
        for n in range(19):
            record(store, "新终端", session=f"new-{n}")
        record(store, "新屏幕", session="same")
        # Even an input and session pair is not unique across runs.
        assert not store.capabilities_for("stone", ["1"])
        assert not store.capabilities_for("stone", ["1"], session_id="same")
        assert not store.capabilities_for("stone", ["1"], run_id=second.run_id)
        assert "新屏幕" in store.capabilities_for("stone", ["1"], run_id=second.run_id, session_id="same")
        old = store.capabilities_for("stone", source)
        assert "旧终端" in old and "模型已返回" in old and "新终端" not in old
        assert store.capabilities_for("stone", ["1"], run_id=first.run_id) == old
        assert not store.capabilities_for("other", source)
        assert not store.capabilities_for("stone", segment_source("1", {}))
        assert not store.capabilities_for("stone", segment_source("1", {**origin(root), "space_id": "foreign"}))


def test_original_history_binds_session_and_rejects_wrong_run(tmp_path):
    root = tmp_path / "profile"
    with prepare_space(root, run_purpose="test", subject_id="stone"):
        repository = SubjectRepository(root / "subject.sqlite3")
        history = HistoryRecord(subject_id="stone", kind=HistoryKind.FACT, event_type="response_input",
                                content={"session_id": "one", "input_id": "1", "channel": "voice"})
        repository.add_history(history)
        repository.flush_history()
        store = StepInputStore(root / "step_inputs.jsonl")
        record(store, "房间甲", session="one")
        record(store, "房间乙", session="two")
        record(store, "早期主认知", activity="stable-activity", ref=history.id, purpose="subject_activity")
        record(store, "无会话的同号入口", activity="other", ref="1")
        refs = segment_source(history.id, origin(root))
        result = store.capabilities_for("stone", refs)
        assert "房间甲" in result and "房间乙" not in result
        assert "早期主认知" in result and "无会话的同号入口" not in result
        assert not store.capabilities_for("stone", ["1"])
    with prepare_space(root, run_purpose="test", subject_id="stone"):
        store = StepInputStore(root / "step_inputs.jsonl")
        record(store, "另一次", session="one")
        assert store.capabilities_for("stone", refs) == result
        assert not store.capabilities_for("stone", segment_source(history.id, origin(root)))


def test_scoped_lookup_does_not_guess_a_legacy_session_or_use_an_input_as_activity(tmp_path):
    store = StepInputStore(tmp_path / "step_inputs.jsonl")
    record(store, "旧入口")
    record(store, "新入口")
    assert not store.capabilities_for("stone", ["1"])
    assert not store.capabilities_for("stone", ["jev-1"])
    record(store, "只有同名输入", session="a", activity="another", ref="target")
    assert "只有同名输入" in store.capabilities_for("stone", ["target"])
    assert not historical(SimpleNamespace(step_inputs=store), "stone", ["target"], activity_only=True)


def test_ambiguous_and_missing_are_distinct_and_an_unconfirmed_retry_cannot_mask_a_return(tmp_path):
    store = StepInputStore(tmp_path / "step_inputs.jsonl")
    summary = {}
    assert not store.capabilities_for("stone", ["1"], summary=summary)
    assert summary == {"status": "missing", "confirmed": 0, "unconfirmed": 0}
    record(store, "确认的设备", session="one")
    for session in ("one", "two"):
        store.append_call(subject_id="stone", activity_id="jev-1", purpose="voice_jev_entry",
                          session_id=session, model="test", system_text="sys", user_text="text",
                          capability={"载体": "其他设备"}, source_refs=["1"])
    assert not store.capabilities_for("stone", ["1"], summary=summary)
    assert summary == {"status": "ambiguous", "confirmed": 0, "unconfirmed": 0}
    first = store.capabilities_for("stone", ["1"], session_id="one", summary=summary)
    assert "确认的设备" in first and "其他设备" not in first and "未确认" not in first
    assert summary == {"status": "matched", "confirmed": 1, "unconfirmed": 0}
    second = store.capabilities_for("stone", ["1"], session_id="two", summary=summary)
    assert "其他设备" in second and "确认的设备" not in second and "返回未确认" in second
    assert summary == {"status": "matched", "confirmed": 0, "unconfirmed": 1}
    record(store, "独立来源", session="two", activity="jev-2", ref="2")
    partial = store.capabilities_for("stone", ["1", "2"], summary=summary)
    assert "独立来源" in partial and "设备" not in partial
    assert summary == {"status": "partial", "confirmed": 1, "unconfirmed": 0}


def test_trial_rejects_copied_receipts_and_never_rebinds_the_original_to_new_input(tmp_path):
    root, trial = tmp_path / "original", tmp_path / "trial"
    with prepare_space(root, run_purpose="test", subject_id="stone"):
        record(StepInputStore(root / "step_inputs.jsonl"), "原设备", session="s")
        source = segment_source("1", origin(root))
    copytree(root, trial)
    relocate_space(trial, trial=True)
    with prepare_space(trial, run_purpose="trial", subject_id="stone"):
        store = StepInputStore(trial / "step_inputs.jsonl")
        assert not store.capabilities_for("stone", ["1"])
        record(store, "试用设备", session="s")
        assert not store.capabilities_for("stone", source)
        current = store.capabilities_for("stone", segment_source("1", origin(trial)))
        assert "试用设备" in current and "原设备" not in current


def test_stable_main_activity_keeps_the_return_after_an_unconfirmed_follow_up(tmp_path):
    store = StepInputStore(tmp_path / "step_inputs.jsonl")
    record(store, "初次主认知", activity="stable", purpose="subject_activity")
    store.append_call(subject_id="stone", activity_id="stable", purpose="subject_activity",
                      model="test", system_text="sys", user_text="text", capability={"载体": "后续组装"})
    text = store.capabilities_for("stone", ["stable"])
    assert "初次主认知" in text and "模型已返回" in text and "后续组装" not in text


def test_unverified_or_inherited_receipts_never_fall_back_to_detail(tmp_path):
    root = tmp_path / "trial"
    with prepare_space(root, run_purpose="test", subject_id="stone"):
        store = StepInputStore(root / "step_inputs.jsonl")
        record(store, "不可核实", session="a")
        with closing(sqlite3.connect(root / "evidence.sqlite3")) as db, db:
            db.execute("UPDATE capability_receipts SET payload=json_set(payload,'$.run_id',?)", ("a" * 32,))
        assert not store.capabilities_for("stone", ["1"])
        with closing(sqlite3.connect(root / "evidence.sqlite3")) as db, db:
            db.execute("DELETE FROM capability_refs")
        assert not store.capabilities_for("stone", ["1"])


def test_withdrawn_original_or_visible_material_blocks_confirmation(tmp_path):
    store = StepInputStore(tmp_path / "step_inputs.jsonl")
    record(store, "旧设备", session="a", visibility={"recall_ids": ["private"]})
    record(store, "其他", ref="2", session="a", activity="jev-2")
    assert "旧设备" in store.capabilities_for("stone", ["1"])
    apply_withdrawal(tmp_path, "stone", "memory", "private", "derived")
    assert not store.capabilities_for("stone", ["1"])
    assert not store.capabilities_for("stone", ["jev-1"])
    assert "其他" in store.capabilities_for("stone", ["2"])
    apply_withdrawal(tmp_path, "stone", "memory", "2", "derived")
    assert not store.capabilities_for("stone", ["jev-2"])


def test_session_scope_stays_out_of_prompts_and_capability_text(tmp_path):
    session = "host-session-not-for-model"
    store = StepInputStore(tmp_path / "step_inputs.jsonl")
    gate = SimpleNamespace(capability_process=None, capability_session_id=session, capability_refs=("input-7",))
    request = bind_gate(ModelRequest("voice_jev_entry", "文字", SubjectState("stone", "匠石", "对话")), gate)
    assert request.capability_session_id == session
    unscoped = replace(request, capability_session_id="")
    assert build_system(request) == build_system(unscoped)
    assert build_user(request) == build_user(unscoped)
    confirm(SimpleNamespace(step_inputs=store), request, "gate")
    with closing(sqlite3.connect(tmp_path / "evidence.sqlite3")) as db:
        receipt = json.loads(db.execute("SELECT payload FROM capability_receipts").fetchone()[0])
    assert receipt["session_id"] == session
    text = store.capabilities_for("stone", ["input-7"], session_id=session)
    assert "模型已返回" in text and session not in text and "input-7" not in text


def test_text_segment_replays_only_the_original_capabilities_in_the_final_request(tmp_path):
    from jshi.reflection.port import IntrospectionScene
    from tests.test_write_zone_split import ReplyModel, runtime

    process, repository = runtime(tmp_path, ReplyModel(), None)
    config = tmp_path / "deployment.toml"
    try:
        config.write_text('carrier="旧终端"\n')
        process.experience("stone", "开灯", object_ref="user")
        repository.flush_history()
        segment = next(s for s in process.activity_ledger.list_experiences("stone") if s.text_raw == "开灯")
        inquiry = SimpleNamespace(subject_id="stone", entry_ref="segment:" + segment.segment_id, evidence={})
        moment = datetime.now(timezone.utc)
        scene = IntrospectionScene(inquiry, (moment, moment), segments=(segment,))
        config.write_text('carrier="新终端"\n')
        request = process.reflection._model_request(inquiry, scene)
        prompt = build_system(request) + build_user(request)
        assert "旧终端" in request.historical_capabilities and "新终端" not in request.historical_capabilities
        assert "旧终端" in prompt and "新终端" in prompt
        assert all(ref not in prompt for ref in (segment.segment_id, *segment.source_ids))
    finally:
        process.reflection_executor.close()
        repository.flush_history()
