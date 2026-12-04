from collections import deque
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.voice.entry_queue import take_group


def group(iid, stamp):
    utterance = SceneUtterance('一句话', SpeakerEvidence(track_id='speaker'), 0, 100, input_id=iid)
    return {'current': [utterance], 'track_id': 'speaker', 'queued': 0,
            'queued_at': stamp, 'collection_trigger': 'revision', 'expression_complete': None}


def test_revision_uses_its_own_enqueue_clock(monkeypatch):
    conversation = VoiceConversation.__new__(VoiceConversation)
    conversation.process = SimpleNamespace(profiles=SimpleNamespace())
    conversation.unsettled_work_inputs = {}
    conversation.input_records = {'same': {'judge_queued_at': 100.0}}
    conversation.judge_pending = deque([group('same', 107.54)])
    events = []
    conversation.record = lambda kind, data: events.append((kind, data))
    monkeypatch.setattr('jshi.app.voice.monotonic', lambda: 107.55)
    conversation._take_judge_group()
    event = next(data for kind, data in events if kind == 'voice_input_stage')
    assert event['queue_wait_ms'] == pytest.approx(10.0)


def test_merged_groups_keep_individual_clocks_when_requeued():
    pending = deque([group('a', 100.0), group('b', 102.0)])
    batch = take_group(pending, now=103.0)
    assert batch['queued_at_by_input'] == {'a': 100.0, 'b': 102.0}
    # Deferred groups preserve their real wait, while new revisions get new stamps.
    pending.extend([batch, group('c', 105.0)])
    assert take_group(pending, now=106.0)['queued_at_by_input'] == {
        'a': 100.0, 'b': 102.0, 'c': 105.0}
    pending.append(group('a', 108.0))
    assert take_group(pending, now=108.1)['queued_at_by_input'] == {'a': 108.0}


def test_failed_speech_is_rechecked_once_without_a_new_greeting_and_not_joined_minutes_later():
    from dataclasses import replace
    from threading import Event
    from jshi.app.voice import VoiceConversation
    c=VoiceConversation.__new__(VoiceConversation)
    c.closed=False
    c.epoch=1
    c.judge_ready=Event()
    c.judge_pending=deque()
    c.process=SimpleNamespace(profiles=SimpleNamespace())
    c.record=lambda *args:None
    g=group('original',1.0)
    line=replace(g['current'][0],recorded_start_at_ms=1000,recorded_end_at_ms=2000)
    g['current']=[line]
    c.input_records={'original':{}}
    c.unsettled_work_inputs={'original':line}
    c.slow_work=SimpleNamespace(begin_review=lambda *a,**kw:None)
    c._requeue_unsettled_speech([line],g,{'stale_retry_of':['work_handoff']},1)
    assert c.judge_pending.popleft()['current']==[line] and c.judge_ready.is_set()
    c.judge_ready.clear()
    c._requeue_unsettled_speech([line],g,{'stale_retry_of':['work_handoff']},1)
    assert not c.judge_pending and not c.judge_ready.is_set()
    assert c.input_records['original']['handoff_recovery_version']==0
    more=group('greeting',2.0)
    more['current']=[replace(more['current'][0],recorded_start_at_ms=120000)]
    c.judge_pending.append(more)
    assert [u.input_id for u in c._take_judge_group()['current']]==['greeting']
