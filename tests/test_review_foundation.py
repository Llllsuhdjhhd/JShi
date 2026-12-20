"""Shared 300/400 receipts and hosts, using isolated local stores and stub models."""
import asyncio
import json
from contextlib import nullcontext
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from jshi.app.voice import VoiceConversation, create_app
from jshi.core.data_space import prepare_space
from jshi.core.diagnostics import iter_diagnostics
from jshi.data import main
from jshi.effectiveness.review import check_due
from jshi.memory.port import RecalledFragment
from jshi.models.mlx_scheduler import quick_look
from jshi.models.review_budget import admission, resource_snapshot
from jshi.subject.domain import HistoryKind, HistoryRecord
from jshi.voice.config import VoiceConfig
from jshi.voice.jev import VoiceJEV
from tests.test_jev_direct_reply import ShortChatModel
from tests.test_review_framework import process_for
from tests.test_voice import FakeCloud, process


def test_web_host_shares_one_worker_and_resets_quiet_time_even_on_fast_reply(process, monkeypatch):
    executor = process.reflection_executor
    monkeypatch.setattr('jshi.reflection.executor.introspection_enabled', lambda: False)
    checked = []
    monkeypatch.setattr(process.effectiveness, 'run_due', checked.append)

    async def scenario():
        app = create_app(process, 'stone', VoiceConfig(api_key=''), jev=VoiceJEV(ShortChatModel(), mode='legacy'))
        assert not executor._hosts
        client = TestClient(TestServer(app))
        try:
            await client.start_server()
            thread = executor._thread
            assert thread.is_alive() and len(executor._hosts) == 1
            voice = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock())
            try:
                assert len(executor._hosts) == 2 and executor._thread is thread
                voice.pending_voice = True
                assert executor._host_busy('stone', executor._stop)
            finally:
                await voice.close()
            assert thread.is_alive() and len(executor._hosts) == 1
            executor.poll('stone', now=1)
            headers = {'Origin': str(client.make_url('')).rstrip('/')}
            for text in ('你好', '谢谢'):
                executor._last_input = 0
                response = await client.post('/text-input', headers=headers,
                                             json={'text': text, 'object_id': 'lux-id'})
                assert response.status == 200
                await response.read()
                assert executor._last_input > 0
            # Multiple foreground receipts coalesce. A busy poll cannot lose them.
            executor.poll('stone', now=2, busy=lambda: True)
            assert checked == ['stone']
            executor.poll('stone', now=3)
            executor.poll('stone', now=4)
            assert checked == ['stone', 'stone']
        finally:
            await client.close()
        assert not executor._hosts and not thread.is_alive()

    asyncio.run(scenario())
    process.repository.flush_history()
    events = process.repository.list_history('stone', HistoryKind.FACT)
    sent = [h.content for h in events if h.event_type == 'response_delivery']
    assert [s['kind'] for s in sent] == ['main', 'self_reply']
    assert all(s['prompt_activity_id'] == 'jev-' + s['input_ids'][0] for s in sent)
    assert all(h.content['resources']['scope'] == 'process' for h in events if h.event_type == 'response_input')


def test_input_that_ended_before_checkpoint_still_interrupts(process, monkeypatch):
    worker = process.reflection_executor
    worker._last_input = 0
    store = process.reflection_memory
    store.observe('stone', 'test', '', [RecalledFragment('ref', 'event', 'old')])
    events = []

    def received(subject, task):
        events.append('input')
        worker.note_input()
        worker.checkpoint()
        events.append('should never commit')

    monkeypatch.setitem(worker.handlers, 'evaluate', received)
    assert not worker.tick('stone', force=True)
    assert events == ['input']
    assert store.pending('stone')['retry_count'] == 0
    assert not worker.tick('stone', now=worker._last_input + 1)


def test_legacy_reflection_keeps_receipt_metadata_out_of_model(tmp_path):
    p = process_for(tmp_path)
    original = HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='response_delivery',
        content={'session_id': 'private-session', 'prompt_activity_id': 'private-gate',
                 'source_versions': {'private-input': 3}, 'state': 'sent',
                 'resources': resource_snapshot(), 'knowledge_resolution': {'basis': 'private'}})
    p.repository.add_history(original)
    result = p._reflect_internal('stone', '刚才发出了吗？')
    request = p.cognition.requests[-1]
    assert 'sent' in request.input_text and 'private' not in request.input_text
    assert 'provider_active' not in request.input_text
    assert original.id in result.source_ids


def test_periodic_window_keeps_safe_references_and_independent_status(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'cycles'
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'full')
    with prepare_space(root, run_purpose='test', subject_id='stone'):
        p = process_for(root)
        endpoint = 'https://private.example.test/secret'
        with admission(dict(endpoint=endpoint), nullcontext(), 3), quick_look(endpoint):
            p.experience('stone', '私人原话', object_ref='user')
        p.repository.flush_history()
        assert resource_snapshot()['mlx']['quick'] == 0

        def fail(*args, **kwargs):
            raise RuntimeError('private error')

        with monkeypatch.context() as m:
            m.setattr(p.effectiveness, '_run', fail)
            check_due(p, 'stone', busy=lambda: False)
        with monkeypatch.context() as m:
            m.setattr('jshi.effectiveness.opportunities.audit_opportunities', fail)
            check_due(p, 'stone', busy=lambda: False)
        times = iter((False, True))
        check_due(p, 'stone', busy=lambda: next(times))
        check_due(p, 'stone', busy=lambda: False, include_opportunities=False)
    cycles = list(iter_diagnostics(root / 'review_cycles.jsonl', subject_id='stone'))
    assert [(r['status'], r['ratings_status'], r['opportunities_status']) for r in cycles] == [
        ('failed', 'failed', 'ok'), ('failed', 'ok', 'failed'),
        ('deferred', 'ok', 'deferred'), ('ok', 'ok', 'not_due')]
    assert 'private' not in json.dumps(cycles)
    row = cycles[0]
    anchor = row['samples'][0]['anchor_sequence']
    assert row['scope']['sample_first_sequence'] == anchor == row['scope']['sample_last_sequence']
    assert row['scope']['scanned_rows'] >= 1 and sum(row['final_counts'].values()) == 1
    main(['review', str(root), '--subject', 'stone', '--anchor-sequence', str(anchor)])
    raw = capsys.readouterr().out
    assert '私人' not in raw and 'private' not in raw
    result = json.loads(raw)
    selected = result['opportunities']['selected']
    assert selected['available'] and selected['sample']['anchor_sequence'] == anchor
    assert selected['sample']['resources']['mlx']['quick'] == 1
    gauges = result['cognition']['samples'][0]['resources']
    assert gauges['provider_active'] == 1 and gauges['mlx']['quick'] == 1
