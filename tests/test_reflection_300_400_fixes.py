"""Unit tests for the P0/P1 300/400 memory reflection fixes."""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.core import SubjectState
from jshi.core.param_overlay import override_snapshot
from jshi.models import MemoryRating, ModelRequest, ModelResponse
from jshi.models.routing import ProviderModel
from jshi.reflection import inquiry, inquiry_prompt
from jshi.reflection.executor import ReflectionExecutor
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.reflection.thoughts import (
    PressureComparisonThought,
    RecallEvaluationThought,
    RecallReprocessingThought,
    SituationReviewThought,
)
from jshi.situation.store import SituationStore

QWEN4 = 'mlx-community/Qwen4-35B-A3B-4bit'
MLX = {'protocol': 'mlx', 'label': 'local', 'endpoint': 'http://localhost/v1'}


@pytest.mark.parametrize('cls,reply', [
    (RecallEvaluationThought, '{"feedback":[]}'),
    (RecallReprocessingThought, '{"candidates":[]}'),
    (SituationReviewThought, '{"operations":[]}'),
    (PressureComparisonThought, '{"ordered_ids":[],"standard":"","admit_ids":[],"discard_ids":[],"outlets":[],"reasons":[]}'),
])
def test_memory_thought_injects_output_schema(cls, reply):
    seen = []

    class Capture:
        name = 'capture'

        def generate(self, req):
            seen.append(req)
            return ModelResponse(text=reply, model='capture')

    req = ModelRequest('introspection', '材料', SubjectState('stone', '匠石', ''))
    cls(Capture()).run(req)
    assert len(seen) == 1
    assert seen[0].output_schema == cls.schema


def test_inquiry_thought_keeps_stage_specific_schema():
    seen = []

    class Capture:
        name = 'capture'

        def generate(self, req):
            seen.append(req)
            return ModelResponse(text='{"decision":"irrelevant","reason":"无需","query":""}', model='capture')

    req = ModelRequest(
        'introspection',
        json.dumps({'task': 'need'}),
        SubjectState('stone', '匠石', ''),
        cognition_mode='recall_inquiry',
    )
    inquiry.InquiryThought(Capture()).run(req)
    assert seen[0].output_schema is not None
    assert set(seen[0].output_schema['properties']) == {'decision', 'reason', 'query'}


def test_evaluation_and_reprocess_instructions_include_quote_rule():
    assert '「」' in RecallEvaluationThought.instruction and '英文双引号' in RecallEvaluationThought.instruction
    assert '「」' in RecallReprocessingThought.instruction and '英文双引号' in RecallReprocessingThought.instruction


@pytest.mark.parametrize('effort,expected_max', [
    ('off', None),
    ('minimal', 2048 + 128),
    ('low', 2048 + 256),
    ('native_low', 900 + 8192),
    ('high', 900 + 8192),
])
def test_mlx_introspection_default_thinking_max_tokens(effort, expected_max):
    provider = ProviderModel(MLX, QWEN4, effort, route='introspection')
    body = json.loads(provider._payload([], response_format={'type': 'json_schema', 'json_schema': {'name': 'introspection', 'schema': {}}}).data)
    assert body.get('max_tokens') == expected_max


def test_mlx_introspection_rejects_length_truncated_structured_output(monkeypatch):
    provider = ProviderModel(MLX, QWEN4, 'low', route='introspection')
    monkeypatch.setattr(
        provider, '_open',
        lambda _req: BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"length"}]}'),
    )
    with pytest.raises(RuntimeError, match='截断'):
        provider.chat([], response_format={'type': 'json_schema', 'json_schema': {'name': 'introspection', 'schema': {}}})


def test_pressure_comparison_injects_answer_token_ceiling():
    seen = []

    class Capture:
        name = 'capture'

        def generate(self, req):
            seen.append(req)
            if req.output_schema is PressureComparisonThought.schema:
                reply = '{"ordered_ids":[],"standard":"","admit_ids":[],"discard_ids":[],"outlets":[],"reasons":[]}'
            else:
                reply = '{"feedback":[]}'
            return ModelResponse(text=reply, model='capture')

    req = ModelRequest('introspection', '材料', SubjectState('stone', '匠石', ''))
    PressureComparisonThought(Capture()).run(req)
    RecallEvaluationThought(Capture()).run(req)
    assert seen[0].max_output_tokens == 6144
    assert seen[1].max_output_tokens is None


@pytest.mark.parametrize('effort,expected_max', [
    ('off', 6144),
    ('minimal', 6144 + 128),
    ('low', 6144 + 256),
    ('native_low', 6144 + 8192),
    ('high', 6144 + 8192),
])
def test_mlx_answer_tokens_reserves_thinking_budget(effort, expected_max):
    provider = ProviderModel(MLX, QWEN4, effort, route='introspection')
    body = json.loads(provider._payload(
        [], response_format={'type': 'json_schema', 'json_schema': {'name': 'introspection', 'schema': {}}},
        answer_tokens=6144,
    ).data)
    assert body.get('max_tokens') == expected_max


def test_mlx_generate_passes_request_max_output_tokens_with_schema(monkeypatch):
    provider = ProviderModel(MLX, QWEN4, 'low', route='introspection')
    sent = []

    def fake_open(req):
        sent.append(json.loads(req.data))
        return BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"stop"}]}')

    monkeypatch.setattr(provider, '_open', fake_open)
    provider.generate(ModelRequest(
        'introspection', '材料', SubjectState('stone', '匠石', ''),
        output_schema={'type': 'object', 'properties': {}},
        max_output_tokens=6144,
    ))
    assert sent[0]['max_tokens'] == 6144 + 256


def test_place_confirmation_retry_cap_and_legacy_migration(tmp_path):
    db_path = tmp_path / 'situation.sqlite3'
    with sqlite3.connect(db_path) as c:
        c.execute("""create table situation_place_confirmations(
            subject text not null, place text not null, revision integer not null,
            retry_after real not null default 0, primary key(subject,place))""")
        c.execute("insert into situation_place_confirmations values('stone','place-1',10,0)")
    store = SituationStore(db_path)
    cols = {row[1] for row in store._connect().execute('pragma table_info(situation_place_confirmations)')}
    assert 'retry_count' in cols
    assert store.pending_place_confirmation('stone', now=1.0) == ('place-1', 10)
    for step in range(store.MAX_PLACE_CONFIRMATION_ATTEMPTS):
        store.defer_place_confirmation('stone', 'place-1', 10, 100.0 + step)
    assert store.pending_place_confirmation('stone', now=10_000.0) is None
    # Verify new naming reset path via SQLite update matches production insert or replace columns
    with store._transaction(write=True) as c:
        c.execute(
            'insert or replace into situation_place_confirmations(subject,place,revision,retry_after,retry_count) values(?,?,?,0,0)',
            ('stone', 'place-1', 11),
        )
    assert store.pending_place_confirmation('stone', now=1.0) == ('place-1', 11)


def test_export_ratings_honors_misleading_and_followup_overrides():
    captured = []
    eff = SimpleNamespace(record_ratings=lambda subject, activity_id, value: captured.append((subject, activity_id, value)))
    process = SimpleNamespace(effectiveness=eff)
    executor = ReflectionExecutor.__new__(ReflectionExecutor)
    executor.process = process

    outcome = {
        'model_visible_ids': ['e1', 'e2'],
        'recall_followup': {'kind': 'previous_correction'},
        'main_ratings': {
            'coverage': 'thin',
            'gap_query': '',
            'items': [
                {'ref': 'e1', 'relevance': 'related', 'helps_understanding': 2, 'used_in_reply': 'relied', 'misleading': False},
                {'ref': 'e2', 'relevance': 'related', 'helps_understanding': 1, 'used_in_reply': 'alluded', 'misleading': False},
            ],
        },
    }
    task = {'activity_id': 'act-1', 'outcome': json.dumps(outcome)}
    answer = {
        'feedback': [
            {'event_id': 'e1', 'judgment': 'misleading', 'reason': '漏了例外'},
            {'event_id': 'e2', 'judgment': 'irrelevant', 'reason': '后续确认无关'},
        ],
        'coverage': 'missing',
        'gap_query': '第七场改期',
    }
    executor.export_ratings('stone', task, answer, {'e1', 'e2'})
    assert len(captured) == 1
    _, _, val = captured[0]
    by_ref = {i.ref: i for i in val.items}
    assert by_ref['e1'].misleading is True and by_ref['e1'].relevance == 'partial'
    assert by_ref['e2'].relevance == 'unrelated'
    assert val.coverage == 'missing'
    assert val.gap_query == '第七场改期'

    # Without recall_followup, non-misleading main_ratings stay untouched
    captured.clear()
    task_plain = {'activity_id': 'act-2', 'outcome': json.dumps({k: v for k, v in outcome.items() if k != 'recall_followup'})}
    executor.export_ratings('stone', task_plain, answer, {'e1', 'e2'})
    by_ref = {i.ref: i for i in captured[0][2].items}
    assert by_ref['e1'].misleading is True
    assert by_ref['e2'].relevance == 'related'
    assert captured[0][2].coverage == 'thin'


def test_inquiry_step_keeps_select_when_gap_query_has_unseen_candidates(tmp_path):
    called_stages = []

    class FakeExec:
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        _inquiry_refs = ()

        def checkpoint(self):
            pass

        def ask(self, mode, subject, packet):
            called_stages.append(packet['task'])
            return {'decision': 'unknown', 'reason': '需要更多信息', 'query': '', 'refs': [], 'alternative': []}

    base_task = {
        'subject': 'stone',
        'query': '第七场几点',
        'object_id': 'p1',
        'created': datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp(),
        'payload': json.dumps([
            {'event_id': 'e1', 'content': '通常两点', 'object_id': 'p1', 'interlocutor_object_ids': ['p1']},
            {'event_id': 'e2', 'content': '第七场改三点', 'object_id': 'p1', 'interlocutor_object_ids': ['p1']},
        ]),
        'details': json.dumps({
            'input_text': '第七场几点？',
            'candidate_ids': ['e1', 'e2'],
            'assembly': {'memory_chars': 20, 'selected_limit': 1, 'skipped': [['memory:e2', 'budget']]},
        }),
        'outcome': json.dumps({
            'response_status': 'planned',
            'model_visible_ids': ['e1'],
            'main_ratings': {'coverage': 'thin', 'gap_query': '第七场 改期'},
        }),
    }
    res = inquiry.step(FakeExec(), 'stone', base_task)
    assert called_stages == ['select'] and res['method'] == 'selection'

    called_stages.clear()
    all_visible = dict(
        base_task,
        details=json.dumps({'input_text': '第七场几点？', 'candidate_ids': ['e1', 'e2'], 'assembly': {'memory_chars': 200, 'selected_limit': 2}}),
        outcome=json.dumps({
            'response_status': 'planned',
            'model_visible_ids': ['e1', 'e2'],
            'main_ratings': {'coverage': 'thin', 'gap_query': '第七场 改期'},
        }),
    )
    res2 = inquiry.step(FakeExec(), 'stone', all_visible)
    assert called_stages == ['need'] and res2['method'] == 'forward'


def test_participants_labels_current_speaker():
    assert inquiry_prompt.participants(['P1', 'P2'], 'P1', 'P1') == '交谈对象 P1（本次说话人）、P2'
    assert inquiry_prompt.participants(['P1', 'P2'], 'P2', 'P1') == '交谈对象 P1、P2（本次说话人）'


def test_executor_backs_off_failing_situation_and_alternates_discovery_with_recall(tmp_path, monkeypatch):
    from jshi.reflection import situation as situation_review
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    store.enqueue_thought('stone', 'inquiry', {'theme': 'inq-1', 'method': 'forward', 'created': 1.0, 'subject': 'stone'}, 'inq-1')
    with store.connect() as db:
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) "
            "VALUES('stone','q','p','[]',1.0,'evaluate','run-1','act-1','completed','[\"p\"]','{}','{}','legacy')"
        )
    events = []
    ex = ReflectionExecutor.__new__(ReflectionExecutor)
    ex.process = SimpleNamespace(situation=None, vision=None)
    ex.legacy = SimpleNamespace()
    ex.store = store
    ex.inner = SimpleNamespace(supported=False, mode=lambda: 0)
    ex._lock = __import__('threading').Lock()
    ex._stop = __import__('threading').Event()
    ex._busy = lambda: False
    ex._active_stop = None
    ex._last_input = 0.0
    ex._retry_after = {}
    ex._resume_after = {}
    ex._next_index = {}
    ex._next_discovery = {'stone': 10**12}
    ex._inquiry_resume = {}
    ex._handoffs = set()
    ex._situation_failures = {}
    ex._publish = lambda _s: {'status': 'unavailable'}
    ex.audit = lambda *a, **kw: events.append(('audit', a[1]))
    ex.checkpoint = lambda: None
    ex._generic = lambda s, g: events.append(('generic', g['theme']))
    ex._recall_stage = lambda s, t, now: (events.append(('recall', t['run_id'])) or True)

    monkeypatch.setattr(situation_review, 'pending_process', lambda *_a, **_kw: {'scope': 'person', 'key': 'p1'})
    def boom(*_a, **_kw):
        events.append(('situation_fail', 'p1'))
        raise ValueError('bad json')
    monkeypatch.setattr(situation_review, 'review', boom)

    with override_snapshot({'REFLECTION_IDLE_SECONDS': 0, 'REFLECTION_INTERVAL_SECONDS': 10, 'REFLECTION_INQUIRY_ENABLED': 1}):
        # Round 1: situation fails, backs off WITHOUT blocking subject _retry_after
        assert ex.tick('stone', busy=lambda: False, now=100.0) is False
        assert 'stone' not in ex._retry_after
        assert ex._situation_failures[('stone', 'person', 'p1')][0] == 1
        # Round 2: situation failed (last='situation'), fresh independent inquiry yields to pending recall task!
        assert ex.tick('stone', busy=lambda: False, now=111.0) is True
        assert events[-1] == ('recall', 'run-1')
        # Round 3: situation backoff expired, retries and backs off exponentially (20s -> until 142.0)
        assert ex.tick('stone', busy=lambda: False, now=122.0) is False
        assert ex._situation_failures[('stone', 'person', 'p1')] == (2, 142.0)
        # Round 4: recall runs again while situation is in backoff (failing situation never starves recall)
        assert ex.tick('stone', busy=lambda: False, now=133.0) is True
        assert events[-1] == ('recall', 'run-1')
