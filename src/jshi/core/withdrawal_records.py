"""Fixed storage adapters for the offline withdrawal command.

No paths or SQL expressions are accepted from the journal. Unproven links stay
pending, and an archived segment retains its ordinal so cursors do not shift.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

KINDS = ('field_frame', 'photo', 'audio', 'sample', 'segment', 'history', 'memory', 'insight', 'experience')
_CONTENT = {'segment', 'history', 'memory', 'insight', 'experience'}


# A restored database can supply triggers of its own. Permit only the complete
# housekeeping statements installed by this application, in their own file.
_HOUSEKEEPING = {
    ('person_photos.sqlite3',): {
        'drop_portrait_context': (sqlite3.SQLITE_DELETE, 'portrait_context', (None,),
            'CREATE TRIGGER drop_portrait_context after delete on person_photo_history '
            'begin delete from portrait_context where id=old.id; end'),
        'drop_portrait_comparison': (sqlite3.SQLITE_DELETE, 'portrait_comparisons', (None,),
            'CREATE TRIGGER drop_portrait_comparison after delete on person_photo_history '
            'begin delete from portrait_comparisons where id=old.id; end'),
    },
    ('reflection_memory.sqlite3',): {
        'memory_DELETE': (sqlite3.SQLITE_INSERT, 'memory_changes', (None,),
            'CREATE TRIGGER memory_DELETE AFTER DELETE ON insights BEGIN '
            'INSERT INTO memory_changes(subject,id) VALUES(OLD.subject,OLD.id); END'),
        'pressure_removed': (sqlite3.SQLITE_DELETE, 'memory_deferred', (None,),
            'CREATE TRIGGER pressure_removed AFTER DELETE ON pressure BEGIN '
            'DELETE FROM memory_deferred WHERE subject=OLD.subject AND id=OLD.id; END'),
    },
    ('subject.sqlite3',): {
        'field_pixel_removed': (sqlite3.SQLITE_UPDATE, 'field_pixel_usage', ('bytes',),
            'CREATE TRIGGER field_pixel_removed AFTER DELETE ON field_pixels BEGIN '
            'UPDATE field_pixel_usage SET bytes=bytes-length(old.data); END'),
        'field_place_mask_withdraw': (sqlite3.SQLITE_DELETE, 'field_place_view_masks', (None,),
            'CREATE TRIGGER field_place_mask_withdraw after delete on field_frames begin '
            'delete from field_place_view_masks where subject=old.subject and frame=old.frame; end'),
        'place_overlap_withdraw': (sqlite3.SQLITE_DELETE, 'field_place_overlaps', (None,),
            'CREATE TRIGGER place_overlap_withdraw after delete on field_frames begin '
            'delete from field_place_overlaps where subject=old.subject and (frame=old.frame or reference=old.frame); end'),
        'field_evidence_withdraw': (sqlite3.SQLITE_UPDATE, 'field_place_evidence', ('status', 'facts', 'detail'),
            'CREATE TRIGGER field_evidence_withdraw after delete on field_frames begin '
            "update field_place_evidence set status='已撤回', facts=null, detail='原图已撤回' "
            "where subject=old.subject and exists( select 1 from json_each(originals) "
            "where json_extract(value,'$.frame')=old.frame); end"),
    },
}


def checked_path(root, *parts):
    path = root
    for part in parts:
        if not part or Path(part).name != part or part in ('.', '..'):
            raise ValueError('无效的内部存储位置')
        path = path / part
        if path.is_symlink() or (path.exists() and not path.is_dir()
                                and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError('撤回拒绝链接或特殊文件')
    return path


@contextmanager
def database(root, write, *parts):
    path = checked_path(root, *parts)
    if not path.exists():
        yield None
        return
    for suffix in ('-wal', '-shm', '-journal'):
        checked_path(root, *parts[:-1], path.name + suffix)
    mode = '?mode=rw' if write else '?mode=ro'
    if not write and not Path(str(path) + '-wal').exists():
        mode += '&immutable=1'
    with closing(sqlite3.connect(path.as_uri() + mode, uri=True, timeout=0)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        if write:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('BEGIN IMMEDIATE')
            permitted = set()
            if expected := _HOUSEKEEPING.get(parts):
                for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"):
                    if name in expected:
                        action, table, columns, statement = expected[name]
                        if ' '.join(sql.split()) == statement:
                            permitted.update((name, action, table, column) for column in columns)

            def guard(action, name, column, schema, source):
                if schema == 'main' and (source, action, name, column) in permitted:
                    return sqlite3.SQLITE_OK
                if source and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(guard)
        yield db


def has(db, table):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? AND upper(sql) NOT LIKE 'CREATE VIRTUAL%'",
        (table,)).fetchone() is not None


def _references(value, denied, *, reference=True):
    """Compare complete identifiers, never words or substrings of user text."""
    if isinstance(value, str):
        return reference and (value in denied or value.removeprefix('memory:') in denied
                              or value.removeprefix('segment:') in denied)
    if isinstance(value, (list, tuple)):
        return any(_references(v, denied, reference=reference) for v in value)
    if isinstance(value, dict):
        return any(_references(v, denied, reference=(
            key.endswith(('_ids', '_ref', '_refs')) or key in {
                'id', 'ref', 'source_id', 'event_id', 'segment_id', 'input_id', 'activity_id',
                'record_id', 'frame', 'entry_id', 'snapshot', 'support_roots', 'evidence',
                'source_versions', 'sources', 'segment', 'topic', 'source_key', 'request_id',
            })) for key, v in value.items())
    return False


class Withdrawal:
    def __init__(self, root, subject_id, kind, target_id, level, inherited=()):
        self.root = root
        self.subject = subject_id
        self.bucket = sha256(subject_id.encode()).hexdigest()[:16]
        self.kind, self.target, self.level = kind, target_id, level
        self.files_to_filter = set()
        # These edges only invalidate derived analysis. A withdrawn memory does
        # not make the entire activity or its other original records disappear.
        self.rating_activities = set()
        self.rating_reports = set()
        self.refs = set(inherited)
        if kind in _CONTENT or level == 'derived':
            self.refs.add(target_id)

    def run(self, *, write):
        self.write = write
        self.found = False  # External stores are never opened by this utility.
        self.counts = Counter()
        self.pending = set()
        if self.kind == 'field_frame':
            self.frame()
        elif self.kind == 'photo':
            self.photos()
        elif self.kind == 'audio':
            self.audio()
            if self.level == 'derived':
                self.samples()
        elif self.kind == 'sample':
            self.samples()
        if self.kind in _CONTENT or self.level == 'derived':
            self.content()
            if self.kind == 'history':
                self.cognition_sources()
            self.reflection()
            self.ratings_and_diagnostics()
            if self.kind in ('memory', 'segment', 'history') or self.level == 'derived':
                self.pending.add('backend_provenance')
            self.pending.add('unlinked_copies_and_exports')
            if self.kind == 'memory' and not self.found:
                self.pending.add('external_event_erasure')
        return {'kind': self.kind, 'subject_id': self.subject, 'target_id': self.target,
                'level': self.level, 'refs': sorted(self.refs), 'pending': sorted(self.pending),
                'matched': self.found, 'counts': dict(self.counts)}

    def db(self, *parts):
        return database(self.root, self.write, *parts)

    def frame(self):
        key = (self.subject, self.target)
        with self.db('subject.sqlite3') as db:
            if has(db, 'field_frames'):
                row = db.execute('SELECT hash FROM field_frames WHERE subject=? AND frame=?', key).fetchone()
                if row:
                    self.found = True
                    self.counts['field_frames'] += 1
                if self.write:
                    db.execute('CREATE TABLE IF NOT EXISTS withdrawn_frames(subject TEXT, frame TEXT, PRIMARY KEY(subject,frame))')
                    db.execute('INSERT OR IGNORE INTO withdrawn_frames VALUES(?,?)', key)
                    db.execute('DELETE FROM field_frames WHERE subject=? AND frame=?', key)
                    if row:
                        db.execute('DELETE FROM field_pixels WHERE hash=? AND NOT EXISTS '
                                   '(SELECT 1 FROM field_frames WHERE hash=?)', (row[0], row[0]))
                    if has(db, 'field_portrait_jobs'):
                        db.execute('DELETE FROM field_portrait_jobs WHERE subject=? AND frame=?', key)
        with self.db('vision', 'vision.sqlite3') as db:
            if has(db, 'cognition_images'):
                self.counts['cognition_images'] += db.execute(
                    'SELECT count(*) FROM cognition_images WHERE subject=? AND frame=?', key).fetchone()[0]
                if self.write:
                    db.execute("INSERT OR IGNORE INTO cognition_withdrawals VALUES(?,'frame',?)", key)
                    db.execute('DELETE FROM cognition_images WHERE subject=? AND frame=?', key)
                    db.execute('DELETE FROM focus_bindings WHERE subject=? AND frame=?', key)
                    db.execute("""DELETE FROM media_sources WHERE subject=? AND snapshot IN
                        (SELECT id FROM snapshots WHERE subject=? AND frame=? AND reason='main_image')""",
                               (self.subject, *key))
            if has(db, 'frames'):
                assets = db.execute('SELECT asset FROM frames WHERE subject=? AND id=? UNION '
                                    'SELECT asset FROM visual_views WHERE subject=? AND frame=?', key + key).fetchall()
                self.counts['vision_assets'] += len(assets)
                self.found |= bool(assets)
                if self.write:
                    db.execute('DELETE FROM visual_views WHERE subject=? AND frame=?', key)
                    db.execute('DELETE FROM frames WHERE subject=? AND id=?', key)
                    if has(db, 'slow_views'):
                        db.execute('DELETE FROM slow_views WHERE subject=? AND frame=?', key)
                    db.executemany('DELETE FROM assets WHERE id=?1 AND NOT EXISTS '
                                   '(SELECT 1 FROM frames WHERE asset=?1 UNION SELECT 1 FROM visual_views WHERE asset=?1)',
                                   ((row[0],) for row in assets))
            if self.level == 'derived' and has(db, 'snapshots'):
                self.refs.update(row[0] for row in db.execute(
                    'SELECT id FROM snapshots WHERE subject=? AND (frame=? OR description_frame=?)',
                    (*key, self.target)))
                self.pending.add('scene_descriptions')
        if self.level == 'derived':
            self.photos(by_frame=True)
            with self.db('face_references.sqlite3') as db:
                if has(db, 'samples'):
                    self.counts['face_samples'] += db.execute(
                        'SELECT count(*) FROM samples WHERE subject=? AND frame=?', key).fetchone()[0]
                    if self.write:
                        db.execute('DELETE FROM samples WHERE subject=? AND frame=?', key)
                        for table in ('sample_captures', 'sample_observations'):
                            if has(db, table):
                                db.execute(f'DELETE FROM {table} WHERE subject=? AND frame=?', key)
                    self.pending.add('legacy_face_references')

    def cognition_sources(self):
        """Detach an input's image links without withdrawing a referenced older event."""
        key = (self.subject, self.target)
        with self.db('vision', 'vision.sqlite3') as db:
            if not has(db, 'cognition_images'):
                return
            rows = db.execute("""SELECT rowid,source_ids,role,frame,retention FROM cognition_images
                WHERE subject=? AND EXISTS (SELECT 1 FROM json_each(source_ids) WHERE value=?)""", key).fetchall()
            self.counts['cognition_images'] += len(rows)
            if not self.write:
                return
            db.execute("INSERT OR IGNORE INTO cognition_withdrawals VALUES(?,'source',?)", key)
            frames = set()
            for rowid, raw, role, frame, retention in rows:
                remaining = [s for s in json.loads(raw) if s != self.target]
                if remaining:
                    db.execute('UPDATE cognition_images SET source_ids=? WHERE rowid=?', (json.dumps(remaining), rowid))
                else:
                    db.execute('DELETE FROM cognition_images WHERE rowid=?', (rowid,))
                if role not in ('memory_overview', 'memory_crop') and retention in ('saved', 'reused'):
                    frames.add(frame)
            for frame in frames:
                self._detach_cognition_frame(db, frame)

    def _detach_cognition_frame(self, db, frame):
        subject = self.subject
        binding = self.target + ':photo:' + frame
        item = db.execute("""SELECT s.id FROM snapshots s JOIN bindings b ON b.snapshot=s.id AND b.subject=s.subject
            WHERE s.subject=? AND s.frame=? AND s.reason='main_image' AND b.source_id=?""",
                          (subject, frame, binding)).fetchone()
        if not item:
            return
        sid = item[0]
        db.execute('DELETE FROM bindings WHERE subject=? AND source_id=? AND snapshot=?', (subject, binding, sid))
        db.execute('DELETE FROM media_sources WHERE subject=? AND source_id=? AND snapshot=?', (subject, self.target, sid))
        crops = db.execute('SELECT target,region FROM focus_bindings WHERE subject=? AND frame=? AND binding=?',
                           (subject, frame, binding)).fetchall()
        db.execute('DELETE FROM focus_bindings WHERE subject=? AND frame=? AND binding=?', (subject, frame, binding))
        assets = {r[0] for r in db.execute('SELECT asset FROM visual_views WHERE subject=? AND frame=?', (subject, frame))}
        for target, region in crops:
            db.execute("""DELETE FROM visual_views WHERE subject=?1 AND frame=?2 AND target=?3 AND region=?4
                AND NOT EXISTS(SELECT 1 FROM focus_bindings WHERE subject=?1 AND frame=?2 AND target=?3 AND region=?4)""",
                       (subject, frame, target, region))
        if not db.execute('SELECT 1 FROM media_sources WHERE subject=? AND snapshot=?', (subject,sid)).fetchone():
            for table in ('events', 'encounter_photos', 'delivered'):
                db.execute(f'DELETE FROM {table} WHERE subject=? AND snapshot=?', (subject, sid))
        # A place, a second exposure, or a separately retained event may own the same pixels.
        owners = db.execute("""SELECT 1 FROM place_views WHERE subject=?1 AND frame=?2 UNION ALL
            SELECT 1 FROM snapshots s WHERE subject=?1 AND description_frame=?2 AND (
                EXISTS(SELECT 1 FROM bindings b WHERE b.subject=s.subject AND b.snapshot=s.id AND b.retain_photo=1)
                OR EXISTS(SELECT 1 FROM events e WHERE e.subject=s.subject AND e.snapshot=s.id AND e.retain_photo=1))""",
                            (subject, frame)).fetchone()
        if not owners:
            db.execute('DELETE FROM visual_views WHERE subject=? AND frame=?', (subject, frame))
            # Imported video stills have no independent live-camera owner.
            still = db.execute("SELECT asset FROM frames WHERE subject=? AND id=? AND source='cognition_still'",
                               (subject, frame)).fetchone()
            if still:
                assets.add(still[0])
                db.execute('DELETE FROM frames WHERE subject=? AND id=?', (subject, frame))
        db.executemany("""DELETE FROM assets WHERE id=?1 AND NOT EXISTS
            (SELECT 1 FROM frames WHERE asset=?1 UNION SELECT 1 FROM visual_views WHERE asset=?1)""",
                       ((asset,) for asset in assets))

    def photos(self, by_frame=False):
        with self.db('person_photos.sqlite3') as db:
            if not by_frame and has(db, 'person_photos'):
                # Earlier stores only have a compatibility image. Reconstruct the
                # same per-owner image identity as PersonPhotos.put's migration.
                for owner, data in db.execute('SELECT object_id,image FROM person_photos WHERE subject_id=?',
                                              (self.subject,)):
                    ident = sha256((self.subject+'\0'+owner+'\0').encode()+data).hexdigest()
                    if ident != self.target:
                        continue
                    self.found = True
                    self.counts['legacy_thumbnail'] += 1
                    if self.write:
                        db.execute('DELETE FROM person_photos WHERE subject_id=? AND object_id=?', (self.subject, owner))
                        db.execute('CREATE TABLE IF NOT EXISTS withdrawn_photos(id TEXT PRIMARY KEY)')
                        db.execute('INSERT OR IGNORE INTO withdrawn_photos VALUES(?)', (ident,))
                    break
            if not has(db, 'person_photo_history'):
                if not self.found and has(db, 'person_photos'):
                    self.pending.add('legacy_photo_without_id')
                return
            column = 'frame' if by_frame else 'id'
            rows = db.execute(f'SELECT id,object_id,frame FROM person_photo_history WHERE subject_id=? AND {column}=?',
                              (self.subject, self.target)).fetchall()
            if by_frame and has(db, 'portrait_context'):
                # These candidates depend on both endpoints of the observation.
                # Leave independently confirmed portraits of the middle frame intact.
                rows.extend(db.execute("""SELECT h.id,h.object_id,h.frame FROM person_photo_history h
                    JOIN portrait_context w ON h.id=w.id WHERE h.subject_id=? AND h.frame<>?
                    AND h.basis='track_context' AND h.status='candidate'
                    AND ? IN (w.before_frame,w.after_frame)""", (self.subject, self.target, self.target)))
            self.counts['photos'] += len(rows)
            self.found |= bool(rows)
            for ident, owner, frame in rows:
                if self.level == 'derived':
                    self.refs.add(ident)
                    if frame:
                        self.pending.add('independent_frame_and_portrait')
                if not self.write:
                    continue
                # The compatibility thumbnail has no ID. Only drop it if the bytes match.
                key = self.subject, owner, ident
                if has(db, 'person_photos'):
                    db.execute('DELETE FROM person_photos WHERE subject_id=?1 AND object_id=?2 AND image IN '
                               '(SELECT image FROM person_photo_history WHERE subject_id=?1 AND object_id=?2 AND id=?3)', key)
                db.execute('DELETE FROM person_photo_history WHERE subject_id=? AND object_id=? AND id=?', key)
                if has(db, 'portrait_traits'):
                    db.execute('DELETE FROM portrait_traits WHERE id=?', (ident,))
                db.execute('CREATE TABLE IF NOT EXISTS withdrawn_photos(id TEXT PRIMARY KEY)')
                db.execute('INSERT OR IGNORE INTO withdrawn_photos VALUES(?)', (ident,))

    def audio(self):
        parts = ('recent_audio', self.bucket)
        with self.db(*parts, 'index.sqlite3') as db:
            if not has(db, 'inputs'):
                return
            row = db.execute('SELECT capture,start_ms,end_ms FROM inputs WHERE id=?', (self.target,)).fetchone()
            if row is None:
                return
            capture, start, end = row
            self.found = True
            if not isinstance(capture, str) or not (0 <= start < end):
                raise ValueError('录音时段无效')
            begin, stop = int(start) * 32, int(end) * 32
            digest = sha256(capture.encode()).hexdigest()
            self.counts['audio_inputs'] += 1
            for offset, size in db.execute('SELECT start,size FROM chunks WHERE capture=? AND start<? AND start+size>?',
                                           (capture, stop, begin)):
                if type(offset) is not int or offset < 0 or not 0 < size <= 60 * 32000:
                    raise ValueError('录音块边界无效')
                path = checked_path(self.root, *parts, f'{digest}-{offset}.pcm')
                if not path.exists():
                    continue
                left = max(0, begin - offset)
                right = min(path.stat().st_size, size, stop - offset)
                if left >= right:
                    continue
                self.counts['muted_bytes'] += right - left
                if self.write:
                    # PCM chunks can include other utterances. Silence only the exact interval,
                    # including what continuous playback and padded neighbours can expose.
                    with path.open('r+b') as handle:
                        handle.seek(left)
                        handle.write(bytes(right - left))
                        handle.flush()
                        os.fsync(handle.fileno())
            if self.write:
                db.execute('CREATE TABLE IF NOT EXISTS withdrawn_audio('
                           'id TEXT PRIMARY KEY,capture TEXT NOT NULL,begin_byte INTEGER NOT NULL,end_byte INTEGER NOT NULL)')
                db.execute('INSERT OR IGNORE INTO withdrawn_audio VALUES(?,?,?,?)', (self.target, capture, begin, stop))
                db.execute('DELETE FROM inputs WHERE id=?', (self.target,))

    def samples(self):
        parts = ('personal_speakers', self.bucket)
        with self.db(*parts, 'samples.sqlite3') as db:
            if not has(db, 'samples'):
                return
            column = 'input_id' if self.kind == 'audio' else 'id'
            rows = db.execute(f'SELECT id,input_id,session_id FROM samples WHERE {column}=?', (self.target,)).fetchall()
            if not rows:
                return
            self.found = True
            self.counts['personal_samples'] += len(rows)
            # Other speakers' samples can be negatives. No current manifest attests
            # a complete training set, so retire every active/previous pointer in this subject's bank.
            models = checked_path(self.root, *parts, 'models')
            if models.is_dir():
                for item in models.iterdir():
                    if not re.fullmatch('[a-f0-9]{64}', item.name):
                        continue
                    path = checked_path(self.root, *parts, 'models', item.name, 'versions.json')
                    if path.exists():
                        self.counts['retired_models'] += 1
                        if self.write:
                            path.unlink()
                self.pending.add('retired_weights_and_training_jobs')
            self.pending.add('independent_voiceprints')
            if self.level == 'derived':
                self.voiceprints({(session, iid) for _, iid, session in rows})
            for sid, iid, session in rows:
                if self.level == 'derived':
                    self.refs.update((sid, iid))
                if self.write:
                    db.execute('CREATE TABLE IF NOT EXISTS withdrawn_samples(id TEXT PRIMARY KEY)')
                    db.execute('INSERT OR IGNORE INTO withdrawn_samples VALUES(?)', (sid,))
                    db.execute('INSERT OR IGNORE INTO excluded_samples VALUES(?)', (sid,))
                    db.execute('DELETE FROM features WHERE sample_id=?', (sid,))
                    db.execute('DELETE FROM person_link_samples WHERE sample=?', (sid,))
                    db.execute('DELETE FROM samples WHERE id=?', (sid,))
            if self.write:
                db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key IN ('label_epoch','revision')")
                db.execute("UPDATE targets SET attempted_revision=0,status='collecting',detail=''")

    def voiceprints(self, keys):
        """Banks span subjects. Never guess provenance from a person's name or a voice score."""
        from .data_space import write_manifest
        for stem in ('voiceprints', 'voiceprints-eres2netv2'):
            with self.db(stem + '.candidates.sqlite3') as db:
                if has(db, 'candidates'):
                    for key in keys:
                        clause = 'FROM candidates WHERE session_id=? AND input_id=?'
                        self.counts['voice_candidates'] += db.execute('SELECT count(*) ' + clause, key).fetchone()[0]
                        if self.write:
                            db.execute('DELETE ' + clause, key)
            path = checked_path(self.root, stem + '.json')
            if not path.exists():
                continue
            bank = json.loads(path.read_text(encoding='utf-8'))
            changed = False
            for key, row in list(bank['entries'].items()):
                sources = row.get('references', ())
                retained = [r for r in sources if (r.get('session_id'), r.get('input_id')) not in keys]
                if len(sources) == len(retained):
                    continue
                changed = True
                self.counts['voice_references'] += len(sources) - len(retained)
                if retained:
                    # The combined waveform and mean may still contain the removed sample.
                    for field in ('pcm', 'seconds', 'templates'):
                        row.pop(field, None)
                    row.update(references=retained, embedding=retained[0]['embedding'])
                else:
                    bank['entries'].pop(key)
            if changed and self.write:
                write_manifest(path, bank)

    def content(self):
        """Tombstone the addressed record. Do not renumber, guess from keywords, or delete siblings."""
        subject, target = self.subject, self.target
        with self.db('subject.sqlite3') as db:
            if db is None:
                return
            ledger = None
            if has(db, 'experience_ledger'):
                row = db.execute('SELECT payload FROM experience_ledger WHERE subject_id=?', (subject,)).fetchone()
                if row:
                    ledger = json.loads(row[0])
            segments = {target} if self.kind == 'segment' else set()
            mixed = set()
            if self.kind == 'history' and self.level == 'derived':
                # A confirmed external input and its one-source ledger copy may both
                # carry the same words. Never infer other speakers from those words.
                def consider(record):
                    refs = record.get('source_ids') or []
                    if target in refs:
                        if record.get('output_kind') == 'external_input' and refs == [target]:
                            segments.add(record['segment_id'])
                        else:
                            mixed.add(record['segment_id'])
                            self.pending.add('mixed_segment_review')
                for segment in (ledger or {}).get('segments', ()):
                    consider(segment)
                if has(db, 'experience_segments'):
                    for (raw,) in db.execute("""SELECT payload FROM experience_segments
                            WHERE subject_id=? AND EXISTS(
                            SELECT 1 FROM json_each(payload,'$.source_ids') WHERE value=?)""", (subject, target)):
                        consider(json.loads(raw))
            segments.update(mixed)
            if segments:
                self.refs.update(segments)

                def redact(segment):
                    if self.kind == 'segment':
                        self.found = True
                    self.counts['segments'] += 1
                    if segment['segment_id'] in mixed:
                        # Keep the original for scoped review but prevent automatic reuse.
                        segment['state_delta'] = {**(segment.get('state_delta') or {}),
                                                  'withdrawn': True, 'review_required': True}
                        self.counts['held_for_review'] += 1
                    else:
                        segment.update(status='archived', text_raw=None, state_delta={'withdrawn': True},
                                       actor_object_id=None, mentioned_object_ids=[], objects=None,
                                       response_plan=None, response_statuses=[], source_ids=[])
                    if ledger:
                        ledger['pending_sequences'] = [i for i in ledger.get('pending_sequences', ())
                                                       if i != segment['sequence']]
                if ledger:
                    for segment in ledger.get('segments', ()):
                        if segment['segment_id'] in segments:
                            redact(segment)
                if has(db, 'experience_segments'):
                    for seq, raw in db.execute('SELECT sequence,payload FROM experience_segments '
                                               'WHERE subject_id=? AND segment_id IN (SELECT value FROM json_each(?))',
                                               (subject, json.dumps(sorted(segments)))).fetchall():
                        segment = json.loads(raw)
                        redact(segment)
                        if self.write:
                            db.execute('UPDATE experience_segments SET payload=? WHERE subject_id=? AND sequence=?',
                                       (json.dumps(segment, ensure_ascii=False), subject, seq))
                def collect(receipt):
                    marks = receipt.get('stored_marks') or {}
                    for segment_id in segments.intersection(marks):
                        events = marks[segment_id]
                        self.refs.update([events] if isinstance(events, str) else events)

                for receipt in (ledger or {}).get('ingest_entries', ()):
                    collect(receipt)
                if has(db, 'experience_ingest'):
                    for raw, in db.execute('SELECT payload FROM experience_ingest WHERE subject_id=?', (subject,)):
                        collect(json.loads(raw))
            if has(db, 'histories') and self.kind in ('history', 'memory', 'segment'):
                # In-process memory facts are stored in the same table. Match only their source IDs.
                rows = db.execute("SELECT id FROM histories WHERE subject_id=? AND "
                    "((id=? AND ? IN ('history','memory')) OR (event_type GLOB 'memory_*' AND EXISTS "
                    "(SELECT 1 FROM json_each(source_ids) WHERE value IN (SELECT value FROM json_each(?)))))",
                    (subject, target, self.kind, json.dumps(sorted(segments | {target}))))
                ids = {r[0] for r in rows}
                self.found |= target in ids
                self.refs.update(ids)
                self.counts['histories'] += len(ids)
                if self.write:
                    db.executemany("UPDATE histories SET content='{}',source_ids='[]',event_type='withdrawn' "
                                   "WHERE subject_id=? AND id=?", ((subject, key) for key in ids))
            if ledger is not None:
                context = ledger.get('context', {})
                if _references(context, self.refs):
                    # A rewritten current scene cannot reliably be split into sentences by provenance.
                    ledger['context'] = {k: context[k] for k in ('version','last_applied_sequence') if k in context}
                    self.counts['expired_contexts'] += 1
                if self.write:
                    db.execute('UPDATE experience_ledger SET payload=? WHERE subject_id=?',
                               (json.dumps(ledger, ensure_ascii=False), subject))

    def reflection(self):
        subject = self.subject
        if self.kind == 'insight':
            self.refs.add('insight:' + self.target)
        with self.db('reflection_memory.sqlite3') as db:
            if db is None:
                return
            # Close the transitive source chain before clearing pressure samples.
            links = []
            for table in ('insights', 'pressure'):
                if has(db, table):
                    links.extend((table, ident, json.loads(raw).get('source_ids', ())) for ident, raw in
                                 db.execute(f'SELECT id,payload FROM {table} WHERE subject=?', (subject,)))
            while True:
                before = len(self.refs)
                for _, ident, refs in links:
                    if ident in self.refs or _references(refs, self.refs):
                        self.refs.update((ident, 'insight:' + ident))
                if len(self.refs) == before:
                    break
            for table, ident, _ in links:
                if ident in self.refs:
                    self.found |= self.kind == 'insight' and ident == self.target
                    self.counts[table] += 1
                    if self.write:
                        db.execute(f'DELETE FROM {table} WHERE subject=? AND id=?', (subject, ident))
            if has(db, 'standards'):
                # A later version consumes the previous text. Never fall back to a stale revision.
                rows = db.execute('SELECT id,evidence,snapshot FROM standards WHERE subject=? ORDER BY id', (subject,))
                invalid = False
                for ident, evidence, snapshot in rows.fetchall():
                    invalid = invalid or _references(json.loads(evidence), self.refs) or _references(json.loads(snapshot), self.refs)
                    if invalid:
                        self.counts['standards'] += 1
                        if self.write:
                            db.execute("UPDATE standards SET text='',evidence=?,snapshot='[]' WHERE id=? AND subject=?",
                                       (json.dumps({'withdrawn': True}), ident, subject))
            if has(db, 'experience_versions'):
                affected_owners = set()
                rows = db.execute('SELECT scope,scope_key,entry_id,version,content,record,disposition '
                                  'FROM experience_versions WHERE subject=?', (subject,))
                for scope, owner, ident, version, text, raw, disposition in rows.fetchall():
                    if ident not in self.refs and not _references(json.loads(raw).get('source_refs', []), self.refs):
                        continue
                    self.found |= self.kind == 'experience' and ident == self.target
                    self.counts['experience_versions'] += 1
                    affected_owners.add((scope, owner))
                    if self.write:
                        if disposition == 'active':
                            db.execute('DELETE FROM situation_experiences WHERE subject=? AND scope=? AND scope_key=? '
                                       'AND content=?', (subject, scope, owner, text))
                        db.execute("UPDATE experience_versions SET content='',disposition='withdrawn',record='{}' "
                                   "WHERE subject=? AND scope=? AND scope_key=? AND entry_id=? AND version=?",
                                   (subject, scope, owner, ident, version))
                if affected_owners and has(db, 'experience_views'):
                    for scope, owner in affected_owners:
                        count = db.execute(
                            'SELECT count(*) FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
                            (subject, scope, owner),
                        ).fetchone()[0]
                        if count:
                            self.counts['experience_views'] += count
                            if self.write:
                                db.execute(
                                    'DELETE FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
                                    (subject, scope, owner),
                                )
                if has(db, 'experience_retired'):
                    retired_rows = db.execute(
                        'SELECT scope,scope_key,reason FROM experience_retired WHERE subject=?',
                        (subject,),
                    ).fetchall()
                    for scope, owner, reason in retired_rows:
                        if (scope, owner) in affected_owners or _references(reason, self.refs):
                            self.counts['experience_retired'] += 1
                            if self.write:
                                db.execute(
                                    "UPDATE experience_retired SET reason='' "
                                    "WHERE subject=? AND scope=? AND scope_key=?",
                                    (subject, scope, owner),
                                )
            # Review decisions can quote prior and replacement content. Keep the
            # source cursors even when a withdrawn decision must be redacted.
            for table in ('person_review_receipts', 'experience_batches'):
                if not has(db, table):
                    continue
                rows = db.execute(f'SELECT rowid,decisions FROM {table} WHERE subject=?', (subject,))
                for number, raw in rows.fetchall():
                    decisions = json.loads(raw)
                    kept = [op for op in decisions if not _references(op, self.refs)]
                    if len(kept) != len(decisions):
                        self.counts[table] += len(decisions) - len(kept)
                        if self.write:
                            db.execute(f'UPDATE {table} SET decisions=? WHERE rowid=? AND subject=?',
                                       (json.dumps(kept, ensure_ascii=False), number, subject))
            self.quarantine_jobs(db)

    def ratings_and_diagnostics(self):
        from .diagnostics import _OWNED, _WINDOW
        if self.level == 'derived':
            with self.db('evidence.sqlite3') as db:
                if has(db, 'capability_refs'):
                    ids = db.execute('SELECT DISTINCT record FROM capability_refs WHERE subject=? '
                                     'AND ref IN (SELECT value FROM json_each(?))',
                                     (self.subject, json.dumps(sorted(self.refs)))).fetchall()
                    self.counts['capabilities'] += len(ids)
                    if self.write:
                        db.executemany('DELETE FROM capability_refs WHERE subject=? AND record=?',
                                       ((self.subject, row[0]) for row in ids))
                        db.executemany('DELETE FROM capability_receipts WHERE id=?1 AND NOT EXISTS '
                                       '(SELECT 1 FROM capability_refs WHERE record=?1)', ids)
        reports = checked_path(self.root, 'effectiveness_reports.jsonl')
        suggestions = checked_path(self.root, 'tuning_suggestions.jsonl')
        if self.write:
            # Remove dependents first so a restarted plan can still trace them.
            self._rewrite_records(suggestions)
            self._rewrite_records(reports)
        with self.db('memory_ratings.archive.sqlite3') as db:
            if has(db, 'ratings'):
                rows = db.execute('SELECT activity_id,payload FROM ratings WHERE subject_id=?', (self.subject,))
                affected = [key for key, raw in rows if key in self.refs or key in self.rating_activities
                            or _references(json.loads(raw), self.refs)]
                self.rating_activities.update(affected)
                self.counts['rating_archive'] += len(affected)
                if self.write:
                    db.executemany('DELETE FROM ratings WHERE subject_id=? AND activity_id=?',
                                   ((self.subject, key) for key in affected))
        for name in ('memory_ratings.jsonl', 'step_inputs.jsonl', 'recall_traces.jsonl'):
            self._rewrite_records(checked_path(self.root, name))
        if not self.write:
            self._rewrite_records(reports)
            self._rewrite_records(suggestions)
        diagnostics = checked_path(self.root, 'diagnostics')
        if diagnostics.is_dir():
            for run in diagnostics.iterdir():
                if not re.fullmatch('[0-9a-f]{32}', run.name):
                    continue
                folder = checked_path(diagnostics, run.name)
                if folder.is_dir():
                    for path in folder.iterdir():
                        if path.name in _OWNED or _WINDOW.fullmatch(path.name):
                            self._rewrite_records(checked_path(folder, path.name))

    def _affected_record(self, path, row):
        if not isinstance(row, dict) or row.get('subject_id') != self.subject:
            return False
        affected = _references(row, self.refs)
        if path.name == 'memory_ratings.jsonl':
            activity = row.get('activity_id')
            if activity and (affected or activity in self.rating_activities):
                self.rating_activities.add(activity)
                return True
        if path.name in ('effectiveness_reports.jsonl', 'tuning_suggestions.jsonl'):
            affected |= _references(row, self.rating_activities)
            if path.name == 'effectiveness_reports.jsonl':
                if affected and row.get('report_id'):
                    self.rating_reports.add(row['report_id'])
            else:
                # Hit examples alone need not include the withdrawn denominator.
                affected |= row.get('report_id') in self.rating_reports
        return affected

    def _rewrite_records(self, path):
        if not path.is_file():
            return
        if self.write and path not in self.files_to_filter:
            return
        # Stream historical logs, never buffer the whole archive or rely on line numbers.
        removed = 0
        temp = None
        try:
            with path.open('rb') as source:
                if self.write:
                    temp = NamedTemporaryFile('wb', dir=path.parent, delete=False)
                for line in source:
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeError):
                        self.pending.add('unreadable_diagnostic_rows')
                        row = None
                    if self._affected_record(path, row):
                        removed += 1
                    elif temp:
                        temp.write(line)
            if removed:
                self.files_to_filter.add(path)
                self.counts['diagnostic_or_rating_rows'] += removed
                if temp:
                    temp.flush()
                    os.fsync(temp.fileno())
                    temp.close()
                    Path(temp.name).replace(path)
        finally:
            if temp:
                temp.close()
                Path(temp.name).unlink(missing_ok=True)

    def quarantine_jobs(self, db):
        # Exact source IDs only. Keep coverage watermarks and source ownership:
        # erasing them could enqueue the same old work again.
        subject = self.subject
        targets = (
            ('recall_working_items', ('event_id', 'payload')),
            ('feedback', ('event_id',)),
            ('observations', ('payload', 'outcome', 'proposals', 'details', 'inquiry', 'evaluation')),
            ('inner_signals', ('request',)),
            ('inner_legacy_work', ('request',)),
            ('thought_jobs', ('payload',)),
            ('inner_runs', ('input', 'frozen')),
        )
        jobs = set()
        for table, columns in targets:
            if not has(db, table):
                continue
            existing = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
            fields = [name for name in columns if name in existing]
            if not fields:
                continue
            for row in db.execute(f"SELECT rowid,{','.join(fields)} FROM {table} WHERE subject=?", (subject,)).fetchall():
                if not any(_references(raw if field == 'event_id' else json.loads(raw), self.refs)
                           for field, raw in zip(fields, row[1:]) if raw):
                    continue
                self.counts[table] += 1
                if table in ('inner_runs', 'thought_jobs'):
                    jobs.add(row[0])
                    continue
                if self.write:
                    if table == 'observations' and has(db, 'inner_rating_exports'):
                        db.execute('DELETE FROM inner_rating_exports WHERE subject=? AND observation=?', (subject, row[0]))
                    db.execute(f'DELETE FROM {table} WHERE subject=? AND rowid=?', (subject, row[0]))
        if self.write:
            for ident in jobs:
                if has(db, 'thought_jobs'):
                    db.execute("UPDATE thought_jobs SET done=1,payload='{}',theme='' WHERE subject=? AND id=?",
                               (subject, ident))
                if has(db, 'inner_runs'):
                    db.execute("UPDATE inner_runs SET state='withdrawn',input=NULL,frozen=NULL,token=NULL,lease_until=NULL "
                               "WHERE subject=? AND job_id=?", (subject, ident))
