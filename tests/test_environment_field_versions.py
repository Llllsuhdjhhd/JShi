from io import BytesIO
from threading import Event
from time import monotonic, sleep, time

from PIL import Image

from jshi.situation import field_journal as journal, field_experience as experience
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import PLACE, EVENTS
from jshi.situation.store import SituationStore
from jshi.voice.situation import Evidence


def wait_for(test):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if result := test():
            return result
        sleep(0.02)
    raise AssertionError('后台未在隔离测试时限内完成')


def jpeg(color):
    out = BytesIO()
    Image.new('RGB', (48, 48), color).save(out, 'JPEG')
    return out.getvalue()


def update(key, kind='物品与状况', op='新增', target='新', text='入口有一排衣架'):
    return {
        '操作': op,
        '目标': target,
        '类别': kind,
        '对象': '服装店',
        '内容': text,
        '缺口': '',
        '依据性质': '目击',
        '实见人体': False,
        '依据': [key],
        '细项': {},
        '关联经过': [],
    }


def test_pending_same_original_late_arrival_feedback_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("jshi.situation.field_batch.WINDOW", 0.05)
    store = SituationStore(tmp_path / 'isolated.db')
    started, release = Event(), Event()
    errors = []
    verdicts = []

    def ask(prompt, *, material: dict, response_schema):
        incoming = material['新材料']
        started.set()
        assert release.wait(4)
        out = {}
        for key, item in incoming.items():
            source = item['来源']
            if source == '快看':
                out[key] = [update(key), update(key, '疑问', text='衣架旁是哪一个出口？')]
            elif source == '慢看':
                out[key] = [update(key, '经过', text='有人走到门边')]
            elif source == '乱序':
                target = next(k for k, r in material['旧场'].items() if r['类别'] == '物品与状况')
                out[key] = [update(key, op='修正', target=target, text='过去的观察')]
            elif source == '快思考':
                out[key] = {'判断':'已答明','依据原话':'是北门','所指':'出口','仍缺什么':'','地点条目':'新'}
            else:
                out[key] = [update(key, op='不写')]
            if material['近半小时变化']['变化'] and isinstance(out[key], list):
                for action in out[key]:
                    action['接续前段'] = '无'
        return out

    def slow(subject, prompt, *, material, response_schema):
        verdicts.append(material)
        return {'结论': '排除', '涉及对象与时段': '本次出口', '理由': '原话支持北门'}

    def read():
        with store._transaction() as db:
            return journal.snapshot(db, 'stone', 'visit')

    def finished():
        state = read()
        return state if state['version'] and not state['pending'] else None

    engine = EnvironmentField(
        store, ask, slow, original=lambda *_: jpeg('blue'), on_error=lambda *e: errors.append(e)
    )
    t = time()
    try:
        engine.submit('stone', 'visit', '快看', 'frame', t, {PLACE: '有衣架', 'evidence': ['frame']})
        assert started.wait(2)
        engine.submit('stone', 'visit', '慢看', 'frame', t, {EVENTS: '有人走到门边', 'evidence': ['frame']})
        frozen_pending = read()
        assert len(frozen_pending['pending']) == 2 and frozen_pending['version'] == 0
        pending = journal.uncovered(frozen_pending, ['frame'])
        assert [item['出处图号'] for item in pending] == [[1], [1]]
        assert all(item['与本轮视觉依据共用原图'] for item in pending)
        assert set(journal.pending_evidence(frozen_pending)) == {'D1', 'D2'}
        release.set()
        initial = wait_for(finished)
        engine.submit('stone', 'visit', '乱序', 'earlier', t - 20, {PLACE: '过去的观察', 'urgent': True})
        later = wait_for(finished)
        assert later['version'] > initial['version']
        fact = next(k for k, r in initial['facts'].items() if r['kind'] == '物品与状况')
        assert later['facts'][fact]['text'] == '入口有一排衣架'
        frozen = journal.questions(initial, {}, 3000)
        snap = {'field_state': initial, 'environment_fact_refs': [fact]}
        evidence = {'I1': Evidence('utterance', t + 1, text='是北门')}
        reply = {
            '类型': '回答',
            '问题': 'Q1',
            '进度': '已解决',
            '内容': '北门',
            '记入': '所处环境',
            '场版本': initial['version'],
            '新证据': ['I1'],
        }
        conflict = {
            '类型': '矛盾',
            '事实': fact,
            '对象': '门边',
            '原说法': '有衣架',
            '新线索': '可能没有',
            '场版本': initial['version'],
            '新证据': ['I1'],
        }
        no_clue = {'类型': '暂无线索', '场版本': initial['version'], '问题': 'Q1', '新证据': []}
        engine.feedback('stone', 'visit', '快思考', 'checked', snap, frozen, evidence, [no_clue])
        with store._transaction() as db:
            assert (
                db.execute(
                    "select count(*) from field_inputs where text='核对后暂无线索' and done=1"
                ).fetchone()[0]
                == 1
            )
        assert read()['version'] == later['version']
        engine.feedback('stone', 'visit', '快思考', 'turn', snap, frozen, evidence, [reply, conflict])
        wait_for(lambda: verdicts and finished())
        assert verdicts[0]['新证据原话'] == ['是北门']
        assert not any(r['kind'] == '疑问' for r in read()['facts'].values())
        place = next(r for r in read()['facts'].values() if r['kind'] == '地点识别')
        assert (place['basis_type'], place['text'], place['proof'][0]['原句']) == ('自述','是北门','是北门')
        assert journal.pending_evidence(frozen_pending)['D2'].related == ('frame',)
        engine.feedback('stone', 'visit', '快思考', 'turn', snap, frozen, evidence, [reply, conflict])
        assert not read()['pending']
        with store._transaction() as db:
            assert db.execute('select count(*) from field_pixels').fetchone()[0] == 1
            assert (
                db.execute(
                    "select count(*) from field_inputs where source='慢思考复核' and done=1"
                ).fetchone()[0]
                == 1
            )
            assert db.execute("select count(*) from field_versions").fetchone()[0] >= 3
        assert not errors
    finally:
        release.set()
        engine.close()
    assert not any(th.is_alive() for th in engine.threads)
    with SituationStore(store.path)._transaction() as db:
        assert journal.snapshot(db, 'stone', 'visit')['version'] == read()['version']


def test_incremental_experience_and_originals(tmp_path):
    store = SituationStore(tmp_path / 'review.db')
    with store._transaction() as db:
        journal.initialize(db)
    data = jpeg('green')
    with store._transaction(write=True) as db:
        journal.save_pixels(db, 's', {'frame': data})
        source = db.execute(
            """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
            values('s','v','慢看','f','所处环境',10,10,'当时原描述',?,'field',0,1)""",
            (journal.pack({'place': 'mall', 'place_name': '商场', 'evidence': ['frame']}),),
        ).lastrowid

        def version(n):
            db.execute(
                "insert into field_versions values('s',?,'v',?,?,?)",
                (
                    n,
                    time(),
                    journal.pack([{'处置': '新增', '内容': '衣架', '依据': [source]}]),
                    journal.pack([source]),
                ),
            )

        for i in range(1, 11):
            version(i)
        assert experience.due(db, time())['n'] == 10

    def ask(prompt, *, material, response_schema):
        first = not material['已有条目']
        return {
            k: [
                {
                    '操作': '新增' if first and k == 'V1' else '跳过',
                    '档案': 'L1',
                    '称呼': '商场',
                    '地点类型': '商场',
                    '上级': '无',
                    '位置关系': '',
                    '替换地点': '无',
                    '肖像所见': [],
                    '目标': '新',
                    '类别': '典型陈设',
                    '内容': '入口有衣架',
                    '依据': [k],
                }
            ]
            for k in material['待回顾']
        }

    experience.review(store, 's', ask)
    with store._transaction(write=True) as db:
        assert experience.recall(db, 's', [('place', 'mall')])[0]['经验条目'] == [
            {'类别': '典型陈设', '内容': '入口有衣架'}
        ]
        assert db.execute('select description from field_place_views').fetchone()[0] == '当时原描述'
        version(11)
        assert not experience.due(db, time())
        assert experience.due(db, time() + 601)
    experience.review(store, 's', ask)
    with store._transaction() as db:
        assert db.execute('select count(*) from field_experiences').fetchone()[0] == 1
        assert not experience.due(db, time() + 601)


def test_empty_archive_addition_cannot_rollback_or_rename_a_supported_peer(tmp_path):
    import json
    store = SituationStore(tmp_path / 'archive.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        source = db.execute(
            """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
               values('s','v','慢看','f','所处环境',10,10,'入口有衣架',?,'field',0,1)""",
            (journal.pack({'place': 'mall', 'place_name': '商场', 'evidence': ['frame']}),),
        ).lastrowid
        db.execute("insert into field_versions values('s',1,'v',?,?,?)",
                   (time(), journal.pack([{'处置': '新增', '内容': '入口有衣架', '依据': [source]}]),
                    journal.pack([source])))

    def ask(prompt, *, material, response_schema):
        entry = dict(操作='新增', 档案='L1', 称呼='商场', 地点类型='商场', 上级='无', 位置关系='',
                     替换地点='无', 肖像所见=[], 目标='新', 类别='典型陈设', 内容='入口有衣架', 依据=['V1'])
        return {'V1': [entry, {**entry, '称呼': '不应写入', '内容': '   '}]}

    experience.review(store, 's', ask)
    with store._transaction() as db:
        assert [r[0] for r in db.execute('select name from field_profiles')] == ['商场']
        assert [r[0] for r in db.execute('select content from field_experiences')] == ['入口有衣架']
        receipt = json.loads(db.execute('select result from field_review_receipts').fetchone()[0])['V1']
        assert receipt[0]['操作'] == '新增'
        assert receipt[1]['操作'] == '跳过' and receipt[1]['拒绝原因'] == '新增经验缺少事实'


def test_individual_portrait_budget(tmp_path):
    from jshi.recognition.photos import PersonPhotos

    photos = PersonPhotos(tmp_path)
    owned = []
    for year, color in [(2016, 'red'), (2021, 'green'), (2026, 'blue')]:
        from datetime import datetime, timezone

        stamp = datetime(year, 1, 1, tzinfo=timezone.utc).timestamp()
        owned.append(
            photos.put(
                's',
                'a',
                jpeg(color),
                captured=stamp,
                frame=str(year),
                observations=['微笑' if year == 2016 else '侧面'],
            )
        )
    other = photos.put('s', 'b', jpeg('yellow'))
    limit = max(len(photos.image('s', 'a', i)) for i in owned) * 2
    photos.set_budget('s', 'a', limit)
    gallery = photos.list('s', 'a')
    assert len(gallery) == 2 and sum(len(photos.image('s', 'a', r['id'])) for r in gallery) <= limit
    assert photos.image('s', 'b', other)
    photos.note_frame('s', gallery[0]['frame'], '当时的原始观察')
    assert '当时的原始观察' in photos.list('s', 'a')[0]['original_descriptions']


def test_normal_camera_handoff_to_both_thinkers_and_related_event(tmp_path):
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.subject import SubjectProcess
    from jshi.models.prompt import build_user
    from jshi.voice.situation import read
    from tests.test_write_zone_split import ReplyModel, runtime
    from tests.test_main_situation import utterance

    received = []

    class Thinking(ReplyModel):
        def generate(self, request):
            received.append(build_user(request))
            return super().generate(request)

    waiting, release = Event(), Event()

    class Vision:
        def background_json(self, prompt, *, material, response_schema, images=()):
            if any(r['原描述'] == '待整理的橱窗' for r in material['新材料'].values()):
                waiting.set()
                assert release.wait(5)
            out = {}
            for key in material['新材料']:
                event = update(key, '经过', text='店员将衣架移到入口')
                fact = update(key, text='入口现在有衣架')
                fact['关联经过'] = [key]
                out[key] = [event, fact]
            return out

    thinking = Thinking()
    initial, repo = runtime(tmp_path, thinking, None)
    conf = VisionConfig(cloud_enabled=True, brief_enabled=False)
    camera = VisionService(VisionStore(tmp_path / 'vision', conf), conf, model=Vision())
    process = SubjectProcess(repo, initial.identities, thinking, vision=camera)
    process.visual_field_session = lambda at: 'visit'
    at = time()
    try:
        camera.on_field_material('stone', 'first', at, '快看', {PLACE: '看到店员和衣架', 'capture_id': 'cam'})
        wait_for(lambda: process.situation.current('stone', 'visit')['field_state']['version'])
        camera.on_field_material('stone', 'next', at + 1, '慢看', {PLACE: '待整理的橱窗', 'urgent': True})
        assert waiting.wait(2)
        fast = read(process, 'stone', 'visit', {'I1': Evidence('speech', at, text='信封里的原话')}).material(
            four_sections=True
        )
        assert fast['待整理证据'][0]['线索'] == '待整理的橱窗'
        fact = next(iter(fast['当前环境场']['所处环境'].values()))
        assert fact['关联经过'][0] in fast['当前环境场']['近期经过']
        envelope = utterance('visit', '信封里的原话')
        process.experience('stone', envelope.text, envelope=envelope, defer_write=True)
        assert all(t in received[-1] for t in ('待整理的橱窗', '入口现在有衣架', '信封里的原话'))
        assert camera.field_organizer.summary('stone', at, 'cam')['已知发现']
    finally:
        release.set()
        camera.close()


def test_legacy_field_import_restarts_without_duplicate_records(tmp_path):
    from jshi.situation.questions import QuestionLedger
    from jshi.situation.field import record_observation, QUESTIONS

    store = SituationStore(tmp_path / 'old.db')
    ledger = QuestionLedger(store.path)
    record_observation(
        store, ledger, 'one', 'old', '慢看', 'first', time(), {PLACE: '旧场的木门', QUESTIONS: '门外是哪？'}
    )
    for _ in range(2):
        engine = EnvironmentField(store, lambda *a, **k: {}, lambda *a, **k: {})
        try:
            state = store.current('one', 'old')['field_state']
            assert len(state['facts']) == 2 and state['version'] == 1
            assert {r['text'] for r in state['facts'].values()} == {'旧场的木门', '门外是哪？'}
        finally:
            engine.close()


def test_recall_compares_original_and_requires_a_confirmed_candidate(tmp_path):
    from jshi.situation import place_recall

    store = SituationStore(tmp_path / 'match.db')
    with store._transaction() as db:
        journal.initialize(db)
    # Uniform color alone cannot corroborate a location.
    patterned = Image.new('RGB', (48, 48), 'purple')
    patterned.paste('white', (0, 0, 24, 48))
    buffer = BytesIO()
    patterned.save(buffer, 'JPEG')
    pixels = buffer.getvalue()
    with store._transaction(write=True) as db:
        ident = db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category) values('s','place','one','一楼服装店','店')"
        ).lastrowid
        journal.save_pixels(db, 's', {'old': pixels, 'current': pixels})
        place_recall.remember(
            db,
            ident,
            's',
            [{'source': '慢看', 'text': '收银台左侧有立柱', 'meta': journal.pack({'evidence': ['old']})}],
        )

    def decide(prompt, *, material, images, response_schema):
        assert material['候选地点']['L1']['原描述'] == ['收银台左侧有立柱']
        assert len(images) == 2 and images[-1][1] == pixels
        return {'首图范围': '室内', '所在': choice, '证据判断': '不足' if choice == '未知' else '支持',
                '支持与反证': '比较立柱和门口的位置'}

    for choice, expected in [('未知', ''), ('L1', 'one')]:
        result = place_recall.recognize(
            store, 's', {'source': '慢看', 'text': '镜头正对立柱'}, {'evidence': ['current']}, decide
        )
        assert result['recognized_unit'] == expected


def test_place_capacity_hierarchy_and_same_names_are_separate(tmp_path):
    store = SituationStore(tmp_path / 'capacity.db')
    with store._transaction() as db:
        journal.initialize(db)
    with store._transaction(write=True) as db:
        for i in range(100):
            db.execute(
                "insert into field_profiles(subject,kind,anchor,name) values('s','place',?,?)",
                (str(i), '店' + str(i)),
            )
        db.execute(
            "insert into field_profiles(subject,kind,anchor,name) values('s','person','friend','阿慧')"
        )
        meta = {'place': '0', 'place_name': '商场', 'evidence': ['frame']}
        source = db.execute(
            """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
            values('s','trip','慢看','frame','所处环境',10,10,'两家同名花店分处扶梯两侧',?,'field',0,1)""",
            (journal.pack(meta),),
        ).lastrowid
        db.execute(
            "insert into field_versions values('s',1,'trip',?,?,?)",
            (
                time(),
                journal.pack([{'处置': '新增', '内容': '扶梯两侧各有一家花店', '依据': [source]}]),
                journal.pack([source]),
            ),
        )

    def decide(prompt, *, material, response_schema):
        assert material['地点容量'] == {'最多': 100, '在用': 100}

        def unit(code, victim, where):
            return {
                '操作': '新增',
                '档案': code,
                '目标': '新',
                '称呼': '花店',
                '替换地点': victim,
                '上级': 'L1',
                '地点类型': '店铺',
                '位置关系': where,
                '类别': '典型陈设',
                '内容': '有鲜切花冷柜',
                '依据': ['V1'],
                '肖像所见': [],
            }

        return {'V1': [unit('新地点', 'L2', '扶梯左侧'), unit('新地点2', 'L3', '扶梯右侧')]}

    experience.review(store, 's', decide)
    with store._transaction() as db:
        active = experience.active_profiles(db, 's')
        assert sum(p['kind'] == 'place' for p in active) == 100
        assert sum(p['kind'] == 'person' for p in active) == 1
        shops = [p for p in active if p['name'] == '花店']
        assert len({p['anchor'] for p in shops}) == 2
        assert {p['relation'] for p in shops} == {'扶梯左侧', '扶梯右侧'}
        assert len({p['parent'] for p in shops}) == 1
        assert experience.recall(db, 's', [('place', shops[0]['anchor'])])[0]['上级'] == '店0'


def test_recall_layers_person_experience_and_place_vector_is_lighting_invariant(tmp_path):
    from io import BytesIO
    from PIL import Image
    from jshi.situation import place_recall

    store = SituationStore(tmp_path / 'layer.db')
    with store._transaction() as db:
        journal.initialize(db)
    with store._transaction(write=True) as db:
        pid = db.execute(
            "insert into field_profiles(subject,kind,anchor,name) values('s','person','u1','小王')"
        ).lastrowid
        db.execute(
            "insert into field_experiences(profile,category,content,basis) values(?,'身份与肖像','戴黑框眼镜','[]')",
            (pid,),
        )
        db.execute(
            "insert into field_experiences(profile,category,content,basis) values(?,'交往经验','喜欢聊历史','[]')",
            (pid,),
        )
        field_view = experience.recall(db, 's', [('person', 'u1')], layer='field')
        full_view = experience.recall(db, 's', [('person', 'u1')], layer='all')
    assert [e['类别'] for e in field_view[0]['经验条目']] == ['身份与肖像']
    assert {e['类别'] for e in full_view[0]['经验条目']} == {'身份与肖像', '交往经验'}
    assert [e['类别'] for e in experience.filter_experience(full_view, layer='field')[0]['经验条目']] == ['身份与肖像']

    # Uniform brightness shift (day vs. night) on a patterned room should yield identical normalized vectors.
    def patterned(offset):
        img = Image.new('RGB', (16, 16))
        for y in range(16):
            for x in range(16):
                base = (40 if x < 8 else 120) + offset
                img.putpixel((x, y), (base, base + 10, base + 20))
        buf = BytesIO()
        img.save(buf, format='PNG')
        return buf.getvalue()

    v_dark = place_recall.vector(patterned(0))
    v_bright = place_recall.vector(patterned(80))
    assert len(v_dark) == 48 and all(abs(a - b) < 1e-3 for a, b in zip(v_dark, v_bright))


def test_uncovered_caps_pending_backlog_and_prioritizes_current_frames():
    base = 1797000000
    pending = [{'引用': f'D{i}', '来源': '快看', '类别': '经过', '线索': f'第{i}条较长的视觉观察描述' * 3, '采集': base + i}
               for i in range(1, 51)]
    # Add an old stale entry (> 180s ago) and an old dispute that must still survive TTL.
    pending.insert(0, {'引用': 'D_old', '来源': '快看', '类别': '经过', '线索': '五分钟前的过期观察', '采集': base - 300, '状态': '待整理'})
    pending.insert(1, {'引用': 'D_dispute', '来源': '快思考', '类别': '人物现况', '线索': '待复核矛盾', '采集': base - 300, '状态': '待慢思考复核'})
    refs = {f'D{i}': {'event': f'e{i}', 'at': base + i, 'frames': [f'f{i}'], 'text': f't{i}'}
            for i in range(1, 51)}
    refs['D_old'] = {'event': 'e_old', 'at': base - 300, 'frames': ['f_old'], 'text': 'old'}
    state = {'pending': pending, 'pending_refs': refs, 'captured_at': base + 55}
    capped = journal.uncovered(state, current_frames=('f2',))
    assert len(capped) <= 8
    assert len(journal.pack(capped)) <= 1200
    assert not any(item['引用'] == 'D_old' for item in capped)  # expired by 180s TTL
    assert any(item['引用'] == 'D_dispute' for item in capped)  # pending dispute preserved
    assert any(item['引用'] == 'D2' and item.get('与本轮视觉依据共用原图') for item in capped)
    assert capped[-1]['引用'] == 'D50'

    # If all non-dispute items are older than 180s relative to captured_at, return empty list.
    stale_only = {'pending': [{'引用': 'D_old', '来源': '快看', '类别': '经过', '线索': '过期观察', '采集': base - 300, '状态': '待整理'}],
                  'pending_refs': {'D_old': {'event': 'e_old', 'at': base - 300, 'frames': ['f_old'], 'text': 'old'}},
                  'captured_at': base}
    assert journal.uncovered(stale_only) == []


def test_place_recall_caches_stationary_views_and_invalidates_on_change(tmp_path):
    from io import BytesIO
    from PIL import Image
    from jshi.situation import place_recall

    def patterned(mode):
        img = Image.new('RGB', (16, 16))
        for y in range(16):
            for x in range(16):
                if mode == 'left_right':
                    v = 40 if x < 8 else 180
                elif mode == 'left_right_shift':
                    v = 45 if x < 8 else 178
                else:
                    v = 40 if y < 8 else 180
                img.putpixel((x, y), (v, v, v))
        buf = BytesIO()
        img.save(buf, format='JPEG')
        return buf.getvalue()

    store = SituationStore(tmp_path / 'recall_cache.db')
    with store._transaction() as db:
        journal.initialize(db)
    img_a = patterned('left_right')
    img_a_near = patterned('left_right_shift')
    img_b = patterned('top_bottom')
    with store._transaction(write=True) as db:
        ident = db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category) values('s','place','one','书房','房间')"
        ).lastrowid
        journal.save_pixels(db, 's', {'ref1': img_a, 'ref2': img_b, 'ref3': img_a_near, 'f1': img_a, 'f2': img_a_near, 'f3': img_b})
        place_recall.remember(
            db, ident, 's',
            [{'source': '慢看', 'text': '左侧书柜', 'meta': journal.pack({'evidence': ['ref1']})},
             {'source': '慢看', 'text': '上下分隔', 'meta': journal.pack({'evidence': ['ref2']})}],
        )

    calls = 0

    def decide(prompt, *, material, images, response_schema):
        nonlocal calls
        calls += 1
        return {'首图范围': '室内', '所在': 'L1', '证据判断': '支持', '支持与反证': '书柜位置吻合'}

    r1 = place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '书柜', 'captured': 100.0},
        {'evidence': ['f1'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 1 and r1['recognized_unit'] == 'one'

    # Stationary near-identical view within the cooldown reuses cache.
    r2 = place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '书柜', 'captured': 108.0},
        {'evidence': ['f2'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 1 and r2 == r1

    # A different view and description require a new comparison.
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': 112.0},
        {'evidence': ['f3'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 2

    # Urgent / sudden scene change bypasses cache even with identical pixels.
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': 115.0},
        {'evidence': ['f3'], 'capture_id': 'cap1', 'urgent': True}, decide,
    )
    assert calls == 3
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': 116.0},
        {'evidence': ['f3'], 'capture_id': 'cap1', 'trigger': '突然换场'}, decide,
    )
    assert calls == 4

    # The former 30-second expiry must not cause a repeat comparison.
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': 146.0},
        {'evidence': ['f3'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 4
    expiry = 116.0 + place_recall.RECALL_COOLDOWN_S  # last comparison was the scene change
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': expiry},
        {'evidence': ['f3'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 5

    # Adding a new reference view invalidates the cached signature.
    with store._transaction(write=True) as db:
        place_recall.remember(
            db, ident, 's',
            [{'source': '慢看', 'text': '另一角度', 'meta': journal.pack({'evidence': ['ref3']})}],
        )
    place_recall.recognize(
        store, 's', {'source': '慢看', 'text': '桌面', 'captured': expiry + 1},
        {'evidence': ['f3'], 'capture_id': 'cap1'}, decide,
    )
    assert calls == 6


def test_environment_field_budget_retry_general_path(tmp_path, monkeypatch):
    from jshi.core import params

    monkeypatch.setattr(params, 'environment_field_budget_chars', lambda: 140)
    store = SituationStore(tmp_path / 'budget_general.db')
    seen = []

    def ask(prompt, *, material, response_schema):
        seen.append(dict(material))
        assert '环境场字数' in material
        assert material['环境场字数']['总字数上限'] == 140
        key = next(iter(material['新材料']))
        if len(seen) == 1:
            return {
                key: [
                    {
                        '操作': '新增', '目标': '新', '类别': '所在与所见',
                        '对象': '书房场景',
                        '内容': '这是一段很长的环境描述，用来触发渲染后的总字数预算超出限制，并检查程序会触发一次带字数复核的重试。' * 2,
                        '依据': [key], '依据性质': '自述', '缺口': '',
                        '原话作用': '说明或确认', '对方原话': '我们在书房里看书。',
                        '细项': {}, '关联经过': [],
                    }
                ]
            }
        review = material['字数复核']
        assert review['总字数上限'] == 140
        assert review['预计总字数'] > 140
        assert review['超出字数'] == review['预计总字数'] - 140
        return {
            key: [
                {
                    '操作': '新增', '目标': '新', '类别': '所在与所见',
                    '对象': '书房', '内容': '书房内有书柜与桌椅。',
                    '依据': [key], '依据性质': '自述', '缺口': '',
                    '原话作用': '说明或确认', '对方原话': '我们在书房里看书。',
                    '细项': {}, '关联经过': [],
                }
            ]
        }

    worker = EnvironmentField(store, ask, None)
    worker.close()
    worker.submit(
        'stone', 'sess', '交谈陈述', 'u1', 10.0,
        {PLACE: '我们在书房里看书。', 'speaker': 'lux', 'speaker_confirmed': True},
    )
    with store._transaction() as db:
        pending = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
    worker._settle('stone', pending)
    assert len(seen) == 2
    assert '字数复核' not in seen[0]
    assert '字数复核' in seen[1]
    with store._transaction() as db:
        facts = list(db.execute("select owner, text from field_facts where active=1"))
    assert len(facts) == 1 and facts[0]['owner'] == '书房'


def test_unchanged_over_budget_field_does_not_trigger_a_second_call(tmp_path, monkeypatch):
    from jshi.core import params

    store = SituationStore(tmp_path / 'unchanged.db')
    seen = []

    def ask(prompt, *, material, response_schema):
        seen.append(material)
        key = next(iter(material['新材料']))
        return {key: [{'操作':'不写', '依据':[key]}]}

    worker = EnvironmentField(store, ask, None)
    worker.close()
    monkeypatch.setattr(params, 'environment_field_budget_chars', lambda: 10)
    with store._transaction(write=True) as db:
        db.execute("insert into field_facts(subject,session,version,kind,owner,text,gap,captured,sources,active) "
                   "values('stone','visit',1,'物品与状况','','入口有一排衣架','',9,'[]',1)")
    worker.submit('stone', 'visit', '交谈陈述', 'u1', 10.0,
                  {PLACE:'入口有一排衣架', 'speaker':'lux', 'speaker_confirmed':True})
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
    worker._settle('stone', rows)
    assert seen[0]['环境场字数']['当前总字数'] > 10
    assert len(seen) == 1


def test_environment_field_budget_retry_general_never_loops_and_falls_back(tmp_path, monkeypatch):
    from jshi.core import params

    monkeypatch.setattr(params, 'environment_field_budget_chars', lambda: 100)
    store = SituationStore(tmp_path / 'budget_fallback.db')
    calls = 0

    def ask_fail_retry(prompt, *, material, response_schema):
        nonlocal calls
        calls += 1
        key = next(iter(material['新材料']))
        if calls == 2:
            raise RuntimeError('retry boom')
        return {
            key: [
                {
                    '操作': '新增', '目标': '新', '类别': '所在与所见',
                    '对象': '客厅', '内容': '客厅有沙发茶几与落地窗，光线充足，地面整洁。' * 2,
                    '依据': [key], '依据性质': '自述', '缺口': '',
                    '原话作用': '说明或确认', '对方原话': '客厅沙发在这里。',
                    '细项': {}, '关联经过': [],
                }
            ]
        }

    worker = EnvironmentField(store, ask_fail_retry, None)
    worker.close()
    worker.submit(
        'stone', 'sess', '交谈陈述', 'u1', 10.0,
        {PLACE: '客厅沙发在这里。', 'speaker': 'lux', 'speaker_confirmed': True},
    )
    with store._transaction() as db:
        pending = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
    worker._settle('stone', pending)
    assert calls == 2
    with store._transaction() as db:
        facts = list(db.execute("select owner from field_facts where active=1"))
    assert len(facts) == 1 and facts[0]['owner'] == '客厅'

    # Still over budget on retry -> never loops past 2 calls, keeps smaller answer.
    calls = 0

    def ask_still_over(prompt, *, material, response_schema):
        nonlocal calls
        calls += 1
        key = next(iter(material['新材料']))
        text = 'A' * 180 if calls == 1 else 'B' * 220
        return {
            key: [
                {
                    '操作': '新增', '目标': '新', '类别': '所在与所见',
                    '对象': '餐厅', '内容': text,
                    '依据': [key], '依据性质': '自述', '缺口': '',
                    '原话作用': '说明或确认', '对方原话': '这里是餐厅。',
                    '细项': {}, '关联经过': [],
                }
            ]
        }

    worker2 = EnvironmentField(store, ask_still_over, None)
    worker2.close()
    worker2.submit(
        'stone', 'sess2', '交谈陈述', 'u2', 20.0,
        {PLACE: '这里是餐厅。', 'speaker': 'lux', 'speaker_confirmed': True},
    )
    with store._transaction() as db:
        pending = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
    worker2._settle('stone', pending)
    assert calls == 2
    with store._transaction() as db:
        row = db.execute("select text from field_facts where session='sess2' and active=1").fetchone()
    assert row['text'] == 'A' * 180


def test_environment_field_budget_retry_visual_preserves_original_descriptions(tmp_path, monkeypatch):
    from jshi.core import params
    from jshi.situation.field_protocol import KINDS

    monkeypatch.setattr(params, 'environment_field_budget_chars', lambda: 120)
    store = SituationStore(tmp_path / 'budget_visual.db')
    seen_quotes = []

    def ask(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_visual_facts'
        assert '环境场字数' in material
        seen_quotes.append(dict(material['引文']))
        quote = next(iter(material['引文']))
        result = {k: [] for k in KINDS}
        if len(seen_quotes) == 1:
            result['所在与所见'] = [
                {
                    '处置': '新增', '引文': quote, '对象': '书房场景',
                    '内容': '画面中是一间宽敞明亮的书房，靠墙摆着高层木质书架，桌上有台灯与电脑。' * 2,
                    '性质': '目击', '缺口': '',
                }
            ]
        else:
            assert '字数复核' in material
            result['所在与所见'] = [
                {
                    '处置': '新增', '引文': quote, '对象': '书房',
                    '内容': '书房有书架和书桌。',
                    '性质': '目击', '缺口': '',
                }
            ]
        return result

    worker = EnvironmentField(store, ask, None)
    worker.close()
    worker.submit(
        'stone', 'vis', '快看', 'f1', 10.0,
        {PLACE: '书房靠墙有书架，桌上有台灯。', 'evidence': ['f1'], 'observed_since': 10.0, 'sample_frame': 'f1'},
    )
    with store._transaction() as db:
        pending = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
    worker._settle('stone', pending)
    assert len(seen_quotes) == 2
    assert seen_quotes[0] == seen_quotes[1] and seen_quotes[1]
    with store._transaction() as db:
        row = db.execute("select owner, text from field_facts where active=1").fetchone()
    assert row['owner'] == '书房' and row['text'] == '书房有书架和书桌。'


def test_place_recall_basis_is_compacted_before_entering_field_organizer():
    from jshi.situation import place_recall
    from jshi.situation.environment import _compact_place_basis

    assert '不超过50字' in place_recall.TASK
    unmatched = {
        'recognized_unit': '',
        'unit_name': '',
        'unit_basis': '当前原图显示门框与走廊，与L1参考图1、L2参考图1、L3参考图2均不吻合。' * 4,
    }
    assert _compact_place_basis(unmatched) == '与已有地点参考图未吻合，暂未认出具体地点'

    matched = {
        'recognized_unit': 'unit-1',
        'unit_name': '书房',
        'unit_basis': '与L1参考图1中的浅色书架及L2窗框位置高度吻合，' + '布局与灯具方向完全一致。' * 5,
    }
    compacted = _compact_place_basis(matched)
    assert len(compacted) <= 80
    assert 'L1' not in compacted and 'L2' not in compacted
    assert '已有参考图' in compacted
