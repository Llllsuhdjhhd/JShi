"""Use the real player protocol; hold the model after a complete first sentence."""
import asyncio
from dataclasses import replace
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from jshi.models.routing import ProviderModel
from jshi.skill.cognition import CognitionSkill
from jshi.voice.jev_prompts import DEEPSEEK_COMPACT_FRONT_EXAMPLE, DEEPSEEK_FRONT_EXAMPLE, FRONT_ORDER
from jshi.voice.speech_stream import SentenceFeed, consume_spoken, main_speech
from tests.test_slow_work_delivery import question
from tests.test_streaming import _request
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('stream', [False, True])
def test_deepseek_uses_original_json_request_without_prefill(stream, monkeypatch):
    from tests.test_jev_split_modes import run
    model = ProviderModel(dict(label='DeepSeek', protocol='chat', thinking_supported=True,
                          api_key='test', endpoint='https://api.deepseek.com/v1/chat/completions'),
                          'deepseek-v4-flash', 'off')
    req = run('split')[1].requests[0]
    tail = '{"route":"wait","front":null}'
    def fake(http):
        body = json.loads(http.data)
        assert http.full_url == 'https://api.deepseek.com/v1/chat/completions'
        assert [m['role'] for m in body['messages']] == ['system', 'user']
        assert body['messages'][0]['content'].count(FRONT_ORDER + DEEPSEEK_FRONT_EXAMPLE) == 1
        assert DEEPSEEK_FRONT_EXAMPLE not in body['messages'][1]['content']
        assert body['response_format'] == {'type':'json_object'}
        assert body['thinking']['type'] == 'disabled'
        if stream:
            return BytesIO(('data: '+json.dumps({'choices':[{'delta':{'content':tail}}]})+'\n\ndata: [DONE]\n').encode())
        return BytesIO(json.dumps({'choices':[{'message':{'content':tail}}]}).encode())
    monkeypatch.setattr(model, '_open', fake)
    result = ''.join(model.generate_stream(req)) if stream else model.generate(req).text
    assert result == tail


def test_only_deepseek_split_entry_gets_one_order_example():
    from jshi.models.base import _chat_payload
    from jshi.models.prompt import build_system
    from tests.test_jev_place_recall import judge
    from tests.test_jev_split_modes import run

    request = run('split')[1].requests[0]
    compact = judge('匠石，在吗？', '我在。')[2][0]
    for req, example, opening in (
        (request, DEEPSEEK_FRONT_EXAMPLE, '{"front":{"route":"self_reply","reply":"我在。",'),
        (compact, DEEPSEEK_COMPACT_FRONT_EXAMPLE, '{"front":"我在。",'),
    ):
        original = build_system(req)
        assert original.count(FRONT_ORDER) == 1 and example not in original
        assert '直答时把 front 放在第一项' in example and opening in example
        messages = json.loads(_chat_payload('deepseek-v4-flash', req))['messages']
        assert messages[0]['content'] == original.replace(FRONT_ORDER, FRONT_ORDER + example)
        for name in ('mlx-community/Qwen4-35B-A3B-4bit', 'gpt-4o'):
            assert build_system(req, model_name=name) == original
    for req in (run('combined')[1].requests[0], replace(request, purpose='subject_activity')):
        assert build_system(req, model_name='deepseek-v4-flash') == build_system(req)


@pytest.mark.parametrize('quick', [True, False])
@pytest.mark.parametrize('interrupt', [True, False])
def test_audio_before_second_sentence_and_one_playback(process, quick, interrupt):
    async def run():
        messages = []
        async def send(m):
            messages.append(m)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        feed = SentenceFeed(asyncio.get_running_loop(), quick=quick)
        key = (c.epoch, 1)
        turn = SimpleNamespace(envelope=question('结果呢？','one'),turn_key=key,epoch=c.epoch,
                               speech_feed=feed)
        c.slow_work.open(key,turn.envelope)
        c.reply_input_ids[key] = ['one']
        tasks = []
        def start(text):
            assert text == '温度是3.5度。'
            turn.verbal_claim = text
            if quick:
                c._early_claim = dict(turn_key=key, text=text, feed=feed)
                coro = c._start_plan((ResponseItem('verbal',text,('lux-id',)),),'lux-id',c.epoch,key)
            else:
                coro = c._begin_early_main(turn,text)
            tasks.append(asyncio.create_task(coro))
        try:
            header = ('{"front":{"route":"self_reply","reply":"' if quick else '{"mode":"respond","reply":"')
            first = header+'温度是3.5度。建'
            feed.read(first,start)
            async with asyncio.timeout(2):
                while not any(m['type']=='audio' for m in messages):
                    await asyncio.sleep(.005)
            d = c.delivery.current
            assert not d.generated and d.texts == ('温度是3.5度。',)
            if interrupt:
                c.delivery.stop()
            feed.read(first+'议穿外套！最后一句"',start)
            await asyncio.gather(*tasks)
            await asyncio.wait_for(c.tts_task,2)
            if not quick and not interrupt:
                await c._start_main_verbal(turn,(ResponseItem('verbal',feed.text,('lux-id',)),))
            assert len([m for m in messages if m['type']=='reply']) == 1
            assert not c.pending_plans
            chunks = [m for m in messages if m['type']=='audio']
            assert {m['reply_id'] for m in chunks} == {d.reply_id}
            assert [m['text'] for m in chunks] == (['温度是3.5度。'] if interrupt else
                                                     ['温度是3.5度。','建议穿外套！','最后一句'])
            if not interrupt:
                assert d.generated and len(d.targets)==3
                for i in range(3):
                    for phase in ('started','completed'):
                        await c.acknowledge(dict(reply_id=d.reply_id,segment=i,phase=phase))
                assert d.snapshot()['played_text']==feed.text
        finally:
            feed.close()
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('quick', [True,False])
def test_model_stream_only_publishes_complete_sentences(quick):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(),quick=quick)
        sent = []
        def chunks():
            yield '{"front":"' if quick else '{"mode":"respond","reply":"'
            yield '他说“你好。'
            assert not sent
            yield '”'
            assert sent == ['他说“你好。”']
            yield '第二句\\u3002'
            yield '余下内容","reason":"不念"}'
        class Provider:
            name='demo'
            def generate_stream(self, request):
                yield from chunks()
        if quick:
            consume_spoken(chunks(),sent.append,feed)
        else:
            with main_speech(feed):
                CognitionSkill(Provider()).run_stream(replace(_request(),persona_schema={'type':'object'}),
                                                       on_reply=sent.append)
        await asyncio.sleep(0)
        assert feed.closed and feed.more.get_nowait()=='第二句。'
        assert feed.more.get_nowait()=='余下内容'
        assert feed.more.get_nowait() is None and feed.more.empty()
    asyncio.run(run())


@pytest.mark.parametrize('quick', [True, False])
@pytest.mark.parametrize('prefix', ['', '我叫匠石。'])
def test_search_claim_checked_before_each_quick_sentence(quick, prefix):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick=quick)
        sent = []
        claim = '记录里没写是谁起的。'
        payload = {'front':prefix + claim} if quick else {'mode':'respond', 'reply':prefix + claim}
        raw = json.dumps(payload, ensure_ascii=False)
        assert consume_spoken(iter(raw), sent.append, feed) == raw
        await asyncio.sleep(0)
        if sent:
            while (item := feed.more.get_nowait()) is not None:
                sent.append(item)
        assert feed.closed and ''.join(sent) == feed.text == (prefix if quick else prefix + claim)
    asyncio.run(run())


@pytest.mark.parametrize('opening', ['名字取“匠石运斤”的典故。', '我再想想。', '创建我的是你。'])
def test_quick_opening_waits_for_claim_check_without_waiting_for_metadata(opening):
    async def run():
        for suffix in ('记录里没写是谁起的。', '这是你刚才说的。'):
            feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
            sent = []
            raw = '{"front":"' + opening
            feed.read(raw, sent.append)
            assert not sent
            feed.read(raw + suffix + '"', sent.append)
            assert feed.closed
            assert sent == ([] if suffix.startswith('记录') else [opening + suffix])
        feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
        sent = []
        feed.read('{"front":"我叫匠石。', sent.append)
        assert sent == ['我叫匠石。'] and not feed.closed
        feed.close()
    asyncio.run(run())


def test_actual_split_prompt_and_nested_order():
    from tests.test_jev_split_modes import run
    request = run('split')[1].requests[0]
    system, schema = request.system_extra.rsplit('JSON Schema：', 1)
    assert '先写 front：没有要说的话写 null' in system
    schema = json.loads(schema)
    assert next(iter(schema['properties'])) == 'front'
    assert 'front' not in schema['required']
    assert list(schema['properties']['front']['anyOf'][0]['properties'])[:2] == ['route','reply']


@pytest.mark.parametrize('quick,head', [
    (False, '{"mode":"respond","action":"微笑","reply":"'),
    (True, '{"front":{"route":"self_reply","level":3,"reply":"'),
])
def test_speech_after_other_fields(quick, head):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick=quick)
        sent = []
        feed.read(head+'First sentence. Next', sent.append)
        assert sent == ['First sentence.']
        feed.read(head+'First sentence. Next!"', sent.append)
        await asyncio.sleep(0)
        assert feed.more.get_nowait() == ' Next!'
        assert feed.more.get_nowait() is None
    asyncio.run(run())


@pytest.mark.parametrize('raw', [
    '{"mode":"think","reply":"不应念。',
    '{"mode":"respond","edit":[{"reply":"不应念。',
    '{"front":{"route":"main","reply":"不应念。',
])
def test_no_speech_without_direct_permission(raw):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick='front' in raw)
        feed.read(raw, pytest.fail)
        assert not feed.first
    asyncio.run(run())


@pytest.mark.parametrize('opening,closing', [
    ('"','"'),
    ('{"route":"self_reply","reply":"','","level":3}'),
])
def test_late_front_starts_on_first_sentence_without_waiting_for_closing_quote(opening, closing):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
        sent = []
        prefix = json.dumps({
            'participation': {'basis':'引用 "front" 和括号 }', 'verdict':'continue'},
            'items': [{'front':'不能播放。', 'reply':'不要播放。'}],
            'route':'prepare',
        }, ensure_ascii=False)[:-1] + ', "front":' + opening
        def chunks():
            yield from prefix
            assert not sent
            yield from '我在。'
            assert sent == ['我在。']
            yield from '你说。' + closing + '}'
        raw = consume_spoken(chunks(), sent.append, feed)
        assert raw == prefix + '我在。你说。' + closing + '}'
        assert sent == ['我在。'] and feed.text == '我在。你说。'
        await asyncio.sleep(0)
        assert feed.more.get_nowait() == '你说。'
        assert feed.more.get_nowait() is None
    asyncio.run(run())


def test_late_route_waits_for_permission_without_waiting_for_remaining_metadata():
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
        sent = []
        def chunks():
            yield '{"route":"prepare","front":{"reply":"可以。",'
            assert not sent
            yield '"route":"self_reply"'
            assert sent == ['可以。']
            yield ',"level":3}}'
        consume_spoken(chunks(), sent.append, feed)
        assert sent == ['可以。']
    asyncio.run(run())


@pytest.mark.parametrize('raw', [
    '{"route":"background","front":"不播。"}',
    '{"route":"wait","front":{"route":"self_reply","reply":"不播。"}}',
    '{"items":[{"front":"不播。"}],"front":null}',
    '{"route":"prepare","front":{"reply":"不播。","route":"main"}}',
    '{"route":"prepare","front":{"route":"main","reply":"不播。"}}',
])
def test_non_speech_entries_are_not_read_by_fallback(raw):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop(), quick=True)
        assert consume_spoken(iter(raw), pytest.fail, feed) == raw
        assert not feed.first
    asyncio.run(run())
