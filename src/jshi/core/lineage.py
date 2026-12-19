"""Read-only provenance review of explicit history IDs. No text, date or name matching."""
import json
from pathlib import Path
import re

from .data_space import MANIFEST, PURPOSES, check_tree, _read
from .diagnostics import _read_manifest
from .withdrawal import WithdrawalPolicy
from .withdrawal_records import database, has


def _purpose(root, manifest, history):
    space, run, purpose = (history.get(key) for key in ('space_id', 'run_id', 'run_purpose'))
    if not manifest or not re.fullmatch('[0-9a-f]{32}', run or '') or purpose not in PURPOSES:
        return 'unknown'
    entry = _read_manifest(root, root / 'runs' / run / 'run_manifest.json')
    if not space or any(entry.get(k) != history[k] for k in ('space_id','run_id','run_purpose','subject_id')):
        return 'unknown'
    if manifest.get('source_space_id') == space:
        return 'inherited'
    if (space != manifest.get('space_id') or purpose != manifest.get('run_purpose')
            or Path(manifest['root']) != root):
        return 'unknown'
    return purpose


def review_sources(root, subject, *, records):
    """Resolve explicit input → segment → stored marks and flag shared evidence for review."""
    root = Path(root).resolve(strict=True)
    check_tree(root)
    manifest = _read(root) if (root / MANIFEST).is_file() else {}
    if not subject or (manifest.get('subject_id') and manifest['subject_id'] != subject):
        raise ValueError('主体与档案不符')
    policy = WithdrawalPolicy(root)
    if not records or len(records) > 500 or not all(isinstance(i, str) and i for i in records):
        raise ValueError('每次请指定 1 至 500 条记录编号')
    results = {ident:dict(record_id=ident,purpose='unknown',found=False,segments=[],memory_events=[])
               for ident in records}
    linked = {}
    with database(root, False, 'subject.sqlite3') as db:
        if not has(db, 'histories'):
            raise ValueError('未找到历史表')
        cols = {r[1] for r in db.execute('PRAGMA table_info(histories)')}
        fields = ','.join(sorted(cols & {'id','subject_id','event_type','space_id','run_id','run_purpose'}))
        for row in db.execute(f"""SELECT {fields} FROM histories WHERE subject_id=?
                AND id IN (SELECT value FROM json_each(?))""", (subject,json.dumps(records))):
            if row['event_type']=='withdrawn' or policy.intersects(subject,[row['id']]):
                continue
            results[row['id']].update(found=True, purpose=_purpose(root, manifest, dict(row)))
        if has(db, 'experience_segments'):
            for key, raw in db.execute("""SELECT segment_id,json_extract(payload,'$.source_ids')
                    FROM experience_segments WHERE subject_id=?
                    AND coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0
                    ORDER BY sequence""", (subject,)):
                refs = json.loads(raw or '[]')
                if policy.intersects(subject, [key,*refs]):
                    continue
                for ident in set(refs).intersection(results):
                    if results[ident]['found']:
                        results[ident]['segments'].append(dict(segment_id=key, multiple_sources=len(set(refs))>1))
                        linked.setdefault(key, set()).add(ident)
        if linked and has(db, 'experience_ingest'):
            for (raw,) in db.execute("""SELECT json_extract(payload,'$.stored_marks') FROM experience_ingest
                                       WHERE subject_id=? ORDER BY position""", (subject,)):
                marks = json.loads(raw or '{}')
                for segment in linked.keys() & marks.keys():
                    values = marks[segment]
                    for event in [values] if isinstance(values,str) else values:
                        if not event or policy.intersects(subject,[event]):
                            continue
                        for ident in linked[segment]:
                            events = results[ident]['memory_events']
                            if event not in events:
                                events.append(event)
    return dict(scope='local_explicit_references', records=list(results.values()),
                note='限已落盘的直接引用。多来源需逐条复核，缺少回执不能证明未被使用。')
