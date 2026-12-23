import asyncio
import json
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
import pytest

from jshi.app.voice import VoiceConversation, create_app
from jshi.core.data_space import prepare_space
from jshi.core.withdrawal import apply_withdrawal
from jshi.effectiveness.opportunities import (
    audit_opportunities, opportunity_refs, review_opportunity, select_opportunity,
)
from jshi.subject.domain import HistoryKind, HistoryRecord
from jshi.subject.repository import SubjectRepository
from jshi.voice.config import VoiceConfig
from jshi.voice.direct_reply import reply_state
from jshi.voice.jev import VoiceJEV
from tests.test_jev_direct_reply import ShortChatModel
from tests.test_voice import FakeCloud, process


def record(repo, event, *, session='s', subject='stone', refs=(), **data):
    row = HistoryRecord(subject_id=subject, event_type=event, kind=HistoryKind.FACT,
                        content=dict(session_id=session, **data), source_ids=refs)
    repo.add_history(row)
    return row.id


def test_seed_first_and_recompute_without_using_unrelated_delivery(tmp_path):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        record(repo, 'response_input', input_id='x', channel='voice')
        record(repo, 'response_input', input_id='y', channel='voice')
        record(repo, 'voice_asr_revision', input_ids=['x', 'y'], text='不可泄漏的原文')
        record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='main', early_interrupted=True)
        record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='main')
        record(repo, 'response_delivery', input_ids=['x'], reply_id='real', medium='audio',
               state='sent', kind='early_reply', segments=2)
        record(repo, 'voice_playback_clock', reply_id='real', phase='started', segment=0)
        record(repo, 'voice_delivery', reply_id='wrong', state='stopped', reason='early_reply_retracted')
        record(repo, 'voice_delivery', reply_id='real', state='stopped', session='other')
        record(repo, 'voice_delivery', reply_id='real', state='completed', subject='someone_else')
        record(repo, 'response_input', input_id='alone', channel='typed')
        repo.flush_history()
        before = audit_opportunities(tmp_path, 'stone')
        counts = before['counts']
        assert before['scope']['purpose'] == 'test'
        assert counts['opportunities'] == 2 and counts['decision_unknown'] == 1
        assert counts['revised'] == counts['playback_started'] == counts['early_reply'] == 1
        assert counts['playback_completed'] == counts['playback_stopped'] == counts['early_retracted'] == 0
        assert counts['delivery_unknown'] == 2
        record(repo, 'voice_playback_clock', reply_id='real', phase='completed', segment=0)
        record(repo, 'voice_delivery', reply_id='real', state='stopped', reason='early_reply_retracted')
        repo.flush_history()
        after = audit_opportunities(tmp_path, 'stone')
        assert after['counts']['opportunities'] == 2
        assert after['counts']['playback_stopped'] == after['counts']['early_retracted'] == 1
        assert after['counts']['playback_completed'] == 0
        assert audit_opportunities(tmp_path, 'stone', limit=1)['scope']['truncated']
        assert audit_opportunities(tmp_path, 'stone') == after
        assert '不可泄漏' not in json.dumps(after, ensure_ascii=False)
        with pytest.raises(ValueError):
            audit_opportunities(tmp_path, 'someone_else')


def test_run_isolation_and_withdrawal(tmp_path):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        first = record(repo, 'response_input', input_id='shared', channel='voice')
        record(repo, 'voice_jev_diagnostics', input_ids=['shared'], route='background')
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        record(repo, 'response_input', input_id='shared', channel='voice')
    before = audit_opportunities(tmp_path, 'stone')
    assert before['counts']['opportunities'] == 2 and before['counts']['background'] == 1
    apply_withdrawal(tmp_path, 'stone', 'history', first)
    after = audit_opportunities(tmp_path, 'stone')
    assert after['counts']['opportunities'] == 1 and after['counts']['background'] == 0
    assert after['scope']['excluded']['withdrawn'] == 1
    assert first not in opportunity_refs(tmp_path, 'stone')[0]['source_ids']


def test_mixed_groups_and_waiting_are_not_answers(tmp_path):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    for iid in ('a', 'b', 'c'):
        record(repo, 'response_input', input_id=iid, channel='voice')
    record(repo, 'voice_jev_diagnostics', input_ids=['a', 'b'], route='wait')
    record(repo, 'voice_jev_diagnostics', input_ids=['c'], route='main', stale_causes=['source'])
    record(repo, 'response_delivery', input_ids=['c'], kind='waiting_ack', medium='audio',
           state='sent', segments=1, reply_id='r')
    record(repo, 'voice_delivery', reply_id='r', state='completed')
    repo.flush_history()
    audit = audit_opportunities(tmp_path, 'stone')
    assert audit['scope']['purpose'] == 'unknown'
    assert audit['counts']['opportunities'] == 2 and audit['counts']['ambiguous'] == 1
    assert audit['final_counts']['ambiguous'] == 1
    assert audit['counts']['waiting_ack'] == audit['counts']['delivery_unknown'] == 1
    assert audit['counts']['playback_completed'] == 0
    assert audit['counts']['stale_decision'] == audit['counts']['decision_unknown'] == 1


def test_live_typed_direct_reply_keeps_player_link_with_diagnostics_off(process, monkeypatch):
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'off')
    original = process.experience('stone', '你好', object_ref='lux', objects={'lux': 'lux-id'})
    reply_state(process).prime('stone', original)
    root = process.repository.path.parent

    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(), input_pause_s=.01,
                              jev=VoiceJEV(ShortChatModel(), mode='legacy'))
        try:
            process.reflection_executor._last_input = 0
            await c.typed('谢谢', 'lux-id')
            assert process.reflection_executor._last_input > 0
            await asyncio.wait_for(c.turn_queue.join(), 4)
            if c.tts_task:
                await asyncio.wait_for(c.tts_task, 4)
            player = c.delivery.current
            for phase in ('started', 'completed'):
                await c.acknowledge(dict(reply_id=player.reply_id, segment=0, phase=phase))
        finally:
            await c.close()
    asyncio.run(run())
    process.repository.flush_history()
    report = audit_opportunities(root, 'stone')
    counts = report['counts']
    assert counts['opportunities'] == 2
    assert counts['main_activity'] == counts['direct_reply'] == counts['playback_completed'] == 1
    assert counts['playback_started'] == counts['audio_sent'] == 1
    assert 'lux-id' not in json.dumps(report)
    fast, main = opportunity_refs(root, 'stone')
    assert fast['known_activity_ids'] == [] and fast['channel'] == 'typed'
    assert main['known_activity_ids'] == [original.activity.id]
    events = process.repository.list_history('stone', HistoryKind.FACT)
    gate = next(h.content for h in events if h.event_type == 'voice_jev_diagnostics')
    delivery = next(h.content for h in events if h.event_type == 'response_delivery')
    assert delivery['prompt_activity_id'] == gate['prompt_activity_id']
    assert delivery['source_versions'] == gate['source_versions'] == {delivery['input_ids'][0]: 0}


def test_web_written_and_queued_are_distinct(process):
    async def run():
        app = create_app(process, 'stone', VoiceConfig(api_key=''), jev=VoiceJEV(ShortChatModel(), mode='legacy'))
        client = TestClient(TestServer(app))
        try:
            await client.start_server()
            headers = {'Origin': str(client.make_url('')).rstrip('/')}
            for text in ('你好', '谢谢'):
                response = await client.post('/text-input', headers=headers,
                                             json={'text': text, 'object_id': 'lux-id'})
                assert response.status == 200
                await response.read()
                headers['Accept'] = 'application/x-ndjson'
        finally:
            await client.close()
    asyncio.run(run())
    process.repository.flush_history()
    report = audit_opportunities(process.repository.path.parent, 'stone')
    assert report['channels'] == {'web_text': 2}
    counts = report['counts']
    assert counts['text_sent'] == counts['queued'] == counts['main_activity'] == counts['direct_reply'] == 1
    assert counts['delivery_unknown'] == 1
    assert report['final_counts']['delivered'] == report['final_counts']['unknown'] == 1


@pytest.mark.parametrize('later', ['main', 'wait', 'background', 'stop', 'ignore'])
def test_final_decision_survives_earlier_wait_and_correction(tmp_path, later):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    record(repo, 'response_input', input_id='private-input', channel='voice')
    ids = ['private-input']
    record(repo, 'voice_jev_diagnostics', input_ids=ids, route='wait', source_versions={ids[0]: 0})
    record(repo, 'voice_asr_revision', input_ids=ids, revision_version=1)
    route = 'main' if later == 'ignore' else 'background' if later == 'stop' else later
    record(repo, 'voice_jev_diagnostics', input_ids=ids, route=route,
           control='stop' if later == 'stop' else 'keep', source_versions={ids[0]: 1})
    if later == 'ignore':
        record(repo, 'voice_turn_diagnostics', input={'input_id': ids[0]}, response_mode='ignore')
    # An older speech decision arrives late. It cannot settle this version.
    record(repo, 'voice_jev_diagnostics', input_ids=ids, route='self_reply', source_versions={ids[0]: 0})
    repo.flush_history()
    report = audit_opportunities(tmp_path, 'stone')
    expected = {'main': 'unknown', 'wait': 'waiting'}.get(later, 'silent')
    assert report['final_counts'][expected] == sum(report['final_counts'].values()) == 1
    assert report['counts']['delivery_unknown'] == (later == 'main')
    assert report['counts']['stale_decision'] == 1
    sample, = report['samples']
    assert sample['final_route'] == ('silent' if later == 'ignore' else later)
    assert sample['decision_count'] == 3 and sample['revision'] == 1
    assert 'private-input' not in json.dumps(report)


def test_early_retraction_does_not_settle_main_and_late_ack_updates_anchor(tmp_path):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    record(repo, 'response_input', input_id='x', channel='voice')
    record(repo, 'response_delivery', input_ids=['x'], reply_id='early', medium='audio',
           state='sent', kind='early_reply', segments=1)
    record(repo, 'voice_playback_clock', reply_id='early', segment=0, phase='started')
    record(repo, 'voice_delivery', reply_id='early', state='stopped', reason='early_reply_retracted')
    record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='main', early_interrupted=True)
    fact = record(repo, 'external_input', envelope={'session_id': 's', 'source': 'microphone',
                                                  'current_utterances': [{'input_id': 'x'}]})
    record(repo, 'activity_created', refs=(fact,), kind='external', activity_id='private-id')
    repo.flush_history()
    before = audit_opportunities(tmp_path, 'stone')
    sample, = before['samples']
    anchor = sample['anchor_sequence']
    assert before['counts']['main_activity'] == before['counts']['delivery_unknown'] == 1
    assert before['final_counts']['unknown'] == before['counts']['playback_stopped'] == 1
    assert before['final_counts']['stopped'] == 0
    assert before['scope']['sample_first_sequence'] == before['scope']['sample_last_sequence'] == anchor
    record(repo, 'response_delivery', input_ids=['x'], reply_id='main', medium='audio',
           state='sent', kind='main', segments=1)
    record(repo, 'voice_playback_clock', reply_id='main', segment=0, phase='completed')
    repo.flush_history()
    updated = review_opportunity(tmp_path, 'stone', anchor_sequence=anchor)
    assert updated['available'] and updated['sample']['final_status'] == 'delivered'
    assert [r['status'] for r in updated['sample']['actions']] == ['stopped', 'completed']
    assert updated['sample']['final_action_sequence'] == updated['sample']['actions'][1]['sequence']
    assert select_opportunity(updated['scope'], opportunity_refs(tmp_path, 'stone'), anchor) == updated
    assert 'delivery_unknown' not in updated['sample']['flags']
    assert 'private-id' not in json.dumps(updated)
    record(repo, 'response_input', input_id='y', channel='voice')
    repo.flush_history()
    expired = review_opportunity(tmp_path, 'stone', anchor_sequence=anchor, limit=1)
    assert not expired['available'] and expired['reason'] == 'outside_window'
    assert expired['sample'] is None


@pytest.mark.parametrize('state, expected', [('stopped', 'stopped'), ('failed', 'failed'),
                                              ('completed', 'delivered'), ('queued', 'unknown')])
def test_revision_keeps_actual_playback_separate_from_final_result(tmp_path, state, expected):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    record(repo, 'response_input', input_id='x', channel='voice')
    record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='main', source_versions={'x': 0})
    record(repo, 'response_delivery', input_ids=['x'], kind='main', medium='audio',
           reply_id='old', state='sent', source_versions={'x': 0})
    record(repo, 'voice_asr_revision', input_ids=['x'], revision_version=1)
    record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='main', source_versions={'x': 1},
           prompt_activity_id='new-prompt')
    record(repo, 'response_delivery', input_ids=['x'], kind='main', medium='audio',
           state='sent', reply_id='r', source_versions={'x': 1}, prompt_activity_id='new-prompt')
    record(repo, 'voice_delivery', reply_id='r', state=state)
    record(repo, 'voice_delivery', reply_id='old', state='completed')
    for key, version, prompt in [('wrong', 1, 'different-prompt'), ('late', 0, 'new-prompt')]:
        record(repo, 'response_delivery', input_ids=['x'], kind='main', medium='audio',
               state='sent', reply_id=key, source_versions={'x': version}, prompt_activity_id=prompt)
        record(repo, 'voice_delivery', reply_id=key, state='completed')
    record(repo, 'voice_asr_revision', input_ids=['x'], revision_version=1)  # Cosmetic only.
    repo.flush_history()
    report = audit_opportunities(tmp_path, 'stone')
    assert sum(report['final_counts'].values()) == report['final_counts'][expected] == 1
    assert report['counts']['playback_completed'] == 1
    assert report['counts']['delivery_unknown'] == (expected == 'unknown')
    assert report['samples'][0]['revision'] == 1
    assert 'new-prompt' not in json.dumps(report)


@pytest.mark.parametrize('prompt', ['same', 'same-early'])
def test_confirmed_speculative_playback_and_withdrawal(tmp_path, prompt):
    with prepare_space(tmp_path, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(tmp_path / 'subject.sqlite3')
        entry = record(repo, 'response_input', input_id='x', channel='voice')
        record(repo, 'response_delivery', input_ids=['x'], reply_id='r', state='sent', medium='audio',
               kind='early_reply', prompt_activity_id=prompt)
        record(repo, 'voice_delivery', reply_id='r', state='completed')
        record(repo, 'response_delivery', input_ids=['x'], reply_id='other', state='sent', medium='audio',
               kind='early_reply', prompt_activity_id='different-early')
        record(repo, 'voice_delivery', reply_id='other', state='stopped')
        record(repo, 'voice_jev_diagnostics', input_ids=['x'], route='self_reply', early_status='accepted',
               prompt_activity_id='same')
        repo.flush_history()
        report = audit_opportunities(tmp_path, 'stone')
        assert report['final_counts']['delivered'] == 1
        assert report['samples'][0]['final_action_sequence'] == report['samples'][0]['actions'][0]['sequence']
        anchor = report['samples'][0]['anchor_sequence']
    apply_withdrawal(tmp_path, 'stone', 'history', entry)
    refreshed = review_opportunity(tmp_path, 'stone', anchor_sequence=anchor)
    assert not refreshed['available'] and refreshed['reason'] == 'unavailable'
    assert not refreshed['sample']


def test_conflicting_receipts_do_not_settle_an_undocumented_decision(tmp_path):
    repo = SubjectRepository(tmp_path / 'subject.sqlite3')
    record(repo, 'response_input', input_id='x', channel='voice')
    record(repo, 'response_delivery', input_ids=['x'], reply_id='r', state='sent', medium='audio',
           kind='self_reply', segments=1)
    record(repo, 'voice_delivery', reply_id='r', state='stopped')
    record(repo, 'voice_playback_clock', reply_id='r', phase='completed', segment=0)
    repo.flush_history()
    report = audit_opportunities(tmp_path, 'stone')
    assert report['counts']['decision_unknown'] == report['final_counts']['unknown'] == 1
    assert report['samples'][0]['actions'][0]['conflicting_receipts']
