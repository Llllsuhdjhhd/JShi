"""A revision during publication and a potentially misdirected early reply."""
import asyncio

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_voice import FakeCloud, process
from tests.test_jev_place_recall import Stream
from tests.test_jev_split_modes import Model, entry, preparation


@pytest.mark.parametrize('finish_revision_first', [True, False])
def test_revision_during_speaker_publication_has_one_owner(process, finish_revision_first):
    async def run():
        old = '来，我们让这两头可爱的大象离开。好，谢谢你们，谢谢，谢谢。'
        new = '谢谢你们谢谢谢谢'
        result = entry('background', 'keep', interaction='none', preparation=None,
                       items=[dict(i=1, person='unknown', certainty='unknown', why='节目中的话')])
        model = Model([result, result])
        sent = []

        async def send(message):
            sent.append(message)

        host = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.01,
                                 jev=VoiceJEV(model, mode='combined', fallback_models=[]))
        revision = None
        changed = asyncio.Event()
        release = asyncio.Event()
        if finish_revision_first:
            release.set()

        async def archive(iid, **values):
            nonlocal revision
            if 'speaker' in values:
                revision = asyncio.create_task(host._revise_transcript(
                    Transcript(new, 'A', 0, 3500, True, replaces_input_ids=(iid,))))
                await changed.wait()
                if finish_revision_first:
                    await revision
            elif 'transcript' in values and revision:
                changed.set()
                await release.wait()

        host._archive_update = archive
        try:
            await host.accept(Transcript(old, 'A', 0, 3500, True, input_id='first'))
            await asyncio.wait_for(host.queue.join(), 5)
            release.set()
            assert revision is not None
            await asyncio.wait_for(revision, 5)
            # Even a duplicate the judge would discard must not be enqueued.
            assert not host.judge_pending
            assert not [m for m in sent if m['type'] == 'notice']
            assert len(model.requests) == 1
            assert new in model.requests[0].input_text
            assert host.input_records['first']['last_judged_revision_version'] == 1
        finally:
            release.set()
            if revision:
                await asyncio.gather(revision, return_exceptions=True)
            await host.close()
    asyncio.run(run())


@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('words, person, caution', [
    ('陆广，睡觉去啦。', None, True),
    ('明明，你先去睡吧。', '明明', True),
    ('明明，今天还来吗？', '明明', True),
    ('匠石，告诉明明睡觉了。', '明明', False),
    ('今天，早点休息吧。', None, False),
])
def test_check_addressee_before_streaming(mode, words, person, caution):
    key = 'front' if mode == 'split' else 'preparation'
    detail = preparation(route='self_reply', reply='好。', level=3)
    if mode == 'combined':
        detail = {'route': 'self_reply', 'reply': '好。'}
    model = Stream([entry(control='keep', **{key: detail})])
    delivery = dict(state='completed', short_chat=dict(allowed=True, scope='person', person_code='P1'),
                    interaction_origin={'basis': '已有明确交谈'},
                    named_people={'P2': person} if person else {},
                    _situation_material={'本轮可引用材料': ['I1'], '环境场版本': 1,
                                         '当前环境场': {'未解疑问': {}, '当前留心事项': {'W1': {'对象': '陆广'}}}})
    spoken = []
    row = dict(n=1, who='P1', text=words, source='voice',
               _has_speech_observation=True, candidates=[dict(who='P1', source='personal_classifier', score=1.)],
               joint_evidence={'confirmation': {'p': 'P1'}})
    decision = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', [row], [], delivery, on_spoken=spoken.append)
    assert not decision.model_error, decision.model_error
    assert len(model.requests) == 1
    assert ('句首称呼线索' in model.requests[0].input_text) == caution
    assert spoken == ([] if caution else ['好。'])
    # A topic can also be a person's name. Keep the validated direct answer.
    assert decision.direct_reply == '好。'
