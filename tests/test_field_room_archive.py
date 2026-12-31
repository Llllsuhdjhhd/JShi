"""Room changes, speaker boundaries and per-change review. Uses only tmp_path."""
import json
from types import SimpleNamespace

import pytest

from jshi.app.voice_judge import _continuing_speech
from jshi.situation import field_archive as queue, field_experience as experience
from jshi.situation import field_journal as journal, field_places as places, field_watches
from jshi.situation import field_protocol as protocol
from jshi.voice.cloud_alignment import align_words
from jshi.voice.contracts import Transcript, TimedWord, SpeechSegment
from tests.test_field_speaker_attribution import engine, inputs, spoken


def test_pre_roll_is_not_a_second_voice_but_a_second_tail_speaker_is():
    source = Transcript('嗯，是的，好冷。', '1', 0, 1600, True, words=(
        TimedWord('嗯',400,600),TimedWord('是的',600,1100),TimedWord('好',1100,1520),TimedWord('冷',1520,1600)))
    def voice(start, end, who):
        return SpeechSegment([], who, start, end, False, 'voice-' + who, .9)
    segments = [voice(0,400,'noise'),voice(400,1520,'A')]
    whole, = align_words(source, segments)
    assert whole.text == source.text and whole.voiceprint_id == 'voice-A'
    assert json.loads(whole.identity_note)['unaligned_tail_ms'] == [1520,1600]
    first, second = align_words(source, segments + [voice(1520,1600,'B')])
    assert second.voiceprint_id == 'voice-B' and first.text + second.text == source.text


def test_stated_home_and_room_timeline(tmp_path):
    worker = engine(tmp_path,None)
    for i,text in enumerate(['这也是我家，这是书房。', '这也是我家，这是另外一个房间。',
                             '这是我家吗？', '这不是我家。'],1):
        worker.record_dialogue_turn('stone','s',str(i),i,utterances=[spoken(i,'lux',text)])
    with worker.store._transaction(write=True) as db:
        first = places.current_visit(db,'stone','s',1)
        next_room = places.current_visit(db,'stone','s',3)
        assert first['home'] == next_room['home'] and next_room['home_name'] == 'lux家'
        assert first['room_name'] == '书房' and next_room['room_name'] == ''
        assert places.different(db,'stone',first['room'],next_room['room'])
        assert places.current_visit(db,'stone','s',4) is None
        assert places.current_visit(db,'stone','other',1) is None
        assert journal._place_guard(db,'stone','s',{'类别':'所在与所见'},None,[{'source':'慢看'}],1)
        assert journal._place_guard(db,'stone','s',{'类别':'地点识别'},None,[{'source':'快看'}],3)
        assert journal._place_guard(db,'stone','s',{'类别':'疑问','操作':'已解决'},
                                    {'text':'这里是哪一间房间？'},[{'source':'人物'}],4)
        assert not places.home_statement('照片里这是我家。')
        assert not places.home_statement('这里是我家附近。')


def test_place_name_collision_and_corrected_alias(tmp_path):
    worker = engine(tmp_path,None)
    with worker.store._transaction(write=True) as db:
        home = places.new_unit(db,'stone')
        room = places.new_unit(db,'stone',parent=home)
        places.bind(db,'stone',room,'书房',[1])
        places.bind(db,'stone',room,'小房间',[2],relation='alias')
        places.bind(db,'stone',room,'杂物间',[3],relation='correction')
        row=places.unit(db,'stone',room)
        assert json.loads(row['aliases'])==['小房间']
        with pytest.raises(ValueError):
            places.bind(db,'stone',home,'家',[1],parent=room)
        with pytest.raises(ValueError):
            places.bind(db,'stone',room,'lux',[1])
        db.execute("insert into field_profiles(subject,kind,name,anchor) values('stone','place','LUX','old')")
        assert not experience.recall(db,'stone',[('place','old')])
        assert not any(p['anchor']=='old' for p in experience.active_profiles(db,'stone'))
        journal.initialize(db)
        assert places.unit(db,'stone',home)['name']==''


def test_conflicting_room_names_open_one_question_and_alias_resolves_it(tmp_path):
    worker = engine(tmp_path, None)
    for i,text in enumerate(('这是我家，这是书房。','这是杂物间。','这是杂物间。','这里也叫杂物间。'),1):
        worker.record_dialogue_turn('stone','s',str(i),i,utterances=[spoken(i,'lux',text)])
        row, = inputs(worker)
        with worker.store._transaction(write=True) as db:
            assert journal.commit_field(db,'stone','s',{'E1':row},{},{'E1':[]},journal.version(db,'stone'))
            assert len([r for r in journal.facts(db,'stone','s') if r['kind']=='疑问']) == int(i in (2,3))
            assert 'lux家' in journal.clarity_header(journal.snapshot(db,'stone','s'))


def test_eyewitness_cannot_expand_door_into_old_room():
    actual = '浅木色门上有铜色门把手。'
    item = {'依据性质':'目击','选中原句':[{'input':9959,'原句':actual}],
            '内容':actual+'白色多屉柜旁有红灯、葫芦福字和水壶。'}
    assert journal._ground_scene_text(item,[dict(id=9959,source='慢看',text=actual)]) == actual


def add_version(db,version,entries):
    db.execute("insert into field_versions values('stone',?,'s',1,?,'[]')",(version,journal.pack(entries)))


def evidence(db):
    for i,src,meta in [(1,'慢看',{}),(2,'人物',{'owners':{'OBJ-lux':'lux'}})]:
        db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
                      values(?,'stone','s',?,?,'材料',1,1,'木门',?,'field',0,1)""",(i,src,str(i),journal.pack(meta)))


def change(i,ref=1,kind='所在与所见'):
    return dict(类别=kind,事实=i,对象=str(i),内容='完整旧卡',本次增量='木门',处置='新增',依据=[ref])


def skip(prompt, *, material, response_schema):
    return {v:[dict(操作='跳过',依据=[v])] for v in material['待回顾']}


def test_archive_nonlossy_queue_and_lanes(tmp_path):
    store=engine(tmp_path,None).store
    with store._transaction(write=True) as db:
        evidence(db)
        add_version(db,1,[change(n) for n in range(40)]+[change(40,2),change(41,2,'人物现况')])
    seen=[]
    def ask(prompt, *, material, response_schema):
        assert '完整旧卡' not in str(material)
        assert '肖像所见' not in str(response_schema) and '称呼' not in str(response_schema)
        seen.append((prompt,len(material['待回顾'])))
        if prompt == protocol.ARCHIVE_PERSON:
            return {'V1':[dict(操作='新增',档案='P1',目标='新',类别='活动与习惯',内容='活动',依据=['V1'])]}
        return skip(prompt,material=material,response_schema=response_schema)
    for _ in range(12):
        experience.review(store,'stone',ask)
    assert seen==[(protocol.ARCHIVE_PLACE,5)]*8+[(protocol.ARCHIVE_PERSON,1)]
    with store._transaction() as db:
        assert not queue.due(db)
        assert db.execute("select count(*) from field_review_items").fetchone()[0]==42
        assert db.execute("select count(*) from field_experiences").fetchone()[0]==1
        assert '人物轨迹' in db.execute("select detail from field_review_items where change_idx=40").fetchone()[0]


def test_isolated_failure_blocks_only_its_dependency_and_transient_keeps_queue(tmp_path):
    store=engine(tmp_path,None).store
    with store._transaction(write=True) as db:
        evidence(db)
        add_version(db,1,[change(1),change(1),change(2)])
    def fail(*a,**kw):
        raise TimeoutError('offline')
    with pytest.raises(TimeoutError):
        experience.review(store,'stone',fail)
    def truncated(*a,**kw):
        raise ValueError('length')
    experience.review(store,'stone',truncated)
    experience.review(store,'stone',truncated)
    experience.review(store,'stone',skip)
    with store._transaction() as db:
        assert not queue.due(db)
        assert [r[0] for r in db.execute('select status from field_review_items order by change_idx')]==[
            '失败待复核','待处理','已跳过']


def test_retracted_after_enrollment_does_not_block_the_next_page(tmp_path):
    store = engine(tmp_path, None).store
    with store._transaction(write=True) as db:
        evidence(db)
        add_version(db, 1, [change(1), change(2)])
        queue.enroll(db,'stone')
        db.execute("""insert into field_changes(subject,session,version,fact,op)
                      values('stone','s',2,1,'撤回')""")
        job, = queue.page(db, 'stone', 4)
        assert job['fact'] == 2
        assert db.execute('select status from field_review_items where fact=1').fetchone()[0] == '已跳过'


def test_incomplete_request_not_a_watch_and_no_forced_voice_condition():
    action = dict(操作='新增', 要做的事='跟我打个招呼', 触发条件='回来并开口', 关注信号=['视觉','对话'])
    fn = field_watches.completed_actions
    assert not fn([action],'incomplete',['等我回来'])
    assert not fn([action],'complete',['等我回来的时候，你…'])
    assert fn([action],'complete',['等我回来的时候，你','你尽快跟我打个招呼'])[0]['关注信号']==['视觉']
    assert fn([action],'complete',['等我回来开口了再打招呼'])==[action]


def test_entry_review_is_tied_to_recent_voice():
    voice = SimpleNamespace(method='voiceprint_match',status='recognized',object_id='A')
    j=SimpleNamespace(utterances=[SimpleNamespace(speaker=voice,overlap=False,text='好')],overlap=False,state='idle',cutoff=20000)
    assert _continuing_speech(j,('A',5000))
    assert not _continuing_speech(j,('A',4900))
    assert not _continuing_speech(j,('B',18000))
    j.overlap=True
    assert not _continuing_speech(j,('A',19000))



def test_return_request_from_observed_two_utterances(tmp_path):
    worker=engine(tmp_path,None)
    first='那要不这样吧？我们还是做个，做个那个我先去刷个牙，然后等一下我回来的时候，你。'
    second='你尽快跟我打个招呼，好不好？'
    wrong = dict(操作='新增', 触发条件='回来并开口',要做的事='再问他要做什么')
    assert not field_watches.completed_actions([wrong],'complete',[first])
    edits = field_watches.completed_actions([], 'complete', [first,second],continuation_owner='OBJ-lux')
    assert not field_watches.completed_actions([], 'complete', [first, second])
    with worker.store._transaction(write=True) as db:
        field_watches.apply_actions(db,'stone','s',edits)
        item, = field_watches.list_active(db,'stone','s')
        assert item['owner']=='OBJ-lux' and item['trigger_kinds']==['视觉']
        assert '开口' not in item['condition'] and '招呼' in item['goal']


def test_only_unique_current_recipient_can_receive_greeting():
    from jshi.app.voice_receipts import lone_greeting_recipient, return_greeting
    assert return_greeting('你回来啦，我可一直在这里等着呢。')
    assert not return_greeting('好，那就先这样。')
    assert not return_greeting('等你回来了再聊。')
    frame=dict(frame='f',observed_at=10,status='completed')
    sample=dict(frame='f',captured=10,analysis=[
        dict(**frame,module='face',result={'faces':[dict(face='F1',identity_status='confirmed',object_id='lux-id')]}),
        dict(**frame,module='local_detection',result={'detections':[{'class':'person'}]})])
    assert lone_greeting_recipient(sample,{'F1':'lux-id'})=='lux-id'
    sample['analysis'][1]['result']['raw_person_count']=2
    assert lone_greeting_recipient(sample,{'F1':'lux-id'}) is None


def test_visual_summary_excludes_furniture_but_keeps_person(tmp_path):
    worker=engine(tmp_path,None)
    worker.session_for_time=lambda at:'s'
    with worker.store._transaction(write=True) as db:
        evidence(db)
        db.execute("""update field_inputs set meta='{"capture_id":"cam"}'""")
        for i,kind,text in [(1,'所在与所见','多屉柜和葫芦福字'), (2,'人物现况','穿外套的人')]:
            snapshot=dict(active=1,id=i,captured=1,sources=[i],kind=kind,text=text)
            db.execute("insert into field_fact_history values('stone','s',?,1,1,?)",(i,journal.pack(snapshot)))
    assert '多屉柜' in str(worker.summary('stone',2,'cam'))
    assert worker.vision_summary('stone',2,'cam')['已知发现']=={1:'穿外套的人'}


def test_stale_write_never_creates_anonymous_space(tmp_path):
    store=engine(tmp_path,None).store
    with store._transaction(write=True) as db:
        evidence(db)
        add_version(db,1,[change(5)])
    def revoked(prompt,*,material,response_schema):
        with store._transaction(write=True) as db:
            db.execute("""insert into field_changes(subject,session,version,fact,at,op)
                        values('stone','s',2,5,2,'撤回')""")
        return {'V1':[dict(操作='新增',档案='新地点',目标='新',类别='典型陈设',内容='木门',依据=['V1'])]}
    experience.review(store,'stone',revoked)
    with store._transaction() as db:
        assert not db.execute("select id from field_profiles where kind='place'").fetchone()
        assert db.execute("select status from field_review_items").fetchone()[0]=='已跳过'



def test_entry_review_uses_only_last_confirmed_delivery_to_same_speaker():
    voice = SimpleNamespace(method='voiceprint_match', status='recognized', object_id='A')
    line = SimpleNamespace(speaker=voice, overlap=False, text='你没觉得我在跟你说话吗？')
    j = SimpleNamespace(utterances=[line], overlap=False, state='completed',
                        cutoff=16750, snapshot={'reply_id': 'answer'})
    prior = ('A', 0)
    played = {'reply_id': 'answer', 'targets': ['A'], 'at': 11786}
    assert not _continuing_speech(j, prior)
    assert _continuing_speech(j, prior, played)
    for change in [dict(at=16751), dict(at=1000), dict(targets=['B']), dict(targets=[]),
                   dict(targets=['A', 'B']), dict(reply_id='older')]:
        assert not _continuing_speech(j, prior, {**played, **change})
    assert not _continuing_speech(j, None, played)
    j.state = 'paused'
    assert not _continuing_speech(j, prior, played)
    j.state = 'completed'
    voice.method = 'score_confirmation'
    assert not _continuing_speech(j, prior, played)
