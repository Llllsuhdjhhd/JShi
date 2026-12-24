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


def test_pressure_comparison_tolerates_minor_missing_reasons_on_large_batch_and_held_outlets():
    from jshi.reflection.result_evaluation import ReflectionResultEvaluator
    from jshi.skill.base import SkillError

    ev = ReflectionResultEvaluator()
    sample = [
        {'id': f'id-{i}', 'item': {'content': f'认识 {i}', 'relation': '依据', 'source_ids': [f'src-{i}']}}
        for i in range(1, 9)
    ]
    ids = [f'S{i}' for i in range(1, 9)]

    def make_ans(*, reasons, admit=('S1',), discard=('S3',), outlets=None):
        return {
            'ordered_ids': ids,
            'standard': '保留有据条目',
            'admit_ids': list(admit),
            'discard_ids': list(discard),
            'outlets': outlets if outlets is not None else [{'id': 'S1', 'kinds': ['memory']}],
            'reasons': reasons,
        }

    # 8-sample batch with 1 missing trailing reason + tentative outlet on held item S2 -> succeeds cleanly.
    reasons_7 = [{'id': f'S{i}', 'reason': f'理由 {i}'} for i in range(1, 8)]
    decision = ev.compare(
        sample, '', False,
        lambda _p: make_ans(
            reasons=reasons_7,
            outlets=[
                {'id': 'S1', 'kinds': ['memory']},
                {'id': 'S2', 'kinds': ['personal_experience']},
            ],
        ),
    )
    assert set(decision.outlets) == {'id-1'}
    assert '未单列该项理由' in decision.reasons['id-8']

    # 8-sample batch missing 3 reasons -> rejected.
    reasons_5 = [{'id': f'S{i}', 'reason': f'理由 {i}'} for i in range(1, 6)]
    with pytest.raises(SkillError, match='invalid retention reasons'):
        ev.compare(sample, '', False, lambda _p: make_ans(reasons=reasons_5))

    # Small batch (<8) missing even 1 reason -> rejected.
    with pytest.raises(SkillError, match='invalid retention reasons'):
        ev.compare(
            sample[:2], '', False,
            lambda _p: {
                'ordered_ids': ['S1', 'S2'],
                'standard': '',
                'admit_ids': ['S1'],
                'discard_ids': ['S2'],
                'outlets': [{'id': 'S1', 'kinds': ['memory']}],
                'reasons': [{'id': 'S1', 'reason': '唯一理由'}],
            },
        )

    # Discarded item S3 carrying an outlet -> still rejected as conflicting decision.
    with pytest.raises(SkillError, match='incomplete or conflicting retention decision'):
        ev.compare(
            sample, '', False,
            lambda _p: make_ans(
                reasons=[{'id': f'S{i}', 'reason': f'理由 {i}'} for i in range(1, 9)],
                outlets=[
                    {'id': 'S1', 'kinds': ['memory']},
                    {'id': 'S3', 'kinds': ['memory']},
                ],
            ),
        )


def test_situation_decisions_normalizes_evidence_code_in_add_or_skip_target():
    from jshi.reflection.situation import _decisions
    from jshi.skill.base import SkillError

    refs = {'E1': {
        'revision': 1, 'process_id': 'proc', 'source': 'reflection', 'source_id': 'src-1',
        'evidence': ['ev-1'], 'support_roots': ['ev-1'], 'occurred_at': 100.0,
        'person_ids': [], 'place_id': '', 'changes': {'习惯': '先核对'},
        'historical': False, 'live': False, 'witnessed': False, 'named_here': False,
    }}
    targets = {'A1': {'content': '旧经验', 'version': 1, 'revision': 1, 'source_refs': [{'evidence': ['other']}]}}

    out = _decisions(
        {'operations': [{
            'op': 'add', 'target': 'E1', 'effect': 'none', 'value': 'reusable',
            'reason': '新增规则', 'content': '先核对再说。', 'sources': ['E1'],
        }]},
        refs, targets, 'self', 'stone', None,
    )
    assert len(out) == 1 and out[0]['op'] == 'add' and out[0]['target'] == ''

    with pytest.raises(SkillError, match='经验操作、旧条目或依据无效'):
        _decisions(
            {'operations': [{
                'op': 'add', 'target': 'A1', 'effect': 'none', 'value': 'reusable',
                'reason': '错误目标', 'content': '不应该放行。', 'sources': ['E1'],
            }]},
            refs, targets, 'self', 'stone', None,
        )


def test_materials_includes_confirmed_interim_voice_scene_inputs_during_followup(tmp_path):
    import time
    from jshi.core.param_overlay import override_snapshot
    from jshi.experienceledger.sqlite import SqliteExperienceLedger
    from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
    from jshi.memory.port import RecalledFragment
    from jshi.subject import HistoryKind, HistoryRecord, SubjectRepository

    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    ledger = SqliteExperienceLedger(tmp_path / 'subject.sqlite3')
    with override_snapshot({'REFLECTION_SAMPLE_PERCENT': 0}):
        store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
        t0 = time.time() - 5
        ctx0 = RecallRequestContext(
            'stone', 'a-old', 'sess-1', '你还记得这个房间吗？', run_id='r-old',
            created_at=t0, mode=2, interlocutor_object_id='lux',
            object_ids=('lux',), input_revision='in-old', single_speaker_input=True,
        )
        ev = (RecalledFragment('evt-1', 'event', '红吊灯房间'),)
        store.observe_run(RecallCandidateBatch(ctx0, ev, input_text='你还记得这个房间吗？', status='completed'), ev)
        store.link_run_outcome('r-old', [{'channel': 'verbal', 'text': '红吊灯房间。'}], {})
        store.link_delivery('a-old', 'played')

        # Interim voice_scene_input rows: recognized same speaker, provisional same speaker, and other speaker.
        interim_ok = HistoryRecord(
            subject_id='stone', kind=HistoryKind.FACT, event_type='voice_scene_input',
            content={'session_id': 'sess-1', 'input_id': 'i-ok', 'text': '它是另外一个房间。',
                     'speaker': {'object_id': 'lux', 'status': 'recognized'}},
            created_at=datetime.fromtimestamp(t0 + 1, tz=timezone.utc),
        )
        interim_prov = HistoryRecord(
            subject_id='stone', kind=HistoryKind.FACT, event_type='voice_scene_input',
            content={'session_id': 'sess-1', 'input_id': 'i-prov', 'text': '哇你。',
                     'speaker': {'object_id': 'lux', 'status': 'provisional'}},
            created_at=datetime.fromtimestamp(t0 + 1.5, tz=timezone.utc),
        )
        interim_other = HistoryRecord(
            subject_id='stone', kind=HistoryKind.FACT, event_type='voice_scene_input',
            content={'session_id': 'sess-1', 'input_id': 'i-oth', 'text': '别插嘴。',
                     'speaker': {'object_id': 'stranger', 'status': 'recognized'}},
            created_at=datetime.fromtimestamp(t0 + 2, tz=timezone.utc),
        )
        repo.add_history(interim_ok)
        repo.add_history(interim_prov)
        repo.add_history(interim_other)
        repo.flush_history()

        quote = '对呀，应该以你看到的为主。'
        ledger.append_external(
            'stone', actor_object_id='lux', text_raw='lux：' + quote,
            occurred_at=datetime.fromtimestamp(t0 + 3, tz=timezone.utc),
        )
        ctx1 = RecallRequestContext(
            'stone', 'a-new', 'sess-1', '你怎么在这里瞎扯呢？', run_id='r-new',
            created_at=t0 + 4, mode=2, interlocutor_object_id='lux',
            object_ids=('lux',), input_revision='in-new', single_speaker_input=True,
        )
        store.observe_run(RecallCandidateBatch(ctx1, (), input_text='你怎么在这里瞎扯呢？', status='disabled'), ())
        store.link_run_outcome('r-new', [{'channel': 'verbal', 'text': '是我混了。'}], {'previous_correction': quote})

        task = store.next_recall('stone')
        assert task and task['run_id'] == 'r-old'
        process = SimpleNamespace(
            repository=repo, activity_ledger=ledger,
            activity_close=SimpleNamespace(close=lambda *a, **k: None),
        )
        ex = ReflectionExecutor(process, SimpleNamespace(), store, SimpleNamespace(name='stub'))
        try:
            mat_eval = ex.materials('stone', task, reprocess=False)
            assert '它是另外一个房间。' in mat_eval['subsequent_exchange']
            assert quote in mat_eval['subsequent_exchange']
            assert '哇你。' not in mat_eval['subsequent_exchange']
            assert '别插嘴。' not in mat_eval['subsequent_exchange']
            assert interim_ok.id in mat_eval['source_ids']

            mat_rep = ex.materials('stone', task, reprocess=True)
            assert any(e.get('kind') == 'later_user_statement' and e.get('content') == quote for e in mat_rep['events'])
            assert quote not in mat_rep['subsequent_exchange']
            assert '它是另外一个房间。' in mat_rep['subsequent_exchange']

            # Withdrawing the voice_scene_input history ID excludes it cleanly.
            store.withdrawal_policy.refs['stone'] = {interim_ok.id}
            mat_wd = ex.materials('stone', task, reprocess=False)
            assert '它是另外一个房间。' not in mat_wd['subsequent_exchange']
        finally:
            ex.close()
            repo.flush_history()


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
    ex._experience_budget_failures = {}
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


def test_materials_prioritizes_visible_items_and_dedups_payload(tmp_path):
    from jshi.subject.repository import SubjectRepository
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    ex = ReflectionExecutor(
        SimpleNamespace(repository=repo, activity_ledger=SimpleNamespace(list_experiences=lambda _s: ())),
        SimpleNamespace(), store, SimpleNamespace(name='stub'),
    )
    try:
        items = [
            {'event_id': 'unshown-1', 'content': '甲' * 350, 'kind': 'recent'},
            {'event_id': 'unshown-2', 'content': '乙' * 350, 'kind': 'recent'},
            {'event_id': 'vis-1', 'content': '可见一', 'kind': 'recent'},
            {'event_id': 'vis-1', 'content': '可见一重复', 'kind': 'recent'},
            {'event_id': 'vis-2', 'content': '可见二', 'kind': 'recent'},
        ]
        task = {
            'id': 1, 'subject': 'stone', 'query': '测试', 'object_id': '', 'created': 100.0,
            'activity_id': 'act-1', 'run_id': 'run-1',
            'details': json.dumps({'input_text': '测试'}),
            'payload': json.dumps(items),
            'outcome': json.dumps({'response_status': 'planned', 'model_visible_ids': ['vis-1', 'vis-2']}),
        }
        with override_snapshot({'REFLECTION_CONTEXT_CHARS': 1000}):
            mat = ex.materials('stone', task)
        ids = [e['event_id'] for e in mat['events']]
        assert ids[:2] == ['vis-1', 'vis-2']
        assert ids.count('vis-1') == 1
        assert mat['partial'] is True
    finally:
        ex.close()


def test_recall_evaluation_dedups_and_rejects_conflicting_duplicates():
    from jshi.skill.base import SkillError
    thought = RecallEvaluationThought(SimpleNamespace(name='stub'))
    parsed = thought.parse({
        'feedback': [
            {'event_id': 'E1', 'judgment': 'neutral', 'reason': '首次'},
            {'event_id': 'E1', 'judgment': 'neutral', 'reason': '重复但一致'},
            {'event_id': 'E2', 'judgment': 'irrelevant', 'reason': '无关'},
        ]
    })
    assert [f['event_id'] for f in parsed['feedback']] == ['E1', 'E2']
    with pytest.raises(SkillError, match='conflicting duplicate recall feedback'):
        thought.parse({
            'feedback': [
                {'event_id': 'E1', 'judgment': 'helpful', 'reason': '有帮助'},
                {'event_id': 'E1', 'judgment': 'irrelevant', 'reason': '冲突'},
            ]
        })


def test_evaluate_persists_three_bucket_feedback_summary_and_delivered_tags(tmp_path):
    from jshi.models.prompt import build_user
    from jshi.subject.repository import SubjectRepository
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    with store.connect() as db:
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) "
            "VALUES('stone','房间','p1',?,100.0,'evaluate','run-s','act-s','completed','[\"p1\"]',?,?,'legacy')",
            (
                json.dumps([
                    {'event_id': 'e-vis1', 'content': '白墙房间', 'kind': 'recent'},
                    {'event_id': 'e-vis2', 'content': '红色吊灯', 'kind': 'recent'},
                    {'event_id': 'e-cand', 'content': '饮水机走廊', 'kind': 'recent'},
                ]),
                json.dumps({'input_text': '这是哪'}),
                json.dumps({'response_status': 'planned', 'model_visible_ids': ['e-vis1', 'e-vis2'], 'delivery_status': 'played'}),
            ),
        )
    seen_users = []

    class Capture:
        name = 'capture'

        def generate(self, req):
            seen_users.append(build_user(req))
            return ModelResponse(model='capture', text=json.dumps({
                'feedback': [
                    {'event_id': 'E1', 'judgment': 'neutral', 'reason': '信息不足'},
                    {'event_id': 'E3', 'judgment': 'irrelevant', 'reason': '未送入候选无关'},
                ],
                'coverage': 'thin', 'gap_query': '房间用途',
                'needs_reprocess': False, 'reprocess_reason': '',
            }))

    ex = ReflectionExecutor(
        SimpleNamespace(
            repository=repo,
            activity_ledger=SimpleNamespace(list_experiences=lambda _s: ()),
            activity_close=SimpleNamespace(close=lambda *a, **k: None),
        ),
        SimpleNamespace(), store, Capture(),
    )
    try:
        task = store.next_recall('stone')
        ex.evaluate('stone', task)
        assert '原始经历' in seen_users[0] and '近期原文' not in seen_users[0]
        assert '已送入回答模型' in seen_users[0]
        assert '未送入回答模型（仅召回候选）' in seen_users[0]
        with store.connect() as db:
            ev = json.loads(db.execute('SELECT evaluation FROM observations WHERE run_id=?', ('run-s',)).fetchone()[0])
        summary = ev['feedback_summary']
        assert summary['response_planned'] is True
        assert summary['delivered_to_main'] == {
            'total': 2, 'rated': 1, 'unrated': 1, 'omitted_from_review': 0,
            'counts': {'helpful': 0, 'neutral': 1, 'irrelevant': 0, 'misleading': 0},
        }
        assert summary['recalled_not_delivered'] == {
            'total': 1, 'rated': 1, 'unrated': 0,
            'counts': {'helpful': 0, 'neutral': 0, 'irrelevant': 1, 'misleading': 0},
        }
        assert summary['missing_gap'] == {'coverage': 'thin', 'gap_query': '房间用途'}
    finally:
        ex.close()


def test_skip_reasons_persisted_on_closed_observations(tmp_path):
    from jshi.subject.repository import SubjectRepository
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    with store.connect() as db:
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) "
            "VALUES('stone','q','','[]',1.0,'waiting','r-dis','a-dis','disabled','[]','{}','{}','legacy')"
        )
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) "
            "VALUES('stone','q','','[]',1.0,'evaluate','r-wd','a-wd','completed','[]',?,'{}','legacy')",
            (json.dumps({'input_text': '原话', 'input_revision': 'rev-wd'}),),
        )
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner) "
            "VALUES('stone','q','','[]',1.0,'reprocess','r-rp','a-rp','completed','[]',?,'{}','legacy')",
            (json.dumps({'input_text': '原话'}),),
        )
    store.withdrawal_policy.refs['stone'] = {'rev-wd'}
    ex = ReflectionExecutor(
        SimpleNamespace(
            repository=repo,
            activity_ledger=SimpleNamespace(list_experiences=lambda _s: ()),
            activity_close=SimpleNamespace(close=lambda *a, **k: None),
        ),
        SimpleNamespace(), store, SimpleNamespace(name='stub'),
    )
    try:
        task = store.next_recall('stone', now=100.0)
        assert task and task['run_id'] == 'r-rp'
        ex.reprocess('stone', task)
        task2 = store.next_recall('stone', now=100.0)
        assert task2 and task2['run_id'] == 'r-wd'
        ex.evaluate('stone', task2)
        with store.connect() as db:
            rows = {r[0]: json.loads(r[1]) for r in db.execute('SELECT run_id, outcome FROM observations')}
        assert rows['r-dis']['evaluation_skipped'] == 'disabled'
        assert rows['r-wd']['evaluation_skipped'] == 'withdrawn'
        assert rows['r-rp']['reprocess_skipped'] == 'no_reprocess_material'
    finally:
        ex.close()


def test_allowed_outlets_and_situation_attribution_hints():
    from jshi.reflection.result_evaluation import ReflectionResultEvaluator
    from jshi.reflection.situation import _materials

    captured = []
    ev = ReflectionResultEvaluator()
    sample = [
        {'id': 'a', 'item': {'content': '仅通用', 'relation': 'r', 'source_ids': ['e1']}},
        {'id': 'b', 'item': {'content': '有人物', 'relation': 'r', 'source_ids': ['e2'], 'person_scope': 'p1'}},
        {'id': 'c', 'item': {'content': '有地点', 'relation': 'r', 'source_ids': ['e3'], 'place_id': 'L-room'}},
        {'id': 'd', 'item': {'content': '都有', 'relation': 'r', 'source_ids': ['e4'], 'person_scope': 'p1', 'place_id': 'L-room'}},
    ]
    ev.compare(
        sample, '', False,
        lambda payload: (
            captured.append(payload),
            {
                'ordered_ids': ['S1', 'S2', 'S3', 'S4'], 'standard': '',
                'admit_ids': [], 'discard_ids': [], 'outlets': [],
                'reasons': [{'id': f'S{i}', 'reason': '暂留'} for i in range(1, 5)],
            },
        )[1],
    )
    by_id = {s['id']: s['allowed_outlets'] for s in captured[0]['samples']}
    assert by_id['S1'] == ['memory', 'personal_experience']
    assert by_id['S2'] == ['memory', 'personal_experience', 'person_experience']
    assert by_id['S3'] == ['memory', 'personal_experience', 'place_experience']
    assert by_id['S4'] == ['memory', 'personal_experience', 'person_experience', 'place_experience']

    profiles = {'p1': SimpleNamespace(label='lux', aliases=())}
    rows = [
        {
            'revision': 1, 'process_id': 'proc', 'source': 'spoken_place', 'source_id': 's1',
            'evidence': ['s1'], 'support_roots': ['s1'], 'occurred_at': 100.0,
            'person_ids': [], 'place_id': '说话人的家#abc', 'changes': {'所处空间': 'lux说是他家'},
            'historical': False, 'live': True, 'witnessed': True, 'named_here': True,
        },
        {
            'revision': 2, 'process_id': 'proc', 'source': 'main_cognition', 'source_id': 's2',
            'evidence': ['s2'], 'support_roots': ['s2'], 'occurred_at': 101.0,
            'person_ids': ['p1'], 'place_id': '说话人的家#abc', 'changes': {'所处空间': 'lux确认是他家'},
            'historical': False, 'live': True, 'witnessed': True, 'named_here': False,
        },
    ]
    payload, _, _ = _materials(rows, 'place', '说话人的家#abc', profiles, {})
    assert '不得写实名' in payload['过程材料'][0]['本段已确认的人物']
    assert payload['过程材料'][1]['本段已确认的人物'] == ['lux']


def test_inquiry_prompt_normalizes_legacy_recent_header_and_prose_accepts_both():
    from jshi.memory.prose import recalled_text
    assert inquiry_prompt._KINDS['recent'] == '原始经历'
    cleaned = inquiry_prompt.clean_text('〔近期原文 2026-10-12 09:30；外部经历〕\n甲：你好。', lambda x: x)
    assert cleaned == '〔原始经历 2026-10-12 09:30；外部经历〕\n甲：你好。'
    assert recalled_text('〔原始经历 2026-12-17 21:01；外部经历〕') == ''
    assert recalled_text('〔近期原文 2026-12-17 21:01；外部经历〕') == ''


def test_failure_isolation_for_thought_jobs_situation_scopes_and_force_recall(tmp_path, monkeypatch):
    from jshi.reflection import situation as situation_review
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    j1 = store.enqueue_thought('stone', 'review_behavior_result', {'proposals': [{'id': 'bad'}]}, 'bad-job')
    j2 = store.enqueue_thought('stone', 'review_behavior_result', {'proposals': [{'id': 'good'}]}, 'good-job')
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
    ex._experience_budget_failures = {}
    ex._publish = lambda _s: {'status': 'unavailable'}
    ex.audit = lambda *a, **kw: None
    ex.checkpoint = lambda: None

    seen_jobs = []
    def fake_compare(subject, task):
        seen_jobs.append(task['job_id'])
        if task['job_id'] == j1:
            raise ValueError('bad compare')
        store.finish_thought(task['job_id'])

    ex.compare = fake_compare
    with override_snapshot({'REFLECTION_IDLE_SECONDS': 0, 'REFLECTION_INTERVAL_SECONDS': 10, 'REFLECTION_INQUIRY_ENABLED': 1}):
        assert ex.tick('stone', busy=lambda: False, now=100.0) is False
        assert 'stone' not in ex._retry_after
        assert ex.tick('stone', busy=lambda: False, now=111.0) is True
        assert seen_jobs == [j1, j2]

    # next_recall(force=True) prefers healthy observation over failed one
    with store.connect() as db:
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner,retry_count,retry_after) "
            "VALUES('stone','q','','[]',1.0,'compare','r-bad','a-bad','completed','[]','{}','{}','legacy',1,999.0)"
        )
        db.execute(
            "INSERT INTO observations(subject,query,object_id,payload,created,stage,run_id,activity_id,status,scope,details,outcome,deep_owner,retry_count,retry_after) "
            "VALUES('stone','q','','[]',2.0,'compare','r-good','a-good','completed','[]','{}','{}','legacy',0,0.0)"
        )
    assert store.next_recall('stone', now=100.0, force=True)['run_id'] == 'r-good'

    # situation._pending_scene skips failing scope to return healthy scope without advancing past failed row
    scene = SituationStore(tmp_path / 'scene.sqlite3')
    r1 = scene.apply(scene.propose('stone', session_id='s', source='t', source_id='1', occurred_at=10,
                                   changes={'布局': '左门'}, place_id='bad-place', evidence=['1']))
    scene.apply(scene.propose('stone', session_id='s', source='t', source_id='2', occurred_at=11,
                              changes={'布局': '右窗'}, place_id='good-place', evidence=['2']))
    ex.process = SimpleNamespace(situation=scene, vision=None)
    failures = {('stone', 'place', 'bad-place'): (3, 9999.0), ('stone', 'journey', r1['process_id']): (3, 9999.0)}
    nxt = situation_review.pending_process(ex, 'stone', failures=failures, now=100.0)
    assert nxt == {'scope': 'place', 'key': 'good-place'}
    assert store.situation_cursor('stone') == 0


def test_thought_schemas_forbid_additional_properties():
    from jshi.reflection.thoughts import ExperienceBudgetThought
    for cls in (RecallEvaluationThought, RecallReprocessingThought, SituationReviewThought, PressureComparisonThought):
        assert cls.schema.get('additionalProperties') is False
    assert RecallEvaluationThought.schema['properties']['feedback']['items'].get('additionalProperties') is False
    assert RecallReprocessingThought.schema['properties']['candidates']['items'].get('additionalProperties') is False
    assert SituationReviewThought.schema['properties']['operations']['items'].get('additionalProperties') is False
    assert PressureComparisonThought.schema['properties']['outlets']['items'].get('additionalProperties') is False
    assert PressureComparisonThought.schema['properties']['reasons']['items'].get('additionalProperties') is False
    assert ExperienceBudgetThought.TIER_SCHEMA.get('additionalProperties') is False
    assert ExperienceBudgetThought.BUDGET_SCHEMA.get('additionalProperties') is False
    assert ExperienceBudgetThought.BUDGET_SCHEMA['properties']['decisions']['items'].get('additionalProperties') is False
    assert ExperienceBudgetThought.tier_schema(('l3', 'l4')).get('additionalProperties') is False


def test_pressure_comparison_demotes_minor_unrouted_admits_on_large_batch():
    from jshi.reflection.result_evaluation import ReflectionResultEvaluator
    from jshi.skill.base import SkillError

    ev = ReflectionResultEvaluator()
    sample = [
        {'id': f'id-{i}', 'item': {'content': f'认识 {i}', 'relation': '依据', 'source_ids': [f'src-{i}']}}
        for i in range(1, 9)
    ]
    ids = [f'S{i}' for i in range(1, 9)]
    reasons = [{'id': f'S{i}', 'reason': f'理由 {i}'} for i in range(1, 9)]

    # 1 un-routed admit on 8-sample batch -> demoted to trial-held cleanly.
    decision = ev.compare(
        sample, '', False,
        lambda _p: {
            'ordered_ids': ids, 'standard': '',
            'admit_ids': ['S1', 'S2'], 'discard_ids': ['S8'],
            'outlets': [{'id': 'S1', 'kinds': ['memory']}],
            'reasons': reasons,
        },
    )
    assert decision.admit == ('id-1',)
    assert 'id-2' not in decision.admit and 'id-2' not in decision.discard
    assert set(decision.outlets) == {'id-1'}

    # 3 un-routed admits on 8-sample batch -> still rejected.
    with pytest.raises(SkillError, match='incomplete or conflicting retention decision'):
        ev.compare(
            sample, '', False,
            lambda _p: {
                'ordered_ids': ids, 'standard': '',
                'admit_ids': ['S1', 'S2', 'S3', 'S4'], 'discard_ids': [],
                'outlets': [{'id': 'S1', 'kinds': ['memory']}],
                'reasons': reasons,
            },
        )

    # 1 un-routed admit on small batch (<8) -> still rejected.
    with pytest.raises(SkillError, match='incomplete or conflicting retention decision'):
        ev.compare(
            sample[:2], '', False,
            lambda _p: {
                'ordered_ids': ['S1', 'S2'], 'standard': '',
                'admit_ids': ['S1', 'S2'], 'discard_ids': [],
                'outlets': [{'id': 'S1', 'kinds': ['memory']}],
                'reasons': reasons[:2],
            },
        )


def test_inquiry_lookup_rejects_internal_codes_and_guides_short_keywords():
    from jshi.skill.base import SkillError
    assert '认不认识' in inquiry_prompt._STAGE['need'] and 'lookup' in inquiry_prompt._STAGE['need']
    assert 'P1/E1/S1' in inquiry.InquiryThought._choice and '2–6' in inquiry.InquiryThought._choice
    thought = inquiry.InquiryThought(SimpleNamespace(name='stub'))
    ok = thought.parse({'decision': 'lookup', 'reason': '缺称呼依据', 'query': '小琴 称呼 名字', 'refs': [], 'alternative': []})
    assert ok['query'] == '小琴 称呼 名字'
    for bad_q in ('查 P1 此前自我介绍', '核对 E2 说的地点', '查 S1 原文'):
        with pytest.raises(SkillError, match='invalid inquiry judgment'):
            thought.parse({'decision': 'lookup', 'reason': '缺依据', 'query': bad_q, 'refs': [], 'alternative': []})


def test_corroborate_finds_older_segment_beyond_recent_256_window(tmp_path):
    from jshi.core.withdrawal import WithdrawalPolicy
    from jshi.experienceledger.sqlite import SqliteExperienceLedger
    from jshi.reflection.inquiry_sources import corroborate

    ledger = SqliteExperienceLedger(tmp_path / 'subject.sqlite3')
    t0 = 1_700_000_000.0
    old_seg = ledger.append_external(
        'stone', actor_object_id='p-xq', text_raw='我叫小琴，记住了吗？',
        occurred_at=datetime.fromtimestamp(t0, tz=timezone.utc),
    )
    other_seg = ledger.append_external(
        'stone', actor_object_id='p-other', text_raw='小琴是谁？',
        occurred_at=datetime.fromtimestamp(t0 + 1, tz=timezone.utc),
    )
    # Pad > 260 newer segments so old_seg falls outside the last 256 rows.
    for i in range(270):
        ledger.append_external(
            'stone', actor_object_id='p-lux', text_raw=f'日常寒暄第{i}句',
            occurred_at=datetime.fromtimestamp(t0 + 10 + i, tz=timezone.utc),
        )
    # Post-cutoff segment must NOT be returned.
    ledger.append_external(
        'stone', actor_object_id='p-xq', text_raw='小琴后来又说过',
        occurred_at=datetime.fromtimestamp(t0 + 1000, tz=timezone.utc),
    )
    policy = WithdrawalPolicy(tmp_path)
    task = {'created': t0 + 500, 'object_id': 'p-xq'}
    found = corroborate(tmp_path, 'stone', task, '小琴 称呼 名字', policy, [])
    ids = [e['event_id'] for e in found]
    assert old_seg.segment_id in ids
    assert other_seg.segment_id not in ids
    assert all(datetime.fromisoformat(e['occurred_at']).timestamp() < t0 + 500 for e in found)
    # Withdrawal hides it cleanly.
    policy.refs['stone'] = {old_seg.segment_id}
    assert corroborate(tmp_path, 'stone', task, '小琴 称呼 名字', policy, []) == []
