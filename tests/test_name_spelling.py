import asyncio

import pytest

from jshi.recognition import CarrierEntry
from jshi.recognition.acquaintance import acquaintance_store
from jshi.voice.name_spelling import acquaintance_material, clarified_name
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize(('text','expected'), [
    ('是信任的信。','陆信'), ('不是兴，是信任的信。','陆信'),
    ('我名字里是高兴的兴。','陆兴'), ('大陆的陆，信任的信。','陆信'),
    ('大陆的陆。',''), ('陆信',''), ('是啊',''), ('是信任的信吗？',''),
    ('朋友叫陆信，是信任的信。',''), ('是高兴的兴还是信任的信？',''),
    ('那个店叫陆兴，是高兴的兴。',''), ('他告诉我名字，信任的信。',''),
])
def test_spoken_word_distinguishes_candidate_character(text, expected):
    assert clarified_name(text, ('陆兴','陆信')) == expected


def ambiguity(process):
    state = acquaintance_store(process)
    for n, name in enumerate(('陆兴', '陆信')):
        state.record_name_claim('stone', 'prior', str(n), name, '我叫'+name+'。', 'explicit_self_introduction',
                                person='lux-id', certainty='confirmed')
    assert state.spelling_options('stone','lux-id') == ('陆兴','陆信')
    return state


@pytest.mark.parametrize(('known_label', 'transcription', 'result'), [
    ('陆星', '我叫陆兴，高兴的兴。', '陆兴'),
    ('陆星', '我叫陆信，高兴的兴。', '陆兴'),
    ('陆星', '我叫陆信，我朋友叫陆兴，高兴的兴。', ''),
    ('lux', '我叫陆兴，高兴的兴。', ''),
])
def test_first_microphone_declaration_can_already_establish_spelling(process, known_label, transcription, result):
    from jshi.app.voice import VoiceConversation
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry
    process.profiles.rename('lux-id', known_label)
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:known'))
    state = acquaintance_store(process)
    async def run():
        async def send(_): pass
        gate = VoiceJEV(Model([entry('background','keep')]),mode='split',fallback_models=[])
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=gate,input_pause_s=.01)
        try:
            await c.accept(Transcript(transcription,'speaker',0,1500,True,voiceprint_id='known',
                                      confidence=.95,input_id='first'))
            await asyncio.wait_for(c.queue.join(),4)
            claim = state.name_claim('stone',c.session_id,'first')
            assert claim['original_text'] == transcription
            assert (claim['name'] if claim['basis']=='spelling_confirmation' else '') == result
            if result:
                assert state.context('stone','lux-id')['confirmed_name_spelling'] == result
                state.record_name_claim('stone','next','later','陆信','我叫陆信。','explicit_self_introduction',
                                        person='lux-id',certainty='confirmed')
                assert not state.spelling_options('stone','lux-id')
        finally:
            await c.close()
    asyncio.run(run())


def test_current_person_can_explicitly_correct_verified_character(process):
    from jshi.voice.name_spelling import confirm_spelling
    state = acquaintance_store(process)
    state.record_name_claim('stone','one','text','陆兴','我叫陆兴','text_self_report',
                            person='lux-id',certainty='confirmed')
    assert not state.spelling_options('stone','lux-id')
    def hear(line):
        return confirm_spelling(state,'stone','two',line,'lux-id',line)
    assert not hear('她的名字是信任的信。')
    assert not hear('是信任的信。')
    assert hear('我的名字最后一个字是信任的信。') == '陆信'
    assert state.context('stone','lux-id')['reported_name'] == '陆信'
    assert not state.spelling_options('stone','lux-id')


def test_spoken_question_waits_for_delivery_then_same_person_can_settle_spelling(process):
    from jshi.app.voice import VoiceConversation
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry, main_preparation
    state = ambiguity(process)
    assert 'reported_name' not in acquaintance_material(state,'stone','lux-id')
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:known'))
    turn = entry(front={'route':'main','level':2})
    model = Model([turn, main_preparation(), turn, main_preparation()])
    async def run():
        async def send(_): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(model, mode='split', fallback_models=[]),
                              input_pause_s=.01)
        try:
            question = c.delivery.begin('你的名字最后一个字怎么写？','lux-id')
            receipt = dict(reply_id=question.reply_id, segment=0)
            await c.acknowledge(dict(receipt, phase='started'))
            assert '已向本人问过' not in acquaintance_material(state,'stone','lux-id')['name_spelling_question']
            await c.acknowledge(dict(receipt, phase='completed'))
            assert '已向本人问过' in acquaintance_material(state,'stone','lux-id')['name_spelling_question']
            assert len([r for r in state.events('stone','lux-id') if r['kind']=='name_spelling_asked']) == 1
            for i, text in enumerate(('对。','是信任的信。')):
                await c.accept(Transcript(text,'speaker',i*1000,(i+1)*1000,True,voiceprint_id='known',
                                          confidence=.95,input_id='response'+str(i)))
                await asyncio.wait_for(c.queue.join(),4)
                if i == 0:
                    assert state.spelling_options('stone','lux-id')
                    material = next(r for r in model.requests if r.purpose=='voice_jev_entry').input_text
                    assert '已向本人问过' in material and '又名陆兴' not in material
                    await asyncio.wait_for(c.turn_queue.join(),4)
            assert not state.spelling_options('stone','lux-id')
            assert state.context('stone','lux-id')['reported_name'] == '陆信'
            assert state.name_claim('stone',c.session_id,'response1')['basis'] == 'spelling_confirmation'
            assert c.input_records['response1']['has_name_claim']
            state.record_name_claim('stone','next','future','陆兴','我就是陆兴啊。','explicit_self_introduction',
                                    person='lux-id',certainty='confirmed')
            assert not state.spelling_options('stone','lux-id')
            assert process.profiles.get('lux-id').aliases == ('陆信',)
        finally:
            await c.close()
    asyncio.run(run())


def test_written_spelling_question_and_bare_answer_on_real_text_route(process):
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    from jshi.voice.direct_reply import reply_state
    from jshi.voice.jev import VoiceJEV
    from tests.test_voice_control import ScriptedControl
    state = ambiguity(process)
    first = process.experience('stone','你好',object_ref='lux',objects={'lux':'lux-id'})
    reply_state(process).prime('stone',first)
    gate = ScriptedControl({'route':'self_reply','reply':RAW_SPELLING_REPLY},'redirect')
    async def run():
        async with TestClient(TestServer(create_app(process,'stone',VoiceConfig(''),jev=VoiceJEV(gate,mode='legacy')))) as client:
            headers = {'Origin':str(client.make_url('')).rstrip('/')}
            for text in ('你想问什么？','陆信'):
                response = await client.post('/text-input',headers=headers,json={'object_id':'lux-id','text':text})
                assert response.status == 200, await response.text()
                if text != '陆信':
                    assert (await response.json())['reply'] == FINISHED_SPELLING_REPLY
                    assert '已向本人问过' in acquaintance_material(state,'stone','lux-id')['name_spelling_question']
            assert state.context('stone','lux-id')['reported_name'] == '陆信'
            assert not state.spelling_options('stone','lux-id')
    asyncio.run(run())


RAW_SPELLING_REPLY = '陆兴，我记得你。正好问一句，你名字里“兴”是哪个兴？之前听写出来有过不同的字，想跟你确认一下。'
FINISHED_SPELLING_REPLY = '我记得你。正好问一句，你名字的最后一个字，能用它组个词吗？之前听写出来有过不同的字，想跟你确认一下。'


@pytest.mark.parametrize(('raw', 'polished'), [
    (RAW_SPELLING_REPLY, FINISHED_SPELLING_REPLY),
    ('陆信，你的名字是陆信还是陆兴？', '你名字的最后一个字，能用它组个词吗？'),
    ('陆兴，你名字里是高兴的兴，还是信任的信？', '你名字里是高兴的兴，还是信任的信？'),
    ('陆兴，你名字里是哪个兴？方便用它组个词吗？', '你名字里是哪个兴？方便用它组个词吗？'),
    ('陆兴，你名字里是哪个信，是单人旁吗？', '你名字里是哪个信，是单人旁吗？'),
    ('陆兴，我记得你。明天见。', '陆兴，我记得你。明天见。'),
    ('陆兴，她的名字是哪个兴？', '陆兴，她的名字是哪个兴？'),
    ('陆兴，你的名字里最喜欢哪个字？', '陆兴，你的名字里最喜欢哪个字？'),
])
def test_spelling_question_edits_only_its_unsupported_vocative_and_ambiguous_question(raw, polished):
    from jshi.voice.name_spelling import finish_spelling_question
    assert finish_spelling_question([raw], ('陆信','陆兴')) == [polished]
    assert finish_spelling_question([raw], ()) == [raw]


@pytest.mark.parametrize('route', ['self_reply', 'main'])
def test_field_replayed_spelling_question_matches_page_tts_history_and_receipt(process, route):
    from jshi.app.voice import VoiceConversation
    from jshi.models import ModelResponse, ResponseItem, ResponsePlan
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry, main_preparation, preparation
    from tests.test_quick_situation import question

    ambiguity(process)
    state = acquaintance_store(process)
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint','volc:known'))
    intent = question('ask', text='对方名字里听成兴的字怎么写？')
    gate_data = entry(front=preparation(route=route,level=3,reply=RAW_SPELLING_REPLY if route=='self_reply' else ''))
    if route == 'self_reply':
        gate_data['question_update'] = intent
    model = Model([gate_data, main_preparation()])
    saved = process.cognition.generate
    def generate(request):
        if request.purpose != 'subject_activity':
            return saved(request)
        process.cognition.requests.append(request)
        return ModelResponse(model='replay',response_plan=ResponsePlan('respond',items=(
            ResponseItem('verbal',RAW_SPELLING_REPLY),)),question_update=intent)
    process.cognition.generate = generate

    async def run():
        events = []
        async def send(event):
            events.append(event)
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=VoiceJEV(model, mode='split',fallback_models=[]),
                              input_pause_s=.01)
        try:
            await c.accept(Transcript('匠石，你还记得我吗？','one',0,1200,True,voiceprint_id='known',
                                      confidence=.95,input_id='ask-me'))
            await asyncio.wait_for(c.queue.join(),5)
            await asyncio.wait_for(c.turn_queue.join(),5)
            for _ in range(100):
                if any(e.get('type')=='audio_end' for e in events):
                    break
                await asyncio.sleep(.01)
            assert any(r.purpose=='subject_activity' for r in process.cognition.requests) == (route=='main')
            d = c.delivery.current
            assert d and ''.join(d.texts) == FINISHED_SPELLING_REPLY, events[-5:]
            page = next(e for e in events if e.get('type') == 'reply' and e['reply_id'] == d.reply_id)
            assert page['text'] == FINISHED_SPELLING_REPLY
            assert ''.join(e['text'] for e in events if e.get('type')=='audio') == FINISHED_SPELLING_REPLY
            if route=='self_reply':
                assert next(e for e in events if e.get('type')=='jev_reply')['text'] == FINISHED_SPELLING_REPLY
            else:
                assert process.last_model_response.response_plan.verbal_text() == FINISHED_SPELLING_REPLY
            for n in range(len(d.texts)):
                for phase in ('started','completed'):
                    await c.acknowledge(dict(reply_id=d.reply_id,segment=n,phase=phase))
            delivered = [e for e in state.events('stone','lux-id') if e['kind']=='name_spelling_asked']
            assert delivered and '组个词' in delivered[-1]['payload']['text']
            with state.connect() as db:
                events = db.execute('SELECT action,spoken FROM situation_question_events ORDER BY at').fetchall()
            assert ('ask',FINISHED_SPELLING_REPLY) in events and ('asked','') in events
        finally:
            await c.close()
    asyncio.run(run())
