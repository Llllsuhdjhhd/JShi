"""Scoped, explicitly reviewed pointers between reflection and engineering.

No model calls, guessed temporal joins, or writes to personality, memory or parameters.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .data_space import check_tree, offline_lock, _read
from .withdrawal import WithdrawalPolicy

ISSUES = ('delivery', 'recognition', 'recall', 'tool', 'latency', 'other')


def _open(root, subject):
    check_tree(root)
    space = _read(root)
    if (Path(space['root']) != root or not subject or space['subject_id'] != subject):
        raise ValueError('空间、主体或路径不匹配')
    return space, WithdrawalPolicy(root)


def _history(root):
    db = sqlite3.connect((root / 'subject.sqlite3').as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def _review(db, subject, record_id, space, policy):
    row = db.execute("""SELECT content,source_ids FROM histories
        WHERE id=? AND subject_id=? AND event_type IN ('introspection_done','reflection_recall_inquiry')
          AND space_id=? AND run_purpose=?""",
        (record_id, subject, space['space_id'], space['run_purpose'])).fetchone()
    if row:
        value, refs = json.loads(row['content']), json.loads(row['source_ids'])
        if (value.get('activity_id') and value['activity_id'] in refs
                and not policy.intersects(subject, [record_id, *refs])):
            return value['activity_id'], refs
    return None


def handoff(root, subject, record_id, issue, *, apply=False):
    """Submit one reviewed internal activity. Only the direct source IDs can follow it."""
    if issue not in ISSUES:
        raise ValueError('工程分类无效')
    root = Path(root).resolve(strict=True)
    with offline_lock(root):
        space, policy = _open(root, subject)
        with closing(_history(root)) as db:
            if not _review(db, subject, record_id, space, policy):
                raise ValueError('未找到本空间可用的内在认知完成回执')
        if apply:
            with closing(sqlite3.connect(root / 'evidence.sqlite3')) as out, out:
                out.execute("""CREATE TABLE IF NOT EXISTS engineering_topics(
                    space_id TEXT, subject TEXT, record_id TEXT, issue TEXT, created_at TEXT,
                    PRIMARY KEY(space_id,subject,record_id,issue))""")
                out.execute('INSERT OR IGNORE INTO engineering_topics VALUES(?,?,?,?,?)',
                            (space['space_id'], subject, record_id, issue, datetime.now(timezone.utc).isoformat()))
        return dict(preview=not apply, record_id=record_id, issue=issue)


def exchange(root, subject, *, limit=50):
    """Project objective notes, reviewed topics and recorded version changes, with no raw text."""
    if not 1 <= limit <= 500:
        raise ValueError('查询条数应在 1 至 500 之间')
    root = Path(root).resolve(strict=True)
    space, policy = _open(root, subject)
    notes, topics, changes = [], [], []
    with closing(_history(root)) as db:
        rows = db.execute("""SELECT id,created_at,source_ids,content FROM histories
            WHERE subject_id=? AND space_id=? AND run_purpose=?
            AND event_type IN ('voice_jev_diagnostics','text_jev_diagnostics')
            AND (json_extract(content,'$.timed_out')=1 OR json_extract(content,'$.failure_kind')!='')
            ORDER BY sequence DESC LIMIT ?""", (subject, space['space_id'], space['run_purpose'], limit))
        for row in rows:
            if policy.intersects(subject, [row['id'], *json.loads(row['source_ids'])]):
                continue
            value = json.loads(row['content'])
            notes.append(dict(record_id=row['id'], observed_at=row['created_at'], known_at_decision=None,
                              fact='gate_timeout' if value.get('timed_out') else 'gate_failure'))
        path = root / 'evidence.sqlite3'
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as records:
                if records.execute("SELECT 1 FROM sqlite_master WHERE name='engineering_topics'").fetchone():
                    for record_id, issue, stamp in records.execute("""SELECT record_id,issue,created_at
                            FROM engineering_topics WHERE space_id=? AND subject=? ORDER BY rowid DESC LIMIT ?""",
                            (space['space_id'], subject, limit)):
                        links = _review(db, subject, record_id, space, policy)
                        if links and issue in ISSUES:
                            topics.append(dict(record_id=record_id, issue=issue, created_at=stamp,
                                               activity_id=links[0], source_ids=links[1]))
    overlay = root / 'param_overlay.json'
    if overlay.is_file():
        history = json.loads(overlay.read_text(encoding='utf-8')).get('history', [])
        for event in reversed(history[-limit:]):
            if not policy.intersects(subject, [event.get('record_id')]):
                changes.append({k:event.get(k) for k in ('at','version','record_id')})
    return dict(space_id=space['space_id'], run_purpose=space['run_purpose'],
                objective_notes=notes, topics=topics, configuration_history=changes)
