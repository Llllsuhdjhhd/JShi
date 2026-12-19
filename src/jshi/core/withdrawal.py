"""Offline withdrawal of one managed record, including replay on a restored copy."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .withdrawal_records import Withdrawal, KINDS, checked_path, _references


LEVELS = ('original', 'derived')
MANIFEST = 'withdrawals.json'


def _identifier(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 512
            or value in ('.', '..') or '/' in value or '\\' in value
            or any(ord(c) < 32 for c in value)):
        raise ValueError('撤回编号无效')
    return value


def _request(subject_id, kind, target_id, level):
    if kind not in KINDS or level not in LEVELS:
        raise ValueError('未知的撤回对象或范围')
    return {'subject_id': _identifier(subject_id), 'kind': kind,
            'target_id': _identifier(target_id), 'level': level}


def _key(row):
    return tuple(row[k] for k in ('subject_id', 'kind', 'target_id', 'level'))


def _space(root, *, require=False):
    from .data_space import MANIFEST as SPACE_MANIFEST, _read as read_space
    path = checked_path(Path(root), SPACE_MANIFEST)
    if not path.exists() and not require:
        return {}
    data = read_space(root)
    if not data.get('owner_id') or (require and Path(data['root']) != root):
        raise ValueError('待操作档案所属用户或登记路径不符')
    return data


def _check_authority(root, authority, *, require=False):
    target, source = _space(root, require=require), _space(authority, require=require)
    if root == authority and not target and not source:
        return
    if (not target or not source or target['owner_id'] != source['owner_id']
            or (target.get('subject_id') and target['subject_id'] != source.get('subject_id'))
            or not (target['space_id'] == source['space_id'] or
                    (target['run_purpose'] == 'trial' and target.get('source_space_id') == source['space_id']))):
        raise ValueError('权威档与恢复档的所属用户、空间或主体不匹配')


def _binding(space, module):
    store = space.get('stores', {}).get(module)
    if not store:
        return None
    return {key: store[key] for key in ('storage_id', 'generation', 'cursor_namespace')}


def _review_valid(item, space):
    review = item.get('review')
    module = space.get('active_store')
    original = item.get('baseline', {}).get(module)
    binding = _binding(space, module)
    return bool(review and module and review.get('module') == module
                and original and binding and original['storage_id'] == binding['storage_id']
                and original['generation'] < binding['generation']
                and review.get('space_id') == space['space_id']
                and review.get('binding') == binding)


def review_backend(root, subject_id, module, *, apply=False):
    """Acknowledge a verified rebuild of the same managed store, never a module switch."""
    from .data_space import offline_lock, STORE_MARKER
    root = Path(root).resolve(strict=True)
    with ExitStack() as stack:
        if apply:
            stack.enter_context(offline_lock(root))
        space = _space(root, require=True)
        entries = _read(root)
        if space.get('active_store') != module or space.get('subject_id') != subject_id:
            raise ValueError('仅能复核当前主体的活动库')
        store = space['stores'][module]
        binding = _binding(space, module)
        path = Path(store['path'])
        if (path.is_absolute() or '..' in path.parts or not store.get('initialized')
                or binding['cursor_namespace'] != f"{binding['storage_id']}:{binding['generation']}"):
            raise ValueError('需要可核对、已初始化的受管重建库')
        marker = checked_path(root, *path.parts, STORE_MARKER)
        database = ('rems.db' if store['backend'] == 'rems3' else
                    'subject.sqlite3' if path == Path('.') else 'memory.sqlite3')
        if not checked_path(root, *path.parts, database).is_file():
            raise ValueError('待复核的受管记忆库缺失')
        expected = dict(space_id=space['space_id'], storage_id=binding['storage_id'], generation=binding['generation'])
        if json.loads(marker.read_text(encoding='utf-8')) != expected:
            raise ValueError('重建库标记不符')
        changes = 0
        for row in entries.values():
            if row['subject_id'] != subject_id or 'backend_provenance' not in row['pending']:
                continue
            old = row.get('baseline', {}).get(module)
            if (not old or old['storage_id'] != binding['storage_id'] or row['state'] != 'applied'
                    or old['generation'] >= binding['generation']):
                raise ValueError('只能复核同一记忆库重建后的新代际')
            row['review'] = dict(space_id=space['space_id'], module=module, binding=binding)
            changes += 1
        if apply and changes:
            _write(root, entries)
        return {'preview': not apply, 'reviewed': changes, 'module': module, 'binding': binding}


def _watermark(entries):
    keys = json.dumps(sorted(entries), ensure_ascii=False, separators=(',', ':'))
    return {'count': len(entries), 'keys': sha256(keys.encode()).hexdigest()}


def _read(root):
    path = checked_path(Path(root), MANIFEST)
    space = _space(Path(root))
    expected = space.get('withdrawal_watermark')
    if not path.exists():
        if expected:
            raise ValueError('档案声明有撤回记录，但清单已丢失，禁止使用旧档')
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or value.get('version') != 1
            or not isinstance(value.get('entries'), list)):
        raise ValueError('撤回清单格式错误，禁止使用该档')
    entries = {}
    for row in value['entries']:
        if (not isinstance(row, dict) or row.get('state') not in ('processing', 'applied')
                or not isinstance(row.get('baseline', {}), dict) or not isinstance(row.get('review', {}), dict)
                or not all(isinstance(row.get(k), list) and all(isinstance(v, str) for v in row[k])
                           for k in ('refs', 'pending'))):
            raise ValueError('撤回记录不完整，禁止使用该档')
        key = _key(_request(*(row.get(k) for k in ('subject_id', 'kind', 'target_id', 'level'))))
        if key in entries:
            raise ValueError('撤回清单存在冲突')
        entries[key] = row
    if expected and expected != _watermark(entries):
        # A failed operation can leave newly journalled requests beyond the last
        # checkpoint. Only a strict superset in the processing state is recoverable.
        previous = dict(list(entries.items())[:expected['count']])
        if _watermark(previous) != expected or not any(row['state'] == 'processing' for row in entries.values()):
            raise ValueError('档案撤回记录与水位不一致，请核对最新清单')
    return entries


def _write(root, entries):
    path = checked_path(root, MANIFEST)
    with NamedTemporaryFile('w', encoding='utf-8', dir=root, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump({'version': 1, 'entries': list(entries.values())}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
        space = _space(root)
        if space and space.get('withdrawal_watermark') != _watermark(entries):
            from .data_space import MANIFEST as SPACE_MANIFEST, write_manifest
            space['withdrawal_watermark'] = _watermark(entries)
            write_manifest(root / SPACE_MANIFEST, space)
        if os.name != 'nt':
            fd = os.open(root, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def _status(entries):
    return {'entries': list(entries.values()),
            'pending': sorted({p for row in entries.values() for p in row['pending']}),
            'blocked': any(row['state'] != 'applied' for row in entries.values())}


def withdrawal_status(root):
    entries = _read(root)
    if entries:
        space = _space(root)
        for row in entries.values():
            if _review_valid(row, space):
                row['pending'] = [job for job in row['pending'] if job != 'backend_provenance']
    return _status(entries)


def assert_usable(root):
    if withdrawal_status(root)['blocked']:
        raise ValueError('撤回被中断，请在停写后重放清单，再打开档案')


class WithdrawalPolicy:
    """Read once at startup. All modifications require the exclusive offline lock."""
    def __init__(self, root):
        self.refs = {}
        self._unverified = set()
        for item in withdrawal_status(root)['entries']:
            if item['state'] != 'applied':
                raise ValueError('撤回作业尚未完成')
            subject = item['subject_id']
            if item['refs']:
                self.refs.setdefault(subject, set()).update(item['refs'])
            if 'backend_provenance' in item['pending']:
                self._unverified.add(subject)

    def quarantine_backend(self, subject):
        return subject in self._unverified

    def intersects(self, subject, values):
        denied = self.refs.get(subject)
        return bool(denied and any(_references(value, denied) for value in values))

    def visible(self, subject, item):
        denied = self.refs.get(subject)
        if not denied:
            return True
        if self.quarantine_backend(subject) and not item.source_ids:
            return False
        return not _references((item.event_id, *item.source_ids, *getattr(item, 'source_utterance_ids', ())), denied)


def _run(root, request, *, apply, entries=None):
    root = Path(root).resolve(strict=True)
    space = _space(root)
    if space.get('subject_id') and space['subject_id'] != request['subject_id']:
        raise ValueError('指定主体与档案主体不符')
    if entries is None:
        entries = _read(root)
    key = _key(request)
    prior = entries.get(key, {})
    refs = set(prior.get('refs', ()))
    work = Withdrawal(root, **request, inherited=refs)
    plan = work.run(write=False)
    plan['baseline'] = prior.get('baseline', {key: _binding(space, key) for key in space.get('stores', {})})
    if prior.get('review'):
        plan['review'] = prior['review']
    plan['pending'] = sorted(set(plan['pending']) | set(prior.get('pending', ())))
    if not apply:
        return {**plan, 'preview': True}
    if not prior and not plan['matched'] and request['kind'] != 'memory':
        raise ValueError('未发现属于该主体的目标记录，不执行撤回')
    # Remember dependencies before deleting the records that establish them.
    entries[key] = {**plan, 'state': 'processing'}
    _write(root, entries)
    result = work.run(write=True)
    result['pending'] = plan['pending']
    entries[key] = {**plan, **result, 'state': 'applied'}
    _write(root, entries)
    return entries[key]


def plan_withdrawal(root, subject_id, kind, target_id, level='original'):
    return _run(root, _request(subject_id, kind, target_id, level), apply=False)


def apply_withdrawal(root, subject_id, kind, target_id, level='original'):
    from .data_space import offline_lock
    root = Path(root).resolve(strict=True)
    with offline_lock(root):
        return _run(root, _request(subject_id, kind, target_id, level), apply=True)


def replay_withdrawals(root, authority):
    """Caller holds the offline lock. Merge both journals, including interrupted work."""
    root = Path(root).resolve(strict=True)
    authority = Path(authority).resolve(strict=True)
    if not root.is_dir() or not authority.is_dir():
        raise ValueError('待恢复档和权威档都须为目录')
    _check_authority(root, authority)
    entries, newer = _read(root), _read(authority)
    if root != authority and any(row['state'] != 'applied' for row in newer.values()):
        raise ValueError('权威档有未完成撤回，请先在原档重放')
    if not entries and not newer:
        return _status({})
    # Persist the complete union before the first mutation so a crash can be resumed
    # from the destination alone, even if an original has already been removed.
    for key, row in newer.items():
        old = entries.get(key, {})
        entries[key] = {**row, 'refs': sorted(set(old.get('refs', ())) | set(row['refs'])),
                        'pending': sorted(set(old.get('pending', ())) | set(row['pending']))}
    for row in entries.values():
        row['state'] = 'processing'
    _write(root, entries)
    for key in tuple(entries):
        _run(root, _request(*key), apply=True, entries=entries)
    return withdrawal_status(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description='按主体和单条记录编号撤回。默认仅预览。')
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--subject-id')
    parser.add_argument('--kind', choices=KINDS)
    parser.add_argument('--target-id', help='资料编号，音频按输入编号，经验按 entry_id')
    parser.add_argument('--level', choices=LEVELS, default='original',
                        help='original 处理指定记录及直接副本，derived 另处理可追踪的衍生依赖')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--status', action='store_true', help='查看撤回记录和未完成作业')
    modes.add_argument('--replay', type=Path, help='从权威档目录重放撤回清单')
    modes.add_argument('--review-backend', help='人工确认同一受管库已按撤回清单重建，指定当前模块名')
    parser.add_argument('--apply', action='store_true', help='在离线档执行变更')
    args = parser.parse_args(argv)
    try:
        root = args.data_dir.resolve(strict=True)
        if args.status:
            result = withdrawal_status(root)
        elif args.review_backend:
            if not args.subject_id:
                parser.error('复核必须提供 --subject-id')
            result = review_backend(root, args.subject_id, args.review_backend, apply=args.apply)
        elif args.replay:
            authority = args.replay.resolve(strict=True)
            if root != authority:
                _check_authority(root, authority, require=True)
            if args.apply:
                from .data_space import offline_lock
                with ExitStack() as stack:
                    for item in sorted({root, authority}):
                        stack.enter_context(offline_lock(item))
                    if root != authority:
                        _check_authority(root, authority, require=True)
                    result = replay_withdrawals(root, authority)
            else:
                result = {'preview': True, 'entries': [plan_withdrawal(root, *key)
                          for key in dict.fromkeys((*_read(root), *_read(authority)))]}
        else:
            if not args.subject_id or not args.kind or not args.target_id:
                parser.error('需要 --subject-id、--kind 和 --target-id')
            func = apply_withdrawal if args.apply else plan_withdrawal
            result = func(root, args.subject_id, args.kind, args.target_id, args.level)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
