"""A live main reply has a finite first-text wait even on an active SSE socket."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from jshi.models.routing import ProviderModel, ProviderTimeout, RoutedModel
from jshi.subject.cancellation import TurnCancelled, generation_scope
from jshi.voice.speech_stream import main_speech
from tests.test_model_timeouts import delayed_server, records, service

HEARTBEAT = b': keep-alive\n\n'
REASONING = b'data: {"choices":[{"delta":{"reasoning_content":"working"}}]}\n\n'
SPACE = b'data: {"choices":[{"delta":{"content":" "}}]}\n\n'
CONTENT = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
DONE = b'data: [DONE]\n\n'


def _stream(monkeypatch, server, purpose='subject_activity'):
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    server.delay = .04
    model = ProviderModel(service(server.endpoint), 'test', timeout=1, route='cognition')
    monkeypatch.setattr(model, '_messages', lambda request: [])
    route = RoutedModel(model)
    route.replace([model, SimpleNamespace(generate_stream=lambda req: pytest.fail('restarted wait'))])
    return route.generate_stream(SimpleNamespace(purpose=purpose, json_output=False, persona_schema=None))


def test_deadline_interrupts_partial_line_after_heartbeat_and_reasoning(monkeypatch, delayed_server, records):
    # The bytes arrive often enough to keep a per-read timeout alive for 4 seconds.
    delayed_server.chunks = [HEARTBEAT, REASONING, SPACE] + [b':'] * 100 + [b'\n', CONTENT, DONE]
    with generation_scope(lambda: True), main_speech(object()), pytest.raises(ProviderTimeout, match='首段正文') as exc:
        list(_stream(monkeypatch, delayed_server))
    assert exc.value.phase == 'first_text' and not exc.value.retryable
    assert delayed_server.requests == 1
    row, = records
    assert row['status'] == 'error' and row['error_phase'] == 'first_text'
    assert 'first_text_ms' not in row and row['headers_ready_ms'] < 1000
    assert 1000 <= row['total_ms'] < 3000 and row['worker_close_ms'] >= 0


def test_cancelled_turn_releases_worker_before_deadline(monkeypatch, delayed_server, records):
    delayed_server.chunks = [HEARTBEAT] * 50
    with generation_scope(lambda: not delayed_server.requests), main_speech(object()), pytest.raises(TurnCancelled):
        list(_stream(monkeypatch, delayed_server))
    row, = records
    assert row['error_type'] == 'cancelled' and 'error_phase' not in row
    assert row['cancel_cleanup_ms'] >= 0 and delayed_server.requests == 1


@pytest.mark.parametrize('purpose,live,early', [
    ('subject_activity', True, True),
    ('subject_activity', False, False),
    ('voice_jev_entry', True, False),
])
def test_long_stream_allowed_after_first_content_or_outside_voice_main(
        monkeypatch, delayed_server, records, purpose, live, early):
    body = [HEARTBEAT, REASONING] * 14
    delayed_server.chunks = ([CONTENT] + body if early else body) + [CONTENT, DONE]
    with generation_scope(lambda: True), main_speech(object()) if live else nullcontext():
        assert list(_stream(monkeypatch, delayed_server, purpose)) == ['ok'] * (2 if early else 1)
    row, = records
    assert row['status'] == 'ok' and row['total_ms'] > 1000
    assert (row['first_text_ms'] < 1000) == early


def test_body_stall_interrupts_live_stream_after_first_content(monkeypatch, delayed_server, records):
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    delayed_server.delay = .04
    delayed_server.chunks = [CONTENT] + [HEARTBEAT, REASONING, SPACE] * 15 + [CONTENT, DONE]
    model = ProviderModel(service(delayed_server.endpoint), 'test', timeout=5, route='cognition')
    model.body_stall_timeout = 0.4
    monkeypatch.setattr(model, '_messages', lambda request: [])
    route = RoutedModel(model)
    route.replace([model, SimpleNamespace(generate_stream=lambda req: pytest.fail('restarted wait'))])
    stream = route.generate_stream(SimpleNamespace(purpose='subject_activity', json_output=False, persona_schema=None))
    with generation_scope(lambda: True), main_speech(object()), pytest.raises(ProviderTimeout, match='停滞超时') as exc:
        list(stream)
    assert exc.value.phase == 'body_stall' and not exc.value.retryable
    assert delayed_server.requests == 1
    row, = records
    assert row['status'] == 'error' and row['error_phase'] == 'body_stall'
    assert row['first_text_ms'] < 1000 and 400 <= row['total_ms'] < 2000
