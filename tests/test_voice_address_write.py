"""Voice address writes can wait on the database without stopping playback callbacks."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import get_ident

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SpeakerEvidence
from jshi.models import ModelResponse
from jshi.recognition import ObjectProfileRepository
from jshi.voice.jev import VoiceJEV
from jshi.voice.volc import Transcript
from tests.test_voice import FakeCloud, process


def test_both_address_passes_run_off_the_event_loop(process, monkeypatch):
    class Judge:
        def generate(self, request):
            return ModelResponse(model='test', text='{"items":[{"n":1,"to_jiangshi":"yes","relevance":"related","score":0.9}]}')

    async def run():
        async def send(message):
            pass

        main_thread = get_ident()
        writes, passes = [], []
        original = process.profiles.note_term

        def record(oid, kind, term, source):
            writes.append((get_ident(), oid, term))
            original(oid, kind, term, source)

        monkeypatch.setattr(process.profiles, 'note_term', record)
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(Judge(), mode='legacy'), input_pause_s=.02)
        try:
            note_address = c.note_address

            def observe(*args, addressed=False):
                passes.append((get_ident(), addressed))
                note_address(*args, addressed=addressed)

            monkeypatch.setattr(c, 'note_address', observe)
            known = SpeakerEvidence('A', 'lux-id', 'lux', 'recognized', 'manual_annotation')
            monkeypatch.setattr(c, 'resolve_speaker', lambda t: known)
            await c.accept(Transcript('匠石，我以后就叫你小石头。', 'A', 0, 2000, True))
            await asyncio.wait_for(c.queue.join(), 4)
            await asyncio.wait_for(c.turn_queue.join(), 4)
            assert {addressed for _, addressed in passes} == {False, True}
            assert writes and all(thread != main_thread for thread, _, _ in writes)
            assert {term for _, oid, term in writes if oid == 'lux-id'} == {'匠石', '小石头'}
        finally:
            await c.close()

    asyncio.run(run())


def test_concurrent_calls_count_every_occurrence(tmp_path):
    repo = ObjectProfileRepository(tmp_path / 'people.sqlite3')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: repo.note_term('p', 'calls_subject', '匠石', str(i)), range(16)))
    with closing(repo._connect()) as db:
        assert db.execute('select count from object_terms').fetchone()[0] == 16
