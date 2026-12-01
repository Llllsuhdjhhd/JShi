import asyncio
import json
from time import time

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse
from jshi.recognition.photos import PersonPhotos
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.faces import LocalFaces
from jshi.voice.jev import BatchDecision, BatchItem, VoiceJEV
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


def test_face_name_heard_with_a_variant_requires_an_independently_known_owner(process):
    from jshi.recognition.acquaintance import acquaintance_store
    store = acquaintance_store(process)
    store.record_name_claim('stone','prior','text','陆信','我叫陆信。','text_self_report',
                            person='lux-id',certainty='confirmed')
    async def run():
        async def send(_): pass
        c = VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            source = SpeakerEvidence('a','', '', 'unknown', 'unassigned_audio')
            utterance = SceneUtterance('我是陆兴。',source,0,500,input_id='current')
            assert c._owner_of_spoken_name(utterance,'陆兴','lux-id') == 'lux-id'
            assert c._owner_of_spoken_name(utterance,'陆兴','') != 'lux-id'
            assert process.profiles.get('lux-id').aliases == ('陆信',)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('visible', [True, False])
def test_microphone_self_introduction_can_recognize_face_on_next_visit(process, tmp_path, visible):
    from jshi.recognition import CarrierEntry
    from jshi.voice.audio_buffer import SessionAudio
    from jshi.voice.contracts import Transcript
    from tests.test_jev_split_modes import Model, entry, main_preparation

    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone', 'phone')
    visual = process.vision = VisionService(store, cfg)
    picture = image('blue')
    def extract(_):
        return [{'box': [.1,.1,.7,.8], 'feature': [1.,0.], 'image': picture}]
    visual.faces.extractor = extract
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:known'))
    def reply(request):
        assert 'self_introduction' in request.input_text
        result = {'i':1, 'person':'P1', 'certainty':'confirmed', 'why':'同句已经匹配登记声纹',
                  'face_name_answer': {'name':'陆信','basis':1} if visible else 'unconfirmed'}
        return entry(items=[result], front={'route':'main','level':2})
    model = Model([reply, main_preparation()])
    async def run():
        audio = SessionAudio()
        at = time()
        audio.append(bytes(32000), received_at_ms=at*1000)
        for when, scene in ((at-2, '一个人靠近镜头。'), (at-.3, '眼前这个人指向自己，朝镜头开口。'
                                                           if visible else '画中人闭口看向另一个方向，声音从画外传来。')):
            frame = store.add_frame('stone',picture,when,'camera',capture_id='phone')
            found = visual.faces.analyze(picture,subject='stone',observed_at=when,frame=frame)
            store.add_evidence('stone',frame,[dict(module='face',status='completed',observed_at=when,frame=frame,result=found)])
            store.publish('stone',frame,scene,model='isolated-observer')
        events = []
        async def send(event):
            events.append(event)
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(model,mode='split',fallback_models=[]),
                              sample_source=audio,input_pause_s=.01)
        try:
            await c.accept(Transcript('我是陆信啊。','track', 300, 900, True, voiceprint_id='known',
                                      confidence=.95, input_id='mic-intro'))
            await asyncio.wait_for(c.queue.join(),4)
            assert any(r.purpose == 'voice_jev_entry' and 'self_introduction' in r.input_text for r in model.requests)
            assert any(e.get('type') == 'identity_final' and e['speaker']['object_id'] == 'lux-id' for e in events)
            assert c.identities.acquaintance.context('stone','lux-id')['reported_name'] == '陆信'
            assert bool(PersonPhotos(tmp_path).get('stone','lux-id')) == visible
            again = LocalFaces(tmp_path,cfg,extractor=extract).analyze(picture,subject='stone')
            assert again['faces'][0]['object_id'] == ('lux-id' if visible else '')
        finally:
            await c.close()
    try:
        asyncio.run(run())
    finally:
        visual.close()


def test_an_identity_reminder_addresses_the_listener_and_refers_to_an_outstanding_answer():
    from jshi.vision.identity_question import FaceQuestion
    q = FaceQuestion('frame','F1',('capture',0),'','','played',time(),played=time(),spoken='能再说一遍怎么称呼你吗？')
    assert q.name_request()
    assert q.renewed_by('你还没有告诉我，我该怎么称呼你。')
    assert q.renewed_by('我还在等你说你的名字。')
    assert not q.renewed_by('她还没告诉我你的名字。')
    assert not q.renewed_by('我已经知道你的名字。')
    q.spoken = '你知道小林怎么称呼你吗？'
    assert not q.name_request()


@pytest.mark.parametrize('case', ['self_report', 'known', 'main_question', 'offscreen', 'irrelevant',
                                  'fast_question','fast_after_aside','fast_expired','fast_declined','fast_interrupted',
                                  'fast_reminder','fast_reminder_visual','fast_reminder_changed_face','fast_reminder_mentioned',
                                  'fast_reminder_unplayed',
                                  'overlap', 'two_faces', 'new_capture', 'not_played', 'missing_observation', 'before_answer',
                                  'invented_name', 'invented_observation', 'bracket', 'bracket_offscreen', 'statement',
                                  'intro_known','intro_offscreen','intro_weak','intro_changed_face','intro_no_observation',
                                  'intro_overlap','intro_two_faces','intro_brief'])
def test_open_spoken_name_is_bound_only_after_the_visible_person_answers(process, tmp_path, case):
    from jshi.core.main_input import entry_assessments
    from tests.test_jev_split_modes import entry, main_preparation

    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone', 'visit')
    vis = process.vision = VisionService(store, cfg)
    picture = image('blue')
    count = 1
    changed_face = False
    capture_id = 'visit'

    def extract(_):
        return [{'box': [.1+i*.5,.1,.3+i*.5,.6], 'feature': [1.,0.] if i == 0 and not changed_face else [0.,1.], 'image': picture}
                for i in range(count)]

    vis.faces.extractor = extract

    def capture(at, description, *, model='test'):
        f = store.add_frame('stone', picture, at, 'camera', capture_id=capture_id)
        found = vis.faces.analyze(picture, subject='stone', observed_at=at, frame=f)
        store.add_evidence('stone', f, [dict(module='face', status='completed', observed_at=at, frame=f, result=found)])
        return f, store.publish('stone', f, description, model=model)

    spoken = '你还需要些水吗？' if case == 'irrelevant' else '方便告诉我怎么称呼你吗？'
    if case == 'statement':
        spoken = '你好，很高兴见到你。'
    answer = '我是 Lux。'
    visual_reply = spoken
    received = []

    class Model:
        def generate(self, request):
            if request.purpose == 'voice_jev_reply':
                data = ({'route': 'main', 'expression': ''} if case == 'main_question' else
                        {'route': 'speak', 'expression': visual_reply})
            elif request.purpose == 'voice_jev_entry':
                received.append(request)
                item = {'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '本句没有独立的实名确认'}
                if case == 'irrelevant' or '门开着' in request.input_text and '我是 Lux。' not in request.input_text:
                    item['face_name_answer'] = None
                elif case == 'fast_declined':
                    item['face_name_answer'] = 'unconfirmed'
                elif case in ('offscreen', 'bracket_offscreen', 'intro_offscreen'):
                    item['face_name_answer'] = 'unconfirmed'
                elif 'face_name_exchange' in request.input_text:
                    item['face_name_answer'] = {'name': 'Lin' if case == 'invented_name' else 'Lux',
                                                'basis': [1, 2] if case == 'bracket' else 99 if case == 'invented_observation' else 1}
                data = entry(control='keep', items=[item], front={'route': 'main', 'level': 2})
            elif request.purpose == 'voice_jev_handoff':
                data = main_preparation()
            else:
                data = {'scene': '当前在交谈。'}
            return ModelResponse(text=json.dumps(data, ensure_ascii=False), model='test')

    async def scenario():
        nonlocal count, capture_id, changed_face, visual_reply
        async def send(event): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Model(), mode='split', fallback_models=[]))
        try:
            frame, snap = capture(time()-.1, '镜头前有一张匿名面孔。')
            env = InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=snap['id'])
            if case == 'main_question':
                from jshi.models import ResponseItem, ResponsePlan
                normal_generate = process.cognition.generate
                def generate(request):
                    if request.purpose != 'subject_activity':
                        return normal_generate(request)
                    process.cognition.requests.append(request)
                    return ModelResponse(model='test', response_plan=ResponsePlan('respond', items=(
                        ResponseItem('verbal', '你好。'), ResponseItem('verbal', spoken))))
                process.cognition.generate = generate
            if case.startswith('intro_'):
                assert c.face_question is None  # No previous question or speech from Jiangshi.
            elif case.startswith('fast_'):
                from jshi.core.envelope_sources import speech_envelope
                stranger = SpeakerEvidence('visitor', 'OBJ-visitor')
                async def quick_reply(text, key, see, anchor):
                    line = SceneUtterance('你不认识我啦？',stranger,0,500,input_id='source-'+key)
                    call = {'input_ids':[line.input_id], 'direct_reply':text,
                            'prompt_activity_id':key,'visual_snapshot_id':see['id'], 'visual_field_anchor':anchor}
                    env = speech_envelope(c.session_id,(line,),(line,),stranger,line.text,(call,))
                    c.turn_queue.put_nowait((env,c.epoch))
                    await asyncio.wait_for(c.turn_queue.join(), timeout=2)
                await quick_reply(spoken,'entry-previously-frozen',snap,frame)
                assert c.face_question.turn == 'entry-previously-frozen'
            else:
                await c._respond(env, c.epoch)
            if case == 'main_question':
                assert any(r.purpose == 'subject_activity' for r in process.cognition.requests)
                for _ in range(100):
                    if c.delivery.current:
                        break
                    await asyncio.sleep(.01)
                assert len(c.delivery.current.texts) == 2
            if case == 'statement' or case.startswith('intro_'):
                assert c.face_question is None
            else:
                assert c.face_question.spoken.endswith(spoken) and not c.face_question.owner
            if case == 'fast_interrupted':
                await c.acknowledge(dict(reply_id=c.delivery.current.reply_id,segment=0,phase='started'))
                await c.stop()
                assert c.face_question is None
            elif case != 'not_played' and not case.startswith('intro_'):
                for n in range(len(c.delivery.current.texts)):
                    for phase in ('started', 'completed'):
                        await c.acknowledge(dict(reply_id=c.delivery.current.reply_id, segment=n, phase=phase))
                    if case == 'main_question' and n == 0:
                        assert not c.face_question.played
            if case == 'new_capture':
                capture_id = 'visit-two'
                store.set_capture('stone', capture_id)
            if case == 'fast_after_aside':
                before = time()
                capture(before,'画中人望向窗外。')
                aside = SceneUtterance('门开着。',SpeakerEvidence('other','OBJ-other'),0,400,
                    input_id='bystander',recorded_start_at_ms=before*1000,recorded_end_at_ms=time()*1000)
                _, old_record, other_items = await c._judge((aside,),aside.speaker,False)
                await c._publish_attribution(c._apply_attribution((aside,),other_items),other_items,old_record)
                assert c.face_question and c.face_question.played
                received.clear()
            if case == 'fast_expired':
                c.face_question.created -= 121
            if case.startswith('fast_reminder'):
                c.face_question.created -= 180
                await c._finish_face_question(SceneUtterance('嗯。',stranger,0,500),None,{})
                assert c.face_question is None
                changed_face = case == 'fast_reminder_changed_face'
                seen_frame, seen = capture(time(),'眼前有一张清楚的匿名面孔。')
                reminder = ('我知道小林问过你的名字。' if case == 'fast_reminder_mentioned'
                            else '我是匠石，之前问过怎么称呼你，你还没回我。')
                if case == 'fast_reminder_visual':
                    visual_reply = reminder
                    signal = InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=seen['id'])
                    await c._respond(signal,c.epoch)
                else:
                    await quick_reply(reminder,'follow-up',seen,seen_frame)
                if case in ('fast_reminder','fast_reminder_visual','fast_reminder_unplayed'):
                    assert c.face_question.earlier_spoken == spoken and not c.face_question.played
                else:
                    assert c.face_question is None
                if case != 'fast_reminder_unplayed':
                    for n in range(len(c.delivery.current.texts)):
                        for phase in ('started','completed'):
                            await c.acknowledge(dict(reply_id=c.delivery.current.reply_id,segment=n,phase=phase))
            count = 2 if case in ('two_faces','intro_two_faces') else 1
            changed_face = changed_face or case == 'intro_changed_face'
            now = time()
            during_frame, _ = capture(now, '画中人闭着嘴，望向画外。' if case in ('offscreen','intro_offscreen','invented_observation') else '画中人指着自己，面对镜头开口回答。',
                    model='local' if case in ('missing_observation','intro_no_observation','intro_brief') else 'test')
            if case == 'intro_brief':
                from time import monotonic
                scope = store._brief_scope('stone', during_frame)
                assert store.save_jev_background('stone', during_frame, '画中人朝自己胸前指，面对镜头开口。',
                    [during_frame], now, scope['start_seq'], monotonic() + 5, kind='summary')
            speaker = SpeakerEvidence('visitor', 'OBJ-visitor')
            if case == 'before_answer':
                now = time()
            end = time()
            if case in ('bracket', 'bracket_offscreen'):
                # Two distinct static samples span a 250 ms utterance; neither samples its audio interval.
                capture(time(), '画中人把自己的胸牌摘下，面向匠石。')
                now = time()
                await asyncio.sleep(.26)
                end = now + .25
                capture(time(), '他把胸牌上的 Lux 指给匠石看。' if case == 'bracket' else '画中人始终闭口，望向说话的画外人。')
            u = SceneUtterance('别问我名字了！' if case=='fast_declined' else answer, speaker, 0, 500, input_id='answer', overlap=case in ('overlap','intro_overlap'),
                recorded_start_at_ms=now*1000, recorded_end_at_ms=end*1000, received_at_ms=time()*1000)
            if case == 'known' or case.startswith('intro_'):
                c.candidate_cache[u.input_id] = [dict(object_id='lux-id', label='lux', source='voiceprint',
                                                      score=.1 if case == 'intro_weak' else .8)]
            _, record, items = await c._judge((u,), speaker, u.overlap)
            updated = c._apply_attribution((u,), items)
            await c._publish_attribution(updated, items, record)
            renewed = case in ('fast_reminder','fast_reminder_visual')
            expected = renewed or case in ('self_report', 'known', 'main_question', 'bracket','fast_question','fast_after_aside',
                                           'intro_known','intro_brief')
            assert bool(received)
            eligible = case not in ('new_capture','two_faces','overlap','not_played','missing_observation','before_answer','statement',
                                    'fast_expired','fast_interrupted','fast_reminder_changed_face','fast_reminder_mentioned',
                                    'fast_reminder_unplayed','intro_changed_face','intro_no_observation','intro_overlap','intro_two_faces')
            assert ('face_name_exchange' in received[0].input_text) == eligible
            assert ('face_name_answer' in received[0].system_extra) == eligible
            if case.startswith('intro_'):
                assert ('kind=self_introduction' in received[0].system_extra) == eligible
            assert ('此前对同一面孔已播的称呼问题' in received[0].input_text) == renewed
            assert ('两张静态采样分别在录音前后' in received[0].input_text) == case.startswith('bracket')
            assert (record.get('spoken_face_check', {}).get('status') == 'confirmed') == expected
            if expected or case in ('fast_expired','fast_declined','fast_interrupted'):
                assert c.face_question is None
            if expected:
                assert '已将这张面孔与“Lux”关联' in entry_assessments((record,), (u.input_id,))
                if case == 'fast_after_aside':
                    replay = dict(record)
                    replay.pop('spoken_face_check', None)
                    await c._publish_attribution(updated,items,replay)
                    assert 'spoken_face_check' not in replay
            elif case in ('offscreen', 'bracket_offscreen', 'invented_name', 'invented_observation'):
                assert '这次问答未确认面孔与姓名的关联' in entry_assessments((record,), (u.input_id,))
            elif case == 'irrelevant':
                assert '现场登记结果' not in entry_assessments((record,), (u.input_id,))
            with vis.faces.references.lock, store.db() as db:
                db.execute('attach database ? as refs', (str(vis.faces.references.path),))
                rows = db.execute('select owner,frame,basis from refs.face_labels').fetchall()
                owner = 'lux-id' if case == 'known' or case.startswith('intro_') else 'OBJ-visitor'
                expected_frame = seen_frame if renewed else frame
                assert [tuple(r) for r in rows] == ([(owner, expected_frame, 'spoken_identity_confirmation')] if expected else [])
            if expected:
                # A same-name voice profile is never selected by ordinary self-report.
                assert process.profiles.get(owner).label.casefold() == 'lux'
                again = LocalFaces(tmp_path, cfg, extractor=extract).analyze(picture, subject='stone')
                assert again['faces'][0]['object_id'] == owner
                assert PersonPhotos(tmp_path).get('stone', owner)
                seen, _ = capture(time(), '来访者又出现在镜头前。')
                evidence = store.evidence(seen, 'stone')
                from jshi.vision.field import _frame_people
                shown = _frame_people(evidence, {'seq': 1, 'frame': seen, 'captured': evidence[0]['observed_at']}, None, {})
                assert ('主动自报“Lux”' if case.startswith('intro_') else '当场自报称呼“Lux”') in shown[0]['basis']
        finally:
            await c.close()
    try:
        asyncio.run(scenario())
    finally:
        vis.close()


@pytest.mark.parametrize('case', ['confirmed','two_faces','other_voice','weak_voice','not_played','overlap','denial'])
def test_spoken_face_confirmation_and_next_encounter(process,tmp_path,case):
    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone','visit')
    vis = process.vision = VisionService(store,cfg)
    picture = image('blue')
    count = 1

    def extract(data):
        return [{'box':[.1+i*.5,.1,.3+i*.5,.6], 'feature':([1.,0.] if i==0 else [0.,1.]), 'image':picture}
                for i in range(count)]

    vis.faces.extractor = extract

    def capture(at):
        f = store.add_frame('stone',picture,at,'camera',capture_id='visit')
        result = vis.faces.analyze(picture, subject='stone', frame=f, observed_at=at)
        store.add_evidence('stone',f,[dict(module='face',status='completed',observed_at=at,frame=f,result=result)])
        return f

    class Gate(VoiceJEV):
        def decide_batch(self,*args,**kwargs):
            return BatchDecision('ignore','记录确认',(BatchItem(1,'yes',speaker_pick='unknown'),),'',True)

    class Model:
        def generate(self,request):
            return ModelResponse(text='{"route":"speak","expression":"听声音很像你，是lux吗？","pending":""}',model='test')

    async def scenario():
        nonlocal count
        async def send(event): pass
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=Gate(Model(),fallback_models=[]))
        try:
            at = time()-.1
            original = capture(at)
            snap = store.publish('stone',original,'一个人面向镜头说话。',model='test')
            scope = store._brief_scope('stone',original)
            c.recent_scene_voice = ((scope['field_stream'],scope['start_seq']),at,
                {'原话':'认得我吗？','声音候选':[{'人物':'lux','来源':'voiceprint'}],'重叠声音':False})
            env = InputEnvelope(c.session_id,'initiative',(),SpeakerEvidence('environment'),visual_snapshot_id=snap['id'])
            await c._respond(env,c.epoch)
            assert c.face_question.frame == original
            if case != 'not_played':
                reply = c.delivery.current
                for phase in ('started','completed'):
                    await c.acknowledge(dict(reply_id=reply.reply_id,segment=0,phase=phase))
                assert c.face_question.played
            count = 2 if case=='two_faces' else 1
            start = time()
            capture(start)
            speaker = SpeakerEvidence('visitor')
            utterance = SceneUtterance('不是我' if case=='denial' else '是我，Lux',speaker,0,500,input_id='answer',
                recorded_start_at_ms=start*1000, recorded_end_at_ms=time()*1000,received_at_ms=time()*1000,
                overlap=case=='overlap')
            c.candidate_cache['answer']=[dict(object_id='other-id' if case=='other_voice' else 'lux-id',
                                               label='visitor' if case=='other_voice' else 'lux',source='voiceprint',
                                               score=.1 if case=='weak_voice' else .8)]
            _,record,items=await c._judge((utterance,),speaker,case=='overlap')
            updated=c._apply_attribution((utterance,),items)
            await c._publish_attribution(updated,items,record)
            if case in ('confirmed','denial'):
                assert c.face_question is None
            with vis.faces.references.lock, store.db() as db:
                db.execute('attach database ? as refs',(str(vis.faces.references.path),))
                rows = db.execute('select frame,basis from refs.face_labels').fetchall()
                assert [tuple(r) for r in rows] == ([(original,'spoken_identity_confirmation')] if case=='confirmed' else [])
        finally:
            await c.close()

    try:
        asyncio.run(scenario())
    finally:
        vis.close()
    count=1
    next_visit=LocalFaces(tmp_path,cfg,extractor=extract)
    recognized=next_visit.analyze(picture,subject='stone')['faces'][0]
    assert recognized['object_id']==('lux-id' if case=='confirmed' else '')
    assert bool(PersonPhotos(tmp_path).get('stone','lux-id')) == (case=='confirmed')
