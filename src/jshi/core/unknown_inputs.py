"""Original utterances and their input-scoped attribution evidence."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3


class UnknownInputs:
    def __init__(self, path: Path, max_bytes: int = 500 * 1024 * 1024, *, initialize=True, links_path=None):
        self.path, self.max_bytes = path, max_bytes
        self.links_path = links_path or path.with_name('subject.sqlite3')
        self.read_only = not initialize
        if not initialize:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS inputs (input_id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, text TEXT NOT NULL, session_id TEXT NOT NULL, start_ms INTEGER, end_ms INTEGER, manual_object_id TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS manual_person ON inputs(manual_object_id)")

    def connect(self):
        if self.read_only:
            return sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
        return sqlite3.connect(self.path, timeout=10)

    def append(self, input_id, actor_id, text, session_id, start_ms, end_ms):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM inputs WHERE input_id=?", (input_id,)).fetchone():
                return True
            size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            if size + len(text.encode('utf-8')) + 8192 > self.max_bytes:
                return False
            db.execute("INSERT INTO inputs VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (input_id, actor_id, text, session_id, start_ms, end_ms))
            return True

    def bind(self, input_ids, object_id):
        with self.connect() as db:
            db.executemany("UPDATE inputs SET manual_object_id=? WHERE input_id=?", ((object_id, iid) for iid in input_ids))

    def read(self, input_id):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM inputs WHERE input_id=?", (input_id,)).fetchone()
            return dict(row) if row else None

    def bound_inputs(self, input_ids):
        """An existing ownership decision has priority over automatic retrospective linking."""
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            rows = db.execute("""SELECT input_id FROM inputs WHERE manual_object_id IS NOT NULL
                AND input_id IN (SELECT value FROM json_each(?))""", (json.dumps(list(input_ids)),))
            return {iid for iid, in rows}

    def _binding_sources(self, object_id, input_ids):
        """The legacy binding column stores the owner. The link ledger records how it was chosen."""
        if not input_ids or not self.links_path.is_file():
            return {}
        with closing(sqlite3.connect(self.links_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                   "AND name IN ('person_links','person_link_facts')")}
            if 'person_links' not in tables:
                return {}
            # Earlier ledgers contain the triggering cluster, without per-utterance confirmation.
            facts = 'LEFT JOIN person_link_facts f ON f.link=l.id' if 'person_link_facts' in tables else ''
            own_proof = ("""EXISTS (SELECT 1 FROM json_each(f.payload,'$.verified_voice_evidence.utterances') proof
                              WHERE proof.key=i.value)""" if facts else '0')
            marks = ','.join('?' for _ in input_ids)
            records = db.execute(f"""SELECT i.value, l.basis, {own_proof}
                FROM person_links l JOIN json_each(l.inputs) i {facts}
                WHERE l.target=? AND l.active=1 AND i.value IN ({marks})
                ORDER BY CASE WHEN l.basis='verified_voice' THEN 0 ELSE 1 END, l.at""",
                (object_id, *input_ids))
            return {iid: ('verified_voice' if proved else 'legacy_voice') if basis=='verified_voice' else 'manual'
                    for iid, basis, proved in records}

    def for_person(self, object_id, query='', limit=6, max_chars=2000):
        """Return the same ranked utterances with the provenance of each binding."""
        import re
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute(
                "SELECT rowid AS sequence, * FROM inputs WHERE manual_object_id=? ORDER BY rowid DESC LIMIT 64",
                (object_id,))]
        terms = set(re.findall(r'[A-Za-z]{2,}|[\u4e00-\u9fff]{2}', query))
        rows.sort(key=lambda row: (sum(term in row['text'] for term in terms), row['sequence']), reverse=True)
        kept, used = [], 0
        for row in rows:
            if len(kept) >= limit or used >= max_chars:
                break
            text = row['text'][:max_chars - used]
            kept.append({**row, 'text': text, 'excerpted': text != row['text']})
            used += len(text)
        sources = self._binding_sources(object_id, [row['input_id'] for row in kept])
        return tuple({**row, 'binding_source': sources.get(row['input_id'], 'manual')} for row in kept)
