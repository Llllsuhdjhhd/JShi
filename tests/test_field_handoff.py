from types import SimpleNamespace

import pytest

from tests.test_voice import process

from jshi.situation.handoff import FieldWriters
from jshi.voice.situation import Evidence


def test_writers_and_frozen_field_have_independent_coverage():
    writers = FieldWriters()
    read = SimpleNamespace(snap={'revision': 8, 'fields': {
        '所处空间': {'revision': 8, 'session_id': 'here', 'evidence': ['image-A']},
        '先前人物': {'revision': 3, 'session_id': 'previous', 'evidence': []}}},
        refs={'V0': Evidence('image-A', 1), 'I1': Evidence('new-sentence', 2)})
    with writers.writing('匠石', '快思考写交往片场', ('image-A', 'new-sentence'), '在窗前', base=7):
        with writers.writing('另一个主体', '别的工作', (), '不能串入'):
            handoff = writers.material('匠石', 'here', read)
    assert handoff['current_version'] == 8
    assert handoff['writers'] == [{'任务': '快思考写交往片场', '状态': '处理中', '材料摘要': '在窗前',
                                   '本轮重合材料': ['V0', 'I1'], '所读认识场版': 7}]
    assert handoff['recent'] == [{'已在当前场': '所处空间', '写入版': 8}]
    assert handoff['本轮材料在当前栏目中的写入依据'] == {'V0': ['所处空间'], 'I1': '未见对应依据'}
    assert not writers.material('匠石', 'here', read).get('writers')


def test_failed_writer_does_not_acknowledge_material():
    writers = FieldWriters()
    with pytest.raises(RuntimeError):
        with writers.writing('s', '慢思考写主任知片场', ['A'], '写场中'):
            raise RuntimeError('写入失败')
    assert writers.material('s', 'session') == {}


@pytest.mark.parametrize('old_finishes_first', [False, True])
def test_new_quick_answer_can_end_an_older_thought_without_cancelling_it(process, old_finishes_first):
    import asyncio
    from threading import Event
    from jshi.app.voice import VoiceConversation
    from jshi.voice.jev import BatchDecision, BatchItem
    from tests.test_voice import FakeCloud, Model

    main_started, main_release = Event(), Event()
    gate_started, gate_release = Event(), Event()
    captured = []

    class Main(Model):
        def generate(self, request):
            if request.purpose == 'subject_activity':
                main_started.set()
                assert main_release.wait(6)
            return super().generate(request)

    class Gate:
        mode = 'combined'
        def decide_batch(self, subject, batch, context, delivery, **kwargs):
            cards = delivery['slow_work']
            item = BatchItem(1, 'yes', .95, relevance='related')
            if not cards:
                return BatchDecision('respond', '需要回忆', (item,), judged=True, route='main',
                                     utterance_complete='complete')
            captured.append((cards, delivery['field_handoff']))
            gate_started.set()
            assert gate_release.wait(6)
            return BatchDecision('respond', '原问题已经撤回，现在回答加法', (item,), judged=True,
                                 control='redirect', route='self_reply', direct_reply='等于四。',
                                 utterance_complete='complete', work_updates={k: 'end' for k in cards})

    async def run():
        outgoing = []
        async def send(message):
            outgoing.append(message)
        process.cognition = Main()
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=Gate(), timeout_s=4)
        try:
            await c.typed('你还记得那次旅行吗', 'lux-id')
            assert await asyncio.to_thread(main_started.wait, 3)
            epoch = c.epoch
            await c.typed('刚才那件算了。二加二是多少', 'lux-id')
            assert await asyncio.to_thread(gate_started.wait, 3)
            if old_finishes_first:
                main_release.set()
                await asyncio.wait_for(c.turn_queue.join(), 3)
                assert not any(e['type'] == 'reply' for e in outgoing)
            gate_release.set()
            await asyncio.wait_for(c.input_idle.wait(), 3)
            assert any(e['type'] == 'jev_reply' and e['text'] == '等于四。' for e in outgoing), outgoing[-5:]
            assert c.epoch == epoch
            cards, field = captured[0]
            assert '旅行' in cards['W1']['问题和条件']
            assert 'current_version' in field
            if not old_finishes_first:
                main = next(w for w in field['writers'] if w['任务'].startswith('主任知作答'))
                assert (main['事项'], main['事项版本']) == ('W1', cards['W1']['版本'])
            main_release.set()
            await asyncio.wait_for(c.turn_queue.join(), 3)
            replies = [e for e in outgoing if e['type'] == 'reply']
            assert replies and all('博物馆' not in str(e) for e in replies)
        finally:
            main_release.set()
            gate_release.set()
            await c.close()
    asyncio.run(run())


def test_committed_snapshot_and_inflight_write_are_reported_separately(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from jshi.situation import SituationStore
    from tests.test_situation_store import propose

    store = SituationStore(tmp_path/'subject.db')
    refs = {'V1': Evidence('photo', 200, related=('frame',))}
    first = propose(store, 'first', 100, {'所处空间': '柜子旁边'})
    store.apply(first)
    before = SimpleNamespace(snap=store.current('stone', 'visit-one'), refs=refs)
    second = propose(store, 'new', 200, {'视野变化': '窗旁出现了一张椅子'}, source='quick_speech',
                     evidence=('frame',), baseline=before.snap)
    writing, release = Event(), Event()
    original_transaction = store._transaction

    @contextmanager
    def paused_commit(*, write=False):
        with original_transaction(write=write) as connection:
            yield connection
            if write:
                writing.set()
                assert release.wait(3)
    monkeypatch.setattr(store, '_transaction', paused_commit)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(store.apply, second)
        try:
            assert writing.wait(3)
            pending = store.writers.material('stone', 'visit-one', before)
            assert pending['writers'][0]['本轮重合材料'] == ['V1']
            assert pending['本轮材料在当前栏目中的写入依据']['V1'] == '未见对应依据'
        finally:
            release.set()
        receipt = future.result(3)
    after = SimpleNamespace(snap=store.current('stone', 'visit-one'), refs=refs)
    handoff = store.writers.material('stone', 'visit-one', after)
    assert 'writers' not in handoff and handoff['current_version'] == receipt['revision']
    assert handoff['本轮材料在当前栏目中的写入依据']['V1'] == ['视野变化']
