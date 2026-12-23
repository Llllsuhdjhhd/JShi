"""Selected, encrypted experience excerpts on isolated test profiles only."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jshi.core.archive import new_key
from jshi.core.data_space import prepare_space
from jshi.core.experience_export import export_experience, read_experience
from jshi.core.withdrawal import apply_withdrawal
from jshi.reflection import experience_updates
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.situation import SituationStore


@pytest.fixture
def profile(tmp_path):
    root, package, key = tmp_path / 'profile', tmp_path / 'excerpt', tmp_path / 'key'
    new_key(key)
    with prepare_space(root, subject_id='s'):
        situation = SituationStore(root / 'subject.sqlite3')
        memory = ReflectionMemoryStore(root / 'reflection_memory.sqlite3')
        for index, content in enumerate(('从侧门进入', '不要输出的另一条经验'), start=1):
            evidence = [f'frame-{index}']
            event = situation.apply(situation.propose(
                's', session_id='private-session', source='fixture', source_id=str(index),
                occurred_at=100 + index, changes={'入口': f'原始观察内容{index}'}, evidence=evidence,
                place_id='private-place', person_ids=['private-person']))
            refs = [dict(source_id=str(index), source='fixture', revision=event['revision'],
                         fields=['入口'], support_roots=evidence, evidence=evidence,
                         process_id=event['process_id'], extra='私密材料')]
            experience_updates.commit(memory, ('s','place','private-place'), index - 1, index, [
                dict(op='add', target='', content=content, source_refs=refs, at=100 + index,
                     person_ids=['private-person'], place_ids=['private-place'], brief='私有摘要')])
        with memory.connect() as db:
            first, second = [r[0] for r in db.execute('SELECT entry_id FROM experience_versions ORDER BY valid_from')]
    return SimpleNamespace(root=root, package=package, key=key, first=first, second=second, memory=memory)


def export(p, **kwargs):
    return export_experience(p.root, p.package, p.key, kwargs.pop('subject', 's'),
                             entries=kwargs.pop('entries', [p.first]))


def test_export_single_item_cli_encrypted_and_source_unchanged(profile, capsys):
    from jshi.data import main
    p = profile
    before = {f: f.read_bytes() for f in p.root.rglob('*') if f.is_file()}
    main(['experience-export', str(p.root), str(p.package), '--key', str(p.key),
          '--subject', 's', '--entry', p.first])
    assert json.loads(capsys.readouterr().out) == {'exported': 1, 'anonymous': False}
    assert before == {f: f.read_bytes() for f in p.root.rglob('*') if f.is_file()}
    blob, = p.package.iterdir()
    assert '从侧门进入'.encode() not in blob.read_bytes() and p.first.encode() not in blob.read_bytes()
    payload = read_experience(p.package, p.key)
    assert payload['anonymous'] is False
    assert payload['entries'] == [dict(entry_id=p.first, version=1, scope='place', content='从侧门进入',
                                      valid_from=101, valid_until=None, source_ids=['frame-1'])]
    assert not any(field in json.dumps(payload, ensure_ascii=False)
                   for field in ('private-', '私有摘要', '私密材料', '原始观察内容', p.second, '另一条经验'))
    with pytest.raises(ValueError):
        export(p)
    assert read_experience(p.package, p.key) == payload


def test_all_or_nothing_and_order(profile):
    p = profile
    for entries in ([], [p.first, 'absent'], [p.first, p.first], p.second):
        with pytest.raises(ValueError):
            export(p, entries=entries)
        assert not p.package.exists()
    with pytest.raises(ValueError):
        export(p, subject='foreign')
    assert export(p, entries=[p.second, p.first])['exported'] == 2
    assert [item['entry_id'] for item in read_experience(p.package, p.key)['entries']] == [p.second, p.first]


@pytest.mark.parametrize('status', ['expired', 'future', 'inconsistent', 'no_sources', 'superseded', 'ambiguous'])
def test_invalid_version_or_sources_reject_whole_selection(profile, status):
    p = profile
    with p.memory.connect() as db:
        if status == 'no_sources':
            db.execute("UPDATE experience_versions SET record=json_set(record,'$.source_refs',json('[]'))")
            db.execute("UPDATE situation_experiences SET source_refs='[]'")
        elif status == 'inconsistent':
            db.execute('UPDATE situation_experiences SET revision=9')
        elif status == 'superseded':
            db.execute("UPDATE experience_versions SET disposition='superseded'")
        elif status == 'ambiguous':
            db.execute('UPDATE experience_versions SET entry_id=?,version=2 WHERE entry_id=?', (p.first,p.second))
        elif status == 'expired':
            db.execute('UPDATE experience_versions SET valid_until=102')
        elif status == 'future':
            db.execute('UPDATE experience_versions SET valid_from=9999999999')
    with pytest.raises(ValueError):
        export(p)
    assert not p.package.exists()


def test_corrected_field_blocks_even_before_projection_refresh(profile):
    p = profile
    with closing(sqlite3.connect(p.root / 'subject.sqlite3')) as db, db:
        db.execute("INSERT INTO situation_invalidations VALUES('s',1,'入口',2)")
    with pytest.raises(ValueError, match='纠正'):
        export(p)
    assert not p.package.exists()
    assert export(p, entries=[p.second])['exported'] == 1


def test_withdrawn_even_if_original_entry_reappears(profile):
    p = profile
    before = (p.root / 'reflection_memory.sqlite3').read_bytes()
    apply_withdrawal(p.root, 's', 'experience', p.first)
    (p.root / 'reflection_memory.sqlite3').write_bytes(before)
    with pytest.raises(ValueError, match='撤回'):
        export(p)
    assert not p.package.exists()
    assert export(p, entries=[p.second])['exported'] == 1


def test_unreviewed_backend_blocks_unrelated_entry(profile):
    p = profile
    apply_withdrawal(p.root, 's', 'memory', 'unverified')
    with pytest.raises(ValueError, match='未复核'):
        export(p)
    assert not p.package.exists()


def test_withdrawn_frame_rejects_dependent_entry_even_at_original_level(profile):
    p = profile
    with closing(sqlite3.connect(p.root / 'subject.sqlite3')) as db, db:
        db.executescript("""
            CREATE TABLE field_frames(subject, frame, hash);
            CREATE TABLE field_pixels(hash, data);
            INSERT INTO field_frames VALUES ('s','frame-1','image');
            INSERT INTO field_pixels VALUES ('image',X'11');
        """)
    apply_withdrawal(p.root, 's', 'field_frame', 'frame-1')
    with p.memory.connect() as db:
        assert db.execute("SELECT count(*) FROM experience_versions WHERE disposition='active'").fetchone()[0] == 2
    with pytest.raises(ValueError, match='撤回'):
        export(p, entries=[p.second, p.first])
    assert not p.package.exists()
    assert export(p, entries=[p.second])['exported'] == 1


def test_reopened_old_place_cannot_override_newer_disposition(profile):
    p = profile
    with p.memory.connect() as db:
        db.execute("""INSERT INTO experience_versions
            SELECT subject,scope,'named-place',entry_id,version+1,content,'withdrawn',valid_from,NULL,'{}'
            FROM experience_versions WHERE entry_id=?""", (p.first,))
    with pytest.raises(ValueError):
        export(p)
    assert not p.package.exists()


def test_pending_delivery_rejects_export(profile):
    p = profile
    with closing(sqlite3.connect(p.root / 'subject.sqlite3')) as db, db:
        db.execute('CREATE TABLE experience_ingest(subject_id, payload)')
        db.execute("INSERT INTO experience_ingest VALUES('s',?)", (json.dumps({'status':'ingesting'}),))
    with pytest.raises(ValueError, match='未完成'):
        export(p)
    assert not p.package.exists()


def test_evidence_must_belong_to_same_subject(profile):
    p = profile
    with closing(sqlite3.connect(p.root / 'subject.sqlite3')) as db, db:
        db.execute("UPDATE situation_events SET subject_id='someone-else' WHERE revision=1")
    with pytest.raises(ValueError, match='来源'):
        export(p)
    assert not p.package.exists()


def test_person_experience_uses_namespaced_receipt_but_does_not_copy_it(profile):
    p = profile
    origin = dict(origin='portrait', receipt_origin='portrait:bank:1', seq=12, key='revision')
    refs = [dict(revision=None, source='portrait', source_id='revision', fields=['人物白描'],
                 evidence=['event'], support_roots=['input'])]
    experience_updates.commit(p.memory, ('s', 'person', 'private-person'), 0, 0, [
        dict(op='add', target='', content='先发文字', source_refs=refs, at=123,
             person_ids=['private-person'], place_ids=[])], external=origin)
    with p.memory.connect() as db:
        ident = db.execute("SELECT entry_id FROM experience_versions WHERE scope='person'").fetchone()[0]
    assert export(p, entries=[ident])['exported'] == 1
    item, = read_experience(p.package, p.key)['entries']
    assert item['source_ids'] == ['input'] and 'private-person' not in str(item)


def test_key_separation_other_profile_and_lease(profile, tmp_path):
    p = profile
    with prepare_space(p.root, subject_id='s'), pytest.raises(ValueError, match='正在使用'):
        export(p)
    other = tmp_path / 'other'
    with prepare_space(other):
        pass
    for path in (p.root / 'nested', other / 'nested'):
        with pytest.raises(ValueError):
            export_experience(p.root, path, p.key, 's', entries=[p.first])
        assert not path.exists()
    with pytest.raises(ValueError, match='密钥'):
        new_key(p.root / 'key')
    assert not (p.root / 'key').exists()
    (p.root / 'key').write_bytes(p.key.read_bytes())  # Simulate an existing misplaced key.
    with pytest.raises(ValueError, match='密钥'):
        export_experience(p.root, p.package, p.root / 'key', 's', entries=[p.first])
    assert not p.package.exists()


def test_read_rejects_wrong_key_damage_or_extra_files(profile, tmp_path):
    p = profile
    export(p)
    wrong = tmp_path / 'wrong'
    new_key(wrong)
    with pytest.raises(ValueError):
        read_experience(p.package, wrong)
    blob, = p.package.iterdir()
    blob.write_bytes(blob.read_bytes()[:32])
    with pytest.raises(ValueError):
        read_experience(p.package, p.key)
    with pytest.raises(ValueError, match='密钥'):
        new_key(p.package / 'key')
    (p.package / 'key').write_bytes(b'unexpected')
    with pytest.raises(ValueError, match='额外文件'):
        read_experience(p.package, p.key)


@pytest.mark.parametrize('scope,owner', [('self','s'),('place','private-place')])
def test_reflection_excerpt_uses_the_requested_scope_receipt(profile, scope, owner):
    p = profile
    from jshi.reflection.person_review import pending, review
    outlet = 'personal_experience' if scope == 'self' else 'place_experience'
    with prepare_space(p.root, subject_id='s'):
        p.memory.situation = SituationStore(p.root / 'subject.sqlite3')
        item = dict(id='accepted', source_ids=['frame-1'], place_id='private-place',
                    object_id='private-person', content='待更新')
        with p.memory.connect() as db:
            from jshi.core.evidence import origin
            db.execute('INSERT INTO insights(subject,id,payload,bytes,created,outlets,origin) VALUES(?,?,?,?,?,?,?)',
                       ('s','accepted',json.dumps(item),20,103,json.dumps([outlet]),json.dumps(origin(p.memory.path))))
        host = SimpleNamespace(store=p.memory, process=SimpleNamespace(situation=p.memory.situation),
            checkpoint=lambda:None, ask=lambda *args:{'operations':[dict(op='add',target='',effect='none',
                value='reusable',reason='另一项经验',sources=['E1'],content='先确认开放时间',
                distinct_from=['A1'] if scope == 'place' else [])]})
        review(host, 's', pending(host, 's')['external'])
        with p.memory.connect() as db:
            ident = db.execute("SELECT entry_id FROM experience_versions WHERE scope=? AND content='先确认开放时间'",
                               (scope,)).fetchone()[0]
            db.execute("UPDATE person_review_receipts SET origin='reflection' WHERE source_key='accepted'")
    with pytest.raises(ValueError, match='来源'):
        export(p, entries=[ident])
    with p.memory.connect() as db:
        db.execute("UPDATE person_review_receipts SET origin=? WHERE source_key='accepted' AND person=?",
                   ('reflection:' + scope, owner))
    assert export(p, entries=[ident])['exported'] == 1
    row, = read_experience(p.package,p.key)['entries']
    assert row['scope'] == scope and row['source_ids'] == ['frame-1'] and 'private-' not in str(row)
