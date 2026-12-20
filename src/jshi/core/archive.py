"""Offline, non-overwriting transfer of one registered local data space."""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from .data_space import (LOCK, MANIFEST, STORE_MARKER, check_tree, offline_lock,
                         relocate_space, validate_root, write_manifest)
from .withdrawal import assert_usable, replay_withdrawals

# No credentials, trial fixtures, debug archives or device identities in a profile transfer.
_FILES = frozenset({
    MANIFEST, STORE_MARKER, 'withdrawals.json', 'subject.sqlite3', 'reflection_memory.sqlite3',
    'evidence.sqlite3', 'identities.json', 'style_pack.json', 'prompt_rules.json', 'recall_strategy.json',
    'unknown_inputs.sqlite3', 'param_overlay.json', 'zone.json', 'pending_scene.json',
    'voice_dialogue.json', 'memory_ratings.jsonl', 'memory_ratings.archive.sqlite3',
    'tool_metrics.json', 'tool_reuse.json', 'hang.jsonl', 'tool.jsonl', 'tool_work.jsonl',
    'dialogue-recordings.sqlite3', 'memory-modules.json', 'face_references.sqlite3',
    'person_photos.sqlite3', 'memory.sqlite3', 'transfer.json',
})
_MEDIA = {'face_references.sqlite3', 'person_photos.sqlite3', 'vision', 'recent_audio', 'personal_speakers'}
_FOLDERS = {'jev_scenes', 'vision', 'recent_audio', 'personal_speakers'}
_CHUNK = 1024 * 1024


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _db(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


def _files(root):
    for folder, dirs, files in os.walk(root, onerror=_raise):
        for name in sorted(files):
            path = Path(folder) / name
            if path.name != LOCK:
                yield path.relative_to(root)


def _raise(exc):
    raise exc


def _bound(root):
    manifest = _read(root / MANIFEST)
    if (manifest.get('schema_version') != 1 or not manifest.get('space_id')
            or not isinstance(manifest.get('stores'), dict)):
        raise ValueError('档案清单损坏')
    for store in manifest['stores'].values():
        path = Path(store['path'])
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('外置记忆尚未纳入本机快照，停止导出或恢复')
        if store.get('cursor_namespace') != f"{store['storage_id']}:{store['generation']}":
            raise ValueError('记忆游标与库代际不符')
        marker = _read(root / path / STORE_MARKER)
        if any(marker.get(k) != v for k, v in {
            'storage_id': store['storage_id'], 'generation': store['generation'],
            'space_id': manifest['space_id']}.items()):
            raise ValueError('后端标识与清单不一致')
        name = ('rems.db' if store['backend'] == 'rems3'
                else 'subject.sqlite3' if path == Path('.') else 'memory.sqlite3')
        if store.get('initialized') and not (root / path / name).is_file():
            raise ValueError('原记忆库缺失，禁止创建空库')
    return manifest


@contextmanager
def _audit_db(path):
    """Keep SQLite's shared-memory files off the stopped profile during audit."""
    wal, journal = (Path(str(path) + suffix) for suffix in ('-wal', '-journal'))

    def stamp():
        result = {}
        for file in (path, wal, journal):
            if file.exists():
                info = file.stat()
                result[file] = info.st_ino, info.st_size, info.st_mtime_ns
        return result

    before = stamp()
    if journal.exists() and journal.stat().st_size:
        raise ValueError(f'请先确认数据库已正常停写：{path}')
    if wal.exists() and wal.stat().st_size:
        # immutable=1 ignores WAL commits. Let SQLite reconstruct the WAL index privately.
        with tempfile.TemporaryDirectory() as scratch:
            copy = Path(scratch) / path.name
            shutil.copyfile(path, copy)
            shutil.copyfile(wal, Path(scratch) / wal.name)
            with closing(_db(copy)) as db:
                yield db
    else:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            yield db
    if stamp() != before:
        raise ValueError(f'盘点期间数据库有变动，请停写后重试：{path}')


def _checkpoint(path, *, audit_only=False, subject_counts=None):
    """Query only counters and cursor state, never private texts."""
    if not path.is_file():
        return {}
    result = {}
    with (_audit_db(path) if audit_only else closing(_db(path))) as db:
        tables = {t[0] for t in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if subject_counts is not None:
            for table in ('histories', 'activities', 'experience_segments', 'experience_ingest', 'experience_ledger'):
                if table in tables:
                    subject_counts[table] = dict(db.execute(
                        f'SELECT subject_id, count(*) FROM {table} GROUP BY subject_id'))
        for name in ('experience_segments', 'experience_ingest', 'person_review_receipts',
                     'inner_scans', 'events', 'delivered', 'field_pixels', 'field_frames'):
            if name in tables:
                result[name] = db.execute(f'SELECT count(*) FROM {name}').fetchone()[0]
        for table, fields in (('person_review_receipts','subject,origin,max(seq)'),
                              ('inner_scans','subject,shadow,source,max(position)')):
            if table in tables:
                keys = fields.rsplit(',', 1)[0]
                result[table + '_progress'] = [list(r) for r in db.execute(
                    f'SELECT {fields} FROM {table} GROUP BY {keys} ORDER BY {keys}')]
        if 'delivered' in tables:
            digest = hashlib.sha256()
            for row in db.execute('SELECT subject,snapshot FROM delivered ORDER BY subject,snapshot'):
                digest.update(json.dumps(list(row)).encode())
            result['delivery_checksum'] = digest.hexdigest()
        if 'experience_ledger' in tables:
            result['cursors'] = {}
            for subject, payload in db.execute('SELECT subject_id,payload FROM experience_ledger'):
                data = json.loads(payload)
                result['cursors'][subject] = {k: data.get(k) for k in ('cursors','memory_cursors','pending_sequences')}
        if 'experience_ingest' in tables:
            from jshi.experienceledger.sqlite import unsettled_ingests
            result['unsettled'] = unsettled_ingests(db)
        if 'histories' in tables:
            cols = {r[1] for r in db.execute('PRAGMA table_info(histories)')}
            key = "coalesce(run_purpose,'unknown')" if 'run_purpose' in cols else "'unknown'"
            result['history_by_purpose'] = dict(db.execute(f'SELECT {key},count(*) FROM histories GROUP BY 1'))
        if 'experience_segments' in tables:
            result['segments_by_purpose'] = dict(db.execute("""SELECT coalesce(json_extract(payload,
                '$.run_purpose'),'unknown'),count(*) FROM experience_segments GROUP BY 1"""))
    return result


def _subject_inventory(root, counts):
    """Count ownership evidence without loading runtime stores or replaying tasks."""
    identities = root / 'identities.json'
    ids = [row['subject_id'] for row in _read(identities)] if identities.is_file() else []
    # Each task can have multiple snapshots. Report rows, not unique or pending tasks.
    logs = {}
    for name in ('hang.jsonl', 'tool.jsonl', 'tool_work.jsonl'):
        path = root / name
        if not path.is_file():
            continue
        owners = Counter()
        unknown = 0
        with path.open(encoding='utf-8') as lines:
            for line in lines:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                owner = row.get('subject_id') if isinstance(row, dict) else None
                if isinstance(owner, str) and owner.strip():
                    owners[owner] += 1
                else:
                    unknown += 1
        logs[name] = dict(by_subject=dict(owners), unattributed=unknown)
    return dict(identity_ids=ids, database_rows=counts, tool_log_rows=logs)


def audit(root):
    root = Path(root).resolve(strict=True)
    check_tree(root)
    manifest = _read(root / MANIFEST) if (root / MANIFEST).is_file() else {}
    sizes = {}
    for rel in _files(root):
        sizes[rel.parts[0]] = sizes.get(rel.parts[0], 0) + (root / rel).stat().st_size
    from .diagnostics import summarize_runs
    counts = {}
    checkpoints = {
        name: _checkpoint(root / name, audit_only=True,
                          subject_counts=counts if name == 'subject.sqlite3' else None)
        for name in ('subject.sqlite3', 'reflection_memory.sqlite3', 'vision/vision.sqlite3')
    }
    return dict(space_id=manifest.get('space_id'), purpose=manifest.get('run_purpose','unknown'),
                subject_inventory=_subject_inventory(root, counts),
                retained_diagnostics=summarize_runs(root),
                bytes_by_entry=sizes, bytes_total=sum(sizes.values()),
                checkpoints=checkpoints)


def _separate(root, destination):
    if destination.exists() or destination.is_symlink():
        raise ValueError('目标必须为尚不存在的新路径')
    if root.is_relative_to(destination) or destination.is_relative_to(root):
        raise ValueError('目标不得与原档重叠')
    for parent in destination.parents:
        if any((parent / name).is_file() for name in (MANIFEST, STORE_MARKER, 'subject.sqlite3')):
            raise ValueError('目标位于其他档案内')


@contextmanager
def _stage(destination):
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.jshi-transfer-') as scratch:
        target = Path(scratch) / 'content'
        target.mkdir(mode=0o700)
        yield target
        if destination.exists() or destination.is_symlink():
            raise ValueError('目标已存在，未覆盖')
        target.rename(destination)


def _portable(rel, stores, include_media):
    top = rel.parts[0]
    if not include_media and (top in _MEDIA or top.startswith('voiceprints')):
        return False
    if top in _FOLDERS:
        return True
    if top == 'runs':
        return len(rel.parts) == 3 and rel.name == 'run_manifest.json'
    if len(rel.parts) == 1 and (top in _FILES or (
            top.startswith('voiceprints') and top.endswith(('.json','.sqlite3')) and '.selftest.' not in top)):
        return True
    return any(store != Path('.') and rel.is_relative_to(store) for store in stores)


def _sanitize(root, include_media):
    # Only ever touch an unpublished copy. No restoration can resume an old recording.
    recording = root / 'dialogue-recordings.sqlite3'
    if recording.is_file():
        with closing(sqlite3.connect(recording)) as db, db:
            from jshi.tool.recording import pause_transferred_recordings
            pause_transferred_recordings(db)
    subject = root / 'subject.sqlite3'
    if subject.is_file() and not include_media:
        with closing(sqlite3.connect(subject)) as db, db:
            db.execute('PRAGMA secure_delete=ON')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'field_frames' in tables:
                db.execute('DELETE FROM field_frames')
            if 'field_pixels' in tables:
                db.execute('DELETE FROM field_pixels')
            if 'simplified_migration_originals' in tables:
                db.execute('DELETE FROM simplified_migration_originals')
            db.commit()
            db.execute('VACUUM')


def _copy(root, stage, *, include_media, full=False):
    manifest = _bound(root)
    stores = [Path(value['path']) for value in manifest['stores'].values()]
    files = list(_files(root))
    sources = {}
    omitted = set()
    for rel in files:
        if not full and not _portable(rel, stores, include_media):
            omitted.add(rel.parts[0])
            continue
        if (rel.name.endswith(('-wal','-shm','-journal'))
                and rel.name.rsplit('-',1)[0].endswith(('.sqlite3','.db','.sqlite'))):
            continue
        source = root / rel
        destination = stage / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        info = source.stat()
        sources[source] = (info.st_size, info.st_mtime_ns)
        if rel.suffix in {'.sqlite3','.sqlite','.db'} and info.st_size:
            with source.open('rb') as file:
                sqlite = file.read(16) == b'SQLite format 3\0'
            if not sqlite and (rel.name in _FILES or rel.name in ('rems.db', 'vision.sqlite3')):
                raise ValueError(f'无法核实数据库格式 {rel}')
            if sqlite:
                with closing(_db(source)) as db, closing(sqlite3.connect(destination)) as target:
                    db.backup(target)
                    if target.execute('PRAGMA quick_check').fetchone() != ('ok',):
                        raise ValueError(f'数据库校验失败 {rel}')
                continue
        shutil.copyfile(source, destination)
    for path, before in sources.items():
        now = path.stat()
        if before != (now.st_size, now.st_mtime_ns):
            raise ValueError('复制期间原档发生变化，请先停写')
    if not full:
        from jshi.memory.modules import portable_config
        omitted.update(portable_config(root, stage, manifest))
    return sorted(omitted)


@contextmanager
def _source(root, *, full=False):
    check_tree(root)
    with offline_lock(root):
        manifest = _bound(root)
        if Path(manifest['root']) != root:
            raise ValueError('原档路径与清单不一致')
        assert_usable(root)
        if not full and _checkpoint(root/'subject.sqlite3').get('unsettled'):
            raise ValueError('记忆投递未完成，请先核对接管状态')
        # External engines can own their own leases even with the application stopped.
        with ExitStack() as locks:
            for lock in root.rglob('.lock'):
                if lock.parent.name != 'qdrant':
                    continue
                import portalocker
                handle = locks.enter_context(lock.open('r+b'))
                portalocker.lock(handle, portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING)
                locks.callback(portalocker.unlock, handle)
            yield manifest


def _checkpoints(root):
    return {name: _checkpoint(root / name) for name in (
        'subject.sqlite3', 'reflection_memory.sqlite3', 'vision/vision.sqlite3')}


def _key(path, root):
    from cryptography.fernet import Fernet
    path = Path(path).resolve(strict=True)
    if (not path.is_file() or path.is_relative_to(root) or path.stat().st_size > 128
            or path.stat().st_nlink != 1 or any((p / MANIFEST).exists() for p in path.parents)):
        raise ValueError('请将独立密钥存放在档案外')
    return Fernet(path.read_bytes().strip())


def new_key(path):
    from cryptography.fernet import Fernet
    path = Path(path)
    if any((p / name).is_file() for p in path.resolve().parents
           for name in (MANIFEST, STORE_MARKER, 'subject.sqlite3', 'experience.enc')) or any(
               (p / 'index').is_file() and (p / '000000000000').is_file() for p in path.resolve().parents):
        raise ValueError('不能将备份密钥放在档案或导出目录内')
    with open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(Fernet.generate_key())
    return {'key_created': True}


def backup(source, destination, key, *, include_media=True, full=False):
    """Create an encrypted, chunked directory. The key is never included in the package."""
    source = Path(source).resolve(strict=True)
    destination = Path(destination).absolute()
    _separate(source, destination.resolve())
    if not include_media and full:
        raise ValueError('原样灾备不能同时省略媒体')
    cipher = _key(key, source)
    with _source(source, full=full) as manifest, _stage(destination) as package:
        index = {'schema': 1, 'space_id': manifest['space_id'], 'full': full, 'media': include_media,
                 'created_at': datetime.now(timezone.utc).isoformat(), 'files': []}
        with tempfile.TemporaryDirectory(dir=package.parent) as folder:
            image = Path(folder)
            index['omitted'] = _copy(source, image, include_media=include_media, full=full)
            if not full:
                _sanitize(image, include_media)
            index['checkpoints'] = _checkpoints(image)
            part = 0
            for name in sorted(_files(image)):
                digest = hashlib.sha256()
                start = part
                with (image / name).open('rb') as handle:
                    while chunk := handle.read(_CHUNK):
                        digest.update(chunk)
                        (package / f'{part:012d}').write_bytes(cipher.encrypt(chunk))
                        part += 1
                index['files'].append([name.as_posix(), part-start, digest.hexdigest()])
        (package / 'index').write_bytes(cipher.encrypt(json.dumps(index).encode()))
    return {'space_id': manifest['space_id'], 'files': len(index['files']), 'omitted': index['omitted']}


def _extract(package, stage, cipher):
    index = json.loads(cipher.decrypt((package / 'index').read_bytes()))
    if index.get('schema') != 1 or type(index.get('files')) is not list:
        raise ValueError('不支持的备份格式')
    part = 0
    for name, count, checksum in index['files']:
        path = Path(name)
        if (not path.parts or path.is_absolute() or path.drive or '..' in path.parts
                or '\\' in name or ':' in name or type(count) is not int or count < 0):
            raise ValueError('备份文件清单无效')
        target = stage / path
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with target.open('xb') as file:
            for number in range(part, part + count):
                block = package / f'{number:012d}'
                if block.stat().st_size > 2 * _CHUNK:
                    raise ValueError('备份分块过大')
                data = cipher.decrypt(block.read_bytes())
                digest.update(data)
                file.write(data)
        if digest.hexdigest() != checksum:
            raise ValueError('文件校验失败')
        part += count
    if _bound(stage)['space_id'] != index['space_id'] or _checkpoints(stage) != index['checkpoints']:
        raise ValueError('快照进度与清单不符')
    return index


def restore(package, destination, key, *, authority):
    """Restore to an unused path. An old package never supplies its own revocation authority."""
    package = Path(package).resolve(strict=True)
    destination = Path(destination).absolute()
    authority = Path(authority).resolve(strict=True)
    check_tree(package)
    check_tree(authority)
    for root in (package, authority):
        _separate(root, destination.resolve())
    cipher = _key(key, authority)
    with offline_lock(authority), _stage(destination) as stage:
        latest = _read(authority / MANIFEST)
        if Path(latest['root']) != authority:
            raise ValueError('撤回清单不是当前档案')
        index = _extract(package, stage, cipher)
        if latest['space_id'] != index['space_id']:
            raise ValueError('不能使用其他档案的撤回记录')
        if index['checkpoints']['subject.sqlite3'].get('unsettled'):
            raise ValueError('原样备份含未结投递，须先核实后端接管进度，禁止自动恢复')
        if index['full']:
            from jshi.memory.modules import portable_config
            manifest = _bound(stage)
            index['omitted'].extend(portable_config(Path(manifest['root']), stage, manifest))
        review = replay_withdrawals(stage, authority)
        assert_usable(stage)
        _sanitize(stage, True)
        relocate_space(stage, destination=destination)
        write_manifest(stage / 'transfer.json', dict(
            restored_at=datetime.now(timezone.utc).isoformat(), media=index['media'],
            omitted=index['omitted'], snapshot_at=index['created_at']))
    return {'restored': True, 'media': index['media'], 'pending': review['pending'],
            'omitted': index['omitted']}


def trial(source, destination, *, include_media=False):
    source = Path(source).resolve(strict=True)
    destination = Path(destination).absolute()
    _separate(source, destination.resolve())
    validate_root(destination, 'trial')
    with _source(source), _stage(destination) as stage:
        omitted = _copy(source, stage, include_media=include_media)
        _sanitize(stage, include_media)
        _bound(stage)
        manifest = relocate_space(stage, destination=destination, trial=True)
        write_manifest(stage / 'transfer.json', dict(media=include_media, omitted=omitted))
    return {'space_id': manifest['space_id'], 'purpose': 'trial', 'omitted': omitted}
