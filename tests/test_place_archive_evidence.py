"""Archive admission and visual verification use only isolated, synthetic observations."""

from io import BytesIO

from PIL import Image
import pytest

from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.models.schema_check import validate
from jshi.situation import field_archive, field_experience as experience, field_journal as journal
from jshi.situation import field_places, field_protocol as protocol, place_evidence as evidence, place_segments as segments
from jshi.situation.store import SituationStore

SUBJECT = 'stone'
SCENE = '入口左侧为落地窗，门对面有柜子。'


@pytest.fixture
def store(tmp_path):
    value = SituationStore(tmp_path / 'test.db')
    with value._transaction(write=True) as db:
        journal.initialize(db)
    return value


def observe(db, i, *, text=SCENE, color='green', session='s', source='慢看', extra=None):
    frame = f'private-frame-{i}'
    meta = {'sample_frame':frame, 'evidence':[frame], **(extra or {})}
    db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                  values(?,?,?,?,?,'所处环境',?,?,?,?,'field',0,1)""",
               (i, SUBJECT, session, source, str(i), i, i, text, journal.pack(meta)))
    if source not in evidence.VISUAL:
        return
    segments.observe(db, SUBJECT, session, i, i, source, frame, text, meta)
    if color:
        data = BytesIO()
        Image.new('RGB', (32, 32), color).save(data, 'JPEG', comment=b'private-camera-label')
        journal.save_pixels(db, SUBJECT, {frame:data.getvalue()})


def version(db, ids, number=1):
    change = dict(处置='新增', 类别='所在与所见', 事实=number, 内容=SCENE, 依据=ids)
    db.execute("insert into field_versions values(?,?,'s',1,?,?)",
               (SUBJECT, number, journal.pack([change]), journal.pack(ids)))


def new(**kwargs):
    return {'V1':[{**dict(档案='新地点', 操作='新增', 目标='新', 类别='概况', 内容=SCENE, 依据=['V1'],
                           场所概念词='房间', 单列理由='独立围合空间'), **kwargs}]}


def test_contract_has_no_shortcut_for_unconfirmed_places():
    schema = protocol.archive_schema('place', ['V1'], ['L1'], [])['schema']
    validate(new(), schema)
    for key in ('场所概念词','单列理由'):
        answer = new()
        del answer['V1'][0][key]
        with pytest.raises(ValueError):
            validate(answer, schema)
    with pytest.raises(ValueError):
        validate(new(单列理由='我确定'), schema)
    validate({'V1':[dict(档案='L1', 操作='新增', 目标='新', 类别='概况', 内容=SCENE, 依据=['V1'])]}, schema)


@pytest.mark.parametrize('extra,expected', [
    ('', ['独立围合空间']), ('交谈陈述', ['独立围合空间', '用户明确单独指代']),
    ('慢看', ['独立围合空间', '多次独立活动功能区'])
])
def test_archive_only_offers_reasons_possible_from_this_batch(store, extra, expected):
    with store._transaction(write=True) as db:
        observe(db, 1)
        if extra:
            observe(db, 2, text='这是厨房。', session='next', source=extra)
        version(db, [1, 2] if extra else [1])
    seen = []
    def ask(prompt, *, material, response_schema):
        branches = response_schema['schema']['properties']['V1']['items']['anyOf']
        seen.extend(branches[-1]['properties']['单列理由']['enum'])
        return {'V1':[dict(操作='跳过', 依据=['V1'])]}
    experience.review(store, SUBJECT, ask)
    assert seen == expected


@pytest.mark.parametrize('idea,reason,text', [
    ('水池旁','独立围合空间',SCENE), ('门框边','独立围合空间',SCENE), ('lux','独立围合空间',SCENE),
    ('房间','独立围合空间','只有一扇木门。'), ('厨房','用户明确单独指代',SCENE),
    ('操作区','多次独立活动功能区','有人在水池旁洗菜。'), ('厨房','我确信',SCENE),
])
def test_free_text_and_unproven_reasons_are_insufficient(store, idea, reason, text):
    with store._transaction(write=True) as db:
        observe(db, 1, text=text)
        version(db, [1])
    experience.review(store, SUBJECT, lambda *a, **kw:new(场所概念词=idea, 单列理由=reason))
    with store._transaction() as db:
        assert not db.execute('select id from field_profiles').fetchone()
        assert not field_archive.due(db)


def test_grounded_new_room_uses_segment_home_and_remains_anonymous(store):
    with store._transaction(write=True) as db:
        home = field_places.new_unit(db, SUBJECT, category='住宅')
        observe(db, 1, extra={'recognized_unit':'old', 'unit_name':'旧错误房间'})
        observe(db, 2, source='人物')
        segments.attach(db, SUBJECT, [1], home)
        version(db, [1, 2])
    calls = []
    def ask(prompt, *, material, response_schema):
        calls.append(prompt)
        assert material['档案'] == {}
        assert list(material['原描述']) == ['E1']
        assert material['原描述']['E1']['观察段'] == 'S1'
        return new(称呼='禁止命名')
    experience.review(store, SUBJECT, ask)
    experience.review(store, SUBJECT, ask)
    assert calls == [protocol.ARCHIVE_PLACE]
    with store._transaction(write=True) as db:
        room = segments.owner(db, SUBJECT, 1)
        assert room['home'] == home and room['room'] and not room['room_name']
        assert field_places.unit(db, SUBJECT, room['room'])['category'] == '房间'
        assert db.execute('select basis from field_experiences').fetchone()[0] == '[1]'
        assert len(experience.profile_entries(db, room['room'])) == 1
        segments.undo(db, SUBJECT, {1:room['revision']}, '撤回错误归属')
        assert not experience.profile_entries(db, room['room'])
        assert not experience.recall(db, SUBJECT, [('place',room['room_anchor'])])[0]['经验条目']


@pytest.mark.parametrize('words,expected', [('这是厨房。', 1), ('这是厨房吗？', 0), ('这里不是厨房。', 0),
                                            ('匠石回复：这里是厨房。', 0)])
def test_explicit_reason_requires_actual_statement(store, words, expected):
    with store._transaction(write=True) as db:
        observe(db, 1)
        observe(db, 2, source='交谈陈述', text=words)
        version(db, [1, 2])
    experience.review(store, SUBJECT, lambda *a, **k:new(场所概念词='厨房', 单列理由='用户明确单独指代'))
    with store._transaction() as db:
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == expected


@pytest.mark.parametrize('session,color,expected', [('s','red',0),('next','green',0),('next','red',1)])
def test_repeated_activity_needs_different_visits_and_originals(store, session, color, expected):
    with store._transaction(write=True) as db:
        observe(db, 1, text='一人在水池旁洗菜。')
        observe(db, 2, text='有人在水池旁洗菜。', session=session, color=color)
        version(db, [1, 2])
    experience.review(store, SUBJECT, lambda *a, **k:new(场所概念词='操作区', 单列理由='多次独立活动功能区',
                                                         内容='水池旁常有人洗菜'))
    with store._transaction() as db:
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == expected


def facts(n=1):
    return {**{f'图{i+1}':dict(固定参照=['窗','门'], 位置关系=['窗在门左侧'], 可辨程度='清楚') for i in range(n)},
            '空间关系':'同处' if n == 2 else '无法确定', '依据':['窗在门左侧'] if n == 2 else []}


def test_conflict_checks_originals_once_and_keeps_results_separate(store):
    with store._transaction(write=True) as db:
        for i, color in enumerate(['red','blue'],1):
            observe(db, i, color=color, text='曾经误认过的红灯', session=str(i))
            room = field_places.new_unit(db, SUBJECT, category='房间')
            field_places.bind(db, SUBJECT, room, f'私密旧名{i}', [i])
            segments.attach(db, SUBJECT, [i], room)
        version(db, [1, 2])
    calls = []
    def ask(prompt, *, material, response_schema, images=()):
        calls.append(prompt)
        if not images:
            return {'V1':[dict(操作='跳过', 依据=['V1'])]}
        assert material == {'图序':['图1','图2']}
        assert [label for label, _ in images] == material['图序']
        assert all(b'private' not in data for _, data in images)
        assert '私密旧名' not in str((material, prompt)) and '红灯' not in str((material, prompt))
        return facts(2)
    for _ in range(3):
        experience.review(store, SUBJECT, ask)
    assert calls == [protocol.ARCHIVE_PLACE, protocol.ARCHIVE_PLACE_IMAGES]
    with store._transaction(write=True) as db:
        ident = evidence.queue(db, SUBJECT, [2, 1])
        assert evidence.latest(db, SUBJECT) == [dict(id=ident, input_ids=[1, 2], facts=facts(2))]
        assert not evidence.read(db, 'other', ident)
        assert not db.execute('select 1 from field_experiences').fetchone()
        assert not field_archive.due(db)
        evidence.revoke(db, SUBJECT, ident, '人工撤回')
        assert not evidence.read(db, SUBJECT, ident)
        assert not evidence.latest(db, SUBJECT)
        assert evidence.queue(db, SUBJECT, [1, 2]) == ident
        assert evidence.status(db, SUBJECT, ident) == '已撤回'


@pytest.mark.parametrize('failure', ['missing','text-only','invalid','timeout','revoke','busy'])
def test_evidence_is_fail_closed_without_hot_retry(store, failure):
    with store._transaction(write=True) as db:
        observe(db, 1, color=None if failure == 'missing' else 'red')
        ident = evidence.queue(db, SUBJECT, [1])
    calls = []
    def ask(prompt, *, images, **kwargs):
        calls.append(prompt)
        if failure == 'text-only':
            raise TypeError('images')
        if failure == 'invalid':
            return {'图1':{'固定参照':['猜测的内容']}}
        if failure == 'timeout':
            raise TimeoutError()
        if failure == 'busy':
            raise LocalQueueBusy(1)
        with store._transaction(write=True) as db:
            db.execute('delete from field_frames')
        return facts()
    for _ in range(2):
        experience.review(store, SUBJECT, ask)
    assert len(calls) == int(failure != 'missing')
    with store._transaction() as db:
        assert not evidence.read(db, SUBJECT, ident)
        assert not evidence.latest(db, SUBJECT)
        assert not field_archive.due(db)
        expected = {'missing':'待补证', 'revoke':'已撤回', 'busy':'待处理'}.get(failure, '失败待复核')
        assert evidence.status(db, SUBJECT, ident) == expected


def test_withdrawn_or_reassigned_during_text_call_cannot_attach(store):
    with store._transaction(write=True) as db:
        observe(db, 1)
        version(db, [1])
    def ask(*args, **kwargs):
        with store._transaction(write=True) as db:
            segments.revise(db, SUBJECT, {1:0}, None, [1], '本帧所指待核')
        return new()
    experience.review(store, SUBJECT, ask)
    with store._transaction(write=True) as db:
        assert not db.execute('select 1 from field_profiles').fetchone()
        assert not db.execute('select 1 from field_place_views').fetchone()
        with pytest.raises(ValueError):
            evidence.queue(db, SUBJECT, [1])


def test_imported_duplicate_pixels_do_not_create_a_second_room_or_starve_future_updates(store):
    with store._transaction(write=True) as db:
        observe(db, 1)
        version(db, [1])
    experience.review(store, SUBJECT, lambda *a, **k:new())
    with store._transaction(write=True) as db:
        observe(db, 2, session='next')
        version(db, [2], 2)
    experience.review(store, SUBJECT, lambda *a, **k:new())
    with store._transaction(write=True) as db:
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == 1
        assert not segments.owner(db, SUBJECT, 2)['room']
        assert db.execute('select status from field_review_items where version=2').fetchone()[0] == '待补证'
        check, = db.execute('select id from field_place_evidence')
        assert evidence.status(db, SUBJECT, check[0]) == '待处理'
        assert field_archive.due(db)
    experience.review(store, SUBJECT, lambda *a, **k:facts())
    with store._transaction(write=True) as db:
        assert evidence.read(db, SUBJECT, check[0]) == facts()
        assert not field_archive.due(db)
        db.execute('create table if not exists withdrawn_frames(subject text, frame text)')
        db.execute("insert into withdrawn_frames values('stone','private-frame-2')")
        assert not evidence.read(db, SUBJECT, check[0])
        assert not evidence.latest(db, SUBJECT)


@pytest.mark.parametrize('cut', [True, False])
def test_unassigned_look_cannot_inherit_room_from_a_sibling_revision(store, cut):
    with store._transaction(write=True) as db:
        observe(db, 1)
        first = field_places.new_unit(db, SUBJECT, category='房间')
        segments.attach(db, SUBJECT, [1], first)
        observe(db, 2, color='red', extra={'trigger':'突然换场'} if cut else {})
        version(db, [1, 2])
    def ask(prompt, *, material, response_schema):
        assert material['原描述']['E1']['已关联档案'] == ['L1']
        assert material['原描述']['E2']['已关联档案'] == []
        return {'V1':[dict(档案='L1', 操作='新增', 目标='新', 类别='概况', 内容='旧物件', 依据=['V1'])]}
    experience.review(store, SUBJECT, ask)
    with store._transaction() as db:
        assert not segments.owner(db, SUBJECT, 2)['room']
        assert not db.execute('select 1 from field_experiences').fetchone()
        assert not db.execute('select 1 from field_place_views').fetchone()


def test_sibling_entry_cannot_smuggle_old_furnishings_into_new_room(store):
    with store._transaction(write=True) as db:
        observe(db, 1)
        version(db, [1])
    def ask(*a, **kw):
        return {'V1':new()['V1'] + new(内容='天花板悬挂红色葫芦')['V1']}
    experience.review(store, SUBJECT, ask)
    with store._transaction() as db:
        assert [r[0] for r in db.execute('select content from field_experiences')] == [SCENE]
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == 1


@pytest.mark.parametrize('selfie', [True,False])
def test_selfie_and_partial_hall_are_not_independent_rooms(store, selfie):
    with store._transaction(write=True) as db:
        observe(db,1,text=SCENE if selfie else '入口左侧为墙面，右侧为门，门对面为通道。',
                extra={'tracks':[{'box':[0.1,0,0.9,1]}]} if selfie else {})
        version(db,[1])
    experience.review(store,SUBJECT,lambda *a,**kw:new(场所概念词='房间' if selfie else '门厅',单列理由='独立围合空间'))
    with store._transaction() as db:
        assert not db.execute('select id from field_profiles').fetchone()
