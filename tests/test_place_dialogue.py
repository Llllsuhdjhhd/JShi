"""A Say Hello proposal, an audible question and a person's answer are distinct events."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.app.visual_arrival import VisualArrival
from jshi.situation import field_places as places, place_dialogue, place_segments as segments
from jshi.subject.wakeups import WakeQueue
from tests.test_field_speaker_attribution import engine, spoken
from tests.test_place_recall_independence import picture
from tests.test_place_segments import see, tell, played
from tests.test_voice import process

COMPARE = '这里和刚才的书房是同一间还是另一间？'


@pytest.fixture
def worker(tmp_path):
    w = engine(tmp_path, None)
    w.original = lambda subject, key: picture(key != 'f1')
    return w


def test_description_names_the_unit_and_alias_does_not_rewrite_visual_evidence(worker):
    frame = see(worker, 1, '左侧有门框，后面是窗户')
    tell(worker, 2, '这是我家。')
    played(worker, 3, text='这是家里的哪一间呀？')
    tell(worker, 4, '有各种杂物的房间。')
    tell(worker, 5, '这里也叫有吊灯和地图画像挂墙上的房间。')
    with worker.store._transaction() as db:
        room = segments.owner(db, 'stone', frame)['room']
        unit = places.unit(db, 'stone', room)
        assert unit['category'] == '房间' and unit['parent']
        assert unit['name'] == '有各种杂物的房间'
        assert '有吊灯和地图画像挂墙上的房间' in unit['aliases']
        assert db.execute("select count(*) from field_profiles where category='房间'").fetchone()[0] == 1
        assert db.execute("select description from field_place_views where profile=?", (room,)).fetchone()[0] == ''
        assert not db.execute("select 1 from field_experiences where profile=?", (room,)).fetchone()


@pytest.mark.parametrize('words', ['有各种杂物的房间。', '如果这是有红灯的房间。', '这是有人的房间。'])
def test_bare_or_speculative_description_does_not_assign_a_room(worker, words):
    frame = see(worker, 1)
    tell(worker, 2, words)
    with worker.store._transaction() as db:
        assert not segments.owner(db, 'stone', frame)['room']


def move(w, *, capture='a'):
    first = see(w, 1)
    tell(w, 2, '这是我家。')
    tell(w, 3, '这是书房。')
    second = see(w, 5, '浅木色门框与把手', marker=2, capture=capture, place_relation='changed',
                 place_recall='unknown')
    tell(w, 6, '这还是我家。')
    return first, second


@pytest.mark.parametrize('words,answer', [
    ('同一间。','same'), ('还是那间，只是换了个方向。','same'), ('只是换了个角度。','unclear'),
    ('没换屋，我转了个身。','same'), ('没换，我就把电脑转了个方向。','same'),
    ('对，就刚才看电脑那屋。','unclear'), ('不是，刚出来到门口。','unclear'), ('同一间吗？','unclear'),
    ('书房。','same'), ('另一间。','other'), ('这是我家的另外一个房间。','other'),
    ('客厅。','named'), ('这还是我家。','home'), ('对。','unclear'), ('是的。','unclear'),
    ('嗯，还是同一间呀。','same'), ('同一间，刚才把灯关了。','same'), ('不是，换了个屋。','other'),
    ('同一间，还是另一间？','unclear'), ('同一间，哦不对。','unclear'), ('换了个方向。','unclear'),
])
def test_compare_tracks_the_prior_room_through_a_home_only_restatement(worker, words, answer):
    first, second = move(worker)
    played(worker, 7, text=COMPARE)
    later = see(worker, 8, '另一角度', marker=2)
    tell(worker, 9, words)
    with worker.store._transaction() as db:
        before = segments.owner(db,'stone',first)
        current = places.current_visit(db,'stone','s',10)
        asked = segments.owner(db,'stone',second)
        assert current['home'] == before['home']
        assert not segments.owner(db,'stone',later)['room']
        assert asked['room'] == current['room']
        pair = db.execute('select * from field_place_answers').fetchone()
        assert pair['target'] == second
        assert bool(pair['reply']) == (answer != 'unclear')
        assert db.execute("select json_extract(meta,'$.speaker_words') from field_inputs order by id desc limit 1").fetchone()[0] == words
        if answer == 'same':
            assert current['room'] == before['room'] and current['room_name'] == '书房'
        elif answer == 'other':
            assert places.different(db,'stone',before['room'],current['room'])
            assert current['room_name'] == ''
        elif answer == 'named':
            assert current['room_name'] == '客厅' and current['room'] != before['room']
        else:
            assert current['room'] is None
        assert db.execute("select count(*) from field_profiles where category='房间'").fetchone()[0] == (
            2 if answer in ('other','named') else 1)


@pytest.mark.parametrize('case', ['draft','partial','wrong-room','other-speaker','unknown','expired',
                                  'new-segment','new-camera','other-question','suspended','intervening'])
def test_unanchored_short_choice_does_not_change_the_room(worker, case):
    first, second = move(worker, capture='b' if case == 'new-camera' else 'a')
    played(worker,7,actual=case!='draft', text={'partial':COMPARE[:-1],
        'wrong-room':COMPARE.replace('书房','厨房')}.get(case,COMPARE))
    if case == 'new-segment':
        see(worker,8, marker=3)
    if case == 'intervening':
        tell(worker,8,'我再想想。',status='unknown')
    if case == 'other-question':
        played(worker,8,text='你现在方便吗？')
    if case == 'suspended':
        with worker.store._transaction(write=True) as db:
            rev = segments.owner(db,'stone',first)['revision']
            segments.revise(db,'stone',{first:rev},None,[first],'前一张图的归属待核')
    worker.record_dialogue_turn('stone','s','reply',40 if case=='expired' else 9,
        speaker_label='对方', speaker_id='someone-else' if case=='other-speaker' else 'OBJ-lux',
        speaker_status='unknown' if case=='unknown' else 'recognized', user_text='同一间。')
    with worker.store._transaction() as db:
        assert not segments.owner(db,'stone',second)['room']
        assert not db.execute('select 1 from field_place_answers where reply is not null').fetchone()


def test_only_room_confirmation_can_promote_tentative_recognition(worker):
    first = see(worker, 1)
    with worker.store._transaction(write=True) as db:
        room = places.new_unit(db,'stone',category='房间',anchor='known')
        places.bind(db,'stone',room,'书房',[first])
        segments.recognize(db,'stone',first,'known')
    tell(worker,2,'这是我家。')
    with worker.store._transaction() as db:
        assert not places.current_visit(db,'stone','s',2)['room']
        assert segments.owner(db,'stone',first)['tentative']
    tell(worker,3,'这是书房。')
    with worker.store._transaction() as db:
        assert places.current_visit(db,'stone','s',3)['room'] == room
        assert not segments.owner(db,'stone',first)['tentative']


def test_undo_to_same_room_guess_clears_confirmation_but_keeps_home(worker):
    frame = see(worker, 1)
    with worker.store._transaction(write=True) as db:
        room = places.new_unit(db, 'stone', category='房间', anchor='known')
        places.bind(db, 'stone', room, '书房', [frame])
        segments.recognize(db, 'stone', frame, 'known')
    tell(worker, 2, '这是我家，这是书房。')
    with worker.store._transaction(write=True) as db:
        visit = places.current_visit(db, 'stone', 's', 2)
        assert visit['room'] == room and visit['home']
        revision = segments.owner(db, 'stone', frame)['revision']
        segments.undo(db, 'stone', {frame:revision}, '撤回本次确认')
        owner = segments.owner(db, 'stone', frame)
        assert owner['room'] == room and owner['tentative']
        now = places.current_visit(db, 'stone', 's', 3)
        assert now['home'] == visit['home']
        assert now['room'] is None and not now['room_name'] and not now['room_anchor']


def arrival(w, now, monkeypatch):
    monkeypatch.setattr('jshi.app.visual_arrival.time',lambda: now[0])
    session = SimpleNamespace(accepting=True)
    conversation = SimpleNamespace(session_id='s',wakeups=WakeQueue(clock=lambda:now[0]))
    item = VisualArrival(SimpleNamespace(sayhello=None),'stone',SimpleNamespace(store=None,field_organizer=w),
                         SimpleNamespace(active=session),conversation=lambda:conversation,
                         busy=lambda:False,text_wakes=None)
    item._last_live = ({'id':'current','frame':'f36','captured':now[0]},None,'visual')
    return item, conversation.wakeups


def ready(w, now):
    with w.store._transaction(write=True) as db:
        db.execute("update field_inputs set done=1")
        db.execute("""insert into field_facts(subject,session,version,kind,owner,text,gap,captured,sources,active)
                    values('stone','s',1,'人物现况','','有人在场','',?,'[]',1)""", (now,))


def test_real_wake_is_not_playback_and_voice_anchors_the_offered_frame(worker,monkeypatch):
    first, _ = move(worker)
    current = see(worker,36,'木门',marker=2,place_recall='unknown')
    now = [36]
    item, wakes = arrival(worker,now,monkeypatch)
    assert not item._field_question_cue('s')
    ready(worker,36)
    asyncio.run(item._offer_field_question_from_latest('s'))
    assert COMPARE in wakes.pending_contact().description
    assert '问题编号' not in wakes.pending_contact().description
    assert item._field_handles_place('s')
    assert not item._field_question_cue('s')
    with worker.store._transaction() as db:
        assert not db.execute("select 1 from field_place_answers").fetchone()
    later = see(worker,37,'再次看见',marker=2)
    played(worker,38,text=COMPARE)
    tell(worker,39,'同一间。')
    with worker.store._transaction() as db:
        assert segments.owner(db,'stone',current)['room'] == segments.owner(db,'stone',first)['room']
        assert not segments.owner(db,'stone',later)['room']
        assert db.execute('select target from field_place_answers').fetchone()[0] == current


def test_quiet_can_retry_but_completed_question_never_nags(worker,monkeypatch):
    now=[1]
    item, wakes = arrival(worker,now,monkeypatch)
    see(worker,1,place_recall='unknown')
    ready(worker,1)
    assert not item._field_question_cue('s')
    for at in (32,64,97,166):
        now[0] = at
        see(worker,at,place_recall='unknown')
        ready(worker,at)
        item._last_live = ({'id':str(at),'frame':f'f{at}','captured':at},None,'visual')
        asyncio.run(item._offer_field_question_from_latest('s'))
        batch = wakes.claim(only_contact=True)
        assert bool(batch) == (at in (32,97))
        if batch:
            assert '这里是什么地方？' in batch[0].description
            wakes.finish(batch,success=True,quiet=at==32)
        if at == 97:
            played(worker,98,text='这里是什么地方？')


def test_home_question_and_existing_unnamed_room(worker,monkeypatch):
    now=[33]
    item, _ = arrival(worker,now,monkeypatch)
    see(worker,1,place_recall='no_reference')
    tell(worker,2,'这是我家。')
    current=see(worker,33,place_recall='no_reference')
    ready(worker,33)
    assert '这是家里的哪一间呀？' in item._field_question_cue('s')
    played(worker,34,text='这是家里的哪一间呀？')
    tell(worker,35,'这是我家的另外一个房间。')
    with worker.store._transaction() as db:
        assert segments.owner(db,'stone',current)['room']
        assert db.execute("select 1 from field_place_answers where reply is not null").fetchone()
    now[0] = 110
    see(worker,110,place_recall='unknown')
    ready(worker,110)
    assert not item._field_question_cue('s')


def test_selected_question_reaches_request_only_after_higher_priority_work(
        process, worker, monkeypatch, tmp_path):
    from jshi.models import ModelResponse
    from jshi.sayhello import SayHelloCoordinator
    from jshi.voice.jev import VoiceJEV
    from tests.test_visual_voice_participation import session

    see(worker,1,place_recall='unknown')
    target = see(worker,33,place_recall='unknown')
    ready(worker,33)
    item, wakes = arrival(worker,[33],monkeypatch)
    item.sayhello = SayHelloCoordinator(tmp_path/'coordinator.sqlite3')

    async def run():
        voice, _, snap, _ = session(process,tmp_path)
        try:
            conversation = item.conversation()
            conversation._autonomous_blocked = voice._autonomous_blocked
            conversation.speech_active = lambda: True
            await item._offer_field_question_from_latest('s')
            assert not wakes.pending_contact()
            conversation.speech_active = lambda: False
            talk = voice.delivery.begin('还在说话。','')
            await item._offer_field_question_from_latest('s')
            assert not wakes.pending_contact()
            voice.delivery.generated(talk.reply_id)
            voice.delivery.acknowledge(talk.reply_id,0,'completed')
            wakes.offer('visual_contact','urgent','刚有人回来。',urgent=True,presence_change=True,ttl=15)
            await item._offer_field_question_from_latest('s')
            assert wakes.pending_contact().key == 'urgent'
            wakes.cover_contact(wakes.pending_contact())
            await item._offer_field_question_from_latest('s')
            batch = wakes.claim(only_contact=True)
            assert batch and '这里是什么地方？' in batch[0].description
            env = voice._initiative_for_wakes(batch)
            voice.wake_batches[env.input_id] = (batch, (), '')
            metrics = {}
            voice._tag_initiative(env, metrics, passive=True)
            assert metrics['place_target'] == batch[0].place_target
            assert batch[0].place_target[1] == target
            snap['field'] = {'initiative':'这帧留下的原线索。'}
            material, *_ = await voice._scene_material(env,process.vision,snap)
            requests = []
            model = SimpleNamespace(generate=lambda request: ModelResponse(
                text='{"route":"quiet","expression":""}',model='test'))
            VoiceJEV(model,fallback_models=[]).visual_response('stone',material,on_request=requests.append)
            request, = requests
            assert json.loads(request.input_text)['关注线索'] == batch[0].description
            assert 'field_q:' not in request.input_text
            assert 'place_target' not in request.input_text
        finally:
            await voice.close()

    asyncio.run(run())


@pytest.mark.parametrize('prefix,tail,case,accepted', [
    ('嗯，是的，','同一间。','one-turn',True), ('同一','间。','separate',True),
    ('同一间，','刚才把灯关了。','one-turn',True), ('嗯，','同一间。','tie',True),
    ('嗯，','同一间。','overlap',False), ('嗯，','同一间。','candidate',False),
    ('嗯，','同一间。','different',False), ('嗯，','同一间。','late',False),
    ('我没听见。','同一间。','one-turn',False), ('同一间，','不对。','one-turn',False),
    ('不是','另一间。','one-turn',False),
])
def test_contiguous_short_answer_keeps_each_speakers_own_evidence(worker,prefix,tail,case,accepted):
    first, target = move(worker)
    played(worker,7,text=COMPARE)
    a = spoken(8,'luguang' if case=='different' else 'lux',prefix,
               'candidate' if case=='candidate' else 'recognized')
    b = spoken(11 if case=='late' else 9,'lux',tail)
    if case=='overlap':
        a = replace(a,overlap=True)
    if case=='tie':
        a = replace(a,recorded_end_at_ms=b.recorded_end_at_ms)
    if case=='separate':
        worker.record_dialogue_turn('stone','s','a',8,utterances=[a])
        worker.record_dialogue_turn('stone','s','b',9,utterances=[b])
    else:
        worker.record_dialogue_turn('stone','s','reply',b.recorded_end_at_ms/1000,utterances=[a,b])
    with worker.store._transaction() as db:
        rows = db.execute("""select id,json_extract(meta,'$.speaker_words') from field_inputs
            where source='交谈陈述' order by id desc limit 2""").fetchall()[::-1]
        assert [r[1] for r in rows] == [prefix,tail]
        reply = db.execute('select reply from field_place_answers').fetchone()[0]
        assert reply == (rows[-1][0] if accepted else None)
        assert segments.owner(db,'stone',target)['room'] == (segments.owner(db,'stone',first)['room'] if accepted else None)
        if accepted:
            basis = db.execute("""select basis from field_place_assignments
                where input_id=? order by revision desc limit 1""",(target,)).fetchone()[0]
            assert json.loads(basis) == [target, rows[0][0], rows[1][0]]


def offered(w, target, at):
    with w.store._transaction(write=True) as db:
        segment = segments.active(db,'stone','s',at)
        ref = dict(segment=segment['id'],target=target,
                   context=place_dialogue.context(db,'stone','s',segment,at))
        place_dialogue.offered(db,'stone','s',ref,at)
    return segment['id'], target


@pytest.mark.parametrize('case', ['legacy','expired','changed','superseded','suspended','camera','revised'])
def test_stale_receipt_never_gets_reanchored_to_a_fresh_picture(worker,case):
    first,target = move(worker)
    key = offered(worker,target,6)
    at = 97 if case=='expired' else 39
    latest = see(worker,at-2, marker=2, capture='b' if case=='camera' else 'a',
                 place_relation='changed' if case=='changed' else 'same')
    if case=='superseded':
        offered(worker,latest,at-1)
    if case in ('suspended','revised'):
        with worker.store._transaction(write=True) as db:
            if case=='revised':
                segments.attach(db,'stone',[target],segments.owner(db,'stone',first)['room'],basis=[target])
            else:
                revision = segments.owner(db,'stone',target)['revision']
                segments.revise(db,'stone',{target:revision},None,[target],'暂停')
    worker.record_dialogue_turn('stone','s','play',at,reply_text=COMPARE,playback_confirmed=True,
                                place_target=None if case=='legacy' else key)
    tell(worker,at+1,'同一间。')
    with worker.store._transaction() as db:
        assert not db.execute('select * from field_place_answers').fetchone()
        assert not segments.owner(db,'stone',latest)['room']


@pytest.mark.parametrize('direct', [False,True])
def test_slow_main_and_direct_receipts_bind_only_the_original_offer(worker,monkeypatch,direct):
    from jshi.app.voice import VoiceConversation
    first, target = move(worker)
    key = offered(worker,target,6)
    latest = see(worker,37,marker=2)
    monkeypatch.setattr('jshi.app.voice.time',lambda:39)
    tasks = []
    voice = SimpleNamespace(
        subject_id='stone',session_id='s',process=SimpleNamespace(vision=SimpleNamespace(field_organizer=worker)),
        reply_epochs={'spoken':'turn'},voice_timings={'turn': (0, dict(route='self_reply',place_target=key))},
        _background=lambda coro:tasks.append(asyncio.create_task(coro)),_settle_sayhello_delivery=lambda d:None,
        direct_reply_ids={'spoken'} if direct else set(),fast_memory_queue=None,
        _fast_field_recorded=set(),_fast_dialogue_meta={'turn': ('s','','','')})
    delivery = SimpleNamespace(reply_id='spoken',state='completed',snapshot=lambda:dict(played_text=COMPARE))
    voice._record_main_playback = lambda d: VoiceConversation._record_main_playback(voice,d)

    async def run():
        VoiceConversation._notify_fast_playback(voice,delivery,final=True)
        await asyncio.gather(*tasks)
    asyncio.run(run())
    tell(worker,40,'嗯，还是同一间呀。')
    with worker.store._transaction() as db:
        assert db.execute('select target from field_place_answers where reply is not null').fetchone()[0] == target
        assert segments.owner(db,'stone',target)['room'] == segments.owner(db,'stone',first)['room']
        assert not segments.owner(db,'stone',latest)['room']


@pytest.mark.parametrize('answer', ['同一间。','另一间。','no-change','no-reply'])
def test_a_sustained_new_angle_can_be_asked_without_assuming_a_move(worker,answer):
    worker.original = lambda s,key: picture(top=key!='f1' and answer!='no-change')
    first = see(worker,1)
    tell(worker,2,'这是我家。')
    tell(worker,3,'这是书房。')
    middle = see(worker,5,place_relation='same',place_recall='unknown')
    ready(worker,5)
    with worker.store._transaction() as db:
        assert not place_dialogue.candidate(db,'stone','s',5,30)[2]
    target = see(worker,36,place_relation='same',place_recall='unknown')
    ready(worker,36)
    with worker.store._transaction() as db:
        blocked, ref, question = place_dialogue.candidate(db,'stone','s',36,30)
        if answer=='no-change':
            assert not question
            return
        assert not blocked and question['text']==COMPARE and ref['target']==target
    key = offered(worker,target,36)
    worker.record_dialogue_turn('stone','s','play',37,reply_text=COMPARE,playback_confirmed=True,place_target=key)
    if answer=='no-reply':
        see(worker,110,place_relation='same',place_recall='unknown')
        ready(worker,110)
        with worker.store._transaction() as db:
            assert not place_dialogue.candidate(db,'stone','s',110,30)[2]
        return
    tell(worker,38,answer)
    with worker.store._transaction() as db:
        before, after = [segments.owner(db,'stone',frame) for frame in (first,target)]
        assert before['room'] and after['room'] and before['home']==after['home']
        assert (before['room']==after['room']) == (answer=='同一间。')
        assert (before['segment']==after['segment']) == (answer=='同一间。')
        assert not segments.owner(db,'stone',middle)['room']


@pytest.mark.parametrize('case', ['before-question','same-batch','previous-batch'])
def test_background_speech_breaks_a_pending_answer_without_becoming_field_content(worker,process,tmp_path,case):
    from tests.test_visual_voice_participation import heard, session, settle

    async def run():
        voice, *_ = session(process,tmp_path)
        voice.session_id = 's'
        process.vision.field_organizer = worker
        try:
            first, target = move(worker)
            played(worker,7,text=COMPARE)
            side = heard(voice,6.5 if case=='before-question' else 8,'side',
                         spoken(8,'luguang','').speaker,'这是我跟别人讲的话。')
            reply = heard(voice,9,'reply',spoken(9,'lux','').speaker,'同一间。')
            if case=='same-batch':
                await settle(voice,[side,reply], interaction='direct',route='main',process_refs=['I2'])
            else:
                await settle(voice,[side])
                await settle(voice,[reply],interaction='direct',route='main',process_refs=['I1'])
            with worker.store._transaction() as db:
                assert not db.execute("select 1 from field_inputs where text like '%跟别人讲%' or meta like '%speech_breaks%'").fetchone()
                assert db.execute("select 1 from field_inputs where event='speech:reply'").fetchone()
                room = segments.owner(db,'stone',target)['room']
                assert room == (segments.owner(db,'stone',first)['room'] if case=='before-question' else None)
        finally:
            await voice.close()
    asyncio.run(run())
