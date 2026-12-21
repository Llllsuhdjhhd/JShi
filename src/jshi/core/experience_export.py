"""Encrypted, explicit experience excerpts. Never import or replace historical records."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import json
import math
from pathlib import Path
import sqlite3
from time import time

from jshi.reflection.experience_updates import invalid_situation
from jshi.situation import SituationStore
from . import archive
from .data_space import MANIFEST, STORE_MARKER, PURPOSES
from .withdrawal import withdrawal_status
from .withdrawal_records import _references, database, has

_FORMAT = 'jshi.experience-excerpt.v1'
_FILE = 'experience.enc'
_LIMIT = 8 * 1024 * 1024
_FIELDS = {'entry_id', 'version', 'scope', 'content', 'source_ids', 'valid_from', 'valid_until'}


class _ReadOnlySituation(SituationStore):
    """Reuse the correction queries without running migrations or opening a writer."""
    def __init__(self, db):
        self.db = db

    @contextmanager
    def _transaction(self, *, write=False):
        if write:
            raise ValueError('经验摘录只能只读访问情况记录')
        yield self.db


def _ids(values):
    if (not isinstance(values, (list, tuple)) or not values or
            any(not isinstance(v, str) or not v.strip() or len(v) > 512 or
                not v.isprintable() for v in values) or len(set(values)) != len(values)):
        raise ValueError('须显式提供非空且不重复的编号')
    return tuple(values)


def _roots(db, situation, row, refs):
    """Each source must have a matching event or review receipt for this subject."""
    subject = row['subject']
    roots = []
    for ref in refs:
        if isinstance(ref, str):
            roots.append(ref)
            linked = situation.db.execute("""SELECT 1 FROM situation_refs
                WHERE subject_id=? AND kind='source' AND reference=? LIMIT 1""", (subject, ref)).fetchone()
        elif isinstance(ref, dict):
            if ref.get('named_visit'):
                continue  # A place alias does not establish independent evidence.
            source, ident = ref.get('source'), ref.get('source_id')
            scope = row['scope']
            if ref.get('revision') is None and ((source == 'portrait' and scope == 'person')
                    or (source == 'reflection' and scope in ('self','place','person'))):
                if scope == 'self' and row['scope_key'] != subject:
                    raise ValueError('经验主体与来源不符')
                origin = source if scope == 'person' else 'reflection:' + scope
                linked = db.execute("""SELECT 1 FROM person_review_receipts
                    WHERE subject=? AND person=? AND source_key=?
                      AND (origin=? OR (?='portrait' AND origin GLOB 'portrait:*')) LIMIT 1""",
                    (subject, row['scope_key'], ident, origin, source)).fetchone()
            else:
                linked = situation.db.execute("""SELECT 1 FROM situation_events
                    WHERE subject_id=? AND revision=? AND source=? AND source_id=? LIMIT 1""",
                    (subject, ref.get('revision'), source, ident)).fetchone()
            sources = ref.get('support_roots') or ref.get('evidence') or [ref.get('source_id')]
            if not isinstance(sources, list):
                raise ValueError('经验依据格式错误')
            roots.extend(sources)
        else:
            raise ValueError('经验依据格式错误')
        if not linked:
            raise ValueError('无法核实该主体的经验来源')
    return list(_ids(list(dict.fromkeys(roots))))


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate(payload):
    if (not isinstance(payload, dict) or set(payload) != {'format', 'anonymous', 'purpose', 'exported_at', 'entries'}
            or payload['format'] != _FORMAT or payload['anonymous'] is not False or payload['purpose'] not in PURPOSES
            or not _timestamp(payload['exported_at']) or not isinstance(payload['entries'], list)):
        raise ValueError('不支持的经验摘录格式')
    at = payload['exported_at']
    selected = []
    for row in payload['entries']:
        if (not isinstance(row, dict) or set(row) != _FIELDS
                or row['scope'] not in ('journey', 'place', 'person', 'self')
                or not isinstance(row['content'], str) or not row['content'].strip()
                or type(row['version']) is not int or row['version'] < 1
                or not _timestamp(row['valid_from']) or row['valid_from'] > at
                or row['valid_until'] is not None and
                (not _timestamp(row['valid_until']) or row['valid_until'] <= at)):
            raise ValueError('经验内容、版本或有效期无效')
        _ids(row['source_ids'])
        selected.append(row['entry_id'])
    _ids(selected)
    return payload


def _select(db, situation, subject, ident, denied):
    # The same ID can survive a place rename. Never guess which active scope was requested.
    rows = db.execute("""SELECT v.*, e.revision, e.source_refs, e.person_ids, e.place_ids,
            EXISTS(SELECT 1 FROM experience_versions newer
                WHERE newer.subject=v.subject AND newer.entry_id=v.entry_id AND newer.version>v.version) AS stale
        FROM experience_versions v LEFT JOIN situation_experiences e
        ON (v.subject,v.scope,v.scope_key,v.content)=(e.subject,e.scope,e.scope_key,e.content)
        WHERE v.subject=? AND v.entry_id=? AND v.disposition='active' LIMIT 2""", (subject, ident)).fetchall()
    if len(rows) != 1 or rows[0]['stale'] or rows[0]['revision'] is None:
        raise ValueError('未找到唯一的当前有效经验')
    row = rows[0]
    record = json.loads(row['record'])
    item = {name: json.loads(row[name]) for name in ('source_refs', 'person_ids', 'place_ids')}
    if (not isinstance(record, dict) or any(not isinstance(value, list) for value in item.values())
            or any(record.get(k) != v for k, v in item.items())
            or record.get('content') != row['content'] or record.get('revision') != row['revision']):
        raise ValueError('经验版本与当前情况记录不一致')
    refs = item['source_refs']
    roots = _roots(db, situation, row, refs)
    if (_references((ident, refs, roots), denied)
            or invalid_situation(subject, dict(item, scope=row['scope']), situation)):
        raise ValueError('经验或其依据已撤回或被纠正')
    # Never pass through the full version, observation text, profile IDs or raw evidence.
    return dict(entry_id=ident, version=row['version'], scope=row['scope'], content=row['content'],
                source_ids=roots, valid_from=row['valid_from'], valid_until=row['valid_until'])


def _cipher(key, root):
    path = Path(key).resolve(strict=True)
    if (not path.is_file() or path.stat().st_nlink != 1 or
            any((parent / name).exists() for parent in path.parents
                for name in (MANIFEST, STORE_MARKER, 'subject.sqlite3', _FILE))):
        raise ValueError('请将独立密钥放在档案和摘录包之外')
    return archive._key(path, root)


def read_experience(package, key):
    """Authenticate and inspect a snapshot at export time. Never import it as current history."""
    from cryptography.fernet import InvalidToken
    package = Path(package).resolve(strict=True)
    target = package / _FILE
    if (not package.is_dir() or not target.is_file() or target.is_symlink()
            or target.stat().st_nlink != 1 or target.stat().st_size > _LIMIT
            or any(path != target for path in package.iterdir())):
        raise ValueError('经验摘录包不完整或包含额外文件')
    try:
        return _validate(json.loads(_cipher(key, package).decrypt(target.read_bytes())))
    except InvalidToken as exc:
        raise ValueError('摘录密钥不匹配或密文损坏') from exc


def export_experience(root, destination, key, subject, *, entries):
    """Export exactly the requested IDs or publish nothing. Contents may identify people."""
    selected = _ids(entries)
    root = Path(root).resolve(strict=True)
    destination = Path(destination).absolute()
    archive._separate(root, destination.resolve())
    cipher = _cipher(key, root)
    # Use the common offline lease, but avoid a full-profile checkpoint. Only read
    # the subject's delivery state and the selected entries, never its conversation log.
    with archive._source(root, full=True) as space:
        if not subject or space.get('subject_id') != subject:
            raise ValueError('指定主体与档案不符')
        status = withdrawal_status(root)
        if status['blocked'] or 'backend_provenance' in status['pending']:
            raise ValueError('存在未完成撤回或未复核记忆，禁止摘录')
        denied = {v for row in status['entries'] if row['subject_id'] == subject
                  for v in (row['target_id'], *row['refs'])}
        with ExitStack() as stack:
            db = stack.enter_context(database(root, False, 'reflection_memory.sqlite3'))
            scene = stack.enter_context(database(root, False, 'subject.sqlite3'))
            if (not has(db, 'experience_versions') or not has(db, 'situation_experiences')
                    or not has(scene, 'situation_invalidations')):
                raise ValueError('缺少可核对的经验版本或情况记录')
            db.execute('BEGIN')
            scene.execute('BEGIN')
            if has(scene, 'experience_ingest') and scene.execute("""SELECT 1 FROM experience_ingest
                    WHERE subject_id=? AND json_extract(payload,'$.status') IN ('pending','ingesting','failed')
                    LIMIT 1""", (subject,)).fetchone():
                raise ValueError('记忆投递未完成，请先核对接管状态')
            situation = _ReadOnlySituation(scene)
            try:
                rows = [_select(db, situation, subject, ident, denied) for ident in selected]
            except (TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
                raise ValueError('无法核实经验依据') from exc
        payload = _validate(dict(format=_FORMAT, anonymous=False, purpose=space['run_purpose'],
                                 exported_at=time(), entries=rows))
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        token = cipher.encrypt(encoded)
        if len(token) > _LIMIT:
            raise ValueError('摘录过大，请减少条目')
        with archive._stage(destination) as stage:
            (stage / _FILE).write_bytes(token)
            if read_experience(stage, key) != payload:
                raise ValueError('摘录校验失败')
    return {'exported': len(rows), 'anonymous': False}
