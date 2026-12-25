"""经验五档视图（L0–L4: 5000/2000/800/300/100）与分账长期字节预算自主取舍（P80-65.0）测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jshi.assembly import AssemblyContext, AssemblySpeaker, PersonExperienceSource, PersonalWorldSource
from jshi.core.param_overlay import override_snapshot
from jshi.core.withdrawal import apply_withdrawal
from jshi.longtermexperience.view import object_view_level, select_object_view
from jshi.models import ModelRequest, ModelResponse
from jshi.personalworld.port import InProcessPersonalWorld
from jshi.reflection import experience_budget, experience_updates as updates
from jshi.reflection.executor import ReflectionExecutor
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.reflection.thoughts import ExperienceBudgetThought
from jshi.situation import SituationStore
from jshi.subject import SubjectRepository


def _seed_entry(store, subject, scope, key, content, *, entry_id, source_id, at=100.0,
                version=1, revision=1, brief='', essence='', cues=()):
    person_ids = [key] if scope == 'person' else []
    place_ids = [key] if scope == 'place' else []
    refs = [{'source': 'reflection', 'source_id': source_id, 'evidence': [source_id],
             'support_roots': [source_id], 'fields': ['已接纳的自省'],
             'person_ids': person_ids, 'place_id': key if scope == 'place' else '',
             'occurred_at': at}]
    item = {
        'content': content,
        'source_refs': refs,
        'revision': revision,
        'person_ids': person_ids,
        'place_ids': place_ids,
        **({'brief': brief} if brief else {}),
        **({'essence': essence} if essence else {}),
        **({'cues': list(cues)} if cues else {}),
    }
    with store.connect() as db:
        db.execute(
            'INSERT INTO experience_versions VALUES(?,?,?,?,?,?,?,?,?,?)',
            (subject, scope, key, entry_id, version, content, 'active', at, None,
             json.dumps(item, ensure_ascii=False)),
        )
        db.execute(
            'INSERT INTO situation_experiences VALUES(?,?,?,?,?,?,?,?)',
            (subject, scope, key, content, revision,
             json.dumps(refs, ensure_ascii=False),
             json.dumps(person_ids, ensure_ascii=False),
             json.dumps(place_ids, ensure_ascii=False)),
        )


def _make_executor(tmp_path, responder, *, profiles=None):
    scene = SituationStore(tmp_path / 'subject.sqlite3')
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    store.situation = scene
    process = SimpleNamespace(situation=scene, profiles=profiles, vision=SimpleNamespace(field_organizer=True))
    calls = []

    class FakeModel:
        def generate(self, request: ModelRequest) -> ModelResponse:
            calls.append(request)
            payload = json.loads(request.input_text)
            return ModelResponse(text=json.dumps(responder(payload, request), ensure_ascii=False), model='fake-model')

    executor = ReflectionExecutor(process, SimpleNamespace(), store, FakeModel())
    return executor, store, scene, calls


def test_only_shorter_tiers_requested_and_no_padding_for_high_tiers(tmp_path):
    requested = []

    def respond(payload, request):
        requested.append((payload['limits'], request.output_schema))
        if set(payload['limits']) == {'l3', 'l4'}:
            assert request.output_schema == ExperienceBudgetThought.tier_schema(['l3', 'l4'])
            assert 'src-1' not in request.input_text and 'p-core' not in request.input_text
            return {
                'l3': '核心搭档林晨偏好先结论后细节，周三下午专注时段别打扰，改期先核对日期。',
                'l4': '先结论后细节；周三下午勿扰；改期核日期。',
                'reason': '原文约 400 字，仅压缩 l3/l4，更高档位由程序直用原文。',
            }
        raise AssertionError('unexpected limits: ' + str(payload['limits']))

    profiles = SimpleNamespace(get=lambda oid: SimpleNamespace(label='林晨', aliases=()) if oid == 'p-core' else None,
                               all=lambda: ())
    executor, store, _, calls = _make_executor(tmp_path, respond, profiles=profiles)

    # 极短单条（<100 字）：不触发 tier
    _seed_entry(store, 'stone', 'person', 'p-short', '打招呼喜欢简短。', entry_id='e-short', source_id='src-short')
    assert experience_budget.pending_view(store, 'stone') is None

    # 约 400 字：只请求 l3(300) 和 l4(100)，l0/l1/l2 直接沿用原文
    p1 = '林晨偏好先说结论再展开细节，不喜欢冗长的客套铺垫；涉及技术风险时请把最坏情况放在前面。' * 4
    p2 = '遇到临时改期时，林晨要求区分常规安排和本周例外，并且明确周三下午两点到五点尽量不要打扰。' * 4
    _seed_entry(store, 'stone', 'person', 'p-core', p1, entry_id='e-1', source_id='src-1', at=100.0)
    _seed_entry(store, 'stone', 'person', 'p-core', p2, entry_id='e-2', source_id='src-2', at=200.0)
    raw = p2 + '\n' + p1

    task = experience_budget.pending(store, 'stone')
    assert task == {'kind': 'tier', 'scope': 'person', 'key': 'p-core'}
    result = experience_budget.run(executor, 'stone', task)
    assert result['status'] == 'updated'
    assert result['requested_tiers'] == ['l3', 'l4']
    assert len(calls) == 1

    view = store.object_experience_view('stone', 'person', 'p-core')
    assert view is not None
    assert view['l0'] == raw and view['l1'] == raw and view['l2'] == raw
    assert view['l3'] == '核心搭档林晨偏好先结论后细节，周三下午专注时段别打扰，改期先核对日期。'
    assert view['l4'] == '先结论后细节；周三下午勿扰；改期核日期。'
    assert sorted(view['source_ids']) == ['src-1', 'src-2']
    assert experience_budget.pending_view(store, 'stone') is None


def test_five_tier_loading_across_budgets_from_100_to_5000(tmp_path):
    tiers = {
        'l0': '详' * 2600,
        'l1': '较' * 1200,
        'l2': '标' * 550,
        'l3': '简' * 220,
        'l4': '要' * 60,
    }
    raw = tiers['l0']

    def respond(payload, request):
        assert list(payload['limits']) == ['l1', 'l2', 'l3', 'l4']
        return {k: tiers[k] for k in ('l1', 'l2', 'l3', 'l4')} | {'reason': '长经验按五档压缩，l0 保留原文。'}

    executor, store, _, _ = _make_executor(tmp_path, respond)
    _seed_entry(store, 'stone', 'person', 'p-long', raw, entry_id='e-long', source_id='s-long', at=100.0)
    res = experience_budget.run(executor, 'stone', experience_budget.pending(store, 'stone'))
    assert res['requested_tiers'] == ['l1', 'l2', 'l3', 'l4']

    view = store.object_experience_view('stone', 'person', 'p-long')
    assert view['l0'] == raw

    assert [object_view_level(b) for b in (5000, 2000, 800, 400, 200)] == ['L0', 'L1', 'L2', 'L3', 'L4']

    source = PersonExperienceSource(None, reflection_store=store)
    speaker = AssemblySpeaker('p-long', '老友', status='confirmed')
    for grade, expected_key in ((5000, 'l0'), (2000, 'l1'), (800, 'l2'), (400, 'l3'), (200, 'l4')):
        ctx = AssemblyContext('stone', '聊聊老友', speaker=speaker, portrait_budget_chars=grade)
        frags = source.load(ctx).fragments
        assert [f.content for f in frags] == [tiers[expected_key]]
        assert frags[0].variant == 'reviewed_view'

    # 选 L0 但剩余空间不足时平滑降档
    picked, alts = select_object_view(view, 'L0', 600)
    assert picked == tiers['l2']
    assert tiers['l3'] in alts and tiers['l4'] in alts


def test_default_megabyte_budgets_do_not_trigger_and_byte_budget_retires_or_skips_short(tmp_path):
    executor, store, _, _ = _make_executor(tmp_path, lambda *a: pytest.fail('默认 MB 预算不应触发'))
    _seed_entry(store, 'stone', 'person', 'p1', '甲的相处经验。' * 20, entry_id='e1', source_id='s1', at=300.0)
    _seed_entry(store, 'stone', 'person', 'p2', '乙的相处经验。' * 20, entry_id='e2', source_id='s2', at=200.0)
    status = store.experience_budget_status('stone')
    assert status['person']['budget_bytes'] == 10 * 1024 * 1024
    assert status['place']['budget_bytes'] == 5 * 1024 * 1024
    assert status['self']['budget_bytes'] == 2 * 1024 * 1024
    assert status['person']['max_objects'] == 0
    assert status['place']['max_objects'] == 0
    assert not status['person']['over_budget']

    # 临时调小字节预算（max_objects 仍为 0，不按人头硬卡）
    with override_snapshot({
        'EXPERIENCE_PERSON_BUDGET_BYTES': 900,
        'EXPERIENCE_PERSON_MAX_OBJECTS': 0,
    }):
        _run_byte_budget_triage(tmp_path / 'triage')


def _run_byte_budget_triage(tmp_path):
    def respond(payload, request):
        assert payload['stage'] == 'budget'
        assert payload['预算情况']['对象数上限'] == '不限'
        assert request.output_schema == ExperienceBudgetThought.budget_schema(payload)
        assert request.output_schema['additionalProperties'] is False
        by_name = {c['名称']: c['id'] for c in payload['候选列表']}
        return {
            'decisions': [
                {'id': by_name['核心搭档'], 'action': 'keep', 'reason': '核心对象保留。'},
                {'id': by_name['普通同事'], 'action': 'compress_l4', 'reason': '压到 100 字档。'},
                # 邻居只有 40 字左右，即使模型误选 compress_l4 也应被程序跳过不清空视图
                {'id': by_name['邻居'], 'action': 'compress_l4', 'reason': '尝试压缩但原长已够短。'},
                {'id': by_name['路人甲'], 'action': 'retire', 'reason': '仅寒暄一次，退场释放字节。'},
            ]
        }

    names = {'p1': '核心搭档', 'p2': '普通同事', 'p3': '邻居', 'p4': '路人甲'}
    profiles = SimpleNamespace(
        get=lambda oid: SimpleNamespace(label=names[oid], aliases=()) if oid in names else None,
        all=lambda: (),
    )
    executor, store, _, calls = _make_executor(tmp_path, respond, profiles=profiles)

    _seed_entry(store, 'stone', 'person', 'p1', '核心搭档偏好先结论后细节，涉及发布需二次确认。' * 4,
                entry_id='e1', source_id='s1', at=400.0)
    _seed_entry(store, 'stone', 'person', 'p2', '普通同事习惯每周五用文字汇总进度并提前说明接口变更。' * 8,
                entry_id='e2', source_id='s2', at=300.0)
    _seed_entry(store, 'stone', 'person', 'p3', '楼下邻居王阿姨偶尔提醒快递到了，打招呼道谢即可。',
                entry_id='e3', source_id='s3', at=200.0)
    _seed_entry(store, 'stone', 'person', 'p4', '电梯路人在上周二早高峰顺口问过一次天气，无姓名联系方式。' * 3,
                entry_id='e4', source_id='s4', at=100.0)
    _seed_entry(store, 'stone', 'place', 'room-a', '工坊北侧窗户采光好。',
                entry_id='pl1', source_id='spl1', at=100.0)

    # 预置 p2 的新鲜视图，验证 compress_l4 立即把 l0..l3 收敛到 l4
    with store.connect() as db:
        entries_p2 = experience_budget.active_entries(store, db, 'stone', 'person', 'p2')
        fp_p2 = experience_budget.active_fingerprint(entries_p2)
        raw_p2 = experience_budget._raw_text(entries_p2)
        db.execute(
            'INSERT INTO experience_views VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('stone', 'person', 'p2', raw_p2, raw_p2, raw_p2, '周五文字汇总，接口变动提前说明。',
             '周五汇总；接口提前说。', 0, fp_p2, '["s2"]', 1, 300.0, 0.0),
        )

    task = experience_budget.pending_budget(store, 'stone')
    assert task == {'kind': 'budget', 'scope': 'person', 'key': 'person'}
    result = experience_budget.run(executor, 'stone', task)
    assert result['status'] == 'applied'
    assert result['retired'] == ['p4']
    # p3 原长不足 100 字，不应出现在 compressed 中也不应被写入空视图
    assert result['compressed'] == [{'key': 'p2', 'max_chars': 100}]
    assert len(calls) == 1

    assert not store.situation_experiences('stone', 'person', 'p4')
    assert store.situation_experiences('stone', 'place', 'room-a')
    with store.connect() as db:
        assert db.execute(
            "SELECT count(*) FROM experience_views WHERE subject='stone' AND scope='person' AND scope_key='p3'"
        ).fetchone()[0] == 0
        p2_view = db.execute(
            "SELECT l0, l4, max_chars FROM experience_views WHERE subject='stone' AND scope='person' AND scope_key='p2'"
        ).fetchone()
        assert p2_view[0] == '周五汇总；接口提前说。' and p2_view[1] == '周五汇总；接口提前说。' and p2_view[2] == 100
        assert db.execute(
            "SELECT count(*) FROM experience_retired WHERE subject='stone' AND scope='person' AND scope_key='p4'"
        ).fetchone()[0] == 1

    # 重启不复活；新互动 commit 自动清理退场记录
    reopened = ReflectionMemoryStore(store.path)
    assert not reopened.situation_experiences('stone', 'person', 'p4')
    updates.commit(
        reopened, ('stone', 'person', 'p4'), 0, 1,
        [{
            'op': 'add', 'target': '', 'effect': 'none', 'content': '后来重新合作并建立了固定联系。',
            'source_refs': [{'fields': ['相处'], 'support_roots': ['new-src'], 'evidence': ['new-src']}],
            'at': 500.0, 'person_ids': ['p4'], 'place_ids': [],
        }],
    )
    with reopened.connect() as db:
        assert db.execute(
            "SELECT count(*) FROM experience_retired WHERE subject='stone' AND scope='person' AND scope_key='p4'"
        ).fetchone()[0] == 0


def test_self_view_withdrawal_and_byte_budget_retire(tmp_path):
    def respond_tier(payload, request):
        assert set(payload['limits']) == {'l4'}
        return {
            'l4': '改期核日期；漏答先补答。',
            'reason': '两条合计 120-299 字，仅压要点档 l4。',
        }

    executor, store, _, _ = _make_executor(tmp_path, respond_tier)
    _seed_entry(store, 'stone', 'self', 'stone', '遇到临时改期时先核对原定日期与是否仅限本次例外，不直接套用长期规律。' * 2,
                entry_id='s-1', source_id='src-s1', at=100.0, cues=['改期', '推迟'])
    _seed_entry(store, 'stone', 'self', 'stone', '当对方指出我漏答原问题时，先核对并完整回答原问题本身，再表达歉意。' * 2,
                entry_id='s-2', source_id='src-s2', at=120.0, cues=['漏答', '没回答'])

    experience_budget.run(executor, 'stone', experience_budget.pending(store, 'stone'))

    world = InProcessPersonalWorld(SubjectRepository(tmp_path / 'subject.sqlite3'), reflection_store=store)
    personal = PersonalWorldSource(world)
    assert not [f for f in personal.load(AssemblyContext('stone', '今天天气真好')).fragments
                if f.variant == 'personal_experience']
    ctx = AssemblyContext('stone', '上次改期你漏答了我的问题', portrait_budget_chars=200)
    picked = [f for f in personal.load(ctx).fragments if f.variant == 'personal_experience']
    assert [p.content for p in picked] == ['改期核日期；漏答先补答。']

    apply_withdrawal(tmp_path, 'stone', 'experience', 's-1', 'derived')
    assert store.object_experience_view('stone', 'self', 'stone') is None

    # 验证 self 字节预算触发且拒绝无释放决策
    with override_snapshot({'EXPERIENCE_SELF_BUDGET_BYTES': 300}):
        mode = {'reject': True}

        def respond_budget(payload, request):
            if mode['reject']:
                return {'decisions': [{'id': 'O1', 'action': 'keep', 'reason': '不想删。'}]}
            minor = next(c['id'] for c in payload['候选列表'] if '次要观察' in c['要点'])
            return {'decisions': [{'id': minor, 'action': 'retire', 'reason': '过于琐碎，腾出空间。'}]}

        exec2, store2, _, _ = _make_executor(tmp_path / 'b', respond_budget)
        _seed_entry(store2, 'stone', 'self', 'stone', '关键原则：涉及隐私必须先确认授权再透露。' * 4,
                    entry_id='k1', source_id='src1', at=200.0)
        _seed_entry(store2, 'stone', 'self', 'stone', '次要观察：早晚寒暄时语气可以稍微轻快一点。' * 4,
                    entry_id='k2', source_id='src2', at=100.0)
        bt = experience_budget.pending_budget(store2, 'stone')
        assert bt == {'kind': 'budget', 'scope': 'self', 'key': 'self'}
        with pytest.raises(Exception):
            experience_budget.run(exec2, 'stone', bt)
        mode['reject'] = False
        res = experience_budget.run(exec2, 'stone', bt)
        assert res['retired'] == ['k2']
        assert [r['entry_id'] for r in store2.situation_experiences('stone', 'self', 'stone')] == ['k1']


def test_tier_word_count_review_locks_passing_tiers_and_retries_twice_then_fails(tmp_path):
    seen_payloads = []
    mode = {'always_over': False}

    def respond(payload, request):
        seen_payloads.append(payload)
        if mode['always_over'] or len(seen_payloads) == 1:
            out = {'reason': '首次输出。'}
            if 'l3' in payload['limits']:
                out['l3'] = '达标要点：周三下午不打扰。'
            if 'l4' in payload['limits']:
                out['l4'] = '超' * 120
            return out
        return {'l4': '核心边界：先说结论，周三下午勿打扰。', 'reason': '按字数复核精简完成。'}

    executor, store, _, _ = _make_executor(tmp_path, respond)
    _seed_entry(store, 'stone', 'person', 'p-retry', '林晨偏好先结论后细节，周三下午勿打扰。' * 16,
                entry_id='e-r1', source_id='s-r1', at=100.0)
    task = experience_budget.pending_view(store, 'stone')
    res = experience_budget.run(executor, 'stone', task)
    assert res['status'] == 'updated'
    assert len(seen_payloads) == 2
    assert 'l3' in seen_payloads[0]['limits'] and 'l4' in seen_payloads[0]['limits']
    assert seen_payloads[1]['limits'] == {'l4': 100}
    assert '字数复核' in seen_payloads[1] and 'l4 实际 120 字' in seen_payloads[1]['字数复核']
    view = store.object_experience_view('stone', 'person', 'p-retry')
    assert view['l3'] == '达标要点：周三下午不打扰。'
    assert view['l4'] == '核心边界：先说结论，周三下午勿打扰。'

    mode['always_over'] = True
    seen_payloads.clear()
    _seed_entry(store, 'stone', 'person', 'p-retry2', '林晨偏好先结论后细节，周三下午勿打扰。' * 16,
                entry_id='e-r2', source_id='s-r2', at=200.0)
    with pytest.raises(Exception, match='超过上限'):
        experience_budget.run(executor, 'stone', {'kind': 'tier', 'scope': 'person', 'key': 'p-retry2'})
    assert len(seen_payloads) == 3
    assert seen_payloads[1]['limits'] == {'l4': 100}
    assert seen_payloads[2]['limits'] == {'l4': 100}
    assert '活跃经验' in seen_payloads[1]
    assert '至少删减' in seen_payloads[1]['字数复核']
    assert '直接精简「上一稿」' in seen_payloads[1]['字数复核']
    assert '活跃经验' not in seen_payloads[2]
    assert '至少删减' in seen_payloads[2]['字数复核']
    assert '只保留核心边界与例外' in seen_payloads[2]['字数复核']


def test_pending_prioritizes_budget_compression_before_reentering_budget_and_pauses_on_stall(tmp_path):
    calls = []

    def respond(payload, request):
        calls.append(payload['stage'])
        if payload['stage'] == 'budget':
            return {
                'decisions': [
                    {'id': 'O1', 'action': 'compress_l3', 'reason': '压到 300 字档。'},
                ]
            }
        out = {'reason': '执行压缩。'}
        for tier, cap in payload['limits'].items():
            out[tier] = '精简边界：保留核心原则。'[:cap]
        return out

    executor, store, _, _ = _make_executor(tmp_path, respond)
    # 制造 ~1440B > 1022B 且无新鲜视图，复现旧版 budget 死循环条件
    _seed_entry(store, 'stone', 'person', 'p-big', '核心协作边界：涉及合并与修改先核实证据并确认。' * 24,
                entry_id='e-b1', source_id='s-b1', at=100.0)
    with override_snapshot({'EXPERIENCE_PERSON_BUDGET_BYTES': 1022, 'EXPERIENCE_PERSON_MAX_OBJECTS': 0}):
        t1 = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
        assert t1 == {'kind': 'budget', 'scope': 'person', 'key': 'person'}
        r1 = executor._execute_experience_budget('stone', t1, 100.0)
        assert r1['status'] == 'applied' and r1['pending_compression'] is True

        # 下一拍必须优先进入 tier（budget_driven=True），绝不能重复进 budget
        t2 = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
        assert t2 == {'kind': 'tier', 'scope': 'person', 'key': 'p-big', 'budget_driven': True}
        executor._execute_experience_budget('stone', t2, 101.0)
        assert calls == ['budget', 'tier']

        # 压缩后已降至预算以内，pending 返回 None
        assert experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls) is None

    # 验证无进展暂停：当对象仍超预算但预算决策未产生实际释放或新压缩（例如状态指纹未变时跳过）
    with override_snapshot({'EXPERIENCE_PERSON_BUDGET_BYTES': 256, 'EXPERIENCE_PERSON_MAX_OBJECTS': 0}):
        # 验证无进展暂停：当对象仍超预算且状态指纹未变时跳过
        _seed_entry(store, 'stone', 'person', 'p-stall', '待核对的较长人物约定。' * 15, entry_id='e-st', source_id='s-st', at=190.0)
        usage = experience_budget.scope_usage(store, 'stone', 'person')
        assert usage['over_budget'] is True
        fp = experience_budget.scope_state_fingerprint(usage)
        executor._experience_budget_stalls[('stone', 'person')] = {'state_fp': fp, 'reason': 'stale', 'at': 200.0}
        assert experience_budget.pending_budget(store, 'stone', stalls=executor._experience_budget_stalls) is None
        # 一旦出现新经验改变了状态指纹，自动解除暂停恢复调度
        _seed_entry(store, 'stone', 'person', 'p-new', '新增一条约定。', entry_id='e-new', source_id='s-new', at=300.0)
        assert experience_budget.pending_budget(store, 'stone', stalls=executor._experience_budget_stalls) == {
            'kind': 'budget', 'scope': 'person', 'key': 'person',
        }


def test_budget_retire_skips_stale_object_when_new_experience_arrives_mid_decision(tmp_path):
    store_holder = {}

    def respond(payload, request):
        # 模拟模型思考期间，前台刚刚与 p-target 形成了新约定
        _seed_entry(
            store_holder['store'], 'stone', 'person', 'p-target',
            '刚刚新形成的重要约定：下周三前核对报价。',
            entry_id='e-fresh', source_id='s-fresh', at=500.0, revision=2,
        )
        target_id = next(c['id'] for c in payload['候选列表'] if c['名称'] == 'p-target')
        return {'decisions': [{'id': target_id, 'action': 'retire', 'reason': '基于旧快照决定淘汰。'}]}

    executor, store, _, _ = _make_executor(tmp_path, respond)
    store_holder['store'] = store
    _seed_entry(store, 'stone', 'person', 'p-target', '早期一次性招呼记录。' * 10,
                entry_id='e-old', source_id='s-old', at=100.0, revision=1)
    with override_snapshot({'EXPERIENCE_PERSON_BUDGET_BYTES': 256, 'EXPERIENCE_PERSON_MAX_OBJECTS': 0}):
        res = experience_budget.run(executor, 'stone', {'kind': 'budget', 'scope': 'person', 'key': 'person'})
    assert res['status'] == 'stale'
    assert res['retired'] == []
    assert res['stale_skipped'] == ['p-target']
    assert res['made_progress'] is False
    # 新旧经验都未被误删，也没有写入 experience_retired
    remaining = store.situation_experiences('stone', 'person', 'p-target')
    assert any('下周三前核对报价' in r['content'] for r in remaining)
    with store.connect() as db:
        assert db.execute(
            "SELECT count(*) FROM experience_retired WHERE subject='stone' AND scope='person' AND scope_key='p-target'"
        ).fetchone()[0] == 0


def test_select_candidates_balances_three_buckets_and_random_sampling():
    import random
    objects = []
    for i in range(1, 13):
        # 对象 1..11 更新较新但占用很小；对象 12 最老、最久未用，但占用最大
        is_old_big = (i == 12)
        objects.append({
            'key': f'p-{i}',
            'bytes': 9999 if is_old_big else 100 + i,
            'chars': 3333 if is_old_big else 40,
            'entry_count': 1,
            'updated_at': 10.0 if is_old_big else 1000.0 + i,
            'last_used_at': 0.0 if is_old_big else 500.0 + i,
            'summary': f's{i}',
            'fingerprint': f'fp{i}',
        })
    picked = experience_budget._select_candidates(objects, 10, rng=random.Random(42))
    keys = [x['key'] for x in picked]
    assert len(keys) == 10 and len(set(keys)) == 10
    assert 'p-12' in keys
    assert 'p-11' in keys  # 最近更新桶首位入选


def test_self_budget_distinguishes_o0_view_compression_and_entry_retire(tmp_path):
    seen_schemas = []
    seen_payloads = []
    mode = {'bad': True}

    def respond(payload, request):
        seen_payloads.append(payload)
        seen_schemas.append(request.output_schema)
        if mode['bad']:
            # 违规对单条 O1 选 compress_l3，必须被拒绝
            return {'decisions': [{'id': 'O1', 'action': 'compress_l3', 'reason': '错误尝试压单条。'}]}
        return {'decisions': [{'id': 'O0', 'action': 'compress_l3', 'reason': '保留全部核心原则，整体压到 300 字档。'}]}

    executor, store, _, _ = _make_executor(tmp_path, respond)
    _seed_entry(store, 'stone', 'self', 'stone', '原则一：涉及身份辨认不凭外观直接定名，待本人确认。' * 8,
                entry_id='s1', source_id='src1', at=200.0)
    _seed_entry(store, 'stone', 'self', 'stone', '原则二：涉及时间约定区分长期规则与临时例外。' * 8,
                entry_id='s2', source_id='src2', at=150.0)
    with override_snapshot({'EXPERIENCE_SELF_BUDGET_BYTES': 500}):
        task = experience_budget.pending_budget(store, 'stone')
        assert task == {'kind': 'budget', 'scope': 'self', 'key': 'self'}
        with pytest.raises(Exception, match='O0'):
            experience_budget.run(executor, 'stone', task)
        cands = seen_payloads[0]['候选列表']
        o0 = next(c for c in cands if c['id'] == 'O0')
        o1 = next(c for c in cands if c['id'] == 'O1')
        assert o0['类型'] == '整体视图' and 'compress_l3' in o0['可用动作'] and 'retire' not in o0['可用动作']
        assert o1['类型'] == '单条经验' and o1['可用动作'] == ['keep', 'retire']
        enum_vals = seen_schemas[0]['properties']['decisions']['items']['properties']['action']['enum']
        assert 'keep' in enum_vals and 'retire' in enum_vals and 'compress_l3' in enum_vals

        mode['bad'] = False
        res = experience_budget.run(executor, 'stone', task)
        assert res['status'] == 'applied'
        assert res['compressed'] == [{'key': 'stone', 'max_chars': 300}]
        assert res['pending_compression'] is True
        next_task = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
        assert next_task == {'kind': 'tier', 'scope': 'self', 'key': 'stone', 'budget_driven': True}


def test_failed_compression_never_triggers_rebudget_retire_and_recovers_on_new_entry(tmp_path):
    budget_calls = []

    def respond(payload, request):
        if payload['stage'] == 'budget':
            budget_calls.append(payload)
            return {'decisions': [{'id': 'O1', 'action': 'compress_l4', 'reason': '压到 100 字档。'}]}
        raise RuntimeError('simulated compression outage')

    executor, store, _, _ = _make_executor(tmp_path, respond)
    _seed_entry(store, 'stone', 'person', 'p-core', '关键协作经验：遇到分歧基于事实保留判断并给出验证方案。' * 24,
                entry_id='e-c1', source_id='s-c1', at=100.0)
    with override_snapshot({'EXPERIENCE_PERSON_BUDGET_BYTES': 1022, 'EXPERIENCE_PERSON_MAX_OBJECTS': 0}):
        # 1) 初始预算决策下达 compress_l4
        t1 = experience_budget.pending(store, 'stone', failures=executor._experience_budget_failures,
                                       now=100.0, stalls=executor._experience_budget_stalls)
        assert t1 == {'kind': 'budget', 'scope': 'person', 'key': 'person'}
        r1 = executor._execute_experience_budget('stone', t1, 100.0)
        assert r1['pending_compression'] is True

        # 2) 刚决定压缩 -> 优先执行 tier
        t2 = experience_budget.pending(store, 'stone', failures=executor._experience_budget_failures,
                                       now=101.0, stalls=executor._experience_budget_stalls)
        assert t2 == {'kind': 'tier', 'scope': 'person', 'key': 'p-core', 'budget_driven': True}

        # 3) 模拟压缩失败 1 次进入等待重试 -> 绝不重新进入 budget 淘汰
        experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', t2, 101.0, 60.0)
        assert experience_budget.pending(store, 'stone', failures=executor._experience_budget_failures,
                                         now=110.0, stalls=executor._experience_budget_stalls) is None

        # 4) 连续失败 3 次达上限 -> 仍不重进 budget 淘汰该对象
        experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', t2, 170.0, 60.0)
        experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', t2, 240.0, 60.0)
        assert experience_budget.pending(store, 'stone', failures=executor._experience_budget_failures,
                                         now=500.0, stalls=executor._experience_budget_stalls) is None
        assert len(budget_calls) == 1
        assert len(store.situation_experiences('stone', 'person', 'p-core')) == 1

        # 5) 随后该对象新增一条经验 -> 指纹变化自动解除旧失败退避，立即重走 tier 而非 budget
        _seed_entry(store, 'stone', 'person', 'p-core', '新补充：周五前对齐测试结果。',
                    entry_id='e-c2', source_id='s-c2', at=600.0, revision=2)
        t_after = experience_budget.pending(store, 'stone', failures=executor._experience_budget_failures,
                                            now=600.0, stalls=executor._experience_budget_stalls)
        assert t_after == {'kind': 'tier', 'scope': 'person', 'key': 'p-core', 'budget_driven': True}
        assert len(budget_calls) == 1


def test_self_budget_o0_and_entry_retire_order_independent(tmp_path):
    results = []
    for idx, reverse in enumerate((False, True)):
        sub = tmp_path / f'case_{idx}'

        def respond(payload, request, _reverse=reverse):
            minor = next(c['id'] for c in payload['候选列表'] if c['id'] != 'O0' and '次要风格' in c['要点'])
            decs = [
                {'id': 'O0', 'action': 'compress_l3', 'reason': '保留核心原则并压到 300 字档。'},
                {'id': minor, 'action': 'retire', 'reason': '淘汰次要风格观察。'},
            ]
            if _reverse:
                decs.reverse()
            return {'decisions': decs}

        executor, store, _, _ = _make_executor(sub, respond)
        _seed_entry(store, 'stone', 'self', 'stone', '核心原则：涉及身份辨认须先核对本人确认，不凭外观定名。' * 8,
                    entry_id='core-1', source_id='sc1', at=300.0)
        _seed_entry(store, 'stone', 'self', 'stone', '核心原则：涉及时间约定须区分长期规律与临时例外。' * 8,
                    entry_id='core-2', source_id='sc2', at=200.0)
        _seed_entry(store, 'stone', 'self', 'stone', '次要风格：寒暄语气可略轻快。' * 4,
                    entry_id='minor-1', source_id='sm1', at=100.0, brief='次要风格观察')
        with override_snapshot({'EXPERIENCE_SELF_BUDGET_BYTES': 500}):
            task = experience_budget.pending_budget(store, 'stone')
            res = executor._execute_experience_budget('stone', task, 100.0)
            nxt = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
            remaining_ids = sorted(r['entry_id'] for r in store.situation_experiences('stone', 'self', 'stone'))
            results.append((res['retired'], res['compressed'], res['stale_skipped'], nxt, remaining_ids))
    assert results[0] == results[1]
    assert results[0][0] == ['minor-1']
    assert results[0][1] == [{'key': 'stone', 'max_chars': 300}]
    assert results[0][2] == []
    assert results[0][3] == {'kind': 'tier', 'scope': 'self', 'key': 'stone', 'budget_driven': True}
    assert results[0][4] == ['core-1', 'core-2']


def test_stale_budget_does_not_stall_future_scheduling(tmp_path):
    store_holder = {}

    def respond(payload, request):
        # 270B 决定淘汰期间插入一条新经验，总字节升至 >270B（仍 > 256B 预算）
        _seed_entry(store_holder['store'], 'stone', 'person', 'p-race', '新增重要约定。',
                    entry_id='e-race-new', source_id='s-race-new', at=200.0, revision=2)
        target_id = payload['候选列表'][0]['id']
        return {'decisions': [{'id': target_id, 'action': 'retire', 'reason': '旧快照淘汰决定。'}]}

    executor, store, _, _ = _make_executor(tmp_path, respond)
    store_holder['store'] = store
    _seed_entry(store, 'stone', 'person', 'p-race', '旧' * 90, entry_id='e-race-old', source_id='s-race-old', at=100.0)
    with override_snapshot({'EXPERIENCE_PERSON_BUDGET_BYTES': 256, 'EXPERIENCE_PERSON_MAX_OBJECTS': 0}):
        task = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
        assert task == {'kind': 'budget', 'scope': 'person', 'key': 'person'}
        res = executor._execute_experience_budget('stone', task, 100.0)
        assert res['status'] == 'stale'
        assert res['retired'] == []
        # 绝不能因并发失效写入 stalls 暂停，下一次空闲必须能重新调度判断新材料
        assert ('stone', 'person') not in executor._experience_budget_stalls
        nxt = experience_budget.pending(store, 'stone', stalls=executor._experience_budget_stalls)
        assert nxt == {'kind': 'budget', 'scope': 'person', 'key': 'person'}


def test_unresolved_compression_pauses_same_scope_byte_budget_for_person_and_self_while_allowing_other_scopes(tmp_path):
    def respond(payload, request):
        if payload['stage'] == 'budget':
            if payload['预算情况']['范围'] == '人物经验':
                by_name = {c['名称']: c['id'] for c in payload['候选列表']}
                return {'decisions': [
                    {'id': by_name['p-lux'], 'action': 'compress_l3', 'reason': '压到 300 字档。'},
                ]}
            if payload['预算情况']['范围'] == '匠石自身经验':
                return {'decisions': [{'id': 'O0', 'action': 'compress_l3', 'reason': '压到 300 字档。'}]}
            return {'decisions': [{'id': payload['候选列表'][0]['id'], 'action': 'retire', 'reason': '清理地点。'}]}
        raise RuntimeError('transient outage')

    executor, store, profiles, _ = _make_executor(tmp_path, respond)
    # 1) 人物：1730B > 1152B（未退王阿姨），核心搭档待压 300 字期间绝不能因估算 1242 > 1152 而淘汰周明/王阿姨
    _seed_entry(store, 'stone', 'person', 'p-lux', '核' * 462, entry_id='e-lux', source_id='s-lux', at=300.0)
    _seed_entry(store, 'stone', 'person', 'p-zm', '周' * 67, entry_id='e-zm', source_id='s-zm', at=200.0)
    _seed_entry(store, 'stone', 'person', 'p-wy', '王' * 47, entry_id='e-wy', source_id='s-wy', at=100.0)
    # 2) 自身：唯一 1 条 1500B > 810B，待压期间绝不能因失败而淘汰唯一条目
    _seed_entry(store, 'stone', 'self', 'stone', '自' * 500, entry_id='e-self', source_id='s-self', at=150.0)
    # 3) 地点：仍应独立正常进入 budget
    _seed_entry(store, 'stone', 'place', 'pl-1', '地' * 200, entry_id='e-pl', source_id='s-pl', at=120.0)

    with override_snapshot({
        'EXPERIENCE_PERSON_BUDGET_BYTES': 1152,
        'EXPERIENCE_PERSON_MAX_OBJECTS': 0,
        'EXPERIENCE_SELF_BUDGET_BYTES': 810,
        'EXPERIENCE_PLACE_BUDGET_BYTES': 300,
        'EXPERIENCE_PLACE_MAX_OBJECTS': 0,
    }):
        # person 决定 compress_l3 后模拟失败 1、2、3 次
        t_p = experience_budget.pending_budget(store, 'stone', now=10.0)
        assert t_p == {'kind': 'budget', 'scope': 'person', 'key': 'person'}
        executor._execute_experience_budget('stone', t_p, 10.0)
        t_p_tier = experience_budget.pending_budget_compression(store, 'stone', scope='person', now=11.0)
        assert t_p_tier['key'] == 'p-lux'
        for step_now in (11.0, 20.0, 40.0):
            experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', t_p_tier, step_now, base_interval=5.0)
        # self 决定 O0 compress_l3 后模拟失败 3 次（先验证不受影响的 place 可调度，再验证 self）
        assert experience_budget.pending_budget(
            store, 'stone', failures=executor._experience_budget_failures, now=50.0
        ) == {'kind': 'budget', 'scope': 'place', 'key': 'place'}
        t_s = {'kind': 'budget', 'scope': 'self', 'key': 'self'}
        executor._execute_experience_budget('stone', t_s, 50.0)
        t_s_tier = experience_budget.pending_budget_compression(store, 'stone', scope='self', now=51.0)
        for step_now in (51.0, 60.0, 80.0):
            experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', t_s_tier, step_now, base_interval=5.0)

        # person 与 self 均暂停字节淘汰，直接轮到不受影响的 place
        next_budget = experience_budget.pending_budget(store, 'stone', failures=executor._experience_budget_failures, now=500.0)
        assert next_budget == {'kind': 'budget', 'scope': 'place', 'key': 'place'}
        assert len(store.situation_experiences('stone', 'person', 'p-zm')) == 1
        assert len(store.situation_experiences('stone', 'person', 'p-wy')) == 1
        assert len(store.situation_experiences('stone', 'self', 'stone')) == 1
        # 直接调 _run_budget('person') 或 ('self') 也同样拒绝淘汰
        direct_p = experience_budget.run(executor, 'stone', {'kind': 'budget', 'scope': 'person', 'key': 'person'})
        assert direct_p['status'] == 'pending_compression' and direct_p['retired'] == []
        direct_s = experience_budget.run(executor, 'stone', {'kind': 'budget', 'scope': 'self', 'key': 'self'})
        assert direct_s['status'] == 'pending_compression' and direct_s['retired'] == []


def test_new_experience_version_resets_tier_failure_count_to_full_retries(tmp_path):
    executor, store, _, _ = _make_executor(tmp_path, lambda *a: (_ for _ in ()).throw(RuntimeError('boom')))
    _seed_entry(store, 'stone', 'person', 'p-ver', '旧' * 200, entry_id='e-v1', source_id='s-v1', at=100.0)
    with store.connect() as db:
        db.execute(
            """INSERT INTO experience_views(
                subject, scope, scope_key, l0, l1, l2, l3, l4, max_chars,
                source_fingerprint, source_ids, entry_count, updated_at, last_used_at
            ) VALUES('stone','person','p-ver','','','','','',100,'','[]',1,100.0,0.0)"""
        )
    task = {'kind': 'tier', 'scope': 'person', 'key': 'p-ver', 'budget_driven': True}
    key = ('stone', 'tier', 'person', 'p-ver')
    # 旧版本连续失败 3 次达上限
    for ts in (10.0, 20.0, 40.0):
        experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', task, ts, base_interval=5.0)
    assert executor._experience_budget_failures[key][0] == 3
    assert experience_budget.pending_budget_compression(
        store, 'stone', scope='person', failures=executor._experience_budget_failures, now=500.0
    ) is None

    # 加入新经验后指纹变化 -> 立即获得重试机会；新版本第 1 次失败后 count 必须重置为 1 而非 4
    _seed_entry(store, 'stone', 'person', 'p-ver', '新补充内容。', entry_id='e-v2', source_id='s-v2', at=200.0, revision=2)
    assert experience_budget.pending_budget_compression(
        store, 'stone', scope='person', failures=executor._experience_budget_failures, now=500.0
    ) == task
    experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', task, 500.0, base_interval=5.0)
    assert executor._experience_budget_failures[key][0] == 1
    assert executor._experience_budget_failures[key][1] == 505.0
    # 退避到期后仍可继续重试第 2、3 次
    assert experience_budget.pending_budget_compression(
        store, 'stone', scope='person', failures=executor._experience_budget_failures, now=506.0
    ) == task
    experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', task, 506.0, base_interval=5.0)
    assert executor._experience_budget_failures[key][0] == 2
    assert experience_budget.pending_budget_compression(
        store, 'stone', scope='person', failures=executor._experience_budget_failures, now=600.0
    ) == task
    experience_budget.record_failure(executor._experience_budget_failures, store, 'stone', task, 600.0, base_interval=5.0)
    assert executor._experience_budget_failures[key][0] == 3
    assert experience_budget.pending_budget_compression(
        store, 'stone', scope='person', failures=executor._experience_budget_failures, now=900.0
    ) is None
