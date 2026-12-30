"""Field questions across queueing, actual playback, reply attribution and retirement."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.app.visual_arrival import FocusItem
from jshi.models import ResponseItem
from jshi.sayhello import AudienceContext, OpportunityState, SayHelloCoordinator
from jshi.sayhello.visual import question_link
from jshi.situation import place_segments, field_journal as journal
from tests.test_place_dialogue import arrival, ready
from tests.test_place_grounding import live, finding, submit
from tests.test_place_segments import see, tell
from tests.test_field_speaker_attribution import spoken
from tests.test_voice import FakeCloud, process


def filed(live, tmp_path):
    coordinator = live.sayhello = SayHelloCoordinator(tmp_path / "registry.db")
    with live.store._transaction(write=True) as db:
        db.execute("""insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,sources,active,details)
                      values(7,'stone','s',1,'疑问','门口','谁在敲门？','',10,'[]',1,?)""",
                   (json.dumps({'空间核对': 'OBJ-lux'}),))
        row = dict(db.execute("select * from field_facts where id=7").fetchone())
    live._sync_field_questions_to_sayhello('stone','s',active_rows=[row],updated_at=10.)
    scene = AudienceContext(session_id='s', identified_object_ids=('OBJ-lux',), identity_confirmed=True)
    cue = FocusItem('question', 50, row['text'], 'field_q:7', raw=row)
    choice, _, _ = coordinator.arbitrate_visual_focus('stone', [cue], audience=scene, now=11.)
    return coordinator, row, scene, choice.opportunities[0]


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("words", ["谁在敲门？", "你好。", "谁在"])
def test_receipt_links_only_the_question_actually_played(live, tmp_path, monkeypatch, direct, words):
    coordinator, row, scene, opp = filed(live, tmp_path)
    pending = lambda: coordinator.registry.get(opp.opportunity_id)
    assert not pending().delivery_id
    tasks = []
    batch = (SimpleNamespace(source='visual_contact', opportunities=(opp,)),)
    voice = SimpleNamespace(
        subject_id='stone', session_id='s', process=SimpleNamespace(vision=SimpleNamespace(field_organizer=live)),
        reply_epochs={'spoken': 'turn'}, voice_timings={'turn': (0, dict(route='self_reply' if direct else 'main'))},
        wake_batches={'input': (batch,)},
        _background=lambda coro: tasks.append(asyncio.create_task(coro)),
        _settle_sayhello_delivery=lambda d: None, direct_reply_ids={'spoken'} if direct else set(),
        fast_memory_queue=None, _fast_field_recorded=set(), _fast_dialogue_meta={'turn': ('s', '', '', '')})
    voice._record_main_playback = lambda d: VoiceConversation._record_main_playback(voice, d)
    envelope = SimpleNamespace(input_id='input')
    VoiceConversation._tag_initiative(voice, envelope, voice.voice_timings['turn'][1], passive=False)
    delivery = SimpleNamespace(reply_id='spoken', state='completed' if words.endswith("？") else 'stopped',
                               snapshot=lambda: {'played_text': words})
    monkeypatch.setattr('jshi.app.voice.time', lambda: 12.)
    async def play():
        VoiceConversation._notify_fast_playback(voice, delivery, final=True)
        await asyncio.gather(*tasks)

    asyncio.run(play())
    if words != "谁在敲门？":
        assert not pending().delivery_id
        tell(live, 13, "你猜猜看")
        assert not pending().meta.get("field_reply_ref")
        return
    assert pending().meta['field_played_at'] == 12
    assert not coordinator.visual_current('stone', [opp], scene, now=13)
    tell(live, 13, "你猜猜看")
    assert pending().meta['field_reply_ref'] == 'speech:input-13'
    assert pending().state != OpportunityState.RESOLVED
    live._sync_field_questions_to_sayhello('stone', 's', active_rows=[row], updated_at=15)
    assert pending().meta['field_reply_at'] == 13
    with live.store._transaction(write=True) as db:
        db.execute("update field_facts set active=0,question_state='已解决' where id=7")
    live._sync_field_questions_to_sayhello('stone','s',closed_ids=[7],updated_at=16)
    assert pending().state == OpportunityState.RESOLVED
    assert coordinator.arbitrate_visual_focus(
        'stone', [FocusItem('question', 50, row['text'], 'field_q:7', raw=row)], audience=scene, now=20)[0] is None


@pytest.mark.parametrize('mode', ['other-speaker', 'late', 'break', 'provisional', 'session'])
def test_unrelated_speech_does_not_answer(live, tmp_path, mode):
    coordinator, _, _, opp = filed(live, tmp_path)
    live.record_dialogue_turn('stone','s','delivery',12,playback_confirmed=True,reply_text='谁在敲门？',
                              field_question=question_link(opp))
    t = 50 if mode == 'late' else 14
    speaker = 'luguang' if mode == 'other-speaker' else 'lux'
    utterance = spoken(t, speaker, '快递来了', 'provisional' if mode == 'provisional' else 'recognized')
    live.record_dialogue_turn('stone','other' if mode=='session' else 's','answer',t,utterances=[utterance],
                              speech_breaks=(13,) if mode=='break' else ())
    assert 'field_reply_ref' not in coordinator.registry.get(opp.opportunity_id).meta


@pytest.mark.parametrize('mode', ['answer', 'move', 'spontaneous'])
def test_inferred_question_follows_one_visit_and_one_picture(live, tmp_path, monkeypatch, mode):
    live.sayhello = SayHelloCoordinator(tmp_path / 'registry.db')
    see(live, 1, place_recall='unknown')
    target = see(live, 33, place_recall='unknown')
    ready(live, 33)
    item, wakes = arrival(live, [33], monkeypatch)
    item.sayhello = live.sayhello
    asyncio.run(item._offer_field_question_from_latest('s'))
    cue = wakes.pending_contact()
    opp, = cue.opportunities
    link = question_link(opp)
    pending = lambda: live.sayhello.registry.get(opp.opportunity_id)
    assert link['ref'].startswith('Qplace-') and link['version'] == target
    assert not link['target']
    assert live.sayhello.visual_current('stone', [opp], wakes.audience, now=33)
    assert not live.sayhello.visual_current('stone', [opp], AudienceContext(session_id='s'), now=33)
    assert not pending().delivery_id
    if mode == 'move':
        see(live, 34, place_relation='changed')
        assert pending().state == OpportunityState.RESOLVED
        live.record_dialogue_turn('stone', 's', 'stale', 35, reply_text='这里是什么地方？',
                                  playback_confirmed=True, place_target=cue.place_target, field_question=link)
        with live.store._transaction() as db:
            assert not db.execute("select * from field_place_answers").fetchall()
        return
    if mode == 'answer':
        live.record_dialogue_turn('stone','s','delivery',34,playback_confirmed=True,
                                  reply_text='这里是什么地方？',place_target=cue.place_target,field_question=link)
        assert pending().delivery_id == 'delivery'
    words = '这里是书房。'
    tell(live, 35, words)
    if mode == 'answer':
        assert pending().meta['field_reply_ref'] == 'speech:input-35'
    else:
        assert 'field_reply_ref' not in pending().meta
    submit(live, finding(words, scope='回答已播问题' if mode == 'answer' else '眼前', noun='书房', name='书房'))
    with live.store._transaction() as db:
        assert place_segments.owner(db, 'stone', target)['room']
    assert pending().state == OpportunityState.RESOLVED


@pytest.mark.parametrize('mode', ['before', 'withdraw', 'field_closed', 'listener_left', 'after_greeting', 'current'])
def test_cancel_between_generation_and_playback(live, tmp_path, process, mode):
    coordinator, _, scene, opp = filed(live, tmp_path)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        events = []

        class DelayedSpeech(FakeCloud):
            async def synthesize(self, text):
                if text == '谁在敲门？':
                    entered.set()
                    await release.wait()
                yield b'\0\0' * 10

        async def send(event):
            events.append(event)

        host = VoiceConversation(process, 'stone', DelayedSpeech(), send, session_id='s')
        original = getattr(process, 'vision', None)
        process.vision = SimpleNamespace(field_organizer=live)
        host.sayhello = coordinator
        host._current_audience = lambda **kw: scene
        host.voice_timings['turn'] = (11., {'field_question': question_link(opp)})
        text = ('你好。' if mode == 'after_greeting' else '') + '谁在敲门？'
        try:
            if mode == 'before':
                coordinator.resolve_field_questions('stone', [7], now=12.)
            await host._start_plan((ResponseItem('verbal', text, ('OBJ-lux',)),), 'OBJ-lux', host.epoch, 'turn')
            if mode == 'before':
                assert host.retired_turns['turn'] == 'field_question_no_longer_current'
                assert host.delivery.current is None
                return
            await asyncio.wait_for(entered.wait(), 3)
            if mode in ('withdraw', 'after_greeting'):
                coordinator.resolve_field_questions('stone', [7], now=12.)
            elif mode == 'field_closed':
                with live.store._transaction(write=True) as db:
                    db.execute("update field_facts set active=0 where id=7")
            elif mode == 'listener_left':
                host._current_audience = lambda **kw: AudienceContext(session_id='s')
            release.set()
            await asyncio.wait_for(host.tts_task, 3)
            sent = [event['text'] for event in events if event['type'] == 'audio']
            if mode == 'current':
                assert sent == ['谁在敲门？']
            else:
                assert sent == (['你好。'] if mode == 'after_greeting' else [])
                assert host.delivery.current.reason == 'field_question_no_longer_current'
                assert any(e['type'] == 'stop' and e['reply_id'] == host.delivery.current.reply_id for e in events)
            assert not coordinator.registry.get(opp.opportunity_id).delivery_id
        finally:
            release.set()
            process.vision = original
            await host.close()

    asyncio.run(run())


def test_attributed_text_feedback_can_reference_a_spoken_question(live, tmp_path):
    from jshi.voice.situation import Evidence
    coordinator, _, _, opp = filed(live, tmp_path)
    live.record_dialogue_turn('stone','s','delivery',12,playback_confirmed=True,reply_text='谁在敲门？',
                              field_question=question_link(opp))
    with live.store._transaction() as db:
        state = journal.snapshot(db, 'stone', 's')
    frozen = journal.questions(state, {}, 3000)
    question = next(iter(frozen['context']))
    answer = {'类型': '回答', '场版本': state['version'], '新证据': ['I1'], '进度': '已解决',
              '问题': question, '内容': '快递员', '记入': '现场人物'}
    refs = {'I1': Evidence('text-answer', 13, people=('OBJ-lux',), text='是快递员')}
    live.feedback('stone', 's', '慢思考', 'evt', {'field_state': state}, frozen, refs, [answer])
    current = coordinator.registry.get(opp.opportunity_id)
    assert current.meta['field_reply_ref'] == 'text-answer'
    assert current.state != OpportunityState.RESOLVED
