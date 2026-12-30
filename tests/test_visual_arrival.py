"""Visual arrival follows the owner of a live capture; historical observations can reach text."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aiohttp.test_utils import TestClient, TestServer

from jshi.app.visual_arrival import VisualArrival
from jshi.vision.contact import visual_cue
from jshi.app.voice import VoiceConversation, create_app
from jshi.vision import VisionService
from jshi.vision import web as vision_web
from jshi.voice.config import VoiceConfig
from tests.test_vision import Detector, Model, desktop_capture, image, store
from tests.test_voice import FakeCloud, process
from tests.test_voice_transport import Local


def test_brief_and_quiet_views_write_current_interaction_in_capture_time_order(tmp_path, store, desktop_capture):
    from time import time
    from jshi.situation import SituationStore
    from jshi.vision.model import VisionModel
    from jshi.vision.scene import interaction_observation
    proc = SimpleNamespace(situation=SituationStore(tmp_path/'subject.db'))
    (tmp_path/'deployment.toml').write_text('camera_relation = "绑定镜头是桌边的匠石观察位置。"')
    service = VisionService(store, store.config, VisionModel(store.config, data_dir=tmp_path))
    events = []
    service.on_update = events.append
    conversation = SimpleNamespace(session_id='visit')
    arrival = VisualArrival(proc, 'stone', service, desktop_capture,
        conversation=lambda:conversation, busy=lambda:False, text_wakes=None)
    at = time()-8
    def frame(n, color):
        return store.add_frame('stone', image(color), at+n, 'camera', capture_id='test-desktop')
    def quiet(event):
        asyncio.run(arrival.deliver(event, {'observation_only':True}))
    def current():
        return proc.situation.current('stone','visit')['fields']['最近看见的交往']
    try:
        first = frame(1, 'blue')
        service._brief_contact('stone', first, '桌边的人把图纸转给身旁的人。')
        brief, = events
        quiet(brief)
        initial = current()
        assert initial['evidence'] == [brief['id'], first] and initial['occurred_at'] == at+1
        assert initial['support']['reason'] == '绑定镜头是桌边的匠石观察位置。'
        assert '身旁的人' in initial['value'] and initial['support']['person_ids'] == []
        assert '所处空间' not in proc.situation.current('stone','visit')['fields']

        look = '图纸旁的人抬眼看着匠石。'
        second = frame(2, 'green')
        detail = store.publish('stone', second, '两人站在图纸旁。', model='vision', reason='periodic_refresh',
            field={'contact':look, 'spatial_observation':'', 'next_check':'他们认识吗？'})
        quiet(detail)
        assert current()['value'].endswith(look) and '认识吗' not in current()['value']
        third = frame(3, 'red')
        service._brief_contact('stone', third, look)
        quiet(events[-1])
        assert current()['occurred_at'] == at+3 and third in current()['evidence']
        late = store.publish('stone', second, '镜头旁的人已经转身。', model='vision', reason='periodic_refresh',
            make_current=False, field={'contact':'镜头旁的人已经转身。', 'spatial_observation':''})
        quiet(late)
        assert current()['source_id'] == events[-1]['id']
        previous = proc.situation.current('stone','visit')['revision']
        for event in ({**detail,'described_at':at}, {**detail,'description_frame':first},
                      {**detail,'reason':'recall_image'}, {**detail,'envelope':{'source':'photo'}},
                      {**detail,'field':{'next_check':'他们认识吗？','initiative':'询问'}}):
            assert interaction_observation(event) == ''
            quiet(event)
        quiet(events[-1])
        assert proc.situation.current('stone','visit')['revision'] == previous
        service._brief_contact('stone', third, '桌边的人收起图纸。')
        undelivered = events[-1]
        store.set_capture('stone','different-visit')
        conversation.session_id = 'different-visit'
        quiet(undelivered)
        assert proc.situation.current('stone','different-visit')['revision'] == previous
    finally:
        service.close()


@pytest.mark.parametrize('status', ['reported', 'consistent', 'candidate'])
def test_known_features_carry_only_independent_visual_sources_on_spatial_field(
        tmp_path, store, desktop_capture, status):
    from time import time
    from jshi.situation import SituationStore, SPATIAL_SCOPE
    proc = SimpleNamespace(situation=SituationStore(tmp_path/'subject.db'))
    proc.situation.propose = Mock(wraps=proc.situation.propose)
    arrival = VisualArrival(proc, 'stone', SimpleNamespace(store=store), desktop_capture,
        conversation=lambda:SimpleNamespace(session_id='visit'), busy=lambda:False, text_wakes=None)
    frame = store.add_frame('stone', image(), time(), 'camera', capture_id='test-desktop')
    event = store.publish('stone',frame,'窗前是长桌。', reason='periodic_refresh', model='vision',
        field={'spatial_observation':'窗前是长桌','contact':'窗边的人在交换图纸。'})
    refs = [dict(feature=f,feature_source=kind,visual_source=source) for f,kind,source in (
        ('系着蓝绳的门','visual','historical-a'), ('系着蓝绳的门','visual','historical-copy'),
        ('听说有门铃','speech','speech-a'), ('虚源','visual',''), ('新画面','visual',event['id']),
        ('以前有一张地图','visual','historical-b'), ('陶制门牌','visual','historical-c'),
        ('石制吊灯','visual','historical-d'))]
    event.update(environment_experience={'status':status,'place':'展馆','references':refs}, place_scope_id='gallery')
    asyncio.run(arrival.deliver(event,{'observation_only':True}))
    sent = proc.situation.propose.call_args.kwargs
    sources = sent['field_sources']
    expected = ([{'text':'系着蓝绳的门','source':'historical-a'}, {'text':'以前有一张地图','source':'historical-b'},
                 {'text':'陶制门牌','source':'historical-c'}] if status != 'candidate' else [])
    assert sources[SPATIAL_SCOPE]['known_features'] == expected
    assert sent['changes'][SPATIAL_SCOPE] == '窗前是长桌'
    assert 'known_features' not in sources['最近看见的交往']
    relation = proc.situation.current('stone','visit')['fields']['最近看见的交往']
    assert relation['evidence'] == [event['id'],frame] and not relation['support']['place_id']


@pytest.mark.parametrize('status', ['consistent','candidate'])
def test_identified_place_can_enter_a_quiet_field_without_a_new_layout_description(
        tmp_path, store, desktop_capture, status):
    from time import time
    from jshi.situation import SituationStore, SPATIAL_SCOPE
    proc = SimpleNamespace(situation=SituationStore(tmp_path/'situation.db'))
    arrival = VisualArrival(proc,'stone',SimpleNamespace(store=store),desktop_capture,
        conversation=lambda:SimpleNamespace(session_id='visit'),busy=lambda:False,text_wakes=None)
    frame = store.add_frame('stone', image(), time(), 'camera', capture_id='test-desktop')
    event = store.publish('stone',frame,'只看到近处的人。', reason='periodic_refresh',model='vision',
        field={'spatial_observation':''})
    event.update(place_scope_id='gallery', environment_experience={'status':status,'place':'展馆',
        'references':[{'feature':'走廊有壁画','feature_source':'visual','visual_source':'earlier'}]})
    asyncio.run(arrival.deliver(event, {'observation_only':True}))
    rows = proc.situation.display('stone','visit')['fields']
    if status == 'candidate':
        assert not rows
    else:
        assert rows[0]['name'] == SPATIAL_SCOPE and '此处的既有经验：走廊有壁画' in rows[0]['value']
        assert '最近已归入此处的取景' not in rows[0]['value']
        assert proc.situation.witnessed_place('stone','gallery') is None


def test_independent_live_views_build_unnamed_space_then_accept_a_name(tmp_path, store, desktop_capture):
    from time import time
    from jshi.situation import SituationStore, SPATIAL_SCOPE
    from jshi.voice.situation import Evidence, read
    proc = SimpleNamespace(situation=SituationStore(tmp_path/'subject.db'))
    conversation = SimpleNamespace(session_id='visit', pending_visual_question=None)
    arrival = VisualArrival(proc, 'stone', SimpleNamespace(store=store), desktop_capture,
        conversation=lambda:conversation, busy=lambda:False, text_wakes=None)
    at = time()-10
    def view(n, text, color, degree, previous='', **field):
        frame = store.add_frame('stone', image(color), at+n, 'camera', capture_id='test-desktop')
        result = store.publish('stone', frame, text, reason='periodic_refresh', model='vision',
            change_degree=degree, field={'spatial_observation':text,
                **({'previous_frame':previous, 'scene_relation':'same'} if previous else {}), **field})
        asyncio.run(arrival.deliver(result, {'observation_only':True}))
        return result
    def current():
        return proc.situation.current('stone','visit')['fields'][SPATIAL_SCOPE]
    first = view(1,'右边挂着红色吊灯','red','low')
    assert '红色吊灯' in current()['value'] and 'LUX' not in current()['value']
    next_view = view(2,'右墙下方贴着黄色挂饰','green','low', previous=first['frame'])
    field = current()
    assert '红色吊灯' in field['value'] and '黄色挂饰' in field['value']
    assert '环境参照能对上' in field['value']
    reading = read(proc,'stone','visit',{'I1':Evidence('utterance', at+3)})
    result = reading.apply('quick_speech',{'refs':['I1'],'changes':[
        {'field':SPATIAL_SCOPE,'text':'LUX 说这里是自己的家。','refs':['I1'],'scope':'live'}]})
    assert result['applied_fields']==[SPATIAL_SCOPE]
    assert {'utterance',first['id'],next_view['id']} <= set(current()['evidence'])
    view(4,'窗边有书架','blue','low')
    shown = proc.situation.display('stone','visit')['fields'][0]['value']
    assert all(part in shown for part in ('LUX','红色吊灯','黄色挂饰','书架'))
    unknown = view(5,'窗边可见半块招牌','yellow','high',previous=next_view['frame'],
                   scene_relation='new',place_relation='unknown')
    assert 'LUX' in current()['value'] and '招牌' not in current()['value']
    view(6,'街道两边是店铺，门槛已经在身后','purple','high',previous=unknown['frame'],
         scene_relation='new',place_relation='changed',arrival_kind='穿过空间边界',arrival_detail='跨过临街的门槛到了人行道')
    assert '店铺' in current()['value'] and 'LUX' not in current()['value']
    asyncio.run(arrival.deliver(next_view, {'observation_only':True}))
    assert '店铺' in current()['value'] and '黄色挂饰' not in current()['value']
    assert '此前经过' in proc.situation.display('stone','visit')['fields'][0]['value']


def test_frame_handoff_through_voice_capture_and_text_page(process, store, monkeypatch):
    vision = process.vision = VisionService(store, store.config, Model(), Detector())
    install = vision_web.install_vision
    enqueue = VoiceConversation.enqueue_turn
    queued = []
    delivered = asyncio.Queue()

    def observe_install(app, process, subject, deliver, *, captures, record_presence=None, send_gaze=None):
        async def observed(environment, decision):
            await deliver(environment, decision)
            delivered.put_nowait(environment)
        return install(app, process, subject, observed, captures=captures, record_presence=record_presence,
                       send_gaze=send_gaze)

    def observe_enqueue(conversation, envelope):
        queued.append(envelope)
        return enqueue(conversation, envelope)

    monkeypatch.setattr(vision_web, 'install_vision', observe_install)
    monkeypatch.setattr(VoiceConversation, 'enqueue_turn', observe_enqueue)

    async def run():
        app = create_app(process, 'stone', VoiceConfig(''), local=Local(), local_tts=FakeCloud())
        async with TestClient(TestServer(app)) as client:
            origin = {'Origin': str(client.make_url('/')).rstrip('/')}

            async def upload(token=''):
                return await client.post('/api/vision/frame', data=image(),
                                         headers={**origin, 'X-Device-Stream': token})

            assert (await upload()).status == 409
            async with client.ws_connect('/voice', headers=origin) as ws:
                ready = await ws.receive_json(timeout=4)
                assert (await upload(ready['stream'])).status == 202
                async with asyncio.timeout(4):
                    observed = await delivered.get()
                    while not observed.get('description') or observed.get('reason') in {'sample', 'local_detection'}:
                        observed = await delivered.get()
                envelope = queued[-1]
                assert envelope.source == 'visual_environment'
                assert envelope.visual_snapshot_id == observed['id']
                assert envelope.parts[1].reference == observed['frame']
                assert '客厅' in envelope.text
                await ws.send_json({'type': 'end'})
            async with asyncio.timeout(4):
                while (await (await client.get('/status')).json())['busy']:
                    await asyncio.sleep(.01)
            assert (await upload(ready['stream'])).status == 409

            async with client.ws_connect('/voice', headers=origin) as second:
                await second.receive_json(timeout=4)
                count = len(queued)
                vision.on_update(observed)
                async with asyncio.timeout(4):
                    while (await delivered.get()) is not observed:
                        pass
                assert len(queued) == count
                await second.send_json({'type': 'end'})
            async with asyncio.timeout(4):
                while (await (await client.get('/status')).json())['busy']:
                    await asyncio.sleep(.01)

            response = await client.post('/api/vision/interpret', headers=origin,
                                         json={'frame': observed['frame'], 'question': '客厅里有什么？'})
            assert response.status == 202
            async with asyncio.timeout(4):
                recall = await delivered.get()
                while recall.get('reason') != 'recall_image':
                    recall = await delivered.get()
            assert recall['frame'] == observed['frame'] and '历史照片重新解读' in recall['description']
            assert recall['description'] in process.pending_scene.render('stone')
            reply = await client.post('/initiative-results', json={'object_id':'lux-id'}, headers=origin)
            assert reply.status == 200
            assert process.cognition.requests[-1].cognition_mode == 'initiative'
            assert '有效视觉观察' in process.cognition.requests[-1].wake_context

    asyncio.run(run())


@pytest.mark.parametrize(('field', 'reason', 'degree', 'expected'), [
    ({'initiative':'招呼'}, 'initial', 'high', '招呼'),
    ({'contact':'无明确招呼'}, 'initial', 'high', '首次观察当前现场'),
    ({'contact':'无明确招呼'}, 'refresh', 'high', '现场出现变化'),
    ({'contact':'无明确招呼'}, 'refresh', 'medium', ''),
    ({'contact':'无明确招呼'}, 'refresh', 'low', ''),
    ({}, 'initial', 'high', ''),
])
def test_visual_cue_priority(field, reason, degree, expected):
    assert visual_cue({'field': field, 'reason': reason, 'change_degree': degree}) == expected


def test_open_evidence_requires_new_material_in_the_same_capture():
    from jshi.vision.contact import ContactContinuity
    continuity = ContactContinuity()
    def observe(at, detail, image_key, session='s', question=''):
        return continuity.observe(('stone', 'camera', session), at,
                                  interaction=detail, image=image_key, question=question)
    assert observe(1, '递卡片', 'image1') == '递卡片'
    assert not observe(3, '伸手递卡片', 'image1')
    assert not observe(4, '伸手递卡片', 'image2')
    assert observe(5, '展开卡片', 'image3') == '展开卡片'
    assert not observe(4, '较早的观察', 'image2')
    assert observe(6, '展开卡片', 'image3', session='new') == '展开卡片'
    assert '卡片上有字吗' in observe(7, '展开卡片', 'image4', session='new', question='卡片上有字吗？')


@pytest.mark.parametrize(('age', 'same_scope', 'background', 'wake'), [
    (3, True, True, True),
    (13, True, True, False),
    (3, False, False, False),
])
def test_followup_keeps_scope_and_original_capture_deadline(monkeypatch, age, same_scope, background, wake):
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: 100.)
    monkeypatch.setattr('jshi.app.visual_arrival.monotonic', lambda: 50.)
    stamp = 100 - age
    conversation = Mock()
    conversation.pending_visual_question = {'expires': 60., 'captured': stamp-1, 'scope': ('a', 1)}
    store = Mock()
    store.frame_is_live.return_value = True
    store._brief_scope.return_value = {'field_stream': 'a' if same_scope else 'b', 'start_seq': 1}
    process = Mock(sayhello=None)
    session = SimpleNamespace(accepting=True, capture_id='s')
    arrival = VisualArrival(process, 'stone', SimpleNamespace(store=store), SimpleNamespace(active=session),
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=Mock())
    asyncio.run(arrival.deliver({'id':'obs', 'frame':'frame', 'description':'新观察', 'captured':stamp}, {}))
    assert process.note_entry_background.called == background
    assert conversation.enqueue_turn.called != background
    assert conversation.wakeups.offer.called == wake
    if wake:
        assert conversation.wakeups.offer.call_args.kwargs == {
            'fingerprint':'frame', 'snapshot':'obs', 'ttl':12-age, 'scene_scope':('a', 1)}


@pytest.mark.parametrize(('interaction', 'category', 'question', 'expected'), [
    ('桌边的人把卡片摊开给旁边的人看。', '', '', '摊开给旁边的人看'),
    ('', '', '卡片上能看清字吗？', '卡片上能看清字吗'),
    ('有人看向镜头。', '看向镜头', '卡片上能看清字吗？', '有人看向镜头。'),
    ('有人看向镜头，另一个人从镜头边递进一张卡。', '看向镜头', '', '从镜头边递进一张卡'),
    ('有人看向镜头。', '看向镜头', '', '有人看向镜头。'),
    ('看向镜头', '看向镜头', '', '看向镜头'),
    ('看向镜头', None, '', '看向镜头'),
    ('', '', '', ''),
])
def test_open_observation_reaches_review_once_from_periodic_field(store, interaction, category, question, expected):
    from time import time
    from jshi.subject.wakeups import WakeQueue
    from jshi.vision.model import VisionModel

    capture = SimpleNamespace(accepting=True, capture_id='live')
    store.set_capture('stone', capture.capture_id)
    start = time() - 5
    prior = store.add_frame('stone', image(), start, 'camera', capture_id='live')
    store.publish('stone', prior, '桌上叠着卡片。', model='test')
    model = VisionModel(store.config, transport=Mock())
    model.observe_group = Mock(return_value={'reference_image':1,
        'description': '桌边的人摊开卡片。', 'scene_relation': 'same', 'change_degree': 'low',
        'change_reason': '桌面与之前相同，卡片已摊开。',
        'contact': interaction, 'contact_cue': category, 'next_check': question,
    })
    if category is None:
        model.observe_group.return_value.pop('contact_cue')
    service = VisionService(store, store.config, model)
    updates = []
    service.on_update = updates.append
    try:
        for i, color in enumerate(('blue', 'green'), start=1):
            frame = store.add_frame('stone', image(color), start + i, 'camera', capture_id='live')
            service._schedule_online('stone', frame, [], ('stone', 'camera'), 'periodic_refresh')
            service.model_executor.submit(lambda: None).result(timeout=3)
        assert model.observe_group.call_count == 2
        if not expected:
            assert not updates
            return
        event, = updates
        assert expected in event['field']['initiative']
        assert '多次' not in event['field']['initiative']
        repeated = store.prior_observation('stone', frame)
        assert not repeated['field']['initiative']

        model.observe_group.return_value.update(contact='隔壁桌的人举起一块白板。', contact_cue='', next_check='')
        new_frame = store.add_frame('stone', image('yellow'), start + 3, 'camera', capture_id='live')
        service._schedule_online('stone', new_frame, [], ('stone', 'camera'), 'periodic_refresh')
        service.model_executor.submit(lambda: None).result(timeout=3)
        _, new_event = updates
        conversation = Mock(pending_visual_question=None, wakeups=WakeQueue())
        arrival = VisualArrival(Mock(sayhello=None), 'stone', service, SimpleNamespace(active=capture),
                                conversation=lambda: conversation, busy=lambda: False, text_wakes=Mock())
        async def deliver():
            await arrival.deliver(event, {})
            signal = conversation.wakeups.pending_contact()
            assert signal and signal.snapshot == event['id'] and signal.scene_scope
            assert expected in signal.description
            await arrival.deliver(repeated, {})
            assert conversation.wakeups.pending_contact() is signal
            await arrival.deliver(new_event, {})
            newer = conversation.wakeups.pending_contact()
            assert newer.snapshot == new_event['id'] and '白板' in newer.description
            assert not conversation.wakeups.cover_contact(signal)
            assert conversation.wakeups.cover_contact(newer)
            await arrival.deliver(new_event, {})
            assert not conversation.wakeups.claim(allow_timer=False)
            conversation.enqueue_turn.assert_not_called()
        asyncio.run(deliver())
    finally:
        service.close()


def test_recalled_photo_with_a_cue_still_reaches_text_review():
    from jshi.subject.wakeups import WakeQueue
    wakes = WakeQueue()
    arrival = VisualArrival(Mock(sayhello=None), 'stone', SimpleNamespace(store=Mock()), SimpleNamespace(active=None),
                            conversation=lambda: None, busy=lambda: False, text_wakes=wakes)
    asyncio.run(arrival.deliver({
        'id':'recalled', 'frame':'old-photo', 'description':'旧照片里有人举起照片',
        'reason':'recall_image', 'captured':1., 'change_degree':'medium', 'field':{'contact':'举起照片'},
    }, {}))
    signal, = wakes.claim(allow_timer=False)
    assert signal.source == 'perception' and not signal.snapshot


def test_quiet_repeated_background_reaches_the_field_writer_without_waking_speech(store):
    from time import time
    from jshi.vision.model import VisionModel
    from jshi.voice.scene_material import spatial_comparison

    capture = SimpleNamespace(accepting=True,capture_id='room')
    store.set_capture('stone',capture.capture_id)
    model = VisionModel(store.config,transport=Mock())
    model.observe_group = Mock(return_value={'reference_image':1,
        'description':'门上方的拱窗与对面楼梯相连。','scene_relation':'same','change_degree':'low',
        'change_reason':'两次都看到拱窗对着楼梯。','contact':'无。','contact_cue':'','next_check':'无'})
    service = VisionService(store,store.config,model)
    foreground, quiet = [], []
    service.on_update = foreground.append
    service.on_quiet_observation = quiet.append
    writer, conversation = Mock(), Mock()
    arrival = VisualArrival(Mock(sayhello=None),'stone',service,SimpleNamespace(active=capture),conversation=lambda:conversation,
                            offer_scene_observation=writer,busy=lambda:False,text_wakes=Mock())
    start = time()-6
    try:
        for n,color in enumerate(('blue','green','red')):
            frame = store.add_frame('stone',image(color),start+n,'front',capture_id='room')
            service._schedule_online('stone',frame,[],('stone','front'),'periodic_refresh')
            service.model_executor.submit(lambda:None).result(timeout=3)
            assert foreground or quiet
            if foreground:
                asyncio.run(arrival.deliver(foreground.pop(),{}))
                conversation.reset_mock()
            else:
                asyncio.run(arrival.deliver(quiet.pop(),{'observation_only':True}))
        assert writer.call_count==2
        grounded = writer.call_args.args[0]
        assert spatial_comparison(grounded)['与先前取景']=='可接上原场'
        assert '拱窗' in spatial_comparison(grounded)['比较依据']
        assert not grounded['field']['next_check'] and not grounded['field']['initiative']
        conversation.wakeups.offer.assert_not_called()
        conversation.enqueue_turn.assert_not_called()
    finally:
        service.close()


@pytest.fixture
def space_arrival(monkeypatch):
    from jshi.subject.wakeups import WakeQueue
    from jshi.voice.interaction import InteractionFeedback

    now = [1000.]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    wakes = WakeQueue(clock=lambda: now[0])
    conversation = SimpleNamespace(pending_visual_question=None, wakeups=wakes,
        interaction_feedback=InteractionFeedback(clock=lambda:now[0]), enqueue_turn=Mock())
    store = SimpleNamespace(frame_is_live=lambda *args: True,
        _brief_scope=lambda subject, frame: {'field_stream':'camera', 'start_seq':frame.split('-')[0]})
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='phone', accepting=True))
    arrival = VisualArrival(Mock(sayhello=None), 'stone', SimpleNamespace(store=store), captures,
        conversation=lambda:conversation, busy=lambda:False, text_wakes=None)

    def deliver(offset, *, scene='room', relation='same', status='unknown', lag=2., detail=True,
                previous='earlier', quiet=True, cue=''):
        captured = 1000. + offset
        now[0] = captured + lag
        frame = f'{scene}-{offset}'
        observation = {'frame':frame, 'id':'view-'+frame, 'captured':captured, 'described_at':captured,
            'description_frame':frame, 'description':'门上方有一个拱窗。', 'model':'vision',
            'reason':'periodic_refresh', 'field':{'spatial_observation':'门上方有一个拱窗。' if detail else '',
                'initiative':cue, 'previous_frame':previous, 'scene_relation':relation},
            'environment_experience':{'status':status}}
        asyncio.run(arrival.deliver(observation, {'observation_only':quiet}))
        return wakes.pending.get('visual_contact')

    return deliver, wakes, conversation, arrival


def test_unidentified_space_earns_one_review_and_yields_to_current_interaction(space_arrival):
    deliver, wakes, conversation, _ = space_arrival
    assert deliver(0) is None and deliver(14) is None
    contact = deliver(33, quiet=False, cue='有人挥手')
    assert '挥手' in contact.description and '地点称呼' not in contact.description
    assert deliver(36) is contact  # An existing human contact gets the floor.
    assert wakes.cover_contact(contact)
    conversation.interaction_feedback.played('reply', 0, '刚才想让我看什么？', ())
    review = deliver(40)
    assert review and '地点称呼' in review.description and '问题完整播出' in review.description
    assert wakes.claim(allow_timer=False) == (review,)
    assert deliver(46) is None and deliver(95) is None
    assert deliver(100, scene='elsewhere', relation='new') is None
    assert deliver(133, scene='elsewhere')
    conversation.enqueue_turn.assert_not_called()


def test_spatial_review_requires_continuity_and_an_unanswered_need(space_arrival):
    deliver, wakes, conversation, _ = space_arrival
    assert deliver(0, detail=False) is None
    assert deliver(34) is None
    assert deliver(45, relation='uncertain') is None
    assert deliver(66) is None
    assert deliver(78, status='reported') is None
    conversation.interaction_feedback.played('r', 0, '你能告诉我这是哪儿吗？', ())
    assert deliver(92) is None and deliver(240) is None and deliver(280) is None
    assert not wakes.claim(allow_timer=False)


def test_late_spatial_evidence_only_wakes_with_a_current_verified_sample(space_arrival):
    deliver, wakes, _, arrival = space_arrival
    arrival._new_review_sample = Mock(return_value=None)
    assert deliver(0) is None and deliver(40, lag=18.) is None
    arrival._new_review_sample.return_value = {'frame':'current', 'captured':1077.}
    late = deliver(60, lag=18.)
    assert late.review_anchor == 'current' and '地点称呼' in late.description
    assert '问题完整播出' not in late.description
    assert wakes.claim(allow_timer=False) == (late,)
    assert deliver(82) is None


@pytest.mark.parametrize('age', (2, 13))
def test_text_owner_saves_live_observation_without_another_perception_after_expiry(monkeypatch, age):
    from jshi.subject.wakeups import WakeQueue
    now = [100.]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    wakes = WakeQueue(clock=lambda: now[0])
    process, store = Mock(sayhello=None), Mock()
    store._brief_scope.return_value = {'field_stream':'cam', 'start_seq':1}
    # The voice connection disappears between waiting for readiness and the
    # live-frame check finishing. The active capture still owns this frame.
    conversation = Mock(side_effect=[Mock(), None])
    session = SimpleNamespace(accepting=True, capture_id='live')
    arrival = VisualArrival(process, 'stone', SimpleNamespace(store=store), SimpleNamespace(active=session),
                            conversation=conversation, busy=lambda: False, text_wakes=wakes)
    asyncio.run(arrival.deliver({'id':'current', 'frame':'frame', 'description':'有人递进卡片。',
                                 'captured':100-age, 'field':{'initiative':'有人递进卡片。'}}, {}))
    process.note_entry_background.assert_called_once()
    assert bool(wakes.pending_contact()) == (age < 12)
    now[0] += 13
    assert not wakes.claim(allow_timer=False)


def test_field_question_not_burned_when_skipped_or_blocked(tmp_path, monkeypatch):
    from jshi.situation.store import SituationStore
    from jshi.situation import field_journal as journal
    from jshi.subject.wakeups import WakeQueue

    now = [200.0]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    sit = SituationStore(tmp_path / 'q_wake.db')
    with sit._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(1,'stone','sess-q','慢看','ev1','现场人物与关系',?,?,?,'{}','field',0,0)",
            (now[0], now[0], '右侧男性正对镜头。'),
        )
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now[0], 'text': '右侧男性正对镜头。', 'meta': '{}', 'members': [1]}}
        a1 = {'E1': [
            {
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '右侧男性',
                '内容': '右侧男性正对镜头。', '缺口': '称呼待定。', '依据性质': '目击',
                '实见人体': True, '依据': ['E1'], '关联经过': [],
                '细项': {'身份': '未知男性', '在场': '可见', '首次所见或入场': '', '位置': '右侧', '活动': '看着镜头', '去向及依据': ''},
            },
            {
                '操作': '新增', '目标': '新', '类别': '疑问', '对象': '右侧男性',
                '内容': '眼前看着我的男士我还没认出怎么称呼，要不要问一句？',
                '缺口': '称呼未明。', '依据性质': '待核', '实见人体': False, '依据': ['E1'], '关联经过': [], '细项': {},
            },
        ]}
        assert journal.commit_field(db, 'stone', 'sess-q', b1, {}, a1, 0)

    wakes = WakeQueue(clock=lambda: now[0])
    # Pre-seed an active pending_contact so the first commit notification is blocked by pending_contact()
    wakes.offer('visual_contact', 'existing', '先前的视觉线索', fingerprint='fp-old', snapshot='snap-old', ttl=10.0)
    conversation = SimpleNamespace(
        session_id='sess-q', wakeups=wakes, pending_visual_question=None,
        interaction_feedback=None, scene=None, session_started_at_ms=0,
    )
    visual = SimpleNamespace(
        store=Mock(**{'_brief_scope.return_value': {'field_stream': 'cam', 'start_seq': 1}}),
        field_organizer=SimpleNamespace(store=sit),
    )
    session = SimpleNamespace(accepting=True, capture_id='cam')
    arrival = VisualArrival(
        Mock(sayhello=None), 'stone', visual, SimpleNamespace(active=session),
        conversation=lambda: conversation, busy=lambda: False, text_wakes=wakes,
    )
    arrival._last_live = ({'id': 'snap1', 'frame': 'f1', 'captured': now[0]}, {'field_stream': 'cam', 'start_seq': 1}, 'in1')

    # Blocked by pending_contact -> question must NOT be marked seen
    asyncio.run(arrival._offer_field_question_from_latest('sess-q'))
    assert arrival._woken_field_questions[1] == {}

    # Claim/expire the blocking contact and retry -> now it is offered and marked seen
    wakes.claim(allow_timer=False)
    wakes.cover_contact(SimpleNamespace(snapshot='snap-old'))
    asyncio.run(arrival._offer_field_question_from_latest('sess-q'))
    sig = wakes.pending_contact()
    assert sig is not None and '眼前看着我的男士' in sig.description
    assert len(arrival._woken_field_questions[1]) == 1


def test_person_return_while_main_turn_is_busy_wakes_fast_thinking():
    from time import time
    from jshi.subject.wakeups import WakeQueue

    recorded = []
    offered = []
    wakes = WakeQueue()
    store = Mock()
    store.frame_is_live.return_value = True
    store._brief_scope.return_value = {'field_stream': 'cam', 'start_seq': 1}
    visual = SimpleNamespace(store=store, config=SimpleNamespace(main_scene_seconds=30, recent_scene_seconds=90))
    session = SimpleNamespace(capture_id='live', accepting=True)
    conversation = SimpleNamespace(
        session_id='s', session_started_at_ms=0, wakeups=wakes,
        pending_visual_question=None, enqueue_turn=Mock(),
        record=lambda kind, payload: recorded.append((kind, payload)),
    )
    arrival = VisualArrival(
        Mock(sayhello=None), 'stone', visual, SimpleNamespace(active=session),
        conversation=lambda: conversation, busy=lambda: True, text_wakes=None,
        offer_scene_observation=lambda *args: offered.append(args),
    )
    now = time()
    text = '此前连续2次采样未检出人，随后镜头内检测到人。'
    environment = {
        'id': 'snap', 'frame': 'f1', 'description': text, 'captured': now,
        'model': 'local', 'reason': 'brief_contact',
        'field': {
            'contact': text, 'initiative': text, 'spatial_observation': '',
            'presence_change': 'detected', 'presence_since': now - 3,
        },
    }
    asyncio.run(asyncio.wait_for(
        arrival.deliver(environment, {'observation_recorded': True}), timeout=2,
    ))
    signal = wakes.pending_contact()
    assert signal is not None and signal.urgent and signal.presence_change
    assert '人物重新入镜' in signal.description
    assert recorded and recorded[0][0] == 'person_return_cue' and recorded[0][1]['busy'] is True
    assert offered
    conversation.enqueue_turn.assert_not_called()


@pytest.mark.parametrize('speaking', [False, True])
def test_late_replacement_gets_own_arbitration(space_arrival, tmp_path, speaking):
    from jshi.sayhello import SayHelloCoordinator, SourceKind

    deliver, wakes, conversation, arrival = space_arrival
    assert deliver(0) is None
    arrival.sayhello = SayHelloCoordinator(tmp_path / 'sayhello.db')
    conversation.speech_active = Mock(side_effect=[False, speaking])
    arrival._new_review_sample = Mock(return_value={'frame': 'room-new', 'captured': 1057.})
    late = deliver(40, lag=18.)
    assert conversation.speech_active.call_count == 2
    arrival.process.note_entry_background.assert_called_once()
    if speaking:
        assert late is None and not arrival.space_review.retry_at
    else:
        assert late.review_anchor == 'room-new' and late.route == 'fast'
        opportunity, = late.opportunities
        assert opportunity.source_kind == SourceKind.FIELD and opportunity.source_ref == 'room-new'


def test_rejected_question_with_identical_pending_text_does_not_consume_attempt(space_arrival):
    from jshi.app.visual_arrival import FocusItem

    _, wakes, conversation, arrival = space_arrival
    conversation.session_id = 's1'
    arrival._last_live = ({'id': 'snap', 'frame': 'room-1', 'captured': 1000.}, None, 'in1')
    question = FocusItem('question', 50, '还有人在吗？', 'same', raw={'id': 1, 'text': '还有人在吗？'})
    async def focus(session_id):
        return question
    arrival._question_focus = focus
    wakes.offer('visual_contact', 'old', question.text, fingerprint='same', ttl=10, review_anchor='earlier')
    asyncio.run(arrival._offer_field_question_from_latest('s1'))
    assert wakes.pending['visual_contact'].key == 'old'
    assert not arrival._woken_field_questions[1]
