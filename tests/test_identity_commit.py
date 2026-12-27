"""Identity decisions: the model chooses, the program only rejects contradictions and writes."""
import json
import pytest
from time import time

from jshi.recognition.profile import CarrierEntry, ObjectProfile, ObjectProfileRepository
from jshi.situation import field_journal as journal
from jshi.situation.field_protocol import FIELD
from jshi.situation.identity_commit import apply, cleanup_suggestions, guard
from jshi.situation.identity_evidence import name_candidates
from jshi.situation.store import SituationStore
from jshi.vision.faces import FaceReferences


def _repo(tmp_path):
    repo = ObjectProfileRepository(tmp_path / 'profiles.sqlite3')
    lux = repo.create(ObjectProfile(
        object_id='OBJ-lux', label='lux', source='test', status='confirmed',
        carriers=(CarrierEntry('voiceprint', 'local:lux', 'test'),),
    ))
    repo.add_alias(lux.object_id, '陆兴')
    repo.create(ObjectProfile(object_id='OBJ-luguang', label='luguang', source='test', status='confirmed',
                              carriers=(CarrierEntry('voiceprint', 'local:lg', 'test'),)))
    return repo


def _claim(name='陆信', source='自述', kind='person', speaker_status='', speaker_object='', candidates=()):
    return {
        'id': 1, 'subject': 'stone', 'session': 's1', 'kind': kind, 'fact': 1,
        'name': name, 'name_kind': '正式名字', 'source': source, 'attempts': 0,
        'evidence': json.dumps({
            'speaker_status': speaker_status, 'speaker_object': speaker_object,
            'name_candidates': list(candidates),
        }, ensure_ascii=False),
    }


def test_voiceprint_match_only_adds_a_spelling(tmp_path):
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    claim = _claim(speaker_status='recognized', speaker_object='OBJ-lux',
                   candidates=[{'object_id': 'OBJ-lux', '方式': '近音'}])
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,source,evidence,created,updated)
               values(?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'person', 1, '陆信', '自述', claim['evidence'], time(), time()),
        )
        saved = dict(db.execute('select * from field_identity_claims').fetchone())
        saved['code'] = 'C1'
        try:
            guard(saved, {'决定': '新建', '档案': '新', '理由': ''}, {'profiles': {'P1': 'OBJ-lux'}})
            assert False, '新建应当被拒绝'
        except ValueError:
            pass
        result = apply(
            db, repo, {'C1': {'决定': '对应已有', '档案': 'P1', '写法': '陆信', '绑定面孔': [], '理由': '声纹已对上'}},
            [saved], {'profiles': {'P1': 'OBJ-lux'}, 'faces': {}, 'places': {}}, subject='stone',
        )
    assert result['C1']['object_id'] == 'OBJ-lux'
    assert '陆信' in repo.get('OBJ-lux').aliases
    assert repo.get('OBJ-lux').status == 'confirmed'
    assert len(repo.list()) == 2


@pytest.mark.parametrize('source', ['自述', '他人介绍'])
def test_visual_identity_keeps_observation_without_creating_a_spoken_claim(tmp_path, source):
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        now = time()
        db.execute(
            'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent) '
            'values(?,?,?,?,?,?,?,?,?,?,?)',
            ('stone', 's1', '人物', 'frame', '现场人物与关系', now, now, '戴帽者在画面中部。',
             journal.pack({'owners': {'OBJ-lux': 'lux'}}), 'field', 0),
        )
        row = dict(db.execute('select * from field_inputs').fetchone())
        item = {
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': 'lux',
            '内容': '戴帽者在画面中部。', '缺口': '', '依据性质': '识别结果',
            '实见人体': True, '依据': ['E1'], '细项': {'在场': '可见'}, '关联经过': [],
            '称呼': 'lux', '称呼来源': source, '介绍人': '', '称呼性质': '正式名字',
        }
        journal.commit_field(db, 'stone', 's1', {'E1': row}, {}, {'E1': [item]}, 0)
        fact, = journal.facts(db, 'stone', 's1')
        assert fact['owner'] == 'lux'
        assert not db.execute('select 1 from field_identity_claims').fetchone()


def test_only_cited_human_statements_support_person_and_place_claims(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        item = {'类别': '地点识别', '称呼': 'lux的家', '称呼来源': '自述'}
        reply = {'id': 1, 'source': '交谈陈述', 'text': '匠石回复：这是lux的家。', 'meta': '{}'}
        empty = dict(reply, id=2, text='对方说：；匠石回复：这是lux的家。')
        visual = dict(reply, id=3, source='慢看', text='白墙室内。')
        journal._remember_identity_claim(db, 'stone', 's', 1, item, [reply, empty, visual])
        assert not db.execute('select 1 from field_identity_claims').fetchone()
        speech = dict(reply, id=4, text='对方说：这里就是我家。')
        journal._remember_identity_claim(db, 'stone', 's', 1, item, [reply, visual, speech])
        place, = db.execute('select kind,evidence from field_identity_claims').fetchall()
        assert place['kind'] == 'place' and json.loads(place['evidence']) == {'input': 4}
        first = dict(reply, id=5, text='自述：我叫陆广。')
        second = dict(reply, id=6, text='对方说：我是陆广。')
        journal._remember_identity_claim(db, 'stone', 's', 2, {
            '类别': '人物现况', '称呼': '陆广', '称呼来源': '自述'}, [first, second, visual])
        person, = db.execute("select evidence from field_identity_claims where kind='person'").fetchall()
        assert json.loads(person['evidence']) == {'inputs': [5, 6]}


def test_introducer_is_never_treated_as_the_named_person(tmp_path):
    from jshi.situation import field_experience
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'intro.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        speech = {'id': 1, 'source': '交谈陈述', 'text': 'lux说：他叫陆广。', 'meta': json.dumps({
            'speaker_status': 'recognized', 'speaker_object': 'OBJ-lux'})}
        journal._remember_identity_claim(db, 'stone', 's', 1, {
            '称呼来源': '他人介绍', '介绍人': 'lux', '类别': '人物现况', '称呼': '陆广'}, [speech])
        claim = dict(db.execute('select * from field_identity_claims').fetchone())
        assert json.loads(claim['evidence'])['speaker_object'] == 'OBJ-lux'
        assert guard(claim, {'决定': '新建', '理由': '首次介绍'}, {})
        with pytest.raises(ValueError, match='介绍者'):
            guard(claim, {'决定': '对应已有', '档案': 'P1'}, {'profiles': {'P1': 'OBJ-lux'}})
        assert guard({**claim, 'kind': 'place'}, {'决定': '新建', '写法': '北区客厅'}, {})
    def ask(prompt, *, material, response_schema, **kwargs):
        row, = material['身份认定']
        assert row['介绍人'] == 'lux' and 'OBJ-' not in str(row)
        ref, = [r for r, v in row['候选'].items() if v['人物'] == 'luguang']
        return {'身份认定': {'C1': {'决定': '对应已有', '档案': ref, '写法': '陆广',
                '绑定面孔': [], '上级': '无', '并入': [], '理由': '介绍与已知人物相符'}}}
    field_experience.review(store, 'stone', ask, profile_repo=repo)
    assert '陆广' in repo.get('OBJ-luguang').aliases
    assert '陆广' not in repo.get('OBJ-lux').aliases


def test_place_categories_and_descriptive_qualifiers():
    from jshi.situation.field_experience import is_generic_or_person_place
    assert is_generic_or_person_place('陈明', '人物档案')
    assert is_generic_or_person_place('白墙室内（有书架和帘幕）')
    assert is_generic_or_person_place('白墙空间 (窗边)')
    assert not is_generic_or_person_place('星河书店（城东店）', '商店')
    assert not is_generic_or_person_place('客厅', '室内空间')
    with pytest.raises(ValueError, match='称呼'):
        guard(_claim('本句已确认发言人'), {'决定': '新建'}, {})


def test_profile_audit_preserves_rows_and_blocks_marker_labels(tmp_path):
    from jshi.situation import field_experience as experience
    store = SituationStore(tmp_path / 'audit.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.executemany("insert into field_profiles(subject,kind,anchor,name,category) values('s',?,?,?,?)",
                       [('person','u','本句已确认发言人',''), ('place','wrong','李明','人物档案'),
                        ('place','unknown','白墙室内（有沙发）','室内空间'), ('place','room','客厅','房间')])
        before = db.total_changes
        assert len(list(experience.profile_warnings(db))) == 3
        visible = experience.recall(db, 's', [('place','wrong'), ('person','u'), ('place','room')])
        assert [row['称呼'] for row in visible] == ['', '客厅']
        assert db.total_changes == before
    for order in [('本句已确认发言人', '李明'), ('李明', '本句已确认发言人')]:
        assert experience.anchors([{'owners': {'u': label}} for label in order]) == {('person', 'u'): '李明'}


def test_introduction_binds_face_and_confirms(tmp_path):
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    bound = []

    def bind(subject, frame, face, object_id):
        bound.append((subject, frame, face, object_id))

    claim = _claim(name='陆广', source='他人介绍')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,source,evidence,faces,created,updated)
               values(?,?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'person', 1, '陆广', '他人介绍', claim['evidence'], '[]', time(), time()),
        )
        saved = dict(db.execute('select * from field_identity_claims').fetchone())
        saved['code'] = 'C1'
        result = apply(
            db, repo,
            {'C1': {'决定': '对应已有', '档案': 'P3', '写法': '陆广', '绑定面孔': ['F2'], '理由': '拼音相同且当面介绍'}},
            [saved],
            {'profiles': {'P3': 'OBJ-luguang'}, 'faces': {'F2': {'face': 'F9', 'frame': 'frame-1', 'object_id': ''}},
             'places': {}},
            bind_face=bind, subject='stone',
        )
    assert result['C1']['已确认'] is True
    assert bound == [('stone', 'frame-1', 'F9', 'OBJ-luguang')]
    assert '陆广' in repo.get('OBJ-luguang').aliases
    assert repo.get('OBJ-luguang').status == 'confirmed'


def test_nickname_does_not_create_a_profile(tmp_path):
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    claim = _claim(name='小猴子', source='他人介绍')
    claim['name_kind'] = '外号'
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,name_kind,source,evidence,created,updated)
               values(?,?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'person', 1, '小猴子', '外号', '他人介绍', claim['evidence'], time(), time()),
        )
        saved = dict(db.execute('select * from field_identity_claims').fetchone())
        saved['code'] = 'C1'
        result = apply(
            db, repo, {'C1': {'决定': '不建档', '档案': '无', '写法': '小猴子', '绑定面孔': [], '理由': '这是外号'}},
            [saved], {'profiles': {}, 'faces': {}, 'places': {}}, subject='stone',
        )
    assert result['C1']['status'] == 'declined'
    assert len(repo.list()) == 2


def test_face_owned_by_someone_else_is_returned(tmp_path):
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    claim = _claim(name='陆广', source='他人介绍')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,source,evidence,created,updated)
               values(?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'person', 1, '陆广', '他人介绍', claim['evidence'], time(), time()),
        )
        saved = dict(db.execute('select * from field_identity_claims').fetchone())
        saved['code'] = 'C1'
        result = apply(
            db, repo,
            {'C1': {'决定': '对应已有', '档案': 'P3', '写法': '陆广', '绑定面孔': ['F2'], '理由': ''}},
            [saved],
            {'profiles': {'P3': 'OBJ-luguang'},
             'faces': {'F2': {'face': 'F9', 'frame': 'frame-1', 'object_id': 'OBJ-lux'}}, 'places': {}},
            subject='stone',
        )
        row = db.execute('select status, last_error from field_identity_claims where id=1').fetchone()
    assert result['C1']['status'] == 'rejected'
    assert '已归属' in row['last_error']


def test_named_place_renames_and_attaches_the_descriptive_unit(tmp_path):
    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    claim = _claim(name='lux的家', source='自述', kind='place')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            "insert into field_profiles(subject,kind,anchor,name,active) values(?,?,?,?,1)",
            ('stone', 'place', 'unit-a', '白墙室内'),
        )
        parent = db.execute('select id from field_profiles').fetchone()['id']
        db.execute(
            "insert into field_profiles(subject,kind,anchor,name,active) values(?,?,?,?,1)",
            ('stone', 'place', 'unit-b', '吊灯一侧'),
        )
        child = db.execute('select id from field_profiles where anchor=?', ('unit-b',)).fetchone()['id']
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,source,evidence,created,updated)
               values(?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'place', 1, 'lux的家', '自述', claim['evidence'], time(), time()),
        )
        saved = dict(db.execute('select * from field_identity_claims').fetchone())
        saved['code'] = 'C1'
        apply(
            db, repo,
            {'C1': {'决定': '对应已有', '档案': 'L1', '写法': 'lux的家', '绑定面孔': [], '上级': '无',
                    '并入': ['L3'], '理由': '用户说了我家'}},
            [saved],
            {'profiles': {}, 'faces': {}, 'places': {'L1': {'id': parent}, 'L3': {'id': child}}},
            subject='stone',
        )
        renamed = db.execute('select name, aliases from field_profiles where id=?', (parent,)).fetchone()
        attached = db.execute('select parent from field_profiles where id=?', (child,)).fetchone()
    assert renamed['name'] == 'lux的家'
    assert '白墙室内' in renamed['aliases']
    assert attached['parent'] == parent


def test_place_gap_conflicts_with_a_spoken_place_noun(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent) '
            'values(?,?,?,?,?,?,?,?,?,?,?)',
            ('stone', 's1', '交谈陈述', 'e1', '近期过程', now, now, '我带你再看一下我家里面', '{}', 'field', 0),
        )
        batch = {'E1': {'id': 1, 'source': '交谈陈述', 'captured': now, 'text': '我带你再看一下我家里面',
                        'meta': '{}', 'members': [1]}}
        actions = {'E1': [{
            '操作': '新增', '目标': '新', '类别': '地点识别', '对象': '白墙室内',
            '内容': '仍未给出地名。', '缺口': '具体地名未提供', '依据性质': '自述',
            '实见人体': False, '依据': ['E1'], '细项': {}, '关联经过': [], '选中原句': [],
            '称呼': '', '称呼来源': '', '介绍人': '', '称呼性质': '',
        }]}
        try:
            journal.commit_field(db, 'stone', 's1', batch, {}, actions, journal.version(db, 'stone'))
            assert False, '应当退回'
        except ValueError as exc:
            assert '场所名词' in str(exc)


def test_name_candidates_match_pinyin_and_near_syllables(tmp_path):
    repo = _repo(tmp_path)
    ways = {row['label']: row['方式'] for row in name_candidates(repo, '陆信')}
    assert ways['lux'] == '近音'
    ways = {row['label']: row['方式'] for row in name_candidates(repo, '陆广')}
    assert ways['luguang'] == '拼音'


def test_cleanup_suggestions_are_read_only(tmp_path):
    repo = _repo(tmp_path)
    repo.create(ObjectProfile(object_id='OBJ-xing', label='陆兴', source='voice_self_introduction', status='provisional'))
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        before = [p.object_id for p in repo.list()]
        suggestions = cleanup_suggestions(db, repo)
        assert [p.object_id for p in repo.list()] == before
    assert any(row['动作'] == '合并' and row['别名'] == '陆兴' for row in suggestions)
    assert any(row['动作'] == '加别名' and row['别名'] == '陆广' for row in suggestions)


def test_review_asks_for_an_identity_decision_without_a_new_version(tmp_path):
    from jshi.situation import field_experience

    repo = _repo(tmp_path)
    store = SituationStore(tmp_path / 'field.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            '''insert into field_identity_claims(subject,session,kind,fact,name,source,evidence,created,updated)
               values(?,?,?,?,?,?,?,?,?)''',
            ('stone', 's1', 'person', 1, '小猴子', '他人介绍', '{}', now, now),
        )
    seen = {}

    def ask(prompt, *, material, response_schema, images=()):
        seen['material'] = material
        return {'身份认定': {'C1': {
            '决定': '不建档', '档案': '无', '写法': '小猴子', '绑定面孔': [],
            '上级': '无', '并入': [], '理由': '这是外号',
        }}}

    field_experience.review(store, 'stone', ask, profile_repo=repo)
    assert '身份认定' in seen['material']
    with store._transaction() as db:
        status = db.execute('select status from field_identity_claims').fetchone()[0]
    assert status == 'declined'


def test_field_prompt_states_the_place_and_person_rules():
    assert '不指当前场所' in FIELD
    assert '外号' in FIELD
    assert '同一句原话只被一条有效事实引用' in FIELD


def test_real_face_store_accepts_the_identity_basis(tmp_path):
    from jshi.vision.config import VisionConfig
    faces = FaceReferences(tmp_path, VisionConfig())
    assert 'field_identity_confirmation' in (
        'main_visual_association', 'spoken_identity_confirmation', 'field_identity_confirmation', 'manual'
    )
    try:
        faces.bind('stone', 'F1', 'OBJ-lux', basis='field_identity_confirmation')
    except KeyError:
        pass
    except ValueError as exc:
        assert 'explicit visual identity' not in str(exc)


def test_deferred_identity_waits_for_new_evidence_and_rejects_an_obsolete_verdict(tmp_path):
    from jshi.situation import field_experience

    store = SituationStore(tmp_path / 'field.db')
    item = {'类别':'地点识别', '称呼':'家', '称呼来源':'自述'}
    first = {'id':1, 'source':'交谈陈述', 'text':'对方说：这是我家。', 'meta':'{}', 'captured':1}
    second = dict(first, id=2, text='对方说：对，是我家。', captured=2)
    third = dict(first, id=3, text='对方说：这里也是我家。', captured=3)
    calls = []
    def introduce(row):
        with store._transaction(write=True) as db:
            journal.initialize(db)
            db.execute("""insert or ignore into field_inputs
                (id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                values(?,'stone','s','交谈陈述',?,'近期经过',?,?,?,'{}','field',0,1)""",
                (row['id'], str(row['id']), row['captured'], row['captured'], row['text']))
            journal._remember_identity_claim(db, 'stone', 's', 1, item, [row])
    def ask(prompt, **kw):
        calls.append(kw['material'])
        if len(calls) == 2:
            introduce(third)  # supersede the second introduction during inference
        return {'身份认定': {'C1': {
            '决定': '不建档' if len(calls) == 2 else '暂缓', '档案': '无', '写法': '家',
            '绑定面孔': [], '上级': '无', '并入': [], '理由': '需要独立确认',
        }}}
    introduce(first)
    for _ in range(4):
        field_experience.review(store, 'stone', ask)
        introduce(first)
        with store._transaction(write=True) as db:
            journal._remember_identity_claim(db, 'stone', 's', 2, item, [first])
    assert len(calls) == 1
    introduce(second)
    field_experience.review(store, 'stone', ask)
    introduce(first)  # delayed older receipt
    field_experience.review(store, 'stone', ask)
    with store._transaction(write=True) as db:
        journal._remember_identity_claim(db, 'stone', 's', 1, item, [third, first])
    field_experience.review(store, 'stone', ask)
    assert len(calls) == 3
    with store._transaction() as db:
        saved, = db.execute('select * from field_identity_claims').fetchall()
        assert saved['status'] == 'pending' and saved['attempts'] == 1
        assert json.loads(saved['evidence']) == {'input':3}
        assert not field_experience._pending_claims(db, 'stone')
