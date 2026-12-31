"""A visual review can reconsider a voice decision, but it must see who said what."""
import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse, ResponseItem
from jshi.recognition import ObjectProfile
from jshi.vision.config import VisionConfig
from jshi.vision.store import VisionStore
from jshi.voice.jev import BatchItem, InterruptDecision, VoiceJEV
from jshi.voice.volc import Transcript
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


def session(process, tmp_path):
    cfg = VisionConfig()
    store = VisionStore(tmp_path / 'vision', cfg)
    process.vision = SimpleNamespace(store=store, config=cfg)
    store.set_capture('stone', 'phone')
    at = time()
    frame = store.add_frame('stone', image(), at, 'phone', capture_id='phone')
    snap = store.publish('stone', frame, '甲向镜头举手。', model='test')
    c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
    env = InputEnvelope(c.session_id, 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=snap['id'])
    return c, env, snap, at


def heard(c, at, iid, speaker, text, start=0):
    row = SceneUtterance(text, speaker, start, start+700, input_id=iid, received_at_ms=at*1000,
                         recorded_end_at_ms=at*1000)
    c.input_records[iid] = {'transcript': Transcript(text, speaker.track_id, start, start+700, True, input_id=iid),
                            'received_at_ms': at*1000}
    return row


async def settle(c, lines, **overrides):
    record = dict(judged=True, interaction='none', route='background', control='keep',
                  input_ids=[line.input_id for line in lines])
    record.update(overrides)
    marks = [BatchItem(n, identity_only=True) for n in range(1, len(lines)+1)]
    await c._settle_judgment(lines, InterruptDecision('ignore'), record, marks, origin='speech')


def test_visual_request_keeps_voice_direction_and_speaker_per_input(process, tmp_path):
    async def run():
        owner = 'OBJ-' + 'b' * 32
        process.profiles.create(ObjectProfile(owner, '乙', status='confirmed'))
        c, env, snap, at = session(process, tmp_path)
        try:
            text = '有没有谁？'
            a = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            b = SpeakerEvidence('b', owner, '乙', 'provisional', 'jev_attribution')
            older = heard(c, at-10, 'voice-' + '1'*32, b, text)
            await settle(c, [older])
            # Same words from another person. Only I2 was selected for processing.
            side = heard(c, at-3, 'voice-' + '2'*32, b, text, 1000)
            addressed = heard(c, at-2, 'voice-' + '3'*32, a, text, 2000)
            await settle(c, [side, addressed], interaction='direct', route='main', process_refs=['I2'])
            assert 'entry_interaction' not in c.input_records[side.input_id]
            assert c.input_records[addressed.input_id]['entry_interaction'] == 'direct'
            assert owner not in c.human_interaction
            assert 'lux-id' in c.human_interaction
            mat, *_ = await c._scene_material(env, process.vision, snap)
            requests = []
            model = SimpleNamespace(generate=lambda request: ModelResponse(
                text='{"route":"speak","recipient":"现场","expression":"嗨！","encounter":"甲新向我挥手。"}',
                model='test'))
            plan = VoiceJEV(model, fallback_models=[]).visual_response('stone', mat, on_request=requests.append)
            assert plan.verbal_text() == '嗨！'
            request, = requests
            assert '新证据能独立说明原发言人' in request.system_extra
            assert all(token not in request.input_text for token in (owner, older.input_id, side.input_id, addressed.input_id))
            packet = json.loads(request.input_text)
            assert '同场邻近发言' not in packet
            rows = [r for r in packet['近期交谈和交付'].splitlines() if text in r]
            assert len(rows) == 3
            assert '乙（收到的原话，声音归属暂定' in rows[0] and '留作背景，未见指向匠石' in rows[0]
            assert '留作背景' in rows[1] and '指向匠石' not in rows[1]
            assert 'lux（收到的原话，声音归属确认' in rows[2] and '交主认知，指向匠石' in rows[2]
            assert packet['近期片场事件'][0]['语音当时判断'] == '留作背景，未见指向匠石'
            assert packet['近期片场事件'][0]['人物'] == '乙'
        finally:
            await c.close()
    asyncio.run(run())


def test_later_visual_review_matches_a_finished_answer_to_its_exact_voice_line(process, tmp_path):
    async def run():
        c, env, snap, at = session(process, tmp_path)
        try:
            speaker = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            line = heard(c, at-14, 'voice-' + '3'*32, speaker, '我没说是哪一场。')
            await settle(c, [line], interaction='direct', route='self_reply', process_refs=['I1'])

            async def packet():
                material, *_ = await c._scene_material(env, process.vision, snap)
                requests = []
                model = SimpleNamespace(generate=lambda _: ModelResponse(
                    text='{"route":"quiet","expression":""}', model='test'))
                VoiceJEV(model, fallback_models=[]).visual_response('stone', material, on_request=requests.append)
                request, = requests
                assert '已经回应过的纠正或打趣' in request.system_extra
                assert line.input_id not in request.input_text
                return json.loads(request.input_text)

            key = 'jev-early'
            c.reply_input_ids[key] = [line.input_id]
            c._remember_reply_origin(key, 'judgment', {line.input_id: 0})
            await c._start_plan((ResponseItem('verbal', '我问岔了。', ('lux-id',)),), 'lux-id', c.epoch, key)
            reply_id = c.delivery.current.reply_id
            await c.acknowledge(dict(reply_id=reply_id, segment=0, phase='started'))
            assert '对应答复已播完' not in (await packet())['近期交谈和交付']
            await c.acknowledge(dict(reply_id=reply_id, segment=0, phase='completed'))
            answer = await packet()
            assert '同场邻近发言' not in answer
            assert '对应答复已播完）：我没说是哪一场。' in answer['近期交谈和交付']
            assert next(r for r in answer['近期片场事件'] if r['内容'] == line.text)['已应答'] is True

            # Shared replies and changed transcripts cannot settle a particular line.
            c.reply_input_ids[key].append('other-input')
            assert '对应答复已播完' not in (await packet())['近期交谈和交付']
            c.reply_input_ids[key] = [line.input_id]
            await c._revise_transcript(Transcript('我说的是哪一场？', 'a', 0, 700, True,
                                                  replaces_input_ids=(line.input_id,)))
            await settle(c, c._latest_utterances([line]), interaction='direct', route='main', process_refs=['I1'])
            revised = await packet()
            assert '我说的是哪一场？' in revised['近期交谈和交付']
            assert '对应答复已播完' not in revised['近期交谈和交付']
        finally:
            await c.close()
    asyncio.run(run())


def test_visual_voice_follows_asr_revision_and_expires(process, tmp_path):
    async def run():
        c, env, snap, at = session(process, tmp_path)
        async def packet():
            mat, *_ = await c._scene_material(env, process.vision, snap)
            return mat
        try:
            a = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            line = heard(c, at-.5, 'a', a, '你好')
            await settle(c, [line])
            scope = process.vision.store._brief_scope('stone', snap['frame'])
            key = (scope['field_stream'], scope['start_seq'])
            c.recent_scene_voice = (key, at-.5, {'原话': '你好'}, 'a')
            await c._revise_transcript(Transcript('你好。', 'a', 0, 700, True, replaces_input_ids=('a',)))
            near = (await packet())['同场邻近发言']
            assert near['原话'] == '你好。' and near['语音当时判断'] == '留作背景，未见指向匠石'
            await c._revise_transcript(Transcript('匠石你好。', 'a', 0, 700, True, replaces_input_ids=('a',)))
            revised = await packet()
            assert '同场邻近发言' not in revised and '语音当时判断' not in str(revised)
            assert '匠石你好。' in revised['近期交谈和交付']
            await settle(c, c._latest_utterances([line]), interaction='direct', route='wait', pending_refs=['I1'])
            assert '等后文，指向匠石' in (await packet())['近期交谈和交付']
            c.input_records['a']['received_at_ms'] = (at-process.vision.config.recent_scene_seconds-1)*1000
            assert '语音当时判断' not in str(await packet())
        finally:
            await c.close()
    asyncio.run(run())


def test_cross_speaker_revision_never_inherits_direction(process, tmp_path):
    async def run():
        c, env, snap, at = session(process, tmp_path)
        try:
            a = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            b = SpeakerEvidence('b', 'input:b', '声音归属待定', 'unknown', 'unassigned_audio')
            first = heard(c, at-3, 'a', a, '谁')
            second = heard(c, at-1, 'b', b, '我', 1000)
            await settle(c, [first, second])
            await c._revise_transcript(Transcript('是我', 'a', 0, 1700, True, replaces_input_ids=('a','b')))
            assert all('entry_interaction' not in c.input_records[i] for i in ('a', 'b'))
            mat, *_ = await c._scene_material(env, process.vision, snap)
            assert '语音当时判断' not in str(mat)
            assert mat['近期交谈和交付'].count('修订后未对齐') == 2
            assert 'lux' not in mat['近期交谈和交付']
        finally:
            await c.close()
    asyncio.run(run())


def test_visual_response_discards_changed_source_during_generation(process, tmp_path):
    from threading import Event

    async def run():
        started, finish = Event(), Event()

        def generate(request):
            started.set()
            assert finish.wait(3)
            return ModelResponse(text='{"route":"speak","recipient":"现场","expression":"算我一个。"}',
                                 model='test')

        c, env, snap, at = session(process, tmp_path)
        c.jev = VoiceJEV(SimpleNamespace(generate=generate), fallback_models=[])
        c._direct_reply = AsyncMock()
        try:
            a = SpeakerEvidence('a', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            line = heard(c, at-3, 'a', a, '有没有谁')
            await settle(c, [line])
            review = asyncio.create_task(c._respond_to_scene(env, c.epoch))
            assert await asyncio.to_thread(started.wait, 2)
            await c._revise_transcript(Transcript('有没有水', 'a', 0, 700, True, replaces_input_ids=('a',)))
            finish.set()
            handled, plan, _ = await review
            assert handled and plan is None
            c._direct_reply.assert_not_awaited()
        finally:
            finish.set()
            await c.close()
    asyncio.run(run())
