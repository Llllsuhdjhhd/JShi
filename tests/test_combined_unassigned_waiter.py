"""One heard answer does not identify an anonymous follow-up as a new listener."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.app.voice_turn import VoiceTurnMixin
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.core.envelope_sources import speech_envelope
from jshi.voice.slow_work import SlowWork


KNOWN = SpeakerEvidence('a', 'owner', '甲', 'recognized', 'score_confirmation')
UNKNOWN = SpeakerEvidence('x', 'anonymous', '声音归属待定', 'unknown', 'unassigned_audio')
OTHER = SpeakerEvidence('b', 'other', '乙', 'recognized', 'score_confirmation')


def new_question(owner=KNOWN):
    registry = SlowWork()
    row = SceneUtterance('我来介绍一下房间？', owner, 0, 1, input_id='original')
    registry.open((0, 1), speech_envelope('s', [row], [], owner, row.text, ()))
    return registry


def ask(registry, iid='follow', speaker=UNKNOWN, text='你看到了吗？', *, mode='combined', overlap=False):
    question = SceneUtterance(text, speaker, 2, 3, overlap=overlap, input_id=iid)
    registry.begin_review([iid], force=iid in registry.reviewed)
    registry.settle([iid], {'W1': 'revise'}, links={iid: 'W1'}, utterances={iid: question},
                    inputs={iid: (speaker.label, text, speaker.object_id)})
    call = {'mode': mode, 'input_ids': [iid], 'work_target': 'W1', 'work_links': {'I1': 'W1'},
            'route': 'main', 'interaction': 'direct', 'judged': True}
    envelope = speech_envelope('s', [question], [], speaker, text, (call,))
    return registry.open((0, registry.highest_turn + 1), envelope)


def receive(registry, work, *, recipients=('owner',), receipt='reply', partial='', ack=False):
    work.note_playback(receipt, '看到了。', partial, acknowledgment=ack,
                       audience=[('看到了。', recipients)])
    registry.finish(work.key, delivered=True, recipients=set(recipients), receipt_key=receipt)


def test_owner_complete_does_not_create_another_person_or_consume_the_unidentified_input():
    registry = new_question()
    work = ask(registry)
    receive(registry, work)
    assert work.delivered and work.disposition == 'hold' and not work.closed
    assert set(work.waiters) == {'follow'} and not work.reply_waiters
    assert not work.answered_waiters and not registry.waiter_reviews
    # Both later turns have their own recipient and cannot revive the first question.
    for iid, text in [('computer', '电脑看清了吗？'), ('confirm', '程序就在这里运行。')]:
        work = ask(registry, iid, KNOWN, text)
        assert work.owner == KNOWN.object_id
        receive(registry, work, receipt=iid)
        assert work.disposition == 'hold' and set(work.waiters) == {'follow'}
        assert iid in registry.waiter_reviews and 'follow' not in registry.waiter_reviews
    # A correction of this exact source can establish a real listener.
    work = ask(registry, 'follow', OTHER)
    assert not work.deferred_waiters
    receive(registry, work, recipients=('other',), receipt='corrected')
    assert work.closed and registry.waiter_reviews['follow'].owner == 'other'


def test_another_known_listener_still_gets_a_revision_and_its_own_actual_receipt():
    registry = new_question()
    work = ask(registry)
    registry.begin_review(['other-turn'])
    registry.settle(['other-turn'], {'W1': 'keep'}, links={'other-turn': 'W1'},
                    inputs={'other-turn': ('乙', '我也想听。', 'other')})
    receive(registry, work)
    assert work.disposition == 'revise' and work.revised_by == ('other-turn',)
    host = SimpleNamespace(closed=False, epoch=0, session_id='s', turn_queue=asyncio.Queue())
    VoiceTurnMixin._queue_remaining_work(host, work)
    envelope, _ = host.turn_queue.get_nowait()
    assert envelope.speaker.object_id == 'other'
    following = registry.open((0, 3), envelope)
    assert following.owner == 'other'
    receive(registry, following, recipients=('other',), receipt='second')
    assert following.disposition == 'hold' and not following.closed
    assert set(following.waiters) == {'follow'} and not following.reply_waiters
    assert set(registry.waiter_reviews) == {'other-turn'}


@pytest.mark.parametrize('setup,options', [
    ({'mode': 'split'}, {}), ({'speaker': OTHER}, {}), ({'overlap': True}, {}),
    ({}, {'recipients': ('other',)}), ({}, {'partial': '还有'}), ({}, {'ack': True}),
    ({}, {'recipients': ('owner', 'other')}),
])
def test_cannot_defer_without_proof_of_this_question_and_owner_delivery(setup, options):
    registry = new_question()
    work = ask(registry, **setup)
    receive(registry, work, **options)
    assert not work.deferred_waiters and work.disposition == 'revise'
    assert set(work.waiters) == {'follow'} and not registry.waiter_reviews


def test_no_delivery_does_not_consume_waiter_and_newer_input_does_not_stand_in():
    registry = new_question()
    work = ask(registry)
    work.note_playback('partial', '', '刚开始。')
    registry.finish(work.key)
    assert set(work.waiters) == {'follow'} and not work.deferred_waiters
    later = ask(registry, 'new', KNOWN)
    receive(registry, later)
    assert later.disposition == 'revise' and later.revised_by == ('follow',)


def test_a_shared_scene_target_is_not_a_confirmed_owner():
    registry = new_question(SpeakerEvidence('room', 'scene', '现场', 'unknown', 'voice_scene'))
    work = ask(registry)
    receive(registry, work, recipients=('scene',))
    assert work.disposition == 'revise' and not work.deferred_waiters


def test_changed_transcript_is_not_deferred_by_a_receipt_for_the_earlier_words():
    registry = new_question()
    work = ask(registry)
    corrected = replace(work.waiter_sources['follow'], text='你听清了吗？')
    registry.begin_review(['follow'], force=True)
    registry.settle(['follow'], {'W1': 'keep'}, links={'follow': 'W1'}, utterances={'follow': corrected},
                    inputs={'follow': (UNKNOWN.label, corrected.text, UNKNOWN.object_id)})
    receive(registry, work)
    assert work.disposition == 'revise' and work.revised_by == ('follow',)
    assert work.waiters['follow'][1] == corrected.text and not work.deferred_waiters


@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('case', ['unknown', 'other', 'track', 'overlap', 'partial', 'ack', 'group', 'unconfirmed'])
def test_fresh_link_and_receipt_order_agree_on_who_is_still_waiting(late, case):
    registry = new_question(replace(KNOWN, status='provisional') if case == 'unconfirmed' else KNOWN)
    work = registry.current['W1']
    speaker = OTHER if case == 'other' else UNKNOWN
    if case == 'track':
        speaker = replace(UNKNOWN, object_id='another-track', method='unidentified')
    row = SceneUtterance('还有呢？', speaker, 10, 30, input_id='linked', overlap=case == 'overlap')
    registry.begin_review(['linked'])
    def link():
        registry.settle(['linked'], {'W1': 'keep'}, links={'linked': 'W1'}, utterances={'linked': row},
                        inputs={'linked': (speaker.label, row.text, speaker.object_id)})
    if not late:
        link()
    receive(registry, work, recipients=('owner', 'other') if case == 'group' else ('owner',),
            partial='未完' if case == 'partial' else '', ack=case == 'ack')
    if late:
        link()
    assert 'linked' in work.waiters and not registry.waiter_reviews
    if case == 'unknown':
        assert not work.reply_waiters and work.disposition == 'hold' and not work.resume_after_review
        assert work.waiter_sources['linked'] == row
    else:
        assert work.reply_waiters == ('linked',) and work.disposition == 'revise'
