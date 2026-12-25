"""从已授权的入口、历史原段和写入回执独立抽题，不经过日常检索和评分。"""
from __future__ import annotations

from collections import defaultdict
from itertools import chain
from hashlib import sha256
import json
from pathlib import Path

from jshi.core.data_space import MANIFEST, _read
from jshi.core.lineage import _purpose
from jshi.core.params import reflection_param as param
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import checked_path, database, has
from jshi.effectiveness.opportunities import _audit
from jshi.textutil import query_terms
from .inquiry import timestamp, unpack
from .inquiry_context import frozen_input, matching_fact, parse_dialogue as parse_dialogue


def _sample(*values):
    return int.from_bytes(sha256(json.dumps(values).encode()).digest()[:8], 'big')


def _space(root):
    return _read(root) if checked_path(root, MANIFEST).is_file() else {}


def _matches(root, space, source):
    if not space:
        return not any(source.get(k) for k in ('run_id', 'space_id', 'run_purpose'))
    return _purpose(root, space, source) == space['run_purpose']


def _legacy_row(space, source):
    if not (space and space.get('run_purpose') == 'live' and space.get('legacy_origin')):
        return False
    if any(source.get(k) for k in ('run_id', 'space_id', 'run_purpose')):
        return False
    at, created = timestamp(source.get('created_at')), timestamp(space.get('created_at'))
    return bool(at and created and at <= created)


def local_origin(root, subject, origin):
    root = Path(root).resolve(strict=True)
    return _matches(root, _space(root), dict(origin, subject_id=subject))


def originals(root, subject, policy, limit=256, *, rotation=None, explicit=()):
    """仅选择对方原话。分别保留发生、入库回执时间，均不证明旧索引当时可查。"""
    if policy.quarantine_backend(subject):
        return []
    root = Path(root).resolve(strict=True)
    space = _space(root)
    rows, marks, verified = [], {}, {}
    with database(root, False, 'subject.sqlite3') as db:
        if not has(db, 'experience_segments'):
            return []
        extra = set(explicit)
        if has(db, 'experience_ingest'):
            recent = list(db.execute("""SELECT position,payload FROM experience_ingest WHERE subject_id=?
                    ORDER BY position DESC LIMIT ?""", (subject, limit)))
            # 从旧的入库回执轮换抽取小窗，按段编号回原文。即使从未命中过也有机会。
            old = ()
            if rotation is not None and recent and recent[-1][0] > 1:
                high = recent[-1][0]
                start = _sample(rotation, subject) % high
                old = db.execute("""SELECT position,payload FROM experience_ingest WHERE subject_id=?
                    AND position>=? AND position<? ORDER BY position LIMIT 8""", (subject,start,high))
            for pos, raw in chain(recent, old):
                entry = unpack(raw, {})
                for ref, ids in (entry.get('stored_marks') or {}).items():
                    ids = [ids] if isinstance(ids, str) else ids
                    if ids and all(isinstance(i, str) and i for i in ids):
                        marks.setdefault(ref, (ids, timestamp(entry.get('ingested_at'))))
                        if pos < recent[-1][0]:
                            extra.add(ref)
        segments = db.execute("""SELECT segment_id,payload FROM experience_segments WHERE subject_id=?
                ORDER BY sequence DESC LIMIT ?""", (subject, limit))
        linked = db.execute("""SELECT segment_id,payload FROM experience_segments WHERE subject_id=?
                AND segment_id IN (SELECT value FROM json_each(?))""",
                (subject, json.dumps(sorted(extra)[:64]))) if extra else ()
        seen = set()
        for ref, raw in chain(segments, linked):
            if ref in seen:
                continue
            seen.add(ref)
            e = unpack(raw, {})
            if (e.get('subject_id') != subject or e.get('segment_id') != ref or not ref
                    or e.get('output_kind') != 'external_input' or e.get('actor_kind') != 'external'
                    or (e.get('state_delta') or {}).get('withdrawn') or not timestamp(e.get('occurred_at'))
                    or not isinstance(e.get('text_raw'), str) or not e['text_raw'].strip()):
                continue
            host = tuple(e.get(k) for k in ('space_id', 'run_id', 'run_purpose'))
            if host not in verified:
                verified[host] = (
                    _matches(root, space, e)
                    or _legacy_row(space, dict(e, created_at=e.get('occurred_at')))
                )
            ids, ingested = marks.get(ref, ([], None))
            if not verified[host] or policy.intersects(subject, [e, ref, ids]):
                continue
            rows.append(dict(event_id=ref, source_ids=[*e.get('source_ids', []), *ids],
                             memory_ids=ids, ingested=ingested, occurred_at=e['occurred_at'],
                             observed=timestamp(e.get('observed_at')),
                             object_id=e.get('actor_object_id'), mentioned=e.get('mentioned_object_ids') or [],
                             query_object_role='interlocutor', content=e['text_raw'],
                             kind='external_input', validity='active'))
    return rows


_QUERY_STOPWORDS = frozenset({'检索', '查询', '调取', '查找', '此前', '之前', '记录', '片段', '材料', '交谈', '对话', '内容'})


def _corroborate_tokens(query):
    """Extract up to 6 concrete search tokens (>=2 chars) for historical segment lookup."""
    import re
    raw = [t.strip() for t in re.split(r'[\s，。；、,.;:：/！？!?（）()「」"\']+', query or '') if t.strip()]
    tokens = []
    for part in raw:
        if len(part) >= 2 and part not in _QUERY_STOPWORDS and part not in tokens:
            tokens.append(part)
    if not tokens:
        for part in re.findall(r'[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}', (query or '').lower()):
            if part not in _QUERY_STOPWORDS and part not in tokens:
                tokens.append(part)
    tokens.sort(key=len, reverse=True)
    return tokens[:6]


def corroborate(root, subject, task, query, policy, candidates):
    """独立找原段，优先展开明确的来源，再按关键词从历史原段补看同对象的相关原文。"""
    terms = query_terms(query)
    refs = {i for c in candidates for i in [c['event_id'], *c.get('source_ids', [])]}
    keyword_ids = set()
    tokens = _corroborate_tokens(query)
    if tokens:
        root_path = Path(root).resolve(strict=True)
        with database(root_path, False, 'subject.sqlite3') as db:
            if db is not None and has(db, 'experience_segments'):
                clauses = ' OR '.join("instr(coalesce(json_extract(payload,'$.text_raw'),''), ?) > 0" for _ in tokens)
                rows_kw = db.execute(
                    f"""SELECT segment_id FROM experience_segments
                        WHERE subject_id=? AND json_extract(payload,'$.output_kind')='external_input'
                          AND ({clauses})
                        ORDER BY sequence DESC LIMIT 64""",
                    (subject, *tokens),
                ).fetchall()
                keyword_ids = {r[0] for r in rows_kw if r[0]}
    speaker = task.get('object_id') or ''
    rows = []
    for e in originals(root, subject, policy, explicit=refs | keyword_ids):
        if timestamp(e['occurred_at']) >= timestamp(task['created']):
            continue
        if (e['object_id'] or '') != speaker and not (speaker and speaker in (e.get('mentioned') or ())):
            continue
        exact = not refs.isdisjoint([e['event_id'], *e['source_ids']])
        overlap = len(terms & query_terms(e['content']))
        if exact or overlap:
            rows.append(((exact, overlap), e))
    return [e for _, e in sorted(rows, key=lambda row: row[0], reverse=True)[:4]]


def _input(rows, opportunity):
    """修订只能代替自己版本的发言。不可还原的多句合并保留未知。"""
    facts = [r for r in rows if r['event_type'] == 'external_input']
    if opportunity['revision']:
        source = [r for r in rows if r['event_type'] == 'voice_asr_revision']
    else:
        source = [r for r in rows if r['event_type'] in ('voice_scene_input', 'web_text_input')]
        if not source and len(facts) == 1:
            source = facts
    if not source or (len(source) > 1 and not opportunity['revision']):
        return {}
    row = source[-1]
    fact = matching_fact(row, facts)
    entry = fact or row
    data = unpack(entry['content'], {})
    at = timestamp(entry.get('created_at'))
    text = unpack(row['content'], {}).get('text')
    if not at or not isinstance(text, str) or not text.strip():
        return {}
    return dict(input_id=row['id'], fact_id=fact['id'] if fact else '', input_text=text, created=at,
                object_id=data.get('object_id') if data.get('object_status') == 'confirmed' else '',
                origin={k:row[k] for k in ('space_id','run_id','run_purpose') if row.get(k)},
                host=row.get('run_id'))


def _receipts(db, subject, root, space, policy, limit, *, fact_id=''):
    found = defaultdict(list)
    if not has(db, 'histories'):
        return found
    sql = "SELECT * FROM histories WHERE subject_id=? AND event_type='current_state_assembled'"
    args = [subject]
    if fact_id:
        sql += """ AND sequence>(SELECT sequence FROM histories WHERE id=?)
                   AND json_valid(source_ids) AND json_extract(source_ids,'$[0]')=?"""
        args.extend([fact_id, fact_id])
    for row in db.execute(sql + " ORDER BY sequence DESC LIMIT ?", (*args,limit)):
        data, refs = unpack(row['content'], {}), unpack(row['source_ids'], [])
        if (not data.get('activity_id') or policy.intersects(subject, [row['id'], data, refs])
                or not _matches(root, space, dict(row))):
            continue
        found[dict(row).get('run_id'), data['activity_id']].append((row['id'], data, refs))
    return found


def window(root, subject, limit):
    """统一入口窗口；活动、运行和原始输入三者须同时吻合才允许连接观察。"""
    root = Path(root).resolve(strict=True)
    scope, samples = _audit(root, subject, limit)
    if not samples:
        return scope, []
    policy = WithdrawalPolicy(root)
    histories, space = {}, _space(root)
    ids = list({key for s in samples for key in s['history_ids']})
    with database(root, False, 'subject.sqlite3') as db:
        if not has(db, 'histories'):
            return scope, []
        receipts = _receipts(db, subject, root, space, policy, limit * 2)
        for row in db.execute("""SELECT * FROM histories WHERE subject_id=?
                AND id IN (SELECT value FROM json_each(?))
                AND event_type IN ('external_input','voice_scene_input','web_text_input',
                  'voice_asr_revision','response_input')""", (subject, json.dumps(ids))):
            data, refs = unpack(row['content'], {}), unpack(row['source_ids'], [])
            if not policy.intersects(subject, [row['id'], refs, data]):
                histories[row['id']] = dict(row)
    found, opportunities = {}, []
    with database(root, False, 'reflection_memory.sqlite3') as db:
        if has(db, 'observations'):
            columns = {r['name'] for r in db.execute('PRAGMA table_info(observations)')}
            if {'run_id', 'activity_id', 'details', 'outcome', 'payload'} <= columns:
                wanted = [d['recall_run_id'] for rs in receipts.values() for _, d, _ in rs if d.get('recall_run_id')]
                for row in db.execute("""SELECT * FROM observations WHERE subject=?
                        AND run_id IN (SELECT value FROM json_each(?))""", (subject, json.dumps(wanted))):
                    details = unpack(row['details'], {})
                    origin = details.get('origin') or {}
                    progress = unpack(dict(row).get('inquiry'), {})
                    if policy.intersects(subject, [row['activity_id'], row['run_id'], details, progress,
                            unpack(row['payload'], []), unpack(row['outcome'], {})]):
                        continue
                    if space and (origin.get('space_id'),origin.get('run_purpose')) != (
                            space['space_id'],space['run_purpose']):
                        continue
                    found[origin.get('run_id'),row['activity_id'],row['run_id']] = dict(row)
    for sample in samples:
        item = dict(sample, retrieval='unknown')
        opportunities.append(item)
        if sample['final_status'] == 'ambiguous':
            continue
        rows = sorted((histories[i] for i in sample['history_ids'] if i in histories), key=lambda r:r['sequence'])
        anchor = next((r for r in rows if r['sequence'] == sample['anchor_sequence']), None)
        if not anchor:
            continue
        host = anchor.get('run_id')
        rows = [r for r in rows if r.get('run_id') == host]
        item.update(_input(rows, sample))
        links = [(rid, d) for aid in sample['known_activity_ids'] for rid, d, refs in receipts[host,aid]
                 if refs and refs[0] == item.get('fact_id')]
        item['multiple_assemblies'] = len(links) > 1
        if len(links) == 1:
            rid, data = links[0]
            task = found.get((host, data['activity_id'], data.get('recall_run_id')))
            if task:
                # Exact activity, recall run and first receipt reference still identify
                # the input when an older observation omitted its input_revision.
                details = unpack(task.get('details'), {})
                if _input_id(details) not in ('', item['fact_id']):
                    task = None
                else:
                    task = dict(task, details=dict(details, input_id=item['fact_id']))
            item.update(record_id=rid, retrieval=data.get('recall_status', 'unknown'), observation=task)
            if task and task.get('object_id'):
                item['object_id'] = task['object_id']
    return scope, opportunities


def _eligible(e, item):
    speaker = item.get('object_id')
    if speaker:
        match = e['object_id'] == speaker or speaker in e['mentioned']
    else:
        match = not e['object_id']
    return bool(match and e['memory_ids'] and e['ingested']
                and {item['input_id'], item.get('fact_id')}.isdisjoint(e['source_ids'])
                and max(e['ingested'], e.get('observed') or 0, timestamp(e['occurred_at'])) < item['created'])


def target_for(item, records, seed=0):
    """按已入库原段反查后续机会；轮换无词面重叠的同伴样本，身份不明另列。"""
    speaker = item.get('object_id')
    candidates = [e for e in records if _eligible(e, item)]
    if not candidates:
        return None, 'no_eligible_memory'
    code = _sample(seed, item['input_id'])
    terms = query_terms(item['input_text'])
    if code % 2 == 0:
        return candidates[(code // 2) % len(candidates)], 'actor_time_sample' if speaker else 'unknown_actor'
    return max(candidates, key=lambda e:len(terms & query_terms(e['content']))), 'overlap_sample'


def make_task(subject, item, method, target=None, reason=''):
    key = [subject, item.get('host'), item['anchor_sequence'], item['input_id'], item['revision'], method]
    theme = 'inquiry-' + sha256(json.dumps(key).encode()).hexdigest()
    ident = item.get('fact_id') or item['input_id']
    details = dict(input_text=item['input_text'], input_revision=item['revision'], input_id=ident,
                   anchor_sequence=item['anchor_sequence'], sampling=reason, retrieval=item['retrieval'],
                   origin=item.get('origin', {}))
    owner = item.get('object_id') or ''
    return dict(subject=subject, theme=theme, method=method, created=item['created'],
                activity_id=next(iter(item['known_activity_ids']), '') if len(item['known_activity_ids']) == 1 else '',
                run_id='', status=item['retrieval'], query=item['input_text'], object_id=owner,
                scope=json.dumps([owner] if owner else []), details=details, payload='[]', target=target,
                source_ids=[*dict.fromkeys([item['input_id'], ident]),
                            *([target['event_id'], *target['source_ids']] if target else [])],
                outcome={'delivery_status': item['final_status']})


def _reverse(root, subject, policy, pending, db, rotation):
    """先轮选旧原段，再在其后的交谈里找机会。大窗口只展开一次情境，留独立对照。"""
    if not pending:
        return
    records = originals(root, subject, policy, rotation=rotation)
    # 同一批入口用固定顺序，窗口推进后换一批优先查看的旧事。
    records.sort(key=lambda e: _sample(rotation, e['event_id']))
    for target in records:
        group = [i for i in pending if _eligible(target, i)]
        if not group:
            continue
        # 大窗口第一例独立抽取。情境词只用于之后的查找，从不提供给判需求的模型。
        prior = db.execute("""SELECT payload FROM thought_jobs WHERE subject=? AND mode='inquiry'
            AND done=1 AND json_valid(payload) AND json_extract(payload,'$.target.event_id')=?
            AND json_type(payload,'$.inquiry.scenarios')='array' ORDER BY id DESC LIMIT 1""",
            (subject, target['event_id'])).fetchone()
        plan = unpack(prior[0], {}) if prior else {}
        if plan and (policy.intersects(subject, [plan]) or not local_origin(
                root, subject, plan.get('details', {}).get('origin', {}))):
            plan = {}
        hints = plan.get('inquiry', {}).get('scenarios', [])
        sample = min(group, key=lambda i: _sample(target['event_id'], i['input_id']))
        if not hints or _sample(rotation, len(group)) % 2 == 0:
            reason = 'actor_time_sample' if sample.get('object_id') else 'unknown_actor'
        else:
            phrases = [query_terms(h) for h in hints]
            def relevance(item):
                words = query_terms(item['input_text'])
                return max(len(p & words) / max(1, len(p | words)) for p in phrases)
            sample = max(group, key=relevance)
            reason = 'scenario_sample'
        task = make_task(subject, sample, 'reverse', target, reason)
        task['details'].update(later_count=len(group), expand_situations=not plan and len(group) > 4)
        if len(json.dumps(task, ensure_ascii=False)) < int(param('REFLECTION_CONTEXT_CHARS')) - 200:
            return task


def discover_task(executor, subject):
    rate = int(param('REFLECTION_SAMPLE_PERCENT'))
    if rate <= 0:
        return
    root = executor.store.path.parent
    executor.checkpoint()
    scope, items = window(root, subject, 64)
    eligible = [i for i in items if i.get('input_text') and not i.get('multiple_assemblies')]
    pending = defaultdict(list)
    with executor.store.connect() as db:
        for item in eligible:
            for method in ('forward', 'reverse'):
                if method == 'forward' and item['retrieval'] not in ('disabled','empty_query','unknown','legacy'):
                    continue
                if _sample(method, item['input_id']) % 100 >= rate:
                    continue
                task = make_task(subject, item, method)
                if len(json.dumps(task, ensure_ascii=False)) >= int(param('REFLECTION_CONTEXT_CHARS')) - 200:
                    continue
                if not db.execute("SELECT 1 FROM thought_jobs WHERE subject=? AND mode='inquiry' AND theme=?",
                                  (subject, task['theme'])).fetchone():
                    pending[method].append(item)
        executor.checkpoint()
        if not pending:
            return
        order = list(pending)
        if len(order) == 2 and sum(map(len, pending.values())) % 2:
            order.reverse()
        for method in order:
            if method == 'forward':
                task = make_task(subject, pending[method][0], method, reason='entry_sample')
            else:
                task = _reverse(root, subject, executor.store.withdrawal_policy, pending[method], db,
                                scope['sample_first_sequence'])
            if task:
                task['details'].update(window=scope['sampled'], eligible=len(eligible), sample_percent=rate,
                                       window_truncated=scope['truncated'])
                return task


def active_context(root, subject, task, details, policy):
    """只取对应组装回执确实引用、早于本次输入的同人原话。仅同场不足以证明可见。"""
    speaker, activity = task.get('object_id'), task.get('activity_id')
    cutoff = timestamp(task.get('created'))
    if not activity or not cutoff:
        return [], []
    root = Path(root).resolve(strict=True)
    host = (details.get('origin') or {}).get('run_id')
    with database(root, False, 'subject.sqlite3') as db:
        rows = _receipts(db, subject, root, _space(root), policy, 64, fact_id=_input_id(details))[host, activity]
    if len(rows) != 1:
        return [], []
    ident, receipt, refs = rows[0]
    if task.get('run_id') and receipt.get('recall_run_id') != task['run_id']:
        return [], []
    sources = [ident, *refs[:1]]
    active = set(receipt.get('segment_ids', ()))
    if not active or not speaker:
        return sources, []
    excluded = set(task.get('source_ids', ()))
    result = []
    for e in originals(root, subject, policy, explicit=active):
        if (e['event_id'] not in active or e['object_id'] != speaker
                or not excluded.isdisjoint([e['event_id'], *e['source_ids']])
                or max(timestamp(e['occurred_at']),e.get('observed') or 0) >= cutoff or len(e['content']) > 400
                or e['content'] == details.get('input_text')):
            continue
        result.append(e)
        if len(result) == 2:
            break
    return sources, list(reversed(result))


def _input_id(details):
    # Recall observations store the fact ID in input_revision. Independent tasks
    # store a revision number there and carry the source ID separately.
    revision = details.get('input_revision')
    return details.get('input_id') or (revision if isinstance(revision, str) else '')


def _withdrawn_context(db, subject, policy, ids):
    """Map denied history records to the transport keys used in shared dialogue."""
    denied = policy.refs.get(subject)
    if not denied or not ids:
        return False
    args = subject, json.dumps(sorted(denied))
    histories = {r[0] for r in db.execute("""SELECT id FROM histories WHERE subject_id=?
        AND event_type='withdrawn' AND id IN (SELECT value FROM json_each(?))""", args)}
    if not histories:
        return False
    if not has(db, 'person_provenance'):
        return True
    source_ids = set(ids)
    for key, raw in db.execute("""SELECT id,sources FROM person_provenance WHERE subject=?
            AND id IN (SELECT value FROM json_each(?))""", args):
        links = unpack(raw, [])
        if not links or not all(isinstance(i, str) for i in links) or not source_ids.isdisjoint(links):
            return True
        histories.discard(key)
    return bool(histories)


def scene_context(root, subject, task, details, policy):
    """按原始输入定位当时的前文和场景，禁止用后来相似的话或回复补空。"""
    root = Path(root).resolve(strict=True)
    ident = _input_id(details)
    revision = details.get('input_revision')
    if (task.get('subject', subject) != subject or not isinstance(ident, str)
            or not isinstance(details.get('origin') or {}, dict)
            or isinstance(revision, str) and revision and revision != ident):
        return [], dict(status='mismatch')
    if policy.intersects(subject, [ident, task.get('source_ids'), task.get('activity_id')]):
        return [], dict(status='withdrawn')
    if not ident:
        return [], dict(status='missing')
    space = _space(root)
    has_origin = 'origin' in details and details.get('origin') is not None
    origin = details.get('origin') or {}
    with database(root, False, 'subject.sqlite3') as db:
        if not has(db, 'histories'):
            return [], dict(status='missing')
        row = db.execute("SELECT * FROM histories WHERE id=?", (ident,)).fetchone()
        if not row:
            return [], dict(status='missing')
        row = dict(row)
        matched = _matches(root, space, row) or (not has_origin and _legacy_row(space, row))
        origin_ok = (not has_origin or all(
            (row.get(k) or '') == (origin.get(k) or '') for k in ('run_id', 'space_id', 'run_purpose')))
        if row['subject_id'] != subject or not matched or not origin_ok:
            return [], dict(status='mismatch')
        sources, fields = frozen_input(task, details, row, policy)
        if fields.get('dialogue') and _withdrawn_context(db, subject, policy, sources):
            fields.update(dialogue=[], dialogue_cut=True)
    if (fields['status'] != 'linked' or fields['dialogue'] or row['event_type'] != 'external_input'
            or fields['mixed_speakers'] or not task.get('activity_id')):
        return sources, fields
    # A text-only turn may have no shared conversation. Use only segments
    # referenced by the exact assembly and already observed at the input cutoff.
    refs, active = active_context(root, subject, dict(task, created=fields['input_at']), details, policy)
    sources.extend(refs)
    for event in active:
        seconds = int(fields['input_at'] - timestamp(event['occurred_at']))
        fields['dialogue'].append(dict(ago=f'{seconds}秒前', speaker='同一说话人',
                                       delivery='当时引用的较早原话', text=event['content']))
        sources.extend([event['event_id'], *event['source_ids']])
    return list(dict.fromkeys(sources)), fields
