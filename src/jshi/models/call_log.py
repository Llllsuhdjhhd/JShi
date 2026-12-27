"""One line per model HTTP call: connection reuse, timings and token usage. Never prompts or keys."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import time

_log = None
_voice_trace = ContextVar('model_call_voice_trace', default=None)
_field_trace = ContextVar('model_call_field_trace', default=None)


@contextmanager
def field_trace(*, dispatch=None, schema=None, budget_review=False, schema_retry=None):
    """Distinguish several field calls within one dispatch without logging their contents."""
    fields = dict(_field_trace.get() or {})
    if dispatch is not None:
        fields['field_dispatch_id'] = dispatch
    if schema is not None:
        fields.update(field_schema=schema, field_budget_review=budget_review, field_schema_retry=False)
    if schema_retry is not None:
        fields['field_schema_retry'] = schema_retry
    token = _field_trace.set(fields)
    try:
        yield
    finally:
        _field_trace.reset(token)


@contextmanager
def voice_trace(session_id, input_ids, *, activity_id=None, turn_key=None):
    """Correlate timing rows only; do not add IDs to request payloads."""
    token = _voice_trace.set({
        'voice_session_id': session_id, 'voice_input_ids': tuple(input_ids),
        'voice_activity_id': activity_id, 'voice_turn_key': turn_key,
    })
    try:
        yield
    finally:
        _voice_trace.reset(token)


def configure(path: Path | None) -> None:
    global _log
    from jshi.voice.diagnostics import diagnostic_log
    _log = diagnostic_log(Path(path)) if path is not None else None


def usage_fields(usage) -> dict:
    """DeepSeek reports cache hits separately; OpenAI-style providers nest cached_tokens."""
    if not isinstance(usage, dict):
        return {}
    details = usage.get('prompt_tokens_details') or {}
    completion = usage.get('completion_tokens_details') or {}
    hit = usage.get('prompt_cache_hit_tokens')
    if hit is None and isinstance(details, dict):
        hit = details.get('cached_tokens')
    row = {'prompt_tokens': usage.get('prompt_tokens', usage.get('promptTokenCount')),
           'cache_hit_tokens': hit if hit is not None else usage.get('cachedContentTokenCount'),
           'cache_miss_tokens': usage.get('prompt_cache_miss_tokens'),
           'completion_tokens': usage.get('completion_tokens', usage.get('candidatesTokenCount')),
           'reasoning_tokens': completion.get('reasoning_tokens') if isinstance(completion, dict) else None}
    return {k: v for k, v in row.items() if v is not None}


def record(row: dict) -> None:
    log = _log
    if log is None:
        return
    log.write({'at_ms': round(time() * 1000), **(_voice_trace.get() or {}), **(_field_trace.get() or {}), **row})
