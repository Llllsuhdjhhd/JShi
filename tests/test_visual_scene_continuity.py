from time import time
from types import SimpleNamespace

from jshi.vision.scene import participant_context, scene_history, scene_materials
from tests.test_vision import image, store
from tests.test_voice import envelope, process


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


def test_live_room_question_can_retain_photo_without_a_comparison(store, process):
    now = time() - 2
    store.set_capture('stone', 'phone')
    frame = store.add_frame('stone', image(), now, 'phone-camera', capture_id='phone')
    seen = store.publish('stone', frame, '白墙和圆吸顶灯', reason='periodic_refresh')
    process.vision = SimpleNamespace(config=store.config, store=store)
    e, ids = envelope(process, '下次看到这个环境还能记起来吗？')
    process.experience('stone', e.text, envelope=e, resolved_speaker=ids.candidate(e.speaker),
                       visual_snapshot=seen)
    req = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
    assert '照片候选暂存' in req.transport_context
    assert store.memory_view('stone',frame)
    second = store.add_frame('stone',image('blue'),now+1,'phone-camera',capture_id='phone')
    shot = store.publish('stone',second,'同一房间',reason='periodic_refresh')
    assert not store.bind('stone','next',shot['id'],scene_candidate=True)
