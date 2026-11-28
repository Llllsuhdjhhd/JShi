import asyncio
import pytest
from io import BytesIO
from time import time

from PIL import Image

from jshi.app.voice import VoiceConversation
from jshi.subject.wakeups import WakeQueue
from jshi.vision.config import VisionConfig
from jshi.vision.contact import ContactContinuity, contact_context
from jshi.vision.store import VisionStore
from jshi.voice.jev import VoiceJEV
from tests.test_voice import FakeCloud, process


def test_contact_requires_evidence_and_deduplicates():
    continuity = ContactContinuity()
    scope = ('stone', 'camera', 'session')
    person = [{'class': 'person', 'track': 4}]
    def observe(second, cue, detections=person, previous=True):
        return continuity.observe(scope, second, cue, detections, previous)
    assert not observe(1, '近距离相遇', previous=False)
    assert observe(3, '近距离相遇')
    assert not observe(4, '近距离相遇')
    assert not observe(7, '看向镜头')
    assert not observe(9, '看向镜头')
    assert observe(11, '看向镜头')
    assert not observe(12, '看向镜头')
    assert not observe(15, '看向镜头', [])
    uncertain = observe(19, '看向镜头', [])
    assert '待核对' in uncertain
    assert not observe(20, '无明确招呼')
    assert observe(21, '朝镜头微笑', [])
    assert not observe(22, '朝镜头微笑', [])
    assert not observe(29, '朝镜头微笑', [])
    assert observe(34, '朝镜头微笑', [])


def test_greeting_priority_and_expiry():
    now = [10.]
    wakes = WakeQueue(clock=lambda: now[0])
    wakes.note_activity()
    wakes.offer('perception', 'generic', '现场观察')
    wakes.offer('visual_contact', 'wave', '挥手', snapshot='original', ttl=3.)
    assert [signal.snapshot for signal in wakes.claim()] == ['original']
    wakes.offer('visual_contact', 'other', '微笑', snapshot='next', ttl=3.)
    now[0] += 13.
    assert not wakes.claim(allow_timer=False)


@pytest.mark.parametrize(('cue', 'avatar', 'action', 'disconnect'), [
    ('朝镜头挥手', False, '', False), ('朝镜头微笑', True, '屏幕微笑', False),
    ('朝镜头挥手', True, '屏幕点头', False), ('朝镜头挥手', True, '屏幕点头', True),
])
def test_live_greeting_reaches_delivery_without_main(process, tmp_path, cue, avatar, action, disconnect):
    config = VisionConfig(jev_field_mode='both')
    store = VisionStore(tmp_path/'vision', config)
    from types import SimpleNamespace
    process.vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 'session')
    photo = BytesIO()
    Image.new('RGB', (32, 32)).save(photo, 'JPEG')
    frame = store.add_frame('stone', photo.getvalue(), time(), 'camera', capture_id='session')
    snap = store.publish('stone', frame, '面向镜头，举手挥动。', reason='periodic_refresh', model='test',
                         field={'initiative': cue, 'contact': cue, 'next_check': '', 'possible_next': ''})
    assert store.field_history('stone')[0]['initiative'] == cue
    assert store.contact_is_live('stone', snap['id'])
    async def run():
        messages = []
        async def send(message):
            if disconnect and message['type'] == 'embodied':
                raise ConnectionError('screen disconnected')
            messages.append(message)
        import json
        from jshi.models import ModelResponse
        requests = []
        class GateModel:
            name = 'test-scene'
            def generate(self, request):
                requests.append(json.loads(request.input_text))
                assert not request.input_parts and '举手挥动' in request.input_text
                if len(requests) == 1:
                    store.record_place('stone', frame, '书房', '地点名称', '书房', 'manual-place:'+frame)
                    return ModelResponse(model=self.name, text=json.dumps({'route':'speak','expression':'旧标注下的回答'}))
                answer = {'route': 'act', 'expression': action} if action else {'route': 'speak', 'expression': '我在这儿。'}
                return ModelResponse(model=self.name, text=json.dumps(answer))
        c = VoiceConversation(process, 'stone', FakeCloud(), send, scene_idle_s=60, jev=VoiceJEV(GateModel(), fallback_models=[]))

        try:
            c.screen_avatar = avatar
            c.wakeups.offer('visual_contact', 'wave', contact_context(cue), snapshot=snap['id'], ttl=12.)
            for _ in range(100):
                if c.output_disconnected or any(x['type'] == 'jev_reply' for x in messages):
                    break
                await asyncio.sleep(.03)
            replies = [x for x in messages if x['type'] == 'jev_reply']
            if disconnect:
                assert c.output_disconnected and not replies
            else:
                assert len(replies) == 1 and replies[0]['text'] == ('' if action else '我在这儿。')
                assert replies[0]['main_called'] is False
            assert len(requests) == 2 and '面向镜头，举手挥动。' in requests[0]['视觉场与新图']['场的描述']
            assert '书房' in requests[1]['视觉场与新图']['场的描述']
            assert not process.cognition.requests
            assert any(m.get('actions') == [action] for m in messages) == bool(action and not disconnect)
            assert bool(c.last_visual_action) == bool(action and not disconnect)
            assert not c.last_debug['input']['parts']
            assert c.last_debug['input']['visual_snapshot_id'] == snap['id']
        finally:
            await c.close()
    asyncio.run(run())
    facts = [r['text'] for r in process.pending_scene.snapshot('stone') if r['id'].startswith('screen:')]
    if action:
        from jshi.models.prompt import build_user
        status = '服务端未确认发出' if disconnect else '服务端已发出动作指令'
        fact = f'现场线索「{cue}」。快思考选择屏幕动作「{action}」（{status}，页面展示未确认）。'
        assert facts == [fact]
        process.experience('stone', '刚才呢？', object_ref='lux', objects={'lux':'lux-id'}, defer_write=True)
        req = next(r for r in reversed(process.cognition.requests) if r.purpose == 'subject_activity')
        assert build_user(req).count(fact) == 1 and req.input_text == '刚才呢？'
    else:
        assert not facts
    store.set_capture('stone', 'new-session')
    assert not store.contact_is_live('stone', snap['id'])


def test_face_presence_enters_only_contemporaneous_voice_candidates(process, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from jshi.voice.jev import BatchDecision
    from jshi.recognition import ObjectProfile
    process.profiles.create(ObjectProfile('lin-id','小林',status='confirmed'))
    process.profiles.create(ObjectProfile('chen-id','小陈',status='confirmed'))
    config = replace(VisionConfig(), face_enabled=True)
    store = VisionStore(tmp_path/'vision', config)
    process.vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 's')
    photo = BytesIO()
    Image.new('RGB', (32, 32)).save(photo, 'JPEG')
    at = time()-4
    room = store.add_frame('stone', photo.getvalue(), at-3, 'camera', capture_id='s')
    store.publish('stone', room, '教室里有人面向前排说话。', model='test')
    frame = store.add_frame('stone', photo.getvalue(), at, 'camera', capture_id='s')
    store.add_evidence('stone', frame, [{'module':'face', 'frame':frame, 'observed_at':at, 'status':'completed',
        'result':{'faces':[{'object_id':'lux-id', 'certainty':'tentative', 'box':[.1,.2,.2,.4]},
                           {'object_id':'lin-id', 'box':[.7,.2,.9,.5]}]}}])
    # By the time ASR returns, the camera has moved on. Neither the latest
    # image nor the last completed scene is the face sample aligned to speech.
    store.add_frame('stone', photo.getvalue(), at+3, 'camera', capture_id='s')
    candidates = []
    class Gate(VoiceJEV):
        def decide_batch(self, subject_id, batch, context, delivery, **kwargs):
            candidates.extend([row['candidates'] for row in batch])
            return BatchDecision('ignore', '记录观察', (), '', False)
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=Gate())
        try:
            speaker = SpeakerEvidence('anon')
            c.candidate_cache['first'] = [{'object_id':'chen-id','source':'voiceprint','score':.25}]
            u = SceneUtterance('我来了', speaker, 0, 1000, input_id='first',
                               recorded_start_at_ms=at*1000-300, recorded_end_at_ms=at*1000, received_at_ms=at*1000)
            await c._judge((u,), speaker, False)
            await c._judge((replace(u, input_id='old', recorded_start_at_ms=at*1000-10000,
                                    recorded_end_at_ms=at*1000-9000),), speaker, False)
            await c._judge((replace(u,input_id='overlap',overlap=True),),speaker,True)
        finally:
            await c.close()
    asyncio.run(run())
    visible = [x for x in candidates[0] if x['source']=='visual_presence']
    assert {x['names'][0] for x in visible} == {'lux','小林'}
    assert all('录音中点' in x['applicability'] for x in visible)
    assert all(('画面左侧' if 'lux' in x['names'] else '画面右侧') in x['applicability'] for x in visible)
    assert any(x['source']=='voiceprint' and '小陈' in x['names'] for x in candidates[0])
    assert not any(x['source']=='visual_presence' for other in candidates[1:] for x in other)


def test_scene_question_survives_wait_and_clears_after_answer(process, tmp_path):
    import json
    from types import SimpleNamespace
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.models import ModelResponse
    from tests.test_vision import image

    store = VisionStore(tmp_path/'vision', VisionConfig())
    store.set_capture('stone', 'walk')
    process.vision = SimpleNamespace(store=store, config=store.config)
    requests = []
    class Gate:
        def generate(self, request):
            requests.append(json.loads(request.input_text))
            answer = [
                ('quiet', '', '他指的是哪条路？'),
                ('speak', '你指左边这条吗？', '等对方说明方向'),
                ('quiet', '', ''),
                ('quiet', '', ''),
            ][len(requests)-1]
            return ModelResponse(text=json.dumps(dict(zip(('route','expression','pending'),answer))), model='test')

    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Gate(), fallback_models=[]))
        from unittest.mock import AsyncMock
        c._direct_reply = AsyncMock()
        try:
            start = time()-5
            for i, desc in enumerate(('有人抬手指路','对方停下等回应','对方转进左巷','继续沿左巷走')):
                frame = store.add_frame('stone',image(),start+i,'browser',capture_id='walk')
                snap = store.publish('stone',frame,desc,model='test')
                if i == 2:
                    c.interaction_feedback.played('spoken',0,'你指左边这条吗？',['visitor'])
                    c.interaction_feedback.incoming('answer','visitor','对，左边。',directed=True)
                env = InputEnvelope(c.session_id,'initiative',(),SpeakerEvidence('environment'),
                                    visual_snapshot_id=snap['id'])
                await c._respond(env,c.epoch)
            c._direct_reply.assert_awaited_once()
            assert '上次仍待弄清' not in requests[0]
            assert requests[1]['上次仍待弄清'] == '他指的是哪条路？'
            assert requests[2]['近期已播问题与随后回应'][-1]['随后收到的原话'] == '对，左边。'
            assert '上次仍待弄清' not in requests[3] and c.pending_visual_question is None
        finally:
            await c.close()
    asyncio.run(run())


def test_entry_retries_changed_visual_labels_once(process, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from tests.test_jev_direct_reply import ShortChatModel

    config = VisionConfig()
    store = VisionStore(tmp_path/'vision', config)
    process.vision = SimpleNamespace(store=store, config=config)
    model = ShortChatModel()
    monkeypatch.setattr(store, 'annotation_revision', lambda subject: len(model.requests))

    async def run():
        async def send(event):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(model, mode='legacy'))
        try:
            speaker = SpeakerEvidence('typed', 'lux-id', 'lux', 'recognized', 'user_selected', 1.0)
            utterance = SceneUtterance('你好', speaker, 0, 0, input_id='changed-labels')
            _, record, _ = await c._judge((utterance,), speaker, False)
            assert len(model.requests) == 2
            assert record['route'] == 'background' and 'visual_annotation' in record['stale_causes']
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('covered', [False, True])
def test_speech_selects_first_and_last_and_only_consumes_explicit_coverage(process, tmp_path, covered):
    from types import SimpleNamespace
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence
    from tests.test_jev_split_modes import Model, entry, preparation
    from tests.test_vision import image

    store = VisionStore(tmp_path/'vision', VisionConfig(cognition_images=True))
    process.vision = SimpleNamespace(store=store, config=store.config)
    store.set_capture('stone', 'run')
    at = time()-4
    refs = ['I1', 'V0'] if covered else ['I1']
    model = Model([entry(control='keep', decision_refs=refs, preparation=preparation(main_image='include'),
                         items=[{'i':1, 'person':'unknown', 'certainty':'unknown', 'why':'无声纹结论'}])])

    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(model, mode='combined', fallback_models=[]))
        try:
            frames = []
            for i, color in enumerate(('red', 'green', 'blue')):
                frame = store.add_frame('stone', image(color), at+i, 'browser', capture_id='run')
                frames.append(frame)
                snap = store.publish('stone', frame, ('有人举起杯子','杯子正在放下','杯子已放下')[i], model='fixture')
                if i < 2:
                    c.wakeups.offer('visual_contact', str(i), '举杯', snapshot=snap['id'], ttl=12, scene_scope=('camera', 1))
            speaker = SpeakerEvidence('anonymous')
            u = SceneUtterance('匠石，你看这个杯子', speaker, 0, 1000, input_id='speech',
                               recorded_start_at_ms=at*1000, recorded_end_at_ms=(at+2)*1000)
            _, record, _ = await c._judge((u,), speaker, False)
            assert record['judged'] and record['route'] == 'main', record
            assert [p['reference'] for p in record['input_parts'] if p['kind']=='image'] == [frames[0], frames[2]]
            assert record['visual_frames'] == ((frames[0], at), (frames[2], at+2))
            scene = record['environment_scene']
            assert scene['本批输入及新到的材料'][0]['条目'] == '言1'
            assert '待判断的视觉线索' not in scene['视觉场与新图']
            assert bool(c.wakeups.pending_contact()) == (not covered)
            request = model.requests[0]
            assert '本轮环境场' in request.input_text and '言1' in request.input_text
            assert '有人举起杯子' in request.input_text and 'V0' in request.system_extra
            assert not request.input_parts and all(frame not in request.input_text for frame in frames)
            if covered:
                from jshi.core.envelope_sources import speech_envelope
                c.enqueue_turn(speech_envelope(c.session_id, (u,), (u,), speaker, u.text, (record,)))
                await asyncio.wait_for(c.turn_queue.join(), 3)
                main = next(req for req in process.cognition.requests if req.purpose == 'subject_activity')
                assert '输入当时的环境场' in main.transport_context and '言1' in main.transport_context
                photos = [p for p in main.input_parts if p.get('image_url')]
                assert len(photos) == 2
                assert '本轮起始观察' in photos[0]['label'] and '本轮最新采样' in photos[1]['label']
                import base64
                assert [base64.b64decode(p['image_url'].split(',')[1]) for p in photos] == [
                    store.image(frames[0], 'stone'), store.image(frames[2], 'stone')]
        finally:
            await c.close()
    asyncio.run(run())


def test_claimed_and_replaced_visual_wakes_cannot_be_retracted_by_late_voice_result():
    wakes = WakeQueue()
    wakes.offer('visual_contact', 'a', '举杯', snapshot='first', ttl=12)
    claimed = wakes.claim()[0]
    assert not wakes.cover_contact(claimed)
    wakes.offer('visual_contact', 'b', '挥手', snapshot='second', ttl=12)
    assert not wakes.cover_contact(claimed)
    assert wakes.pending_contact().snapshot == 'second'


def test_speech_frames_freeze_single_sample_and_do_not_cross_lenses(tmp_path):
    from types import SimpleNamespace
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.core.inputpack import pack_input
    from tests.test_vision import image

    store = VisionStore(tmp_path, VisionConfig())
    store.set_capture('stone', 'run')
    vision = SimpleNamespace(store=store)
    raw = InputEnvelope('run', 'voice', (), SpeakerEvidence('anonymous'))
    at = time()-4
    first = store.add_frame('stone', image('blue'), at, 'phone-user', capture_id='run')
    trigger = store.publish('stone', first, '面向镜头', model='fixture')
    frozen = pack_input(raw, vision, 'stone', contact_snapshots=(trigger['id'],))
    assert frozen.visual_frames == ((first, at),)
    second = store.add_frame('stone', image('red'), at+1, 'phone-environment', capture_id='run')
    switched = pack_input(raw, vision, 'stone', contact_snapshots=(trigger['id'],))
    assert switched.visual_frames == ((second, at+1),) and not switched.visual_snapshot_id
    assert pack_input(frozen, vision, 'stone') == frozen


def test_unfinished_visual_observation_keeps_first_and_last_without_inventing_a_description(tmp_path):
    from types import SimpleNamespace
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.core.inputpack import pack_input, packet
    from tests.test_vision import image

    store = VisionStore(tmp_path, VisionConfig())
    store.set_capture('stone', 'run')
    vision = SimpleNamespace(store=store, config=store.config)
    at = time()-4
    frames = [store.add_frame('stone', image(color), at+i, 'camera', capture_id='run')
              for i, color in enumerate(('red', 'green', 'blue'))]
    store.set_observation_status(frames[0], 'observing')
    envelope = pack_input(InputEnvelope('run', 'voice', (), SpeakerEvidence('speaker')), vision, 'stone')
    assert envelope.visual_frames == ((frames[0], at), (frames[2], at+2))
    material = packet(envelope, vision, 'stone')
    assert 'environment' not in material and material['handoff_image_available']
    assert len(material['visual_field']['本轮可供主认知核对的采样']) == 2
