"""End-to-end persistence with temporary, synthetic profiles only."""
from contextlib import closing
import json
import sqlite3

import pytest

from jshi.core import archive
from jshi.core.data_space import MANIFEST, DataSpaceError, prepare_space
from jshi.core.diagnostics import iter_diagnostics
from jshi.core.withdrawal import apply_withdrawal
from jshi.effectiveness.step_inputs import StepInputStore
from jshi.experienceledger import SqliteExperienceLedger, ConsumerKind, ContextAssessment
from jshi.memory.modules import open_runtime_space
from jshi.subject import SubjectRepository, HistoryRecord, HistoryKind


def _seed(root):
    with open_runtime_space(root, purpose='live', entrypoint='fixture', subject_id='stone') as space:
        repo = SubjectRepository(root/'subject.sqlite3')
        ledger = SqliteExperienceLedger(repo.path)
        first = ledger.append_external('stone', actor_object_id='a', text_raw='synthetic hello')
        ledger.advance_consumer_cursor('stone', ConsumerKind.MEMORY, first.sequence)
        ledger.apply_context_assessment('stone')
        repo.add_history(HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='external_input',
                                       content={'text':'synthetic hello'}))
        (root/'model_settings.local.json').write_text('{"key":"test-sensitive"}')
        (root/'voiceprints.json').write_text('{"audio":"test-sensitive"}')
        (root/'phone-tls').mkdir()
        (root/'phone-tls/server.key').write_text('simulated')
        return space.space_id, first.segment_id


def test_snapshot_is_offline_and_does_not_replace_sources(tmp_path):
    root = tmp_path/'live'
    with prepare_space(root):
        with pytest.raises(DataSpaceError):
            archive.trial(root, tmp_path/'busy')
    with pytest.raises(ValueError):
        archive.trial(root, root/'copy')
    assert not (root/'copy').exists() and not (tmp_path/'busy').exists()
    with pytest.raises(ValueError):
        archive.trial(root, root)


def test_legacy_multi_subject_requires_inventory_before_registration(tmp_path):
    root = tmp_path / 'legacy profile'
    root.mkdir()
    identities = [{'subject_id': sid, 'name': 'private name', 'origin': 'fixture'}
                  for sid in ('stone', 'probe')]
    (root / 'identities.json').write_text(json.dumps(identities))
    ledger = SqliteExperienceLedger(root / 'subject.sqlite3')
    ledger.append_external('stone', actor_object_id='a', text_raw='private experience')
    (root / 'hang.jsonl').write_text(
        '{"subject_id":"probe","status":"notified","need":"private task"}\n'
        '{"subject_id":"stone"}\n{"subject_id":"stone"}\n{}\ntruncated\n'
    )
    before = {p: p.read_bytes() for p in root.iterdir()}
    with pytest.raises(DataSpaceError, match='jshi.data audit'):
        open_runtime_space(root, purpose='live', entrypoint='cli.vision', subject_id='stone',
                           allow_legacy=True)
    report = archive.audit(root)
    inventory = report['subject_inventory']
    assert inventory['identity_ids'] == ['stone', 'probe']
    assert inventory['database_rows']['experience_segments'] == {'stone': 1}
    assert inventory['tool_log_rows']['hang.jsonl'] == {
        'by_subject': {'probe': 1, 'stone': 2}, 'unattributed': 2}
    assert 'private' not in json.dumps(report)
    assert not (root / MANIFEST).exists() and not (root / 'runs').exists()
    assert not (root / '.jshi-store.json').exists()
    assert all(p.read_bytes() == payload for p, payload in before.items())


@pytest.mark.parametrize('pending_wal', [False, True])
def test_offline_inventory_includes_committed_wal_without_creating_sidecars(tmp_path, pending_wal):
    import shutil

    root = tmp_path / 'stopped'
    root.mkdir()
    source = tmp_path / 'source.sqlite3'
    with closing(sqlite3.connect(source)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE activities (subject_id TEXT)')
        db.execute("INSERT INTO activities VALUES ('one')")
        db.commit()
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        if pending_wal:
            db.execute("INSERT INTO activities VALUES ('two')")
            db.commit()
            shutil.copyfile(str(source) + '-wal', root / 'subject.sqlite3-wal')
        shutil.copyfile(source, root / 'subject.sqlite3')
    before = {p: p.read_bytes() for p in root.iterdir()}
    result = archive.audit(root)['subject_inventory']['database_rows']
    assert result['activities'] == ({'one': 1, 'two': 1} if pending_wal else {'one': 1})
    assert {p: p.read_bytes() for p in root.iterdir()} == before


def test_trial_has_distinct_identity_readable_history_and_no_devices(tmp_path):
    root, dest = tmp_path/'live', tmp_path/'copy'
    original, seg = _seed(root)
    archive.trial(root, dest)
    manifest = json.loads((dest/MANIFEST).read_text())
    assert manifest['source_space_id'] == original != manifest['space_id']
    assert not (dest/'model_settings.local.json').exists()
    assert not (dest/'voiceprints.json').exists()
    assert not (dest/'phone-tls').exists()
    with open_runtime_space(dest, purpose='trial', entrypoint='fixture', subject_id='stone'):
        ledger = SqliteExperienceLedger(dest/'subject.sqlite3')
        assert ledger.list_experiences('stone')[0].segment_id == seg
        ledger.append_external('stone', actor_object_id='b', text_raw='copy only')
    assert archive.audit(root)['checkpoints']['subject.sqlite3']['segments_by_purpose'] == {'live':1}
    assert archive.audit(dest)['checkpoints']['subject.sqlite3']['segments_by_purpose'] == {'live':1,'trial':1}
    assert archive.audit(root)['checkpoints']['subject.sqlite3']['history_by_purpose'] == {'live':1}


def test_encrypted_relocation_and_revocation_before_publication(tmp_path):
    pytest.importorskip('cryptography')
    root, dest = tmp_path/'live', tmp_path/'restored'
    package, key = tmp_path/'package', tmp_path/'key'
    original, seg = _seed(root)
    archive.new_key(key)
    archive.backup(root, package, key)
    assert all(b'synthetic hello' not in f.read_bytes() for f in package.iterdir())
    archive.restore(package, dest, key, authority=root)
    with open_runtime_space(dest, purpose='live', entrypoint='fixture') as space:
        assert space.space_id == original
        ledger = SqliteExperienceLedger(dest/'subject.sqlite3')
        assert ledger.consumer_cursor('stone', ConsumerKind.MEMORY) == 1
        assert ledger.list_experiences('stone')[0].segment_id == seg
    with pytest.raises(ValueError):
        archive.restore(package, dest, key, authority=root)
    apply_withdrawal(root, 'stone', 'segment', seg)
    clean = tmp_path/'clean'
    archive.restore(package, clean, key, authority=root)
    assert not SqliteExperienceLedger(clean/'subject.sqlite3').list_experiences('stone')
    assert (clean/'withdrawals.json').is_file()


def test_damaged_or_mismatched_package_never_published(tmp_path):
    pytest.importorskip('cryptography')
    from cryptography.fernet import InvalidToken
    root, other = tmp_path/'live', tmp_path/'other'
    package, key, dest = tmp_path/'backup', tmp_path/'key', tmp_path/'restore'
    _seed(root)
    _seed(other)
    archive.new_key(key)
    archive.backup(root, package, key)
    with pytest.raises(ValueError):
        archive.restore(package, dest, key, authority=other)
    assert not dest.exists()
    (package/'000000000000').write_bytes(b'broken')
    with pytest.raises(InvalidToken):
        archive.restore(package, dest, key, authority=root)
    assert not dest.exists() and not list(tmp_path.glob('.jshi-transfer-*'))


@pytest.mark.parametrize('mode', ['full','summary','off'])
def test_receipts_survive_optional_detail_policy(tmp_path, monkeypatch, mode):
    monkeypatch.setenv('JSHI_DIAGNOSTICS',mode)
    root = tmp_path/'live'
    with prepare_space(root, subject_id='stone'):
        repo = SubjectRepository(root/'subject.sqlite3')
        record = HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='voice_jev_diagnostics',
            content={'route':'main','timed_out':True,'failure_kind':'timeout','model_raw':'big private text',
                     'input_ids':['i1'],'prompt_activity_id':'j1','stages':[{'t':3}]})
        repo.add_history(record)
        fact = repo.list_history('stone')[-1]
        assert fact.content['record_id'] == record.id and fact.content['timed_out']
        assert 'stages' not in fact.content and 'model_raw' not in fact.content
        steps = StepInputStore(root/'step_inputs.jsonl',max_bytes=64)
        for i in range(4):
            steps.append_call(subject_id='stone',activity_id=str(i),purpose='subject_activity',
                              model='m',system_text='x'*500,user_text='y',capability={'画面':'未取得'},
                              visibility={'recall_ids':['e1']},source_refs=['ref'+str(i)])
        steps.confirm_capabilities('stone','0','subject_activity',{'画面':'未取得'},['ref0'])
        assert '模型已返回' in steps.capabilities_for('stone',['ref0'])
        if mode != 'full':
            assert not steps.path.exists()
    rows = list(iter_diagnostics(root/'diagnostics/voice_jev_diagnostics.jsonl'))
    assert bool(rows) == (mode == 'full')
    if rows:
        assert rows[-1]['record_id'] == record.id
    with closing(sqlite3.connect(root/'evidence.sqlite3')) as db:
        assert db.execute("select count(*) from capability_receipts where json_extract(payload, '$.visibility.recall_ids[0]')='e1'").fetchone()[0] == 4


def test_ledger_windows_and_non_contiguous_batches(tmp_path):
    from jshi.memorycontrol.inprocess import InProcessMemoryControl
    path = tmp_path/'db'
    ledger = SqliteExperienceLedger(path)
    for n in range(151):
        ledger.append_external('stone',actor_object_id='a',text_raw=str(n))
        ledger.apply_context_assessment('stone', assessment=ContextAssessment(remove=ledger.current_context_view('stone').segment_refs))
    reopened = SqliteExperienceLedger(path)
    assert reopened.head_sequence('stone') == 151
    assert len(reopened._state('stone').segments) == 128
    full = reopened.list_experiences('stone')
    assert len(full) == 151
    assert reopened.recent_experiences('stone',12,with_text=True) == full[-12:]
    assert reopened.source_segments('stone',[full[-1].segment_id, full[0].segment_id]) == (full[0],full[-1])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE experience_segments SET payload=json_set(payload,'$.state_delta',json(?)) WHERE sequence=2",
                   ('{"withdrawn":true}',))
    assert [row.sequence for row in reopened.read_experience_page('stone', limit=2)] == [1, 3]
    assert not reopened.experiences_by_ids('stone', [full[1].segment_id])
    assert not reopened.source_segments('stone',[full[1].segment_id])
    control = InProcessMemoryControl(reopened, object())
    batch = control.build_batch('stone')
    assert batch.sequences[:2] == (1,3)
    assert control._consumed_sequence(batch,{batch.experiences[1].segment_id:['e']}) == 3
    receipt = reopened.register_ingest(batch)
    assert receipt.segments[1] == batch.experiences[1].segment_id
    again = SqliteExperienceLedger(path)
    again.mark_ingesting(receipt.ingest_id)
    assert again.list_ingest_entries('stone')[0].status == 'ingesting'


def test_handoff_projections_are_scoped_reviewed_and_revocable(tmp_path):
    from jshi.core.exchange import exchange, handoff
    root = tmp_path/'live'
    _seed(root)
    with prepare_space(root, subject_id='stone'):
        repo = SubjectRepository(root/'subject.sqlite3')
        review = HistoryRecord(subject_id='stone', kind=HistoryKind.SUBJECT, event_type='introspection_done',
            content={'activity_id':'a', 'model_tag':'private_model'}, source_ids=('a','e'))
        repo.add_history(review)
        repo.add_history(HistoryRecord(subject_id='stone', kind=HistoryKind.FACT, event_type='voice_jev_diagnostics',
            content={'timed_out':True,'model_raw':'private_model'}))
        repo.flush_history()
    (root/'param_overlay.json').write_text('{"history":[{"at":"then","version":1,"values":{"private":0}}]}')
    with pytest.raises(ValueError):
        handoff(root,'other',review.id,'latency',apply=True)
    with pytest.raises(ValueError):
        handoff(root,'stone','missing','latency',apply=True)
    assert handoff(root,'stone',review.id,'latency')['preview']
    assert not exchange(root,'stone')['topics']
    for _ in range(2):
        handoff(root,'stone',review.id,'latency',apply=True)
    data = exchange(root,'stone')
    assert len(data['topics']) == 1 and data['topics'][0]['source_ids'] == ['a','e']
    assert data['objective_notes'][0]['fact'] == 'gate_timeout'
    assert data['configuration_history'][0]['version'] == 1 and 'private' not in json.dumps(data)
    apply_withdrawal(root,'stone','history',review.id)
    assert not exchange(root,'stone')['topics']


def test_receipt_compacts_nested_gate_without_altering_the_live_input(tmp_path):
    root = tmp_path/'live'
    call = {'prompt_activity_id':'a1','decision_reason':'addressed to me',
            'items':[{'n':1, 'speaker_level':'tentative', 'speaker_reason':'long'}],
            'stages':[{'raw':'x'*5000}],'model_error':'debug-only'}
    with prepare_space(root, subject_id='stone'):
        repo = SubjectRepository(root/'subject.sqlite3')
        repo.add_history(HistoryRecord(subject_id='stone',kind=HistoryKind.FACT, event_type='external_input',
            content={'text':'hello', 'envelope':{'jev_calls':[call],'input_id':'i1'}}))
        stored = repo.list_history('stone')[0].content['envelope']['jev_calls'][0]
        assert stored['items'] == [{'n':1,'speaker_level':'tentative'}]
        assert stored['prompt_activity_id'] == 'a1' and stored['decision_reason'] == 'addressed to me'
        assert 'stages' not in stored and 'model_error' not in stored and call['stages']
    assert not repo._history.thread.is_alive()
    with pytest.raises(DataSpaceError):
        repo.add_history(HistoryRecord(subject_id='stone',kind=HistoryKind.FACT,event_type='late',content={}))


def test_failed_attempt_needs_matching_segments_generation_and_cursor(tmp_path):
    from jshi.memorycontrol.inprocess import InProcessMemoryControl
    path = tmp_path/'subject.sqlite3'
    ledger = SqliteExperienceLedger(path, memory_namespace='old:1')
    ledger.append_external('stone', actor_object_id='a', text_raw='a')
    batch = InProcessMemoryControl(ledger, object()).build_batch('stone')
    failed = ledger.register_ingest(batch)
    ledger.mark_failed(failed.ingest_id, reason='timeout')
    assert archive._checkpoint(path)['unsettled'] == 1
    other = SqliteExperienceLedger(path, memory_namespace='new:1')
    other.mark_ingested(other.register_ingest(batch).ingest_id)
    other.advance_consumer_cursor('stone', ConsumerKind.MEMORY, 1)
    assert archive._checkpoint(path)['unsettled'] == 1
    ledger = SqliteExperienceLedger(path, memory_namespace='old:1')
    ledger.mark_ingested(ledger.register_ingest(batch).ingest_id)
    assert archive._checkpoint(path)['unsettled'] == 1
    ledger.advance_consumer_cursor('stone', ConsumerKind.MEMORY, 1)
    assert archive._checkpoint(path)['unsettled'] == 0


def test_direct_lineage_review_and_withdrawal_keep_shared_material(tmp_path):
    from jshi.core.lineage import review_sources
    from jshi.memorycontrol.inprocess import InProcessMemoryControl
    root = tmp_path/'origin'
    with open_runtime_space(root, purpose='live', entrypoint='fixture', subject_id='stone'):
        repo = SubjectRepository(root/'subject.sqlite3')
        fact = HistoryRecord(subject_id='stone',kind=HistoryKind.FACT,event_type='external_input',
                             content={'text':'sensitive'})
        repo.add_history(fact)
        ledger = SqliteExperienceLedger(repo.path)
        segment = ledger.append_external('stone', actor_object_id='a', text_raw='sensitive',source_ids=(fact.id,))
        shared = ledger.append_external('stone', actor_object_id='b',text_raw='other',source_ids=(fact.id,'second'))
        batch = InProcessMemoryControl(ledger,object()).build_batch('stone')
        ledger.mark_ingested(ledger.register_ingest(batch).ingest_id,stored_marks={segment.segment_id:'memory1'})
    reviewed = review_sources(root,'stone',records=[fact.id,'missing'])['records']
    assert reviewed[0]['purpose'] == 'live' and reviewed[0]['memory_events'] == ['memory1']
    assert reviewed[0]['segments'][1]['multiple_sources'] and not reviewed[1]['found']
    assert 'sensitive' not in json.dumps(reviewed)
    archive.trial(root,tmp_path/'trial')
    assert review_sources(tmp_path/'trial','stone',records=[fact.id])['records'][0]['purpose']=='inherited'
    result = apply_withdrawal(root,'stone','history',fact.id,'derived')
    assert 'mixed_segment_review' in result['pending'] and 'memory1' in result['refs']
    assert not SqliteExperienceLedger(repo.path).list_experiences('stone')
    with closing(sqlite3.connect(repo.path)) as db:
        raw = db.execute('SELECT payload FROM experience_segments WHERE segment_id=?',(shared.segment_id,)).fetchone()
        held = json.loads(raw[0])
        assert held['state_delta']['review_required'] and held['text_raw'] == 'other'
    from jshi.app.web_data import WebData
    assert WebData(root,'stone').read('subject:experience_segments')['total'] == 0
    assert not review_sources(root,'stone',records=[fact.id])['records'][0]['found']


def test_read_only_console_does_not_bypass_quarantine(tmp_path):
    from jshi.app.web_data import WebData
    (tmp_path/'rems').mkdir()
    with closing(sqlite3.connect(tmp_path/'rems/rems.db')) as db, db:
        db.execute('CREATE TABLE events(event_id,subject_id)')
        db.execute("INSERT INTO events VALUES ('e','s')")
    browser = WebData(tmp_path,'s')
    assert browser.read('memory:events')['total'] == 1
    apply_withdrawal(tmp_path,'s','memory','e')
    entry = next(row for row in browser.catalog() if row['id']=='memory:events')
    assert not entry['available'] and not browser.read('memory:events')['rows']
    assert entry['path'] == 'rems/rems.db'


def test_stale_prompt_writer_cannot_recreate_files(tmp_path):
    root = tmp_path/'test'
    with prepare_space(root):
        store = StepInputStore(root/'step_inputs.jsonl')
    with pytest.raises(DataSpaceError):
        store.append_call(subject_id='stone', activity_id='old', purpose='subject_activity',
                          model='m', system_text='a', user_text='b', capability={'a':1})
    assert not store.path.exists() and not (root/'evidence.sqlite3').exists()


def test_pixel_budget_prevents_orphans_without_dropping_existing_evidence(monkeypatch):
    from jshi.situation.field_journal import save_pixels
    monkeypatch.setenv('JSHI_FIELD_PIXEL_BYTES','4')
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript('CREATE TABLE field_pixels(hash TEXT PRIMARY KEY, data BLOB);'
                         'CREATE TABLE field_frames(subject TEXT,frame TEXT,hash TEXT, PRIMARY KEY(subject,frame));')
        save_pixels(db,'s',{'a':b'1234','b':b'1234','c':b'55'})
        assert db.execute('select count(*) from field_frames').fetchone()[0] == 2
        assert db.execute('select bytes,rejected from field_pixel_usage').fetchone() == (4,1)
        save_pixels(db,'s',{'a':b'123'})
        assert db.execute('select count(*) from field_pixels').fetchone()[0] == 1
