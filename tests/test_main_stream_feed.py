"""Slow speech must be a prefix of one approved plan, regardless of model chunks."""
import asyncio
import json

import pytest

from jshi.voice.delivery import sentences
from jshi.voice.speech_stream import SentenceFeed


def response(text):
    return json.dumps({
        'unsaid': '不念。',
        'need': {'mode': 'respond', 'reply': '不能念。'},
        'mode': 'respond',
        'reply': text,
        'reason': '也不念。',
    })


async def drain(feed):
    await asyncio.sleep(0)
    parts = []
    while not feed.more.empty():
        parts.append(feed.more.get_nowait())
    return parts


@pytest.mark.parametrize('width', [1, 3, 13, 1000])
@pytest.mark.parametrize('parts', [
    ('他说“现在几度？只有3.5度。”', '先穿好外套！', '还有围巾'),
    ('他说"请听。还没说完！"', '再确认一下。'),
    ('谢谢（还有“好的。”这句）。', '明天见。'),
    ('有两件事：\n先回家。', '然后吃饭。'),
    ('请带上[这句话。不只一句。]', '谢谢。'),
    ('Dr. Liu saw 3.5 degrees.', ' Next sentence!', ' Final words'),
    ('我在这里。', '\n第二段。', '最后一段没有句号'),
])
def test_chunk_boundaries_do_not_change_spoken_text(width, parts):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        first = []
        raw = response(''.join(parts))
        for offset in range(0, len(raw), width):
            feed.read(raw[:offset + width], first.append)
        feed.close()
        assert feed.closed and feed.first == parts[0] and first == [parts[0]]
        assert feed.text == ''.join(parts)
        rest = await drain(feed)
        assert rest == [*parts[1:], None]
        played = [*sentences(feed.first)]
        for part in rest[:-1]:
            played.extend(sentences(part, continuation=True))
        assert tuple(played) == parts
        assert ''.join(sentences(feed.text)) == feed.text
    asyncio.run(run())


@pytest.mark.parametrize('raw', [
    '{"mode":"wait","reply":"不播。"}',
    '{"mode":"think","reply":"不播。"}',
    '{"reply":"不播。","mode":"ignore"}',
    '{"mode":"respond","reply":"不播。","mode":"ignore"}',
    '{"mode":"respond","reply":"不播。","reply":null}',
    '{"mode":"respond","reply":"不播。","reply":"也不播。"}',
    '{"mode":"respond","tool":{"reply":"不播。"}}',
    '{"mode":"respond","action":[{"reply":"不播。"}],"reply":null}',
])
def test_only_an_unambiguous_top_level_answer_can_start(raw):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        feed.read(raw, pytest.fail)
        feed.close()
        assert not feed.first and not feed.text and not await drain(feed)
    asyncio.run(run())


@pytest.mark.parametrize('reviewed, expected', [
    ('先说这句。后来改为这一句。', ['后来改为这一句。', None]),
    ('重新生成的另一份回答。', [None]),
    ('先说这句。', [None]),
    ('', [None]),
])
def test_guard_blocks_unapproved_suffix_until_final_review(reviewed, expected):
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        offered = []
        feed.guard = lambda text: offered.append(text) or text == '先说这句。'
        first = []
        # One model packet containing multiple candidate sentences.
        await asyncio.to_thread(feed.read, response('先说这句。待核对。不能抢播。'), first.append)
        feed.read(response('先说这句。更多新话。'), pytest.fail)
        feed.close()
        assert offered == ['先说这句。', '先说这句。待核对。']
        assert first == ['先说这句。'] and feed.text == first[0]
        assert feed.held and not feed.closed and not await drain(feed)
        feed.resolve(reviewed)
        feed.resolve('先说这句。重复的最终结果。')
        feed.close()
        feed.read(response('晚到的片段。'), pytest.fail)
        assert await drain(feed) == expected
        assert feed.closed and not feed.held
        assert feed.text == (reviewed if reviewed.startswith(first[0]) else first[0])
    asyncio.run(run())


def test_hold_first_leaves_the_whole_plan_to_normal_delivery():
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        feed.guard = lambda _: False
        feed.read(response('第一句就需要复核。'), pytest.fail)
        feed.close()
        assert feed.held and not feed.closed and not feed.first
        feed.resolve('只走完整答复。')
        assert feed.closed and not feed.first and not feed.text and not await drain(feed)
    asyncio.run(run())


def test_incomplete_reply_stops_without_flushing_fragments_or_late_tokens():
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        first = []
        raw = '{"mode":"respond","reply":"已送达。这是半句'
        feed.read(raw, first.append)
        assert first == ['已送达。'] and not feed.closed
        feed.resolve('')
        feed.read(raw + '。"}', pytest.fail)
        assert feed.text == first[0] and await drain(feed) == [None]
    asyncio.run(run())


def test_separately_tokenized_exclamation_does_not_replay_or_make_a_tts_segment():
    async def run():
        feed = SentenceFeed(asyncio.get_running_loop())
        first = []
        raw = '{"mode":"respond","reply":"你好吗？'
        feed.read(raw, first.append)
        feed.read(raw + '！"}', first.append)
        assert first == ['你好吗？']
        assert feed.text == '你好吗？！' and await drain(feed) == [None]
    asyncio.run(run())
