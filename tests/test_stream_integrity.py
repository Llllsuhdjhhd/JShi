import errno
import io
import json
from types import SimpleNamespace
from urllib.request import Request

import pytest

from jshi.models import call_log
from jshi.models.base import complete_stream_object, finish_stream, iter_top_level_json_values
from jshi.models.cancellable_http import CancellableResponse
from jshi.models.routing import ProviderModel, ProviderTimeout, RoutedModel
from jshi.subject.cognition_runtime import CognitionRuntime
from tests.test_model_call_log import FakeConnection, pool
from tests.test_model_timeouts import service
from tests.test_voice import process


@pytest.mark.parametrize("stage", ["think", "deliver", "close"])
def test_failed_turn_settles_open_activity_and_next_turn_completes(process, monkeypatch, stage):
    def fail(*args, **kwargs):
        raise TimeoutError("simulated")

    try:
        with monkeypatch.context() as patch:
            if stage == "think":
                patch.setattr(process.cognition, "generate", fail)
            if stage == "close":
                patch.setattr(process.activity_close, "close", fail)
            with pytest.raises(TimeoutError, match="simulated"):
                process.experience("stone", "第一轮", object_ref="lux",
                                   on_reply=fail if stage == "deliver" else None)
        process.experience("stone", "下一轮", object_ref="lux")
        assert [row.status.value for row in process.repository.list_activities("stone")] == [
            "abandoned", "completed",
        ]
        failures = [row for row in process.repository.list_history("stone")
                    if row.event_type == "activity_interrupted"]
        assert len(failures) == 1
        assert failures[0].content["stage"] == stage
        assert failures[0].content["error_type"] == "TimeoutError"
    finally:
        process.tool_service.drain_for_tests()
        process.repository.flush_history()


@pytest.mark.parametrize("unlock", [True, False])
def test_lock_io_error_releases_resources(tmp_path, monkeypatch, unlock):
    fcntl = pytest.importorskip("fcntl")
    real = fcntl.flock
    runtime = CognitionRuntime(tmp_path / "runtime.lock")

    def fail(fd, op):
        if (op == fcntl.LOCK_UN) == unlock:
            raise OSError(errno.EIO, "simulated")
        return real(fd, op)

    with monkeypatch.context() as scoped:
        scoped.setattr(fcntl, "flock", fail)
        with pytest.raises(OSError, match="simulated"):
            with runtime.occupy():
                assert unlock
    assert not runtime.lock.locked() and runtime.state == "idle"
    with runtime.occupy():
        assert runtime.state == "running"


def test_uncontended_lock_does_not_sleep(tmp_path, monkeypatch):
    runtime = CognitionRuntime(tmp_path / "runtime.lock")
    monkeypatch.setattr("jshi.subject.cognition_runtime.Event",
                        lambda: SimpleNamespace(is_set=lambda: False,
                                                wait=lambda delay: pytest.fail("unexpected wait")))
    with runtime.occupy():
        assert runtime.state == "running"


@pytest.mark.parametrize("number", ["12", "-802", "0.047", "0.003e-8", "-1.02E+18"])
def test_json_is_independent_of_split(number):
    raw = '{"score":' + number + ', "name":"a\\"b", "other":[1,{"a":true}]}'
    expected = json.loads(raw)
    for chunks in [list(raw), *([raw[:idx], raw[idx:]] for idx in range(len(raw)))]:
        actual = {key: json.loads(value) for key, value in iter_top_level_json_values(iter(chunks))}
        assert expected == actual
    assert complete_stream_object("```json\n" + raw + "\n```") == expected
    with pytest.raises(json.JSONDecodeError):
        complete_stream_object(raw[:-1])


@pytest.mark.parametrize("tail", [
    b'', b'data: {"error":{"message":"test"}}\n',
    b'data: {"choices":[{"finish_reason":"length"}]}\ndata: [DONE]\n',
])
def test_interrupted_stream_never_splices_or_reports_success(monkeypatch, tail):
    statuses, records = [], []
    model = ProviderModel(service(), "local", route="cognition")
    monkeypatch.setattr(model, "_messages", lambda req: [])
    stream = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n' + tail
    monkeypatch.setattr(model, "_open", lambda payload: io.BytesIO(stream))
    monkeypatch.setattr(call_log, "record", records.append)
    route = RoutedModel(model, on_status=statuses.append)
    route.replace([model, SimpleNamespace(generate_stream=lambda request: pytest.fail("spliced"))])
    req = SimpleNamespace(purpose="subject_activity", json_output=False, persona_schema=None)
    chunks = route.generate_stream(req)
    assert next(chunks) == "partial"
    with pytest.raises(RuntimeError):
        finish_stream(chunks)
    assert (statuses[-1]["state"], records[-1]["status"]) == ("failed", "error")


@pytest.mark.parametrize("finish", ["STOP", "MAX_TOKENS", None])
def test_gemini_stream_uses_own_termination(monkeypatch, finish):
    model = ProviderModel(dict(service(), protocol="gemini"), "local")
    candidate = {"content": {"parts": [{"text": "x"}]}, "finishReason": finish}
    data = "data: " + json.dumps({"candidates": [candidate]}) + "\n"
    monkeypatch.setattr(model, "_open", lambda req: io.BytesIO(data.encode()))
    monkeypatch.setattr(model, "_messages", lambda req: [])
    chunks = model.generate_stream(SimpleNamespace(purpose="test", json_output=False))
    assert next(chunks) == "x"
    if finish == "STOP":
        assert list(chunks) == []
    else:
        with pytest.raises(RuntimeError):
            list(chunks)


@pytest.mark.parametrize("allow_retry,expected", [(True, 2), (False, 1)])
def test_one_logical_request_reports_send_attempts(monkeypatch, pool, allow_retry, expected):
    records, sends = [], []

    def timeout(conn):
        sends.append(1)
        raise TimeoutError("timeout")

    monkeypatch.setattr(call_log, "record", records.append)
    monkeypatch.setattr(FakeConnection, "getresponse", timeout)
    model = ProviderModel(dict(service("https://api.example.test"), retry_after_send=allow_retry), "local")
    with pytest.raises(ProviderTimeout):
        model.chat([{"role": "user", "content": "ok"}])
    assert len(records) == 1 and len(sends) == records[0]["send_attempts"] == expected


def test_cancellable_dispatch_records_separate_stages():
    with CancellableResponse(Request("data:text/plain,ok"), timeout=5) as response:
        assert response.read() == b"ok"
    metrics = response.transport
    assert 0 <= metrics["worker_ready_ms"] <= metrics["headers_ready_ms"]
    assert metrics["worker_close_ms"] >= 0


@pytest.mark.parametrize("partial", ['{"response_plan":', '{"response_plan":{}}'])
def test_skill_never_swallows_transport_failure_before_or_after_json(partial):
    from jshi.skill.cognition import CognitionSkill
    from tests.test_streaming import _request

    class Broken:
        name = "broken"

        def generate_stream(self, request):
            yield partial
            raise TimeoutError("body timeout")

    with pytest.raises(TimeoutError, match="body timeout"):
        CognitionSkill(Broken()).run_stream(_request())
