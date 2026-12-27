from contextlib import closing
from hashlib import sha256
import json
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.core.withdrawal import (
    apply_withdrawal, assert_usable, main, plan_withdrawal, replay_withdrawals, withdrawal_status,
)
from jshi.experienceledger import SqliteExperienceLedger
from jshi.memory.port import RecalledFragment
from jshi.memory.shell import MemoryShell
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.voice.personal_store import PersonalStore
from jshi.voice.recent_audio import RecentAudio


def frame(root):
    root.mkdir(exist_ok=True)
    with closing(sqlite3.connect(root / 'subject.sqlite3')) as db, db:
        db.executescript("""
            create table field_frames(subject, frame, hash);
            create table field_pixels(hash, data);
            insert into field_frames values ('s','one','shared'),('other','one','shared'),('s','two','private');
            insert into field_pixels values ('shared',X'11'),('private',X'22');
        """)


def test_preview_shared_pixel_and_replay_before_open(tmp_path, capsys):
    root, backup = tmp_path / 'live', tmp_path / 'restored'
    frame(root)
    shutil.copytree(root, backup)
    manifest(root)
    manifest(backup)
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    args = ['--data-dir',str(root),'--subject-id','s','--kind','field_frame','--target-id','one']
    main(args)
    assert json.loads(capsys.readouterr().out)['preview']
    assert before == {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    main([*args,'--apply'])
    apply_withdrawal(backup, 's', 'field_frame', 'two')
    for _ in range(2):
        result = replay_withdrawals(backup, root)
        assert not result['blocked'] and len(result['entries']) == 2
        assert_usable(backup)
        with closing(sqlite3.connect(backup / 'subject.sqlite3')) as db:
            assert db.execute('select * from field_frames').fetchall() == [('other','one','shared')]
            assert db.execute('select hash from field_pixels').fetchall() == [('shared',)]
    assert len(withdrawal_status(root)['entries']) == 1


def test_reject_invalid_journal_and_symlink(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    frame(tmp_path)
    (root/'subject.sqlite3').symlink_to(tmp_path/'subject.sqlite3')
    with pytest.raises(ValueError):
        apply_withdrawal(root, 's', 'field_frame', 'one')
    (root/'withdrawals.json').write_text('{"version":1,"entries":[{}]}')
    with pytest.raises(ValueError):
        assert_usable(root)
    with pytest.raises(ValueError):
        plan_withdrawal(root, 's', 'DELETE FROM field_pixels', 'one')


def test_interruption_marks_unfinished_job_and_retries(tmp_path, monkeypatch):
    from jshi.core import withdrawal_records
    frame(tmp_path)
    original = withdrawal_records.Withdrawal.frame
    def crash(work):
        original(work)
        if work.write:
            raise OSError('interrupted')
    monkeypatch.setattr(withdrawal_records.Withdrawal, 'frame', crash)
    with pytest.raises(OSError):
        apply_withdrawal(tmp_path, 's', 'field_frame', 'two')
    with pytest.raises(ValueError):
        assert_usable(tmp_path)
    monkeypatch.undo()
    replay_withdrawals(tmp_path, tmp_path)
    assert_usable(tmp_path)


def test_audio_mutes_interval_and_retires_positive_and_negative_models(tmp_path):
    bucket = sha256(b's').hexdigest()[:16]
    audio = RecentAudio(tmp_path/'recent_audio'/bucket)
    audio.append('capture', 0, b'A' * 32000)
    audio.save_input('in', 'capture', {'start_ms': 100, 'end_ms': 400})
    bank = PersonalStore(PersonalStore.subject_root(tmp_path, 's'))
    sid = bank.save(b'B' * 9600, 'owner', 'session', 'in', source='manual')
    keep = bank.save(b'C' * 9600, 'other', 'session', 'new', source='manual')
    voice = tmp_path/'voiceprints.json'
    voice.write_text(json.dumps({'entries': {'old': {'pcm':'old', 'references': [
        {'session_id':'session','input_id':'in','embedding':[1]},
        {'session_id':'other','input_id':'in','embedding':[2]},
    ]}}}))
    pointers = []
    for owner in ('owner', 'other'):
        path = bank.root/'models'/sha256(owner.encode()).hexdigest()/'versions.json'
        path.parent.mkdir(parents=True)
        path.write_text('{}')
        pointers.append(path)
    result = apply_withdrawal(tmp_path, 's', 'audio', 'in', 'derived')
    assert result['counts']['retired_models'] == 2
    assert all(not p.exists() for p in pointers)
    assert audio.get('in') is None
    assert audio.segment('capture', 0, 1000) == b'A'*3200 + bytes(9600) + b'A'*19200
    reopened = RecentAudio(audio.root)
    reopened.append('capture', 0, b'D'*32000)
    reopened.append('capture', 7000, b'E'*500)
    reopened.save_input('in', 'capture', {'start_ms': 100, 'end_ms': 400})
    assert reopened.get('in') is None
    assert reopened.segment('capture', 0, 1000) == b'D'*3200 + bytes(9600) + b'D'*19200
    assert bank.sample(sid) is None and bank.sample(keep)
    saved = json.loads(voice.read_text())['entries']['old']
    assert saved['embedding'] == [2] and 'pcm' not in saved
    assert bank.save(b'B' * 9600, 'owner', 'session', 'in', source='manual') is None


def test_segment_tombstone_and_derived_learning(tmp_path):
    ledger = SqliteExperienceLedger(tmp_path/'subject.sqlite3')
    segment = ledger.append_external('s',actor_object_id='a',text_raw='old')
    keep = ledger.append_external('s',actor_object_id='a',text_raw='keep')
    ledger.apply_context_assessment('s')
    store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    with store.connect() as db:
        for ident, ref in [('i1',segment.segment_id),('i2','insight:i1'),('i3',keep.segment_id)]:
            payload = json.dumps({'id':ident,'source_ids':[ref],'content':'memo','object_id':'a'})
            db.execute('INSERT INTO insights(subject,id,payload,bytes,created) VALUES(?,?,?,?,0)', ('s',ident,payload,10))
        db.execute("INSERT INTO standards(subject,text,evidence,snapshot,created) VALUES('s','rule','{}',?,0)",
                   (json.dumps(['i1']),))
        db.execute("INSERT INTO thought_jobs(subject,mode,payload,theme,created) VALUES('s','review',?,'',0)",
                   (json.dumps({'source_ids':[segment.segment_id]}),))
    apply_withdrawal(tmp_path, 's', 'segment', segment.segment_id, 'derived')
    reopened = SqliteExperienceLedger(tmp_path/'subject.sqlite3')
    assert reopened.head_sequence('s') == 2
    assert reopened.read_experience_page('s') == (keep,)
    assert 'old' not in reopened.current_context_view('s').context_text
    store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    assert store.latest_standard('s') is None and not store.pending_thought('s')
    with store.connect() as db:
        assert [r[0] for r in db.execute('SELECT id FROM insights')] == ['i3']
    shell = MemoryShell(SimpleNamespace(recall=lambda *a, **kw: (
        RecalledFragment('z','fact','hidden',source_ids=(segment.segment_id,)),
        RecalledFragment('k','fact','allowed',source_ids=(keep.segment_id,)),
    )))
    shell.reflection_store = store
    assert [r.event_id for r in shell.recall('s', 'q')] == ['k']
    assert [r.event_id for r in shell.recall('another', 'q')] == ['z','k']
    assert shell.portrait('s', 'a') is None


def test_photo_removes_only_matching_compatibility_image(tmp_path):
    path = tmp_path / 'person_photos.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            create table person_photos(subject_id,object_id,image);
            create table person_photo_history(subject_id,object_id,id,frame,image);
            insert into person_photos values('s','a',X'01'), ('s','b',X'01');
            insert into person_photo_history values('s','a','key','',X'01'), ('s','a','other','',X'02');
        """)
    apply_withdrawal(tmp_path, 's', 'photo', 'key')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT object_id FROM person_photos').fetchall() == [('b',)]
        assert db.execute('SELECT id FROM person_photo_history').fetchall() == [('other',)]


def test_offline_lock_excludes_live_profile(tmp_path):
    from jshi.core.data_space import offline_lock, DataSpaceError
    frame(tmp_path)
    with offline_lock(tmp_path), pytest.raises(DataSpaceError):
        apply_withdrawal(tmp_path, 's', 'field_frame', 'one')
    assert not (tmp_path/'withdrawals.json').exists()


def test_field_journal_budget_trigger_and_late_rewrite(tmp_path, monkeypatch):
    from jshi.situation.field_journal import initialize, save_pixels
    monkeypatch.setenv('JSHI_FIELD_PIXEL_BYTES', '100')
    path = tmp_path / 'subject.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        initialize(db)
        save_pixels(db, 's', {'one':b'frame', 'other':b'keep'})
    apply_withdrawal(tmp_path, 's', 'field_frame', 'one')
    with closing(sqlite3.connect(path)) as db, db:
        save_pixels(db, 's', {'one':b'frame'})
        assert db.execute('SELECT bytes FROM field_pixel_usage').fetchone() == (4,)
        assert db.execute('SELECT frame FROM field_frames').fetchall() == [('other',)]


@pytest.mark.parametrize('target', ['middle', 'reference'])
def test_field_withdrawal_invalidates_either_end_of_an_overlap_only_for_this_subject(tmp_path, target):
    from jshi.situation.field_journal import initialize, save_pixels
    path = tmp_path / 'subject.sqlite3'
    originals = json.dumps([{'frame': 'middle'}, {'frame': 'reference'}])
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        initialize(db)
        for subject in ('s', 'other'):
            save_pixels(db, subject, {'middle': b'first', 'reference': b'second'})
            db.execute("""insert into field_place_view_masks values
                (?, 'middle', '[]'), (?, 'reference', '[]')""", (subject, subject))
            db.execute("""insert into field_place_overlaps values
                (?, 1, 'middle', ?, 1, 1, '[]', 1, 'reference', ?, '[]', '[]')""",
                (subject, sha256(b'first').hexdigest(), sha256(b'second').hexdigest()))
            db.execute("""insert into field_place_evidence(subject,input_ids,originals,status,facts,detail,updated)
                values(?, '[1]', ?, '已核对', '[]', '', 1)""", (subject, originals))
    apply_withdrawal(tmp_path, 's', 'field_frame', target)
    assert_usable(tmp_path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('select subject from field_place_overlaps').fetchall() == [('other',)]
        assert db.execute('select subject,frame from withdrawn_frames').fetchall() == [('s', target)]
        expected = {(s, f) for s in ('s', 'other') for f in ('middle', 'reference')} - {('s', target)}
        assert set(db.execute('select subject,frame from field_place_view_masks')) == expected
        assert set(db.execute('select subject,frame from field_frames')) == expected
        assert set(db.execute('select subject,status,facts from field_place_evidence')) == {
            ('s', '已撤回', None), ('other', '已核对', '[]')}


@pytest.mark.parametrize('trigger', [
    'field_place_mask_withdraw', 'place_overlap_withdraw', 'field_evidence_withdraw', 'field_pixel_removed',
])
def test_field_withdrawal_rejects_modified_trigger_even_with_the_expected_target_table(tmp_path, trigger):
    from jshi.situation.field_journal import initialize, save_pixels
    path = tmp_path / 'subject.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        initialize(db)
        save_pixels(db, 's', {'one': b'pixels'})
        original = db.execute("select sql from sqlite_master where type='trigger' and name=?", (trigger,)).fetchone()[0]
        altered = original.replace('subject=old.subject and ', '').replace('bytes-length(old.data)', '0')
        assert altered != original
        db.execute(f'drop trigger {trigger}')
        db.execute(altered)
    with pytest.raises(sqlite3.DatabaseError, match='not authorized'):
        apply_withdrawal(tmp_path, 's', 'field_frame', 'one')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('select frame from field_frames').fetchall() == [('one',)]
    assert withdrawal_status(tmp_path)['blocked']


def test_unrelated_backup_trigger_cannot_delete_data(tmp_path):
    frame(tmp_path)
    with closing(sqlite3.connect(tmp_path/'subject.sqlite3')) as db, db:
        db.executescript('''CREATE TABLE protected(data);
            INSERT INTO protected VALUES('keep');
            CREATE TRIGGER field_pixel_removed AFTER DELETE ON field_pixels
            BEGIN DELETE FROM protected; END;''')
    with pytest.raises(sqlite3.DatabaseError):
        apply_withdrawal(tmp_path, 's', 'field_frame', 'two')
    with closing(sqlite3.connect(tmp_path/'subject.sqlite3')) as db:
        assert db.execute('SELECT data FROM protected').fetchall() == [('keep',)]
    assert withdrawal_status(tmp_path)['blocked']


def manifest(root, *, owner='A', space='space', module='main', generation=1):
    from jshi.core.data_space import MANIFEST, STORE_MARKER
    store_id = 'db-' + module
    path = root/module
    path.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path/'memory.sqlite3')) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS histories(subject_id,id,content)')
    (root/'memory-modules.json').write_text(json.dumps({
        'default':module, 'modules':{module:{'data_dir':module,'backend':'inprocess'}}}))
    (path/STORE_MARKER).write_text(json.dumps(dict(space_id=space,storage_id=store_id,generation=generation)))
    record = dict(storage_id=store_id,generation=generation,backend='inprocess',path=module,
                  initialized=True,cursor_namespace=f'{store_id}:{generation}')
    data = dict(schema_version=1,space_id=space,run_purpose='live',subject_id='s',owner_id=owner,
                root=str(root),stores={module:record},active_store=module)
    (root/MANIFEST).write_text(json.dumps(data))


def test_wrong_authority_and_wrong_subject_rejected_before_replay(tmp_path):
    root, wrong = tmp_path/'restore', tmp_path/'unrelated'
    frame(root)
    frame(wrong)
    manifest(root)
    manifest(wrong, owner='different')
    apply_withdrawal(wrong, 's', 'field_frame', 'one')
    with pytest.raises(ValueError):
        replay_withdrawals(root, wrong)
    with pytest.raises(ValueError):
        apply_withdrawal(root, 'other', 'field_frame', 'one')
    with pytest.raises(ValueError):
        apply_withdrawal(root, 's', 'field_frame', 'unknown')
    assert not (root / 'withdrawals.json').exists()


def test_review_requires_same_store_new_generation_and_does_not_cancel_denied_ids(tmp_path):
    from jshi.core.withdrawal import WithdrawalPolicy, review_backend
    manifest(tmp_path)
    apply_withdrawal(tmp_path, 's', 'memory', 'old-event')
    with pytest.raises(ValueError):
        review_backend(tmp_path, 's', 'main', apply=True)
    manifest(tmp_path, module='different', generation=2)
    with pytest.raises(ValueError):
        review_backend(tmp_path, 's', 'different', apply=True)
    manifest(tmp_path, generation=2)
    assert review_backend(tmp_path, 's', 'main')['preview']
    assert WithdrawalPolicy(tmp_path).quarantine_backend('s')
    review_backend(tmp_path, 's', 'main', apply=True)
    policy = WithdrawalPolicy(tmp_path)
    assert not policy.quarantine_backend('s')
    assert not policy.visible('s', RecalledFragment('old-event', 'fact', 'denied'))
    manifest(tmp_path)
    assert WithdrawalPolicy(tmp_path).quarantine_backend('s')


def test_ratings_archives_diagnostics_and_frozen_work_never_use_a_denied_event(tmp_path):
    rows = [dict(subject_id=subject, activity_id=activity, items=[{'ref':'memory:' + event}], text='old')
            for subject, activity, event in [('s','a','old'),('s','b','keep'),('other','c','old')]]
    raw = ''.join(json.dumps(row) + '\n' for row in rows)
    folder = tmp_path/'diagnostics'/('a'*32)
    folder.mkdir(parents=True)
    files = (tmp_path/'memory_ratings.jsonl', folder/'window-123.jsonl', folder/'errors.jsonl')
    for path in files:
        path.write_text(raw)
    archive = tmp_path/'memory_ratings.archive.sqlite3'
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute('CREATE TABLE ratings(subject_id,activity_id,created_at,payload)')
        db.executemany('INSERT INTO ratings VALUES(?,?,0,?)',
                       ((row['subject_id'], row['activity_id'], json.dumps(row)) for row in rows))
    store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    with store.connect() as db:
        db.execute("INSERT INTO inner_runs(subject,topic,revision,urgency,state,frozen) VALUES('s','t',1,1,'pending',?)",
                   (json.dumps({'events':[{'event_id':'old'}]}),))
    apply_withdrawal(tmp_path, 's', 'memory', 'old', 'derived')
    for path in files:
        assert [json.loads(line) for line in path.read_text().splitlines()] == rows[1:]
    with closing(sqlite3.connect(archive)) as db:
        assert db.execute('SELECT activity_id FROM ratings ORDER BY activity_id').fetchall() == [('b',), ('c',)]
    with store.connect() as db:
        assert tuple(db.execute('SELECT state,frozen FROM inner_runs').fetchone()) == ('withdrawn',None)


def test_unreviewed_remains_inaccessible_before_any_engine_call(tmp_path):
    from jshi.memory.rems3 import Rems3MemoryBackend
    class Unavailable(Rems3MemoryBackend):
        def __init__(self):
            pass
        def recall(self, *args, **kwargs):
            pytest.fail('quarantine must be checked before the engine call')
    apply_withdrawal(tmp_path, 's', 'memory', 'old')
    shell = MemoryShell(Unavailable())
    shell.reflection_store = ReflectionMemoryStore(tmp_path/'reflection_memory.sqlite3')
    assert shell.recall('s', 'ask') == ()
    assert shell.prepare_recall('s', 'ask', None)[0] == ()
    with pytest.raises(ValueError):
        shell.ingest_batch(SimpleNamespace(subject_id='s'))


def test_original_snapshot_has_no_withdrawal_but_restore_replays_latest(tmp_path):
    from jshi.core.archive import new_key, backup, restore
    live, package, key, copy = (tmp_path / name for name in ('live','backup','key','restored'))
    frame(live)
    manifest(live)
    new_key(key)
    backup(live, package, key)
    apply_withdrawal(live, 's', 'field_frame', 'two')
    restore(package, copy, key, authority=live)
    assert_usable(copy)
    with closing(sqlite3.connect(copy/'subject.sqlite3')) as db:
        assert db.execute("SELECT 1 FROM field_frames WHERE frame='two'").fetchone() is None
        assert db.execute("SELECT 1 FROM field_pixels WHERE hash='private'").fetchone() is None
        assert db.execute("SELECT COUNT(*) FROM field_frames").fetchone()[0] == 2


def test_incomplete_authority_blocks_restore_and_startup(tmp_path):
    current, previous = tmp_path/'current', tmp_path/'previous'
    for root in (current, previous):
        frame(root)
        manifest(root)
    apply_withdrawal(current, 's', 'field_frame', 'one')
    stale = (current/'withdrawals.json').read_bytes()
    apply_withdrawal(current, 's', 'field_frame', 'two')
    (current/'withdrawals.json').write_bytes(stale)
    with pytest.raises(ValueError, match='水位'):
        replay_withdrawals(previous, current)
    (current/'withdrawals.json').unlink()
    with pytest.raises(ValueError, match='丢失'):
        assert_usable(current)
    assert not (previous/'withdrawals.json').exists()


def test_recording_transfer_cannot_stop_or_restart_into_the_old_path(tmp_path):
    from jshi.tool.recording import DialogueRecorder, pause_transferred_recordings
    old, new = tmp_path/'old.txt', tmp_path/'new.txt'
    old.write_text('existing private text\n')
    path = tmp_path / 'dialogue-recordings.sqlite3'
    recorder = DialogueRecorder(path)
    recorder.command('s', 'owner', 'before', {'action':'start','path':str(old)})
    recorder.observe('s', 'owner', 'first', 'already written')
    old_bytes = old.read_bytes()
    with closing(sqlite3.connect(path)) as db, db:
        pause_transferred_recordings(db)
        pause_transferred_recordings(db)
        assert db.execute('SELECT path,prefix,content FROM jobs').fetchone() == ('',b'',b'')
    copy = DialogueRecorder(path)
    copy.observe('s', 'owner', 'next', 'not written')
    assert copy.command('s','owner','before',{'action':'stop'})['state'] == 'blocked'
    for action in ('start','resume','export'):
        with pytest.raises(ValueError, match='迁移'):
            copy.command('s','owner','before',{'action':action,'path':str(old)})
    copy.command('s', 'owner', 'after', {'action':'start','path':str(new)})
    copy.command('s', 'owner', 'before', {'action':'stop'})
    copy.observe('s', 'owner', 'third', 'only new output')
    assert old.read_bytes() == old_bytes
    assert 'only new output' in new.read_text()
    assert 'existing private text' not in new.read_text()
