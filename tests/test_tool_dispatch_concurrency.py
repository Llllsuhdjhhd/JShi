"""Interrupted tool dispatch must leave no runnable work or retained workers."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from jshi.tool import FeedbackKind, ToolModule, ToolRequest, ToolStatus
from jshi.tool import preflight
from jshi.tool.intake import IntakeStore
from jshi.tool.plan import ToolPlan, ToolStep
from test_tool_work_reuse import launch, runtime


def pause_before(monkeypatch, owner, name):
    original = getattr(owner, name)
    entered, resume = Event(), Event()

    def paused(*args, **kwargs):
        entered.set()
        assert resume.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, paused)
    return entered, resume


@pytest.mark.parametrize("confirm", [False, True])
def test_cancel_while_preflight_cannot_revive_intake(tmp_path, monkeypatch, confirm):
    service, engine = runtime(tmp_path)
    service.planner = SimpleNamespace(plan=lambda row: ToolRequest(
        command="weather", meta={"estimate": {"need_confirm": confirm}}))
    entered, resume = pause_before(monkeypatch, preflight, "preview")
    try:
        intake = service.intake(subject_id="s", object_id="o", need="weather")
        assert entered.wait(5)
        assert service.cancel(intake.intake_id)
    finally:
        resume.set()
        service.wait_until_idle()
    assert IntakeStore(service.intake_store.path).get(intake.intake_id).status == "cancelled"
    assert not service.hang_store.list_open("s", "o")
    assert not engine.calls and not service._proposed_requests


def test_cancel_parent_during_preflight_blocks_all_steps(tmp_path, monkeypatch):
    service, engine = runtime(tmp_path)
    service.planner = SimpleNamespace(plan=lambda row: ToolPlan("p", "a and b", "parallel", (
        ToolStep("a", ToolRequest(command="weather")), ToolStep("b", ToolRequest(command="train")))))
    entered, resume = pause_before(monkeypatch, preflight, "preview")
    try:
        intake = service.intake(subject_id="s", object_id="o", need="a and b")
        assert entered.wait(5)
        assert service.cancel(intake.intake_id)
    finally:
        resume.set()
        service.wait_until_idle()
    assert not engine.calls
    assert service.plan_summary("p")["status"] == "cancelled"
    assert not service.hang_store.list_open("s", "o")


@pytest.mark.parametrize("by_intake", [False, True])
def test_cancel_after_approval_before_registration(tmp_path, monkeypatch, by_intake):
    service, engine = runtime(tmp_path)
    task = launch(service, ToolRequest(command="weather", meta={"estimate": {"need_confirm": True}}))
    intake_id = service.intake_store.get_by_task_id(task).intake_id
    entered, resume = pause_before(monkeypatch, service.runner, "start")
    with ThreadPoolExecutor(max_workers=1) as pool:
        approved = pool.submit(service.approve, task)
        try:
            assert entered.wait(5)
            assert service.cancel(intake_id if by_intake else task)
        finally:
            resume.set()
        assert not approved.result(timeout=5)
    service.wait_until_idle()
    assert service.intake_store.get(intake_id).status == "cancelled"
    assert service.hang_store.get(task).status == "cancelled"
    assert not service.approve(task) and not engine.calls


def test_cancel_after_registration_before_engine_entry(tmp_path, monkeypatch):
    service, engine = runtime(tmp_path)
    service.planner = SimpleNamespace(plan=lambda row: ToolRequest(command="weather"))
    entered, resume = pause_before(monkeypatch, service.runner, "_run")
    try:
        intake = service.intake(subject_id="s", object_id="o", need="weather")
        assert entered.wait(5)
        assert service.cancel(intake.intake_id)
    finally:
        resume.set()
        service.wait_until_idle()
    assert not engine.calls and not service.runner._cancels


def test_engine_type_error_after_effect_is_reported_only_once(tmp_path):
    service, engine = runtime(tmp_path)
    calls = []

    def broken(request, cancel=None):
        calls.append(cancel)
        yield from ()
        raise TypeError("after effect")

    engine.iter_execute = broken
    task = launch(service, ToolRequest(command="weather"))
    assert len(calls) == 1 and calls[0] is not None
    results = [i.result for i in service.hang_store.get(task).feedback if i.kind is FeedbackKind.RESULT]
    assert len(results) == 1 and results[0].status == ToolStatus.FAILED
    assert results[0].error == "after effect"


def test_legacy_iterator_without_cancel_runs_once():
    calls = []

    def legacy(request):
        calls.append(request)
        return ()

    module = ToolModule(SimpleNamespace(iter_execute=legacy))
    request = ToolRequest(command="weather")
    assert list(module.iter_feedback(request, cancel=Event())) == []
    assert calls == [request]


def test_wait_sees_followups_after_early_poll(tmp_path, monkeypatch):
    service, engine = runtime(tmp_path)
    service.planner = SimpleNamespace(plan=lambda row: ToolRequest(command="weather"))
    service.wrap_skill = object()
    wrapped = Event()
    monkeypatch.setattr(service, "_run_wrap", lambda *args: wrapped.set())
    entered, resume = pause_before(monkeypatch, service.planner, "plan")
    try:
        service.intake(subject_id="s", object_id="o", need="weather")
        assert entered.wait(5)
        # A timed-out diagnostic join must not unregister a live planner.
        service.drain_planning_for_tests(timeout=0)
        assert len(service._planner_threads) == 1
    finally:
        resume.set()
    service.wait_until_idle()
    assert len(engine.calls) == 1 and wrapped.is_set()
    assert not service._planner_threads and not service.runner._threads
    assert not service._wrap_workers and not service._wrap_threads


def test_workers_unregister_even_without_poll_or_join_by_service(tmp_path, monkeypatch):
    service, engine = runtime(tmp_path)
    finished, threads = Event(), {}
    execute = engine.execute

    def plan(row):
        threads["planner"] = current_thread()
        return ToolRequest(command="weather")

    def run(request):
        threads["engine"] = current_thread()
        return execute(request)

    def wrap(*args):
        threads["wrap"] = current_thread()
        finished.set()

    service.planner = SimpleNamespace(plan=plan)
    service.wrap_skill = object()
    monkeypatch.setattr(engine, "execute", run)
    monkeypatch.setattr(service, "_run_wrap", wrap)
    try:
        service.intake(subject_id="s", object_id="o", need="weather")
        assert finished.wait(5)
        for thread in threads.values():
            thread.join(timeout=5)
            assert not thread.is_alive()
        assert not service._planner_threads and not service.runner._threads
        assert not service._wrap_workers and not service._wrap_threads
    finally:
        service.wait_until_idle()
