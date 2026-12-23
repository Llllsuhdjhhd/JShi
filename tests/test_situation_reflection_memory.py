"""现有闲时排程、记忆薄壳接入同一份真实持久环境场。"""
import json
import time
import pytest
from datetime import datetime, timezone
from types import SimpleNamespace

from jshi.memory.contracts import BackendIngestResult, MemoryBatch, MemoryExperience
from jshi.memory.shell import MemoryShell
from jshi.models import ModelResponse
from jshi.reflection.executor import ReflectionExecutor
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.situation import SituationStore
from jshi.subject import SubjectRepository


def operation(codes, content, *, op='add', target='', effect='none', value='reusable'):
    return dict(op=op, target=target, effect=effect, value=value, reason='用于对照本次经历',
                sources=codes, content=content)


def test_repeated_face_sightings_are_scoped_historical_place_experience(tmp_path):
    from jshi.app.visual_arrival import VisualArrival
    from jshi.vision.scene import new_place_id
    scene = SituationStore(tmp_path/'subject.sqlite3')
    memory = ReflectionMemoryStore(tmp_path/'reflection.sqlite3')
    memory.situation = scene
    profiles = {'lux':SimpleNamespace(status='confirmed',label='LUX'),
                'other':SimpleNamespace(status='provisional',label='另一个人')}
    owners = {'F1':'lux','F2':'other'}
    place_sources = {'reading-room-report'}
    scene.active_place_sources = lambda subject, key: place_sources
    scene.profiles = profiles
    scene.bound_face_owners = lambda subject, faces: {face:owners.get(face) for face in faces}
    session = SimpleNamespace(capture_id='camera',accepting=True)
    visual = SimpleNamespace(store=SimpleNamespace(live_spatial_scope=lambda *unused: (session.capture_id,1)))
    proc = SimpleNamespace(situation=scene, profiles=profiles)
    arrival = VisualArrival(proc,'stone',visual,SimpleNamespace(active=session),
        conversation=lambda:SimpleNamespace(session_id=session.capture_id),busy=lambda:False,text_wakes=None)
    place = new_place_id('stone','阅览室','origin')
    other_place = new_place_id('stone','门厅','first')
    match = {'face':'F1','object_id':'lux','box':[0,0,.4,.5]}
    def observe(n, stream, faces, *, key=place, status='reported', offset=0):
        session.capture_id = stream
        at = 1780000000+n
        frame = f'frame-{n}'
        view = {'id':f'image-{n}','frame':frame,'description_frame':frame,'captured':at,'described_at':at,
                'model':'vision','reason':'periodic_refresh','place_scope_id':key,
                'environment_experience':{'status':status,'place':key.split('#')[0],
                    'references':[{'observation_source':'reading-room-report' if key==place else 'lobby-report'}]},
                'analysis':[{'module':'face','status':'completed','frame':frame,'observed_at':at+offset,
                             'result':{'faces':faces}}]}
        arrival._record_space(view,session,stream,f'现场观察 {n}','')
    def recurrence(people=('lux',)):
        return [x for x in memory.situation_experiences('stone','place',place,people=people,places=(place,),limit=10)
                if x.get('kind')=='historical_presence']
    observe(1,'a',[match])
    observe(2,'a',[match])
    observe(3,'b',[match])
    assert not recurrence()  # Repeated frames or a same-day reconnect do not prove a return.
    observe(4,'b',[],key=other_place)
    observe(5,'c',[dict(match,basis='人体轨迹延续')])
    observe(6,'c',[match,dict(match,box=[.5,0,1,.5])])
    observe(7,'c',[match],offset=-2)
    observe(8,'c',[match],status='candidate')
    observe(9,'c',[dict(match,association_at=1780000012)])
    assert not recurrence()
    observe(10,'c',[match,{'face':'F2','object_id':'other','box':[.5,0,1,.5]}])
    item, = recurrence()
    assert '以往多次在这里见过LUX' in item['content'] and item['person_ids']==['lux']
    assert 'image-10' in item['source_refs'][-1]['evidence'] and len(item['source_refs'])==2
    assert not recurrence(()) and not recurrence(('other',))
    assert 'LUX' not in str(scene.current('stone','c')['context'])
    owners['F1'] = 'other'
    assert not recurrence()  # A corrected face never transfers past visits to the new owner.
    owners['F1'] = 'lux'
    place_sources.clear()
    assert not recurrence()


class ReviewModel:
    name = 'offline-situation-review'

    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        packet = json.loads(request.input_text)
        allowed = [entry['材料'] for entry in packet['过程材料']]
        old = packet['旧经验']
        item = operation(allowed, packet['回顾范围'] + '的回顾', op='merge' if old else 'add',
                         target=next(iter(old),''))
        return ModelResponse(text=json.dumps({'operations':[item]}), model=self.name)


def test_unnamed_space_retained_in_incremental_page_among_social_updates(tmp_path, monkeypatch):
    from jshi.reflection.situation import review
    from jshi.situation import SPATIAL_SCOPE
    monkeypatch.setattr('jshi.reflection.situation.reflection_param', lambda key: 1000)
    scene = SituationStore(tmp_path/'scene.sqlite3')
    memories = ReflectionMemoryStore(tmp_path/'reflection.sqlite3')
    location = '从我所在的位置看，门在桌子左侧，前后画面一致。'
    for i in range(27):
        changes = {'交谈进展': f'谈到第{i}页'}
        if i == 1:
            changes[SPATIAL_SCOPE] = location
        receipt = scene.apply(scene.propose('stone',session_id='visit',source='fast',source_id=f'turn-{i}',
            occurred_at=100+i, changes=changes, evidence=[f'frame-{i}']))
    pid = receipt['process_id']
    assert all(SPATIAL_SCOPE not in r['changes'] for r in scene.sample('stone',process_id=pid)['rows'])
    evidence_seen = []
    def answer(_mode, _subject, payload):
        assert '地点尚未命名' in payload['本轮任务']
        entries = [e for e in payload['过程材料'] if SPATIAL_SCOPE in e['更新']]
        assert len(entries) == 1 and entries[0]['更新'] == {SPATIAL_SCOPE: location}
        assert entries[0]['本段已确认的地点'] == '未提供地点归属'
        evidence_seen.extend(entries)
        return {'operations':[operation([e['材料']], '这次停留时，桌子左边的门是固定参照。'
            if e in entries else '普通进展', op='add' if e in entries else 'skip') for e in payload['过程材料']]}
    worker = SimpleNamespace(process=SimpleNamespace(situation=scene),store=memories,ask=answer,checkpoint=lambda: None)
    review(worker,'stone',{'scope':'journey','key':pid})
    item, = memories.situation_experiences('stone','journey',pid)
    assert evidence_seen and item['place_ids'] == [] and item['source_refs'][0]['fields'] == [SPATIAL_SCOPE]
    assert item['source_refs'][0]['revision'] == 2

    # The old spatial entry cannot be specially selected after an explicit withdrawal.
    scene.apply(scene.propose('stone',session_id='visit',source='fast',source_id='withdraw',
        occurred_at=140,changes={SPATIAL_SCOPE:None},evidence=['retraction']))
    for i in range(3):
        scene.apply(scene.propose('stone',session_id='visit',source='fast',source_id=f'later-{i}',
            occurred_at=141+i,changes={'交谈进展':f'后续 {i}'}))
    regular = scene.sample('stone',process_id=pid)
    assert scene.sample('stone',process_id=pid,include_latest_spatial=True) == regular


def update(store, source, when, text, **kwargs):
    return store.apply(store.propose('stone', session_id='session', source='test', source_id=source,
        occurred_at=when, changes={'我在哪里': text}, **kwargs))


def test_reported_place_available_while_busy_then_reviewed_at_first_free_poll(tmp_path):
    repo = SubjectRepository(tmp_path/'subject.sqlite3')
    scene = SituationStore(repo.path)
    memories = ReflectionMemoryStore(tmp_path/'reflection.sqlite3')
    memories.situation = scene
    model = ReviewModel()
    worker = ReflectionExecutor(SimpleNamespace(situation=scene, repository=repo), SimpleNamespace(), memories, model)
    now = time.time()
    memories.ran('stone', now)
    worker.note_input()
    worker._retry_after['stone'] = now + 600  # unrelated reflection failed earlier
    place = '北馆'

    def report(source, text, at, evidence):
        return scene.apply(scene.propose('stone', session_id='visit', source='place_statement', source_id=source,
            occurred_at=at, changes={'所处空间':text}, live_fields=('所处空间',), evidence=evidence, place_id=place))

    first = report('n1', '对方说此地叫北馆', now, ['n1'])
    assert not worker.tick('stone', now=now, busy=lambda:True)
    observed, = memories.situation_experiences('stone','place',place)
    assert '此地叫北馆' in observed['content'] and observed['source_refs'][0]['evidence'] == ['n1']
    assert not model.requests
    scene.defer_place_confirmation('stone',place,first['revision'],now+600)
    assert not scene.pending_place_confirmation('stone',now=now+1)
    assert SituationStore(repo.path).pending_place_confirmation('stone',now=now+600) == (place, first['revision'])
    second = report('n2', '对方再次确认此处是北馆', now+1, ['n2'])
    scene.finish_place_confirmation('stone', place, first['revision'])
    assert scene.pending_place_confirmation('stone') == (place, second['revision'])
    assert worker.tick('stone', now=now+1)
    assert not scene.pending_place_confirmation('stone')
    assert not worker.tick('stone', now=now+2)
    request, = model.requests
    packet = json.loads(request.input_text)
    assert packet['回顾范围'] == '地点 · 北馆'
    assert all('地点命名依据' in row for row in packet['过程材料'])
    reviewed, = memories.situation_experiences('stone','place',place)
    assert [r['source_id'] for r in reviewed['source_refs']] == ['n1','n2']
    report('unsupported', '没有对应原话的归属', now+3, ['old-photo'])
    assert not scene.pending_place_confirmation('stone')
    assert scene.witnessed_place('stone',place)['source_refs'][0]['source_id'] == 'n2'


def test_new_testimony_recalled_ahead_of_older_results_and_retracted_by_evidence(tmp_path):
    scene = SituationStore(tmp_path/'subject.db')
    memories = ReflectionMemoryStore(tmp_path/'reflection.db')
    memories.situation = scene
    key = '北馆'
    update(scene,'earlier',100,'入口有台阶',place_id=key)
    prev = dict(scope='place',key=key,content='入口有台阶',source_refs=[],person_ids=[],place_ids=[key])
    memories.save_situation_review('stone','place',key,1,[prev])
    scene.apply(scene.propose('stone',session_id='session',source='place_statement',source_id='line',occurred_at=101,
        changes={'所处空间':'对方称这里是北馆'},evidence=['line'],live_fields=['所处空间'],place_id=key))
    current, = memories.situation_experiences('stone','place',key,limit=1)
    assert '对方称这里是北馆' in current['content']
    scene.apply(scene.propose('stone',session_id='session',source='main',source_id='fix',occurred_at=102,
        changes={'所处空间':None},field_sources={'所处空间':{'scope_ref':'所处空间','supersedes':True,
            'evidence':['correction'],'reason':'当事人澄清前面说错地点'}}))
    assert scene.witnessed_place('stone',key) is None
    remaining, = memories.situation_experiences('stone','place',key)
    assert remaining['content'] == prev['content']


def test_legacy_recall_backlog_shares_idle_slots_with_people_and_places(tmp_path, monkeypatch):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    scene = SituationStore(repo.path)
    model = ReviewModel()
    recall = []
    update(scene, 'conversation', 10, '我在书店与人交谈', place_id='书店', person_ids=('lux',))
    for i in range(6):
        memories = ReflectionMemoryStore(tmp_path / 'reflection.sqlite3')
        worker = ReflectionExecutor(SimpleNamespace(situation=scene, repository=repo), SimpleNamespace(), memories, model)
        monkeypatch.setattr(memories, 'pending', lambda _: {'stage':'evaluate'})
        worker.handlers['evaluate'] = lambda *args: recall.append(True)
        assert worker.inner.mode() == 0
        if i == 1:
            assert len(model.requests) == 1 and not recall
        assert worker.tick('stone', force=True)
    assert len(recall) == 3
    assert len(model.requests) == 3
    assert memories.situation_experiences('stone', 'place', '书店')
    assert memories.situation_experiences('stone', 'person', 'lux')


def test_scheduler_extracts_overlapping_experiences_and_reuses_receipts(tmp_path):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    scene = SituationStore(repo.path)
    memories = ReflectionMemoryStore(tmp_path / 'reflection.sqlite3')
    model = ReviewModel()
    process = SimpleNamespace(situation=scene, repository=repo, activity_close=SimpleNamespace(close=lambda *a, **k: None),
                              activity_ledger=SimpleNamespace(list_experiences=lambda subject: ()))
    worker = ReflectionExecutor(process, SimpleNamespace(), memories, model)
    worker.handlers['behavior'] = lambda *args: None
    route = update(scene, 'input-1', 10, '一起走在江边', place_id='外滩', person_ids=('lux',))
    update(scene, 'input-2', 20, '走进书店', place_id='书店', evidence=('camera-2',))
    assert not worker.tick('stone', force=True, busy=lambda: True)
    assert worker.tick('stone', force=True)
    for _ in range(8):
        worker.tick('stone', force=True)
    assert len(model.requests) == 4 and route['process_id'] not in model.requests[0].input_text
    scoped = {p['回顾范围']: p for p in (json.loads(r.input_text) for r in model.requests)}
    assert '江边' not in json.dumps(scoped['地点 · 书店'], ensure_ascii=False)
    assert '书店' not in json.dumps(scoped['人物'], ensure_ascii=False)
    for kind, key, refs in [('journey', route['process_id'], ['input-1', 'input-2']),
                            ('place', '书店', ['input-2']), ('person', 'lux', ['input-1'])]:
        saved = memories.situation_experiences('stone', kind, key)
        assert len(saved) == 1
        assert [r['source_id'] for r in saved[0]['source_refs']] == refs
        assert not memories.situation_experiences('another', kind, key)
    assert memories.situation_cursor('stone') == 2
    worker.enqueue('stone', 'situation', {'scope': 'journey', 'key': route['process_id']})
    assert worker.tick('stone', force=True) and len(model.requests) == 4
    update(scene, 'input-3', 30, '又来书店', start_new=True, place_id='书店')
    worker.enqueue('stone', 'situation', {'scope': 'place', 'key': '书店'})
    assert worker.tick('stone', force=True)
    latest = memories.situation_experiences('stone', 'place', '书店')[0]
    assert [r['source_id'] for r in latest['source_refs']] == ['input-2', 'input-3']
    assert latest['person_ids'] == []


def test_ingest_retains_original_units_and_bounds_historical_associations(tmp_path):
    scene = SituationStore(tmp_path / 'subject.sqlite3')
    between = time.time() - 50
    update(scene, 'model-1', between-1, '门朝向街道', evidence=('activity-1',))
    update(scene, 'model-2', between+1, '已走到外滩', evidence=('activity-1',))
    update(scene, 'private', between+2, '借到私人的东西', person_ids=('other',), evidence=('someone',))
    update(scene, 'elsewhere', between+3, '已到另一站')
    sent = []
    def ingest(batch):
        sent.append(batch)
        return BackendIngestResult(subject_id=batch.subject_id, stored_marks={'seg': ['e']})
    shell = MemoryShell(SimpleNamespace(ingest_batch=ingest))
    shell.situation = scene
    when = datetime.fromtimestamp(between, timezone.utc)
    first = MemoryExperience('stone', 'LUX：你好', {'LUX': 'lux'}, source_ids=('activity-1',),
                             segment_id='seg', occurred_at=when, media=({'frame':'f'},))
    second = MemoryExperience('stone','另一句',source_ids=('someone',),segment_id='seg2',
                              occurred_at=datetime.now(timezone.utc))
    batch = MemoryBatch('batch', 'stone', (first, second), 3, 4, ('seg','seg2'))
    assert shell.ingest_batch(batch).stored_marks == {'seg':['e']}
    event, other = sent[0].experiences
    assert event.text.startswith('LUX：你好\n匠石稍后认为，')
    assert '【' not in event.text and ' · ' not in event.text
    assert '门朝向街道' in event.text and '外滩' not in event.text
    assert other == second and first.text == 'LUX：你好'
    assert event.ledger_text_chars == len(first.text)
    assert event.source_ids == first.source_ids and event.media == first.media
    assert sent[0].batch_id == batch.batch_id and len(sent[0].experiences) == 2


def test_reversal_immediately_retires_only_experiences_using_the_invalid_field(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 201)
    scene = SituationStore(tmp_path / 'scene.sqlite3')
    memory = ReflectionMemoryStore(tmp_path / 'reflection.sqlite3')
    memory.situation = scene
    old = scene.apply(scene.propose('stone', session_id='s', source='program', source_id='reading',
        occurred_at=10, evidence=['capture'], changes={'地点':'系统判定书店', '姿态':'在桌边'}))
    scope = ('journey', old['process_id'])
    def candidate(field):
        return dict(scope=scope[0], key=scope[1], content=field,
                    source_refs=[{'revision':old['revision'], 'fields':[field], 'source_id':'reading'}],
                    person_ids=[], place_ids=[])
    memory.save_situation_review('stone', *scope, old['revision'], [candidate('地点'), candidate('姿态')])
    assert len(memory.situation_experiences('stone', *scope)) == 2
    snap = scene.current('stone','s')
    assert '地点' in snap['scope_refs'].values()
    scene.apply(scene.propose('stone', session_id='s', source='main_cognition', source_id='new-input',
        occurred_at=12, evidence=['user-correction'], changes={'当时的位置':'实际在工作室'},
        field_sources={'当时的位置':{'scope_ref':'地点','supersedes':True,'evidence':['user-correction'],
                                     'reason':'对方明确纠正刚才所指的地点'}}))
    assert [row['content'] for row in memory.situation_experiences('stone', *scope)] == ['姿态']
    assert scene.history('stone')[-1]['changes']['地点'] == '系统判定书店'


def test_review_does_not_backfill_anonymous_evidence_with_a_later_name_or_place(tmp_path):
    from jshi.reflection.situation import review
    scene = SituationStore(tmp_path / 'scene.sqlite3')
    memories = ReflectionMemoryStore(tmp_path / 'reflection.sqlite3')
    first = update(scene, 'v', 10, '一人示意')
    update(scene, 'r', 20, '对方说这里是工作室', place_id='工作室')
    update(scene, 'u', 30, '对方自称 Lux', place_id='工作室', person_ids=('p',))
    returned = [
        {'content':'Lux 刚才一直在向我挥手', 'sources':['E1', 'E3']},
        {'content':'我在工作室里看见那人挥手', 'sources':['E1']},
        {'content':'看见一人示意，随后通过问答了解眼前的地方和交往对象。', 'sources':['E1','E2','E3']},
    ]
    returned = [operation(r['sources'],r['content']) for r in returned]
    host = SimpleNamespace(process=SimpleNamespace(situation=scene, profiles={'p':SimpleNamespace(label='Lux')}),
                           store=memories, ask=lambda *args: {'operations':returned}, checkpoint=lambda: None)
    from jshi.skill.base import SkillError
    for _ in range(2):
        with pytest.raises(SkillError):
            review(host,'stone',{'scope':'journey','key':first['process_id']})
        returned.pop(0)
    review(host, 'stone', {'scope':'journey','key':first['process_id']})
    saved = memories.situation_experiences('stone','journey',first['process_id'])
    assert [item['content'] for item in saved] == [returned[-1]['content']]


def test_archived_room_observation_survives_revising_a_person_but_honors_spatial_revisions(tmp_path):
    from jshi.situation import SPATIAL_SCOPE
    scene = SituationStore(tmp_path / 'scene.db')
    memory = ReflectionMemoryStore(tmp_path / 'reflection.db')
    memory.situation = scene
    saved = scene.apply(scene.propose('stone',session_id='s',source='quick',source_id='earlier',
        occurred_at=100,evidence=['photo'],changes={'可见特征':'认为是旧相识',SPATIAL_SCOPE:'认为在旧馆','现场理解':'说话人说明这里是旧馆'}))
    revision = saved['revision']
    view = {'kind':'archived_observation','source':'vision_snapshot','source_id':'photo'}
    def archive(key, refs):
        item = dict(scope='place',key=key,content='室内背景有一盏吊灯',person_ids=[],place_ids=[key],
                    source_refs=[view,*refs])
        memory.save_situation_review('stone','place',key,revision,[item])
    person = dict(kind='archived_observation',source='historical_situation',revision=revision,fields=['可见特征'])
    space = dict(person,fields=['可见特征',SPATIAL_SCOPE])
    archive('unnamed',[person])
    archive('spatial',[space])
    archive('named',[dict(kind='archived_observation',source='spoken_place',source_id='name'),dict(person,fields=['现场理解'])])

    def correct(field, text, at):
        scene.apply(scene.propose('stone',session_id='s',source='main',source_id=f'new-{at}',
            occurred_at=at,evidence=[f'quote-{at}'],changes={field:text},
            field_sources={field:{'scope_ref':field,'supersedes':True,'reason':'收到直接纠正'}}))
    def visible(key):
        return memory.situation_experiences('stone','place',key)
    correct('可见特征','当时认错人了',110)
    assert visible('unnamed')[0]['source_refs']==[view,person]
    assert visible('spatial')
    assert visible('named')
    correct(SPATIAL_SCOPE,'当时在另一个馆',120)
    assert not visible('spatial') and visible('unnamed')
    correct('现场理解','对方纠正了先前给出的地名',130)
    assert not visible('named') and visible('unnamed')


def test_place_testimony_survives_skipped_review_and_later_experience(tmp_path):
    from jshi.app.experience_panel import place_details
    from jshi.reflection.situation import review
    repo = SubjectRepository(tmp_path/'subject.sqlite3')
    scene = SituationStore(repo.path)
    memory = ReflectionMemoryStore(tmp_path/'reflection.sqlite3')
    memory.situation = scene
    process = SimpleNamespace(situation=scene,repository=repo,reflection_memory=memory)
    worker = ReflectionExecutor(process,SimpleNamespace(),memory,ReviewModel())
    worker.ask = lambda mode,subject,packet: {'operations':[
        dict(op='skip',target='',effect='none',value='temporary',reason='未发现生活规律',
             content='本次只说明了地点',sources=[e['材料'] for e in packet['过程材料']])]}
    key = '小程的家'
    latest = '对方再次确认这里是他家。'
    for index in (1,2):
        source = f'n{index}'
        scene.apply(scene.propose('stone',session_id='visit',source='place_statement',source_id=source,
            occurred_at=time.time(),changes={'地点陈述':'对方说这是他家。' if index == 1 else latest},
            evidence=[source],place_id=key))
        worker.tick('stone',force=True)
    def entries():
        with memory.connect() as db:
            return db.execute("select content,source_refs from situation_experiences where scope='place'").fetchall()
    assert not entries()
    assert not scene.pending_place_confirmation('stone')
    assert scene.witnessed_place('stone',key)['source_refs'][0]['source_id'] == 'n2'
    assert place_details(process,'stone',key) == [('地点命名依据',[latest])]

    content = '从门口向里看，挂钟墙与电视墙相对。'
    scene.apply(scene.propose('stone',session_id='visit',source='main',source_id='layout',
        occurred_at=time.time(),changes={'现场理解':content},evidence=['door-view','wall-view'],place_id=key))
    worker.ask = lambda mode,subject,packet: {'operations':[
        operation([e['材料'] for e in packet['过程材料']],content)]}
    review(worker,'stone',{'scope':'place','key':key})
    learned, = entries()
    assert learned['content'] == content
    assert json.loads(learned['source_refs'])[0]['evidence'] == ['door-view','wall-view']
    assert dict(place_details(process,'stone',key)) == {'地点经验':[content],'地点命名依据':[latest]}
