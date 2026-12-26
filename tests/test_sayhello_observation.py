"""Isolated samples from the real vision service and the field-watch ledger."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
import json
from time import monotonic, time
from types import SimpleNamespace

import pytest

from jshi.sayhello import (
    ConditionVerdict, DurationRule, ObservationRequest, ObservationSample,
    ObservationTier, OpportunityState, SayHelloCoordinator, SourceKind,
)
from jshi.situation.environment import EnvironmentField
from jshi.situation.store import SituationStore
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.evidence import confirmed_object_ids


@pytest.fixture
def coordinator(tmp_path):
    return SayHelloCoordinator(tmp_path / "sayhello.db")


def _request(coord, *, watch_id=17, version=1, kind="structured", rule=None):
    opp = coord.register_watch_opportunity(
        "stone", watch_id=watch_id, revision=version, goal="提醒", target_object_id="kid", ready=False
    )
    req = ObservationRequest(
        request_id=f"obs:{watch_id}", opportunity_id=opp.opportunity_id, subject_id="stone",
        source_ref=f"W{watch_id}", source_version=version, target_object_id="kid",
        tier=ObservationTier.LOCAL, evidence_kind=kind, duration_rule=rule,
    )
    coord.register_observation(req)
    return req


@pytest.mark.parametrize("mode", ["continuous", "cumulative"])
def test_unknown_time_is_not_credited_in_either_mode(coordinator, mode):
    req = _request(coordinator, rule=DurationRule(mode=mode, target_seconds=10, max_gap_seconds=12))

    def push(t, evidence, frame=None):
        return coordinator.record_observation_sample(
            req.request_id, ObservationSample(t, frame or f"f{t}", "kid", True, evidence)
        )

    push(100, True)
    _, state = push(104, True)
    assert push(107, None)[0] == ConditionVerdict.INSUFFICIENT_EVIDENCE
    assert push(111, True)[0] == ConditionVerdict.UNSATISFIED
    assert state.accumulated_seconds == 4
    push(115, True, "f111")
    push(106, True)
    assert coordinator.observations.get(req.request_id).last_checked_at == 111
    assert push(117, True)[0] == ConditionVerdict.SATISFIED
    assert state.accumulated_seconds == 10
    assert coordinator.observations.get(req.request_id) is None


def test_pause_grace_is_not_positive_evidence(coordinator):
    req = _request(coordinator, rule=DurationRule(target_seconds=10, allow_brief_pause_seconds=5))
    for t, positive in ((100, True), (105, True), (106, False), (109, True)):
        _, state = coordinator.record_observation_sample(
            req.request_id, ObservationSample(t, f"f{t}", "kid", True, positive)
        )
    assert state.accumulated_seconds == 5


def test_observation_cannot_promote_new_revision_or_be_replayed(coordinator):
    req = _request(coordinator)
    coordinator.register_watch_opportunity(
        "stone", watch_id=17, revision=2, goal="另一条件", target_object_id="kid", ready=False
    )
    sample = ObservationSample(110, "f110", "kid", True, True, source_version=1)
    assert coordinator.record_observation_sample(req.request_id, sample)[0] != ConditionVerdict.SATISFIED
    assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.WAITING_EVIDENCE

    coordinator.register_observation(replace(req, source_version=2))
    coordinator.register_observation(req)
    assert coordinator.record_observation_sample(req.request_id, sample)[0] != ConditionVerdict.SATISFIED
    assert coordinator.observations.get(req.request_id).source_version == 2

    def receive(index):
        return coordinator.record_vision_observation(
            "stone", frame_id=f"f{index}", captured_at=120 + index, description="观察",
            confirmed_object_ids=("kid",), structured_verdicts={req.request_id: (True, "verified")},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(len(result) for result in pool.map(receive, (1, 2))) == 1
    assert receive(3) == []
    assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.ELIGIBLE


def test_even_single_sample_needs_the_right_identity_and_boolean(coordinator):
    req = _request(coordinator)
    for i, (owner, confirmed, observed) in enumerate([
        ("kid", False, True), ("other", True, True), ("kid", True, "false"),
    ]):
        sample = ObservationSample(100 + i, f"f{i}", owner, confirmed, observed)
        assert coordinator.record_observation_sample(req.request_id, sample)[0] == ConditionVerdict.INSUFFICIENT_EVIDENCE
    assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.WAITING_EVIDENCE


@pytest.fixture
def vision(tmp_path, coordinator):
    store = VisionStore(tmp_path / "vision", VisionConfig(brief_enabled=False))
    service = VisionService(store, store.config, model=SimpleNamespace(describe=lambda image: "没有手机。"))
    service.sayhello = coordinator
    try:
        yield service
    finally:
        service.close()


def _frame(vision, captured, *, source="visual", analysis=()):
    image = pytest.importorskip("PIL.Image")
    data = BytesIO()
    image.new("RGB", (160, 120), "red").save(data, "PNG")
    frame = vision.store.add_frame("stone", data.getvalue(), captured, source)
    vision.store.add_evidence("stone", frame, [
        dict(module=module, frame=frame, status="completed", observed_at=captured, result=result)
        for module, result in analysis
    ])
    vision._run_observation("stone", frame, [], ("stone", source), "observation_demand")
    return frame


def test_live_watch_uses_real_field_evaluation_and_stops_sampling(vision, coordinator, tmp_path):
    def ask(prompt, *, material, response_schema):
        assert "W1" in material["当前留心事项"]
        return {"评估": [{"编号": "W1", "状态": "条件已成熟", "进展": "条件满足", "原因": ""}]}

    field = EnvironmentField(SituationStore(tmp_path / "field.db"), ask, None)
    field.close()  # Run the stages synchronously.
    field.sayhello = coordinator
    assert field.apply_watches("stone", "s", [
        {"操作": "新增", "触发条件": "手机收起来后", "关注信号": ["视觉"], "要做的事": "提醒出门"},
        {"操作": "新增", "触发条件": "听到下课", "关注信号": ["对话"], "要做的事": "问候"},
    ])
    req, = coordinator.observations.active_requests("stone")
    assert req.evidence_kind == "field_watch"
    assert coordinator.has_due_observation("stone")
    vision.on_field_material = lambda sub, frame, t, source, material, **kw: field.submit(
        sub, "s", source, frame, t, material
    )
    _frame(vision, time(), source="photo")
    assert coordinator.has_due_observation("stone")
    captured = time()
    frame = _frame(vision, captured)
    field._sync_watches_to_sayhello("stone", "s")
    assert not coordinator.has_due_observation("stone", now=captured + 1)
    assert coordinator.has_due_observation("stone", now=captured + req.interval_seconds)
    assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.WAITING_EVIDENCE

    with field.store._transaction() as db:
        row, = db.execute("select * from field_inputs where source='慢看'").fetchall()
    assert row["event"] == frame and row["captured"] == captured
    assert field._evaluate_watches(
        "stone", "s", {"E1": dict(row)}, {"E1": json.loads(row["meta"])}, captured,
    ) == (True, True)
    assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.ELIGIBLE
    assert coordinator.registry.get_by_source("stone", SourceKind.WATCH, "W2").state == OpportunityState.WAITING_EVIDENCE
    assert not coordinator.observations.active_requests("stone")


def test_observation_cancels_on_trigger_change_and_withdrawal(coordinator):
    row = dict(id=42, revision=1, status="留心中", condition="入镜", trigger_kinds='["视觉"]')
    coordinator.sync_watch_row("stone", "s", row)
    assert coordinator.has_due_observation("stone")
    coordinator.sync_watch_row("stone", "s", dict(row, revision=2, trigger_kinds=["时间"]))
    coordinator.sync_watch_row("stone", "s", row)
    assert not coordinator.has_due_observation("stone")
    coordinator.sync_watch_row("stone", "s", dict(row, revision=3))
    assert coordinator.has_due_observation("stone")
    coordinator.sync_watch_row("stone", "s", dict(row, revision=3, status="已取消"))
    assert not coordinator.has_due_observation("stone")


def test_vision_routes_real_frame_evidence_without_guessing_activity(vision, coordinator):
    phone = _request(coordinator, rule=DurationRule(target_seconds=5, max_gap_seconds=10))
    present = _request(coordinator, watch_id=18, kind="presence")
    face = ("face", {"faces": [{"identity_status": "confirmed", "object_id": "kid"}]})
    at = time() - 15
    _frame(vision, at, analysis=[face])
    assert coordinator.registry.get(present.opportunity_id).state == OpportunityState.ELIGIBLE
    assert coordinator.registry.get(phone.opportunity_id).state == OpportunityState.WAITING_EVIDENCE

    def analyzer(version):
        return ("activity", {"structured_verdicts": {
            phone.request_id: {"target_object_id": "kid", "source_version": version, "evidence": True}
        }})

    _frame(vision, at + 3, analysis=[face, analyzer(2)])
    _frame(vision, at + 5, analysis=[analyzer(1)])
    _frame(vision, at + 10, analysis=[face, analyzer(1)])
    assert coordinator.registry.get(phone.opportunity_id).state == OpportunityState.WAITING_EVIDENCE
    _frame(vision, at + 15, analysis=[face, analyzer(1)])
    assert coordinator.registry.get(phone.opportunity_id).state == OpportunityState.ELIGIBLE


def test_people_worker_can_confirm_presence_without_semantic_refresh(tmp_path, coordinator):
    image = pytest.importorskip("PIL.Image")
    data = BytesIO()
    image.new("RGB", (160, 120), "red").save(data, "PNG")
    store = VisionStore(tmp_path / "vision", VisionConfig(detector="yolo", brief_enabled=False))
    service = VisionService(store, store.config, model=SimpleNamespace())
    service.sayhello = coordinator
    try:
        req = _request(coordinator, kind="presence")
        captured = time()
        frame = store.add_frame("stone", data.getvalue(), captured)
        service.local_timing["stone", "visual"] = (monotonic() - 5, 0.5)
        assert service._local_reason(("stone", "visual"), False, "", has_person=True) is None
        store.add_evidence("stone", frame, [dict(
            module="face", frame=frame, observed_at=captured, status="completed",
            result={"faces": [{"object_id": "kid", "identity_status": "confirmed"}]},
        )])
        service.people.on_face_evidence("stone", frame)
        assert coordinator.registry.get(req.opportunity_id).state == OpportunityState.ELIGIBLE
    finally:
        service.close()


def test_confirmation_excludes_old_ambiguous_and_inherited_faces():
    row = dict(module="face", frame="f", observed_at=5, status="completed")
    face = dict(identity_status="confirmed", object_id="kid")
    for change in ({"identity_status": "candidate"}, {"ambiguous": True},
                   {"track_disagreement": True}, {"basis": "人体轨迹延续"}):
        assert confirmed_object_ids([dict(row, result={"faces": [dict(face, **change)]})], "f", 5) == ()
    measured = dict(row, result={"faces": [face]})
    assert confirmed_object_ids([measured], "f", 6) == ()
    assert confirmed_object_ids([measured], "g", 5) == ()
    assert confirmed_object_ids([measured], "f", 5) == ("kid",)
