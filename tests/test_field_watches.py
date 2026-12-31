"""Tests for the generic field_watches (留心 / 待续条件触发) lifecycle."""
import asyncio
from types import SimpleNamespace
from time import time

from jshi.situation import field_journal as journal, field_watches as watches
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import EVENTS, PLACE
from jshi.situation.store import SituationStore
from jshi.voice.situation import optional_updates


def _read_snapshot(store, subject='stone', session='sess-1'):
    with store._transaction() as db:
        return journal.snapshot(db, subject, session)


def test_late_visual_retries_cannot_advance_a_more_recent_watch(tmp_path):
    store = SituationStore(tmp_path / 'delayed.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        watches.apply_actions(db, 'stone', 's', [
            {'操作': '新增', '要做的事': '等转向后确认房间', '触发条件': '镜头转向',
             '关注信号': ['视觉', '对话']},
        ], now=100)
        watches.apply_actions(db, 'stone', 's', [
            {'操作': '更新', '编号': 'W1', '进展': '已见客厅，等转向另一边'},
        ], now=160)

    calls = []

    def ask(prompt, *, material, response_schema):
        calls.append(set(material['当前留心事项']))
        return {'评估': [{'编号': k, '状态': '继续留心', '进展': '', '原因': ''} for k in calls[-1]]}

    def evaluate(captured, *, extra=None, meta=None):
        batch = {'E1': {'source': '人物', 'text': '人物仍在画面中', 'captured': captured}}
        if extra:
            batch['E2'] = extra
        watches.evaluate_watches(store, 'stone', 's', ask, batch=batch, metas={'E1': meta or {}},
                                 field_summary={}, now=170)

    evaluate(105)
    assert not calls
    evaluate(160)
    evaluate(105, extra={'source': '快看', 'text': '背景出现窗帘', 'captured': 161})
    evaluate(105, extra={'source': '交谈陈述', 'text': '刚才说错了', 'captured': 110})
    evaluate(105, meta={'visual_recheck': {'old': '窗帘'}})
    assert calls == [{'W1'}] * 4

    with store._transaction(write=True) as db:
        watches.apply_actions(db, 'stone', 's', [
            {'操作': '新增', '要做的事': '打招呼', '触发条件': '回来', '关注信号': ['视觉']},
        ], now=102)
    evaluate(105)
    assert calls[-1] == {'W2'}


def test_revised_watch_rejects_old_evaluation_and_old_audio(tmp_path):
    store = SituationStore(tmp_path / 'changed.db')
    def apply(action):
        with store._transaction(write=True) as db:
            watches.apply_actions(db, 'stone', 'sess-1', [action])
    with store._transaction(write=True) as db:
        journal.initialize(db)
    apply({'操作': '新增', '要做的事': '打招呼', '触发条件': '入镜'})
    def ask(prompt, *, material, response_schema):
        apply({'操作': '更新', '编号': 'W1', '触发条件': '先离开再入镜'})
        return {'评估': [{'编号': 'W1', '状态': '条件已成熟', '进展': '已入镜', '原因': ''}]}
    assert watches.evaluate_watches(store, 'stone', 'sess-1', ask,
        batch={'E1': {'source': '快看', 'text': '人在画面中', 'captured': time()}},
        metas={}, field_summary={}) == (False, False)
    with store._transaction(write=True) as db:
        db.execute('update field_watches set status=?', (watches.READY,))
    apply({'操作': '更新', '编号': 'W1', '进展': '上一条件满足'})
    assert _read_snapshot(store)['watches']['W1']['状态'] == watches.READY
    apply({'操作': '更新', '编号': 'W1', '触发条件': '挥手'})
    snap = _read_snapshot(store)
    assert snap['watches']['W1']['状态'] == watches.OPEN
    assert '已收集进展' not in snap['watches']['W1']
    _, refs = watches.speech_actions([{'操作': '兑现', '编号': 'W1'}], {'field_state': snap})
    with store._transaction(write=True) as db:
        assert not watches.reserve_speech(db, 'stone', 'sess-1', {1: 2}, 'old')
        assert watches.reserve_speech(db, 'stone', 'sess-1', refs, 'reply')
        assert not watches.reserve_speech(db, 'stone', 'sess-1', refs, 'race')
        assert not watches.complete_speech(db, 'stone', 'sess-1', 'race')
        assert not watches.list_active(db, 'stone', 'sess-1')
    apply({'操作': '更新', '编号': 'W1', '对象': '另一个人'})
    with store._transaction(write=True) as db:
        assert not watches.complete_speech(db, 'stone', 'sess-1', 'reply')
        assert watches.list_active(db, 'stone', 'sess-1')[0]['status'] == watches.OPEN


def test_watch_pages_cover_all_active_entries(tmp_path):
    store = SituationStore(tmp_path / 'pages.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        for i in range(8):
            watches.apply_actions(db, 'stone', 's', [{'操作': '新增', '要做的事': '提醒',
                                  '对象': str(i), '触发条件': '看到'}])
    pages = []
    def ask(prompt, *, material, response_schema):
        page = list(material['当前留心事项'])
        pages.append(page)
        return {'评估': [{'编号': k, '状态': '条件已成熟', '进展': '已见', '原因': ''} for k in page]}
    watches.evaluate_watches(store, 'stone', 's', ask, batch={'E': {
        'source': '快看', 'captured': time(), 'text': '都已到场'}}, metas={}, field_summary={})
    assert [len(p) for p in pages] == [6, 2]
    with store._transaction() as db:
        assert len(watches.ready_watches(db, 'stone', 's')) == 8


def test_ready_time_changed_to_visual_does_not_reuse_timer(tmp_path):
    store = SituationStore(tmp_path / 'clock.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        watches.apply_actions(db, 'stone', 's', [
            {'操作': '新增', '要做的事': '问好', '多少秒后': 5}], now=100)
        watches.promote_due_time_watches(db, now=105)
        watches.apply_actions(db, 'stone', 's', [
            {'操作': '更新', '编号': 'W1', '触发条件': '离开后复见', '关注信号': ['视觉']}], now=106)
        row, = watches.list_active(db, 'stone', 's', now=110)
        assert row['status'] == watches.OPEN and row['due_at'] is None and row['progress'] == []
        assert not watches.promote_due_time_watches(db, now=120)
        _, old = watches.speech_actions([], {}, '【留心事项条件已成熟】{"留心编号":"W1","条件版本":1}')
        assert not watches.reserve_speech(db, 'stone', 's', old, 'old', now=120)


def test_truncated_dialogue_batch_retries_by_event(tmp_path):
    from jshi.situation import field_batch
    from jshi.skill.base import SkillError
    store = SituationStore(tmp_path / 'truncated.db')
    worker = EnvironmentField(store, None, None)
    worker.close()
    now = time()
    for i in range(3):
        worker.record_dialogue_turn('stone', 's', str(i + 1), now, user_text='这是第几位')
    with store._transaction() as db:
        job, _ = field_batch.choose(db, now + 12)
        assert len(job[2]) == 3
    worker.closed = False
    worker._next = lambda lane: (job, None)
    def truncate(subject, rows):
        worker.closed = True
        raise SkillError('non-JSON skill output')
    worker._settle = truncate
    try:
        worker._worker('field')
    finally:
        worker.close()
    with store._transaction(write=True) as db:
        assert db.execute('select count(*) from field_inputs where done=0 and isolated_retry=1').fetchone()[0] == 3
        for _ in range(3):
            job, _ = field_batch.choose(db, now + 20)
            row, = job[2]
            db.execute('update field_inputs set done=1 where id=?', (row['id'],))


def test_watch_crud_readonly_view_and_expiry(tmp_path):
    store = SituationStore(tmp_path / 'watch.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)

    now = time()
    # 1) Add two watches + deduplicate identical (goal, condition).
    with store._transaction(write=True) as db:
        changed, became_ready = watches.apply_actions(
            db,
            'stone',
            'sess-1',
            [
                {
                    '操作': '新增',
                    '对象': 'lux',
                    '要做的事': '等他回来时主动打招呼',
                    '触发条件': '先离开镜头随后再次回到画面中',
                    '关注信号': ['视觉'],
                    '进展': '已答应对方稍后再照面',
                },
                {
                    '操作': '新增',
                    '对象': 'lux',
                    '要做的事': '等他回来时主动打招呼',
                    '触发条件': '先离开镜头随后再次回到画面中',
                    '关注信号': ['视觉'],
                },
                {
                    '操作': '新增',
                    '要做的事': '提醒喝水',
                    '多少秒后': 120,
                    '关注信号': ['时间'],
                },
            ],
            origin='快思考',
            now=now,
        )
        assert changed is True and became_ready is False

    # 2) Read-only snapshot & view must not fail or execute writes.
    with store._transaction() as db:
        active = watches.list_active(db, 'stone', 'sess-1', now=now + 10)
        assert len(active) == 2
        assert watches.ready_watches(db, 'stone', 'sess-1', now=now + 10) == []
        snap = journal.snapshot(db, 'stone', 'sess-1')

    assert len(snap['watches']) == 2
    rendered = journal.view(snap, 3000)
    assert '当前留心事项' in rendered
    assert list(rendered)[:2] == ['现场清晰度', '当前留心事项']
    assert '留心：2项' in rendered['现场清晰度']

    # 3) Virtual readiness in read-only query once due_at is reached.
    with store._transaction() as db:
        ready = watches.ready_watches(db, 'stone', 'sess-1', now=now + 125)
    assert len(ready) == 1
    assert ready[0]['goal'] == '提醒喝水'
    assert ready[0]['status'] == watches.READY

    # 4) Update progress and close one via 兑现, cancel the other via 取消.
    first_id = active[1]['id'] if active[0]['goal'] == '提醒喝水' else active[0]['id']
    second_id = active[0]['id'] if first_id == active[1]['id'] else active[1]['id']
    assert watches.extract_watch_id(f'【留心事项条件已成熟】{{"留心编号":"W{first_id}"}}') == first_id

    with store._transaction(write=True) as db:
        watches.apply_actions(
            db,
            'stone',
            'sess-1',
            [
                {'操作': '更新', '编号': f'W{first_id}', '进展': '检测到暂离画面'},
                {'操作': '取消', '编号': f'W{second_id}', '进展': '对方说不用提醒了'},
            ],
            origin='主认知',
            now=now + 20,
        )
        watches.resolve_watch(db, 'stone', 'sess-1', first_id, status=watches.DONE, note='已开口问候', now=now + 30)

    snap_after = _read_snapshot(store)
    assert snap_after['watches'] == {}
    rendered_after = journal.view(snap_after, 3000)
    assert '当前留心事项' not in rendered_after

    # 5) Max cap + TTL expiry.
    with store._transaction(write=True) as db:
        for i in range(watches.PROMPT_LIMIT + 2):
            watches.apply_actions(
                db,
                'stone',
                'sess-1',
                [{'操作': '新增', '要做的事': f'事项{i}', '触发条件': f'条件{i}', '关注信号': ['对话']}],
                origin='快思考',
                now=now + i,
            )
        capped = watches.list_active(db, 'stone', 'sess-1', now=now + 20)
        assert len(capped) == watches.PROMPT_LIMIT + 2
        assert len(watches.format_for_prompt(capped)) == watches.PROMPT_LIMIT
        expired_count = watches.expire_stale(db, 'stone', 'sess-1', now=now + watches.DEFAULT_TTL_SECONDS + 10)
        assert expired_count == watches.PROMPT_LIMIT + 2
        assert watches.list_active(db, 'stone', 'sess-1', now=now + watches.DEFAULT_TTL_SECONDS + 10) == []


def test_multistage_visual_watch_evaluation_and_zero_cost_when_empty(tmp_path):
    store = SituationStore(tmp_path / 'eval.db')
    ask_calls = []
    commits = []

    def ask(prompt, *, material: dict, response_schema):
        ask_calls.append((prompt, material))
        if prompt == watches.WATCH_EVAL_INSTRUCTION:
            code = next(iter(material['当前留心事项']))
            clues_text = ' '.join(c['内容'] for c in material['本批新线索'])
            if '离开' in clues_text:
                return {'评估': [{'编号': code, '状态': '继续留心', '进展': '人物已暂离镜头', '原因': '等待回到画面'}]}
            if '重新回到' in clues_text:
                return {'评估': [{'编号': code, '状态': '条件已成熟', '进展': '人物已重新回到镜头前', '原因': '离开后再现均已满足'}]}
            return {'评估': [{'编号': code, '状态': '继续留心', '进展': '', '原因': '无关线索'}]}
        if '句1' in material:
            return {'所见依据': '句1'}
        return {k: [{'操作': '不写', '依据': [k]}] for k in material['新材料']}

    engine = EnvironmentField(store, ask, lambda *a, **k: {}, on_commit=lambda s, sess: commits.append((s, sess)))
    engine.close()  # Drive _settle synchronously without background worker race.

    t0 = time()
    # A) Zero watches -> _settle must NOT invoke WATCH_EVAL_INSTRUCTION.
    engine.submit('stone', 'sess-1', '快看', 'f1', t0, {PLACE: '客厅沙发', 'capture_id': 'cam'})
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute("select * from field_inputs where done=0 order by id")]
    engine._settle('stone', rows)
    assert not any(p == watches.WATCH_EVAL_INSTRUCTION for p, _ in ask_calls)

    # B) Add visual multi-stage watch and feed stage 1 (leave) -> stays 留心中 with progress recorded.
    assert engine.apply_watches(
        'stone',
        'sess-1',
        [{'操作': '新增', '对象': 'lux', '要做的事': '重新出现时打招呼', '触发条件': '对方先离开镜头再重新回到画面', '关注信号': ['视觉']}],
        origin='快思考',
    )
    ask_calls.clear()
    commits.clear()
    engine.submit('stone', 'sess-1', '快看', 'f2', t0 + 5, {PLACE: '人物离开画面，客厅空着', 'capture_id': 'cam'})
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute("select * from field_inputs where done=0 order by id")]
    engine._settle('stone', rows)
    assert sum(1 for p, _ in ask_calls if p == watches.WATCH_EVAL_INSTRUCTION) == 1
    with store._transaction() as db:
        cur = watches.list_active(db, 'stone', 'sess-1')
    assert len(cur) == 1 and cur[0]['status'] == watches.OPEN
    assert cur[0]['progress'][-1]['note'] == '人物已暂离镜头'
    with store._transaction() as db:
        assert watches.ready_watches(db, 'stone', 'sess-1') == []

    # C) Feed stage 2 (return) -> promotes to 待兑现 and triggers on_commit.
    commits.clear()
    engine.submit('stone', 'sess-1', '快看', 'f3', t0 + 10, {PLACE: 'lux重新回到画面正前方', 'capture_id': 'cam'})
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute("select * from field_inputs where done=0 order by id")]
    engine._settle('stone', rows)
    with store._transaction() as db:
        ready = watches.ready_watches(db, 'stone', 'sess-1')
    assert len(ready) == 1
    assert [p['note'] for p in ready[0]['progress']] == ['人物已暂离镜头', '人物已重新回到镜头前']
    assert ('stone', 'sess-1') in commits


def test_time_watch_due_promotion_and_visual_arrival_priority(tmp_path):
    from jshi.app.visual_arrival import VisualArrival
    from jshi.vision import VisionConfig, VisionService, VisionStore

    store = SituationStore(tmp_path / 'time_watch.db')
    wakes = []
    engine = EnvironmentField(
        store,
        lambda *a, **k: {},
        lambda *a, **k: {},
        on_commit=lambda s, sess: wakes.append((s, sess)),
    )
    engine.close()

    past_ts = time() - 5.0
    with store._transaction(write=True) as db:
        db.execute(
            "insert into field_watches(subject,session,status,origin,owner,goal,condition,trigger_kinds,due_at,progress,"
            "created_at,updated_at,expires_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                'stone',
                'visit',
                watches.OPEN,
                '主认知',
                'lux',
                '提醒对方茶已经泡好了',
                '约定的两分钟到了',
                '["时间"]',
                past_ts,
                '[{"at":1.0,"note":"已记下定时提醒"}]',
                past_ts - 10,
                past_ts - 10,
                past_ts + 600,
            ),
        )
        # Also insert an open generic field question to verify ready watches take priority!
        db.execute(
            "insert into field_facts(subject,session,version,kind,owner,text,gap,captured,first_seen,last_seen,sources,active)"
            " values('stone','visit',1,'疑问','未知','请问怎么称呼？','缺名字',?, ?, ?, '[]', 1)",
            (past_ts, past_ts, past_ts),
        )

    # Maintenance pass inside _next('review') promotes overdue time watch and fires on_commit.
    engine._next('review')
    assert ('stone', 'visit') in wakes

    # VisualArrival.on_field_committed offers the ready watch ahead of generic field questions.
    vstore = VisionStore(tmp_path / 'vision', VisionConfig(cloud_enabled=False, brief_enabled=False))
    vservice = VisionService(vstore, vstore.config, model=None)
    vservice.field_organizer = engine
    offered = []

    class FakeWakes:
        pending = {}

        def pending_contact(self):
            return None

        def offer(self, kind, input_id, description, **kwargs):
            offered.append((kind, input_id, description, kwargs))
            self.pending['visual_contact'] = SimpleNamespace(description=description)

    fake_wakes = FakeWakes()
    conv = SimpleNamespace(session_id='visit', wakeups=fake_wakes, scene='')
    captures = SimpleNamespace(active=SimpleNamespace(accepting=True, capture_id='cam'))
    arrival = VisualArrival(SimpleNamespace(situation=store), 'stone', vservice, captures,
                            conversation=lambda: conv, busy=lambda: False, text_wakes=fake_wakes)
    now = time()
    arrival._last_live = ({'id': 'snap-1', 'frame': 'frame-1', 'captured': now},
                          {'field_stream': 's1', 'start_seq': 1}, 'inp-1')
    try:
        asyncio.run(arrival._offer_field_question_from_latest('visit'))
        assert len(offered) == 1
        kind, _, desc, _ = offered[0]
        assert kind == 'visual_contact'
        assert desc.startswith('【留心事项条件已成熟】')
        wid = watches.extract_watch_id(desc)
        assert wid is not None

        # Resolving as 已兑现 prevents duplicate subsequent wakeups, letting normal questions flow later.
        assert engine.resolve_watch('stone', 'visit', wid, note='已提醒喝茶')
        assert engine._next_ready_watch('visit') if hasattr(engine, '_next_ready_watch') else True
        ready_after = arrival._next_ready_watch('visit', mark_woken=False)
        assert ready_after == (None, '', '')
    finally:
        vservice.close()


def test_dialogue_watch_and_optional_updates_validation(tmp_path):
    store = SituationStore(tmp_path / 'dialogue.db')
    seen_materials = []

    def ask(prompt, *, material: dict, response_schema):
        if prompt == watches.WATCH_EVAL_INSTRUCTION:
            seen_materials.append(material)
            code = next(iter(material['当前留心事项']))
            return {'评估': [{'编号': code, '状态': '条件已成熟', '进展': '对方刚提到出门前拿钥匙', '原因': '对话提及关键触发词'}]}
        return {k: [{'操作': '不写', '依据': [k]}] for k in material['新材料']}

    engine = EnvironmentField(store, ask, lambda *a, **k: {})
    engine.close()

    assert engine.apply_watches(
        'stone',
        'visit',
        [{'操作': '新增', '要做的事': '提醒带上钥匙', '触发条件': '对话里提到准备出门', '关注信号': ['对话']}],
        origin='快思考',
    )
    engine.record_dialogue_turn('stone', 'visit', 'u-1', time(), speaker_label='lux', user_text='我准备出门去买菜了')
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute("select * from field_inputs where done=0 order by id")]
    engine._settle('stone', rows)
    assert len(seen_materials) == 1
    assert any(c['来源'] == '交谈陈述' and '出门' in c['内容'] for c in seen_materials[0]['本批新线索'])
    with store._transaction() as db:
        assert len(watches.ready_watches(db, 'stone', 'visit')) == 1

    # optional_updates drops invalid watch entry while keeping valid ones.
    data = {
        '留心': [
            {'操作': '非法操作'},
            {'操作': '新增', '要做的事': '问好', '触发条件': '对方回来'},
        ]
    }
    optional_updates(data, {'留心': watches.watch_action_schema()})
    assert len(data['留心']) == 1
    assert data['留心'][0]['要做的事'] == '问好'


def test_addressed_scene_speech_allows_confirmed_self_name_and_visual_route_main():
    from jshi.models import ModelResponse
    from jshi.voice.jev import VoiceJEV, _addressed_scene_speech

    material = {
        '受话对象依据': {'F1': '陆信'},
        '候选人物的相识记录': {'lux': {'confirmed_name_spelling': '陆信'}},
        '可用屏幕动作': [],
    }
    # Confirmed recipient F1 can speak directly with confirmed name or its alias lux,
    # while unconfirmed or unrelated person's literal name is still rejected.
    assert _addressed_scene_speech({'recipient': 'F1', 'expression': '哈喽，陆信，你回来啦！'}, material) == ('哈喽，陆信，你回来啦！', True)
    assert _addressed_scene_speech({'recipient': 'F1', 'expression': '哈喽，lux，你回来啦！'}, material) == ('哈喽，lux，你回来啦！', True)
    assert _addressed_scene_speech({'recipient': '现场', 'expression': '哈喽，陆信！'}, material) == ('哈喽，陆信！', True)
    assert _addressed_scene_speech(
        {'recipient': 'F1', 'expression': '哈喽，陆广！'},
        {**material, '候选人物的相识记录': {**material['候选人物的相识记录'], '陆广': {}}},
    ) == ('', False)

    class DraftMainModel:
        def generate(self, request):
            return ModelResponse(
                model='draft',
                text='{"encounter":"看到人回来，交主认知接续","route":"main","expression":"我再看看他是不是刚回来"}',
            )

    gate = VoiceJEV(DraftMainModel(), fallback_models=[])
    assert gate.visual_response('stone', {'可用屏幕动作': [], '受话对象依据': {'F1': '陆信'}}) is None


def test_urgent_watch_bypasses_cooldown_and_retries_fresh_fingerprint():
    from jshi.subject.wakeups import WakeQueue

    clock = [100.0]
    wakes = WakeQueue(clock=lambda: clock[0], seconds=180)
    wakes.offer('visual_contact', 'c1', '普通线索', fingerprint='plain-1', snapshot='s1', ttl=15.0)
    assert len(wakes.claim()) == 1  # Sets next_contact_allowed = 112.0

    # Normal contact is blocked by 12s cooldown, but urgent mature watch claims immediately.
    wakes.offer('visual_contact', 'c2', '普通线索2', fingerprint='plain-2', snapshot='s2', ttl=15.0)
    assert wakes.claim(only_contact=True) == ()

    wakes.offer(
        'visual_contact',
        'watch-1',
        '【留心事项条件已成熟】{"留心编号":"W1"}',
        fingerprint='field_watch:1:10.0:1',
        snapshot='s3',
        ttl=20.0,
        urgent=True,
    )
    claimed = wakes.claim(only_contact=True)
    assert len(claimed) == 1 and claimed[0].key == 'watch-1'


def test_scene_material_preserves_mature_watch_cue_on_newer_frame(tmp_path):
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from tests.test_vision import image
    from tests.test_voice import FakeCloud, process as make_process
    import asyncio
    from unittest.mock import AsyncMock

    proc = make_process.__wrapped__(tmp_path) if hasattr(make_process, '__wrapped__') else None
    if proc is None:
        from jshi.subject import SubjectProcess
        from tests.test_write_zone_split import runtime
        initial, repo = runtime(tmp_path, SimpleNamespace(generate=lambda *a, **k: None), None)
        proc = SubjectProcess(repo, initial.identities, SimpleNamespace(generate=lambda *a, **k: None))

    cfg = VisionConfig(face_enabled=False, cloud_enabled=False, brief_enabled=False)
    vstore = VisionStore(tmp_path / 'vision', cfg)
    vstore.set_capture('stone', 'visit')
    proc.vision = VisionService(vstore, cfg, model=None)
    at = time() - 3.0
    f1 = vstore.add_frame('stone', image('red'), at, 'browser', capture_id='visit')
    seen = vstore.publish('stone', f1, '第一帧观察。', model='test')
    vstore.add_frame('stone', image('blue'), at + 2.0, 'browser', capture_id='visit')

    async def run():
        conv = VoiceConversation(proc, 'stone', FakeCloud(), AsyncMock(), jev=SimpleNamespace())
        try:
            cue = '【留心事项条件已成熟】{"留心编号":"W2","要做的事":"主动打招呼"}'
            env = InputEnvelope(conv.session_id, 'initiative', (), SpeakerEvidence('environment'),
                                visual_snapshot_id=seen['id'], wake_context=cue)
            mat, *_ = await conv._scene_material(env, proc.vision, seen)
            assert mat.get('关注线索') == cue
        finally:
            await conv.close()

    try:
        asyncio.run(run())
    finally:
        proc.vision.close()


def test_field_batch_uses_fast_watch_window_and_enum_coercion(tmp_path):
    from jshi.situation import field_batch, field_protocol

    store = SituationStore(tmp_path / 'batch.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        # Initialize session so choose() won't take bootstrap shortcut.
        db.execute(
            "insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) "
            "values('stone','visit','快看','f0','所处环境',100,100,'init','{\"evidence\":[\"f0\"]}','field',0,1)"
        )
        db.execute(
            "insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) "
            "values('stone','visit','快看','f1','所处环境',110,110,'新画面','{\"evidence\":[\"f1\"],\"observed_since\":110}','field',0,0)"
        )

    # Without open watches -> waits for full WINDOW (10.0s).
    with store._transaction() as db:
        job, delay = field_batch.choose(db, 113.0)
        assert job is None and abs(delay - (field_batch.WINDOW - 3.0)) < 0.01

    # An unrelated dialogue watch must not speed up every camera batch.
    with store._transaction(write=True) as db:
        watches.apply_actions(
            db, 'stone', 'visit',
            [{'操作':'新增', '要做的事':'告知结论', '触发条件':'聊到约定', '关注信号':['对话']}],
            origin='快思考', now=110.0,
        )
        job, delay = field_batch.choose(db, 113.0)
        assert job is None and delay == field_batch.WINDOW - 3.0

    # With a matching visual watch -> due exactly at the configured WATCH_WINDOW.
    with store._transaction(write=True) as db:
        watches.apply_actions(
            db, 'stone', 'visit',
            [{'操作': '新增', '要做的事': '打招呼', '触发条件': '人回来', '关注信号': ['视觉']}],
            origin='快思考', now=110.0,
        )
    with store._transaction() as db:
        due = 110.0 + field_batch.WATCH_WINDOW
        assert 0 < field_batch.WATCH_WINDOW < field_batch.WINDOW
        job, delay = field_batch.choose(db, due - 0.1)
        assert job is None and abs(delay - 0.1) < 0.01
        job, delay = field_batch.choose(db, due)
        assert job is not None and delay is None
        assert '留心快速合批' in job[2][0]['batch_reason']

    # coerce_to_schema normalizes auxiliary enums while preserving substantive invalid ops for 1-shot repair.
    schema = {
        'type': 'object',
        'properties': {
            'E1': {
                'type': 'array',
                'maxItems': 3,
                'items': {
                    'type': 'object',
                    'properties': {
                        '处置': {'type': 'string', 'enum': ['新增']},
                        '引文': {'type': 'string', 'enum': ['E1.1']},
                        '性质': {'type': 'string', 'enum': ['目击', '待核']},
                        '接续前段': {'type': 'string', 'enum': ['无', 'H1']},
                    },
                    'required': ['处置', '引文', '性质', '接续前段'],
                    'additionalProperties': False,
                },
            }
        },
        'required': ['E1'],
    }
    coerced = field_protocol.coerce_to_schema(
        {'E1': [{'处置': '新增', '引文': 'E1.1', '性质': '胡编性质', '接续前段': '不存在的H9'}]},
        schema,
        schema_name='environment_visual_facts',
    )
    assert coerced['E1'] == [{'处置': '新增', '引文': 'E1.1', '性质': '待核', '接续前段': '无'}]


def test_fast_thinking_field_budget_and_stale_waiter_expiry(tmp_path):
    from jshi.app.voice_waiter_review import WaiterReviewMixin
    from jshi.voice.situation import Reading
    from jshi.voice.slow_work import SlowAnswer, WaiterReview
    import asyncio

    # 1) Fast thinking material caps view to <=2000, events<=4, period<=4, uncovered<=800.
    long_events = {
        f'F{i}': {
            'id': i, 'kind': '经过', 'owner': f'人{i}', 'text': '这是一段比较长的近期经过描述。' * 4,
            'gap': '', 'captured': 1000.0 + i, 'first_seen': 1000.0 + i, 'last_seen': 1000.0 + i,
            'basis': '目击', 'sources': '[]', 'selected_quotes': '[]',
        }
        for i in range(1, 9)
    }
    long_period = {
        '窗口秒': 1800,
        '截至': '21:25:00',
        '变化': {f'H{i}': {'距批末秒': -float(i), '类别': '经过', '对象': 'lux', '变化': '重复长变化' * 15, '处置': '补充'} for i in range(1, 8)},
        '另存变化数': 0,
    }
    snap = {
        'session_id': 'visit',
        'view_limit': 3000,
        'fields': {},
        'field_state': {
            'version': 5,
            'facts': long_events,
            'period': long_period,
            'pending': [],
            'pending_refs': {},
            'watches': {},
            'experience': {},
        },
    }
    mat = Reading(None, 'stone', 'visit', snap, {}, None, {'context': {}}, ()).material(four_sections=True)
    assert len(mat['当前环境场']['近期经过']) == 4
    assert len(mat['近半小时变化']['变化']) == 4
    assert all(len(v['变化']) <= 81 for v in mat['近半小时变化']['变化'].values())

    # 2) Stale waiter (>15s) is dropped instead of calling jev.review_waiters.
    class Harness(WaiterReviewMixin):
        closed = False
        epoch = 1
        background_tasks = set()
        waiter_rechecks = {}

        def __init__(self):
            self.calls = 0
            work = SlowAnswer('W6', 1, (1, 1), '原问题', 'lux', 'o1', ('u0',), 1)
            old_utt = SimpleNamespace(received_at_ms=time() * 1000.0 - 30_000.0, speaker=SimpleNamespace(track_id='t1'))
            self.slow_work = SimpleNamespace(
                waiter_reviews={'old-u': WaiterReview(work, 'old-u', 1, 'lux', '等一下', 'o1', old_utt, (('答复', ('lux',)),))}
            )
            self.jev = SimpleNamespace(review_waiters=self._fail_if_called)
            self.process = SimpleNamespace(_record_step_input=lambda *a, **k: None)
            self.judge_pending = []

        def _fail_if_called(self, *args, **kwargs):
            self.calls += 1
            return {}

        def _recipient_reference(self, owner):
            return owner

        def record(self, *args, **kwargs):
            pass

    h = Harness()
    asyncio.run(h._review_delivered_waiters(1))
    assert h.calls == 0 and h.slow_work.waiter_reviews == {} and h.judge_pending == []
