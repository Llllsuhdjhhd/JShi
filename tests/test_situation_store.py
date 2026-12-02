from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from jshi.situation import SituationStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    # Most events in this module use a synthetic timeline near t=100.
    monkeypatch.setattr('jshi.situation.store.time', lambda: 201)
    return SituationStore(tmp_path/'subject.sqlite3')


def propose(store, source_id, at, changes, *, baseline=None, session='visit-one', **kwargs):
    source = kwargs.pop('source', 'fast')
    baseline = baseline if baseline is not None else store.current('stone', session)
    return store.propose('stone', session_id=session, source=source, source_id=source_id,
        occurred_at=at, changes=changes, process_id=baseline['process_id'], base_revision=baseline['revision'], **kwargs)


def test_additive_bootstrap_restart_and_cross_session_context(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 201)
    path = tmp_path/'subject.sqlite3'
    with sqlite3.connect(path) as c:
        c.execute('create table activities (id text primary key)')
        c.execute("insert into activities values ('unrelated')")
    store = SituationStore(path)
    assert store.current('stone','s') == {
        'process_id':'', 'revision':0, 'session_id':'s', 'fields':{}, 'context':{},
        'scope_refs':{}, 'review_refs':{}, 'review_context':{}}
    patch = propose(store,'heard',100,{'在场':'程禾在门旁','问题':'门边标志是否与参观路线有关'},
                    live_fields=['在场'], evidence=['utterance-long-id','snapshot-long-id'], person_ids=['person-long-id'])
    first = store.apply(patch)
    assert first['status'] == 'applied' and first['revision'] == 1
    resumed = SituationStore(path)
    same = resumed.current('stone','visit-one')
    assert same['fields']['在场']['evidence'] == ['utterance-long-id','snapshot-long-id']
    assert same['context'] == {'本次现场线索':{'在场':'程禾在门旁'},'过程认识':{'问题':'门边标志是否与参观路线有关'}}
    other = resumed.current('stone','visit-two')
    assert other['process_id'] == same['process_id'] and other['revision'] == first['revision']
    assert '本次现场线索' not in other['context'] and '过程认识' not in other['context']
    assert other['context']['此前会话的现场线索（当前待核）']['在场'] == '程禾在门旁'
    assert resumed.apply(patch) == {**first,'duplicate':True}
    reconfirm = resumed.apply(propose(resumed,'here-again',200,{'在场':'程禾在门旁'},session='visit-two',live_fields=['在场']))
    assert reconfirm['revision'] == 2
    assert '在场' in resumed.context('stone','visit-two')['本次现场线索']
    with sqlite3.connect(path) as c:
        assert c.execute('select id from activities').fetchall() == [('unrelated',)]


def test_yesterdays_scene_recedes_but_can_still_be_reviewed(store, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 90000)
    store.apply(propose(store,'first',100,{'眼前人物':'刚才挥手','可见特征':'昨日的外套'}, live_fields=['眼前人物']))
    store.apply(propose(store,'today',89900,{'眼前陈述':'刚说明这是家'},session='today',live_fields=['眼前陈述']))
    snap = store.current('stone','today')
    assert list(snap['scope_refs'].values()) == ['眼前陈述']
    assert snap['context'] == {'本次现场线索':{'眼前陈述':'刚说明这是家'}}
    assert [r['name'] for r in store.display('stone','today')['fields']] == ['眼前陈述']
    assert any('眼前人物' in event['changes'] for event in store.history('stone'))


def test_budget_prioritizes_current_anchors_without_reasserting_yesterdays_live_state(store, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 90000)
    old = {'使用约定':'进场前先等对方领路。','说话位置':'来访者正站在门外。'}
    store.apply(propose(store,'agreement',100,old,place_id='workshop',live_fields=['说话位置'],evidence=['said']))
    store.apply(propose(store,'latest',89999,{'一声咳嗽':'刚才听见一声咳嗽。'},session='today',live_fields=['一声咳嗽']))
    def shown(place):
        return store.current('stone','today',places=(place,),field_chars=38)['context']
    assert shown('workshop') == {'此前留下的认识':{'使用约定':old['使用约定']}}
    assert shown('other') == {'本次现场线索':{'一声咳嗽':'刚才听见一声咳嗽。'}}
    assert '说话位置' in store.current('stone','today')['fields']


def test_overview_replaces_turn_notes_and_preserves_independent_relations(store):
    from jshi.situation import SPATIAL_SCOPE, SUMMARY_SCOPE
    store.apply(propose(store,'first',100,{SPATIAL_SCOPE:'在展馆入口。','现场理解-本句归属':'有人打招呼。',
        '现场理解-同伴关系':'一人正在给另一人带路。'},live_fields=['现场理解-本句归属','现场理解-同伴关系']))
    store.apply(propose(store,'latest',120,{SUMMARY_SCOPE:'我在展馆入口等同伴，一旁有人在指路。'},live_fields=[SUMMARY_SCOPE]))
    visible = [f['name'] for f in store.display('stone','visit-one')['fields']]
    assert visible[:2] == [SPATIAL_SCOPE, SUMMARY_SCOPE]
    assert '现场理解-同伴关系' in visible and '现场理解-本句归属' not in visible
    assert '现场理解-本句归属' in store.current('stone','visit-one')['fields']


def test_overview_working_view_and_expandable_same_session_evidence(store):
    from jshi.situation import SUMMARY_SCOPE
    clues = {f'线索{i}': f'第{i}处观察。' * 12 for i in range(10)}
    store.apply(propose(store,'details',95,clues, live_fields=list(clues)))
    store.apply(propose(store,'overview',110,{SUMMARY_SCOPE:'还可能在展馆门口，同行的人正在商量路线。'},
                        live_fields=[SUMMARY_SCOPE]))
    shared = store.current('stone','visit-one')['context']
    visible = {k for group in shared.values() for k in group}
    assert SUMMARY_SCOPE in visible and len(clues.keys() & visible) < len(clues)
    sidebar = store.display('stone','visit-one')
    assert {r['name'] for r in sidebar['detail_fields']} == clues.keys() - visible
    assert not store.display('stone','unrelated')['detail_fields']


def test_matched_place_experiences_are_shared_without_becoming_new_observations(store, tmp_path):
    from jshi.reflection.memory_store import ReflectionMemoryStore
    from jshi.situation import SPATIAL_SCOPE
    from jshi.voice.situation import read, Evidence
    from types import SimpleNamespace
    memories = ReflectionMemoryStore(tmp_path/'experience.db')
    memories.situation = store
    store.place_experiences = memories
    memories.save_situation_review('stone', 'place', 'gallery-1', 1, [
        {'scope':'place','key':'gallery-1','content':'展厅入口通往内院。','source_refs':['old-visit'],
         'person_ids':[],'place_ids':['gallery-1']},
        {'scope':'place','key':'gallery-1','content':'某人的私人预约。','source_refs':['old-visit'],
         'person_ids':['private'],'place_ids':['gallery-1']}])
    store.observe_space('stone','first-visit',scene=('previous-camera',1),frame='old',snapshot='old-space',at=80,
        text='走廊尽头有一段旋梯',label='展馆',place_id='gallery-1')
    store.observe_space('stone','visit-one',scene=('camera',1),frame='f1',snapshot='s1',at=110,
        text='我面前有扇玻璃门',label='展馆',place_id='gallery-1',label_refs=['old-label'],
        references=[{'feature':'前厅有铜门牌','visual_source':'previous-view','feature_source':'visual'}])
    frozen = store.current('stone','visit-one')
    fast = read(SimpleNamespace(situation=store),'stone','visit-one',{'I1':Evidence('u',111)})
    for view in (fast.material()['已有认识'], frozen['context']):
        value = view['本次现场线索'][SPATIAL_SCOPE]
        assert all(s in value for s in ('展馆','此处的既有经验','前厅有铜门牌','展厅入口通往内院','旋梯','玻璃门'))
        assert '私人预约' not in value
    assert '展厅入口通往内院' in store.display('stone','visit-one')['fields'][0]['value']
    assert '展厅入口通往内院' not in store.witnessed_place('stone','gallery-1')['content']
    store.observe_space('stone','visit-one',scene=('camera',2),frame='f2',snapshot='s2',at=120,
                        text='我到了露天广场',place_relation='changed')
    row = next(iter(store.current('stone','visit-one')['context'].values()))[SPATIAL_SCOPE]
    assert '玻璃门' in row and '既有经验' not in row and '内院' not in row


def test_concurrent_first_writers_and_partial_stale_merge(store):
    empty = store.current('stone')
    patches = [propose(store,str(i),100+i,{f'观察{i}':str(i)},baseline=empty) for i in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(store.apply, patches))
    assert sorted(row['revision'] for row in outcomes) == [1,2,3,4,5,6]
    assert len({row['process_id'] for row in outcomes}) == 1
    baseline = store.current('stone')
    fast = propose(store,'event',120,{'活动':'已开始看标志'},baseline=baseline)
    slow = propose(store,'event',120,{'活动':'打算离开','待问':'标志与哪条路线有关'},baseline=baseline,source='main')
    assert store.apply(fast)['revision'] == 7
    receipt = store.apply(slow)
    assert (receipt['status'], receipt['revision'], receipt['applied_fields'],receipt['rejected_fields']) == (
        'partial',8,['待问'],['活动'])
    assert store.current('stone')['fields']['活动']['value'] == '已开始看标志'
    assert store.apply(slow) == {**receipt,'duplicate':True}
    assert store.apply(propose(store,'older',110,{'活动':'更早的解释'}))['status'] == 'stale'
    assert [row['revision'] for row in store.history('stone',limit=2)] == [8,7]
    baseline = store.current('stone')
    retracted = store.apply(propose(store,'withdrawn',124,{'未决假设':None},baseline=baseline))
    assert retracted['applied_fields'] == ['未决假设']
    assert store.apply(propose(store,'delayed-first',123,{'未决假设':'当时以为仍在展馆'},baseline=baseline))['status'] == 'stale'
    assert '未决假设' not in store.current('stone')['fields']


def test_spatial_orientation_survives_interaction_and_a_misbound_reference(store):
    store.apply(propose(store, 'greeting', 100, {'现场理解':'有人向我开口'}))
    who = {'scope_ref':'现场理解', 'evidence':['two-views']}
    spatial = store.apply(propose(store, 'room', 102, {'所处空间':'转过镜头，仍看见同一扇窗和灯。'},
        field_sources={'所处空间':who}))
    assert spatial['field_results']['所处空间']['field'] == '所处空间'
    # Another speaker cannot overwrite the room by citing its scope.
    bad = store.apply(propose(store, 'bad', 103, {'谁在说话':'来人'},
        field_sources={'谁在说话':{'scope_ref':'所处空间','evidence':['answer']}}))
    assert bad['rejected_fields'] == ['谁在说话']
    store.apply(propose(store, 'later', 104, {**{f'话题{i}':'已提及' for i in range(13)}, '谁在说话':'同伴'}))
    snapshot = store.current('stone', 'visit-one')
    assert snapshot['fields']['谁在说话']['value'] == '同伴'
    assert snapshot['context']['过程认识']['所处空间'] == '转过镜头，仍看见同一扇窗和灯。'
    assert '所处空间' in snapshot['scope_refs'].values()
    assert store.display('stone','visit-one')['fields'][0]['name'] == '所处空间'


def test_existing_rejected_alias_is_released_without_rewriting_accepted_history(store):
    store.apply(propose(store, 'known', 100, {'现场理解':'访客已打招呼'}))
    steer = store.apply(propose(store, 'accepted', 101, {'交往进展':'访客仍在等我'},
        field_sources={'交往进展':{'scope_ref':'现场理解','evidence':['gaze']}}))
    with sqlite3.connect(store.path) as db:
        db.execute('alter table situation_aliases drop column accepted_revision')
        db.execute('insert into situation_aliases values(?,?,?,?)', ('stone',steer['process_id'],'所在位置','现场理解'))
    before = store.history('stone')
    reopened = SituationStore(store.path)
    assert reopened.history('stone') == before
    written = reopened.apply(propose(reopened, 'return', 104, {'所在位置':'仍在同一处','交往进展':'对方已离开'}))
    assert written['field_results']['所在位置']['field'] == '所在位置'
    assert written['field_results']['交往进展']['field'] == '现场理解'


def test_explicit_process_barrier_tombstones_and_same_place_over_visits(store):
    meta = {'person_ids':['person-a'], 'place_id':'place-x'}
    a = store.apply(propose(store,'first',100,{'目标':'听讲','在场':'有人'},**meta))
    old = store.current('stone')
    clear = store.apply(propose(store,'left',105,{'在场':None},**meta))
    assert clear['applied_fields'] == ['在场'] and '在场' not in store.current('stone')['fields']
    assert store.apply(propose(store,'late-person',104,{'在场':'有人'},baseline=old))['status'] == 'stale'
    b = store.apply(propose(store,'new',110,{'目标':'布置另一场展品'},start_new=True,**meta))
    assert b['status'] == 'started' and b['process_id'] != a['process_id']
    old_write = store.apply(propose(store,'tardy',115,{'提案':'私下讨论'},baseline=old))
    assert old_write['status'] == 'stale' and '提案' not in store.current('stone')['fields']
    assert store.apply(propose(store,'predates-boundary',108,{'提案':'仍然属于从前'}))['status'] == 'stale'
    last = store.end_process('stone',session_id='visit-two',source='main',source_id='end',occurred_at=120)
    assert last['process_id'] == b['process_id'] and not store.current('stone')['process_id']
    assert store.apply(propose(store,'old-arrival',112,{'提案':'属于刚才'}))['status'] == 'stale'
    again = store.apply(propose(store,'next',125,{'准备':'出发'},session='visit-three',person_ids=['person-b'],place_id='place-y'))
    assert again['process_id'] not in {a['process_id'], b['process_id']}
    assert [e['source_id'] for e in store.history('stone',process_id=b['process_id'])] == ['end','new']
    assert [e['source_id'] for e in store.history('stone',person_id='person-a',place_id='place-x')] == ['new','left','first']
    assert not store.history('stone',person_id='person-b',place_id='place-x')
    assert [e['source_id'] for e in store.history('stone',before_revision=b['revision'])] == ['left','first']


def test_reflection_spans_whole_process_and_source_time_is_explicit(store,monkeypatch):
    import jshi.situation.store as module
    clock = [1000.]
    monkeypatch.setattr(module,'time',lambda:clock[0])
    first = store.start_process('stone',session_id='s',source='system',source_id='visit',occurred_at=90)
    for i in range(25):
        clock[0] = 1000+i
        store.apply(propose(store,'source-'+str(i),100+i,{'进度':f'第{i}项'},
                    evidence=['subject-activity',f'line-{i}'],place_id='stable-place',person_ids=['stable-person']))
    # This observation cites the same activity but occurred later than the requested episode.
    store.apply(propose(store,'future',150,{'发现':'后来才看见'},evidence=['subject-activity']))
    store.apply(propose(store,'unchanged',160,{'发现':'后来才看见'},evidence=['subject-activity']))
    scope = {'process_id':first['process_id'], 'person_id':'stable-person','place_id':'stable-place'}
    sample = store.sample('stone',limit=5,**scope)
    assert sample['total'] == 25
    assert [e['changes']['进度'] for e in sample['rows']] == ['第0项','第6项','第12项','第18项','第24项']
    assert store.sample('stone',through_revision=4,**scope)['total'] == 3
    assert store.sample('stone',limit=0,**scope) == {'total':25,'rows':[]}
    assert store.next_process('stone',after_revision=0)['source_id'] == 'source-0'
    assert store.next_process('stone',after_revision=27) is None
    sources = store.for_sources('stone',['subject-activity','source-5'],at=105)
    assert [r['source_id'] for r in sources] == [f'source-{n}' for n in range(5,-1,-1)]
    assert sources[0]['matched_sources'] == ['subject-activity','source-5'] and not sources[0]['known_at_cutoff']
    assert not store.for_sources('stone',['subject-activity'],at=105,known_by=105)
    assert [r['source_id'] for r in store.for_sources('stone',['line-3'],at=1004,known_by=1004)] == ['source-3']
    assert not store.for_sources('other',['line-3']) and not store.for_sources('stone',['line-'])


@pytest.mark.parametrize(('decision','expected','invalidated'), [
    ('accept','当时说话者是来访人',True), ('keep','程序判断为登记人',False), ('unknown','尚待核实',True),
])
def test_review_of_program_confirmation_with_new_evidence(store, decision, expected, invalidated):
    store.apply(propose(store,'start',100,{'活动':'参观'}))
    before = store.current('stone','visit-one')
    original = store.apply(propose(store,'device',110,{'说话者':'程序判断为登记人'},source='program',
                                   evidence=['matched-voiceprint'],live_fields=['说话者'],baseline=before))
    later = propose(store,'new-voice',120,{'说话者':'当时说话者是来访人'},source='main',baseline=before,
                    field_sources={'说话者':{'occurred_at':118,'evidence':['speaker-correction'],
                                           'reason':'两人当面说明刚才是来访人开口'}})
    assert store.apply(later)['status'] == 'stale'
    assert store.apply(later)['duplicate']
    snap = SituationStore(store.path).current('stone','visit-two')
    token = snap['review_refs']['核1']
    code = next(k for k,v in snap['scope_refs'].items() if v == '说话者')
    display = snap['review_context']['待重审']['核1']
    assert '此前会话' in display['原先所据的判断'] and display['提议依据'] == '两人当面说明刚才是来访人开口'
    assert 'matched-voiceprint' not in str(snap['review_context'])
    resolution = propose(store,'evaluation',125,{'当时是谁在说话':'模型不应自由覆盖存下的原候选'},
        session='visit-two',baseline=snap,field_sources={'当时是谁在说话':{
            'recheck':token,'decision':decision,'reason':'重新对照原声纹与当事人的更正',
            'evidence':['reviewed-note'],'scope_ref':snap['scope_refs'][code]}})
    receipt = store.apply(resolution)
    assert receipt['field_results']['当时是谁在说话'] == {'field':'说话者','value':expected,'decision':decision}
    assert store.current('stone')['fields']['说话者']['value'] == expected
    assert not store.current('stone')['review_refs']
    assert store.apply(resolution) == {**receipt,'duplicate':True}
    assert store.invalidated_fields('stone',[original['revision']]) == (
        {original['revision']:{'说话者'}} if invalidated else {})
    history = store.conflicts('stone',process_id=before['process_id'])
    assert len(history) == 1 and history[0]['decision'] == decision
    assert history[0]['proposal']['evidence'] == ['speaker-correction'] and history[0]['proposal']['occurred_at'] == 118
    assert history[0]['original']['evidence'] == ['matched-voiceprint']
    assert history[0]['resolution']['reason'] == '重新对照原声纹与当事人的更正'
    assert store.history('stone')[0]['changes'] == {'说话者':expected}
    aliases = store.apply(propose(store,'another',130,{'当时是谁在说话':'又得到独立说明'},evidence=['further-evidence']))
    assert aliases['field_results']['当时是谁在说话']['field'] == '说话者'
    assert set(store.current('stone')['fields']) == {'活动','说话者'}


def test_changes_require_evidence_for_supersession_and_keep_process_boundary(store):
    first = store.apply(propose(store,'first',100,{'位置':'门边'},evidence=['original-frame']))
    snap = store.current('stone')
    scope = snap['scope_refs']['知1']
    bad = store.apply(propose(store,'same-image',110,{'人物位置':'窗边'},baseline=snap,source='independent-reader',
        field_sources={'人物位置':{'scope_ref':scope,'evidence':['original-frame'],'supersedes':True}}))
    assert bad['status'] == 'stale'
    conflict = store.current('stone')['review_refs']['核1']
    moved = store.apply(propose(store,'moving',120,{'位置':'走到楼梯旁'},evidence=['stairs-now']))
    assert not store.invalidated_fields('stone',[first['revision']])
    stale_resolution = propose(store,'old-review',121,{'位置':'窗边'},baseline=snap,
        field_sources={'位置':{'recheck':conflict,'decision':'accept','evidence':['review'],'reason':'重新核对'}})
    assert store.apply(stale_resolution)['status'] == 'stale'
    corrected = store.apply(propose(store,'amendment',122,{'人物位置':'辨认错了，楼梯旁的人是另一人'},
        field_sources={'人物位置':{'scope_ref':scope,'evidence':['different-person-confirmed'],'supersedes':True}}))
    assert corrected['status'] == 'applied'
    assert store.invalidated_fields('stone',[first['revision'],moved['revision']]) == {moved['revision']:{'位置'}}
    prior = store.current('stone')
    new = store.apply(propose(store,'switch',130,{'新活动':'去海边'},start_new=True))
    assert not store.current('stone')['review_refs']
    old = store.apply(propose(store,'old-input',131,{'位置':'仍在楼梯'},baseline=prior))
    assert old['status'] == 'stale'
    assert not store.conflicts('stone',process_id=new['process_id'])
    archived = store.conflicts('stone',process_id=first['process_id'])
    assert any(r['proposal']['value'] == '仍在楼梯' and not r['reviewable'] for r in archived)


def test_field_occurrences_and_sources_preserve_each_observation(store):
    store.apply(propose(store,'batch',140,{'位置':'A图看到门','行为':'B语句说明离开'},
        evidence=['old-pic','new-speech','unused-speech'], event_refs=['activity'],
        field_sources={'位置':{'occurred_at':100,'evidence':['old-pic']},
                       '行为':{'occurred_at':140,'evidence':['new-speech']}}))
    store.apply(propose(store,'mid',115,{'音乐':'旧图与录音对上了'},evidence=['old-pic']))
    assert store.for_sources('stone',['new-speech'],at=130) == []
    assert store.for_sources('stone',['unused-speech']) == []
    assert store.for_sources('stone',['old-pic'],at=130,limit=1)[0]['source_id'] == 'mid'
    batch = store.for_sources('stone',['activity'],at=110)[0]
    assert batch['occurred_at'] == 100 and batch['changes'] == {'位置':'A图看到门'}
    assert 'new-speech' not in batch['evidence']
    assert store.for_sources('stone',['new-speech'])[0]['applied_fields'] == ['行为']
    assert store.current('stone')['fields']['位置']['occurred_at'] == 100


def test_ensure_is_idempotent_and_can_share_initial_empty_snapshot(store):
    empty = store.current('stone')
    def ensure(ref):
        return store.ensure_process('stone',source='questions',source_id=ref,session_id='s',occurred_at=100,
                                    process_id=empty['process_id'],base_revision=empty['revision'])
    first = ensure('first-question')
    second = ensure('second-question')
    assert first['process_id'] == second['process_id'] and second['status'] == 'unchanged'
    assert ensure('first-question')['duplicate']
    field = store.apply(propose(store,'first-field',102,{'认识':'是带队参观'},baseline=empty))
    assert field['process_id'] == first['process_id']
    store.apply(propose(store,'next',110,{'新过程':'离开'},start_new=True))
    assert ensure('out-of-date-question')['status'] == 'stale'


def test_previous_dispute_can_be_settled_without_replacing_a_later_position(store):
    store.apply(propose(store,'open',90,{'活动':'走动'}))
    old = store.current('stone')
    at_door = store.apply(propose(store,'camera',100,{'位置':'门口'},evidence=['frame-1'],live_fields=['位置']))
    store.apply(propose(store,'witness',102,{'位置':'当时在长凳旁'},baseline=old,evidence=['speech-1']))
    upstairs = store.apply(propose(store,'later-camera',110,{'位置':'随后到了楼上'},evidence=['frame-2']))
    snap = store.current('stone')
    assert '此后登记的判断' in snap['review_context']['待重审']['核1']
    result = store.apply(propose(store,'review',112,{'位置':'长凳旁'},baseline=snap,
        field_sources={'位置':{'recheck':snap['review_refs']['核1'],'decision':'accept','reason':'证人解释的是先前那一刻',
                               'evidence':['witness-detail']}}))
    assert result['status'] == 'reviewed' and result['applied_fields'] == []
    assert result['field_results']['位置']['historical_only']
    assert store.current('stone')['fields']['位置']['value'] == '随后到了楼上'
    assert store.invalidated_fields('stone',[at_door['revision'],upstairs['revision']]) == {at_door['revision']:{'位置'}}
    assert store.history('stone')[0]['field_details']['位置']['value'] == '当时在长凳旁'


def test_reversal_after_explicit_upholding_invalidates_both_old_citations(store):
    store.apply(propose(store,'open',90,{'活动':'对话'}))
    before = store.current('stone')
    a = store.apply(propose(store,'program',100,{'说话者':'登记人'},evidence=['clip-a']))
    store.apply(propose(store,'ambiguous',101,{'说话者':'来访者'},baseline=before,evidence=['clip-b']))
    snap = store.current('stone')
    kept = store.apply(propose(store,'uphold',104,{'说话者':'仍沿用程序判断'},baseline=snap,
        field_sources={'说话者':{'recheck':snap['review_refs']['核1'],'decision':'keep','reason':'当时的异议不足',
                              'evidence':['review-a']}}))
    scope_ref = next(name for name in store.current('stone')['scope_refs'].values() if name == '说话者')
    store.apply(propose(store,'correction',110,{'说话者':'当事人更正，当时是另一人'},
        field_sources={'说话者':{'scope_ref':scope_ref,'supersedes':True,'evidence':['speaker-confirms-correction']}}))
    assert store.invalidated_fields('stone',[a['revision'],kept['revision']]) == {
        a['revision']:{'说话者'},kept['revision']:{'说话者'}}


def test_replaying_same_old_evidence_with_new_activity_id_does_not_revive_a_retracted_claim(store):
    original = store.apply(propose(store,'old-activity',100,{'在场':'原来的甲在场'},source='main',evidence=['old-clip']))
    current = store.current('stone')
    field = current['scope_refs']['知1']
    store.apply(propose(store,'human-correction',110,{'在场':'当事人纠正，原来是乙'},source='main',
        field_sources={'在场':{'scope_ref':field,'evidence':['independent-correction'],'supersedes':True}}))
    replay = store.apply(propose(store,'regenerated-activity',120,{'在场':'重跑旧判断，还是甲'},source='main',
                                 field_sources={'在场':{'scope_ref':field,'evidence':['old-clip'],'occurred_at':100}}))
    assert replay['status'] == 'unchanged' and not replay['applied_fields']
    assert not store.current('stone')['review_refs']
    assert store.current('stone')['fields']['在场']['value'] == '当事人纠正，原来是乙'
    assert store.invalidated_fields('stone',[original['revision']]) == {original['revision']:{'在场'}}


def test_separate_people_and_places_in_one_speech_batch(store):
    event = store.apply(propose(store,'interview',120,{'在画室':'甲在画室解释灯光','在大厅':'乙在大厅说明音响'},
        person_ids=['A','B'],evidence=['line-a','line-b','activity'],event_refs=['activity'],
        field_sources={'在画室':{'person_ids':['A'],'place_id':'画室','evidence':['line-a'],'occurred_at':100},
                       '在大厅':{'person_ids':['B'],'place_id':'大厅','evidence':['line-b'],'occurred_at':120}}))
    journey = store.sample('stone',process_id=event['process_id'])['rows'][0]
    assert set(journey['place_ids']) == {'画室','大厅'} and journey['place_id'] == ''
    assert set(journey['person_ids']) == {'A','B'} and len(journey['changes']) == 2
    for scope in ({'person_id':'A'},{'place_id':'画室'},{'place_id':'画室','person_id':'A'}):
        sampled = store.sample('stone',**scope)
        assert sampled['total'] == 1
        row = sampled['rows'][0]
        assert row['changes'] == {'在画室':'甲在画室解释灯光'} and row['evidence'] == ['line-a']
        assert row['person_ids'] == ['A'] and row['place_ids'] == ['画室'] and row['occurred_at'] == 100
        assert store.history('stone',**scope)[0] == row
    assert store.sample('stone',person_id='A',place_id='大厅') == {'rows':[],'total':0}
    assert store.for_sources('stone',['activity','line-a'])[0]['person_ids'] == ['A']
    assert store.for_sources('stone',['interview','line-b'])[0]['changes'] == {'在大厅':'乙在大厅说明音响'}
    assert not store.for_sources('stone',['interview','line-b'],person_id='A')
    assert store.for_sources('stone',['activity'],person_id='B')[0]['evidence'] == ['activity','line-b']

    # Run the normal reflection assembler, result validator and experience store.
    # Only the language model and the final episodic-memory backend are local test doubles.
    from datetime import datetime, timezone
    import json
    from types import SimpleNamespace
    from jshi.memory.contracts import BackendIngestResult, MemoryBatch, MemoryExperience
    from jshi.memory.shell import MemoryShell
    from jshi.models import ModelResponse
    from jshi.reflection.executor import ReflectionExecutor
    from jshi.reflection.memory_store import ReflectionMemoryStore
    from jshi.subject import SubjectRepository

    packets = []
    def generate(request):
        packet = json.loads(request.input_text)
        packets.append(packet)
        return ModelResponse(text=json.dumps({'operations':[{'op':'add','target':'','effect':'none','value':'reusable',
            'reason':'了解画室照明','content':'位置与灯光要分别核对','sources':['E1']}]}),
                             model='local-test')
    memories = ReflectionMemoryStore(store.path.parent/'reflection.sqlite3')
    process = SimpleNamespace(repository=SubjectRepository(store.path),situation=store)
    worker = ReflectionExecutor(process,SimpleNamespace(),memories,SimpleNamespace(name='local-test',generate=generate))
    worker.handlers['situation']('stone',{'scope':'person','key':'A'})
    assert [r['更新'] for r in packets[0]['过程材料']] == [{'在画室':'甲在画室解释灯光'}]
    experience = memories.situation_experiences('stone','person','A')[0]
    assert experience['person_ids'] == ['A'] and experience['place_ids'] == ['画室']
    assert experience['source_refs'][0]['evidence'] == ['line-a']

    deliveries = []
    def ingest(batch):
        deliveries.extend(batch.experiences)
        return BackendIngestResult(subject_id='stone',stored_marks={})
    shell = MemoryShell(SimpleNamespace(ingest_batch=ingest))
    shell.situation = store
    when = datetime.fromtimestamp(125,timezone.utc)
    item = MemoryExperience('stone','甲的这段经历',{'甲':'A'},source_ids=('activity','line-a'),
                            segment_id='segment-a',occurred_at=when)
    shell.ingest_batch(MemoryBatch('test','stone',(item,),1,2,('segment-a',)))
    assert '甲在画室解释灯光' in deliveries[0].text and '音响' not in deliveries[0].text


def test_legacy_event_with_only_whole_group_attribution_remains_queryable(store):
    store.apply(propose(store,'legacy',100,{'共同记录':'当时一起参观'},person_ids=['A','B'],
                        place_id='旧地点',evidence=['legacy-input']))
    # The original schema knew one place and one participant group for the entire event.
    with sqlite3.connect(store.path) as db:
        db.execute("update situation_events set field_details='{}',granular=0,event_refs='[]'")
        db.execute('delete from situation_field_members')
    restored = SituationStore(store.path)
    for event in (restored.history('stone',person_id='A',place_id='旧地点')[0],
                  restored.sample('stone',person_id='B',place_id='旧地点')['rows'][0],
                  restored.for_sources('stone',['legacy-input'],person_id='A')[0]):
        assert event['changes'] == {'共同记录':'当时一起参观'}
        assert event['person_ids'] == ['A','B'] and event['place_ids'] == ['旧地点']
        assert event['evidence'] == ['legacy-input']


def test_rotating_camera_accumulates_views_and_keeps_uncertain_evidence_separate(store, monkeypatch):
    from jshi.situation import SPATIAL_SCOPE
    monkeypatch.setattr('jshi.situation.store.time', lambda: 130)
    def view(n, text, relation, prior='', segment=0, place='visit-a', stream='camera'):
        store.observe_space('stone', 's', scene=(stream, segment), frame=f'f{n}', snapshot=f'v{n}',
                            at=100+n, text=text, compared_frame=prior, place_relation=relation, place_id=place)
    def shown():
        return store.current('stone', 's')['context']['本次现场线索'][SPATIAL_SCOPE]
    def experience(key):
        return store.witnessed_place('stone', key)
    view(1, '红色吊灯下方有黄色海报', 'unknown')
    name = store.name_observed_space('stone', store.current('stone','s'), scene=('camera', 0),
        label='北馆', place_id='north', quote='这里是北馆', input_id='spoken', snapshot='v1', frame='f1', at=101)
    assert name['applied_fields'] == [SPATIAL_SCOPE]
    view(2, '一侧电子琴上方挂着地图', 'same', 'f1')
    for n in range(3, 11):
        view(n, f'红色吊灯下方的黄色海报仍在原位，观察点{n}', 'same', f'f{n-1}')
    assert all(word in shown() for word in ('北馆','电子琴','红色吊灯'))
    stored = store.current('stone','s')['fields'][SPATIAL_SCOPE]
    assert len(stored['support']['space']['views']) <= 6

    view(11, '视线被白布遮挡', 'unknown')
    view(12, '白布变成灰色', 'same', 'f11')  # Compared only to the unresolved view.
    assert '白布变成灰色' in shown() and '待核' in shown()
    assert '白布' not in experience('north')['content']
    history = store.for_sources('stone', ['v12'])[0]
    assert '白布变成灰色' in history['changes'][SPATIAL_SCOPE] and history['place_id'] == ''
    old_refs = experience('north')['source_refs'][0]['evidence']
    assert 'v12' not in old_refs
    monkeypatch.setattr('jshi.situation.store.time', lambda: 230)
    assert '白布' not in shown() and '电子琴' in shown()
    monkeypatch.setattr('jshi.situation.store.time', lambda: 130)
    store.apply(propose(store, 'consider', 113, {SPATIAL_SCOPE:'视线仍被遮挡'}, session='s',
                        live_fields=(SPATIAL_SCOPE,), evidence=['v12']))
    assert '视线仍被遮挡' in shown() and '电子琴' in shown()
    view(14, '吊灯旁的一侧另有拱窗', 'same', 'f1')
    assert '拱窗' in shown() and '白布' not in shown()

    view(15, '运河边有条石桥', 'changed', segment=1, place='canal')
    current = store.current('stone','s')['fields'][SPATIAL_SCOPE]
    assert '石桥' in current['value'] and '北馆' not in current['value']
    assert '此前经过' in shown() and '北馆' in shown()
    assert '北馆' not in experience('canal')['content']
    assert set(experience('canal')['source_refs'][0]['evidence']) == {'v15', 'f15'}
    assert {'spoken','f1'} <= set(current['support']['space']['route'][0]['refs'])
    assert '此前经过' in store.display('stone','s')['fields'][0]['value']
    monkeypatch.setattr('jshi.situation.store.time', lambda: 3900)
    old_space = store.context('stone','s')['本次会话较早所见（当前待核）'][SPATIAL_SCOPE]
    assert '石桥' in old_space and '此前经过' not in old_space
    view(16, '展厅有一排雕像', 'unknown', place='other', stream='unrelated-device')
    assert '石桥' not in experience('other')['content']
    assert 'f15' not in experience('other')['source_refs'][0]['evidence']


def test_naming_an_unplaced_view_does_not_relabel_the_previous_layout(store):
    from jshi.situation import SPATIAL_SCOPE
    store.observe_space('stone','s',scene=('camera',0),frame='f1',snapshot='v1',at=10,text='石桥跨过河面',
                        place_id='canal',label='运河',place_relation='unknown')
    store.observe_space('stone','s',scene=('camera',0),frame='f2',snapshot='v2',at=11,text='高窗下摆有电子琴',
                        place_relation='unknown')
    snap = store.current('stone','s')
    unlinked = store.name_observed_space('stone',snap,scene=('camera',0),label='琴房',place_id='room',
                quote='这里是琴房',input_id='unlinked',snapshot='raw',frame='raw',at=11.5)
    assert unlinked['rejected_fields'] == [SPATIAL_SCOPE]
    result = store.name_observed_space('stone',snap,scene=('camera',0),label='琴房',place_id='room',
                quote='这里是琴房',input_id='report',snapshot='v2',frame='f2',at=12)
    assert result['applied_fields'] == [SPATIAL_SCOPE]
    room = store.witnessed_place('stone','room')
    assert '电子琴' in room['content'] and '石桥' not in room['content']
    assert set(room['source_refs'][0]['evidence']) == {'v2', 'f2', 'report'}
    assert '石桥' in store.witnessed_place('stone','canal')['content']


def test_slow_interpretation_with_an_old_place_key_preserves_grounded_views(store):
    from jshi.situation import SPATIAL_SCOPE
    store.observe_space('stone','s',scene=('camera',0),frame='f1',snapshot='v1',at=10,text='石桥跨过河面',
                        place_id='canal', label='北岸', place_relation='unknown')
    grounded = store.apply(propose(store,'slow',11,{SPATIAL_SCOPE:'我在石桥旁'},session='s',
                                  evidence=['v1','author'],place_id='older-unnamed-key'))
    assert grounded['applied_fields'] == [SPATIAL_SCOPE]
    field = store.current('stone','s')['fields'][SPATIAL_SCOPE]
    assert field['support']['place_id'] == 'canal' and '石桥跨过河面' in field['value']
    unlinked = store.apply(propose(store,'other',12,{SPATIAL_SCOPE:'我在山坡'},session='s',
                                  evidence=['another-view'],place_id='hills'))
    assert unlinked['rejected_fields'] == [SPATIAL_SCOPE]
    snap = store.current('stone','s')
    assert snap['fields'][SPATIAL_SCOPE]['value'] == field['value'] and snap['review_refs']
