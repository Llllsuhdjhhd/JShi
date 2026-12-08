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
from jshi.voice.jev import VoiceJEV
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
            before = process.profiles.list()
            assert c._owner_of_spoken_name(utterance,'陆兴','lux-id') == 'lux-id'
            spaced = SceneUtterance('我是 Lu X。', source, 0, 500, input_id='latin')
            assert c._owner_of_spoken_name(spaced,'Lu X','lux-id') == 'lux-id'
            assert not c._owner_of_spoken_name(spaced,'Lu X','')
            assert not c._owner_of_spoken_name(utterance,'陆兴','')
            assert process.profiles.list() == before
            unresolved = store.name_claim('stone',c.session_id,'current')
            assert not unresolved['person'] and unresolved['original_text'] == '我是陆兴。'
            assert process.profiles.get('lux-id').aliases == ('陆信',)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize(('visible', 'asr_name'), [(True,'陆信'), (False,'陆信'), (True,'Lu X')])
def test_microphone_self_introduction_can_recognize_face_on_next_visit(process, tmp_path, visible, asr_name):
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
    process.profiles.add_alias('lux-id', '陆信')
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:known'))
    def reply(request):
        assert 'self_introduction' in request.input_text
        result = {'i':1, 'person':'P1', 'certainty':'confirmed', 'why':'同句已经匹配登记声纹',
                  'face_name_answer': {'decision':'bind','referent':'答话者本人','stance':'承认','quote':f'我是{asr_name}啊。',
                                       'name':asr_name,'name_source':'answer','basis':1,'reason':'回答与独立视觉观察相符。'} if visible else {'decision':'defer'}}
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
            await c.accept(Transcript(f'我是{asr_name}啊。','track', 300, 900, True, voiceprint_id='known',
                                      confidence=.95, input_id='mic-intro'))
            await asyncio.wait_for(c.queue.join(),4)
            assert any(r.purpose == 'voice_jev_entry' and 'self_introduction' in r.input_text for r in model.requests)
            assert any(e.get('type') == 'identity_final' and e['speaker']['object_id'] == 'lux-id' for e in events)
            assert c.identities.acquaintance.context('stone','lux-id')['reported_name'] == asr_name.replace(' ','')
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
                                  'fast_reminder','fast_reminder_visual','fast_reminder_visual_new_gesture',
                                  'fast_reminder_changed_face','fast_reminder_mentioned',
                                  'fast_reminder_unplayed',
                                  'overlap', 'two_faces', 'new_capture', 'not_played', 'missing_observation', 'before_answer',
                                  'invented_name', 'invented_observation', 'bracket', 'bracket_offscreen', 'statement',
                                  'intro_known','intro_paraphrase','intro_offscreen','intro_conflicting_name','intro_weak','intro_changed_face','intro_no_observation',
                                  'intro_overlap','intro_two_faces','intro_brief'])
def test_open_spoken_name_is_bound_only_after_the_visible_person_answers(process, tmp_path, case, monkeypatch):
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
    reported_name = '陆广' if case == 'intro_conflicting_name' else 'Lux'
    answer = '熟人都管我叫 Lux，你也这么叫吧。' if case=='intro_paraphrase' else f'我是 {reported_name}。'
    visual_reply = spoken
    received = []
    gesture = '对方把胸牌举向镜头。'
    old_reminder = case.startswith('fast_reminder') and case != 'fast_reminder_visual_new_gesture'
    clock_offset = -180 if old_reminder else 0
    wall_clock = time

    def scene_clock():
        return wall_clock() + clock_offset

    if old_reminder:
        # The initial capture, actual playback receipt and name question belong to
        # the same earlier moment. Advance the visit once for the later check.
        for module in (__name__, 'jshi.vision.store', 'jshi.vision.jev_field', 'jshi.app.voice',
                       'jshi.app.voice_scene_response', 'jshi.voice.dialogue', 'jshi.vision.identity_question'):
            monkeypatch.setattr(module+'.time', scene_clock)

    class Model:
        def generate(self, request):
            if request.purpose == 'voice_jev_reply':
                data = ({'route': 'main', 'expression': ''} if case == 'main_question' else
                        {'route': 'speak', 'recipient': '现场', 'expression': visual_reply})
                if case == 'fast_reminder_visual_new_gesture':
                    assert json.loads(request.input_text)['正在等对方回应']['问题播完后的现场观察'] == gesture
                    data['new_cue'] = '把胸牌举向镜头'
            elif request.purpose == 'voice_jev_entry':
                received.append(request)
                item = {'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '本句没有独立的实名确认'}
                if case in ('irrelevant','statement','fast_reminder_mentioned') or '门开着' in request.input_text and '我是 Lux。' not in request.input_text:
                    item['face_name_answer'] = None
                elif case == 'fast_declined':
                    item['face_name_answer'] = {'decision':'decline'}
                elif case in ('offscreen', 'bracket_offscreen', 'intro_offscreen'):
                    item['face_name_answer'] = {'decision':'defer'}
                elif 'face_name_exchange' in request.input_text:
                    item['face_name_answer'] = {'decision':'bind','referent':'答话者本人','stance':'承认','quote':answer,
                                                'name_source':'answer','reason':'本人回应所问称呼，与所见相符。',
                                                'name': 'Lin' if case == 'invented_name' else reported_name,
                                                'basis': [1, 2] if case == 'bracket' else 99 if case == 'invented_observation' else 1}
                data = entry(control='keep', items=[item], front={'route': 'main', 'level': 2})
            elif request.purpose == 'voice_jev_handoff':
                data = main_preparation()
            else:
                data = {'scene': '当前在交谈。'}
            return ModelResponse(text=json.dumps(data, ensure_ascii=False), model='test')

    async def scenario():
        nonlocal count, capture_id, changed_face, visual_reply, clock_offset
        async def send(event): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Model(), mode='split', fallback_models=[]))
        if old_reminder:
            c.interaction_feedback.clock = scene_clock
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
            if case.startswith('intro_'):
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
                if old_reminder:
                    clock_offset = 0
                    await c._finish_face_question(SceneUtterance('嗯。',stranger,0,500),None,{})
                    assert c.face_question is None
                    assert not c.interaction_feedback.snapshot()['questions']
                changed_face = case == 'fast_reminder_changed_face'
                seen_frame, seen = capture(time(), gesture if not old_reminder else '眼前有一张清楚的匿名面孔。')
                reminder = ('我知道小林问过你的名字。' if case == 'fast_reminder_mentioned'
                            else '我是匠石，之前问过怎么称呼你，你还没回我。')
                if case.startswith('fast_reminder_visual'):
                    visual_reply = reminder
                    signal = InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=seen['id'])
                    await c._respond(signal,c.epoch)
                else:
                    await quick_reply(reminder,'follow-up',seen,seen_frame)
                if case in ('fast_reminder','fast_reminder_visual','fast_reminder_unplayed'):
                    assert c.face_question.earlier_spoken == spoken and not c.face_question.played
                elif case == 'fast_reminder_visual_new_gesture':
                    staged, = c.unplayed_face_questions.values()
                    assert staged.earlier_spoken == spoken and not staged.played
                    assert c.face_question.played and c.face_question.spoken == spoken
                elif case == 'fast_reminder_mentioned':
                    assert c.face_question.spoken == reminder and not c.face_question.earlier_spoken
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
            renewed = case in ('fast_reminder','fast_reminder_visual','fast_reminder_visual_new_gesture')
            expected = renewed or case in ('self_report', 'known', 'main_question', 'bracket','fast_question','fast_after_aside',
                                           'intro_known','intro_paraphrase','intro_brief')
            assert bool(received)
            eligible = case not in ('new_capture','two_faces','overlap','not_played','missing_observation','before_answer',
                                    'fast_expired','fast_interrupted','fast_reminder_changed_face',
                                    'fast_reminder_unplayed','intro_changed_face','intro_no_observation','intro_overlap','intro_two_faces')
            assert ('face_name_exchange' in received[0].input_text) == eligible
            assert ('face_name_answer' in received[0].system_extra) == eligible
            if case.startswith('intro_'):
                assert ('本句没有前置身份问答' in received[0].system_extra) == eligible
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
                face, = again['faces']
                if owner=='OBJ-visitor':
                    assert face['object_id']=='' and face['candidate_object_id']==owner
                    assert face['match_pool']=='unconfirmed'
                else:
                    assert face['object_id']==owner and face['match_pool']=='confirmed'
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


@pytest.mark.parametrize('case', ['confirmed','fast_confirmation','natural_confirmation','five_frame_confirmation','two_faces',
                                  'other_voice','weak_voice','not_played','overlap','denial','unrelated_answer',
                                  'ask','ask_then_bind','defer','no_model_decision','old_name_without_verdict','uncited_name','invalid_basis','wrong_referent','denied_stance','invented_quote'])
def test_spoken_face_confirmation_and_next_encounter(process,tmp_path,case):
    camera = case == 'five_frame_confirmation'
    should_bind = case in ('confirmed','fast_confirmation','natural_confirmation','ask_then_bind') or camera
    cfg = (VisionConfig(processing_mode='five_frame',cloud_enabled=False,face_detector_model='yunet',
                        face_recognizer_model='sface') if camera else VisionConfig(face_enabled=True))
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone','visit')
    class Tracker:
        raw_person_count = 1
        def detect(self, _):
            return [{'class':'person','track':1,'box':[0,0,1,1]}], False
    vis = process.vision = VisionService(store,cfg,detector=Tracker() if camera else None)
    picture = image('blue')
    count = 1

    def extract(data):
        return [{'box':[.1+i*.5,.1,.3+i*.5,.6], 'feature':([1.,0.] if i==0 else [0.,1.]), 'image':picture}
                for i in range(count)]

    vis.faces.extractor = extract
    if camera:
        # A prior visit supplied an anonymous reference, with no person attached.
        assert vis.faces.analyze(picture,subject='stone')['faces'][0]['face'] == 'F1'

    def capture(at):
        if camera:
            assert vis.submit('stone',picture,at,'camera',clock={'capture_id':'visit'})
            vis.executor.submit(lambda:None).result(timeout=2)
            vis.people.executor.submit(lambda:None).result(timeout=2)
            return store.latest_sample('stone',read_only=True)['frame']
        f = store.add_frame('stone',picture,at,'camera',capture_id='visit')
        result = vis.faces.analyze(picture, subject='stone', frame=f, observed_at=at)
        store.add_evidence('stone',f,[dict(module='face',status='completed',observed_at=at,frame=f,result=result)])
        return f

    answer = {'denial':'不是我', 'unrelated_answer':'对，是我朋友说的。',
              'confirmed':'是我，Lux', 'natural_confirmation':'你上次见到的那个就是我呀。'}.get(case,'对，是我。')
    followup = '刚才是你本人在回答吗？'
    second_answer = '对，刚才回答的是我本人。'
    requests = []
    class Model:
        def generate(self,request):
            from tests.test_jev_split_modes import entry, main_preparation
            if request.purpose == 'voice_jev_reply':
                data = {'route':'speak','recipient':'核对','expression':'听声音很像你，是{称呼}吗？','pending':''}
            elif request.purpose == 'voice_jev_entry':
                requests.append(request)
                item = {'i':1, 'person':'unknown', 'certainty':'unknown', 'why':'按本句独立声纹核对'}
                if 'face_name_exchange' in request.input_text and case != 'no_model_decision':
                    verdict = {'decision':'bind','referent':'答话者本人','stance':'承认','quote':answer,
                               'name':'Lux','name_source':'question','basis':1,'reason':'本人面向镜头回应上一句身份核对。'}
                    if case == 'wrong_referent':
                        verdict['referent'] = '他人'
                    if case == 'denied_stance':
                        verdict['stance'] = '否认'
                    if case == 'invented_quote':
                        verdict['quote'] = '不是这句录音里的话'
                    if case == 'invalid_basis':
                        verdict['basis'] = 99
                    if case == 'uncited_name':
                        verdict['name'] = '另一个人'
                    item['face_name_answer'] = {
                        'ask':{'decision':'ask','question':followup},
                        'defer':{'decision':'defer'}, 'denial':{'decision':'decline'},
                        'unrelated_answer':None, 'old_name_without_verdict':{'name':'Lux','basis':1}}.get(case,verdict)
                    if case == 'ask_then_bind':
                        item['face_name_answer'] = ({'decision':'ask','question':followup} if len(requests)==1
                                                    else dict(verdict,quote=second_answer))
                data = entry(control='keep',items=[item], front={'route':'main','level':2})
            elif request.purpose == 'voice_jev_handoff':
                data = main_preparation()
            else:
                data = {'scene':'当前在交谈。'}
            return ModelResponse(text=json.dumps(data,ensure_ascii=False),model='test')

    async def scenario():
        nonlocal count
        async def send(event): pass
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(Model(),mode='split',fallback_models=[]))
        try:
            at = time()-(1 if camera else .1)
            original = capture(at)
            snap = store.publish('stone',original,'一个人面向镜头说话。',model='test')
            scope = store._brief_scope('stone',original)
            c.recent_scene_voice = ((scope['field_stream'],scope['start_seq']),at,
                {'原话':'认得我吗？','声音候选':[{'人物':'lux','来源':'voiceprint'}],'重叠声音':False})
            env = InputEnvelope(c.session_id,'initiative',(),SpeakerEvidence('environment'),visual_snapshot_id=snap['id'])
            if case in ('fast_confirmation','ask_then_bind'):
                from jshi.core.envelope_sources import speech_envelope
                visitor = SpeakerEvidence('visitor','OBJ-visitor')
                line = SceneUtterance('你认得我吗？',visitor,0,500,input_id='initial')
                call = {'input_ids':[line.input_id], 'direct_reply':'我想和你核实一下，眼前这位就是 Lux。',
                        'prompt_activity_id':'quick-name-check','visual_snapshot_id':snap['id'],'visual_field_anchor':original}
                await c.turn_queue.put((speech_envelope(c.session_id,(line,),(line,),visitor,line.text,(call,)),c.epoch))
                await asyncio.wait_for(c.turn_queue.join(),timeout=2)
            else:
                await c._respond(env,c.epoch)
            assert c.face_question.frame == original
            if case != 'not_played':
                reply = c.delivery.current
                for phase in ('started','completed'):
                    await c.acknowledge(dict(reply_id=reply.reply_id,segment=0,phase=phase))
                assert c.face_question.played
            count = 2 if case=='two_faces' else 1
            start = time()
            seen = capture(start)
            store.publish('stone',seen,'眼前人转向匠石并指着自己作答。',model='test')
            speaker = SpeakerEvidence('visitor')
            utterance = SceneUtterance(answer,speaker,0,500,input_id='answer',
                recorded_start_at_ms=start*1000, recorded_end_at_ms=time()*1000,received_at_ms=time()*1000,
                overlap=case=='overlap')
            c.candidate_cache['answer']=[dict(object_id='other-id' if case=='other_voice' else 'lux-id',
                                               label='visitor' if case=='other_voice' else 'lux',source='voiceprint',
                                               score=.1 if case=='weak_voice' else .8)]
            _,record,items=await c._judge((utterance,),speaker,case=='overlap')
            updated=c._apply_attribution((utterance,),items)
            await c._publish_attribution(updated,items,record)
            if should_bind or case in {'ask','defer','denial','uncited_name','invalid_basis'}:
                assert len(requests) == 1
                assert '眼前人转向匠石' in requests[0].input_text and answer in requests[0].input_text
                assert 'played' in requests[0].input_text and '面孔绑定由你判定' in requests[0].system_extra
            expected_frame = original
            if case in ('ask','ask_then_bind'):
                from jshi.core.main_input import entry_assessments
                assert record['spoken_face_check']['question'] == followup
                assert followup in entry_assessments((record,),('answer',))
            if case == 'ask_then_bind':
                with vis.faces.references.lock, store.db() as db:
                    db.execute('attach database ? as refs',(str(vis.faces.references.path),))
                    assert not db.execute('select 1 from refs.face_labels').fetchone()
                latest = store.prior_observation('stone',seen,independent=True)
                prompt = dict(input_ids=['answer'],direct_reply=followup,prompt_activity_id='clarify',
                              visual_snapshot_id=latest['id'],visual_field_anchor=seen)
                await c.turn_queue.put((speech_envelope(c.session_id,updated,updated,updated[0].speaker,answer,(prompt,)),c.epoch))
                await asyncio.wait_for(c.turn_queue.join(),timeout=2)
                reply = c.delivery.current
                for phase in ('started','completed'):
                    await c.acknowledge(dict(reply_id=reply.reply_id,segment=0,phase=phase))
                assert c.face_question.spoken == followup and c.face_question.prior_check == call['direct_reply']
                later = time()
                latest_frame = capture(later)
                store.publish('stone',latest_frame,'面前这位点头回答。',model='test')
                response = SceneUtterance(second_answer,speaker,0,500,input_id='answer2',
                    recorded_start_at_ms=later*1000,recorded_end_at_ms=time()*1000,received_at_ms=time()*1000)
                c.candidate_cache['answer2'] = list(c.candidate_cache['answer'])
                _,next_record,next_items = await c._judge((response,),speaker,False)
                assert len(requests)==2 and '上次待核对的已播原话' in requests[-1].input_text
                await c._publish_attribution(c._apply_attribution((response,),next_items),next_items,next_record)
                assert next_record['spoken_face_check']['status'] == 'confirmed'
                expected_frame = seen
            if should_bind or case=='denial':
                assert c.face_question is None
            with vis.faces.references.lock, store.db() as db:
                db.execute('attach database ? as refs',(str(vis.faces.references.path),))
                rows = db.execute('select frame,basis from refs.face_labels').fetchall()
                assert [tuple(r) for r in rows] == ([(expected_frame,'spoken_identity_confirmation')] if should_bind else [])
        finally:
            await c.close()

    try:
        asyncio.run(scenario())
    finally:
        vis.close()
    count=1
    next_visit=LocalFaces(tmp_path,cfg,extractor=extract)
    recognized=next_visit.analyze(picture,subject='stone')['faces'][0]
    assert recognized['object_id']==('lux-id' if should_bind else '')
    assert bool(PersonPhotos(tmp_path).get('stone','lux-id')) == should_bind


@pytest.mark.parametrize('new_person', ['luguang', 'unregistered', 'unavailable'])
def test_name_conflict_rechecks_the_speech_frame_when_another_person_inherits_a_named_track(process, tmp_path, new_person):
    import sqlite3
    from io import BytesIO
    from PIL import Image
    from jshi.recognition import ObjectProfile
    from jshi.vision.faces import FaceReferences
    from jshi.vision.evidence import visible_people

    config = VisionConfig(face_enabled=True, portrait_enabled=True)
    store = VisionStore(tmp_path/'vision', config)
    service = process.vision = VisionService(store, config)
    store.set_capture('stone', 'one-camera')
    process.profiles.create(ObjectProfile('visitor-id', '陆广', status='confirmed'))
    gallery = service.faces.references = FaceReferences(tmp_path, config)
    for owner, vector, color in [('lux-id',[1,0,0],'red'), ('visitor-id',[0,1,0],'green')]:
        ref = gallery.match_or_enroll('stone', vector, image(color))
        gallery.bind('stone', ref['face'], owner, basis='manual')
    sampled = []
    def extract(data):
        with Image.open(BytesIO(data)) as picture:
            values = picture.convert('RGB').getpixel((0,0))
        band = max(range(3), key=values.__getitem__)
        sampled.append(band)
        return [{'box':[.1,.1,.3,.4], 'feature':[int(i==band) for i in range(3)], 'image':image(['red','green','blue'][band])}]
    service.faces.extractor = extract
    start = time()-5
    frames = []
    for n, color in enumerate(['red', 'green' if new_person=='luguang' else 'blue', 'red']):
        at = start + n
        frame = store.add_frame('stone', image(color), at, 'camera', capture_id='one-camera')
        frames.append(frame)
        measurement = service.faces.analyze(store.image(frame,'stone'), subject='stone', frame=frame, observed_at=at,
              detections=[{'class':'person','track':7,'box':[0,0,1,1]}], track_view=('camera','one-camera'))
        evidence = {'module':'face','frame':frame,'status':'completed','observed_at':at,'result':measurement}
        store.add_evidence('stone', frame, [evidence])
    recorded = store.evidence(frames[1], 'stone')
    stale = visible_people({'frame':frames[1], 'captured':start+1, 'analysis':recorded})
    assert list(stale) == ['lux-id'] and '人体轨迹延续' in stale['lux-id']
    sampled.clear()  # From here on, count only rereads of already captured images.
    async def scenario():
        async def send(_): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.identities.acquaintance.record_name_claim('stone','before','written','Lux','拼作 Lux','text_self_report',
                                                         person='lux-id', certainty='confirmed')
            c.identities.introduce('7','陆广',input_id='self-report',original_text='我叫陆广',speaker=c.identities.unassigned)
            def row():
                return {'source':'voice','voice_evidence':{}, 'candidates':[]}
            line = SceneUtterance('我叫陆广', c.identities.unassigned,0,200,input_id='self-report',
                                  recorded_start_at_ms=(start+.9)*1000,recorded_end_at_ms=(start+1.1)*1000)
            samples = store.speech_face_samples('stone','',frames[2],include_observation=True,include_frame=True)
            candidates = [(at,c._visible_candidates(people),lone,obs,frame) for at,people,lone,obs,frame in samples]
            material = row()
            c._attach_speech_faces(material,line,candidates,False)
            target = material.pop('_tracked_face_frame')
            assert target == (frames[1], start+1)
            # An ordinary utterance without a conflicting name keeps the existing path.
            quiet = row()
            c._attach_speech_faces(quiet, line, candidates, False)
            from dataclasses import replace
            await c._compare_face_for_name(quiet, replace(line, input_id='ordinary'), quiet.pop('_tracked_face_frame'), service)
            assert sampled == []
            if new_person == 'unavailable':
                service.faces.references = None
            with sqlite3.connect(gallery.path) as db:
                before = db.execute('select count(*) from samples').fetchone()
                await c._compare_face_for_name(material, line, target, service)
                assert db.execute('select count(*) from samples').fetchone() == before
            assert [c.code_owner[p['who']] for p in material['candidates']] == (['visitor-id'] if new_person=='luguang' else [])
            assert sampled == ([] if new_person=='unavailable' else [1 if new_person=='luguang' else 2])
            assert '本句' in material['voice_evidence']['frame_observation']
            assert store.evidence(frames[1], 'stone') == recorded
            assert gallery.bound_objects('stone',['F1','F2']) == {'F1':'lux-id','F2':'visitor-id'}
        finally:
            await c.close()
    try:
        asyncio.run(scenario())
    finally:
        service.close()

def test_another_unmatched_face_cannot_claim_an_already_registered_person(tmp_path):
    from jshi.vision.faces import FaceReferences
    refs = FaceReferences(tmp_path, VisionConfig())
    for color, feature in [('red', [1.,0.]), ('blue', [0.,1.])]:
        refs.match_or_enroll('stone', feature, image(color))
    refs.bind('stone', 'F1', 'known', basis='manual')
    for basis in ('spoken_identity_confirmation','main_visual_association'):
        with pytest.raises(ValueError, match='已有另一张登记面孔'):
            refs.bind('stone', 'F2', 'known', basis=basis)
    assert refs.bound_objects('stone',['F1','F2']) == {'F1':'known','F2':''}
