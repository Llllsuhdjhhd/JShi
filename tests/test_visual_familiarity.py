from io import BytesIO
from time import time
from types import SimpleNamespace
import asyncio
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from jshi.vision.jev_field import jev_field
from jshi.vision.scene import current_place_id
from jshi.vision.store import VisionStore
from tests.test_vision import image, store
from tests.test_voice import FakeCloud, envelope, process


ARCH = '拱门上方镶着三块蓝色玻璃'
RAIL = '入口左侧装有锯齿形黑色铁格栅'
VIEW = ARCH + '。' + RAIL + '。一个人站在镜头前。'
LAYOUT = [{'class':'door','box':[0,0,.2,1]}, {'class':'desk','box':[.6,.5,1,1]}]


def see(store, capture, at, description=VIEW, *, layout=LAYOUT, source='front',
        subject='stone', model='vision', reason='periodic_refresh', data=None, described_at=None):
    store.set_capture(subject, capture)
    frame = store.add_frame(subject, data or image(), at, source, capture_id=capture)
    return store.publish(subject, frame, description, model=model, reason=reason,
                         detections=layout, described_at=described_at)


def split_colors(reverse=False, *, flat_sides=False):
    picture = Image.new('RGB', (160,120), 'black' if reverse else 'white')
    rectangle = (0,0,80,120) if flat_sides else (0,0,160,60)
    ImageDraw.Draw(picture).rectangle(rectangle, fill='white' if reverse else 'black')
    data = BytesIO()
    picture.save(data, 'PNG')
    return data.getvalue()


def test_revisit_recognizes_unnamed_surroundings_without_identifying_the_location_or_person(store, process):
    at = time()-10
    old = see(store, 'before', at, data=split_colors())
    assert 'familiarity' not in old['environment_experience']
    reopened = VisionStore(store.root,store.config)
    seen = see(reopened, 'now', at+5, data=split_colors())
    info = seen['environment_experience']
    assert info['status'] == 'unknown' and not current_place_id(seen) and not info['references']
    note = info['familiarity']
    assert ARCH in note and '相对位置' in note and '同一地点待核实' in note
    assert '一个人' not in note and old['id'] not in note
    assert reopened.snapshot(seen['id'],'stone')['environment_experience'] == info
    vision = SimpleNamespace(config=reopened.config, store=reopened)
    field, parts = jev_field(vision,'stone',seen['frame'])
    assert not parts and field['场内代表图'][0]['空间熟悉感'] == note
    process.vision = vision
    entry, ids = envelope(process,'这里是哪里？')
    process.experience('stone',entry.text,envelope=entry,resolved_speaker=ids.candidate(entry.speaker),
                       visual_snapshot=seen,defer_write=True)
    request = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
    from jshi.models.prompt import build_user
    assert build_user(request).count(note) == 1
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope_sources import initiative_envelope
    async def scene_review():
        conversation = VoiceConversation(process,'stone',FakeCloud(),AsyncMock())
        try:
            signal = initiative_envelope(conversation.session_id, 'stone', contact=SimpleNamespace(snapshot=seen['id']),
                                         wake_context='',delivery_context='')
            material, *_ = await conversation._scene_material(signal,vision,seen)
            assert material['地点经验']['空间熟悉感'] == note
            assert str(material).count(note) == 1
        finally:
            await conversation.close()
    asyncio.run(scene_review())
    with reopened.db() as c:
        assert c.execute('select count(*) from place_facts').fetchone()[0] == 0


def test_continuous_layout_match_only_limits_visual_evidence_in_both_requests(store, process):
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models.prompt import build_user

    seen = see(store, 'walk', time()-2, data=split_colors())
    assert seen['environment_experience']['status'] == 'unknown'
    seen['witnessed_place'] = 'unlabelled-visit'
    vision = process.vision = SimpleNamespace(config=store.config, store=store)
    entry, ids = envelope(process, '你还记得我家这个房间吗？')
    process.experience('stone', entry.text, envelope=entry, resolved_speaker=ids.candidate(entry.speaker),
                       visual_snapshot=seen, defer_write=True)
    request = next(r for r in process.cognition.requests if r.purpose == 'subject_activity')
    prompt = build_user(request)
    assert '地名称呼尚待了解' not in prompt
    assert '单凭画面未能核定地点' in request.current_place_note
    assert prompt.count('已连续观察到这处布局') == 1
    assert '人在哪、哪间房和家在哪' in request.current_place_note
    assert '镜头所见不等于人所在' in request.current_place_note
    assert prompt.count('不逐级追问住址') == 1 and '改天再说就停止追问' in prompt
    assert 'unlabelled-visit' not in prompt

    async def scene_review():
        conversation = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
        try:
            signal = initiative_envelope(conversation.session_id, 'stone', contact=SimpleNamespace(snapshot=seen['id']),
                                         wake_context='', delivery_context='')
            material, *_ = await conversation._scene_material(signal, vision, seen)
            status = material['地点经验']['适用状态']
            assert '单凭画面未能核定地点' in status and status in request.current_place_note
        finally:
            await conversation.close()
    asyncio.run(scene_review())


@pytest.mark.parametrize('case', ['prior_photo','current_photo','prior_recall','current_local','same_capture',
                                  'other_subject','stale_description','person_only','other_layout'])
def test_revisit_requires_independent_current_and_earlier_spatial_evidence(store, case):
    at = time()-10
    description = '男性面部仅见侧面轮廓。头发上别着蓝色蝴蝶形发卡。' if case == 'person_only' else VIEW
    see(store, 'before', at, description, data=split_colors(), source='photo' if case=='prior_photo' else 'front',
        subject='other' if case=='other_subject' else 'stone', reason='recall_image' if case=='prior_recall' else 'refresh')
    other = [{'class':'sink','box':[.7,.3,1,.8]}, {'class':'oven','box':[0,.3,.3,.9]}]
    current = see(store,'before' if case=='same_capture' else 'now',at+1,description,data=split_colors(),
                  layout=other if case=='other_layout' else LAYOUT, source='photo' if case=='current_photo' else 'front',
                  model='local' if case=='current_local' else 'vision', described_at=at if case=='stale_description' else None)
    assert 'familiarity' not in current['environment_experience']


@pytest.mark.parametrize('case', ['same_wall_color','different_pattern','color_only_between_sides'])
def test_matching_furniture_and_text_in_different_rooms_need_distinguishable_periphery(store, case):
    at = time()-10
    old = {'same_wall_color':image('ivory'), 'different_pattern':split_colors(),
           'color_only_between_sides':split_colors(flat_sides=True)}[case]
    current = split_colors(True) if case == 'different_pattern' else old
    description = '窗旁的细框木桌位于右侧。背景里有镶白砖的拱门。'
    see(store,'before',at,description,data=old)
    shot = see(store,'now',at+1,description,data=current)
    assert 'familiarity' not in shot['environment_experience']


def test_repeated_view_label_and_body_posture_do_not_add_environmental_landmarks(store):
    at = time()-10
    description = '近景观察。头部略微后仰。目光直视镜头。背景可见米色天花板与暖色调光源。'
    data = split_colors()
    see(store,'before',at,description,layout=[],data=data)
    shot = see(store,'now',at+1,description,layout=[],data=data)
    assert 'familiarity' not in shot['environment_experience']


@pytest.mark.parametrize('other_rows', [47,48])
def test_anonymous_revisit_only_compares_the_most_recent_48_available_observations(store, other_rows):
    at = time()-100
    data = split_colors()
    see(store,'before',at,data=data)
    for i in range(other_rows):
        frame = store.add_frame('stone',data,at+i+1,'front',capture_id='before')
        store.publish('stone',frame,'只看见一位穿上衣的男子。',model='vision')
    found = see(store,'now',at+60,data=data)['environment_experience']
    assert bool(found.get('familiarity')) == (other_rows == 47)


@pytest.mark.parametrize('case', ['matched','different_pixels','one_clause','plain_pixels','repeated_clause'])
def test_without_a_detector_two_independent_details_and_similar_periphery_are_required(store, case):
    at = time()-10
    description = {'one_clause':ARCH, 'repeated_clause':ARCH+'。'+ARCH}.get(case,VIEW)
    data = image() if case=='plain_pixels' else split_colors()
    see(store,'before',at,description,layout=[],data=data)
    current = see(store,'now',at+1,description,layout=[],data=split_colors(True) if case=='different_pixels' else data)
    note = current['environment_experience'].get('familiarity','')
    assert bool(note) == (case=='matched')
    if note:
        assert '画面两侧' in note and ARCH in note


def test_continuous_unnamed_place_becomes_retrievable_then_recalled_on_a_new_visit(store,process):
    from jshi.app.visual_arrival import VisualArrival
    from jshi.vision.scene import spatial_observation
    from jshi.models.prompt import build_user

    start = time()-180
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='walk',accepting=True))
    process.vision = SimpleNamespace(store=store,config=store.config)
    conversation = SimpleNamespace(session_id='conversation')
    arrival = VisualArrival(process,'stone',process.vision,captures,conversation=lambda:conversation,
                            busy=lambda:False,text_wakes=None)
    def look(at, text, previous=None):
        frame = store.add_frame('stone',split_colors(),at,'front',capture_id='walk')
        field = {'scene_relation':'same','previous_frame':previous} if previous else {}
        observed = store.publish('stone',frame,text,model='vision',detections=LAYOUT,field=field)
        arrival._record_space(observed,captures.active,conversation.session_id,spatial_observation(observed),'')
        return observed

    store.set_capture('stone','walk')
    first = look(start,VIEW)
    assert not first['witnessed_place']
    second = look(start+5,VIEW,first['frame'])
    key = current_place_id(second)
    assert key and ARCH in process.reflection_memory.situation_experiences('stone','place',key)[0]['content']
    layout = '右侧墙面贴有一张绘着红色葫芦的黄色海报'
    later = look(start+14,layout,second['frame'])
    assert current_place_id(later)==key
    items = process.reflection_memory.situation_experiences('stone','place',key)
    assert len(items)==1 and all(text in items[0]['content'] for text in (ARCH,layout))
    assert '一个人' not in items[0]['content']
    with store.db() as c:
        c.execute('delete from snapshots where subject=?',('stone',))
        assert c.execute('select count(*) from witnessed_place_views').fetchone()[0] == 2

    store = VisionStore(store.root,store.config)
    process.vision.store = store
    seen = see(store,'revisit',start+150,data=split_colors())
    assert not current_place_id(seen)
    assert seen['previous_place_candidate']==key
    entry, ids = envelope(process,'以前来过这里吗？')
    process.experience('stone',entry.text,envelope=entry,resolved_speaker=ids.candidate(entry.speaker),
                       visual_snapshot=seen,defer_write=True)
    request = next(r for r in reversed(process.cognition.requests) if r.purpose=='subject_activity')
    words = build_user(request)
    assert '画面相似的旧地点，供核对' in words and layout in words and key not in words


def test_different_places_with_equally_matching_landmarks_stay_candidates_without_an_identity(store):
    start = time()-80
    for index, capture in enumerate(('first', 'second')):
        at = start+15*index
        first = see(store,capture,at,data=split_colors())
        frame = store.add_frame('stone',split_colors(),at+4,'front',capture_id=capture)
        observed = store.publish('stone',frame,VIEW,LAYOUT,model='vision',
            field={'scene_relation':'same','previous_frame':first['frame']})
        store.record_place('stone',frame,'展厅'+str(index),'蓝色玻璃','现场注明的独立场地',capture+'-name')
        assert observed['witnessed_place']
    third = see(store,'other-visit',start+42,data=split_colors())
    assert not third.get('previous_place_candidate') and not current_place_id(third)
