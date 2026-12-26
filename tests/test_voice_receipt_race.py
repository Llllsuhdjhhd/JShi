"""An accepted playback receipt must stay with its original reply across I/O."""
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import ResponseItem
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('direct', [False, True], ids=['main', 'quick'])
@pytest.mark.parametrize('delay', ['question', 'watch'])
def test_playback_receipt_keeps_original_reply_during_persistence(process, monkeypatch, direct, delay):
    async def run():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), Event()
        questions, scenes = [], []

        def pause():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)

        def question(subject, activity, words, *, medium, receipt_id):
            questions.append((activity, words, receipt_id))
            if delay == 'question':
                pause()

        async def send(message):
            pass

        voice = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            monkeypatch.setattr(process.situation_questions, 'acknowledge', question)
            monkeypatch.setattr(process, 'note_scene_delivery', lambda subject, ref, body: scenes.append((ref, body)))
            text = '旧问题？' if delay == 'question' else '先说一句。旧问题？'
            old = voice.delivery.begin(text, 'lux-id', items=[ResponseItem('verbal', text, ('lux-id',))])
            voice.delivery.generated(old.reply_id)
            key = 'quick-question' if direct else (0, 1)
            voice.reply_epochs[old.reply_id] = key
            voice.voice_timings[key] = (loop.time(), {'recall_activity_id': 'main-question'})
            if direct:
                voice.direct_reply_ids.add(old.reply_id)
            if delay == 'watch':
                voice._watch_turns[key] = {1: 1}
                def settle(subject, session, reply, confirmed, words):
                    assert reply == old.reply_id and confirmed == [1] and words == text
                    pause()
                organizer = SimpleNamespace(
                    watch_speech_rows=lambda *args: {1: dict(id=1, revision=1, goal='旧问题', owner='lux-id', status='待兑现')},
                    settle_watch_speech=settle)
                monkeypatch.setattr(process, 'vision', SimpleNamespace(field_organizer=organizer))
                await voice.acknowledge({'reply_id': old.reply_id, 'segment': 0, 'phase': 'completed'})

            final = len(old.texts) - 1
            receipt = asyncio.create_task(voice.acknowledge(
                {'reply_id': old.reply_id, 'segment': final, 'phase': 'completed'}))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert old.state == 'completed'
                new = voice.delivery.begin('新回答。', 'new-owner',
                    items=[ResponseItem('verbal', '新回答。', ('new-owner',))])
                voice.reply_epochs[new.reply_id] = (0, 2)
            finally:
                release.set()
                await receipt

            assert voice.delivery.current is new and not new.completed
            assert questions == [('quick-question' if direct else 'main-question', text, old.reply_id)]
            assert scenes == [(f'played:{old.reply_id}:{n}', '已播｜匠石：' + words)
                              for n, words in enumerate(old.texts)]
            assert [(row['text'], row['targets']) for row in voice.played_history] == [
                (words, ['lux-id']) for words in old.texts]
            assert [event['id'] for event in voice.jev_scene_store.state['events']] == [
                f'played:{old.reply_id}:{n}' for n in range(len(old.texts))]
            ledger = process.activity_ledger.list_experiences('stone')
            assert [(row.text_raw, row.state_delta['voice_reply_id']) for row in ledger] == (
                [] if direct else [(words, old.reply_id) for words in old.texts])
        finally:
            release.set()
            await voice.close()
            process.repository.flush_history()

    asyncio.run(run())
