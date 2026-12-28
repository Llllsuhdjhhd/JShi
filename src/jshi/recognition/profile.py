from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence
from uuid import uuid4
from .spoken_names import SCHEMA as SPOKEN_NAME_SCHEMA


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_object_id() -> str:
    return f"OBJ-{uuid4().hex}"


@dataclass(frozen=True)
class CarrierEntry:
    """识别载体条目（占位）：只存引用或标识，不存原始生物数据。"""

    kind: str  # voiceprint | face | device | account | session
    value: str  # 特征引用 / 设备标识 / 账号 id
    source: str = ""


@dataclass(frozen=True)
class ObjectProfile:
    """对话对象档案：身份本体 + 确认状态（不存单次置信度）。"""

    object_id: str
    label: str
    aliases: tuple[str, ...] = ()
    carriers: tuple[CarrierEntry, ...] = ()
    channel: str | None = None
    source: str = ""
    status: str = "provisional"  # provisional | confirmed | rejected
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)


class ObjectProfileRepository:
    """SQLite 对象档案仓库（与 subject.sqlite3 同库），接口可替换。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                SPOKEN_NAME_SCHEMA + """
                CREATE TABLE IF NOT EXISTS object_profiles (
                    object_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    aliases TEXT NOT NULL,
                    carriers TEXT NOT NULL,
                    channel TEXT,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS object_terms (
                    object_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    source_input_id TEXT NOT NULL,
                    PRIMARY KEY (object_id, kind, text)
                );
                CREATE INDEX IF NOT EXISTS nickname_claims_by_utterance
                ON spoken_name_claims(CAST(substr(input_id,1,instr(input_id,':nickname:')-1) AS TEXT))
                WHERE basis='spoken_nickname';
                -- The offset in a nickname claim ID identifies the actual phrase,
                -- including when this utterance also supplied a different alias.
                CREATE VIEW IF NOT EXISTS reported_nickname_terms AS
                SELECT CAST(substr(c.input_id,1,instr(c.input_id,':nickname:')-1) AS TEXT) AS utterance,
                       c.person,c.certainty,c.name,coalesce(h.established,c.name) AS text,c.at
                FROM spoken_name_claims c LEFT JOIN spoken_spelling_holds h USING(subject,session,input_id)
                WHERE c.basis='spoken_nickname' AND instr(c.input_id,':nickname:')>0
                AND substr(c.original_text,CAST(substr(c.input_id,instr(c.input_id,':nickname:')+length(':nickname:')) AS INTEGER)+1,2)='大家';

                -- Earlier versions cached "大家叫我" under the first speaker. Replace
                -- only its one attributable occurrence; preserve earlier aggregate
                -- counts and material for which no unique source claim survives.
                CREATE VIEW IF NOT EXISTS object_term_evidence AS
                    SELECT t.object_id,t.kind,t.text,julianday(t.last_seen) AS seen,t.count -
                        CASE WHEN t.kind='called_by_others' AND t.source_input_id!='' AND 1=(
                            SELECT count(*) FROM reported_nickname_terms n
                            WHERE n.utterance=t.source_input_id
                            AND (t.text=n.name OR t.text=n.text)
                        ) THEN 1 ELSE 0 END AS weight
                    FROM object_terms t
                    UNION ALL
                    SELECT person,'called_by_others',text,julianday(at,'unixepoch'),1 FROM reported_nickname_terms
                    WHERE person!='' AND certainty='confirmed';
                """
            )
            prior = connection.execute("SELECT sql FROM sqlite_master WHERE name='profiles_with_spoken_names'").fetchone()
            if not prior or 'verified_spellings' not in prior[0]:
                from .spoken_names import WRITTEN_OR_SPELLED, refresh_spellings
                connection.execute('BEGIN IMMEDIATE')
                # A second initializer may have completed the migration while we waited.
                current = connection.execute("SELECT sql FROM sqlite_master WHERE name='profiles_with_spoken_names'").fetchone()
                if current and 'verified_spellings' in current[0]:
                    return
                for subject, person in connection.execute(
                        "SELECT DISTINCT subject,person FROM spoken_name_claims WHERE person!=''").fetchall():
                    refresh_spellings(connection,subject,person)
                connection.execute('DROP VIEW IF EXISTS profiles_with_spoken_names')
                authority = ','.join("'" + basis + "'" for basis in sorted(WRITTEN_OR_SPELLED))
                connection.execute(f"""CREATE VIEW profiles_with_spoken_names AS
                    SELECT p.*, (SELECT json_group_array(name) FROM (
                        SELECT DISTINCT c.name FROM usable_spoken_names c
                        WHERE c.person=p.object_id AND c.certainty='confirmed'
                        AND c.name!=p.label ORDER BY c.name
                    )) AS spoken_aliases, (SELECT json_group_array(name) FROM (
                        SELECT DISTINCT c.name FROM usable_spoken_names c WHERE c.person=p.object_id
                        AND c.certainty='confirmed' AND c.basis IN ({authority}) ORDER BY c.at DESC
                    )) AS verified_spellings FROM object_profiles p""")

    def create(self, profile: ObjectProfile, *, transaction: sqlite3.Connection | None = None) -> ObjectProfile:
        from jshi.simplified import simplify_text
        profile = replace(profile, label=simplify_text(profile.label),
                          aliases=tuple(simplify_text(x) for x in profile.aliases))
        # Only share a caller's transaction when both stores use this exact
        # file. Never let the inner repository commit the caller's transaction.
        shared = False
        if transaction is not None:
            path = transaction.execute("pragma database_list").fetchone()[2]
            shared = bool(path and self.path.samefile(path))
        with (nullcontext(transaction) if shared else self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO object_profiles
                (object_id, label, aliases, carriers, channel, source, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.object_id,
                    profile.label,
                    json.dumps(list(profile.aliases), ensure_ascii=False),
                    _dump_carriers(profile.carriers),
                    profile.channel,
                    profile.source,
                    profile.status,
                    profile.created_at.isoformat(),
                    profile.updated_at.isoformat(),
                ),
            )
            from .spoken_names import refresh_person_spellings
            refresh_person_spellings(connection, profile.object_id)
        return profile

    def get(self, object_id: str) -> ObjectProfile | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM profiles_with_spoken_names WHERE object_id = ?", (object_id,)
            ).fetchone()
        return _profile(row) if row else None

    def find_by_names(self, name: str) -> tuple[ObjectProfile, ...]:
        """按 label 或别名精确匹配（忽略大小写），返回候选集（重名合法）。"""
        key = name.strip().casefold()
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM profiles_with_spoken_names").fetchall()
        hits: list[ObjectProfile] = []
        for row in rows:
            profile = _profile(row)
            if profile.label.casefold() == key:
                hits.append(profile)
                continue
            if any(alias.casefold() == key for alias in profile.aliases):
                hits.append(profile)
        return tuple(hits)

    def find_by_carrier(self, kind: str, value: str) -> ObjectProfile | None:
        """按识别载体引用匹配；载体引用唯一，多个匹配视为数据错误。"""
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM profiles_with_spoken_names").fetchall()
        hits = [
            _profile(row)
            for row in rows
            if any(
                carrier.kind == kind and carrier.value == value
                for carrier in _profile(row).carriers
            )
        ]
        if len(hits) > 1:
            raise ValueError(
                f"carrier collision: {kind}:{value} maps to multiple objects"
            )
        return hits[0] if hits else None

    def find_by_channel(self, channel: str) -> ObjectProfile | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM profiles_with_spoken_names WHERE channel = ?", (channel,)
            ).fetchone()
        return _profile(row) if row else None

    def update_status(self, object_id: str, status: str) -> ObjectProfile:
        current = self.get(object_id)
        if current is None:
            raise KeyError(object_id)
        updated = replace(current, status=status, updated_at=utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE object_profiles
                SET status = ?, updated_at = ?
                WHERE object_id = ?
                """,
                (status, updated.updated_at.isoformat(), object_id),
            )
        return updated

    def rename(self, object_id: str, name: str, *, expected_label: str | None = None, keep_alias: bool = False,
               spelling_subject: str = '') -> ObjectProfile:
        """Change a label in place; references, voiceprints and memories keep their id."""
        name = name.strip()
        from jshi.simplified import simplify_text
        name = simplify_text(name)
        if not name or len(name) > 40 or any(ord(c) < 32 for c in name):
            raise ValueError('姓名须为 1–40 个可显示字符')
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM object_profiles WHERE object_id = ?', (object_id,)).fetchone()
            if row is None:
                raise KeyError(object_id)
            current = _profile(row)
            displayed = connection.execute('SELECT * FROM profiles_with_spoken_names WHERE object_id=?',(object_id,)).fetchone()
            if expected_label is not None and _profile(displayed).label != expected_label:
                raise ValueError('姓名已变更，请刷新后再修改')
            aliases = current.aliases
            if keep_alias and current.label not in aliases:
                aliases = (*aliases, current.label)
            updated = replace(current, label=name, aliases=aliases, updated_at=utc_now())
            connection.execute('UPDATE object_profiles SET label = ?, aliases = ?, updated_at = ? WHERE object_id = ?',
                (name, json.dumps(list(aliases), ensure_ascii=False), updated.updated_at.isoformat(), object_id))
            if spelling_subject:
                connection.execute('INSERT INTO spoken_name_claims '
                    '(subject,session,input_id,name,original_text,basis,person,certainty,at) VALUES(?,?,?,?,?,?,?,?,?)',
                    (spelling_subject,'profile-editor',uuid4().hex,name,name,'manual_rename',object_id,'confirmed',
                     updated.updated_at.timestamp()))
            from .spoken_names import refresh_person_spellings
            refresh_person_spellings(connection, object_id)
        return updated

    def add_carrier(self, object_id: str, carrier: CarrierEntry) -> ObjectProfile:
        # One transaction prevents associating a voice reference with two people.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT * FROM object_profiles").fetchall()
            profiles = tuple(_profile(row) for row in rows)
            current = next((p for p in profiles if p.object_id == object_id), None)
            if current is None:
                raise KeyError(object_id)
            for p in profiles:
                if p.object_id != object_id and any(c.kind == carrier.kind and c.value == carrier.value for c in p.carriers):
                    raise ValueError("carrier already belongs to another object")
            carriers = tuple(c for c in current.carriers if not (c.kind == carrier.kind and c.value == carrier.value)) + (carrier,)
            updated = replace(current, carriers=carriers, updated_at=utc_now())
            connection.execute("UPDATE object_profiles SET carriers = ?, updated_at = ? WHERE object_id = ?",
                               (_dump_carriers(carriers), updated.updated_at.isoformat(), object_id))
        return updated

    def add_alias(self, object_id: str, name: str) -> ObjectProfile:
        """Add an explicit name to this person; a name collision never merges ids."""
        name = name.strip()
        if not name or len(name) > 40 or any(ord(c) < 32 for c in name):
            raise ValueError("别名须为1–40个可显示字符")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM object_profiles WHERE object_id = ?", (object_id,)).fetchone()
            if row is None:
                raise KeyError(object_id)
            current = _profile(row)
            if name == current.label or name in current.aliases:
                return current
            updated = replace(current, aliases=(*current.aliases, name), updated_at=utc_now())
            connection.execute("UPDATE object_profiles SET aliases = ?, updated_at = ? WHERE object_id = ?",
                               (json.dumps(list(updated.aliases), ensure_ascii=False), updated.updated_at.isoformat(), object_id))
            from .spoken_names import refresh_person_spellings
            refresh_person_spellings(connection, object_id)
        return updated

    def note_term(self, object_id: str, kind: str, text: str, source_input_id: str = "") -> None:
        """记下一个人怎么称呼匠石，或别人怎么称呼他。原文必须已经出现在发言里。"""
        text = (text or "").strip()
        if not object_id or not text or kind not in {"calls_subject", "called_by_others"}:
            return
        now = utc_now().isoformat()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT count FROM object_terms WHERE object_id = ? AND kind = ? AND text = ?",
                (object_id, kind, text),
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO object_terms
                    (object_id, kind, text, count, first_seen, last_seen, source_input_id)
                    VALUES (?, ?, ?, 1, ?, ?, ?)
                    """,
                    (object_id, kind, text, now, now, source_input_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE object_terms
                    SET count = ?, last_seen = ?, source_input_id = ?
                    WHERE object_id = ? AND kind = ? AND text = ?
                    """,
                    (int(row["count"]) + 1, now, source_input_id, object_id, kind, text),
                )

    def terms_of(self, object_id: str, kind: str, limit: int = 5) -> tuple[str, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT text FROM object_term_evidence
                WHERE object_id = ? AND kind = ?
                GROUP BY text HAVING sum(weight)>0
                ORDER BY sum(weight) DESC, max(seen) DESC, text LIMIT ?
                """,
                (object_id, kind, limit),
            ).fetchall()
        return tuple(row["text"] for row in rows)

    def all_terms(self, kind: str) -> tuple[str, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT text FROM object_term_evidence WHERE kind=? GROUP BY text HAVING sum(weight)>0 ORDER BY text",
                (kind,),
            ).fetchall()
        return tuple(row["text"] for row in rows)

    def address_line(self, object_id: str, *, exclude_spellings=()) -> str:
        """人物肖像里的一行：这个人还有哪些名字，以及他怎么称呼匠石。"""
        profile = self.get(object_id)
        if profile is None:
            return ""
        other_terms = self.terms_of(object_id, "called_by_others")
        if exclude_spellings:
            profile = replace(profile, aliases=tuple(n for n in profile.aliases if n not in exclude_spellings))
            other_terms = tuple(term for term in other_terms if term not in exclude_spellings)
        return self._address_line(profile, self.terms_of(object_id, "calls_subject"), other_terms)

    def name_material(self, object_ids):
        """Read one fresh name snapshot for a voice batch, without per-person connections."""
        from contextlib import closing
        ids = tuple(dict.fromkeys(object_ids))
        if not ids:
            return {}
        placeholders = ','.join('?' for _ in ids)
        with closing(self._connect()) as connection, connection:
            connection.execute('BEGIN')
            profiles = {r['object_id']: _profile(r) for r in connection.execute(
                f'SELECT * FROM profiles_with_spoken_names WHERE object_id IN ({placeholders})', ids)}
            terms = {}
            for row in connection.execute(
                    f'SELECT object_id,kind,text FROM object_term_evidence WHERE object_id IN ({placeholders}) '
                    'GROUP BY object_id,kind,text HAVING sum(weight)>0 '
                    'ORDER BY sum(weight) DESC,max(seen) DESC,text', ids):
                values = terms.setdefault((row['object_id'], row['kind']), [])
                if len(values) < 5:
                    values.append(row['text'])
        return {oid: (profile, self._address_line(profile, terms.get((oid, 'calls_subject'), ()),
                                                 terms.get((oid, 'called_by_others'), ())))
                for oid, profile in profiles.items()}

    @staticmethod
    def _address_line(profile, terms, other_terms):
        parts: list[str] = [f"人物：{profile.label}"]
        if profile.aliases:
            parts.append(f"{profile.label}，又名{'、'.join(profile.aliases)}")
        if terms:
            parts.append("常称匠石为" + "、".join(f"「{item}」" for item in terms))
        if other_terms:
            from .name_sound import similar_spoken_name
            names = (profile.label, *profile.aliases)
            other_terms = dict.fromkeys(term if term in names else
                next((name for name in names if similar_spoken_name(name,term)),term) for term in other_terms)
            parts.append("别人称此人为" + "、".join(f"「{item}」" for item in other_terms))
        return "称呼：" + "；".join(parts) if parts else ""

    def list(self) -> Sequence[ObjectProfile]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM profiles_with_spoken_names ORDER BY created_at"
            ).fetchall()
        return tuple(_profile(row) for row in rows)


def _profile(row: sqlite3.Row) -> ObjectProfile:
    label = row["label"]
    aliases = json.loads(row["aliases"])
    if "spoken_aliases" in row.keys():
        aliases.extend(json.loads(row["spoken_aliases"]))
    if 'verified_spellings' in row.keys():
        from .name_sound import similar_spoken_name
        verified = json.loads(row['verified_spellings'])
        if verified:
            label = next((name for name in verified if similar_spoken_name(label,name)),label)
            aliases = [name for name in aliases if name!=label and
                       (name in verified or not any(similar_spoken_name(name,known) for known in verified))]
    return ObjectProfile(
        object_id=row["object_id"],
        label=label,
        aliases=tuple(dict.fromkeys(aliases)),
        carriers=_load_carriers(row["carriers"]),
        channel=row["channel"],
        source=row["source"],
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _dump_carriers(carriers: Sequence[CarrierEntry]) -> str:
    return json.dumps(
        [
            {"kind": carrier.kind, "value": carrier.value, "source": carrier.source}
            for carrier in carriers
        ],
        ensure_ascii=False,
    )


def _load_carriers(raw: str) -> tuple[CarrierEntry, ...]:
    return tuple(
        CarrierEntry(
            kind=item["kind"],
            value=item["value"],
            source=item.get("source", ""),
        )
        for item in json.loads(raw)
    )
