"""整理记忆的接纳、失效与投递。SQLite 事务决定当前版本，索引只发布有效版本。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from hashlib import sha256

from jshi.core.evidence import origin
from jshi.core.params import reflection_param as param


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_changes(
            revision INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT, id TEXT);
        CREATE INDEX IF NOT EXISTS memory_delta ON memory_changes(subject,revision);
        CREATE TABLE IF NOT EXISTS memory_receipt(
            subject TEXT PRIMARY KEY, published INTEGER, changed INTEGER, removed INTEGER,
            held INTEGER, reconciled REAL, last_full REAL);
        CREATE TABLE IF NOT EXISTS memory_growth(
            subject TEXT, id TEXT, added INTEGER, created REAL);
        CREATE INDEX IF NOT EXISTS memory_period ON memory_growth(subject,created);
        CREATE TABLE IF NOT EXISTS memory_retired(
            subject TEXT, id TEXT, successor TEXT, reason TEXT, created REAL,
            PRIMARY KEY(subject,id));
        CREATE TABLE IF NOT EXISTS memory_deferred(
            subject TEXT, id TEXT, choice TEXT, due REAL, PRIMARY KEY(subject,id),
            FOREIGN KEY(subject,id) REFERENCES pressure(subject,id) ON DELETE CASCADE);
        CREATE TRIGGER IF NOT EXISTS pressure_removed AFTER DELETE ON pressure BEGIN
            DELETE FROM memory_deferred WHERE subject=OLD.subject AND id=OLD.id;
        END;
        CREATE INDEX IF NOT EXISTS memory_expiry ON insights(subject,json_extract(payload,'$.valid_until'))
            WHERE json_valid(payload);
    """)
    for action, ref in [('INSERT', 'NEW'), ('DELETE', 'OLD'), ('UPDATE OF payload,outlets', 'NEW')]:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS memory_{action.split()[0]}
            AFTER {action} ON insights BEGIN
            INSERT INTO memory_changes(subject,id) VALUES({ref}.subject,{ref}.id);
            END""")


def active(store, subject, row, now, *, indexing=False):
    try:
        item = json.loads(row['payload'])
        refs = item['source_ids']
        provenance = json.loads(row['origin'])
        outlets = json.loads(row['outlets'])
        if not isinstance(provenance, dict) or not isinstance(outlets, list):
            return None
        if store._local[1] and (provenance.get('space_id'), provenance.get('run_purpose')) != store._local[1:]:
            return None
        for timestamp in (row['created'], item.get('valid_from'), item.get('valid_until')):
            if timestamp is not None:
                if type(timestamp) not in (int, float):
                    return None
                datetime.fromtimestamp(timestamp)
        supersedes = item.get('supersedes', [])
        if (not isinstance(supersedes, list)
                or any(not isinstance(target, str) or not target.startswith('insight:')
                       or target == 'insight:' + row['id'] for target in supersedes)
                or not isinstance(item.get('object_id', ''), str)
                or not isinstance(item.get('relation', ''), str)
                or item.get('valid_until') is not None and item.get('valid_from') is not None
                   and item['valid_until'] <= item['valid_from']
                or not row['id'].strip() or not row['created']
                or 'memory' not in outlets or not item['content'].strip()
                or item.get('id') != row['id'] or not isinstance(refs, list) or not refs
                or not all(isinstance(x, str) and x and x.strip() == x and not x.startswith('insight:') for x in refs)
                or item.get('valid_until') is not None and not item['valid_until'] > now
                or not indexing and item.get('valid_from') is not None and item['valid_from'] > now
                or store.withdrawal_policy.intersects(subject, (row['id'], 'insight:' + row['id'], refs))):
            return None
        return dict(item, created=row['created'])
    except (TypeError, ValueError, KeyError, AttributeError, OSError, OverflowError):
        return None


def current_fragments(store, subject, items):
    ids = {x.event_id[8:] for x in items if x.event_id.startswith('insight:')}
    if not ids:
        return tuple(x for x in items if x.kind != 'reflection_insight')
    with store.connect() as db:
        rows = db.execute('SELECT * FROM insights WHERE subject=? AND id IN (SELECT value FROM json_each(?))',
                          (subject, encode(sorted(ids))))
        allowed = {r['id']:active(store, subject, r, time.time()) for r in rows}

    def matches(fragment):
        if not fragment.event_id.startswith('insight:'):
            return fragment.kind != 'reflection_insight'
        item = allowed.get(fragment.event_id[8:])
        return (item and fragment.kind == 'reflection_insight'
                and (fragment.origin_object_id or fragment.object_id or '') == item.get('object_id', '')
                and tuple(item['source_ids']) == tuple(fragment.source_ids)
                and tuple(item.get('supersedes', ())) == tuple(fragment.supersedes)
                and item['content'] in (fragment.text or fragment.content))
    return tuple(x for x in items if matches(x))


def _retire(db, row, successor, why, now):
    subject, key = row['subject'], row['id']
    kinds = [o for o in json.loads(row['outlets']) if o != 'memory']
    if kinds:
        db.execute('UPDATE insights SET outlets=? WHERE subject=? AND id=?', (encode(kinds), subject, key))
    else:
        db.execute('DELETE FROM insights WHERE subject=? AND id=?', (subject, key))
    db.execute('INSERT OR IGNORE INTO memory_retired VALUES(?,?,?,?,?)', (subject, key, successor, why, now))
    db.execute('DELETE FROM pressure WHERE subject=? AND id=?', (subject, key))


def _expire(db, subject, now):
    expired = db.execute("""SELECT * FROM insights WHERE subject=? AND json_valid(payload)
        AND json_extract(payload,'$.valid_until')<=?
        AND json_valid(outlets) AND EXISTS (SELECT 1 FROM json_each(outlets) WHERE value='memory')""", (subject, now)).fetchall()
    for row in expired:
        _retire(db, row, '', 'expired', now)
    # A pending memory can expire while another outlet still owns its receipt.
    pending = db.execute("""SELECT d.subject,d.id,COALESCE(i.outlets,'[]') AS outlets
        FROM memory_deferred d LEFT JOIN insights i USING(subject,id)
        WHERE d.subject=? AND json_extract(d.choice,'$.valid_until')<=?""", (subject, now)).fetchall()
    for row in pending:
        _retire(db, row, '', 'expired', now)


def synchronize(store, backend, subject, *, full=False):
    """Take a consistent snapshot. Never hold the writer lock across model/index I/O."""
    with store.connect() as db:
        db.execute('BEGIN')
        seq = db.execute('SELECT MAX(revision) FROM memory_changes WHERE subject=?', (subject,)).fetchone()[0]
        if seq is None and not full:
            return {'status': 'unchanged'}
        changed = {r[0] for r in db.execute('SELECT DISTINCT id FROM memory_changes WHERE subject=?', (subject,))}
        if full or not callable(getattr(backend, 'apply_derived', None)):
            full = True
            rows = db.execute('SELECT * FROM insights WHERE subject=?', (subject,))
        else:
            rows = db.execute('SELECT * FROM insights WHERE subject=? AND id IN (SELECT value FROM json_each(?))',
                              (subject, encode(sorted(changed))))
        now = time.time()
        records, held = [], 0
        for row in rows:
            item = active(store, subject, row, now, indexing=True)
            if item:
                records.append(item)
            else:
                try:
                    held += int('memory' in json.loads(row['outlets']))
                except (ValueError, TypeError):
                    held += 1
    ids = {item['id'] for item in records}
    if store.withdrawal_policy.quarantine_backend(subject):
        raise ValueError('withdrawal requires reconciliation')
    receipt = (backend.sync_derived(subject, records) if full else
               backend.apply_derived(subject, records, sorted(changed - ids)))
    if {str(x).removeprefix('insight:') for x in receipt['ids']} != ids or (
            full and receipt['active'] != len(ids)):
        raise ValueError('incomplete derived index receipt')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""INSERT INTO memory_receipt VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(subject) DO UPDATE SET published=excluded.published,changed=excluded.changed,
            removed=excluded.removed,held=excluded.held,reconciled=excluded.reconciled,
            last_full=COALESCE(excluded.last_full,memory_receipt.last_full)""",
            (subject, receipt['active'], receipt.get('indexed'), receipt.get('removed'), held, now, now if full else None))
        if seq is not None:
            db.execute('DELETE FROM memory_changes WHERE subject=? AND revision<=?', (subject, seq))
    return dict(receipt, status='indexed', held=held, full=full)


def budget(db, subject, now):
    day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    used = db.execute("""SELECT COALESCE(SUM(bytes),0) FROM insights WHERE subject=?
        AND json_valid(outlets) AND EXISTS (SELECT 1 FROM json_each(outlets) WHERE value='memory')""", (subject,)).fetchone()[0]
    year, today = db.execute("""SELECT COALESCE(SUM(added),0),
        COALESCE(SUM(CASE WHEN created>=? THEN added ELSE 0 END),0)
        FROM memory_growth WHERE subject=? AND created>?""",
        (day.timestamp(), subject, now - 365 * 86400)).fetchone()
    annual = int(param('REFLECTION_YEAR_BYTES'))
    daily = int(param('REFLECTION_DAY_BYTES')) or max(1, annual // 365)
    total = int(param('REFLECTION_MEMORY_BYTES'))
    return dict(used=used, total=total, day_left=max(0, daily-today), year_left=max(0, annual-year),
                tighten_at=total * int(param('REFLECTION_TIGHTEN_PERCENT')) // 100)


def alternatives(store, subject, sample):
    """A bounded reference set, never a global ranking or implicit eviction list."""
    scope = {s['item'].get('object_id', '') for s in sample}
    sources = {ref for s in sample for ref in s['item']['source_ids']}
    now = time.time()
    with store.connect() as db:
        limits = budget(db, subject, now)
        found = []
        rows = db.execute("""SELECT * FROM insights WHERE subject=?
            AND json_valid(payload) AND json_valid(outlets) AND COALESCE(json_extract(payload,'$.object_id'),'') IN
            (SELECT value FROM json_each(?)) AND EXISTS(SELECT 1 FROM json_each(outlets) WHERE value='memory')
            ORDER BY created DESC,id LIMIT 96""", (subject, encode(sorted(scope))))
        for row in rows:
            item = active(store, subject, row, now)
            if item:
                found.append(dict(item, bytes=row['bytes']))
    found.sort(key=lambda item: not bool(set(item['source_ids']) & sources))
    return limits, found[:8]


def _defer(db, subject, key, choice, now):
    tomorrow = (datetime.fromtimestamp(now) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    db.execute('INSERT OR REPLACE INTO memory_deferred VALUES(?,?,?,?)',
               (subject, key, encode(choice), tomorrow.timestamp()))


def _sample_version(store, row):
    # The candidate id alone does not bind its sources or data space.
    return sha256(encode([store._local[1:], row['payload']]).encode()).hexdigest()


def _memory(store, db, subject, row, choice, now, limits, *, cap=None):
    key = row['id']
    if db.execute('SELECT 1 FROM memory_retired WHERE subject=? AND id=?', (subject, key)).fetchone():
        return None
    # Only a previously checked decision in this transaction's queue can resume
    # a correction. A new comparison of the sample must not lose that decision.
    pending = json.loads(row['deferred']) if row['deferred'] else {}
    resuming = pending.get('correction') is True
    if resuming:
        if pending.get('sample_version') != _sample_version(store, row):
            return None
        choice = pending
    item = json.loads(row['payload'])
    replacing = choice.get('replace', [])
    correction = choice.get('correction') is True
    if (correction and not replacing) or len({target for target, _ in replacing}) != len(replacing):
        return None
    old = []
    for target, version in replacing:
        if resuming:
            if not db.execute("""SELECT 1 FROM memory_retired WHERE subject=? AND id=?
                    AND reason='corrected' AND successor='' AND created=?""",
                    (subject, target, choice['retired_at'])).fetchone():
                return None
            continue  # Released earlier. This transaction must pay for the full new record.
        prior = db.execute('SELECT * FROM insights WHERE subject=? AND id=? AND created=?',
                           (subject, target, version)).fetchone()
        before = prior and active(store, subject, prior, now)
        if (not before or target == key or before.get('object_id', '') != item.get('object_id', '')
                or correction and not set(item['source_ids']).difference(before['source_ids'])
                or before.get('place_id') != item.get('place_id')
                or not set(before['source_ids']).intersection(item['source_ids'])
                or not correction and not set(before['source_ids']).issubset(item['source_ids'])):
            return None
        old.append(prior)
    if replacing:
        item['supersedes'] = ['insight:' + target for target, _ in replacing]
    if choice.get('valid_until') is not None:
        if choice['valid_until'] <= now:
            return None
        item['valid_until'] = choice['valid_until']
    important = choice.get('important') is True
    if important:
        item['important'] = True
    payload = encode(item)
    size = len(payload.encode())
    released = sum(r['bytes'] for r in old)
    change = size - released
    after = limits['used'] + change
    hard = limits['total'] if cap is None else min(cap, limits['total'])
    if after > max(hard, limits['used']) or change > limits['year_left']:
        if correction:
            for previous in old:
                _retire(db, previous, '', 'corrected', now)
            limits['used'] -= released
            if not resuming:
                choice = dict(choice, retired_at=now, sample_version=_sample_version(store, row), required=size)
            _defer(db, subject, key, choice, now)
        return None
    if change > 0 and not (important or correction):
        if after > limits['tighten_at']:
            return None
        if change > limits['day_left']:
            if not replacing:
                _defer(db, subject, key, choice, now)
            return None
    for previous in old:
        _retire(db, previous, key, 'corrected' if correction else 'merged', now)
    if resuming:
        db.executemany('UPDATE memory_retired SET successor=? WHERE subject=? AND id=?',
                       [(key, subject, target) for target, _ in replacing])
    if change > 0:
        db.execute('INSERT INTO memory_growth VALUES(?,?,?,?)', (subject, key, change, now))
        limits['day_left'] = max(0, limits['day_left'] - change)
        limits['year_left'] -= change
    limits['used'] = after
    return payload, size


def admit(store, db, subject, ids, outlets, choices, *, cap=None, now=None):
    now = time.time() if now is None else now
    _expire(db, subject, now)
    limits = budget(db, subject, now)
    saved = []
    for ident in ids:
        row = db.execute("""SELECT p.*,d.choice AS deferred FROM pressure p
            LEFT JOIN memory_deferred d USING(subject,id) WHERE p.subject=? AND p.id=?""",
            (subject, ident)).fetchone()
        if row is None:
            continue
        item = json.loads(row['payload'])
        refs = item.get('source_ids')
        if (item.get('id') != ident or not store.readable_draft(item) or not isinstance(refs, list) or not refs
                or not all(isinstance(x, str) and x and x.strip() == x and not x.startswith('insight:') for x in refs)
                or store.withdrawal_policy.intersects(subject, [ident, 'insight:' + ident, refs])):
            if row['deferred']:
                db.execute('DELETE FROM memory_deferred WHERE subject=? AND id=?', (subject, ident))
            continue
        prior = db.execute('SELECT * FROM insights WHERE subject=? AND id=?', (subject, ident)).fetchone()
        old = json.loads(prior['outlets']) if prior else []
        kinds = list(old)
        payload, size = (prior or row)['payload'], (prior or row)['bytes']
        for kind in outlets[ident]:
            if kind in kinds:
                continue
            if kind == 'memory':
                db.execute('DELETE FROM memory_deferred WHERE subject=? AND id=?', (subject, ident))
                result = _memory(store, db, subject, row, choices.get(ident, {}), now, limits, cap=cap)
                if not result:
                    continue
                payload, size = result
            elif kind == 'person_experience':
                if not item.get('person_scope') or item['person_scope'] != item.get('object_id'):
                    continue
            elif kind == 'place_experience':
                if not item.get('place_id'):
                    continue
            elif kind != 'personal_experience':
                continue
            kinds.append(kind)
        if kinds == old:
            continue
        db.execute("""INSERT INTO insights(subject,id,payload,bytes,created,outlets,origin) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(subject,id) DO UPDATE SET outlets=excluded.outlets,payload=excluded.payload,bytes=excluded.bytes""",
            (subject, ident, payload, size, now, encode(kinds), encode(origin(store.path))))
        saved.append(ident)
    return saved


def maintain(store, subject, now):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _expire(db, subject, now)
        # Recover promptly after space is freed or growth rolls out of the year,
        # without repeatedly attempting corrections that still cannot fit.
        available = 0
        if db.execute("""SELECT 1 FROM memory_deferred WHERE subject=? AND due>?
                AND json_extract(choice,'$.correction')=1 LIMIT 1""", (subject, now)).fetchone():
            limits = budget(db, subject, now)
            available = min(limits['total'] - limits['used'], limits['year_left'])
        rows = db.execute("""SELECT d.* FROM memory_deferred d JOIN pressure p ON p.id=d.id AND p.subject=d.subject
            WHERE d.subject=? AND (d.due<=? OR json_extract(d.choice,'$.required')<=?)
            ORDER BY p.rank,d.due,d.id LIMIT 24""", (subject, now, available)).fetchall()
        if rows:
            keys = [r['id'] for r in rows]
            admit(store, db, subject, keys, {k:['memory'] for k in keys},
                  {r['id']:json.loads(r['choice']) for r in rows}, now=now)
        db.execute('DELETE FROM memory_growth WHERE subject=? AND created<=?', (subject, now-365*86400))
