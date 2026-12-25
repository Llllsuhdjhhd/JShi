"""Real prompt assembly on an isolated timeline. No live host or model."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from jshi.core.param_overlay import override_snapshot
from jshi.models import ModelResponse
from jshi.models.prompt import build_system, build_user
from jshi.reflection.executor import ReflectionExecutor
from jshi.reflection.memory_store import ReflectionMemoryStore, dump
from jshi.subject.repository import SubjectRepository
from tests.test_recall_inquiry import record


@pytest.fixture
def review(tmp_path):
    store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    process = SimpleNamespace(repository=SubjectRepository(tmp_path/'subject.sqlite3'),
        activity_ledger=SimpleNamespace(list_experiences=lambda subject: ()),
        activity_close=SimpleNamespace(close=lambda *a, **k: None))
    requests = []

    def capture(request):
        requests.append(request)
        return ModelResponse(text='{"feedback":[],"candidates":[]}', model='isolated')

    worker = ReflectionExecutor(process, SimpleNamespace(), store,
                                SimpleNamespace(name='isolated', generate=capture))
    try:
        yield worker, requests
    finally:
        worker.close()


def task_at(worker):
    repo = worker.process.repository
    fact = record(repo, 'external_input', text='几点过去？', object_id='OBJ-ALICE', object_status='confirmed',
                  envelope=dict(delivery_context='【共享近期对话·原话与实际交付】\n'
                                '12秒前 匠石（已播）：刚在说周五的会。\n【回应处理】\n不可显示',
                                delivery_source_ids=['private-delivery']))
    repo.flush_history()
    event = dict(event_id='private-memory', content='甲 [对象=OBJ-ALICE；轨迹=0；0–999ms]：原定两点',
                 object_id='OBJ-BOB', query_object_role='involved', interlocutor_object_ids=['OBJ-ALICE'],
                 source_ids=['private-origin'], kind='fact')
    outcome = dict(model_visible_ids=['private-memory'], response_status='planned', delivery_status='interrupted',
                   planned_response=[dict(channel='verbal', text='下午两点。'), dict(channel='embodied', text='点头')],
                   main_ratings={'items':[dict(ref='private-memory', used_in_reply='relied')]})
    return dict(subject='stone', activity_id='private-activity', run_id='private-run', query='查询原时间',
                object_id='OBJ-ALICE', created=datetime.now(timezone.utc).timestamp(),
                details=dump(dict(input_revision=fact, input_text='几点过去？',
                                  query_runs=[dict(query='周五会议'), dict(query='改期日期')])),
                payload=dump([event]), outcome=dump(outcome))


@pytest.mark.parametrize('mode', ['evaluate', 'reprocess'])
def test_readable_outcome_keeps_then_and_later_separate(review, mode):
    worker, requests = review
    task = task_at(worker)
    later = SimpleNamespace(occurred_at=datetime.fromtimestamp(task['created']+2, timezone.utc),
        subject_id='stone', output_kind='external_input', actor_kind='external', actor_object_id='OBJ-ALICE',
        text_raw='不是的，已改三点了。', state_delta={}, source_ids=('private-activity',),
        segment_id='private-segment', provenance={})
    worker.process.activity_ledger.list_experiences = lambda subject: [later,
        SimpleNamespace(**{**vars(later), 'actor_object_id':'OBJ-BOB','text_raw':'不要混入他人的话'})]
    materials = worker.materials('stone', task, reprocess=mode == 'reprocess')
    _, references = worker._ask_outcome(mode, 'stone', materials)
    req, = requests
    system, user = build_system(req), build_user(req)
    assert 'JSON Schema' in system and '【当时的交谈】' in user
    assert user.index('周五的会') < user.index('几点过去？') < user.index('周五会议') < user.index('改期日期')
    assert user.index('原定两点') < user.index('下午两点。') < user.index('被打断') < user.index('已改三点')
    assert '交谈对象 P1' in user and '提及 P2' in user and '说话人 P1' in user
    assert 'E1 依赖' in user and '送入回答模型　E1' in user
    assert '计划动作（执行未核实）' in user and '点头' in user
    assert not any(t in user for t in ['private-', 'OBJ-', '999ms', '不可显示', '不要混入', 'main_cognition'])
    assert references == {'E1':'private-memory'}
    assert {'private-delivery', 'private-origin', 'private-segment'} <= set(req.capability_refs)
    assert not worker._outcome_refs


@pytest.mark.parametrize('mode', ['evaluate', 'reprocess'])
def test_outcome_prioritizes_evidence_over_older_dialogue(review, mode):
    worker, requests = review
    materials = worker.materials('stone', task_at(worker), reprocess=mode == 'reprocess')
    turns = [dict(ago=f'{n}秒前', speaker='甲', delivery='收到的原话', text=f'第{n}句' + '会'*90 + '。')
             for n in range(24, 0, -1)]
    materials['scene']['dialogue'] = turns
    full, _ = worker.compact_materials(materials)
    with override_snapshot({'REFLECTION_CONTEXT_CHARS': 1300}):
        worker._ask_outcome(mode, 'stone', materials)
        request = requests[-1]
        packet = json.loads(request.input_text)
        n = len(packet['dialogue'])
        assert 0 < n < 24 and packet['dialogue_cut'] and '只保留了部分前文' in build_user(request)
        assert packet['dialogue'] == full['dialogue'][-n:]
        assert packet['events'] == full['events'] and packet['main_cognition'] == full['main_cognition']
        assert max(len(request.input_text), len(build_user(request))) <= 1300
        assert len(materials['scene']['dialogue']) == 24
        materials['scene']['dialogue'] = [dict(turns[-1], text='会'*1300)]
        worker._ask_outcome(mode, 'stone', materials)
        assert not json.loads(requests[-1].input_text)['dialogue']
        assert '原记录中有前文，本次没有能完整列出的句子。' in build_user(requests[-1])
        assert '只保留了部分前文' not in build_user(requests[-1])


def test_original_missing_or_changed_cannot_be_replaced_with_a_query(review):
    worker, requests = review
    task = task_at(worker)
    assert worker.materials('stone', dict(task, details=dump(
        dict(json.loads(task['details']), input_text='另外一轮')))) is None
    missing = worker.materials('stone', dict(task, details='{}'))
    worker._ask_outcome('evaluate', 'stone', missing)
    user = build_user(requests[-1])
    assert '未取得原话' in user and user.index('查询原时间') > user.index('【当时的检索】')
    assert '前文未能核实' in user and '输入时间未核实' in user
    worker.store.withdrawal_policy.refs['stone'] = {'private-origin'}
    assert worker.materials('stone', task) is None
