"""Short ASR finals may be evidence for one request without becoming one speaker."""
import asyncio
import json
from dataclasses import replace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.voice.contracts import TimedWord, Transcript
from jshi.voice.entry_queue import continuation_prefix, remember_fragment
from jshi.voice.jev import VoiceJEV
from jshi.voice.speaker_evidence import compare_evidence
from tests.test_jev_split_modes import Model, entry
from tests.test_voice import FakeCloud, process


def fragment(text, iid, start, end, track='0', **kw):
    kw.setdefault('words', (TimedWord(text[:-1], start, end),))
    raw = Transcript(text, track, start, end, True, input_id=iid, **kw)
    part = replace(raw, track_id='unidentified-' + str(start), identity_uncertain=True)
    return compare_evidence(raw, (part,))[0]


@pytest.mark.parametrize('mode,route,status,head,tail,gap', [
    ('combined', 'wait', 'incomplete', '快要。', '元旦了，对吧？', 910),
    ('combined', 'background', 'uncertain', '你知道。', '我现在在哪里吗？', 650),
    ('combined', 'wait', 'incomplete', '嗯，但是今年好像。', '寒潮特别严重。', 1530),
    ('split', 'wait', 'incomplete', '快要。', '元旦了，对吧？', 910),
])
def test_two_arrivals_preserve_audio_and_raw_words(process, mode, route, status, head, tail, gap):
    async def run():
        messages = []

        async def send(message):
            messages.append(message)

        item = {'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '不能确认人物'}
        first = entry(route, 'keep', items=[item], utterance_complete=status,
                      interaction='none' if route == 'background' else 'uncertain')
        count = 2 if mode == 'combined' else 1
        second = entry('background', 'keep', interaction='none',
                       items=[dict(item, i=i + 1) for i in range(count)])
        field = 'preparation' if mode == 'combined' else 'front'
        model = Model([{**first, field: None}, {**second, field: None}])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode=mode, fallback_models=[]))
        try:
            await c.accept(fragment(head, 'head', 100, 400, words=(TimedWord(head[:-1], 100, 400),)))
            await asyncio.wait_for(c.queue.join(), 4)
            await c.accept(fragment(tail, 'tail', 790, 2900, words=(TimedWord(tail[:-1], 400 + gap, 2600),)))
            await asyncio.wait_for(c.queue.join(), 4)
            assert not any(m['type'] == 'notice' and '语音轮次失败' in m.get('text', '') for m in messages)
            joins = [m for m in messages if m['type'] == 'voice_continuation_join']
            assert len(model.requests) == 2
            assert c.input_records['head']['transcript'].text == head
            assert [(u.input_id, u.text, u.start_ms, u.end_ms) for u in c.scene] == [
                ('head', head, 100, 400), ('tail', tail, 790, 2900)]
            request = model.requests[1].input_text
            rows = json.loads(request.split('【当前输入】', 1)[1].split('【', 1)[0].strip())
            if mode == 'combined':
                assert joins == [dict(type='voice_continuation_join', input_ids=['head', 'tail'],
                                      text=head[:-1] + tail)]
                assert [(row['evidence_ref'], row['text']) for row in rows] == [('I1', head[:-1]), ('I2', tail)]
                assert rows[0]['track'] != rows[1]['track'] and rows[0]['p'] == 'unknown'
                assert 'head' not in c.jev_pending_inputs
            else:
                assert not joins and [row['text'] for row in rows] == [tail]
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('reason', [
    'speaker', 'overlap', 'provider', 'conflict', 'revision', 'answered', 'generation',
    'long_pause', 'no_words', 'intervening', 'played', 'complete', 'stop', 'question', 'stale', 'no_track',
    'control', 'background_pause', 'late_recheck',
])
def test_fragment_boundaries(reason):
    a = fragment('我刚想到。' if reason != 'question' else '你好吗？', 'a', 0, 600)
    b = fragment('另一个办法。', 'b', 700, 1500)
    speaker = SpeakerEvidence('a', 'first', status='recognized')
    if reason == 'long_pause':
        b = fragment(b.text, 'b', 3200, 4100)
    if reason == 'background_pause':
        b = fragment(b.text, 'b', 1900, 2800)
    if reason == 'overlap':
        b = replace(b, overlap=True)
    if reason == 'provider':
        b = fragment(b.text, 'b', 700, 1500, track='1')
    if reason == 'conflict':
        a, b = replace(a, voiceprint_id='x'), replace(b, voiceprint_id='y')
    if reason == 'no_words':
        a = replace(a, words=())
    if reason == 'no_track':
        a, b = replace(a, identity_note=''), replace(b, identity_note='')
    u = SceneUtterance(a.text, speaker, 0, 600, input_id='a', received_at_ms=1600)
    v = SceneUtterance(b.text, replace(speaker, object_id='second') if reason == 'speaker' else speaker,
                       b.start_ms, b.end_ms, input_id='b', received_at_ms=2500)
    records = {'a': {'transcript': a}, 'b': {'transcript': b}}
    remember_fragment(u, records['a'], dict(judged=True,
                      route='background' if reason == 'background_pause' else 'wait',
                      collection_trigger={'control':'active_control', 'late_recheck':'silence_recheck'}.get(reason, 'ready'),
                      control='stop' if reason == 'stop' else 'keep',
                      utterance_complete='complete' if reason == 'complete' else 'incomplete',
                      stale_causes=['revision'] if reason == 'stale' else []),
                      pending=True, single=True)
    if reason == 'generation':
        records['b']['input_generation'] = 2
    if reason == 'revision':
        records['a']['revision_version'] = 1
    scene = [u, replace(u, input_id='other'), v] if reason == 'intervening' else [u, v]
    assert not continuation_prefix([v], scene, records, lambda _: reason == 'answered',
                                   2200 if reason == 'played' else None)


def test_silence_recheck_can_maintain_but_not_invent_a_continuation():
    a = fragment('那下周。', 'a', 10, 300)
    b = fragment('你还来吗？', 'b', 690, 1300)
    speaker = SpeakerEvidence('a', 'first', status='recognized')
    u = SceneUtterance(a.text, speaker, 10, 300, input_id='a')
    v = SceneUtterance(b.text, speaker, 690, 1300, input_id='b')
    state = {'transcript': a}
    for trigger in ('ready', 'silence_recheck'):
        remember_fragment(u, state, dict(judged=True, route='wait', collection_trigger=trigger,
                          utterance_complete='incomplete'), pending=True, single=True)
    records = {'a': state, 'b': {'transcript': b}}
    assert continuation_prefix([v], [u, v], records, lambda _: False) == [u]
