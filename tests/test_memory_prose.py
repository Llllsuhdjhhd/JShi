"""The ledger and the visual store retain provenance. Only actual words enter recall."""
from types import SimpleNamespace

import pytest

from jshi.experienceledger import ConsumerKind, InProcessExperienceLedger
from jshi.memory import InProcessMemoryBackend, MemoryShell
from jshi.memory.contracts import MemoryBatch, MemoryExperience
from jshi.memory.port import RecalledFragment
from jshi.memory.prose import recalled_text, understanding
from jshi.memorycontrol import InProcessMemoryControl
from jshi.subject import HistoryKind, HistoryRecord, SubjectRepository
from jshi.vision.memory import VisualMemory


def _snapshot(**options):
    snap = dict(description='客厅的书架上有书。', id='snap', image_available=True, description_frame='f',
                frame='f', described_at=11, captured=12, detections=[dict(box=[1,2,3,4], confidence=.7)],
                analysis=[dict(module='face',score=.4)], field=dict(next_check='检查图像'), reason='local_detection')
    return dict(snap, **options)


def _project(text, *snaps, delivered=False):
    store = SimpleNamespace(associated=lambda subject, refs: snaps, description_delivered=lambda *args: delivered)
    item = MemoryExperience('stone', text, source_ids=('src',), segment_id='seg')
    batch = MemoryBatch('b', 'stone', (item,), 1, 1)
    out, linked = VisualMemory(None, store).prepare_batch(batch)
    row, = out.experiences
    assert row.source_ids == item.source_ids and row.ledger_text_chars == len(text)
    assert linked['seg'] == snaps and item.text == text
    return row


def test_only_visual_words_go_to_the_backend_and_media_remains_linked():
    raw = '甲：可以解释 {"class":"person"} 吗？'
    row = _project(raw, _snapshot(), _snapshot(id='second'))
    assert row.text == raw + '\n匠石当时看到，客厅的书架上有书。'
    assert row.media[0] == dict(reference='f', snapshot='snap', captured_at=12, description='客厅的书架上有书。',
                                description_at=11, kind='image')
    assert _project(raw, _snapshot(), delivered=True).text == raw
    assert _project('客厅的书架上有书。', _snapshot()).text == '客厅的书架上有书。'
    assert _project('甲：你确定门开了吗？', _snapshot(description='门开了')).text == '甲：你确定门开了吗？\n匠石当时看到，门开了。'
    previous = _project('', _snapshot(frame='next'))
    assert previous.text == '匠石先前看到，客厅的书架上有书。'
    assert previous.media[0]['captured_at'] == 11


@pytest.mark.parametrize('text', ['尚未完成线上环境描述。', '仅有本地视觉检测，尚未完成语义观察。',
                                  '{\n "score":0.5\n}', '【本地检测】[{"class":"person"}]',
                                  '下一步观察：请再核对', '【视觉模块证据】[{"module":"face"}]'])
def test_generated_metadata_is_not_a_description_or_an_interpretation(text):
    row = _project('甲：记住哦。', _snapshot(description=text))
    assert row.text == '甲：记住哦。' and row.media[0]['description'] == ''
    assert not understanding(text, known=False)


def test_recalled_text_keeps_dates_and_evidence_scope_but_no_host_log():
    header = '〔近期原文 2026-12-17 21:01；外部经历〕'
    meta = '【本地检测】[{"class":"person"}]\n【视觉模块证据】[{"module":"face"}]'
    old = (header + '\n甲：回来了。\n【环境观察 2026-12-17T13:01:21+00:00；描述依据 2026-12-17T13:01:20+00:00；环境变化 low】'
           '\n客厅里有把椅子。\n下一步观察：看椅子\n' + meta + '\n【匠石稍后对这份材料的理解】人物 · 他刚进门。')
    expected = header + '\n甲：回来了。\n匠石先前看到，客厅里有把椅子。\n匠石稍后认为，他刚进门。'
    empty = (header + '\n【环境观察 2026-12-17T13:01:21+00:00；描述依据 尚未完成；环境变化 unknown】'
             '\n仅有本地视觉检测，尚未完成语义观察。\n' + meta)
    source = RecalledFragment('evt','memory_external',old,old, source_ids=('src',))
    rows = (source, RecalledFragment('skip','memory_external',old,empty), RecalledFragment('log','fact',meta))
    shell = MemoryShell(SimpleNamespace(recall=lambda *a, **k: rows, prepare_recall=lambda *a:(rows,{'src':5})))
    item, = shell.recall('stone','椅子')
    assert item.content == item.text == expected and item.source_ids == ('src',)
    assert source.content == old and recalled_text(expected) == expected
    assert shell.prepare_recall('stone','椅子','p') == ((item,),{'src':5})
    assert recalled_text('甲：请解释【本地检测】[{"class":"person"}]') == '甲：请解释【本地检测】[{"class":"person"}]'
    assert recalled_text('甲：乙 [对象=OBJ-id；轨迹=0；11–21ms]：你好') == '甲（当时标作乙）：你好'


def test_empty_receipts_do_not_leave_memory_facts_or_stall_cursor(tmp_path):
    db = SubjectRepository(tmp_path/'subject.sqlite3')
    ledger = InProcessExperienceLedger()
    shell = MemoryShell(InProcessMemoryBackend(db))
    ledger.append_external('stone',actor_object_id='p',text_raw='明天来。')
    ledger.append_subject_state('stone',state_delta=dict(embodied='无动作'))
    control = InProcessMemoryControl(ledger, shell, flush_max_segments=2)
    assert control.run_once('stone').status == 'ingested'
    assert ledger.consumer_cursor('stone',ConsumerKind.MEMORY) == 2
    record, = db.list_history('stone', HistoryKind.FACT)
    assert record.content['text'] == '明天来。'


def test_direct_history_filters_control_events_before_ranking(tmp_path):
    db = SubjectRepository(tmp_path/'subject.sqlite3')
    for kind, text in [('external_input','甲：现在出发。'),('memory_control_attempted','审核结果'),
                       ('memory_external','【本地检测】[{"class":"person"}]'),('slow_revision','审核已结束')]:
        db.add_history(HistoryRecord(subject_id='stone',kind=HistoryKind.FACT,event_type=kind,content={'text':text}))
    item, = InProcessMemoryBackend(db).recall('stone','审核',limit=1)
    assert item.content == '甲：现在出发。'


def test_visual_trigger_has_no_control_frame_or_placeholder_even_with_other_speakers():
    header = '环境观察：【环境观察变化或观察结果，不是人物发言】'
    ledger = InProcessExperienceLedger()
    ledger.append_external('stone',actor_object_id='room',objects={'语音现场':'room'},
        text_raw=header+'\n仅有本地视觉检测，尚未完成语义观察。\n甲：请看这句。')
    row, = InProcessMemoryControl(ledger, None).build_batch('stone').experiences
    assert row.text == '甲：请看这句。'
