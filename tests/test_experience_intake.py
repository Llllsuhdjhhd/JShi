"""Reflection handoffs use the live scoped reviewer, not another searchable store."""
import json
from types import SimpleNamespace

import pytest

from jshi.assembly import AssemblyContext, AssemblySpeaker, PersonExperienceSource, PersonalWorldSource
from jshi.core.withdrawal import apply_withdrawal
from jshi.models.prompt import build_user
from jshi.personalworld.port import InProcessPersonalWorld
from jshi.reflection.experience_intake import place_scope
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.reflection.situation import pending_process, review
from jshi.situation import SituationStore
from jshi.subject import SubjectRepository
from tests.test_write_zone_split import ReplyModel, runtime


@pytest.fixture
def host(tmp_path):
    scene = SituationStore(tmp_path / 'subject.sqlite3')
    store = ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')
    store.situation = scene
    process = SimpleNamespace(situation=scene, vision=SimpleNamespace(field_organizer=True))
    return SimpleNamespace(process=process, store=store, checkpoint=lambda:None)


def accept(host, key, *, subject='s', origin='input-one', person='p', place='',
           outlets=('personal_experience',)):
    payload = dict(id=key, content='已经接纳的候选', object_id=person, person_scope=person,
                   place_id=place, source_ids=[origin])
    with host.store.connect() as db:
        db.execute('INSERT INTO insights(subject,id,payload,bytes,created,outlets) VALUES(?,?,?,?,?,?)',
                   (subject, key, json.dumps(payload), 20, 100 + int(key[-1]), json.dumps(outlets)))


def action(content, *, op='add', target='', effect='none', **kwargs):
    return {'operations':[dict(op=op, target=target, effect=effect, sources=['E1'],
                               reason='对以后有用', value='reusable', content=content, **kwargs)]}


def event(host, source, place, **kwargs):
    scene = host.process.situation
    return scene.apply(scene.propose(kwargs.pop('subject','s'), session_id='here', source='fixture', source_id=source,
        occurred_at=kwargs.pop('at',90), changes={'通道':place+'施工'}, evidence=[source], place_id=place, **kwargs))


def test_one_admission_three_owners_replay_and_real_source_retraction(host, tmp_path):
    event(host, 'input-one', '工坊')
    origin = 'source-1'
    accept(host, origin, place='工坊', outlets=('person_experience','place_experience','personal_experience'))
    assert not host.store.experiences('s','place_experience')
    assert not host.store.experiences('s','place_experience',place_id='隔壁')
    assert host.store.experiences('s','place_experience',place_id='工坊')[0]['id'] == origin
    requested = []
    def decide(mode, subject, payload):
        assert mode == 'situation' and subject == 's'
        raw = json.dumps(payload, ensure_ascii=False)
        for private in ('input-one', 'source-1', 'object_id', 'place_id'):
            assert private not in raw
        assert payload['过程材料'][0]['材料'] == 'E1'
        assert '整理于' in payload['过程材料'][0] and '发生' not in payload['过程材料'][0]
        requested.append(payload['回顾范围'])
        return action('本轮经验' + payload['回顾范围'])
    host.ask = decide
    for scope, owner in [('person','p'),('place','工坊'),('self','s')]:
        task = pending_process(host, 's')
        assert (task['scope'],task['key']) == (scope,owner)
        review(host, 's', task)
        review(host, 's', task)
        row, = host.store.situation_experiences('s',scope,owner)
        assert row['version'] == 1 and row['source_refs'][0]['source_id'] == origin
        host.store = ReflectionMemoryStore(host.store.path)
        host.store.situation = host.process.situation
    assert requested == ['人物','地点 · 工坊','匠石自身']
    assert not pending_process(host,'s')
    # Field organizer deployments never start the compatibility scene scan.
    with host.store.connect() as db:
        assert db.execute('SELECT count(*) FROM experience_batches').fetchone()[0] == 0
        if 'inquiry' not in {r[1] for r in db.execute('PRAGMA table_info(observations)')}:
            db.execute('ALTER TABLE observations ADD COLUMN inquiry TEXT')
        db.execute("INSERT INTO observations(subject,payload,inquiry) VALUES('s','{}',?)",
                   (json.dumps({'source_ids':[origin]}),))
    apply_withdrawal(tmp_path, 's', 'insight', origin, 'derived')
    with host.store.connect() as db:
        assert db.execute('SELECT count(*) FROM situation_experiences').fetchone()[0] == 0
        assert [row[0] for row in db.execute('SELECT decisions FROM person_review_receipts')] == ['[]'] * 3
        assert db.execute('SELECT count(*) FROM observations').fetchone()[0] == 0
    assert not pending_process(host,'s')


def test_place_requires_unambiguous_evidence_and_rechecks_on_handoff(host):
    event(host, 'input-one', '东门')
    event(host, 'other', '西门', at=91)
    host.process.long_term_experience = SimpleNamespace(event_sources=lambda s,ids:{'journal':('input-one',)})
    assert place_scope(host.store,'s',['journal'],process=host.process) == '东门'
    assert not place_scope(host.store,'s',['input-one','other'])
    assert not place_scope(host.store,'s',['input-one','absent'])
    assert not place_scope(host.store,'unrelated',['input-one'])
    accept(host, 'receipt1', place='西门', outlets=('place_experience',))
    host.ask = lambda *args: pytest.fail('a different current place cannot replace source attribution')
    review(host, 's', pending_process(host, 's'))
    assert not pending_process(host, 's')
    assert not host.store.situation_experiences('s','place','西门')


def test_self_and_people_select_matched_versions_without_forcing_full_text(host, tmp_path):
    accept(host, 'receipt1', outlets=('personal_experience','person_experience'))
    full = '遇到改期先核对提出变更的日期，再确定约定。'
    brief = '改期先核对日期。'
    essence = '改期核对。'
    host.ask = lambda *args: action(full, brief=brief, essence=essence, cues=['推迟','提前'])
    for _ in range(2):
        review(host,'s',pending_process(host,'s'))
    world = InProcessPersonalWorld(SubjectRepository(tmp_path/'subject.sqlite3'), reflection_store=host.store)
    personal = PersonalWorldSource(world)
    person = PersonExperienceSource(None, reflection_store=host.store)
    # Cues rank self experience first, but a body match still works for self.
    other = AssemblyContext('s','改期定在哪天',speaker=AssemblySpeaker('p','甲',status='confirmed'))
    assert [item.content for item in personal.load(other).fragments] == [full]
    assert not person.load(other).fragments
    for grade, text in ((800,full),(400,brief),(200,essence)):
        speaker = AssemblySpeaker('p','甲',status='confirmed')
        ctx = AssemblyContext('s','推迟一小时',speaker=speaker,portrait_budget_chars=grade)
        for reader in (personal,person):
            assert [item.content for item in reader.load(ctx).fragments] == [text]
            assert not reader.load(AssemblyContext('s','问候',speaker=speaker)).fragments
            assert not reader.load(AssemblyContext('other','推迟',speaker=speaker)).fragments
    stranger = AssemblyContext('s','推迟',speaker=AssemblySpeaker('b','乙',status='confirmed'))
    assert not person.load(stranger).fragments
    assert personal.load(stranger).fragments[0].content == full


def test_revise_then_retire_self_never_resurrects_acceptance_text(host):
    accept(host, 'receipt1')
    host.ask = lambda *args: action('错误认识', cues=['会议'])
    review(host, 's',pending_process(host,'s'))
    first, = host.store.situation_experiences('s','self','s')
    accept(host, 'receipt2', origin='independent-2')
    def revise(mode, subject, payload):
        assert payload['旧经验'] == {'A1':'错误认识'}
        return action('有例外',op='revise',target='A1',effect='mistaken',cues=['调整'])
    host.ask = revise
    review(host,'s',pending_process(host,'s'))
    current, = host.store.situation_experiences('s','self','s')
    assert (current['entry_id'], current['version'], current['cues']) == (first['entry_id'],2,['调整'])
    accept(host, 'receipt3', origin='independent-3')
    host.ask = lambda *args: action('变化后不再适用',op='withdraw',target='A1',effect='changed')
    review(host,'s',pending_process(host,'s'))
    assert not host.store.situation_experiences('s','self','s')
    with host.store.connect() as db:
        assert [tuple(r) for r in db.execute('SELECT disposition,valid_until FROM experience_versions ORDER BY version')] == [
            ('mistaken',None), ('changed',103), ('withdrawn',None)]
    assert not pending_process(host,'s')


def test_source_retracted_during_model_call_cannot_publish(host):
    accept(host,'receipt1')
    def decide(*args):
        with host.store.connect() as db:
            db.execute('DELETE FROM insights WHERE subject=? AND id=?', ('s','receipt1'))
        return action('撤回后不应公开')
    host.ask = decide
    review(host, 's',pending_process(host,'s'))
    assert not host.store.situation_experiences('s','self','s')


def test_only_matching_self_experience_reaches_real_user_message(tmp_path):
    requests = []
    class Model(ReplyModel):
        def generate(self, request):
            requests.append(build_user(request))
            return super().generate(request)
    process, _ = runtime(tmp_path, Model(), None)
    host = SimpleNamespace(process=process, store=process.reflection_memory, checkpoint=lambda:None,
        ask=lambda *args:action('先核对临时安排', cues=['推迟']))
    accept(host, 'opaque-receipt1', subject='stone')
    review(host,'stone',pending_process(host,'stone'))
    process.experience('stone','早上好',object_ref='user')
    assert '先核对临时安排' not in requests[-1]
    process.experience('stone','会议推迟了吗',object_ref='user')
    assert '我自己的判断与行动：先核对临时安排' in requests[-1]
    assert 'opaque-receipt' not in requests[-1]


def test_same_statement_and_person_in_two_places_are_distinct_even_with_legacy_row(host):
    import hashlib
    event(host, 'input-one', '东门')
    event(host, 'other', '西门', at=91)
    text = '入口临时施工'
    old = hashlib.sha256(text.encode()).hexdigest()
    payload = dict(id=old, content=text, object_id='p', source_ids=['historic'])
    with host.store.connect() as db:
        db.execute("INSERT INTO insights(subject,id,payload,bytes,created) VALUES('s',?,?,20,1)",
                   (old, json.dumps(payload)))
    items = host.store.prepare_candidates([dict(content=text, source_ids=[source], person_scope='p')
        for source in ['input-one','other']], {'input-one','other'}, 'p', 's')
    assert {item['place_id'] for item in items} == {'东门','西门'}
    assert len({item['id'] for item in items} | {old}) == 3


def test_namespaced_portrait_decision_prevents_fallback_to_unreviewed_profile(host):
    with host.store.connect() as db:
        db.execute("INSERT INTO person_review_receipts VALUES('s','portrait:store:2','old',1,'p','[]')")
    reader = SimpleNamespace(recall_experience=lambda *a, **kw:pytest.fail('retired portrait'))
    source = PersonExperienceSource(reader, reflection_store=host.store)
    assert not source.load(AssemblyContext('s','你好',speaker=AssemblySpeaker('p','甲',status='confirmed'))).fragments


def test_retention_triggers_cannot_be_replaced_with_wider_delete(host, tmp_path):
    import sqlite3
    with host.store.connect() as db:
        db.execute("INSERT INTO pressure(subject,id,payload) VALUES('s','candidate',?)",
                   (json.dumps({'source_ids':['event']}),))
        db.execute("INSERT INTO memory_deferred VALUES('other','unrelated','{}',10)")
        db.execute('DROP TRIGGER pressure_removed')
        db.execute('CREATE TRIGGER pressure_removed AFTER DELETE ON pressure BEGIN DELETE FROM memory_deferred; END')
    with pytest.raises(sqlite3.DatabaseError):
        apply_withdrawal(tmp_path,'s','memory','event','derived')
    with host.store.connect() as db:
        assert db.execute("SELECT id FROM memory_deferred WHERE subject='other'").fetchone()[0] == 'unrelated'


def test_no_private_name_in_cross_person_summary_or_cue(host):
    host.process.profiles = {'p':SimpleNamespace(label='小林', aliases=('林老师',))}
    accept(host, 'receipt1')
    host.ask = lambda *a: action('动手前先问。', brief='先问林老师。', cues=['小林'])
    review(host,'s',pending_process(host,'s'))
    assert not host.store.situation_experiences('s','self','s')
    assert not pending_process(host,'s')


def test_unsupported_or_foreign_handoff_does_not_block_another_owner(host):
    accept(host, 'receipt1', outlets=('person_experience',))
    accept(host, 'receipt2')
    accept(host, 'receipt3')
    with host.store.connect() as db:
        db.execute("UPDATE insights SET payload=json_remove(payload,'$.person_scope') WHERE id='receipt1'")
        db.execute("UPDATE insights SET origin=? WHERE id='receipt2'",
                   (json.dumps({'space_id':'elsewhere','run_purpose':'live'}),))
        db.execute("UPDATE insights SET origin=? WHERE id!='receipt2'",
                   (json.dumps({'space_id':'here','run_purpose':'live'}),))
    host.store._local = (True,'here','live')
    assert pending_process(host,'s')['external']['key'] == 'receipt3'


def test_field_organizer_does_not_disable_reflection_handoff_or_start_scene_scan(tmp_path):
    from jshi.models import ModelResponse
    calls = []
    class Model(ReplyModel):
        def generate(self, request):
            assert request.cognition_mode == 'situation_review'
            calls.append(build_user(request))
            assert '匠石自身' in calls[-1] and 'input-one' not in calls[-1]
            assert 'cues' in request.system_extra
            return ModelResponse(model=self.name,text=json.dumps(action('先核对日期。', cues=['改期'])))
    process, _ = runtime(tmp_path, Model(), None)
    process.vision = SimpleNamespace(field_organizer=True)
    host = process.reflection_executor
    event(host, 'different', '工坊', subject='stone')
    accept(host, 'receipt1', subject='stone')
    assert not host.tick('stone', force=True, busy=lambda:True)
    assert host.tick('stone', force=True)
    entry, = host.store.situation_experiences('stone','self','stone')
    assert entry['content'] == '先核对日期。'
    assert len(calls) == 1 and not pending_process(host,'stone')


def test_retracted_field_hides_cross_event_lesson_and_location(host):
    event(host, 'input-one', '工坊')
    accept(host, 'receipt1', place='工坊', outlets=('personal_experience','place_experience'))
    host.ask = lambda *args: action('应先确认通道开放情况。')
    for _ in range(2):
        review(host,'s',pending_process(host,'s'))
    assert host.store.situation_experiences('s','self','s')
    assert host.store.situation_experiences('s','place','工坊')
    event(host,'correction','图书馆',at=91,
          field_sources={'通道':{'supersedes':True,'scope_ref':'通道','reason':'原归属有误'}})
    assert not host.store.situation_experiences('s','self','s')
    assert not host.store.situation_experiences('s','place','工坊')
    assert not place_scope(host.store,'s',['input-one'])
