from time import time
from types import SimpleNamespace

import pytest

from jshi.vision.scene import participant_context, scene_history, scene_materials
from tests.test_vision import image, store
from tests.test_voice import envelope, process


def observe_space(process, store, session, capture, seen):
    from jshi.vision.scene import spatial_observation
    assert process.situation.observe_space('stone', session,
        scene=store.live_spatial_scope('stone',seen['frame'],capture), frame=seen['frame'], snapshot=seen['id'],
        at=seen['captured'], text=spatial_observation(seen))['status'] == 'applied'


@pytest.mark.parametrize('route', ['background', 'self_reply', 'wait'])
def test_answer_about_place_survives_a_turn_without_main_cognition(process, route):
    """An addressed location report is a durable event even when no photo or main reply exists."""
    import asyncio
    from jshi.app.voice_judge import VoiceJudgmentMixin
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.situation.store import SituationStore
    from jshi.vision.scene import new_place_id
    from jshi.voice.jev import BatchItem, InterruptDecision

    session = SimpleNamespace(process=process, subject_id='stone', session_id='visit',
        unsettled_work_inputs={}, _finish_waiter_rechecks=lambda *a, **k: None,
        _remember_scene_participation=lambda *a, **k: None,
        _capture_jev_inputs=lambda *a, **k: None, _update_jev_continuation=lambda *a: None,
        _preserve_background=lambda *a: None)
    speaker = SpeakerEvidence('t', 'p', '程禾', 'recognized', 'voiceprint_match')
    at = time()*1000
    line = SceneUtterance('这在我家呀。', speaker, 0, 1200, input_id='report', recorded_start_at_ms=at-1200,
                          recorded_end_at_ms=at)
    if route == 'wait':
        from dataclasses import replace
        from jshi.voice.dialogue import dialogue_state
        line = replace(line, text='这是我家呀。')
        dialogue_state(process).state['replies'].append({
            'subject':'stone','session':'visit','texts':['想知道，你说说这是哪儿？','我这边只认得红吊灯和白书架，地名没登记。'],
            'at':at-6000,'displayed_at':at-5997,'played':[],'state':'stopped'})
    decision = InterruptDecision('ignore', '')
    record = {'judged':True, 'interaction':'direct', 'process_refs':['I1'], 'route':route, 'control':'keep'}
    if route == 'wait':
        record.update(process_refs=[],pending_refs=['I1'])
    for _ in range(2):
        asyncio.run(VoiceJudgmentMixin._settle_judgment(session, (line,), decision, record,
            (BatchItem(1,'' if route == 'wait' else 'yes'),), origin='speech'))
    reopened = SituationStore(process.repository.path)
    key = new_place_id('stone', '程禾的家', line.input_id)
    rows = reopened.history('stone', place_id=key)
    assert len(rows)==1 and rows[0]['evidence']==[line.input_id]
    assert line.text in rows[0]['changes']['所处空间']
    assert reopened.pending_place_confirmation('stone') == (key, rows[0]['revision'])
    report = reopened.witnessed_place('stone', key)
    assert line.text in report['content'] and '程禾的家' in report['content']
    assert report['source_refs'][0]['evidence'] == [line.input_id]


@pytest.mark.parametrize('meaning', ['current','depicted','wrong_ref','unrelated_field'])
def test_unsolicited_introduction_uses_the_accepted_referent_of_this_utterance(process, meaning):
    import asyncio
    from jshi.app.voice_judge import VoiceJudgmentMixin
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.core.envelope_sources import speech_envelope
    from jshi.voice.jev import BatchItem, InterruptDecision
    from jshi.voice.situation import instructions, output_properties, read_entry
    from jshi.vision.scene import new_place_id

    at = time()*1000
    speaker = SpeakerEvidence('t','p','程禾','recognized','voiceprint_match')
    introduction = '我带你看看我们现在待的地方。' if meaning != 'depicted' else '给你看一张照片。'
    lines = tuple(SceneUtterance(text,speaker,0,1000,input_id=ref,recorded_start_at_ms=at-delta-1000,
        recorded_end_at_ms=at-delta) for ref,delta,text in [('topic',1600,introduction),('name',0,'这是我家呀。')])
    env = speech_envelope('visit',lines,lines,speaker,'',())
    reading = read_entry(process,'stone',env,lines,None)
    material = reading.material()
    assert material['待辨所指的原话'] == ['I2']
    assert 'names_current_place' in instructions(material) and 'names_current_place' not in instructions(material,boundary=True)
    props = output_properties(material)['situation_update']['properties']['changes']['items']['properties']
    assert props['names_current_place']['enum'] == ['I2']
    change = {'field':'交往主题' if meaning == 'unrelated_field' else '所处空间','scope':'live',
              'text':'对方在介绍旧照片。' if meaning == 'depicted' else '对方主动介绍了当前所在之处。',
              'refs':['I1'] if meaning == 'wrong_ref' else ['I1','I2']}
    if meaning != 'depicted':
        change['names_current_place'] = 'I2'
    receipt = reading.apply('quick_speech',{'refs':['I1','I2'],'changes':[change]})
    session = SimpleNamespace(process=process, subject_id='stone', session_id='visit',
        unsettled_work_inputs={}, _finish_waiter_rechecks=lambda *a, **k: None,
        _remember_scene_participation=lambda *a, **k: None,
        _capture_jev_inputs=lambda *a,**k:None,_update_jev_continuation=lambda *a:None,
        _preserve_background=lambda *a:None)
    record = {'judged':True,'interaction':'direct','process_refs':['I1','I2'],'route':'background','control':'keep',
              'place_statement_input':receipt.get('place_statement_input')}
    asyncio.run(VoiceJudgmentMixin._settle_judgment(session,lines,InterruptDecision('ignore',''),record,
        (BatchItem(1,'yes'),BatchItem(2,'yes')),origin='speech'))
    key = new_place_id('stone','程禾的家','name')
    result = process.situation.witnessed_place('stone',key)
    assert bool(result) == (meaning == 'current')
    if result:
        assert lines[1].text in result['content'] and process.situation.pending_place_confirmation('stone')[0] == key


def test_explicit_location_introduction_needs_no_prior_dialogue():
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.vision.service import VisionService
    line = SceneUtterance('这个地方是北馆。',SpeakerEvidence('t','p','程禾','recognized','voiceprint_match'),0,1000,
                          input_id='name',recorded_start_at_ms=2000,recorded_end_at_ms=3000)
    assert VisionService.spoken_place_name('stone','visit',line,None) == '北馆'


@pytest.mark.parametrize('text,label', [('这在我家呀。','说话人的家'),('这是我家呀。','说话人的家'),
                                        ('这里是北馆。','北馆')])
def test_spoken_name_of_place_uses_raw_camera_sample_when_description_is_old(store, process, text, label):
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.subject.situation import remember_place_statement
    from jshi.vision.service import VisionService

    start = time()-30
    store.set_capture('stone','visit')
    old_frame = store.add_frame('stone',image(),start,'front',capture_id='visit')
    old = store.publish('stone',old_frame,'入口有一盏铜灯。',model='vision')
    observe_space(process,store,'visit','visit',old)
    anchor = store.add_frame('stone',image('green'),start+17,'front',capture_id='visit')
    speaker = SpeakerEvidence('t','p','程禾','provisional','jev_attribution')
    line = SceneUtterance(text,speaker,0,1100,input_id='place-report',
        recorded_start_at_ms=(start+16.55)*1000,recorded_end_at_ms=(start+17.65)*1000)
    service = VisionService(store,store.config)
    process.vision = service
    try:
        remember_place_statement(process,'stone','visit',line,anchor=anchor,snapshot_id=old['id'],dialogue=lambda:SimpleNamespace(recent=lambda *a,**kw:[
            {'who':'匠石','basis':'页面已显示，未确认阅读或播出','at':start*1000,'text':'想知道，你说说这是哪儿？'}]))
        fact = store.place_report('stone',line.input_id)
        assert fact['place']==label and fact['frame']==anchor and not fact['feature_snapshot']
        latest = store.add_frame('stone',image('blue'),start+23,'front',capture_id='visit')
        new = store.publish('stone',latest,'背景可见米色天花板与暖色调光源。',model='vision',
                            change_degree='low',field={'scene_relation':'same','previous_frame':anchor})
        fact = store.place_report('stone',line.input_id)
        assert fact['feature_snapshot']==new['id'] and fact['observation']==line.text
    finally:
        service.close()


@pytest.mark.parametrize('text,basis,scope', [
    ('这是我的杯子。','已播',''), ('这是我家呀。','已生成但未确认播出',''),
    ('这是我家呀。','已播','previous_session')])
def test_silent_home_answer_requires_a_current_delivered_location_question(text,basis,scope):
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.vision.service import VisionService
    line = SceneUtterance(text, SpeakerEvidence('t','p','程禾','recognized','voiceprint_match'),0,1000,
                          input_id='answer',recorded_start_at_ms=2000,recorded_end_at_ms=3000)
    dialogue = SimpleNamespace(recent=lambda *args,**kw:[
        {'who':'匠石','basis':basis,'scope':scope,'at':1000,'text':'这是哪儿？'}])
    assert not VisionService.spoken_place_name('stone','visit',line,lambda:dialogue)


@pytest.mark.parametrize('age', [1, 8])
def test_spoken_place_and_seen_feature_survive_next_voice_turn(store, process, monkeypatch, age):
    from dataclasses import replace
    from jshi.core.envelope import SceneUtterance
    from jshi.core.envelope_sources import speech_envelope
    from jshi.models import ModelResponse, ResponseItem, ResponsePlan
    from jshi.vision.service import VisionService

    start = time() - 12
    store.set_capture('stone', 'phone')
    frame = store.add_frame('stone', image(), start, 'front', capture_id='phone')
    layout = [{'class':'door', 'box':[0,0,.2,.8]}, {'class':'desk', 'box':[.7,.4,1,1]}]
    seen = store.publish('stone', frame, '窗边有一排书架。', model='vision', detections=layout)
    observe_space(process,store,'home','phone',seen)
    service = VisionService(store, store.config)
    process.vision = service
    text = '这里是我的工作室。'
    e, ids = envelope(process, text)
    line = SceneUtterance(text, e.speaker, 0, 750, input_id='spoken-place',
                          recorded_start_at_ms=(start+age)*1000, recorded_end_at_ms=(start+age+.75)*1000)
    anchor = store.add_frame('stone', image(), start+age, 'front', capture_id='phone') if age > 2 else frame
    if age > 2:
        assert anchor != frame and store.live_spatial_scope('stone',anchor,'phone') == store.live_spatial_scope('stone',frame,'phone')
    entry = replace(speech_envelope('home', (line,), (line,), e.speaker, text, ()),
                    visual_snapshot_id=seen['id'], visual_field_anchor=anchor, visual_context_fixed=True)
    action = '记录地点 工作室｜书架｜这里是我的工作室。'
    original = process.cognition.generate
    def generate(request):
        if request.purpose == 'subject_activity' and request.input_text == text:
            return ModelResponse(model='fixture', text='', response_plan=ResponsePlan('respond', items=(
                ResponseItem('verbal', '记下了。'), ResponseItem('embodied', action))))
        return original(request)
    monkeypatch.setattr(process.cognition, 'generate', generate)
    try:
        result = process.experience('stone', text, envelope=entry, resolved_speaker=ids.candidate(e.speaker), defer_write=True)
        assert all(item.text != action for item in result.response_plan.items)
        with store.db() as db:
            assert db.execute('select count(*) from place_facts').fetchone()[0] == 1
        spatial = process.situation.current('stone','home')['fields']['所处空间']
        assert '说话人的工作室' in spatial['value'] and '窗边有一排书架' in spatial['value']
        assert {line.input_id,frame,seen['id']} <= set(spatial['evidence'])
        assert spatial['support']['place_id'] == store.spoken_place_fact('stone',frame,line.input_id)['place_id']
        assert spatial['support']['reason'] == text and not spatial['support']['person_ids']
        assert service.remember_scene_action('stone', seen, action, ['activity'], text, envelope=entry)
        with store.db() as db:
            assert [tuple(r) for r in db.execute('select place,feature,observation,frame,basis,feature_snapshot from place_facts')] == [
                ('说话人的工作室', '书架', text, frame, line.input_id, seen['id'])]
        next_frame = store.add_frame('stone', image('blue'), start+age+2, 'front', capture_id='phone')
        next_seen = store.publish('stone', next_frame, '仍可见窗边的书架。', model='vision', detections=layout)
        exp = next_seen['environment_experience']
        assert (exp['place'], exp['status']) == ('说话人的工作室', 'consistent')
        ref = exp['references'][0]
        assert ref['feature_source'] == 'visual' and ref['observation'] == text
        assert ref['spoken_at'] == line.recorded_start_at_ms/1000 and ref['feature_captured'] == start
        follow, ids = envelope(process, '这是哪里？')
        process.experience('stone', follow.text, envelope=follow, resolved_speaker=ids.candidate(follow.speaker),
                           visual_snapshot=next_seen, defer_write=True)
        prompt = next(r for r in reversed(process.cognition.requests) if r.purpose == 'subject_activity').transport_context
        assert '地点陈述' in prompt and text in prompt and '同次历史画面特征：书架' in prompt
    finally:
        service.close()


@pytest.mark.parametrize('case', [
    'bare_yes', 'negative', 'question', 'other_place', 'history_only', 'visual_line', 'repeated_name',
    'old_speech', 'missing_time', 'no_adjacent_frame', 'different_adjacent_frame', 'old_description', 'unseen_feature', 'changed_scene',
    'switched_camera', 'ended_capture',
])
def test_visual_place_feature_requires_current_matching_sources(store, case):
    from dataclasses import replace
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.core.envelope_sources import speech_envelope
    from jshi.vision.service import VisionService

    start = time() - 30
    store.set_capture('stone', 'home')
    frame = store.add_frame('stone', image(), start, 'front', capture_id='home')
    seen = store.publish('stone', frame, '窗边有一排书架。', model='vision')
    speaker = SpeakerEvidence('mic', method='visual_scene' if case == 'visual_line' else 'voice')
    quote = {'bare_yes':'对', 'negative':'这里不是工作室', 'question':'这里是工作室吗？',
             'other_place':'昨天去了工作室', 'repeated_name':'这是我的工作室。'}.get(case, '这里是工作室')
    age = {'old_speech':25, 'no_adjacent_frame':8, 'different_adjacent_frame':8}.get(case, 1)
    at = start + age
    line = SceneUtterance(quote, speaker, 0, 800, input_id='speech',
                          recorded_start_at_ms=at*1000 if case != 'missing_time' else None,
                          recorded_end_at_ms=(at+.8)*1000)
    current = replace(line, text='好的') if case == 'history_only' else line
    anchor = frame
    if case == 'different_adjacent_frame':
        anchor = store.add_frame('stone', image('blue'), at, 'front', capture_id='home')
    if case in ('old_description', 'changed_scene', 'switched_camera'):
        anchor = store.add_frame('stone', image('green'), start + 2, 'rear' if case == 'switched_camera' else 'front',
                                 capture_id='home')
        if case == 'changed_scene':
            store.publish('stone', anchor, '现在画面是一段楼梯。', model='vision', change_degree='high')
        if case == 'old_description':
            seen = store.publish('stone', anchor, '窗边有一排书架。', model='local', reason='sample', described_at=start)
    if case == 'ended_capture':
        store.set_capture('stone', '')
    entry = replace(speech_envelope('s', (current,), (line, current), speaker, current.text, ()),
                    visual_context_fixed=True, visual_snapshot_id=seen['id'], visual_field_anchor=anchor)
    feature = {'unseen_feature':'热水壶', 'repeated_name':'我的工作室'}.get(case, '书架')
    service = VisionService(store, store.config)
    try:
        assert not service.remember_scene_action('stone', seen, f'记录地点 工作室｜{feature}｜{quote}',
                                                 ['activity'], current.text, envelope=entry)
        with store.db() as db:
            assert db.execute('select count(*) from place_facts').fetchone()[0] == 0
    finally:
        service.close()


def test_reported_place_and_people_reach_the_next_normal_turn(store, process):
    start = time() - 8
    store.set_capture('stone', 'phone')
    first = store.add_frame('stone', image(), start, 'browser', capture_id='phone')
    store.add_evidence('stone', first, [{
        'frame':first, 'module':'face', 'status':'completed', 'result':{'faces':[{'object_id':'lux-id'}]}}])
    store.publish('stone', first, '窗边的书架前有人。')
    store.record_place('stone', first, '书房', '书架', '书房的书架在窗边', 'input')
    current = store.add_frame('stone', image('blue'), start + 7, 'browser', capture_id='phone')
    seen = store.publish('stone', current, '厨房里水槽在灶台边。')

    assert seen['environment_experience']['status'] == 'previously_reported'
    process.vision = SimpleNamespace(config=store.config, store=store)
    e, ids = envelope(process, '这里有什么')
    process.experience('stone', e.text, envelope=e, resolved_speaker=ids.candidate(e.speaker),
                       visual_snapshot=seen, object_codes={'lux-id':'P1'})
    req = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
    assert '本帧所在地点待核实' in req.transport_context
    assert '书房的书架在窗边' in req.transport_context
    assert '先前画面关联过、当前身份或在场情况待核实：P1' in req.transport_context


def test_layout_corroborates_place_but_occluded_or_conflicting_view_needs_evidence(store):
    start = time() - 12
    store.set_capture('stone', 'phone')
    layout = [{'class':'desk', 'box':[0,0,.2,.4]}, {'class':'door','box':[.7,0,1,.8]}]
    frame = store.add_frame('stone', image(), start, 'browser', capture_id='phone')
    store.publish('stone', frame, '桌子和门', detections=layout)
    store.record_place('stone', frame, '书房', '桌子', '书房的桌子在左侧', 'said', layout)
    for i, (objects, expected) in enumerate(((layout, 'consistent'), ([], 'previously_reported'),
                                              ([{'class':'sink', 'box':[0,0,.8,.5]}], 'previously_reported'),
                                              (layout, 'consistent'))):
        frame = store.add_frame('stone', image(['green','blue','black','yellow'][i]), start+i+1, 'browser', capture_id='phone')
        found = store.publish('stone', frame, '新观察', detections=objects)['environment_experience']
        assert found['status'] == expected
        assert found['references'][0]['place'] == '书房'


def test_recent_process_selects_relevant_frames_and_marks_one_focus_anchor(store):
    start = time() - 20
    store.set_capture('stone', 'phone')
    for n, (color, desc) in enumerate((('red','人走进书房'),('green','翻开书页露出红色封面'),
                                      ('black','人走向书架'),('blue','空桌面'),('yellow','一张椅子'))):
        f = store.add_frame('stone', image(color), start+n, 'browser', capture_id='phone')
        latest = store.publish('stone', f, desc)
        if n == 1:
            book = f
    observations = scene_history(store, 'stone', f)
    notes, pics = scene_materials(observations, latest, '封面是什么颜色', 3, True)
    assert len(pics) == 3
    assert [p['reference'] for p in pics if p['focus_anchor']] == [book]
    text = '\n'.join(notes)
    assert text.index('人走进书房') < text.index('翻开书页') < text.index('空桌面')
    notes, pics = scene_materials(observations, latest, '封面是什么颜色', 1, False)
    assert not pics and len([n for n in notes if n.startswith('距本帧')]) == 1


def test_body_track_carries_identity_as_a_candidate():
    observed = {'analysis':[{'module':'face','status':'completed','result':{
        'faces':[{'object_id':'lux-id','basis':'人体轨迹延续','check_age_s':2}]}}]}
    notes = participant_context([], observed, {'lux-id':'P1'}.items())
    assert len(notes) == 1 and '沿用' in notes[0] and 'P1' in notes[0]


def test_short_scene_view_selects_the_relevant_passage_from_a_long_observation():
    from jshi.textutil import query_terms
    from jshi.vision.scene import observation_excerpt

    description = '桌上摆着书。' * 15 + '毛衣袖口是深蓝色。' + '后面还有一把椅子。' * 12
    row = {'frame':'earlier', 'captured':50, 'description':description}
    notes, _ = scene_materials([row], {'captured':52}, '毛衣袖口什么颜色？', 1, False)
    excerpt = observation_excerpt(description, query_terms('毛衣袖口什么颜色？'), 36)
    assert '毛衣袖口是深蓝色。' in excerpt and len(excerpt) <= 36
    assert notes[1] == '距本帧约2秒：' + excerpt


@pytest.mark.parametrize('explicit', [False, True])
def test_room_question_retains_a_photo_only_when_supplied(store, process, explicit):
    now = time() - 2
    store.set_capture('stone', 'phone')
    frame = store.add_frame('stone', image(), now, 'phone-camera', capture_id='phone')
    seen = store.publish('stone', frame, '白墙和圆吸顶灯', reason='main_image' if explicit else 'periodic_refresh')
    process.vision = SimpleNamespace(config=store.config, store=store)
    e, ids = envelope(process, '下次看到这个环境还能记起来吗？')
    process.experience('stone', e.text, envelope=e, resolved_speaker=ids.candidate(e.speaker),
                       visual_snapshot=seen)
    req = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
    if explicit:
        assert '照片候选暂存' in req.transport_context
        assert store.memory_view('stone',frame)
    else:
        assert '本轮尚未为这段输入保留照片候选' in req.transport_context
    second = store.add_frame('stone',image('blue'),now+1,'phone-camera',capture_id='phone')
    shot = store.publish('stone',second,'同一房间',reason='periodic_refresh')
    # The same capture can still offer its first representative if the
    # previous view was merely camera context and never bound as a photo.
    assert store.bind('stone','next',shot['id'],scene_candidate=True) is (not explicit)


@pytest.mark.parametrize(('answer','reply','receipt','expected'), [
    ('这是我的家。', '原来是你家。标本是你采的吗？', 'played', '程禾的家'),
    ('这在我家呀', '明白了。', 'played', '程禾的家'),
    ('这儿叫作浪纹廊。', '好，我记住了。', 'played', '浪纹廊'),
    ('我们此刻位于潮汐展区。', '明白了。', 'played', '潮汐展区'),
    ('这是我的手机。', '看见你的手机了。', 'played', None),
    ('这是我的手机。', '嗯，我记住了。', 'played', None),
    ('这是我的手机。', '我们在你的手机上看到了波纹。', 'played', None),
    ('这是我的家。', '原来是你家。', 'queued', None),
    ('这是我的家。', '原来是你家。', 'other_session', None),
    ('这是我的家。', '原来是你家。', 'text_only', None),
    ('对。', '原来是你家。', 'played', None),
    ('如果这里是我的家。', '原来是你家。', 'played', None),
])
def test_spoken_location_after_playback_without_model_action(store, process, monkeypatch, answer, reply, receipt, expected):
    from dataclasses import replace
    from jshi.core.envelope import SceneUtterance
    from jshi.core.envelope_sources import speech_envelope
    from jshi.models import ModelResponse, ResponseItem, ResponsePlan
    from jshi.vision.service import VisionService
    from jshi.voice.dialogue import dialogue_state

    dialog = dialogue_state(process)
    session = 'visit'
    question = '你能告诉我这是哪儿吗？' if answer=='这在我家呀' else '我们现在所在的这个地方叫什么？'
    dialog.plan('stone', 'place-question', 'past' if receipt == 'other_session' else session, [question])
    dialog.bind('place-question', 'q')
    if receipt not in ('queued', 'text_only'):
        dialog.played('q', 0)
    start = time()
    store.set_capture('stone', 'visit')
    frame = store.add_frame('stone', image(), start, 'front', capture_id='visit')
    seen = store.publish('stone', frame, '入口有蓝色镶嵌波纹标志。', model='vision')
    observe_space(process,store,session,'visit',seen)
    e, ids = envelope(process, answer)
    speaker = replace(e.speaker, object_id='named-person', label='程禾', status='recognized', method='voiceprint_match')
    line = SceneUtterance(answer, speaker, 0, 500, input_id='actual-answer',
                          recorded_start_at_ms=start*1000, recorded_end_at_ms=start*1000+500)
    dialog.input('stone', line.input_id, answer, speaker.label, at=line.recorded_start_at_ms)
    entry = replace(speech_envelope(session, (line,), (line,), speaker, answer, ()),
                    visual_snapshot_id=seen['id'], visual_field_anchor=frame, visual_context_fixed=True,
                    delivery_context='已播｜匠石：'+question if receipt == 'text_only' else '')
    original = process.cognition.generate
    def generate(request):
        if request.purpose == 'subject_activity' and request.input_text == answer:
            return ModelResponse(model='fixture', text='', response_plan=ResponsePlan('respond', items=(ResponseItem('verbal', reply),)))
        return original(request)
    monkeypatch.setattr(process.cognition, 'generate', generate)
    service = VisionService(store, store.config)
    process.vision = service
    try:
        process.experience('stone', answer, envelope=entry, resolved_speaker=ids.candidate(speaker), defer_write=True)
        with store.db() as c:
            facts = [tuple(r) for r in c.execute('select place,feature,observation,basis,feature_snapshot,speaker_label from place_facts')]
        assert facts == ([(expected, '入口有蓝色镶嵌波纹标志', answer, line.input_id, seen['id'], '程禾')] if expected else [])
        space = process.situation.current('stone',session)['fields']['所处空间']
        assert '入口有蓝色镶嵌波纹标志' in space['value']
        if expected:
            assert space['value'].startswith(expected) and line.input_id in space['evidence']
            assert space['support']['reason'] == answer and space['support']['place_id']
        else:
            assert line.input_id not in space['evidence'] and not space['support']['place_id']
    finally:
        service.close()


@pytest.mark.parametrize('change', ['another_view','another_scene','another_session','another_process','later_correction'])
def test_spoken_name_applies_only_to_the_original_live_space(tmp_path, change):
    from jshi.situation import SPATIAL_SCOPE, SituationStore
    store = SituationStore(tmp_path/'subject.sqlite3')
    def observe(session, scene, at, text):
        store.observe_space('stone',session,scene=scene,at=at,text=text,snapshot=f'snap-{at}',frame=f'frame-{at}')
    scene = ('stream',1)
    observe('visit',scene,10,'窗边有书架')
    frozen = store.current('stone','visit')
    if change == 'another_process':
        store.apply(store.propose('stone',session_id='visit',source='main_cognition',source_id='next-activity',
            occurred_at=12,changes={'行程':'进入新的一段'},start_new=True))
    observe('next' if change=='another_session' else 'visit', ('stream',2) if change=='another_scene' else scene,14,'右墙有壁龛')
    if change == 'later_correction':
        store.name_observed_space('stone', store.current('stone','visit'), scene=scene,label='新馆',place_id='new',
            quote='这叫新馆',input_id='correction',snapshot='snap-14',frame='frame-14',at=15)
    args = dict(scene=scene,label='潮汐展区',place_id='tide',quote='这里是潮汐展区。',
                input_id='report',snapshot='snap-10',frame='frame-10',at=13)
    store.name_observed_space('stone',frozen,**args)
    fields = store.current('stone','visit')
    spatial = fields['fields'][SPATIAL_SCOPE]
    assert '右墙有壁龛' in spatial['value']
    if change == 'another_view':
        assert spatial['value'].startswith('潮汐展区') and spatial['occurred_at']==14
        assert {'report','snap-10','snap-14'} <= set(spatial['evidence'])
        assert store.name_observed_space('stone',frozen,**args)['duplicate']
    else:
        assert '潮汐展区' not in spatial['value'] and 'report' not in spatial['evidence']
        if change == 'later_correction':
            assert spatial['value'].startswith('新馆')


def test_revisit_uses_open_visual_detail_and_full_view_without_furniture(store):
    from dataclasses import replace
    from io import BytesIO
    from PIL import Image, ImageDraw
    from jshi.vision import VisionStore

    def hall_image(reverse=False, shifted=False):
        image = Image.new('RGB', (160, 120), 'black')
        draw = ImageDraw.Draw(image)
        left = 90 if reverse else (6 if shifted else 4)
        draw.rectangle((left, 5, left+54, 104), fill='cyan')
        draw.ellipse((left+8, 15, left+45, 60), fill='yellow')
        buf = BytesIO()
        image.save(buf, 'PNG')
        return buf.getvalue()

    start = time() - 20
    store.config = replace(store.config, memory_bytes=1, retention_seconds=1)
    def see(storage, capture, at, description, source='phone-bbbb-user', **image_args):
        storage.set_capture('stone', capture)
        frame = storage.add_frame('stone', hall_image(**image_args), start+at, source, capture_id=capture)
        return storage.publish('stone', frame, description, model='vision')

    first = see(store, 'first', 0, '入口有蓝色镶嵌波纹标志。', source='phone-aaaa-user')
    def name(storage, snap, place, at):
        return storage.record_place('stone', snap['frame'], place, '蓝色镶嵌波纹标志', '此地叫'+place,
            'statement-'+place, feature_snapshot=snap['id'], anchor=snap['frame'], speech_window=(start+at,start+at+.2))
    assert name(store, first, '浪纹廊', 0)
    store.set_capture('stone', '')
    store.cleanup()
    with store.db() as db:
        assert not db.execute('select 1 from frames where id=?', (first['frame'],)).fetchone()
    reopened = VisionStore(store.root, store.config)
    found = see(reopened, 'second', 4, '入口仍有蓝色镶嵌波纹标志。', shifted=True)['environment_experience']
    assert found['place'] == '浪纹廊' and found['status'] == 'candidate' and '色块' in found['basis']
    assert found['references'][0]['feature'] == '蓝色镶嵌波纹标志'
    assert found['references'][0]['speaker_label'] == ''
    wrong = see(reopened, 'third', 8, '入口有蓝色镶嵌波纹标志。', reverse=True)['environment_experience']
    assert wrong['status'] == 'unknown'
    assert see(reopened, 'rear', 8.5, '入口有蓝色镶嵌波纹标志。', source='phone-bbbb-environment')['environment_experience']['status'] == 'unknown'
    generic = see(reopened, 'generic', 9, '房间有一张桌子和几把椅子。')['environment_experience']
    assert generic['status'] == 'unknown'
    other = see(reopened, 'fourth', 12, '入口有蓝色镶嵌波纹标志。')
    assert name(reopened, other, '另一处展厅', 12)
    ambiguous = see(reopened, 'fifth', 16, '入口有蓝色镶嵌波纹标志。')['environment_experience']
    assert ambiguous['status'] == 'unknown' and not ambiguous['references']


@pytest.mark.parametrize('relation', ['same','new','uncertain'])
def test_place_without_visible_detail_waits_for_independent_observation(store, relation):
    from jshi.core.envelope import SpeakerEvidence, SceneUtterance
    from jshi.vision.service import VisionService

    start = time()-10
    store.set_capture('stone', 'current')
    frame = store.add_frame('stone', image(), start, 'front', capture_id='current')
    first = store.publish('stone', frame, '只有一个人站在镜头前。', model='vision')
    speaker = SpeakerEvidence('mic', 'maybe', '候选名字', 'provisional', 'context_score_override')
    line = SceneUtterance('此处叫波纹廊。', speaker, 0, 650, input_id='location-answer',
                          recorded_start_at_ms=start*1000, recorded_end_at_ms=start*1000+650)
    env = SimpleNamespace(current_utterances=[line], session_id='s', visual_snapshot_id=first['id'],
        visual_field_anchor=frame, visual_context_fixed=True, delivery_context='')
    prior = SimpleNamespace(recent=lambda *a, **kw: [{'who':'匠石','text':'这里叫什么名字？','basis':'已播','at':start*1000-200}])
    response = SimpleNamespace(response_plan=SimpleNamespace(verbal_text=lambda:'好的。'))
    service = VisionService(store, store.config)
    try:
        assert service.complete_spoken_place('stone', first, env, response, lambda:prior)
        assert store.snapshot(first['id'], 'stone')['environment_experience']['references'][0]['feature_source'] == 'pending'
        next_frame = store.add_frame('stone', image('blue'), start+1, 'front', capture_id='current')
        changed = relation != 'same'
        seen = store.publish('stone', next_frame, '入口有蓝色镶嵌波纹标志。', model='vision',
                             change_degree={'same':'low','new':'high','uncertain':'unknown'}[relation],
                             field={'scene_relation':relation})
        service.complete_spoken_place('stone', first, env, response, lambda:prior)
        with store.db() as c:
            assert [tuple(r) for r in c.execute('select place,feature,frame,feature_snapshot,speaker_label from place_facts')] == [
                ('波纹廊', '' if changed else '入口有蓝色镶嵌波纹标志', frame, first['id'] if changed else seen['id'], '')]
    finally:
        service.close()


@pytest.mark.parametrize('optical_cut', [False,True])
@pytest.mark.parametrize('name_at', [0,1])
def test_named_walk_learns_views_on_either_side_of_the_answer(store, name_at, optical_cut):
    from jshi.vision import VisionStore
    from jshi.vision.scene import current_place_id

    at = time()-170
    subject = 'stone'
    views = [
        ('门框上嵌有琥珀色放射花窗', 'red', 'door','window'),
        ('内侧通道尽头嵌着蓝色波纹标志', 'blue', 'bookshelf','desk'),
        ('外侧平台正中有多层铜制天象仪', 'green', 'sink','oven'),
    ]

    def see(db, capture, when, index, *, relation=None, previous=''):
        if not db.capture_matches(subject,capture):
            db.set_capture(subject,capture)
        text, color, left, right = views[index]
        detected = [{'class':left,'box':[0,0,.25,.75]},{'class':right,'box':[.70,0,1,.75]}]
        frame = db.add_frame(subject,image(color),at+when,'front',capture_id=capture)
        field = {'scene_relation':relation,'previous_frame':previous}
        if optical_cut:
            field['place_relation'] = {'same':'same','new':'changed'}.get(relation,'unknown')
            if relation=='same':
                field['scene_relation'] = 'new'
        return db.publish(subject,frame,text,detections=detected,model='vision',
                          change_degree='high' if field['scene_relation']=='new' else 'low',field=field)

    last = ''
    second_at = 130 if name_at else 1
    for n in range(2):
        observed_at = second_at*n
        if n and name_at==1:
            middle = store.add_frame(subject,image('yellow'),at+65,'front',capture_id='visit')
            store.publish(subject,middle,'镜头边缘有人。',model='vision',change_degree='low',
                          field={'scene_relation':'same','previous_frame':last})
            last = middle
        seen = see(store,'visit',observed_at,n,relation='same' if last else None,previous=last)
        last = seen['frame']
        if n==name_at:
            anchor = last
            assert store.record_place(subject,anchor,'程禾的家',views[n][0],'这在我家呀','said',
                seen['detections'],speaker_label='程禾',feature_snapshot=seen['id'],anchor=anchor,
                speech_window=(at+observed_at,at+observed_at+.25))
    uncertain = see(store,'visit',second_at+1,2,relation='uncertain',previous=last)
    after_cut = see(store,'visit',second_at+2,2,relation='same',previous=uncertain['frame'])
    with store.db() as c:
        learned = {r[0] for r in c.execute('select feature from place_view_features')}
        assert learned == {views[1-name_at][0]}
    from jshi.voice.scene_material import place_clue
    returned = see(store,'visit',second_at+3,1-name_at,relation='new',previous=after_cut['frame'])
    text, sources = place_clue(returned)
    assert returned['environment_experience']['status']=='candidate'
    assert '地点可能是程禾的家，待核实' in text and '这在我家呀' in text
    assert 'said' in sources and len(sources)==2
    store.set_capture(subject,'')
    reopened = VisionStore(store.root,store.config)
    found = see(reopened,'return',second_at+9,1-name_at)
    match = found['environment_experience']
    assert match['place']=='程禾的家' and match['status']=='candidate'
    assert match['references'][0]['observation']=='这在我家呀'
    assert match['references'][0]['feature']==views[1-name_at][0]
    assert match['references'][0]['feature_captured']==at+second_at*(1-name_at)
    assert not current_place_id(found)
    other = see(reopened,'third',second_at+12,2)['environment_experience']
    assert other['status']=='unknown'


def test_area_clues_exclude_people_before_selecting_a_landmark():
    from jshi.vision.scene import visual_details
    assert visual_details('男性面部仅见左侧轮廓。灰色衣领边缘有白色走线。门旁有三层弧形镂空花窗。')==[
        '门旁有三层弧形镂空花窗']
    replay = ('当前画面为一个近距离室内视角。占据了画面的主要部分。他留着黑色短发。眼神平静，嘴角微微下垂。'
              '右后方墙面上贴着一张红底黄字的竖幅装饰（依稀可见“财神”或类似字样）。；变化：此前入口有波纹。')
    assert visual_details(replay)==['右后方墙面上贴着一张红底黄字的竖幅装饰']


def test_spatial_observation_reads_current_camera_evidence_and_separates_identity(store):
    from jshi.vision.scene import spatial_observation
    from jshi.vision import VisionService
    from jshi.vision.model import VisionModel

    at = time()-3
    store.set_capture('stone','camera')
    f = store.add_frame('stone',image(),at,'front',capture_id='camera')
    recorded = '背景右上方有一个醒目的红色半球形物体（疑似吊灯），右下方墙面贴有黄色海报。眼神看向左上方。'
    older = store.publish('stone',f,recorded,model='vision',field={'scene_account':'上次来过某人的家。'})
    assert spatial_observation(older)=='背景右上方有一个醒目的红色半球形物体；右下方墙面贴有黄色海报'
    for overridden in ({'reason':'recall_image'},{'model':'local'},{'described_at':at-1},
                       {'envelope':{'source':'photo'}},{'description_frame':'earlier'}):
        assert not spatial_observation({**older,**overridden})
    text = '近处是折线形的混凝土顶面。'
    model = VisionModel(store.config)
    model.observe_group = lambda *a,**kw: {'description':'视野集中在交谈者身上。','spatial_observation':text,
        'scene_relation':'same','change_degree':'low','change_reason':'顶面与上次相符。'}
    service = VisionService(store,store.config,model)
    try:
        new = store.add_frame('stone',image('blue'),at+1,'front',capture_id='camera')
        live = service._observe_and_publish('stone',new,[],('stone','front'),'periodic_refresh')
        assert live['field']['spatial_observation']==text
        assert spatial_observation(store.snapshot(live['id'],'stone'))==text.rstrip('。')
        assert not spatial_observation({**older,'field':{'spatial_observation':''}})
        assert spatial_observation({**older,'field':{'spatial_observation':'这里是我家。'}})==spatial_observation(older)
        real = '人物位于画面中央偏下，头部及肩部可见。红色吊灯位于人物右后方高处，靠近天花板边缘。'
        assert spatial_observation({**older,'field':{'spatial_observation':real}})=='红色吊灯位于人物右后方高处，靠近天花板边缘'
        framing = '仰视角度。背对观察者。占据大部分视野。'
        assert spatial_observation({**older,'description':framing,'field':{'spatial_observation':framing}})==''
        orphan = '头部及肩部可见，靠近天花板边缘。'
        assert spatial_observation({**older,'field':{'spatial_observation':orphan}})==spatial_observation(older)
    finally:
        service.close()


def test_looking_around_keeps_one_place_but_only_linked_views_are_learned(store):
    from jshi.vision.observed_places import scene_at
    from jshi.vision.store import VisionStore

    at = time()-30
    store.set_capture('stone','walk')
    def view(index, description, relation, place, comparison=''):
        frame = store.add_frame('stone',image(),at+index,'front',capture_id='walk')
        store.publish('stone',frame,description,model='vision',
            change_degree='high' if relation=='new' else 'low',
            field={'scene_relation':relation,'place_relation':place,'previous_frame':comparison,
                   'spatial_observation':description})
        return frame
    first = view(0,'红灯挂在门框上方。','uncertain','unknown')
    tv = view(2,'电视下方摆着木柜。','new','same',first)
    blurred = view(4,'视野受限，只见局部白色墙面。','new','unknown',tv)
    restored = view(6,'木柜右侧摆着音箱。','same','same',tv)
    store = VisionStore(store.root,store.config)
    with store.db() as c:
        place = scene_at(c,'stone',first)
        assert all(scene_at(c,'stone',f)==place for f in (tv,blurred,restored))
        assert scene_at(c,'stone',blurred,witness=True)!=scene_at(c,'stone',tv,witness=True)
        assert scene_at(c,'stone',restored,witness=True)==scene_at(c,'stone',tv,witness=True)
        retained = [r[0] for r in c.execute('select description from witnessed_place_views')]
        assert any('红灯' in d for d in retained) and any('电视' in d for d in retained)
        assert all('白色墙面' not in d for d in retained)
    next_place = view(8,'出口前方是路口。','new','changed',restored)
    assert store.live_spatial_scope('stone',restored,'walk') is None
    assert store.live_spatial_scope('stone',next_place,'walk') != place


def test_home_report_with_recall_aside_is_recorded_and_inspectable(process):
    from jshi.app.experience_panel import inspect
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.subject.situation import remember_place_statement
    from jshi.voice.dialogue import dialogue_state
    from jshi.vision.scene import place_answer
    from jshi.situation import SPATIAL_SCOPE

    dialogue = dialogue_state(process)
    now = time()*1000
    dialogue.state['inputs'].append({'subject':'stone', 'session':'visit','id':'where',
        'who':'程禾','at':now-30000,'text':'我们现在在哪里？'})
    dialogue.state['replies'].append({'subject':'stone','session':'visit','reply_id':'reply',
        'texts':['我说不上来具体在哪儿。','我先不猜了。'], 'played':[0,1], 'state':'completed',
        'at':now-20000,'played_at':{'0':now-18000,'1':now-16000}})
    who = SpeakerEvidence('track','p','程禾','recognized','voiceprint_match')
    text = '这是我家呀，我之前好像跟你说过吧？'
    line = SceneUtterance(text, who, 0, 2000, input_id='naming',
        recorded_start_at_ms=now-2000, recorded_end_at_ms=now)
    for _ in range(2):
        remember_place_statement(process,'stone','visit',line,anchor='',snapshot_id='',dialogue=lambda:dialogue)
    snapshot = process.situation.current('stone','visit')
    place = snapshot['fields'][SPATIAL_SCOPE]['support']['place_id']
    records = process.situation.history('stone',place_id=place)
    assert len(records) == 1 and records[0]['source_id'] == line.input_id
    assert process.situation.pending_place_confirmation('stone') == (place,records[0]['revision'])
    panel = inspect(process,'stone','visit','')
    assert panel['current'] == place and panel['place_review']['pending']
    assert panel['environment'][0][0] == '地点命名依据' and text in panel['environment'][0][1][0]
    assert not place_answer('这是我家呀，不对，我是说照片里。')
    assert not place_answer('这是我家吗，我之前好像跟你说过吧？')


def test_place_comparison_requires_named_witness_in_same_capture_and_time(store, monkeypatch):
    from jshi.vision import observed_places

    start = time()
    store.set_capture('stone','walk')
    def frame(offset):
        return store.add_frame('stone', image(), start+offset, 'front', capture_id='walk')
    old = frame(-store.config.recent_scene_seconds-1)
    other = frame(-3)
    prior = frame(-2)
    anchor = frame(0)
    later = frame(1)
    # Isolate the spatial boundary detector; use real capture, naming and timing records.
    scope = ('stream', 1)
    def witnessed(db, subject, key, *, witness=False):
        assert witness
        return ('stream', 2) if key == other else scope
    monkeypatch.setattr(observed_places, 'scene_at', witnessed)
    with store.db() as db:
        observed_places.link_name(db, 'stone', anchor, 'home')
    select = store.preceding_place_frame
    assert select('stone',anchor,'walk','home',[old,other,later,prior]) == prior
    assert not select('stone',anchor,'walk','home',[old,other,later])
    assert not select('stone',anchor,'walk','shop',[prior])
    assert not select('stone',anchor,'new-camera','home',[prior])
