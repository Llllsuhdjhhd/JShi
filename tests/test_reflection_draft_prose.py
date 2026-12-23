"""Only generated drafts are screened. Metadata and original excerpts stay separate."""
import json
import time

import pytest

from jshi.reflection import retention
from jshi.reflection.memory_store import ReflectionMemoryStore, dump


@pytest.fixture
def store(tmp_path):
    return ReflectionMemoryStore(tmp_path / 'reflection_memory.sqlite3')


def draft(content='见面前先核对时间。', relation='本次与上次安排不同。'):
    return dict(content=content, relation=relation, source_ids=['original'])


@pytest.mark.parametrize('value', [
    '{"audit":{"run_id":"hidden","latency":45}}',
    '[\n {"class":"person","confidence":0.8}\n]',
    '看见一个人。\n【本地检测】[{"class":"person"}]',
    '【视觉模块证据】[{"module":"objects"}]',
    '【本地画面位置观察，时间 123.4】[{"class":"chair"}]',
    '甲 [对象=OBJ-USER；轨迹=0；0–999ms]：你好。',
    '此处记录了 OBJ-1234567890abcdef1234567890abcdef 的位置。',
    '某人 [轨迹=2；300–999ms] 说话。',
    '【回应处理】按发生顺序，后项可更新前项。',
    '匠石：（播放器确认此句播放完成）你好。',
    '【环境观察 2026-12-17T10:00:00+00:00；描述依据 尚未完成；环境变化 none】',
    '【匠石稍后对这份材料的理解】位置 · 书房',
    '一段记录\n {"activity_id":"hidden"}',
])
def test_machine_draft_never_becomes_a_sample_or_reason(store, value):
    assert store.add_candidates('stone', [draft(value), draft(relation=value)], {'original'}, 'p') == []
    assert not store.samples('stone')


def test_natural_discussion_survives_with_scope_and_evidence(store):
    text = '甲问过 JSON 字段 {"class":"person"} 的意思，也讨论过 150ms 的延迟和轨迹。'
    raw = '【本地检测】[{"class":"person"}]'
    item, = store.prepare_candidates([draft(text)], {'original'}, 'OBJ-USER', 'stone',
                                      evidence={'original':raw})
    assert item['evidence_excerpts'] == {'original':raw}
    with store.connect() as db:
        key, = store._insert_samples('stone', [item], db)
    assert store.admit('stone', [key], 0, choices={}) == [key]
    with store.connect() as db:
        saved = json.loads(db.execute('SELECT payload FROM insights WHERE id=?', (key,)).fetchone()[0])
    assert saved['content'] == text and saved['source_ids'] == ['original']
    assert saved['object_id'] == 'OBJ-USER'
    assert 'evidence_excerpts' not in saved


def test_old_jobs_and_deferred_drafts_cannot_bypass_prose_check(store):
    item = dict(draft('{"detector":"local"}'), id='old', object_id='p', kind='reflection_insight')
    with store.connect() as db:
        assert store._insert_samples('stone', [item], db) == []
        payload = dump(item)
        db.execute('INSERT INTO pressure VALUES(?,?,?,?,?,?,?)', ('stone','old','A',payload,len(payload),1,time.time()))
        db.execute('INSERT INTO memory_deferred VALUES(?,?,?,?)', ('stone','old','{}',0))
    retention.maintain(store,'stone',time.time())
    with store.connect() as db:
        assert not db.execute('SELECT 1 FROM insights').fetchone()
        assert not db.execute('SELECT 1 FROM memory_deferred').fetchone()
        assert db.execute('SELECT payload FROM pressure').fetchone()[0] == payload
