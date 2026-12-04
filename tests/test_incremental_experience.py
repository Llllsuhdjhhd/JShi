"""Offline acceptance of scoped experience updates using the production stores."""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from jshi.reflection import experience_updates
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.reflection.situation import pending_process, review
from jshi.situation import SituationStore, SPATIAL_SCOPE
from jshi.skill.base import SkillError
from jshi.vision.observed_places import visit_key


@pytest.fixture
def host(tmp_path):
    scene = SituationStore(tmp_path/'s.db')
    memory = ReflectionMemoryStore(tmp_path/'m.db')
    memory.situation = scene
    return SimpleNamespace(process=SimpleNamespace(situation=scene), store=memory,
                           checkpoint=lambda: None)


def op(refs, content, action='add', target='', effect='none', value='reusable'):
    return dict(op=action, sources=refs, content=content, target=target, effect=effect,
                value=value, reason='之后可以据此认路' if value!='temporary' else '只在路过时看见')


def record(host, n, field, content, **args):
    store = host.process.situation
    return store.apply(store.propose('s',session_id='walk',source=args.pop('source','fixture'),
        source_id=str(n),occurred_at=100+n,changes={field:content},**args))


def run(host, scope, key, respond):
    host.ask = lambda mode, subject, packet: {'operations':respond(packet)}
    return review(host,'s',dict(scope=scope,key=key))


def test_legacy_progress_does_not_cover_twenty_unreviewed_rows_and_retry_is_atomic(host):
    mem = host.store
    for i in range(1,21):
        pid = record(host,i,'沿途',f'第{i}处',evidence=[f'obs{i}'])['process_id']
    legacy = dict(scope='journey',key=pid,content='旧版经验',source_refs=['original'],person_ids=[],place_ids=[])
    mem.save_situation_review('s','journey',pid,20,[legacy])
    with mem.connect() as db:
        db.execute('insert into situation_review_cursors values (?,?)',('s',20))
    assert pending_process(host,'s') == dict(scope='journey',key=pid)
    def decide(p):
        return [op([r['材料']],r['更新']['沿途']) for r in p['过程材料']]
    with pytest.raises(SkillError):
        run(host,'journey',pid,lambda p:decide(p)[:-1])
    assert run(host,'journey',pid,decide)==12
    mem2 = ReflectionMemoryStore(mem.path)
    host.store = mem2
    assert run(host,'journey',pid,decide)==20
    assert run(host,'journey',pid,lambda _:pytest.fail('already consumed'))==20
    rows = mem2.situation_experiences('s','journey',pid,limit=50)
    assert {r['content'] for r in rows} == {'旧版经验',*(f'第{i}处' for i in range(1,21))}
    with mem2.connect() as db:
        assert db.execute('select count(*) from experience_batches').fetchone()[0]==2


def test_one_off_and_duplicate_evidence_do_not_strengthen_a_place(host):
    def add(p):
        return [op([r['材料']],next(iter(r['更新'].values()))) for r in p['过程材料']]
    record(host,1,'桌面','今天看到一个纸袋',place_id='room',live_fields=['桌面'],evidence=['pic'])
    run(host,'place','room',add)
    assert not host.store.situation_experiences('s','place','room')
    record(host,2,'布局','柜子在左边',place_id='room',evidence=['frame'])
    run(host,'place','room',add)
    record(host,3,'布局','柜子靠左',source='another',place_id='room',evidence=['frame'])
    run(host,'place','room',add)
    rows = host.store.situation_experiences('s','place','room')
    assert len(rows) == 1 and experience_updates.sources(rows[0]['source_refs']) == {'frame'}
    record(host,4,'布局','另一次到访也见到左侧的柜子',place_id='room',evidence=['return'])
    run(host,'place','room',lambda p:[op(['E1'],'柜子在左边','merge','A1')])
    assert experience_updates.sources(host.store.situation_experiences('s','place','room')[0]['source_refs']) == {'frame','return'}


def test_open_pre_upgrade_database_keeps_rows_and_starts_separate_coverage(tmp_path):
    path = tmp_path/'old.sqlite'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE situation_experiences(subject TEXT,scope TEXT,scope_key TEXT,content TEXT,
                revision INTEGER,source_refs TEXT,person_ids TEXT,place_ids TEXT,
                PRIMARY KEY(subject,scope,scope_key,content));
            CREATE TABLE situation_reviews(subject TEXT,scope TEXT,scope_key TEXT,revision INTEGER,
                PRIMARY KEY(subject,scope,scope_key));
            CREATE TABLE situation_review_cursors(subject TEXT PRIMARY KEY, revision INTEGER NOT NULL);
            INSERT INTO situation_experiences VALUES('s','place','old','旧地点印象',21,'["frame"]','[]','["old"]');
            INSERT INTO situation_reviews VALUES('s','place','old',21);
            INSERT INTO situation_review_cursors VALUES('s',21);
        """)
    mem = ReflectionMemoryStore(path)
    item, = mem.situation_experiences('s','place','old')
    assert (item['content'],item['source_refs'],item['revision']) == ('旧地点印象',['frame'],21)
    assert mem.situation_cursor('s') == 0
    with mem.connect() as db:
        assert experience_updates.checkpoint(db,('s','place','old')) == 0
        assert db.execute('SELECT revision FROM situation_review_cursors').fetchone()[0] == 21
        assert mem.situation_review_revision('s','place','old') == 21


def test_move_keeps_period_misidentification_invalidates_all_scoped_dependents(host):
    rec = record(host,1,'柜子','位于左侧',place_id='room',person_ids=['P'],evidence=['seen'])
    pid = rec['process_id']
    for scope,key in [('place','room'),('person','P'),('journey',pid)]:
        run(host,scope,key,lambda p:[op(['E1'],'旧位置')])
    record(host,2,'柜子','已搬到右侧',place_id='room',person_ids=['P'],evidence=['move'])
    for scope,key in [('place','room'),('person','P'),('journey',pid)]:
        run(host,scope,key,lambda p:[op(['E1'],'新位置','revise','A1','changed')])
    with host.store.connect() as db:
        versions = db.execute("select entry_id,disposition,valid_from,valid_until from experience_versions where scope='place' order by version").fetchall()
    assert versions[0][0]==versions[1][0]
    assert tuple(versions[0])[1:]==('changed',101,102)
    record(host,3,'柜子','右侧其实是隔壁店的柜子',place_id='other',evidence=['correction'],
           field_sources={'柜子':{'supersedes':True,'scope_ref':'柜子','reason':'原归属有误'}})
    for scope,key in [('place','room'),('person','P'),('journey',pid)]:
        assert not host.store.situation_experiences('s',scope,key)
    for scope,key in [('place','room'),('person','P')]:
        assert run(host,scope,key,lambda _:pytest.fail('old owner must not see the correction text'))==3
    with host.store.connect() as db:
        assert db.execute("select disposition from experience_versions where scope='place' and version=2").fetchone()[0]=='mistaken'


def test_unnamed_significant_stop_and_similar_passing_shop_share_only_the_journey(host):
    scene = host.process.situation
    ids, journeys = [], []
    for station in range(2):
        segment = ('camera',station)
        key = visit_key('s',segment)
        ids.append(key)
        for frame in range(2):
            n = station*2+frame
            rec = scene.observe_space('s','walk',scene=segment,frame=f'f{n}',snapshot=f'v{n}',at=100+n,
                text=('门口同一品牌的招牌','坡道绕过台阶')[frame],place_relation='same' if frame else 'changed',
                compared_frame=f'f{n-1}' if frame else '',place_id=key if frame else '')
            journeys.append(rec['process_id'])
        run(host,'place',key,lambda p:[op(['E1'],'坡道使我能绕过台阶',value='impact' if station==0 else 'temporary')])
    assert ids[0]!=ids[1] and len(set(journeys))==1
    def stable(key):
        return [r for r in host.store.situation_experiences('s','place',key) if r.get('kind')!='observation']
    first, = stable(ids[0])
    assert first['place_ids']==[ids[0]] and first['source_refs'][0]['process_id']==journeys[0]
    assert not stable(ids[1])
    snap = scene.current('s','walk')
    bad = scene.name_observed_space('s',snap,scene=('camera',1),label='某商场',place_id='mall',
        quote='这里在某商场',input_id='bad',snapshot='other',frame='distant',at=106)
    assert bad['rejected_fields']==[SPATIAL_SCOPE]
    scene.name_observed_space('s',snap,scene=('camera',1),label='某商场',place_id='mall',
        quote='这里在某商场',input_id='report',snapshot='v3',frame='f3',at=107)
    assert 'f0' not in scene.witnessed_place('s','mall')['source_refs'][0]['evidence']
    assert stable(ids[0])==[first]


def test_naming_a_witnessed_stop_reads_the_grounded_unnamed_entry_and_keeps_its_id(host):
    store = host.process.situation
    segment = ('trip',2)
    key = visit_key('s',segment)
    for n in range(2):
        store.observe_space('s','walk',scene=segment,frame=f'f{n}',snapshot=f'v{n}',at=100+n,
            text=['入口有台阶','侧面的坡道通到大门'][n],place_relation='same' if n else 'unknown',
            compared_frame='f0' if n else '',place_id=key if n else '')
    run(host,'place',key,lambda p:[op(['E1'],'坡道通到大门')])
    old = host.store.situation_experiences('s','place',key)[0]
    snap = store.current('s','walk')
    store.name_observed_space('s',snap,scene=segment,label='东侧门店',place_id='east',
        quote='这里是东侧门店',input_id='report',snapshot='v1',frame='f1',at=105)
    matched = [r for r in host.store.situation_experiences('s','place','east') if r.get('visit_id')]
    assert len(matched)==1 and matched[0]['entry_id']==old['entry_id']
    assert matched[0]['source_refs']==old['source_refs'] and matched[0]['name_revision']>old['revision']


def test_injected_sql_failure_rolls_back_projection_version_and_batch(host):
    pid = record(host,1,'one','第一项',evidence=['1'])['process_id']
    record(host,2,'two','第二项',evidence=['2'])
    def decide(p):
        return [op([r['材料']],next(iter(r['更新'].values()))) for r in p['过程材料']]
    with host.store.connect() as db:
        db.execute("""CREATE TRIGGER fail_batch BEFORE INSERT ON experience_batches
                      BEGIN SELECT RAISE(ABORT,'interrupted commit'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        run(host,'journey',pid,decide)
    with host.store.connect() as db:
        for table in ['experience_versions','situation_experiences','experience_batches']:
            assert db.execute('SELECT count(*) FROM '+table).fetchone()[0]==0
        db.execute('DROP TRIGGER fail_batch')
    assert run(host,'journey',pid,decide)==2
    assert len(host.store.situation_experiences('s','journey',pid))==2


def test_replayed_frame_with_a_new_snapshot_cannot_reinstate_withdrawn_experience(host):
    scene = host.process.situation
    segment = ('camera',0)
    key = visit_key('s',segment)
    for n in range(2):
        scene.observe_space('s','walk',scene=segment,frame=f'f{n}',snapshot=f'v{n}',at=100+n,
            text=['挡板挡住出口','侧边是通道'][n],place_relation='same' if n else 'unknown',
            compared_frame='f0' if n else '',place_id=key if n else '')
    run(host,'place',key,lambda p:[op(['E1'],'侧边是通道')])
    record(host,2,'复查','这个判断有误',place_id=key,evidence=['independent'])
    run(host,'place',key,lambda p:[op(['E1'],'原来是镜像','withdraw','A1','mistaken')])
    scene.observe_space('s','walk',scene=segment,frame='f1',snapshot='fresh-caption',at=105,
        text='侧方有通道',place_relation='same',compared_frame='f0',place_id=key)
    run(host,'place',key,lambda p:[op(['E1'],'侧方有通道')])
    assert not [r for r in host.store.situation_experiences('s','place',key) if r.get('kind')!='observation']


def test_person_review_reconciles_a_scene_three_routes_and_an_independent_correction(host):
    import json
    from jshi.reflection import person_review
    from jshi.assembly import AssemblyContext, AssemblySpeaker, PersonExperienceSource

    record(host,1,'沟通习惯','她说工作时请先发消息。',person_ids=('lin',),evidence=('utterance-1',))
    run(host,'person','lin',lambda p:[op(['E1'],'工作时先发消息。')])
    portrait = dict(origin='portrait', key='white-revision', seq=1, person='lin', at=200,
                    material={'本次修订':'初次形成','本版概述':'她说工作时希望先收到消息。'},sources=['event-1'])
    host.process.long_term_experience = SimpleNamespace(
        next_portrait_review=lambda subject,after: portrait if after==0 else None,
        event_sources=lambda subject,ids:{'event-1':('utterance-1',)} if 'event-1' in ids else {})
    def merge(mode,subject,packet):
        assert packet['过程材料'][0]['与旧经验有同源依据'] == ['A1']
        assert packet['旧经验'] == {'A1':'工作时先发消息。'}
        return {'operations':[op(['E1'],'工作时先发消息。','merge','A1')]}
    host.ask = merge
    review(host,'s',person_review.pending(host,'s'))
    def add_reflection(key, text, roots, at):
        item = dict(id=key, content=text, source_ids=roots, object_id='lin', person_scope='lin')
        with host.store.connect() as db:
            db.execute('insert into insights(subject,id,payload,bytes,created,outlets) values(?,?,?,?,?,?)',
                       ('s',key,json.dumps(item),20,at,'["person_experience"]'))
    add_reflection('reflection-1','这回她请我工作时先发消息。',['event-1'],210)
    review(host,'s',person_review.pending(host,'s'))
    current, = host.store.situation_experiences('s','person','lin')
    assert current['version']==1 and experience_updates.sources(current['source_refs'])=={'utterance-1'}
    add_reflection('reflection-2','她补充，遇到急事请直接打电话。',['utterance-2'],220)
    def revise(mode,subject,packet):
        assert '与旧经验有同源依据' not in packet['过程材料'][0]
        assert packet['旧经验'] == {'A1':'工作时先发消息。'}
        return {'operations':[dict(op(['E1'],'工作时先发消息，急事直接打电话。','revise','A1','changed'),
                                   brief='工作时先发消息，急事打电话。')]}
    host.ask = revise
    task = person_review.pending(host,'s')
    review(host,'s',task)
    assert person_review.pending(host,'s') is None
    current, = host.store.situation_experiences('s','person','lin')
    assert current['version']==2 and '急事' in current['brief']
    source = PersonExperienceSource(None,reflection_store=host.store)
    fragments = source.load(AssemblyContext(subject_id='s',input_text='联系她',speaker=AssemblySpeaker('lin','小林',status='confirmed'))).fragments
    assert [f.content for f in fragments] == [current['content']]


def test_named_visit_can_revise_or_withdraw_its_previous_unnamed_experience(host):
    scene = host.process.situation
    segment = ('camera', 1)
    key = visit_key('s',segment)
    for n in range(2):
        scene.observe_space('s','walk',scene=segment,frame=f'f{n}',snapshot=f'v{n}',at=100+n,
            text=('入口有台阶','左边有一条坡道')[n],place_relation='same' if n else 'unknown',
            compared_frame='f0' if n else '',place_id=key if n else '')
    run(host,'place',key,lambda p:[op(['E1'],'左边的坡道可通大门。')])
    scene.name_observed_space('s',scene.current('s','walk'),scene=segment,label='东门',place_id='east',
        quote='这是东门；坡道现在封闭。',input_id='report',snapshot='v1',frame='f1',at=105)
    def withdraw(packet):
        assert packet['旧经验']=={'A1':'左边的坡道可通大门。'}
        return [op(['E1'],'现场说明坡道已封闭。','withdraw','A1',effect='changed')]
    run(host,'place','east',withdraw)
    assert not any('可通大门' in x['content'] for x in host.store.situation_experiences('s','place','east'))
    assert any('可通大门' in x['content'] for x in host.store.situation_experiences('s','place',key))


def test_redundant_skip_annotations_never_block_or_acknowledge_missing_evidence(host):
    record(host,1,'方位','楼梯在左边',place_id='room',evidence=['first'])
    run(host,'place','room',lambda p:[op(['E1'],'楼梯在左边')])
    record(host,2,'经过','路过同一处楼梯',place_id='room',evidence=['again'])
    def check(operations):
        return run(host,'place','room',lambda _:operations)
    with pytest.raises(SkillError):
        check([op([],'未发现变化','skip','A1')])
    with pytest.raises(SkillError):
        check([op(['E1'],'沿用旧项','skip','A9')])
    assert check([op([],'未有其他材料','skip'),op(['E1'],'沿用旧项','skip','A1')]) == 2
    old, = host.store.situation_experiences('s','place','room')
    assert old['content']=='楼梯在左边' and experience_updates.sources(old['source_refs'])=={'first'}
    assert check([])==2


def test_temporary_findings_cannot_change_archive_or_skip_unseen_material(host):
    record(host,1,'通道','走廊有楼梯',place_id='room',evidence=['first'])
    run(host,'place','room',lambda p:[op(['E1'],'走廊有楼梯')])
    record(host,2,'经过','有人搬东西经过楼梯',place_id='room',evidence=['later'])
    suggestion = op(['E1'],'通道今天暂时变窄','revise','A1','none','temporary')
    with pytest.raises(SkillError):
        run(host,'place','room',lambda p:[dict(suggestion,sources=['E9'])])
    with pytest.raises(SkillError):
        run(host,'place','room',lambda p:[dict(suggestion,value='reusable')])
    addition = op(['E1'],'刚刚搬东西',value='temporary')
    del addition['effect']
    run(host,'place','room',lambda p:[suggestion,addition])
    current, = host.store.situation_experiences('s','place','room')
    assert current['content']=='走廊有楼梯' and current['version']==1
