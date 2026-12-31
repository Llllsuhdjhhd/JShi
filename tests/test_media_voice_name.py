"""An anonymous voice can belong to a local guest or a TV presenter."""
import asyncio
from types import SimpleNamespace

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry, preparation
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('cluster, mode', [('anon-1', 'combined'), ('', 'split')])
@pytest.mark.parametrize('case', ['media', 'guest', 'stale', 'manual'])
def test_guest_name_waits_for_playback_source_check(process, cluster, mode, case, monkeypatch):
    async def run():
        async def send(message):
            pass

        confirmed, before = [], []
        media = case == 'media'

        def judge(request):
            before.append((list(confirmed), bool(process.profiles.find_by_names('小川'))))
            item = dict(i=1, person='unknown', certainty='unknown', why='电视主持人的原声' if media else '新访客自报')
            if media:
                item['media_playback'] = True
            data = entry('background', 'keep', interaction='none', items=[item]) if media else entry(items=[item])
            data['preparation' if mode == 'combined' else 'front'] = None if media else preparation()
            return data

        gate = VoiceJEV(Model([judge]), mode=mode, fallback_models=[])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=gate, input_pause_s=.01)
        try:
            c.local_speakers = SimpleNamespace(remember_anonymous=lambda *args: True, confirm=confirmed.append)
            publish = c._publish_attribution

            async def publish_after_review(utterances, items, record):
                if case == 'stale':
                    record['stale_causes'] = ['source']
                elif case == 'manual':
                    from jshi.core.envelope import SpeakerEvidence
                    c.annotations['intro'] = SpeakerEvidence('A', 'lux-id', 'lux', 'recognized', 'manual_annotation')
                await publish(utterances, items, record)

            monkeypatch.setattr(c, '_publish_attribution', publish_after_review)
            text = '我是小川，欢迎收看。' if media else '你好，我是小川。'
            await c.accept(Transcript(text, 'A', 0, 1450, True,
                                      speaker_cluster_id=cluster, input_id='intro'))
            await asyncio.wait_for(c.queue.join(), 4)
            assert before == [([], False)]
            oid = c.source_speakers['intro'].object_id
            assert c.input_records['intro']['has_name_claim']
            if media:
                assert c.input_records['intro']['utterance_judgment']['relation'] == 'media_playback'
            if case == 'manual':
                assert c.annotations['intro'].object_id == 'lux-id'
            saved = c.identities.acquaintance.context('stone', oid)['reported_name']
            if case == 'guest':
                assert saved == '小川' and process.profiles.get(oid).label == '小川'
                assert confirmed == [oid]
            else:
                assert not saved and not process.profiles.find_by_names('小川')
                assert not confirmed
        finally:
            await c.close()

    asyncio.run(run())
