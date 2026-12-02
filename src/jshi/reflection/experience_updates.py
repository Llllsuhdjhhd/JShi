"""Apply a scoped review to the current projection and keep its earlier versions."""
import json
from uuid import uuid4

from jshi.skill.base import SkillError


SCHEMA = """
CREATE TABLE IF NOT EXISTS experience_batches (
    subject TEXT, scope TEXT, scope_key TEXT, revision INTEGER, previous INTEGER, decisions TEXT NOT NULL,
    PRIMARY KEY(subject,scope,scope_key,revision));
CREATE TABLE IF NOT EXISTS experience_versions (
    subject TEXT, scope TEXT, scope_key TEXT, entry_id TEXT, version INTEGER, content TEXT,
    disposition TEXT, valid_from REAL, valid_until REAL, record TEXT,
    PRIMARY KEY(subject,scope,scope_key,entry_id,version));
CREATE UNIQUE INDEX IF NOT EXISTS experience_current ON experience_versions(subject,scope,scope_key,content)
    WHERE disposition='active';
CREATE TABLE IF NOT EXISTS experience_material (
    subject TEXT, scope TEXT, scope_key TEXT, field TEXT, source TEXT, first_revision INTEGER,
    PRIMARY KEY(subject,scope,scope_key,field,source));
CREATE TABLE IF NOT EXISTS experience_scan(subject TEXT PRIMARY KEY, revision INTEGER NOT NULL);
"""


def sources(refs):
    """Repeated descriptions of the same underlying material add no independent support."""
    roots = set()
    for ref in refs:
        if isinstance(ref,dict):
            roots.update(ref.get('support_roots') or ref.get('evidence') or [ref.get('source_id')])
        else:
            roots.add(ref)
    return {root for root in roots if root}


def evidence_dependencies(item):
    refs = item['source_refs']
    archived = refs and all(isinstance(r,dict) and r.get('kind')=='archived_observation' for r in refs)
    if not archived or item['scope'] != 'place' or item['person_ids']:
        return refs
    origins = {r.get('source') for r in refs}
    if 'vision_snapshot' not in origins or not origins <= {'vision_snapshot','historical_situation'}:
        return refs
    # A frame may also have been cited to identify a person. That judgement
    # is not part of a place observation independently supported by the frame.
    from jshi.situation import SPATIAL_SCOPE
    return [r if r['source']=='vision_snapshot' else dict(r,fields=[SPATIAL_SCOPE]) for r in refs
            if r['source']=='vision_snapshot' or SPATIAL_SCOPE in (r.get('fields') or ())]


def dependencies(item):
    return [(r.get('revision'),field) for r in evidence_dependencies(item)
            if isinstance(r,dict) for field in r.get('fields',())]


def load_archive(db, owner):
    rows = db.execute("""SELECT e.*,v.entry_id,v.version,v.valid_from FROM situation_experiences e
        LEFT JOIN experience_versions v ON (v.subject,v.scope,v.scope_key,v.content) =
        (e.subject,e.scope,e.scope_key,e.content) AND v.disposition='active'
        WHERE (e.subject,e.scope,e.scope_key)=(?,?,?) ORDER BY e.revision DESC,e.rowid""", owner)
    archive = {}
    for raw in rows:
        row = dict(raw)
        for k in ('source_refs','person_ids','place_ids'):
            row[k] = json.loads(row[k])
        archive[row['content']] = row
    return archive


def checkpoint(db, owner):
    return db.execute("""SELECT coalesce(max(revision),0) FROM experience_batches
        WHERE (subject,scope,scope_key)=(?,?,?)""", owner).fetchone()[0]


def version(db, owner, ident, number, item, disposition, start, end=None):
    db.execute('INSERT INTO experience_versions VALUES (?,?,?,?,?,?,?,?,?,?)',
               (*owner, ident, number, item['content'], disposition, start, end,
                json.dumps(item, ensure_ascii=False)))


def commit(store, owner, base, revision, operations):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = checkpoint(db, owner)
        if current >= revision:
            return current
        if current != base:
            raise SkillError('范围已被另一回顾更新，需要重新取材')
        archive = load_archive(db, owner)
        seen_this_batch = set()
        for change in operations:
            op = change['op']
            content, refs = change['content'], change['source_refs']
            material = {(field,root) for ref in refs for field in ref['fields'] for root in sources([ref])}
            seen_this_batch.update(material)
            if op == 'skip':
                continue
            if not change.get('invalidation') and material and all(db.execute(
                    'SELECT 1 FROM experience_material WHERE (subject,scope,scope_key,field,source)=(?,?,?,?,?)',
                    (*owner,field,root)).fetchone() for field,root in material):
                change['outcome'] = 'already_processed'
                continue
            old = archive.get(change['target'] or content)
            if old and old['revision'] > revision:
                change['outcome'] = 'already_has_later_version'
                continue
            if change['target'] and (not old or old['version'] != change['expected_version']
                                     or old['revision'] != change['expected_revision']):
                raise SkillError('旧经验版本已改变')
            if op == 'add' and not old:
                # A new activity ID or paraphrase of the same field is not new evidence.
                fields = {f for r in refs for f in r['fields']}
                if any(sources(refs) <= sources([r for r in prior['source_refs']
                           if isinstance(r,dict) and fields.intersection(r.get('fields',()))])
                       for prior in archive.values()):
                    continue
            if op == 'add' and old:
                op = 'merge'
            if old and op == 'merge':
                if not sources(refs) - sources(old['source_refs']):
                    continue
                refs = old['source_refs'] + refs
            if content in archive and old is not archive[content]:
                raise SkillError('目标正文与另一条经验冲突')
            ident = (old and old['entry_id']) or uuid4().hex
            number = (old and old['version']) or 0
            at = change['at']
            start = old['valid_from'] if old and op == 'merge' else at
            if old:
                disposition = 'superseded' if op == 'merge' else change['effect']
                end = at if disposition == 'changed' else None
                if old['entry_id']:
                    db.execute("""UPDATE experience_versions SET disposition=?,valid_until=?
                        WHERE (subject,scope,scope_key,entry_id,version)=(?,?,?,?,?)""",
                               (disposition,end,*owner,ident,number))
                else:
                    number = 1
                    version(db,owner,ident,number,old,disposition,None,end)
                db.execute('DELETE FROM situation_experiences WHERE (subject,scope,scope_key,content)=(?,?,?,?)',
                           (*owner,old['content']))
                del archive[old['content']]
            item = dict(content=content, source_refs=refs, revision=revision,
                        person_ids=change['person_ids'], place_ids=change['place_ids'])
            if op == 'merge' and old:
                for k in ('person_ids','place_ids'):
                    item[k] = sorted(set(item[k]) | set(old[k]))
            if op == 'withdraw':
                version(db,owner,ident,number+1,item,'withdrawn',at)
                continue
            version(db,owner,ident,number+1,item,'active',start)
            db.execute('INSERT INTO situation_experiences VALUES (?,?,?,?,?,?,?,?)',
                       (*owner,content,revision,*(json.dumps(item[k],ensure_ascii=False)
                           for k in ('source_refs','person_ids','place_ids'))))
            archive[content] = dict(item,entry_id=ident,version=number+1,valid_from=start)
        db.executemany('INSERT OR IGNORE INTO experience_material VALUES (?,?,?,?,?,?)',
                       ((*owner,field,root,revision) for field,root in seen_this_batch))
        db.execute('INSERT INTO experience_batches VALUES (?,?,?,?,?,?)',
                   (*owner, revision, base, json.dumps(operations, ensure_ascii=False)))
    return revision
