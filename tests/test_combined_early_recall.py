"""Combined JEV may overlap an event read. Formal admission still owns all effects."""
import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace as NS

import pytest

from tests.test_voice import FakeCloud, process

from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.core.envelope_sources import judging_envelope, speech_envelope
from jshi.memory.contracts import RecallRequestContext
from jshi.memory.early import early_search
from jshi.memory.recall_flow import RecallFlow, RecallPrefetch
from jshi.memory.rems3 import Rems3MemoryBackend
from jshi.memory.shell import MemoryShell
from jshi.memory.working_set import RecallWorkingSetStore
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.voice.early_recall import CombinedRecall


class Events:
    def __init__(self):
        self._embedding = self._vector_store = self
        self._embedding_model, self._embedding_version = 'hash', 1
        self._candidate_vector_k, self._top_k = 200, 60
        self.text = '约好周三见。'
        self.count = 1
        self.calls, self.reinforced = [], []
        self.started, self.release = Event(), Event()
        self.release.set()

    def count_by_subject(self, subject):
        return self.count

    def get(self, ident):
        assert ident == 'event'
        return NS(event_id=ident, is_tombstoned=False, refinement_hidden_by=None,
                  model_dump=lambda mode: {'text': self.text})

    def list_by_ids(self, ids, subject_id):
        assert subject_id == 'stone'
        return [self.get(i) for i in ids]

    def embed_query(self, text):
        return [text]

    def search(self, vector, **options):
        self.calls.append((vector[0], options))
        self.started.set()
        assert self.release.wait(2)
        return [{'event_id': 'event', 'score': .95}]

    def _reinforce(self, event):
        self.reinforced.append(event.event_id)

    def recall(self, subject, query, *, reinforce=True, **options):
        vector = self._embedding.embed_query(query)
        ids = list(options['object_ids'])
        self._vector_store.search(vector, top_k=60,
            payload_filter={'subject_id': subject, 'embedding_model': 'hash', 'embedding_version': 1},
            any_of={'object_ids': ids} if ids else None, ranges=None)
        if reinforce:
            self._reinforce(self.get('event'))
        return (NS(event_id='event', text=self.text, type='event', object_id='a'),)


class Facade:
    def __init__(self):
        self.recall_pipeline = self.event_repo = Events()
        self.traces = []
        self.config = NS(embedding=NS(provider='hash'))

    def recall(self, subject, query, **options):
        self.traces.append(query)
        ids = options.get('object_ids')
        options.setdefault('interlocutor_object_id', ids[0] if ids else None)
        return self.recall_pipeline.recall(subject, query, **options)


@pytest.fixture
def case(tmp_path, monkeypatch):
    facade = Facade()
    monkeypatch.setattr('jshi.memory.early._local_readers',
                        lambda engine, repo: engine is repo is facade.event_repo)
    backend = Rems3MemoryBackend(facade, data_dir=tmp_path)
    try:
        store = ReflectionMemoryStore(tmp_path / 'reflection.sqlite3')
        memory = MemoryShell(backend)
        memory.reflection_store = store
        flow = RecallFlow(memory, store, RecallWorkingSetStore(store))
        process = NS(memory=memory, profiles=NS(get=lambda _: NS(status='confirmed')),
                     recall_strategy=NS(get=lambda _: NS(default_level=1)))
        voice = NS(process=process, epoch=2, closed=False, conversation_active=lambda owner: False, subject_id='stone', session_id='s',
                   jev=NS(mode='combined'), input_records={'i': {'revision_version': 1}})
        speaker = SpeakerEvidence('track', 'a', '甲', 'recognized', 'voiceprint_match', .98, 'print')
        text = '匠石，我们约好周几见？'
        rows = (SceneUtterance(text, speaker, 0, 2000, input_id='i'),)
        judgment = NS(overlap=False, speaker=speaker, delivery={}, envelope=judging_envelope('s', rows, speaker, text),
                      source_versions={'i': 1})
        main = speech_envelope('s', rows, (), speaker, text, ({'prompt_activity_id': 'id'},))
        request = RecallRequestContext('stone', 'main', 's', text, ('a',), 'a', original_input=text)
        yield NS(voice=voice, judgment=judgment, main=main, request=request, flow=flow, store=store,
                 facade=facade, events=facade.event_repo)
    finally:
        backend.close()


async def _read(case, mutate=None):
    slot = CombinedRecall()
    try:
        slot.start(case.voice, case.judgment, 'id')
        assert slot.current
        await asyncio.wrap_future(slot.current[-1])
        if mutate:
            mutate(case)
        return slot.take(case.voice, case.main)
    finally:
        await slot.close()


def _formal(case, search, *, request=None, gap=()):
    req = request or case.request
    with early_search(search):
        batch = RecallPrefetch(case.flow, req, gap).take(req, gap)
    assert batch and not batch.error
    return batch


def test_combined_reuses_one_event_read_and_reserves_only_at_formal_admission(case):
    prepared = asyncio.run(_read(case))
    assert prepared and not case.facade.traces and not case.events.reinforced
    assert len(case.events.calls) == 1
    assert case.events.calls[0][1]['any_of'] == {'object_ids': ['a']}
    with case.store.connect() as db:
        assert db.execute('SELECT count(*) FROM recall_working_sets').fetchone()[0] == 0
    batch = _formal(case, prepared)
    assert batch.lineage[0]['combined_event_reused'] and batch.candidates[0].event_id == 'event'
    assert len(case.events.calls) == 1 and case.events.reinforced == ['event']
    assert case.facade.traces == [case.request.query_text]
    with case.store.connect() as db:
        assert db.execute('SELECT latest_run FROM recall_working_sets').fetchone()[0] == case.request.run_id


def test_gap_is_fresh_and_never_borrows_primary_identity(case):
    batch = _formal(case, asyncio.run(_read(case)), gap=('另外一件事',))
    assert batch.lineage[0]['combined_event_reused'] and len(case.events.calls) == 2
    query, options = case.events.calls[1]
    assert query == '另外一件事' and options['any_of'] is None


@pytest.mark.parametrize('change', [
    {'query_text': '会面时间'}, {'session_id': 'another'}, {'object_ids': ('a', 'b')},
    {'interlocutor_object_id': 'b'}, {'single_speaker_input': False}, {'candidate_limit': 4},
])
def test_rewritten_or_reassigned_request_retrieves_normally(case, change):
    result = _formal(case, asyncio.run(_read(case)), request=replace(case.request, **change))
    assert not result.lineage[0].get('combined_event_reused')
    assert len(case.events.calls) == 2 and case.events.reinforced == ['event']


def test_source_revision_discards_even_if_original_text_matches(case):
    prepared = asyncio.run(_read(case, lambda c: c.voice.input_records['i'].update(revision_version=2)))
    assert prepared is None and not case.events.reinforced


def test_recalled_event_change_invalidates_candidates(case):
    prepared = asyncio.run(_read(case))
    case.events.text = '改约周四。'
    batch = _formal(case, prepared)
    assert not batch.lineage[0]['combined_event_reused']
    assert '周四' in batch.candidates[0].text and len(case.events.calls) == 2


def test_withdrawal_between_read_and_handoff_blocks_reuse(case):
    prepared = asyncio.run(_read(case))
    case.store.withdrawal_policy = NS(refs={'stone'}, quarantine_backend=lambda _: True,
                                      visible=lambda *args: False)
    assert not _formal(case, prepared).candidates and not case.events.reinforced
    assert len(case.events.calls) == 1


def test_split_unknown_or_overlapping_voices_never_speculate(case):
    async def run():
        slot = CombinedRecall()
        try:
            for mode, overlap, method in [('split', False, 'voiceprint_match'),
                                          ('combined', True, 'voiceprint_match'),
                                          ('combined', False, 'context_attribution')]:
                case.voice.jev.mode = mode
                env = case.judgment.envelope
                case.judgment.envelope = replace(env, speaker=replace(env.speaker, method=method))
                case.judgment.overlap = overlap
                slot.start(case.voice, case.judgment, 'id')
                assert slot.current is None
        finally:
            await slot.close()
    asyncio.run(run())
    assert not case.events.calls


def test_slow_read_cannot_hold_up_main_and_shutdown_drains_it(case):
    async def run():
        slot = CombinedRecall()
        case.events.release.clear()
        try:
            slot.start(case.voice, case.judgment, 'id')
            assert await asyncio.to_thread(case.events.started.wait, 1)
            assert slot.take(case.voice, case.main) is None
            assert not slot.running.done()
        finally:
            case.events.release.set()
            await slot.close()
        assert slot.current is slot.pool is slot.running is None
    asyncio.run(run())
    assert not case.events.reinforced and not case.facade.traces


def test_private_ambient_speech_requires_same_person_contact(case):
    async def run():
        slot = CombinedRecall()
        env = case.judgment.envelope
        row = replace(env.current_utterances[0], text='我们约好周几见？')
        case.judgment.envelope = replace(env, current_utterances=(row,))
        try:
            slot.start(case.voice, case.judgment, 'id')
            assert not slot.current
            case.voice.conversation_active = lambda owner: owner == row.speaker.object_id
            slot.start(case.voice, case.judgment, 'id')
            assert slot.current
            await asyncio.wrap_future(slot.current[-1])
        finally:
            await slot.close()
    asyncio.run(run())
    assert len(case.events.calls) == 1 and not case.facade.traces


@pytest.mark.parametrize('control', ['keep', 'redirect'])
@pytest.mark.parametrize('typed', [False, True])
def test_combined_voice_entry_through_main_turn(process, case, monkeypatch, typed, control):
    from jshi.app.voice import VoiceConversation
    from jshi.recognition import CarrierEntry
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry

    async def run():
        process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:matched'))
        monkeypatch.setattr(process.memory, '_backend', case.flow.memory._backend)
        rows = []
        def answer(request):
            assert case.events.started.wait(1)
            return entry(control=control, preparation={'route':'main', 'level':2, 'recall_memory':True})
        async def send(payload):
            rows.append(payload)
        model = Model([answer])
        voice = VoiceConversation(process, 'stone', FakeCloud(), send,
            jev=VoiceJEV(model, mode='combined', fallback_models=[]))
        voice.person_reviewer = None
        text = '我们约好周几见？' if typed else '匠石，我们约好周几见？'
        try:
            if typed:
                await voice.typed(text, 'lux-id')
            else:
                await voice.accept(Transcript(text, 'A', 0, 1200, True, input_id='voice-a',
                                              voiceprint_id='matched', confidence=.98))
            await asyncio.wait_for(voice.queue.join(), 4)
            await asyncio.wait_for(voice.turn_queue.join(), 4)
            assert case.facade.traces == [text], [r for r in rows if r['type'] in {'jev', 'error'}]
            assert len(case.events.calls) == 1 and len(case.events.reinforced) == 1
            assert case.events.calls[0][1]['any_of'] == {'object_ids': ['lux-id']}
        finally:
            await voice.close()
    asyncio.run(run())


def test_offline_rems_only_formal_recall_reads_insights_and_reinforces(tmp_path, monkeypatch):
    from datetime import datetime
    from test_rems3_derived import isolated_shell
    from jshi.memory.early import Query

    with isolated_shell(tmp_path, monkeypatch) as shell:
        from rems.models.event import Event as MemoryEvent, EventRoleEntry
        pipeline = shell._backend._pipeline
        engine, repo = pipeline.recall_pipeline, pipeline.event_repo
        row = MemoryEvent(subject_id='stone', event_id='e', source_ids=['src'],
                          create_time=datetime.now(), occurred_at=datetime.now(),
                          role_list=[EventRoleEntry(role_id='a')],
                          content_raw='约好周三见面', summaries={'L1': '约好周三见面'})
        repo.save(row)
        index = engine._vector_store
        if not index._client.collection_exists(index._collection):
            assert shell.prepare_combined(Query('stone', 's', 'a', '约好周三见面', 1, 12)) is None
            assert not index._client.collection_exists(index._collection)
        engine.index_event(row)
        before = repo.get('e').forgetting_factor
        scopes = []
        search = engine.derived_index.search
        def read(scope_subject, scope, *args):
            scopes.append(scope)
            return search(scope_subject, scope, *args)
        monkeypatch.setattr(engine.derived_index, 'search', read)
        q = '约好周三见面'
        request = RecallRequestContext('stone', 'activity', 's', q, ('a',), 'a', original_input=q)
        prepared = shell.prepare_combined(Query('stone', 's', 'a', q, 1, 12))
        assert prepared and not scopes and repo.get('e').forgetting_factor == before
        items, trace = shell.traced_candidates(request, early=prepared)
        assert items and trace['combined_event_reused'] and scopes == ['a']
        assert engine is pipeline.recall_pipeline
        assert repo.get('e').forgetting_factor == pytest.approx(before * pipeline.config.recall_reinforce_multiplier)
        fresh, _ = shell.traced_candidates(request)
        assert [(r.event_id, r.text) for r in items] == [(r.event_id, r.text) for r in fresh]


@pytest.mark.parametrize('mode', ['combined', 'split'])
def test_http_text_input_reuses_only_combined_and_releases_worker(process, case, monkeypatch, mode):
    from aiohttp.test_utils import TestClient, TestServer
    from jshi.app.voice import create_app
    from jshi.voice.config import VoiceConfig
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry, main_preparation, preparation

    monkeypatch.setattr(process.memory, '_backend', case.flow.memory._backend)
    text = '我们约好周几见？'
    slots = []
    def answer(request):
        if mode == 'combined':
            assert case.events.started.wait(1)
            return entry(preparation=preparation(recall_memory=True))
        assert not case.events.calls
        return entry(front=preparation(recall_memory=True))
    model = Model([answer, main_preparation(recall_memory=True, recall_query=text)])
    gate = VoiceJEV(model, mode=mode, fallback_models=[])
    start = CombinedRecall.start_text
    def observed(slot, *args):
        slots.append(slot)
        return start(slot, *args)
    monkeypatch.setattr(CombinedRecall, 'start_text', observed)

    async def run():
        app = create_app(process, 'stone', VoiceConfig(api_key=''), jev=gate)
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url('')).rstrip('/')
            response = await client.post('/text-input', headers={'Origin': origin},
                                         json={'text': text, 'object_id': 'lux-id'})
            assert response.status == 200, await response.text()
            data = await response.json()
            assert data['route'] == 'main' and not data['jev_fallback']
            assert case.facade.traces == [text]
            assert len(case.events.calls) == 1 and len(case.events.reinforced) == 1
            assert case.events.calls[0][1]['any_of'] == {'object_ids': ['lux-id']}
            assert len(slots) == (1 if mode == 'combined' else 0)
            assert not slots or slots[0].current is None
        assert not slots or slots[0].pool is None
    asyncio.run(run())


def test_unknown_embedding_is_never_speculatively_called():
    from jshi.memory.early import Query, prepare_events
    engine = Events()
    engine._embedding = NS(embed_query=lambda *_: pytest.fail('must not invoke an unknown provider'))
    assert prepare_events(NS(recall_pipeline=engine, event_repo=engine), Query('stone','s','a','问题',1,12)) is None
    assert not engine.calls


@pytest.mark.parametrize('redirect', [None, 'another-activity'])
def test_explicit_stop_or_an_unrelated_redirect_discards_prefetch(case, redirect):
    async def scenario():
        slot = CombinedRecall()
        try:
            slot.start(case.voice, case.judgment, 'id')
            assert slot.current is not None
            slot.on_stop(case.voice.epoch, redirect)
            case.voice.epoch += 1
            assert slot.current is None and slot.take(case.voice, case.main) is None
        finally:
            await slot.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('control', ['keep', 'redirect'])
def test_streamed_query_starts_once_before_verdict_and_reuses_exact_request(process, case, monkeypatch, control):
    import json
    from jshi.app.voice import VoiceConversation
    from jshi.recognition import CarrierEntry
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry

    query = '上次约定见面的日期'

    class Stream(Model):
        def generate_stream(self, request):
            assert case.events.started.wait(1)
            case.events.started.clear()
            yield '{"preparation":{"route":"main","level":2,"recall_query":"上次约定'
            assert len(case.events.calls) == 1
            yield '见面的日期"},'
            assert case.events.started.wait(1)
            assert not case.facade.traces and not case.events.reinforced
            yield json.dumps(entry(control=control), ensure_ascii=False)[1:]

    async def run():
        process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:matched'))
        monkeypatch.setattr(process.memory, '_backend', case.flow.memory._backend)
        async def send(payload):
            pass
        voice = VoiceConversation(process, 'stone', FakeCloud(), send,
            jev=VoiceJEV(Stream([]), mode='combined', fallback_models=[]))
        voice.person_reviewer = None
        try:
            await voice.accept(Transcript('匠石，我们那天去哪儿？', 'A', 0, 1200, True, input_id='voice-a',
                                          voiceprint_id='matched', confidence=.98))
            await asyncio.wait_for(voice.queue.join(), 4)
            await asyncio.wait_for(voice.turn_queue.join(), 4)
            assert case.facade.traces == [query]
            assert [text for text, options in case.events.calls] == ['匠石，我们那天去哪儿？', query]
            assert all(opts['any_of'] == {'object_ids': ['lux-id']} for _, opts in case.events.calls)
            assert case.events.reinforced == ['event']
        finally:
            await voice.close()
    asyncio.run(run())


@pytest.mark.parametrize('changed', ['text', 'term', 'speaker', 'scope', 'revision', 'stopped'])
def test_changed_streamed_query_is_discarded(case, changed):
    query = '上次约定的日期'
    async def read():
        slot = CombinedRecall()
        try:
            slot.start(case.voice, case.judgment, 'id')
            await asyncio.wrap_future(slot.current[-1])
            slot.select(case.voice, case.judgment, 'stale', '不应启动')
            assert len(case.events.calls) == 1
            slot.select(case.voice, case.judgment, 'id', query)
            slot.select(case.voice, case.judgment, 'id', '不可重启')
            await asyncio.wrap_future(slot.current[-1])
            if changed == 'revision':
                case.voice.input_records['i']['revision_version'] += 1
            if changed == 'stopped':
                slot.on_stop(2)
            return slot.take(case.voice, case.main)
        finally:
            await slot.close()
    search = asyncio.run(read())
    assert len(case.events.calls) == 2
    assert not case.facade.traces and not case.events.reinforced
    if changed in {'revision', 'stopped'}:
        assert search is None
        return
    request = replace(case.request, query_text=query)
    change = {'text': {'original_input': '另一句话'}, 'term': {'query_text': '新检索词'},
              'speaker': {'interlocutor_object_id': 'b'}, 'scope': {'object_ids': ('a', 'b')}}
    batch = _formal(case, search, request=replace(request, **change[changed]))
    assert not batch.lineage[0].get('combined_event_reused')
    assert len(case.events.calls) == 3 and case.events.reinforced == ['event']


@pytest.mark.parametrize('raw', [
    '{"preparation":{"route":"main","level":2,"recall_memory":false,"recall_query":"私事"}}',
    '{"preparation":{"route":"main","level":2,"recall_memory":true,"recall_query":"没写完',
    '{"other":{"preparation":{"route":"main","level":2,"recall_query":"私事"}}}',
    '{"control":"stop","preparation":{"route":"main","level":2,"recall_query":"私事"}}',
    '{"preparation":{"route":"main","level":0,"recall_query":"私事"}}',
    '{"preparation":{"route":"self_reply","reply":"好"}}',
    '例如 {"preparation":{"route":"main","level":2,"recall_query":"私事"}}',
])
def test_stream_never_uses_non_main_ambiguous_or_incomplete_plan(raw):
    from jshi.voice.speech_stream import consume_spoken
    queries = []
    assert consume_spoken(iter(raw), lambda _: None, combined_compact=False, on_recall=queries.append) == raw
    assert not queries


def test_dense_rewrite_only_reuses_embedding_and_queries_the_live_index(case, monkeypatch):
    from jshi.memory.early import Query
    embeds = []
    monkeypatch.setattr(case.events, 'embed_query', lambda text: embeds.append(text) or [text])
    case.events.count = case.events._candidate_vector_k
    q = '新的检索词'
    request = replace(case.request, query_text=q)
    proof = case.flow.memory.prepare_combined(Query('stone', 's', 'a', q, 1, 12, case.request.original_input))
    assert proof and not proof.hits and not case.events.calls
    case.events.text = '变更到周一见。'
    batch = _formal(case, proof, request=request)
    assert batch.lineage[0]['combined_embedding_reused']
    assert not batch.lineage[0]['combined_event_reused']
    assert len(case.events.calls) == 1 and embeds == [q]
    assert '周一' in batch.candidates[0].text and case.events.reinforced == ['event']


def test_stream_does_not_restart_same_query_and_close_discards_rewrite(case):
    async def run():
        slot = CombinedRecall()
        slot.start(case.voice, case.judgment, 'id')
        original = slot.current[-1]
        await asyncio.wrap_future(original)
        for q in ('', case.request.query_text):
            slot.select(case.voice, case.judgment, 'id', q)
            assert slot.current[-1] is original
        case.events.release.clear()
        case.events.started.clear()
        try:
            slot.select(case.voice, case.judgment, 'id', '新检索词')
            assert await asyncio.to_thread(case.events.started.wait, 1)
            slot.cancel()
            assert slot.take(case.voice, case.main) is None
        finally:
            case.events.release.set()
            await slot.close()
        assert slot.running is slot.pool is slot.current is None
        slot.select(case.voice, case.judgment, 'id', '迟到的流')
        assert slot.pool is None
    asyncio.run(run())
    assert not case.events.reinforced and not case.facade.traces


@pytest.mark.parametrize('old_owner, expected', [('lux-id', True), ('other', False)])
def test_room_recall_clarification_uses_the_revised_question_of_this_speaker(process, case, monkeypatch, old_owner, expected):
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import SceneUtterance
    from jshi.recognition import CarrierEntry
    from jshi.voice.contracts import Transcript
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry
    from tests.test_slow_work_delivery import question

    prior = question('嗯，你知道我这个房间里面还有别的什么东西吗？', 'old')
    current = '呃，我没有说，你看到我是说你记得吗？'
    first = entry(preparation={'route':'self_reply', 'reply':'我记得。'},
        work_updates={'W1':'revise'}, work_target='W1', work_links={'I1':'W1'},
        work_coverage={'W1':{'scope':'partial','remaining':'说明具体陈设'}})
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:matched'))
    monkeypatch.setattr(process.memory, '_backend', case.flow.memory._backend)

    async def run():
        sent = []
        async def send(payload):
            sent.append(payload)
        gate = VoiceJEV(Model([first]), mode='combined', fallback_models=[])
        voice = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate)
        try:
            voice.person_reviewer = None
            voice.turn_sequence = 1
            voice.jev_interaction_origin = {'text':'匠石，这个房间有什么？'}
            voice.slow_work.open((voice.epoch, 1), prior)
            voice.scene.append(SceneUtterance(prior.text, replace(prior.speaker, object_id=old_owner), 0, 0, input_id='old'))
            await voice.accept(Transcript(current, 'A', 100, 1500, True, input_id='followup',
                                          voiceprint_id='matched', confidence=.98))
            await asyncio.wait_for(voice.queue.join(), 4)
            await asyncio.wait_for(voice.turn_queue.join(), 4)
            assert case.facade.traces == ([prior.text] if expected else []), [m for m in sent if m['type']=='error']
            assert not any(m['type']=='jev_reply' for m in sent)
        finally:
            await voice.close()

    asyncio.run(run())
