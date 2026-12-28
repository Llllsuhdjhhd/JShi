"""Memory delivery must retain source boundaries inside a shared camera visit."""
from datetime import datetime, timezone
from types import SimpleNamespace

from jshi.memory.contracts import BackendIngestResult, MemoryBatch, MemoryExperience
from jshi.memory.shell import MemoryShell
from jshi.situation import SituationStore


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def delivery(store, *items):
    received = []
    def ingest(batch):
        received.extend(batch.experiences)
        return BackendIngestResult('stone', {})
    shell = MemoryShell(SimpleNamespace(ingest_batch=ingest))
    shell.situation = store
    shell.ingest_batch(MemoryBatch('b', 'stone', items, 1, len(items), created_at=stamp(200)))
    return received


def test_only_directly_cited_person_and_room_are_delivered(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 110)
    store = SituationStore(tmp_path / 'scene.db')
    store.apply(store.propose('stone', session_id='visit', source='fast', source_id='interview',
        occurred_at=100, changes={'交谈':'甲在画室解释灯光', '地点':'大厅', '交谈二':'乙在大厅说明音响'},
        person_ids=['A','B'], evidence=['line-a','line-b','activity'], event_refs=['activity'],
        field_sources={'交谈': {'person_ids':['A'], 'place_id':'画室', 'evidence':['line-a']},
                       '地点': {'person_ids':['B'], 'place_id':'大厅', 'evidence':['line-b']},
                       '交谈二': {'person_ids':['B'], 'place_id':'大厅', 'evidence':['line-b']}}))
    def item(*refs):
        return MemoryExperience('stone','甲说话时提到朋友', {'甲':'A', '乙':'B'}, source_ids=refs,
                                occurred_at=stamp(125), interlocutor='A', segment_id='segment-a')
    for refs in [('activity',), ('activity','line-b'), ('line-a','line-b'), ('line-a',)]:
        raw = item(*refs)
        result, = delivery(store, raw)
        assert result.text.startswith(raw.text) and result.ledger_text_chars == len(raw.text)
        assert '在场：甲' in result.text
        assert all(word not in result.text for word in ('乙', '大厅', '音响'))
        assert ('匠石当时认为，甲在画室解释灯光' in result.text) == ('line-a' in refs)


def test_later_inference_is_not_an_ambient_anchor_or_a_change_of_room(tmp_path, monkeypatch):
    now = [145]
    monkeypatch.setattr('jshi.situation.store.time', lambda: now[0])
    store = SituationStore(tmp_path / 'scene.db')
    def add(at, event, changes):
        receipt = store.apply(store.propose('stone', session_id='visit', source='fast', source_id=event,
            occurred_at=at, changes=changes, person_ids=['A'], evidence=[event]))
        assert receipt['applied_fields'] == list(changes)
    add(90, 'event', {'地点':'旧画室', '活动':'甲调亮了灯光'})
    add(130, 'second', {'地点':'新画室'})
    now[0] = 210
    add(145, 'too-late', {'说明':'来不及进入本批的补充'})
    def item(at):
        return MemoryExperience('stone', '甲在交谈', {'甲':'A'}, source_ids=('event','second','too-late'),
                                occurred_at=stamp(at), interlocutor='A')
    first, second = delivery(store, item(110), item(150))
    assert '匠石稍后认为，甲调亮了灯光' in first.text and '画室' not in first.text
    assert '来到新画室' in second.text and '旧画室' not in second.text and '补充' not in second.text


def test_pending_camera_relation_blocks_prior_room_and_sensor_chatter():
    rows = [
        dict(known_at_cutoff=True, changes={'所处空间': '另一个角度'},
             field_details={'所处空间': {'evidence':['line'],
                 'support': {'space': {'label':'旧房间', 'pending':{'text':'新角度'}}}}}),
        dict(known_at_cutoff=True, changes={'地点':'旧房间', '环境':'前后取景的环境参照能对上'},
             field_details={'地点': {'evidence':['line']},
                            '环境': {'evidence':['line'], 'person_ids':['A']}}),
    ]
    item = MemoryExperience('stone','讲过小王的事情', {'小王':'A'}, source_ids=('line',), occurred_at=stamp(120))
    result, = delivery(SimpleNamespace(for_sources=lambda *a, **kw: rows), item)
    assert result == item


def test_older_room_details_do_not_fill_gaps_after_a_move(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.situation.store.time', lambda: 150)
    store = SituationStore(tmp_path / 'scene.db')
    for at, source, place, facts in [(100, 'first', 'A', {'活动':'甲调整了音响', '室温':'18℃'}),
                                    (120, 'next', 'B', {'地点':'书房'})]:
        store.apply(store.propose('stone', session_id='visit', source='fast', source_id=source,
                    occurred_at=at, changes=facts, place_id=place, person_ids=['A'], evidence=[source]))
    item = MemoryExperience('stone', '甲在交谈', {'甲':'A'}, source_ids=('first','next'),
                            occurred_at=stamp(160), interlocutor='A')
    result, = delivery(store, item)
    assert '书房' in result.text and '音响' not in result.text and '18' not in result.text
