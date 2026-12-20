import asyncio
import json
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
import pytest

from jshi.app.voice import VoiceConversation, create_app
from jshi.core.data_space import prepare_space
from jshi.core.withdrawal import apply_withdrawal
from jshi.effectiveness.opportunities import audit_opportunities, opportunity_refs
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
            await c.typed('谢谢', 'lux-id')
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
