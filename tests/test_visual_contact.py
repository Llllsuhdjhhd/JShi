import asyncio
import pytest
from io import BytesIO
from time import monotonic, time

from PIL import Image

from jshi.app.voice import VoiceConversation
from jshi.subject.wakeups import WakeQueue
from jshi.vision.config import VisionConfig
from jshi.vision.contact import ContactContinuity, contact_context
from jshi.vision.store import VisionStore
from jshi.voice.jev import VoiceJEV
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('case', ['old_fragment', 'before_played', 'continued_gaze', 'returned',
                                  'place_repeat', 'gesture_after_invitation',
                                  'new_speech', 'asked_while_reading'])
def test_visual_review_after_a_quick_question_uses_this_turn_and_new_evidence(process, tmp_path, case):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.models import ModelResponse
    from tests.test_vision import image

    question = ('刚才那个问题，你怎么看？' if case == 'old_fragment' else
                '你这是走开又回来了，还是刚跟我打招呼呢？')
    if case in ('place_repeat', 'gesture_after_invitation'):
        question = '我这边看不到定位，只知道你正站在我镜头前——至于具体在什么地方，得你来告诉我呀。'
    gesture = '刚从门外回来，向镜头挥手。'
    returned = case in ('returned', 'gesture_after_invitation')
    cfg = VisionConfig()
    store = VisionStore(tmp_path / 'vision', cfg)
    process.vision = SimpleNamespace(store=store, config=cfg)
    store.set_capture('stone', 'phone')
    now = time()
    at = now - (6 if case == 'before_played' else 1)
    frame = store.add_frame('stone', image(), at, 'phone', capture_id='phone')
    snap = store.publish('stone', frame, gesture if returned else '同一人仍朝着镜头。', model='test')
    requests = []

    class Gate:
        def generate(self, request):
            requests.append(json.loads(request.input_text))
            if case == 'asked_while_reading':
                c.interaction_feedback.clock = time
                c.interaction_feedback.played('new-question', 0, '看见我了吗？', [], ())
                result = dict(route='speak', recipient='现场', expression='再问一次。', new_cue='朝着镜头')
            elif returned:
                result = dict(route='speak', recipient='现场', expression='欢迎回来。', new_cue='从门外回来，向镜头挥手')
            elif case == 'place_repeat':
                # Even a verbatim quote of continuing gaze cannot justify asking again.
                result = dict(route='speak', recipient='现场', new_cue='仍朝着镜头',
                              expression='那我顺着问一句：你问我这是哪儿，是有想让我认出的地方吗？你要是在，就直接告诉我这是什么地方吧。')
            elif case == 'old_fragment':
                result = dict(route='speak', recipient='现场', expression='我在听，你说“我倒觉得”，接着说完吧。')
            else:
                result = dict(route='speak', recipient='现场', expression='是你走开又回来了，还是就站在这儿重新招呼我一次？')
            return ModelResponse(text=json.dumps(result, ensure_ascii=False), model='test')

    c = None
    async def run():
        nonlocal c
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=VoiceJEV(Gate(), fallback_models=[]))
        c._direct_reply = AsyncMock()
        try:
            for row, session in [('旧网页话题', 'web-text'), ('没有会话记录的旧话', ''),
                                 ('我倒觉得。', c.session_id), ('哈喽。', c.session_id)]:
                c.dialogue.input('stone', row, row, '来访者', (now-(12 if row == '哈喽。' else 80))*1000, session=session)
            scope = store._brief_scope('stone', frame)
            prior = dict(scope=(scope['field_stream'], scope['start_seq']), captured=now-25, read_at=now-22)
            c.pending_visual_question = dict(prior, question='我倒觉得，还没说完？', expires=monotonic()+95)
            c.previous_visual_review = dict(prior, understanding='对方那句还没说完。')
            if case == 'old_fragment':
                from jshi.voice.situation import Evidence, read
                from tests.test_quick_situation import question as ledger_question
                old = read(process, 'stone', 'web-text', {'I1':Evidence('web-input', now-1754, ('lux-id',))})
                old.apply('quick_speech', {'refs':['I1'], 'changes':[{'field':'当前交往', 'scope':'live',
                    'text':'刚才在谈机器人，等匠石回应。', 'refs':['I1']}]}, activity='old-discussion',
                    question={**ledger_question('defer', text='机器人什么时候落地？'), 'scope':'situation'})
                old_material = read(process, 'stone', 'web-text',
                    {'I1':Evidence('web-check', now-1753, ('lux-id',))}).material()
                assert '等匠石回应' in str(old_material['已有认识'])
                assert '机器人什么时候落地' in str(old_material['相关疑问'])
                visit = read(process, 'stone', c.session_id, {'I1':Evidence('visit-input', now-20)})
                visit.apply('quick_speech', None, activity='current-discussion', question={
                    **ledger_question('retain', text='门口那个人在向谁示意？'), 'scope':'situation'})
            c.interaction_feedback.clock = lambda: now-4
            c.interaction_feedback.played('quick', 0, question, ['lux-id'], ['hello'])
            if case == 'new_speech':
                c.dialogue.input('stone', 'new', '刚才是出去了。', '来访者', (now-2)*1000, session=c.session_id)
            env = InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'),
                                visual_snapshot_id=snap['id'])
            material, *_ = await c._scene_material(env, process.vision, snap)
            assert '上次仍待弄清' not in material and '上次对同一现场的理解' not in material
            recent = material['近期交谈和交付']
            assert '我倒觉得。' in recent and '哈喽。' in recent and '旧网页' not in recent and '没有会话记录' not in recent
            if case == 'new_speech':
                assert '正在等对方回应' not in material
                return
            waiting = material['正在等对方回应']
            assert waiting['已播问题'] == question
            assert ('问题播完后的现场观察' in waiting) == (case != 'before_played')
            if case == 'place_repeat':
                assert '仍朝着镜头' in waiting['问题播完后的现场观察']
            handled, plan, _ = await c._respond_to_scene(env, c.epoch)
            assert requests and handled
            if case == 'old_fragment':
                sent, = requests
                assert '机器人' not in json.dumps(sent, ensure_ascii=False)
                assert '门口那个人在向谁示意' in str(sent['环境场与本轮依据']['环境场四部分']['未解疑问'])
            if case == 'asked_while_reading':
                assert plan is None
            else:
                assert plan.verbal_text() == ('欢迎回来。' if returned else '')
            assert c._direct_reply.await_count == int(returned)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('relation', [
    '近处的人朝匠石看。', '后排的人把空椅推到另一人旁边。', '左侧的人指着门口向同伴示意。'])
def test_contact_review_preserves_open_ended_relations_and_deduplicates(relation):
    c = ContactContinuity()
    scope = ('stone','camera','visit')
    def observe(at, text, image, question=''):
        return c.observe(scope,at,interaction=text,question=question,image=image)
    assert observe(1, relation, 'a') == relation
    assert not observe(3, relation, 'b')
    assert not observe(13, relation, 'b')  # Same pixels do not renew evidence.
    assert observe(14, relation, 'c') == relation
    assert not observe(12, '迟到的旧关系', 'd')
    assert '下一帧能看到他指的对象吗' in observe(16, '', 'e', '下一帧能看到他指的对象吗')
    assert not observe(18, '', 'f')


def test_greeting_priority_and_expiry():
    now = [10.]
    wakes = WakeQueue(clock=lambda: now[0], seconds=2)
    wakes.note_activity()
    wakes.offer('perception', 'generic', '现场观察')
    wakes.offer('visual_contact', 'wave', '挥手', snapshot='original', ttl=3.)
    assert [signal.snapshot for signal in wakes.claim()] == ['original']
    wakes.offer('visual_contact', 'other', '微笑', snapshot='next', ttl=3.)
    now[0] += 2.
    assert not wakes.claim()  # The timer is due while fresh field evidence is waiting.
    now[0] += 11.
    assert not wakes.claim(allow_timer=False)


def test_wake_notification_coalesces_updates_and_never_signals_for_a_timer():
    now, notified = [20.], []
    wakes = WakeQueue(clock=lambda: now[0], notify=lambda: notified.append(True))
    wakes.offer('timer', 'due', '定时')
    wakes.offer('perception', 'ambient', '旁边有人交谈')
    assert not notified
    wakes.offer('visual_contact', 'first', '朝镜头挥手', snapshot='a', fingerprint='a', ttl=.34)
    wakes.offer('visual_contact', 'first', '朝镜头挥手', snapshot='a', fingerprint='a', ttl=.34)
    wakes.offer('visual_contact', 'second', '现场有变化', snapshot='b', fingerprint='b', ttl=.34)
    assert len(notified) == 1 and wakes.pending_contact().snapshot == 'b'
    now[0] += .5
    wakes.offer('visual_contact', 'third', '新的现场线索', snapshot='c', fingerprint='c', ttl=2)
    assert len(notified) == 2
    assert [s.snapshot for s in wakes.claim()] == ['c']


@pytest.mark.parametrize(('recipient', 'expression', 'fallback', 'has_binding', 'expected'), [
    (None, '陆广，你是要走了吗？', '', False, ''),
    ('现场', '你是陆广吧？刚才道过晚安了，去歇着吧。', '', False, ''),
    ('现场', '你是{提及：陆广}吧？', '', False, ''),
    ('现场', '{提及：陆广}，你是要走了吗？', '', False, ''),
    ('F1', '{称呼}，你是要走了吗？', '是在跟我道别吗？', False, '是在跟我道别吗？'),
    ('F1', '{称呼}，你是要走了吗？', '陆广，是在跟我道别吗？', False, ''),
    ('F1', '{称呼}，你好。', '', True, 'lux，你好。'),
    ('现场', '你好！', '', False, '你好！'),
    ('现场', '{提及：陆广}在哪儿？', '', False, '陆广在哪儿？'),
])
def test_visual_delivery_grounds_recipient_on_sample(process, tmp_path, recipient, expression, fallback,
                                                     has_binding, expected):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, SceneUtterance, SpeakerEvidence
    from jshi.models import ModelResponse
    from tests.test_vision import image

    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone', 'visit')
    process.vision = SimpleNamespace(store=store, config=cfg)
    at = time()-.5
    frame = store.add_frame('stone', image(), at, 'browser', capture_id='visit')
    store.add_evidence('stone', frame, [{'module': 'face', 'frame': frame, 'observed_at': at,
        'status': 'completed', 'result': {'faces': [{'face': 'F1', 'object_id': 'lux-id' if has_binding else ''}]}}])
    snap = store.publish('stone', frame, '有人正面朝向镜头。', model='test')

    class Model:
        def generate(self, request):
            body = json.loads(request.input_text)
            assert body['受话对象依据'] == ({'F1': 'lux'} if has_binding else {})
            data = {'route': 'speak', 'expression': expression, 'neutral_expression': fallback}
            if recipient is not None:
                data['recipient'] = recipient
            return ModelResponse(text=json.dumps(data, ensure_ascii=False), model='test')

    async def run():
        conversation = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=VoiceJEV(Model(),fallback_models=[]))
        conversation._direct_reply = AsyncMock()
        try:
            self_report = SceneUtterance('我就是陆广。', SpeakerEvidence('guest'), 0, 500, input_id='intro')
            conversation.environment_scene.observe(self_report)
            env = InputEnvelope(conversation.session_id, 'initiative', (), SpeakerEvidence('environment'),
                                visual_snapshot_id=snap['id'])
            handled, plan, _ = await conversation._respond_to_scene(env, conversation.epoch)
            assert handled and plan is not None
            assert plan.verbal_text() == expected
            assert conversation._direct_reply.await_count == bool(expected)
            if expected:
                assert conversation._direct_reply.await_args.args[0] == expected
        finally:
            await conversation.close()
    asyncio.run(run())


def test_pending_sample_replaces_the_recipient_in_the_older_completed_picture(process, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, SpeakerEvidence
    from jshi.recognition import ObjectProfile
    from jshi.models.prompt import build_user
    from jshi.voice.situation import Evidence, read
    from tests.test_vision import image

    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone', 'visit')
    process.vision = SimpleNamespace(store=store, config=cfg)
    process.profiles.create(ObjectProfile('other-id', '小林', status='confirmed'))
    start = time()-7
    def capture(at, face, owner, color):
        frame = store.add_frame('stone', image(color), at, 'browser', capture_id='visit')
        store.add_evidence('stone', frame, [{'module':'face', 'frame':frame, 'observed_at':at, 'status':'completed',
            'result':{'faces':[{'face':face, 'object_id':owner}]}}])
        return frame
    first = capture(start, 'F1', 'lux-id', 'red')
    seen = store.publish('stone', first, '有人在说话。', model='test', field={'contact':'先前有人抬手。'})
    latest = capture(start+6, 'F2', 'other-id', 'blue')
    for person, query in [('lux-id','眼前人是否领取了包裹？'),('other-id','眼前人要怎么称呼？')]:
        before = read(process,'stone','earlier',{'I1':Evidence('spoken-'+person,start-20,(person,))})
        before.apply('quick_speech',None,activity='asked-'+person,question={
            'ref':'new','action':'retain','scope':'person','question':query,'basis':'以后见面时再核实。'})
    async def run():
        class MainGate:
            def visual_response(self, *args, **kwargs):
                return None
        conversation = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=MainGate())
        try:
            env = InputEnvelope(conversation.session_id, 'initiative', (), SpeakerEvidence('environment'),
                                cognition_mode='initiative', visual_snapshot_id=seen['id'])
            scope = store._brief_scope('stone',latest)
            key = (scope['field_stream'],scope['start_seq'])
            conversation.recent_scene_voice = (key,start,{'原话':'旧画面那句话'})
            material, _, anchor, *_ = await conversation._scene_material(env, process.vision, seen)
            assert anchor == latest and material['受话对象依据'] == {'F2':'小林'}
            assert [p['人物'] for p in material['在场人物证据']] == ['小林']
            assert material['发起审视时的较早观察']['距本次采样秒数'] == 6
            assert '观察到的互动' not in material
            assert '同场邻近发言' not in material
            conversation.recent_scene_voice = (key,start+5.5,{'原话':'新来的人在说话'})
            material, *_ = await conversation._scene_material(env, process.vision, seen)
            assert material['同场邻近发言']['录音结束相对观察秒数'] == -.5
            handled, _, main = await conversation._respond_to_scene(env, conversation.epoch)
            assert not handled and main.visual_field_anchor == latest
            bound = store.snapshot(main.visual_snapshot_id,'stone')
            assert bound['frame'] == latest and bound['description_frame'] == latest
            capture(time(), 'F1', 'lux-id', 'green')
            for handoff in (main, replace(main,visual_snapshot_id='')):
                await asyncio.to_thread(process.experience,'stone','',envelope=handoff,defer_write=True)
                request = next(r for r in reversed(process.cognition.requests) if r.purpose=='subject_activity')
                text = build_user(request)
                assert '眼前人要怎么称呼' in text and '眼前人是否领取了包裹' not in text
        finally:
            await conversation.close()
    asyncio.run(run())


@pytest.mark.parametrize('blocked', ['', 'speech', 'voiced_audio', 'playback', 'judgment'])
def test_live_visual_arrival_notifies_waiting_conversation(process, tmp_path, monkeypatch, blocked):
    from types import SimpleNamespace
    from jshi.app.visual_arrival import VisualArrival
    from jshi.models import ModelResponse
    from tests.test_vision import image

    # Leave the periodic check far enough away that only the arrival can wake it.
    monkeypatch.setattr('jshi.app.voice.AUTONOMOUS_POLL_SECONDS', 60.)
    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    process.vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 'home')
    requests = []
    class GateModel:
        name = 'visual-gate'
        def generate(self, request):
            requests.append(request)
            return ModelResponse(model=self.name, text='{"route":"speak","recipient":"现场","expression":"你好。"}')

    async def run():
        delivered = asyncio.Event()
        async def send(message):
            if message['type'] == 'jev_reply':
                delivered.set()
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(GateModel(), fallback_models=[]))
        capture = SimpleNamespace(accepting=True, capture_id='home')
        arrival = VisualArrival(process, 'stone', process.vision, SimpleNamespace(active=capture),
                                conversation=lambda: c, busy=lambda: False, text_wakes=WakeQueue())
        try:
            await asyncio.sleep(0)
            if blocked == 'speech':
                c.input_idle.clear()
            c.speech_active = lambda: blocked == 'voiced_audio'
            if blocked == 'playback':
                monkeypatch.setattr(c.delivery, 'snapshot', lambda: {'state': 'playing'})
            c.judging = blocked == 'judgment'
            now = [time()]
            monkeypatch.setattr('jshi.vision.store.time', lambda: now[0])
            monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
            frame = store.add_frame('stone', image(), now[0] - 11.66, 'front', capture_id='home')
            observation = store.publish('stone', frame, '画面中有人挥手。', reason='scene_change', model='test',
                                        field={'initiative': '朝镜头挥手'})
            await arrival.deliver(observation, None)
            await arrival.deliver(observation, None)
            if not blocked:
                await asyncio.wait_for(delivered.wait(), 2)
                assert len(requests) == 1 and not c.wakeups.pending_contact()
            else:
                async with asyncio.timeout(2):
                    while c.wake_signal.is_set():
                        await asyncio.sleep(0)
                assert not requests and c.wakeups.pending_contact()
                c.input_idle.set()
                c.speech_active = lambda: False
                c.judging = False
                monkeypatch.setattr(c.delivery, 'snapshot', lambda: {})
                now[0] += 1
                original_clock = c.wakeups.clock
                c.wakeups.clock = lambda: original_clock() + 1
                c.wake_signal.set()  # Next idle check after the protected interval.
                async with asyncio.timeout(2):
                    while 'visual_contact' in c.wakeups.pending:
                        await asyncio.sleep(0)
                assert not requests and not delivered.is_set()
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('case', ['speak', 'revise', 'expired_handoff', 'missing_decision', 'departure',
                                  'quiet_pause', 'gaze', 'unsupported_pause', 'stale_queued_greeting',
                                  'older_gesture', 'already_paused', 'unrelated_hold', 'new_player',
                                  'same_cue_keep', 'same_cue_pause', 'explicit_resume', 'invalid_ref'])
def test_visual_review_while_main_worker_is_occupied(process, tmp_path, case):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models import ModelResponse, ResponsePlan
    from tests.test_vision import image

    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'phone')
    process.vision = SimpleNamespace(store=store, config=config)
    calls = []
    writers_during_review = []
    to_main = case in ('revise', 'expired_handoff')
    c = None
    class Gate:
        def generate(self, request):
            calls.append(json.loads(request.input_text))
            writers_during_review.append(process.field_writers.material('stone', ''))
            result = dict(route='quiet', expression='', work_updates={'W1':'hold'}, work_target='')
            if to_main:
                result.update(route='main', work_updates={'W1':'revise'}, work_target='W1')
            elif case in ('speak','stale_queued_greeting'):
                result.update(route='speak', recipient='现场', expression='我看见你啦！',
                              work_coverage={'W1': {'scope': 'none'}})
                if case == 'stale_queued_greeting':
                    result.update(work_playback='continue')
            elif case in ('quiet_pause', 'older_gesture', 'new_player', 'same_cue_pause', 'invalid_ref'):
                result.update(work_playback='pause', work_interrupt={
                    'effect': 'interrupt', 'evidence': 'O2' if case == 'invalid_ref' else 'O1',
                    'reason': '交谈对象用约好的动作要求先停一下'})
                if case == 'new_player':
                    c.delivery.begin('另一条新回复。', 'person')
            elif case in ('already_paused', 'unrelated_hold', 'same_cue_keep', 'explicit_resume'):
                result.update(work_playback='continue', work_updates={'W1': 'keep'})
                if case == 'explicit_resume':
                    result['work_interrupt'] = {'effect':'resume', 'evidence':'O1', 'reason':'对方按约定示意可以接着说'}
            elif case in ('gaze', 'unsupported_pause'):
                result.update(work_playback='pause', work_updates={'W1':'keep'})
                if case == 'gaze':
                    result['work_interrupt'] = {'effect':'respond', 'evidence':'O1', 'reason':'等待对方接话'}
            elif case == 'missing_decision':
                result.pop('work_updates')
            return ModelResponse(text=json.dumps(result), model='test')

    async def run():
        nonlocal c
        send = AsyncMock()
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Gate(), fallback_models=[]))
        started, release, settled, consumed = (asyncio.Event() for _ in range(4))
        handoffs = []
        review = c._review_contact_during_work
        async def observe_review(batch):
            await review(batch)
            settled.set()
        c._review_contact_during_work = observe_review
        c._direct_reply = AsyncMock(wraps=c._direct_reply)
        async def respond(env, epoch):
            if not env.visual_snapshot_id:
                started.set()
                await release.wait()
            else:
                handled, _, checked = await c._respond_to_scene(env, epoch)
                handoffs.append((handled, checked))
                consumed.set()
            return ResponsePlan('wait')
        c._respond = respond
        capture = SimpleNamespace(accepting=True, capture_id='phone')
        arrival = VisualArrival(process, 'stone', process.vision, SimpleNamespace(active=capture),
                                conversation=lambda: c, busy=lambda: False, text_wakes=WakeQueue())
        try:
            old = initiative_envelope(c.session_id, 'stone', contact=None, wake_context='门前的人是否还在？',
                                      delivery_context='', voice_delivery=True)
            old_work = c.slow_work.open((c.epoch, 1), old)
            c.wake_batches[old.input_id] = ((), (), old.speaker.object_id)
            c.turn_queue.put_nowait((old, c.epoch))
            await asyncio.wait_for(started.wait(), 2)
            if case in ('quiet_pause', 'gaze', 'unsupported_pause', 'stale_queued_greeting',
                        'older_gesture', 'already_paused', 'unrelated_hold', 'new_player',
                        'same_cue_keep', 'same_cue_pause', 'explicit_resume', 'invalid_ref'):
                playing = c.delivery.begin('前一句。', 'person')
                c.delivery.generated(playing.reply_id)
                c.delivery.acknowledge(playing.reply_id, 0, 'started')
                if case != 'stale_queued_greeting':
                    c.reply_epochs[playing.reply_id] = old_work.key
                if case == 'older_gesture':
                    playing.started_at_ms += 2000
                if case in ('already_paused', 'unrelated_hold', 'explicit_resume'):
                    c.delivery.pause(reviewed=True)
                if case in ('unrelated_hold', 'explicit_resume'):
                    old_work.disposition, old_work.reason = 'hold', '等他把话说完'
            frame = store.add_frame('stone', image(), time(), 'front', capture_id='phone')
            field = {'initiative':'有人朝镜头挥手', 'contact':'有人朝镜头挥手'}
            if case in ('quiet_pause', 'older_gesture', 'new_player', 'invalid_ref'):
                field.update(initiative='对方举手示意暂停', contact='对方举手示意暂停')
            if case in ('same_cue_keep', 'same_cue_pause', 'explicit_resume'):
                field.update(initiative='对方把蓝色卡片翻过来', contact='对方把蓝色卡片翻过来')
            if case in ('gaze', 'unsupported_pause', 'already_paused', 'unrelated_hold'):
                field.update(initiative='人物直视镜头并停留', contact='人物直视镜头并停留')
            if case == 'departure':
                field.update(initiative='', presence_change='not_detected', presence_since=time(),
                             contact='此前有人，随后连续两次未检测到人。')
            observation = store.publish('stone', frame, field['contact'], reason='brief_contact',
                                        field=field, model='local', make_current=False)
            await arrival.deliver(observation, {'observation_recorded':True, 'observation_only':case=='departure'})
            await asyncio.wait_for(settled.wait(), 2)
            assert c.turn_busy and len(calls) == 1 and '门前的人是否还在' in str(calls[0]['在途慢思考']['W1'])
            assert '视觉快思考判断新画面' in str(writers_during_review[0])
            assert '视觉快思考判断新画面' not in str(process.field_writers.material('stone', c.session_id))
            if case == 'new_player':
                assert c.delivery.current.reply_id != playing.reply_id and c.delivery.current.state == 'queued'
                assert old_work.disposition == 'keep' and not old_work.pending
                return
            if case in ('already_paused', 'unrelated_hold'):
                assert c.delivery.current.state == 'paused' and not old_work.pending
                if case == 'unrelated_hold':
                    assert old_work.disposition == 'hold' and old_work.reason == '等他把话说完'
                return
            if case == 'explicit_resume':
                assert c.delivery.current.state == 'playing' and not c.delivery.current.reviewed_pause
                assert old_work.disposition == 'keep' and not old_work.pending
                return
            if case in ('gaze', 'unsupported_pause', 'older_gesture', 'same_cue_keep', 'invalid_ref'):
                assert c.delivery.current.state == 'playing' and not c.interruptions
                assert old_work.disposition == 'keep' and not old_work.pending
                assert calls[0]['当前表达']['已开播未确认播完'] == '前一句。'
                assert calls[0]['在途慢思考']['W1']['进度'] == '已开始播放'
                return
            assert old_work.disposition == ('revise' if to_main else 'hold') and not old_work.pending
            assert c._direct_reply.await_count == (case in ('speak','stale_queued_greeting'))
            if case in ('quiet_pause', 'same_cue_pause'):
                assert calls[0]['待判断的播放状态'] == '播放中' and c.delivery.snapshot()['state'] == 'paused'
                assert calls[0]['可核对的当前观察'] == {'O1': field['contact']}
                assert c._recent_interruptions()[-1]['当时视觉依据'] == field['contact']
            elif case == 'stale_queued_greeting':
                assert c.delivery.accepts(playing.reply_id) and len(c.pending_plans) == 1
                store.set_capture('stone', 'switched')
                c.delivery.acknowledge(playing.reply_id, 0, 'completed')
                await c._next_plan()
                assert not c.pending_plans and not any(call.args[0]['type'] == 'reply' for call in send.await_args_list)
            await arrival.deliver(observation, {'observation_recorded':True})
            # No second look at the same frame. Even an inconclusive review
            # cannot retry this observation before its 12-second TTL runs out.
            assert 'visual_contact' not in c.wakeups.pending
            if case == 'missing_decision':
                assert not c.wakeups.claim(only_contact=True)
            if case == 'expired_handoff':
                store.set_capture('stone', 'switched')
            release.set()
            await asyncio.wait_for(c.turn_queue.join(), 2)
            assert consumed.is_set() == to_main
            if to_main:
                handled, env = handoffs[0]
                assert handled == (case == 'expired_handoff')
                assert env.jev_calls[-1]['work_target'] == 'W1'
            assert len(calls) == 1 and not c.visual_handoffs
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


def test_active_slow_work_rechecks_measured_return_during_contact_cooldown():
    now = [0.]
    wakes = WakeQueue(clock=lambda: now[0])
    def offer(frame, *, change=False):
        wakes.offer('visual_contact', frame, '现场变化', snapshot=frame, fingerprint=frame, ttl=12.,
                    presence_change=change)
    offer('gone', change=True)
    assert wakes.claim(only_contact=True)[0].snapshot == 'gone'
    now[0] = 2.
    offer('still_empty')
    assert not wakes.claim(only_contact=True)
    offer('returned', change=True)
    assert not wakes.claim(allow_timer=False)
    assert wakes.claim(only_contact=True)[0].snapshot == 'returned'
    offer('gone', change=True)
    assert not wakes.claim(only_contact=True)


@pytest.mark.parametrize('case', [
    'same_scene', 'unchanged_sample', 'expired_at_start', 'no_new_observation', 'no_new_sample',
    'changed_sample', 'unmeasured_sample', 'new_field', 'switched_lens', 'stopped_capture',
    'new_speech', 'playback', 'over_budget',
])
def test_visual_review_across_trigger_expiry(process, tmp_path, monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models import ModelResponse
    from tests.test_vision import image

    now = [time()]
    start = now[0]
    monkeypatch.setattr('jshi.vision.store.time', lambda: now[0])
    monkeypatch.setattr('jshi.app.voice_scene_response.monotonic', lambda: now[0] - start)
    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    process.vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 'home')
    snap_time = start - (12.1 if case == 'expired_at_start' else 11.6)
    original = store.add_frame('stone', image('red'), snap_time, 'front', capture_id='home')
    contact = store.publish('stone', original, '一位未具名的人朝镜头挥手。', model='test',
                            reason='scene_change', field={'initiative': '朝镜头挥手'})

    def sample(at, color, *, changed=False, measured=True, lens='front'):
        frame = store.add_frame('stone', image(color), at, lens, capture_id='home')
        if measured:
            store.add_evidence('stone', frame, [{
                'module': 'local_detection', 'frame': frame, 'observed_at': at, 'status': 'completed',
                'result': {'detector': 'yolo', 'changed': changed, 'comparable': True,
                           'detections': [{'class': 'person', 'box': [.1, .1, .8, .8], 'track': 1}]},
            }])
        return frame

    if case != 'no_new_sample':
        sample(start - .5, 'green', measured=case != 'no_new_observation')
    requests = []
    class GateModel:
        name = 'timed-scene'
        def generate(self, request):
            requests.append(request)
            now[0] += 9.0 if case == 'over_budget' else 1.0
            if case in ('changed_sample', 'unchanged_sample', 'unmeasured_sample', 'new_field', 'switched_lens'):
                frame = sample(now[0], 'blue', changed=case == 'changed_sample',
                               measured=case != 'unmeasured_sample', lens='rear' if case == 'switched_lens' else 'front')
                if case == 'new_field':
                    store.publish('stone', frame, '镜头转到空桌。', model='test', change_degree='high')
            elif case == 'stopped_capture':
                store.set_capture('stone', '')
            elif case == 'new_speech':
                conversation.epoch += 1
            elif case == 'playback':
                monkeypatch.setattr(conversation.delivery, 'snapshot', lambda: {'state': 'playing'})
            return ModelResponse(model=self.name, text='{"route":"speak","recipient":"现场","expression":"你好。"}')

    async def run():
        nonlocal conversation
        conversation = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(),
                                         jev=VoiceJEV(GateModel(), fallback_models=[]))
        conversation._direct_reply = AsyncMock()
        envelope = initiative_envelope(conversation.session_id, 'stone', contact=SimpleNamespace(snapshot=contact['id']),
                                       wake_context='现场有人挥手', delivery_context='当前可语音表达。', voice_delivery=True)
        try:
            handled, plan, _ = await conversation._respond_to_scene(envelope, conversation.epoch)
            assert handled
            assert len(requests) == int(case != 'expired_at_start')
            delivered = case in ('same_scene', 'unchanged_sample')
            assert conversation._direct_reply.await_count == int(delivered)
            assert (plan is not None) == delivered
        finally:
            await conversation.close()

    conversation = None
    asyncio.run(run())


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
                    return ModelResponse(model=self.name, text=json.dumps({'route':'speak','recipient':'现场','expression':'旧标注下的回答'}))
                answer = {'route': 'act', 'expression': action} if action else {'route': 'speak', 'recipient': '现场', 'expression': '我在这儿。'}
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
            assert len(requests) == 2 and '面向镜头，举手挥动。' in requests[0]['视觉观察与新采样']['慢看结果']
            assert requests[0]['观察到的互动'] == cue and '关注线索' not in requests[0]
            assert '书房' in requests[1]['视觉观察与新采样']['慢看结果']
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
    observation = '右侧的人开口接上刚才的问题，左侧的人低头看书。'
    store.publish('stone', frame, observation, model='test')
    store.add_evidence('stone', frame, [{'module':'face', 'frame':frame, 'observed_at':at, 'status':'completed',
        'result':{'faces':[{'object_id':'lux-id', 'certainty':'tentative', 'box':[.1,.2,.2,.4]},
                           {'object_id':'lin-id', 'box':[.7,.2,.9,.5]}]}}])
    # By the time ASR returns, the camera has moved on. Neither the latest
    # image nor the last completed scene is the face sample aligned to speech.
    later = store.add_frame('stone', photo.getvalue(), at+3, 'camera', capture_id='s')
    store.publish('stone', later, '两个人都已转过身。', model='test')
    candidates = []
    grounds = []
    class Gate(VoiceJEV):
        def decide_batch(self, subject_id, batch, context, delivery, **kwargs):
            candidates.extend([row['candidates'] for row in batch])
            grounds.extend([row.get('speaker_evidence', []) for row in batch])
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
    assert len(grounds[0]) == 1 and observation in grounds[0][0] and '同帧' in grounds[0][0]
    assert not any(grounds[1:])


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
            result = dict(zip(('route','expression','pending'),answer), recipient='现场')
            result['encounter'] = '对方似乎在请我看指向。'
            return ModelResponse(text=json.dumps(result), model='test')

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
            assert '上次对同一现场的理解' not in requests[0]
            assert requests[1]['上次对同一现场的理解'] == {
                '距本次采样秒数': 1.0, '匠石当时的判断': '对方似乎在请我看指向。'}
            assert requests[1]['上次仍待弄清'] == '他指的是哪条路？'
            assert requests[2]['近期已播问题与随后回应'][-1]['随后收到的原话'] == '对，左边。'
            assert '上次仍待弄清' not in requests[3] and c.pending_visual_question is None
            store.set_capture('stone','another-capture')
            frame = store.add_frame('stone',image(),time(),'browser',capture_id='another-capture')
            snap = store.publish('stone',frame,'另一个现场。',model='test')
            material, *_ = await c._scene_material(env,process.vision,snap)
            assert '上次对同一现场的理解' not in material
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('persona', ('wood', 'smith', 'suxipo', 'aqiu'))
def test_scene_handoff_preserves_the_previous_promise_for_initiative(process, tmp_path, persona):
    from types import SimpleNamespace
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models import ModelResponse
    from jshi.models.prompt import build_user
    from tests.test_vision import image

    process.style_packs.set('stone', persona)
    store = VisionStore(tmp_path / 'vision', VisionConfig())
    process.vision = SimpleNamespace(store=store, config=store.config)
    store.set_capture('stone', 'camera')
    promise = '我答应了小林，等她翻过纸盒，就帮她核对背面的型号。'
    observation = '面前的纸盒已翻面，外包装背面的标签露了出来。'
    requests = []

    class Gate:
        def generate(self, request):
            requests.append(request)
            return ModelResponse(model='test', text='{"route":"main","expression":"","pending":""}')

    async def run():
        async def send(message):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(Gate(), fallback_models=[]))
        try:
            c.jev_scene_store.append('previous', {'p': '匠石', 'basis': '已播出', 'text': promise})
            assert c.jev_scene_store.commit(c.jev_scene_store.snapshot(), promise)
            frame = store.add_frame('stone', image(), time(), 'browser', capture_id='camera')
            question = '对方是否已把纸盒的背面转过来？'
            snap = store.publish('stone', frame, observation, model='test', field={
                'initiative': '待观察核对：' + question, 'next_check': question})
            env = initiative_envelope(c.session_id, 'stone', contact=SimpleNamespace(snapshot=snap['id']),
                                      wake_context='有新的现场观察。', delivery_context='')
            await c._respond(env, c.epoch)
            assert len(requests) == 1 and promise in build_user(requests[0])
            import json
            field = json.loads(requests[0].input_text)
            assert field['待视觉核对'] == question and '关注线索' not in field
            subject_calls = [r for r in process.cognition.requests if r.purpose == 'subject_activity']
            assert len(subject_calls) == 1
            main = subject_calls[0]
            assert main.cognition_mode == 'initiative' and not main.input_items and not main.speaker
            user = build_user(main)
            assert user.count(promise) == 1 and observation in user
            assert '这是此前的交往' in user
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
            assert store.save_jev_background('stone', frames[2], '杯子回到了桌面。', frames[1:], at+1, 0,
                                             monotonic()+3, kind='change', history_frame=frames[1])
            speaker = SpeakerEvidence('anonymous')
            u = SceneUtterance('匠石，你看这个杯子', speaker, 0, 1000, input_id='speech',
                               recorded_start_at_ms=at*1000, recorded_end_at_ms=(at+2)*1000)
            _, record, _ = await c._judge((u,), speaker, False)
            assert record['judged'] and record['route'] == 'main', record
            assert [p['reference'] for p in record['input_parts'] if p['kind']=='image'] == [frames[0], frames[2]]
            assert record['visual_frames'] == ((frames[0], at), (frames[2], at+2))
            scene = record['environment_scene']
            assert scene['本批输入及新到的材料'][0]['条目'] == '言1'
            assert '待判断的视觉线索' not in scene['视觉观察与新采样']
            assert scene['视觉观察与新采样']['相较旧场的新观察'] == '杯子回到了桌面。'
            assert bool(c.wakeups.pending_contact()) == (not covered)
            request = model.requests[0]
            assert '本轮信封现场材料' in request.input_text and '言1' in request.input_text
            assert '相较旧场的新观察' in request.input_text and '慢看结果' in request.input_text
            assert '有人举起杯子' in request.input_text and 'V0' in request.system_extra
            assert not request.input_parts and all(frame not in request.input_text for frame in frames)
            if covered:
                from jshi.core.envelope_sources import speech_envelope
                c.enqueue_turn(speech_envelope(c.session_id, (u,), (u,), speaker, u.text, (record,)))
                await asyncio.wait_for(c.turn_queue.join(), 3)
                main = next(req for req in process.cognition.requests if req.purpose == 'subject_activity')
                assert '输入当时的信封现场材料' in main.transport_context and '言1' in main.transport_context
                assert '相较旧场的新观察' in main.transport_context and '杯子回到了桌面。' in main.transport_context
                assert any('信封中的快看涵盖本次最新采样' in fact for fact in main.perception_facts)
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


@pytest.mark.parametrize('case', ['fresh_brief', 'main', 'new_detection', 'capture_gap', 'changed', 'unmeasured',
                                  'no_visible_detail', 'new_field', 'switched_capture', 'during_review',
                                  'unclaimed', 'human_turn', 'moving_greeter', 'different_person', 'ambiguous_face'])
def test_late_scene_reopens_only_on_current_independent_evidence(process, tmp_path, monkeypatch, case):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models import ModelResponse
    from tests.test_vision import image

    config = VisionConfig()
    store = VisionStore(tmp_path/'vision', config)
    process.vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 'phone')
    now = time()
    age = 13 if case == 'new_detection' else 20
    original = store.add_frame('stone', image('red'), now-age, 'camera', capture_id='phone')
    def sample(color, at, *, changed=False, measured=True):
        frame = store.add_frame('stone', image(color), at, 'camera', capture_id='phone')
        if measured:
            store.add_evidence('stone',frame,[{'module':'local_detection','frame':frame,'observed_at':at,
                'status':'completed','result':{'detector':'yolo','comparable':True,'changed':changed,
                'detections':[{'class':'person','box':[.1,.1,.8,.8]}] if case!='no_visible_detail' else []}}])
        return frame
    if case != 'capture_gap':
        middle = sample('orange',now-11,changed=case in ('changed','moving_greeter','different_person','ambiguous_face'),
                        measured=case!='unmeasured')
    recent = sample('green',now-3)
    if case in ('moving_greeter','different_person','ambiguous_face'):
        for frame, at in ((original,now-age),(middle,now-11),(recent,now-3)):
            face = 'F2' if frame == recent and case == 'different_person' else 'F1'
            store.add_evidence('stone',frame,[{'module':'face','frame':frame,'observed_at':at,
                'status':'completed','result':{'faces':[{'face':face,'ambiguous':case=='ambiguous_face' and frame==middle}]}}])
    scope = store._brief_scope('stone',recent)
    if case in ('fresh_brief','main'):
        assert store.save_jev_background('stone',recent,'桌前有人在看一本打开的册子。',[recent],now-3,
            scope['start_seq'],monotonic()+4,kind='scene')
        sample('blue',now-.3)
    old_words = '对镜头举起右手挥动'
    slow = store.publish('stone',original,old_words,model='archived-deep',reason='scene_change',
                         field={'contact':old_words,'initiative':'朝镜头挥手'})
    requests = []
    class Gate:
        name = 'current-sample'
        def generate(self,request):
            packet = json.loads(request.input_text)
            requests.append(packet)
            if case == 'moving_greeter':
                assert packet['刚才发生的互动']['当时观察'] == old_words
                assert packet['刚才发生的互动']['距这次采样秒数'] == 17
                assert old_words not in str(packet['视觉观察与新采样'])
            else:
                assert old_words not in request.input_text
            if case == 'main':
                return ModelResponse(model=self.name,text='{"route":"main","expression":""}')
            if case == 'during_review':
                sample('yellow',time(),changed=True)
            return ModelResponse(model=self.name,text='{"route":"speak","recipient":"现场","expression":"要一起看看吗？"}')
    async def run():
        c = VoiceConversation(process,'stone',FakeCloud(),AsyncMock(),jev=VoiceJEV(Gate(),fallback_models=[]))
        c._direct_reply = AsyncMock()
        wakes = WakeQueue()  # Claim explicitly, as the speech polling loop would.
        c.wakeups = wakes
        capture = SimpleNamespace(accepting=True,capture_id='phone')
        arrival = VisualArrival(process,'stone',process.vision,SimpleNamespace(active=capture),
                                conversation=lambda:c,busy=lambda:False,text_wakes=WakeQueue())
        try:
            await arrival.deliver(slow,None)
            if case in ('capture_gap','changed','unmeasured','no_visible_detail','different_person','ambiguous_face'):
                assert not wakes.claim(allow_timer=False)
                return
            # This fresh review must not be paired with a new utterance as evidence of an old gesture.
            assert wakes.pending_contact() is None
            if case in ('unclaimed','human_turn'):
                assert wakes.pending['visual_contact'].review_anchor == recent
                if case == 'human_turn':
                    wakes.note_activity()
                else:
                    expires = wakes.pending['visual_contact'].expires
                    wakes.clock = lambda:expires+.01
                assert not wakes.claim(allow_timer=False) and not requests
                return
            batch = wakes.claim(allow_timer=False)
            assert len(batch)==1
            signal, = batch
            assert signal.snapshot==slow['id'] and signal.review_anchor==recent
            assert old_words not in signal.description
            await arrival.deliver(slow,None)
            assert 'visual_contact' not in wakes.pending
            if case == 'new_field':
                store.publish('stone',recent,'桌上的册子合上了。',model='deep',reason='periodic_refresh')
            elif case == 'switched_capture':
                store.set_capture('stone','another')
            env = initiative_envelope(c.session_id,'stone',contact=signal,wake_context=signal.description,
                                      delivery_context='',voice_delivery=True)
            handled,plan,returned=await c._respond_to_scene(env,c.epoch)
            assert handled == (case != 'main')
            assert len(requests)==int(case in ('fresh_brief','main','new_detection','during_review','moving_greeter'))
            assert c._direct_reply.await_count==int(case in ('fresh_brief','new_detection','moving_greeter'))
            if case in ('fresh_brief','main'):
                assert requests[0]['视觉观察与新采样']['本帧所见']=='桌前有人在看一本打开的册子。'
            if case=='main':
                from jshi.models.prompt import build_user
                assert returned.visual_context_fixed and not returned.visual_snapshot_id
                await asyncio.to_thread(process.experience,'stone','',envelope=returned,defer_write=True)
                request = next(r for r in process.cognition.requests if r.purpose=='subject_activity')
                assert '桌前有人在看一本打开的册子。' in build_user(request)
                assert not any(p.get('kind')=='image' for p in request.input_parts)
            if case=='new_detection':
                assert '检出' in str(requests[0]['视觉观察与新采样'])
        finally:
            await c.close()
    asyncio.run(run())


def test_visual_interaction_requires_its_frame_and_fresh_capture_while_the_sidebar_retains_it(tmp_path, monkeypatch):
    from jshi.situation import SituationStore
    from jshi.voice.situation import Evidence, read
    from types import SimpleNamespace
    situation = SituationStore(tmp_path/'subject.sqlite3')
    process = SimpleNamespace(situation=situation)
    at = time()
    words = '戴帽子的人给旁边的人递上一张纸。'
    situation.observe_space('stone','visit',scene=('desk',1),frame='original',snapshot='s1',at=at,
                            text='', interaction=words)
    refs = {'V1': Evidence('s1',at,related=('original',),visual=True)}
    def context(frame, session='visit'):
        return str(read(process,'stone',session,refs,interaction_frame=frame).material())
    monkeypatch.setattr('jshi.situation.store.time',lambda:at+2)
    assert words in context('original') and '2秒前' in context('original')
    assert words not in context('another-frame') and words not in context('original','another-session')
    monkeypatch.setattr('jshi.situation.store.time',lambda:at+12)
    assert words not in context('original')
    ui = situation.display('stone','visit')
    assert words not in str(ui['fields']) and words in str(ui['detail_fields'])


def test_slow_description_wakes_voice_poll_on_verified_new_sample(process, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import json
    from jshi.app.visual_arrival import VisualArrival
    from jshi.models import ModelResponse
    from tests.test_vision import image

    # Only the arrival notification can start this review during the test.
    monkeypatch.setattr('jshi.app.voice.AUTONOMOUS_POLL_SECONDS',60.)
    store = VisionStore(tmp_path/'vision',VisionConfig())
    process.vision = SimpleNamespace(store=store,config=store.config)
    store.set_capture('stone','phone')
    now=time()
    photo=image('gray')
    old=store.add_frame('stone',photo,now-17,'camera',capture_id='phone')
    store.add_frame('stone',photo,now-9,'camera',capture_id='phone')
    new=store.add_frame('stone',photo,now-1,'camera',capture_id='phone')
    scope=store._brief_scope('stone',new)
    assert store.save_jev_background('stone',new,'桌前的人正在翻页。',[new],now-1,scope['start_seq'],
                                     monotonic()+5,kind='scene')
    old_text='有人抬手挥动。'
    slow=store.publish('stone',old,old_text,model='deep',reason='scene_change',field={'initiative':old_text})
    requests=[]
    class Review:
        name='local-test'
        def generate(self,request):
            requests.append(json.loads(request.input_text))
            return ModelResponse(model=self.name,text='{"route":"speak","recipient":"现场","expression":"想一起看吗？"}')
    async def run():
        reply=asyncio.Event()
        async def send(event):
            if event['type']=='jev_reply':
                assert event['text']=='想一起看吗？'
                reply.set()
        conversation=VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(Review(),fallback_models=[]))
        try:
            arrival=VisualArrival(process,'stone',process.vision,SimpleNamespace(active=SimpleNamespace(
                accepting=True,capture_id='phone')),conversation=lambda:conversation,busy=lambda:False,text_wakes=WakeQueue())
            await arrival.deliver(slow,None)
            await asyncio.wait_for(reply.wait(),2)
            assert len(requests)==1 and requests[0]['视觉观察与新采样']['本帧所见']=='桌前的人正在翻页。'
            assert old_text not in str(requests[0]) and not process.cognition.requests
        finally:
            await conversation.close()
    asyncio.run(run())


def test_aborted_stale_visual_review_does_not_hold_voice_slow_work_or_requeue(process, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.models import ModelResponse, ResponseItem
    from tests.test_vision import image

    store = VisionStore(tmp_path / 'vision', VisionConfig())
    store.set_capture('stone', 'phone')
    process.vision = SimpleNamespace(store=store, config=store.config)

    async def run():
        gate = VoiceJEV(SimpleNamespace(generate=lambda req: ModelResponse(text='{"route":"quiet","expression":""}', model='t')),
                        fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=gate)
        try:
            env = InputEnvelope(
                session_id=c.session_id,
                input_id='voice-u1',
                source='microphone',
                parts=(InputPart('text', '那你认得我吗？'),),
                speaker=SpeakerEvidence('t1', 'OBJ-lux', 'lux', status='recognized', method='voiceprint_match'),
                voice_delivery=True,
            )
            key = (c.epoch, 1)
            work = c.slow_work.open(key, env)
            assert work.origin_source == 'microphone'
            frame_old = store.add_frame('stone', image(), time(), 'front', capture_id='phone')
            obs_old = store.publish('stone', frame_old, '同一人正对镜头。', reason='brief_contact',
                                    field={'contact': '同一人正对镜头。'}, model='local', make_current=False)
            store.set_capture('stone', 'other-camera')
            c.wakeups.offer('visual_contact', 'contact', '刚才有人面向镜头。', snapshot=obs_old['id'], ttl=30.0)
            batch = c.wakeups.claim(only_contact=True)
            assert batch
            await c._review_contact_during_work(batch)
            # 1) Active voice work is NOT poisoned into hold, and has no pending review left:
            assert work.disposition == 'keep' and not work.pending
            assert c._slow_delivery_allowed(key)
            # 2) Stale snapshot was marked stale so wakeups did NOT re-queue it for a 12s retry loop:
            assert 'visual_contact' not in c.wakeups.pending
            # 3) Held slow_candidates flushes and delivers as soon as pending review clears:
            env2 = replace(env, input_id='voice-u2')
            c.slow_work.begin_review(('rev-block',))
            await c._start_main_verbal(SimpleNamespace(turn_key=key, epoch=c.epoch, envelope=env2),
                                       (ResponseItem('verbal', '认得，你是lux。'),))
            assert (key, 'verbal') in c.slow_candidates
            await c.settle_slow_work(('rev-block',), {}, clear_missing=True)
            assert (key, 'verbal') not in c.slow_candidates
            assert c.delivery.current is not None
        finally:
            await c.close()

    asyncio.run(run())


@pytest.mark.parametrize('case', ['voice_non_departure', 'voice_departure', 'initiative_non_departure'])
def test_inconclusive_visual_review_never_decides_to_hold_voice_work(process, tmp_path, case):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.core.envelope_sources import initiative_envelope
    from jshi.models import ModelResponse
    from tests.test_vision import image

    store = VisionStore(tmp_path / 'vision', VisionConfig())
    store.set_capture('stone', 'phone')
    process.vision = SimpleNamespace(store=store, config=store.config)

    class InvalidGate:
        def generate(self, request):
            return ModelResponse(text='{"route":"quiet","expression":""}', model='test')

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), jev=VoiceJEV(InvalidGate(), fallback_models=[]))
        try:
            if case == 'initiative_non_departure':
                env = initiative_envelope(c.session_id, 'stone', contact=None, wake_context='门前有人。',
                                          delivery_context='', voice_delivery=True)
            else:
                env = InputEnvelope(
                    session_id=c.session_id,
                    input_id='voice-1',
                    source='microphone',
                    parts=(InputPart('text', '你认得我吗？'),),
                    speaker=SpeakerEvidence('t1', 'OBJ-lux', 'lux', status='recognized', method='voiceprint_match'),
                    voice_delivery=True,
                )
            key = (c.epoch, 1)
            work = c.slow_work.open(key, env)
            frame = store.add_frame('stone', image(), time(), 'front', capture_id='phone')
            field = ({'presence_change': 'not_detected', 'contact': '未检测到人，已离场。'}
                     if case == 'voice_departure' else {'contact': '画面未变。'})
            obs = store.publish('stone', frame, field['contact'], reason='brief_contact', field=field, model='local', make_current=False)
            c.wakeups.offer('visual_contact', 'c1', field['contact'], snapshot=obs['id'], ttl=30.0)
            batch = c.wakeups.claim(only_contact=True)
            await c._review_contact_during_work(batch)
            expected = 'hold' if case == 'initiative_non_departure' else 'keep'
            assert work.disposition == expected and not work.pending
        finally:
            await c.close()

    asyncio.run(run())


@pytest.mark.parametrize(('source', 'scope', 'respond'), [
    ('microphone', 'none', False), ('web_text', 'full', False), ('microphone', 'none', True)])
def test_independent_visual_response_needs_a_model_decision_and_current_evidence(process, tmp_path, source, scope, respond):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.models import ModelResponse
    from tests.test_vision import image

    store = VisionStore(tmp_path / 'vision', VisionConfig())
    store.set_capture('stone', 'phone')
    process.vision = SimpleNamespace(store=store, config=store.config)

    class PreemptingGate:
        def generate(self, request):
            return ModelResponse(text=json.dumps({
                'route': 'speak',
                'recipient': '现场',
                'expression': '蓝色这面我看到了。' if respond else '具体是谁把我建起来的，我自己也说不准。',
                'work_updates': {'W1': 'keep'},
                'work_target': '',
                'work_coverage': {'W1': {'scope': scope}},
                **({'work_interrupt': {'effect': 'respond', 'evidence': 'O1', 'reason': '对方正等我确认卡片正面。'}}
                   if respond else {}),
            }, ensure_ascii=False), model='test')

    async def run():
        send = AsyncMock()
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(PreemptingGate(), fallback_models=[]))
        c._direct_reply = AsyncMock(wraps=c._direct_reply)
        try:
            env = InputEnvelope(
                session_id=c.session_id,
                input_id='voice-who',
                source=source,
                parts=(InputPart('text', '你是谁帮你创建出来的？'),),
                speaker=SpeakerEvidence('t1', 'OBJ-lux', 'lux', status='recognized', method='voiceprint_match'),
                voice_delivery=True,
            )
            work = c.slow_work.open((c.epoch, 1), env)
            frame = store.add_frame('stone', image(), time(), 'front', capture_id='phone')
            cue = '对方把蓝色卡片翻过来。' if respond else '同一男子仍在画面前挥手。'
            obs = store.publish('stone', frame, cue, reason='brief_contact',
                                field={'contact': cue, 'initiative': '待观察核对：他还在场吗？'},
                                model='local', make_current=False)
            c.wakeups.offer('visual_contact', 'c2', '同一男子仍在画面前。', snapshot=obs['id'], ttl=30.0)
            batch = c.wakeups.claim(only_contact=True)
            await c._review_contact_during_work(batch)
            assert work.disposition == 'keep' and not work.pending
            assert c._direct_reply.await_count == int(respond)
            assert not work.coverage
        finally:
            await c.close()

    asyncio.run(run())


@pytest.mark.parametrize('case', ['busy', 'stale', 'expired', 'short', 'newer'])
def test_visual_queue_finishes_claim_without_replaying_obsolete_evidence(case):
    clock = [10.]
    queue = WakeQueue(clock=lambda: clock[0])
    queue.offer('visual_contact', 'old', 'old', snapshot='a', ttl=12 if case == 'short' else 20, urgent=True)
    batch = queue.claim(only_contact=True)
    if case == 'newer':
        queue.offer('visual_contact', 'new', 'new', snapshot='b', ttl=10)
    if case == 'expired':
        clock[0] += 20
    queue.finish(batch, success=False, stale_contact=case in ('stale', 'newer'))
    if case == 'busy':
        assert queue.pending_contact().snapshot == 'a'
        assert not queue.claim(only_contact=True)
        clock[0] += 12
        assert queue.claim(only_contact=True)[0].snapshot == 'a'
        return
    if case != 'newer':
        assert 'visual_contact' not in queue.pending
        queue.offer('visual_contact', 'new', 'new', snapshot='b', ttl=10)
    assert queue.claim(only_contact=True)[0].snapshot == 'b'
