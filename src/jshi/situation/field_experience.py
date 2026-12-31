"""Independent identity decisions, text review and portrait selection over durable per-change jobs."""

import json
import re
import sqlite3
from uuid import uuid4
from . import field_archive as archive, field_places, field_protocol as protocol, place_recall
from . import place_admission, place_evidence, place_resolution, place_segments, place_view_audit
from time import time
from datetime import datetime

from .field_journal import pack, speaker_words, statement_speaker
from .field_protocol import EXPERIENCE, checked, experience_schema

PLACE_LIMIT = 100
REVIEW_SECONDS = 600
ONLINE_REVIEW_SECONDS = 15
REVIEW_VERSIONS = 10
REVIEW_BATCH_LIMIT = 12
# Alternate across independent queues, keeping FIFO within each. The unassigned
# turn covers the oldest text job, including imports. Empty turns are borrowed.
REVIEW_TURNS = ('place', 'person', 'image', 'portrait', '')
FIELD_PERSON_CATEGORIES = frozenset({'身份与肖像', '活动与习惯', '概况'})
GENERIC_PLACE_NAMES = frozenset({
    '白墙室内空间', '白墙室内', '室内空间', '室内房间', '室内近景', '室内场所',
    '深色短发成年男性', '匿名熟悉男性', '短发男性', '男性', '女性', '人物',
})
_GENERIC_PLACE_RE = re.compile(
    r'^(?:.*(?:男性|女性|男子|女子|人物|近景|的室内|白墙室内(?:空间)?|室内空间|室内房间|室内场所|未知房间|未命名地点|所在位置待确认)|(?:带|有).{1,16}室内)$'
)


PERSON_CATEGORIES = frozenset({'人物', '人', '人物档案'})
OWNER_MARKERS = frozenset({'本句已确认发言人', '已确认发言人', '已确认人物'})
_PERSON_VISUAL_SOURCES = frozenset({'快看', '慢看', '人物', '固定场景'})
_VISUAL_APPEARANCE_RE = re.compile(
    r'取样画面|画面中|画面中央|画面偏|画面左|画面右|正视镜头|面向镜头'
    r'|身穿|穿着|穿.{0,4}(?:外套|羽绒|马甲|上衣|卫衣|毛衣|衬衫|T恤|衣服)'
    r'|连帽|拉链|戴.{0,4}眼镜|双眼|闭眼|嘴唇|短发|长发'
)


def _base_label(value):
    return re.sub(r'(?:\s*[（(][^()（）]*[)）])+$', '', (value or '').strip()).strip()


def _active_session_room(db, subject, visual):
    """Return active confirmed room in the same session when no room boundary separated it."""
    by_session = {}
    for row in visual:
        sid = row.get('session')
        cap = row.get('captured')
        if sid and cap is not None:
            by_session[sid] = max(by_session.get(sid, cap), cap)
    for sid, max_cap in by_session.items():
        visit = db.execute(
            """select v.room, v.confirmed_at from field_place_visits v
               join field_profiles p on p.subject=v.subject and p.id=v.room and p.active=1
               where v.subject=? and v.session=? and v.room is not null and v.confirmed_at<=?
               order by v.confirmed_at desc, v.last_input desc limit 1""",
            (subject, sid, max_cap),
        ).fetchone()
        if not visit:
            continue
        interrupted = db.execute(
            """select 1 from field_place_segments
               where subject=? and session=? and started>? and started<=?
                 and reason not in ('视角中断','现场自述')
               union all
               select 1 from field_place_visits
               where subject=? and session=? and confirmed_at>? and confirmed_at<=?
                 and (boundary=1 or conflict<>'')
               limit 1""",
            (subject, sid, visit['confirmed_at'], max_cap, subject, sid, visit['confirmed_at'], max_cap),
        ).fetchone()
        if not interrupted:
            return visit['room']
    return None


def is_generic_or_person_place(name, category=''):
    cleaned = _base_label(name)
    return (_base_label(category) in PERSON_CATEGORIES or not cleaned
            or cleaned in OWNER_MARKERS or cleaned in GENERIC_PLACE_NAMES
            or cleaned in {'白墙空间', '白色墙面室内'} or bool(_GENERIC_PLACE_RE.fullmatch(cleaned)))


def profile_warnings(db):
    """Report suspect rows only. A descriptive label alone cannot establish a duplicate."""
    for row in db.execute('select id,kind,name,category from field_profiles where active=1 order by id'):
        if row['kind'] == 'person' and row['name'].strip() in OWNER_MARKERS:
            reason = '人物称呼为程序占位语'
        elif row['kind'] == 'place' and _base_label(row['category']) in PERSON_CATEGORIES:
            reason = '地点使用人物类别'
        elif row['kind'] == 'place' and row['name'] and is_generic_or_person_place(row['name']):
            reason = '描述性地点，需核对实际范围'
        else:
            continue
        yield {'档案': row['id'], '名称': row['name'], '待核原因': reason}


def due(db, now, *, online=False):
    return archive.due(db) or db.execute(
        """select v.subject,min(v.created) as first,count(*) as n
        from field_versions v left join field_review_cursor c on c.subject=v.subject
        where v.version>coalesce(c.version,0) group by v.subject
        having count(*)>=? or min(v.created)<=? order by first limit 1""",
        (REVIEW_VERSIONS, now - (ONLINE_REVIEW_SECONDS if online else REVIEW_SECONDS)),
    ).fetchone()


def active_profiles(db, subject):
    flags = place_view_audit.profile_flags(db, subject)
    return [
        dict(r)
        for r in db.execute(
            '''select p.*,
        (select count(*) from field_experiences e where e.profile=p.id and e.active=1) as entries,
        exists(select 1 from field_profiles child where child.parent=p.id and child.active=1) as has_children,
        (select max(i.captured) from field_experiences e join field_inputs i on i.id in
        (select value from json_each(e.basis)) where e.profile=p.id) as seen
        from field_profiles p where subject=? and active=1 order by id''',
            (subject,),
        )
        if r['kind'] != 'place' or not flags.get(r['id'])
    ]


def profile_entries(db, profile):
    owner = db.execute('select subject,kind from field_profiles where id=?', (profile,)).fetchone()
    if not owner:
        return []
    return [
        dict(r)
        for r in db.execute(
            'select * from field_experiences where profile=? and active=1 order by id', (profile,)
        )
        if owner['kind'] != 'place' or place_admission.entry_valid(db, owner['subject'], r)
    ]


def anchors(materials):
    result = {}
    for meta in materials:
        if unit := meta.get('recognized_unit'):
            result['place', unit] = meta['unit_name']
        if place := meta.get('place'):
            result['place', place] = meta.get('place_name') or '当前关联地点'
        for owner, name in meta.get('owners', {}).items():
            if owner:
                key = ('person', owner)
                if name and name.strip() not in OWNER_MARKERS:
                    result[key] = name.strip()
                else:
                    result.setdefault(key, '')
    return result


def filter_experience(records, *, layer='field'):
    """Filter recalled experience records for a target layer without mutating stored snapshots."""
    if layer != 'field' or not records:
        return list(records or ())
    filtered = []
    for item in records:
        if item.get('档案类型') == '人物':
            entries = [e for e in item.get('经验条目', ()) if e.get('类别') in FIELD_PERSON_CATEGORIES]
            filtered.append({**item, '经验条目': entries})
        else:
            filtered.append(item)
    return filtered


def place_corrections(db, subject, unit, at):
    """Recall a disputed observation only where both surrounding views match.

    A correction can be a late addition to a place fact. The receipt still
    records the original operation even when the visible fact has moved on.
    """
    if not unit:
        return []
    rows = db.execute("""
        with recent as (
          select id, session, captured, text, meta, receipt from field_inputs
          where subject=? and source='交谈陈述' and done=1 and instr(receipt,'修正')>0 and captured<?
          order by captured desc limit 64
        )
        select * from recent r where exists (
          select 1 from json_each(case when json_valid(r.receipt) then r.receipt else '[]' end) j
          join field_facts f on f.id=json_extract(case when j.type='object' then j.value end,'$.目标')
          where f.subject=? and f.session=r.session and f.kind in ('所在与所见','布局与地标','物品与状况')
            and json_extract(case when j.type='object' then j.value end,'$.操作')='修正'
        ) order by captured desc
        """, (subject, at, subject))
    result = []
    for row in rows:
        # Never give an assistant's own answer the authority of a user correction.
        human = speaker_words(row)
        if not human or human in result or 'JEV 初判' in human or '程序说明' in human or 'OBJ-' in human:
            continue
        stamp = row['captured']
        views = [dict(r) for r in db.execute("""
            select id,captured,meta,json_extract(meta,'$.capture_id') as camera,
                   json_extract(meta,'$.recognized_unit') as unit
            from field_inputs where subject=? and session=? and source='慢看' and done=1
            and captured between ? and ? and json_valid(meta)
            order by captured""", (subject, row['session'], stamp - 45, min(at, stamp + 45)))]
        for v in views:
            projection = place_segments.owner(db, subject, v['id']) or {}
            v['segment'] = projection.get('segment')
            if projection.get('held') or place_evidence.withdrawn(db, subject, place_evidence.frame_of(v)):
                v['unit'] = None
                v['camera'] = None
            elif projection.get('revision'):
                v['unit'] = projection['room_anchor']
        # Place recognition runs less often than slow looks. An intervening
        # unlabelled view is fine only if its camera has stayed the same.
        before = next((v for v in reversed(views) if v['unit'] and v['captured'] <= stamp), None)
        after = next((v for v in views if v['unit'] and v['captured'] > stamp), None)
        if (before and after and before['camera'] and before['unit'] == after['unit'] == unit
                and all(v['camera'] == before['camera'] and v['segment'] == before['segment']
                        and v['unit'] in (None, '', unit)
                        for v in views if before['captured'] <= v['captured'] <= after['captured'])):
            result.append(human)
            if len(result) == 2:
                break
    return result


def recall(db, subject, identities, *, layer='all'):
    """Recall direct evidence. Ancestors contribute names, never sibling furnishings."""
    result = []
    flags = None
    visited = set()
    for kind, anchor in identities:
        row = db.execute(
            'select * from field_profiles where subject=? and kind=? and anchor=? and active=1',
            (subject, kind, anchor),
        ).fetchone()
        while row and row['id'] not in visited:
            visited.add(row['id'])
            if row['kind'] == 'place':
                if flags is None:
                    flags = place_view_audit.profile_flags(db, subject)
                if flags.get(row['id']):
                    break
            entries = profile_entries(db, row['id'])
            if row['kind'] == 'place':
                entries = [e for e in entries if e['category'] not in (FIELD_PERSON_CATEGORIES - {'概况'}) | PERSON_CATEGORIES | {'关系','交往经验'}]
                if row['anchor'] != anchor or row['anchor'].startswith('home:') or row['category'] == '住宅':
                    entries = []
            if layer == 'field' and row['kind'] == 'person':
                entries = [e for e in entries if e.get('category') in FIELD_PERSON_CATEGORIES]
            parent = (
                db.execute(
                    'select name from field_profiles where subject=? and id=?', (subject, row['parent'])
                ).fetchone()
                if row['parent'] and not (flags and flags.get(row['parent']))
                else None
            )
            result.append(
                {
                    '上级': parent[0] if parent else None,
                    '档案类型': '人物' if row['kind'] == 'person' else '地点',
                    '称呼': '' if row['name'].strip() in OWNER_MARKERS else row['name'],
                    '类型': row['category'],
                    '位置关系': row['relation'],
                    '经验条目': [{'类别': e['category'], '内容': e['content']} for e in entries],
                }
            )
            row = (
                db.execute(
                    'select * from field_profiles where subject=? and id=? and active=1',
                    (subject, row['parent']),
                ).fetchone()
                if row['parent']
                else None
            )
    return result


def _pending_claims(db, subject):
    try:
        return [dict(r) for r in db.execute(
            """select * from field_identity_claims where subject=? and status='pending' and attempts=0
               and not exists(select 1 from field_review_backoff b where b.subject=field_identity_claims.subject
                              and b.lane='identity' and b.retry>?) order by id limit 6""",
            (subject, time()),
        )]
    except Exception:
        return []


def _claim_codes(claims, repo):
    """Short codes for one identity request. The map stays on the program side."""
    from .identity_evidence import name_candidates
    profiles, faces, places, scope = {}, {}, {}, {}
    packed = []
    for index, claim in enumerate(claims, 1):
        code = 'C' + str(index)
        evidence = {}
        try:
            evidence = json.loads(claim.get('evidence') or '{}')
        except (TypeError, ValueError):
            evidence = {}
        choices = {}
        scope[code] = choices
        candidates = []
        speaker = statement_speaker(evidence)
        if claim['kind'] == 'person':
            candidates = list(evidence.get('name_candidates') or name_candidates(repo, claim.get('name')))
            if speaker and evidence.get('speaker_status') in ('recognized', 'confirmed') and claim['source'] == '自述' and repo is not None:
                known = repo.get(speaker)
                if known:
                    entry = {'object_id': speaker, 'label': known.label, '方式': '本句发言人'}
                    if known.aliases:
                        entry['凭据'] = '已有别名：' + '、'.join(known.aliases)
                    candidates.insert(0, entry)
        for cand in candidates:
            if speaker and claim['source'] == '他人介绍' and cand['object_id'] == speaker:
                continue
            key = next((k for k, oid in profiles.items() if oid == cand['object_id']), None)
            if key is None:
                key = 'R' + str(len(profiles) + 1)
                profiles[key] = cand['object_id']
            choices.setdefault(key, {'人物': cand.get('label', ''), '依据': cand.get('方式', ''),
                                     '已有关联': cand.get('凭据', '')})
        for face in json.loads(claim.get('faces') or '[]'):
            if claim['kind'] == 'person' and isinstance(face, dict) and face.get('face'):
                key = 'M' + str(len(faces) + 1)
                faces[key] = face
                choices[key] = {'面孔': face.get('description') or '归属待核'}
        for unit in json.loads(claim.get('place_units') or '[]'):
            if claim['kind'] == 'place' and isinstance(unit, dict) and unit.get('id'):
                key = next((k for k, row in places.items() if row.get('id') == unit['id']), None)
                if key is None:
                    key = 'D' + str(len(places) + 1)
                    places[key] = unit
                choices[key] = {'地点': unit.get('name', '')}
        packed.append((code, {**claim, 'candidates': choices}))
    return packed, {'profiles': profiles, 'faces': faces, 'places': places, 'scope': scope}


def _review_sources(versions, sources):
    """Pending old versions can still contain a summary derived from both sides of a turn."""
    human, mixed = {}, set()
    for key, row in sources.items():
        if row['source'] != '交谈陈述':
            continue
        human[key] = speaker_words(row)
        if '匠石回复：' in row['text'] and 'speaker_words' not in json.loads(row['meta']):
            mixed.add(key)
    cleaned = {}
    for change in versions.values():
        refs = [i for i in change['依据'] if i not in human or human[i]]
        if not refs:
            continue
        if mixed.intersection(refs) or len(refs) != len(change['依据']):
            # Reassess the original human words and any independent observations.
            # Neither a generated conclusion nor its inferred owner is evidence.
            change = {**change, '对象': '', '内容': '', '本次增量': '', '依据': refs}
        cleaned[f'V{len(cleaned)+1}'] = change
    used = {i for change in cleaned.values() for i in change['依据']}
    return cleaned, {i: {**row, 'text': human[i]} if i in human else row
                     for i, row in sources.items() if i in used}


def review(store, subject, ask, *, max_items=None, profile_repo=None, bind_face=None, preferred_lane='', original=None, acquaintance=None):
    with store._transaction(write=True) as db:
        # Durable intake must keep up even while an identity is under review.
        archive.enroll(db, subject)
        claims = _pending_claims(db, subject)
        if not claims:
            image = place_evidence.due(db) if preferred_lane == 'image' else None
            jobs = ([] if image and image['subject'] == subject else
                    archive.page(db, subject, max_items or REVIEW_BATCH_LIMIT, preferred_lane=preferred_lane))
    if claims:
        try:
            return _identify(store, subject, ask, claims, profile_repo, bind_face, acquaintance=acquaintance)
        except (ValueError, RuntimeError, OSError) as exc:
            # Keep the claims intact and allow unrelated text jobs on the next pass.
            with store._transaction(write=True) as db:
                db.execute('insert or replace into field_review_backoff values(?,?,?,?)',
                           (subject, 'identity', time()+90, str(exc)[:240]))
            raise
    if not jobs:
        return place_evidence.review(store, subject, ask)
    try:
        if jobs[0]['lane'] == 'portrait':
            return _portrait(store, subject, ask, jobs[0], original=original)
        return _review_page(store, subject, ask, jobs, original=original)
    except (ValueError, RuntimeError) as exc:
        from jshi.models.mlx_scheduler import LocalQueueBusy
        from jshi.models.routing import ProviderFailure
        if isinstance(exc, (LocalQueueBusy, ProviderFailure)) or not (isinstance(exc, ValueError) or
                re.search('length|截断|长度上限|重复输出|schema_|max_tokens|token上限', str(exc), re.I)):
            raise
        archive.split_or_isolate(store, jobs, exc)


def _identify(store, subject, ask, claims, repo, bind_face, *, acquaintance=None):
    from . import identity_commit
    packed, codes = _claim_codes(claims, repo)
    block = protocol.identity_schema([k for k, _ in packed], codes['profiles'], codes['faces'], codes['places'])
    material = {'身份认定': [
        {'代号': key, '种类': c['kind'], '称呼': c['name'], '来源': c['source'], '候选': c['candidates'],
         **({'介绍人': c['introducer']} if c.get('introducer') else {}),
         '上次未采纳的原因': c.get('last_error') or ''} for key, c in packed]}
    answer = checked(ask, protocol.ARCHIVE_IDENTITY, material,
                     protocol.contract('environment_experience', {'身份认定': block}))
    # AcquaintanceStore may initialize tables on this same file. Opening it
    # after BEGIN IMMEDIATE would wait for our own writer to finish.
    if acquaintance is None and repo is not None and any(c['kind'] == 'person' for _, c in packed):
        from pathlib import Path
        from jshi.recognition.acquaintance import AcquaintanceStore
        db_path = getattr(store, 'path', None)
        if db_path and Path(db_path).exists():
            acquaintance = AcquaintanceStore(db_path)
    deferred_writes = []
    with store._transaction(write=True) as db:
        # A new introduction can replace evidence while the model is in flight.
        current = [{**c, 'code': k} for k, c in packed if db.execute(
            """select 1 from field_identity_claims where id=? and status='pending' and attempts=0
               and evidence=? and faces=? and place_units=? and updated=?""",
            (c['id'], c['evidence'], c['faces'], c['place_units'], c['updated'])).fetchone()]
        identity_commit.apply(db, repo, answer['身份认定'], current, codes, bind_face=bind_face,
                              acquaintance=acquaintance, subject=subject, deferred_writes=deferred_writes)
    # Run secondary SQLite writes only after the primary write transaction commits.
    for write_op in deferred_writes:
        write_op()


def _review_page(store, subject, ask, jobs, *, original=None):
    lane = jobs[0]['lane']
    versions = {f'V{n}':job['change'] for n, job in enumerate(jobs,1)}
    projected, segments = {}, {}
    with store._transaction(write=lane == 'place') as db:
        ids = {n for c in versions.values() for n in c['依据']}
        sources = {
            r['id']: dict(r)
            for r in db.execute(
                'select id,session,captured,text,meta,source,part from field_inputs where subject=? and id in (select value from json_each(?))',
                (subject, pack(sorted(ids))),
            )
        }
        if lane == 'place' and original:
            from . import field_journal as journal
            frames = [
                f for r in sources.values()
                if r['source'] in place_evidence.VISUAL and (f := place_evidence.frame_of(r))
            ]
            if frames:
                journal.backfill_pixels(db, subject, frames, original)
        if lane == 'place':
            projected = {i: place_admission.projection(db, subject, r) for i, r in sources.items()}
            ready = []
            changes = {}
            for job in jobs:
                change = job['change']
                refs = [i for i in change['依据'] if i in sources and sources[i]['source'] != '人物'
                        and not sources[i]['part'].startswith('现场人物')]
                if (not refs or any(i not in sources for i in change['依据']) or
                        any(not place_admission.usable(db, subject, sources[i], projected[i]) for i in refs)):
                    archive.finish(db, job, '已跳过', '观察已撤回、暂停使用或缺少依据')
                    continue
                place_admission.conflict(db, subject, [sources[i] for i in refs], projected)
                if any(place_admission.tentative(sources[i], projected[i]) for i in refs):
                    archive.finish(db, job, '待补证', '仅有视觉复认，等待独立归属依据')
                    continue
                ready.append(job)
                changes[f'V{len(ready)}'] = {**change, '依据':refs}
            if not ready:
                return
            jobs, versions = ready, changes
        originals = sources
        versions, sources = _review_sources(versions, sources)
        if len(versions) != len(jobs):
            raise ValueError('原始依据已失效')
        meta = {i: json.loads(r['meta']) for i, r in sources.items()}
        if lane == 'place':
            for i, m in meta.items():
                place_admission.project(m, projected[i], sources[i]['source'])
                if s := projected[i].get('segment'):
                    segments.setdefault(s, f'S{len(segments)+1}')
        linked = anchors(meta.values())
        if lane != 'import':
            linked = {k:v for k,v in linked.items() if k[0] == lane}
        profiles = active_profiles(db, subject)
        known = {(r['kind'], r['anchor']): r for r in profiles if r['anchor']}
        for (kind, anchor), name in linked.items():
            if (kind, anchor) not in known and not db.execute(
                    'select 1 from field_profiles where subject=? and kind=? and anchor=? and active=1',
                    (subject,kind,anchor)).fetchone():
                profiles.append(
                    {
                        'id': None,
                        'kind': kind,
                        'anchor': anchor,
                        'name': name,
                        'parent': None,
                        'relation': '',
                        'category': '',
                    }
                )
        owners = {}
        counts = {'place': 0, 'person': 0}
        names = field_places.person_names(db, subject)
        for p in profiles:
            if lane != 'import' and (p['kind'],p['anchor']) not in linked:
                continue
            if p['kind'] == 'place' and (field_places.suspect(p['name'], p['category'], names)
                                          or p['anchor'].startswith('home:') or p['category'] == '住宅'):
                continue
            if p['kind'] == 'person' and ('person', p['anchor']) not in linked:
                continue
            if p['name'].strip() in OWNER_MARKERS:
                p = {**p, 'name': linked.get((p['kind'], p['anchor'])) or ''}
            counts[p['kind']] += 1
            owners[('L' if p['kind'] == 'place' else 'P') + str(counts[p['kind']])] = p

        def owner_ref(kind, anchor):
            return next((k for k, r in owners.items() if r['kind'] == kind and r['anchor'] == anchor), None)

        related = {k for k, r in owners.items() if (r['kind'], r['anchor']) in linked}
        # Include a previously created sub-place when reviewing the same parent.
        related_ids = {owners[k]['id'] for k in related if owners[k]['id']}
        related.update(k for k, p in owners.items() if p['parent'] in related_ids)
        old = {}
        for code in related:
            for item in profile_entries(db, owners[code]['id']):
                old['F' + str(len(old) + 1)] = (code, item)
        evidence = {f'E{i}': r for i, r in enumerate(sources.values(), 1)}
        codes = {r['id']: k for k, r in evidence.items()}
        parent_refs = {p['id']: k for k, p in owners.items() if p['id']}
        material = {
            '待回顾': {
                k: {
                    '变化': c['处置'],
                    '类别': c.get('类别', '经过'),
                    '对象': c.get('对象', ''),
                    '内容': c.get('本次增量', c['内容']) if lane != 'place' or not c.get('快照') else c.get('本次增量', ''),
                    '依据': [codes[i] for i in c['依据']],
                }
                for k, c in versions.items()
            },
            '原描述': {
                k: {
                    '来源': r['source'],
                    **({'观察段':segments.get(projected[r['id']].get('segment'), '')} if lane == 'place' else {}),
                    '采集月份': datetime.fromtimestamp(r['captured']).strftime('%Y-%m'),
                    '内容': (place_admission.original_text(r) if lane == 'place' and r['source'] in place_evidence.VISUAL else
                           r['text'] if r['source'] in ('慢看', '交谈陈述') else
                           (meta[r['id']].get('原描述') or r['text']))[:200],
                    '已关联档案': [ref for a in anchors([meta[r['id']]]) if (ref := owner_ref(*a))],
                }
                for k, r in evidence.items()
            },
            '档案': {
                k: {
                    '称呼': p['name'],
                    '类型': p['category'] or p['kind'],
                    '上级': parent_refs.get(p['parent'], '无'),
                    '位置关系': p['relation'],
                    '已有条目数': p.get('entries', 0),
                    '距上次依据天数': max(0, int((time() - p['seen']) / 86400)) if p.get('seen') else None,
                    '有在用下级': bool(p.get('has_children')),
                }
                for k, p in owners.items()
            },
            '已有条目': {
                k: {'档案': code, '类别': e['category'], '内容': e['content']} for k, (code, e) in old.items()
            },
            '地点容量': {
                '最多': PLACE_LIMIT,
                '在用': sum(p['kind'] == 'place' and p['id'] is not None for p in profiles),
            },
        }
    new_places = {}
    places = {k: p for k, p in owners.items() if p['kind'] == 'place'}
    if lane == 'import':
        # Old, untyped imports can contain an explicit hierarchy.
        schema = experience_schema(versions, owners, places, old)
        archive.request_fingerprint(jobs, EXPERIENCE, material, schema)
        answer = checked(ask, EXPERIENCE, material, schema)
    else:
        material.pop('地点容量', None)
        # A decision can cite multiple changes. Rule out impossible options
        # across the whole batch, then verify just the cited inputs at commit.
        reasons = list(protocol.PLACE_REASONS)
        if lane == 'place':
            if not any(r['source'] == '交谈陈述' for r in sources.values()):
                reasons.remove('用户明确单独指代')
            visits = {(r['session'], projected[k].get('segment')) for k, r in sources.items()
                      if r['source'] in ('慢看', '固定场景')}
            if len(visits) < 2:
                reasons.remove('多次独立活动功能区')
        schema = protocol.archive_schema(lane, versions, owners, old, place_reasons=reasons)
        prompt = protocol.ARCHIVE_PERSON if lane == 'person' else protocol.ARCHIVE_PLACE
        refused = {}
        def send(prompt, **kw):
            raw = ask(prompt, **kw)
            # Older workers can still return the full shape. Discard unsupported write permissions.
            if not isinstance(raw, dict) or not all(isinstance(v, list) for v in raw.values()):
                raise ValueError('归档结果需要逐项操作数组')
            for key, actions in raw.items():
                for n, a in enumerate(actions):
                    if not isinstance(a, dict):
                        continue
                    if a.get('操作') in ('跳过','沿用'):
                        keep = ('操作','依据')
                    else:
                        keep = ('操作','档案','目标','类别','内容','依据')
                        if lane == 'place' and field_places.suspect(a.get('称呼',''), a.get('地点类型',''), names):
                            a['操作'] = '跳过'
                            keep = ('操作','依据')
                        elif lane == 'place' and a.get('档案') == '新地点':
                            if (a.get('单列理由') not in reasons or
                                    not isinstance(a.get('场所概念词'), str) or len(a['场所概念词'].strip()) < 2):
                                refused[key, n] = '新地点缺少有效的场所概念词或单列理由'
                                a['操作'] = '跳过'
                                keep = ('操作','依据')
                            else:
                                keep += ('场所概念词','单列理由')
                    for k in list(a):
                        if k not in keep:
                            del a[k]
            return raw
        archive.request_fingerprint(jobs, prompt, material, schema)
        answer = checked(send, prompt, material, schema)
        for key, actions in answer.items():
            for n, a in enumerate(actions):
                if (key, n) in refused:
                    a.update(原操作='新增', 拒绝原因=refused[key, n])
                a.update(上级='无', 地点类型='', 位置关系='', 替换地点='无', 称呼='')
                a.setdefault('档案','无')
    with store._transaction(write=True) as db:
        if not all(archive.pending(db, job) for job in jobs):
            return
        stale = set()
        if lane == 'place':
            for i, row in sources.items():
                current = place_admission.projection(db, subject, row)
                if (current != projected[i] or not place_admission.usable(db, subject, row, current)
                        or not db.execute('select 1 from field_inputs where subject=? and id=? and text=? and meta=?',
                                        (subject, i, originals[i]['text'], row['meta'])).fetchone()):
                    stale.add(i)
        for key, job in zip(versions, jobs):
            if archive.obsolete(db, subject, job['version'], job['change']):
                stale.update(versions[key]['依据'])
                answer[key] = [dict(操作='跳过', 依据=[key], 档案='无', 上级='无')]
        pending = [(key, a) for key, actions in answer.items() for a in actions]
        rejected_places = set()
        while pending:
            # A new upper-level unit has to exist before inserting its child.
            ready = next(
                (
                    idx
                    for idx, (_, a) in enumerate(pending)
                    if not a['上级'].startswith('新地点')
                    or a['上级'] in new_places or a['上级'] in rejected_places
                    or a['操作'] in ('跳过', '沿用')
                ),
                None,
            )
            if ready is None:
                raise ValueError('新地点之间的上级关系缺失或成环')
            key, a = pending.pop(ready)
            selected = a['档案']
            p = owners.get(selected)
            cited = list(dict.fromkeys(i for code in a['依据'] for i in versions[code]['依据']))
            visual = [sources[i] for i in cited if sources[i]['source'] in place_evidence.VISUAL
                      and not sources[i]['part'].startswith('现场人物')]
            attached = anchors(meta[i] for i in versions[key]['依据'])
            cited_places = {name for kind, name in anchors(meta[i] for i in cited) if kind == 'place'}
            # Never invent a missing citation or roll back independent revisions.
            # Keep the rejected action in the same transaction as the review receipt.
            reason = ''
            if key not in a['依据']:
                reason = '经验处置未对应当前修订'
            elif versions[key]['处置'] == '撤回' and a['操作'] not in ('撤回','跳过','沿用'):
                reason = '已撤回的内容不能重新登记'
            elif lane == 'place' and a['操作'] != '跳过' and stale.intersection(cited):
                reason = '原始依据或地点归属已改变'
            elif lane == 'place' and a['操作'] == '沿用' and any(
                    projected[r['id']].get('segment') and not projected[r['id']].get('room') for r in visual):
                reason = '观察尚无可沿用的房间归属'
            elif (lane == 'import' and (selected.startswith('新地点') or p and p['kind'] == 'place')
                  and a['操作'] not in ('跳过','沿用')
                  and any(place_admission.tentative(r, place_segments.owner(db, subject, r['id']) or {})
                          for r in visual)):
                reason = '旧资料仅有视觉复认，等待独立归属依据'
            elif (lane == 'person' and p and a['操作'] not in ('跳过','沿用')
                  and any(('person',p['anchor']) not in anchors(meta[i] for i in versions[k]['依据'])
                          for k in a['依据'])):
                reason = '引用了其他人物的依据'
            elif a['操作'] == '新增' and (a['目标'] != '新' or not a['内容'].strip()):
                reason = '新增目标指向已有事实' if a['目标'] != '新' else '新增经验缺少事实'
            elif p and p['kind'] == 'person' and ('person', p['anchor']) not in attached:
                reason = '人物经验缺少归属依据'
            elif (p and p['kind'] == 'person' and a['操作'] in ('新增', '补充', '修正')
                  and not any(sources[i]['source'] in _PERSON_VISUAL_SOURCES for i in cited)
                  and _VISUAL_APPEARANCE_RE.search(a['内容'])):
                reason = '外貌或画面描述缺少视觉原图依据'
            elif (p and p['kind'] == 'place' and a['操作'] not in ('跳过', '沿用')
                  and ('place', p['anchor']) not in attached):
                reason = '地点经验缺少本次回认或所在依据'
            elif (lane == 'place' and a['操作'] not in ('跳过','沿用')
                  and cited_places - ({p['anchor']} if p else set())):
                place_admission.conflict(db, subject, visual, projected)
                reason = '本项引用了其他房间的依据'
            elif (lane == 'place' and p and a['操作'] not in ('跳过','沿用','撤回')
                  and not place_admission.supports(p, visual, projected)):
                reason = '不能用别的观察填补未定位画面的地点'
            elif (lane == 'place' and a['操作'] not in ('跳过', '沿用', '撤回')
                  and place_admission.duplicate(db, subject, visual,
                        p['id'] if p else new_places.get(key, {}).get('id'))):
                reason = '同一原图已有其他地点归属'
            elif a['操作'] not in ('新增','跳过','沿用'):
                prior = old.get(a['目标'])
                if (not prior or prior[0] != selected or not p or not p['id'] or not db.execute(
                        'select 1 from field_experiences where id=? and profile=? and content=? and active=1',
                        (prior[1]['id'], p['id'], prior[1]['content'])).fetchone()):
                    reason = '目标条目已失效或不属于所选档案'
                elif lane == 'place' and not place_admission.entry_valid(db, subject, prior[1]):
                    reason = '原条目的地点归属已改变'
                elif a['操作'] != '撤回' and not a['内容'].strip():
                    reason = '修订内容为空'
            if p and p['id'] and not db.execute(
                    'select 1 from field_profiles where subject=? and id=? and anchor=? and active=1',
                    (subject, p['id'], p['anchor'])).fetchone():
                reason = '档案已失效'
            if reason:
                a.update(原操作=a['操作'], 操作='跳过', 拒绝原因=reason)
                if selected.startswith('新地点') and selected not in new_places:
                    rejected_places.add(selected)
                continue
            if a['操作'] in ('跳过', '沿用'):
                if lane == 'place' and a['操作'] == '沿用' and not stale.intersection(cited):
                    for r in visual:
                        if room := projected[r['id']].get('room'):
                            place_admission.supplement(db, subject, room, [r['id']])
                continue
            db.execute('savepoint archive_action')
            original_ids = [(profile, profile['id']) for profile in (*owners.values(), *new_places.values())]
            original_keys = set(new_places)
            try:
                if selected.startswith('新地点') and lane == 'place':
                    p = new_places.get(key)
                    if p:
                        if p['proof'] != (a['场所概念词'], a['单列理由'], cited):
                            raise ValueError('同项新地点的概念或依据不一致')
                    else:
                        concept, home = place_admission.admit(
                            db, subject, a, [sources[i] for i in cited], projected, names)
                        p = new_places[key] = {
                            'id':None, 'kind':'place', 'anchor':'unit-'+uuid4().hex, 'name':'',
                            'category':concept, 'parent':home, 'proof':(a['场所概念词'], a['单列理由'], cited),
                        }
                        existing = place_resolution.archive_room(db, subject, visual, home)
                        if existing:
                            field_places.refine_category(db, subject, existing, concept)
                            p.update(dict(field_places.unit(db, subject, existing)))
                        elif visual and _active_session_room(db, subject, visual):
                            raise ValueError('当前会话已有已确认房间，新视角等待原图衔接或明确换房后再建档')
                        a['地点类型'] = concept
                    place_admission.require_content(a, visual)
                elif selected.startswith('新地点'):
                    if not a['称呼'] or a['操作'] != '新增':
                        raise ValueError('新增地点缺少称呼或事实')
                    if a['上级'] in rejected_places or is_generic_or_person_place(a['称呼'], a.get('地点类型', '')):
                        rejected_places.add(selected)
                        raise ValueError('经验缺少有效的目标或归属')
                    p = new_places.setdefault(
                        selected,
                        {'id': None, 'kind': 'place', 'anchor': 'unit-' + uuid4().hex, 'name': a['称呼']},
                    )
                if not p:
                    raise ValueError('经验缺少档案')
                label = a['称呼'].strip() or p['name']
                if p['kind'] == 'place':
                    if a['上级'] in rejected_places or field_places.suspect(label, a['地点类型'] or p.get('category'), names):
                        raise ValueError('经验缺少有效的目标或归属')
                    parent = places.get(a['上级']) or new_places.get(a['上级'])
                    if parent and not parent['id'] and is_generic_or_person_place(parent['name'], parent.get('category')):
                        raise ValueError('经验缺少有效的目标或归属')
                elif label in OWNER_MARKERS or not label:
                    label = p['name'] if p['name'] not in OWNER_MARKERS else ''
                    if not label and not p['id']:
                        raise ValueError('经验缺少有效的目标或归属')
                if not p['id']:
                    if (
                        p['kind'] == 'place'
                        and db.execute(
                            "select count(*) from field_profiles where subject=? and kind='place' and active=1",
                            (subject,),
                        ).fetchone()[0]
                        >= PLACE_LIMIT
                    ):
                        victim = places.get(a['替换地点'])
                        if (
                            not victim
                            or not victim['id']
                            or a['替换地点'] == a['上级']
                            or not db.execute(
                                '''update field_profiles set active=0 where subject=? and id=? and active=1
                                and not exists(select 1 from field_profiles child where child.parent=field_profiles.id and child.active=1)''',
                                (subject, victim['id']),
                            ).rowcount
                        ):
                            raise ValueError('地点容量已满，需明确替换目标')
                    parent = places.get(a['上级']) or new_places.get(a['上级'])
                    if parent is p:
                        raise ValueError('地点不能挂在自身下')
                    if parent and not parent['id']:
                        if ('place', parent['anchor']) not in attached:
                            raise ValueError('上级地点缺少归属依据')
                        occupied = db.execute(
                            "select count(*) from field_profiles where subject=? and kind='place' and active=1",
                            (subject,),
                        ).fetchone()[0]
                        if occupied + 2 > PLACE_LIMIT:
                            raise ValueError('地点与新上级需要两个名额')
                        parent['id'] = db.execute(
                            'insert into field_profiles(subject,kind,anchor,name) values(?,?,?,?)',
                            (subject, 'place', parent['anchor'], parent['name']),
                        ).lastrowid
                    if lane == 'place':
                        p['id'] = field_places.new_unit(db, subject, anchor=p['anchor'],
                                                        category=p['category'], parent=p.get('parent'))
                    else:
                        p['id'] = db.execute(
                            'insert into field_profiles(subject,kind,anchor,name,category,parent,relation) values(?,?,?,?,?,?,?)',
                            (
                                subject,
                                p['kind'],
                                p['anchor'],
                                label,
                                a['地点类型'],
                                parent['id'] if parent else p.get('parent'),
                                a['位置关系'],
                            ),
                        ).lastrowid
                    if lane == 'place' and p.get('parent'):
                        field_places.bind(db, subject, p['id'], '', cited, parent=p['parent'],
                                          source='视觉观察', relation='inside')
                if p['kind'] == 'place':
                    parent = places.get(a['上级']) or new_places.get(a['上级'])
                    parent_id = parent['id'] if parent else None
                    if (
                        parent_id
                        and db.execute(
                            '''with recursive ancestors(id) as (values(?) union
                            select p.parent from field_profiles p join ancestors a on p.id=a.id where p.parent is not null)
                            select 1 from ancestors where id=?''',
                            (parent_id, p['id']),
                        ).fetchone()
                    ):
                        raise ValueError('地点的上级关系成环')
                    if lane == 'import':
                        db.execute(
                            '''update field_profiles set name=coalesce(nullif(?,''),name),
                            category=coalesce(nullif(?,''),category),parent=coalesce(?,parent),
                            relation=coalesce(nullif(?,''),relation) where id=?''',
                            (a['称呼'], a['地点类型'], parent_id, a['位置关系'], p['id']),
                        )
                    if a['操作'] != '撤回':
                        if lane == 'place' and visual:
                            place_segments.attach(db, subject, [r['id'] for r in visual], p['id'], basis=cited)
                            if any(not place_segments.frame_eligible(db, subject, frame, p['id'])
                                   for r in visual if (frame := place_evidence.frame_of(r))):
                                raise ValueError('同帧其他观察已暂停或归属不同房间')
                        registered = [r['id'] for r in visual if place_segments.owner(db, subject, r['id'])]
                        if registered:
                            place_admission.supplement(db, subject, p['id'], registered)
                        # Old imports with an explicit key have no segment ledger.
                        legacy = [r for r in visual if r['id'] not in registered
                                  and not place_evidence.withdrawn(db, subject, place_evidence.frame_of(r))]
                        if legacy:
                            place_recall.remember(db, p['id'], subject, legacy)
                            place_view_audit.compact(db, subject, p['id'])
                if a['操作'] == '新增':
                    duplicate = db.execute(
                        'select id,basis,profile from field_experiences where profile=? and category=? and content=? and active=1 limit 1',
                        (p['id'], a['类别'], a['内容']),
                    ).fetchone()
                    if duplicate is not None and (p['kind'] != 'place' or place_admission.entry_valid(db, subject, duplicate)):
                        basis = list(dict.fromkeys(json.loads(duplicate['basis']) + cited))
                        db.execute('update field_experiences set basis=? where id=?', (pack(basis), duplicate['id']))
                    else:
                        db.execute(
                            'insert into field_experiences(profile,category,content,basis) values(?,?,?,?)',
                            (p['id'], a['类别'], a['内容'], pack(cited)),
                        )
                else:
                    prior = old.get(a['目标'])
                    if not prior or prior[0] != selected:
                        raise ValueError('经验缺少有效的目标或归属')
                    current = db.execute(
                        'select * from field_experiences where id=? and active=1', (prior[1]['id'],)
                    ).fetchone()
                    if current is None:
                        raise ValueError('经验缺少有效的目标或归属')
                    basis = list(dict.fromkeys(json.loads(current['basis']) + cited))
                    db.execute(
                        'update field_experiences set content=?,basis=?,active=? where id=?',
                        (a['内容'] or current['content'], pack(basis), int(a['操作'] != '撤回'), current['id']),
                    )
            except (ValueError, sqlite3.IntegrityError) as exc:
                db.execute('rollback to archive_action')
                for profile, previous in original_ids:
                    profile['id'] = previous
                a.update(原操作=a['操作'], 操作='跳过', 拒绝原因=str(exc))
                if selected.startswith('新地点'):
                    rejected_places.add(selected)
                    for added in new_places.keys() - original_keys:
                        new_places.pop(added)
            finally:
                db.execute('release archive_action')
        for job, key in zip(jobs, versions):
            actions = answer[key]
            # Insufficient place evidence cannot block later views of the same room.
            rejected = '待补证' if lane == 'place' else '失败待复核'
            status = next(('已'+a['操作'] for a in actions if a['操作'] not in ('沿用','跳过')),
                          rejected if any(a.get('拒绝原因') for a in actions) else
                          '已沿用' if any(a['操作']=='沿用' for a in actions) else '已跳过')
            # Assignment normally wakes a deferred job. If it arrived while
            # the review was in flight, the job was still pending at the time.
            if status == '待补证' and any(
                    (now := place_segments.owner(db, subject, i)) and now['room'] and not now['tentative']
                    and now['revision'] != projected[i].get('revision') for i in versions[key]['依据']):
                status = '待处理'
            archive.finish(db, job, status, pack(actions))
        db.execute('insert or replace into field_review_receipts values(?,?,?)',
                   (subject, jobs[-1]['version'], pack(answer)))


def _portrait(store, subject, ask, job, *, original=None):
    from jshi.vision.scene import encoded_view
    from . import field_journal as journal
    with store._transaction(write=True) as db:
        for row in db.execute('select * from field_inputs where subject=? and id in (select value from json_each(?))',
                              (subject, pack(job['change']['依据']))):
            meta = json.loads(row['meta'])
            track = archive.portrait_candidate(meta)
            if not track:
                continue
            frame = meta['evidence'][0]
            if frame not in track['identity_evidence']:
                continue
            owner = track['object_id']
            if db.execute('select 1 from field_portrait_jobs where subject=? and person=? and abs(captured-?)<60',
                          (subject, owner, row['captured'])).fetchone():
                continue
            pixels = place_recall.image(db, subject, frame)
            if not pixels and original:
                journal.backfill_pixels(db, subject, [frame], original)
                pixels = place_recall.image(db, subject, frame)
            if pixels:
                break
        else:
            archive.finish(db, job, '已跳过', '没有可核的独立当帧裁切图或近期已选图')
            return
    image = encoded_view(pixels, track['box'], side=400)
    schema = protocol.contract('environment_experience', {'肖像所见':protocol.array(protocol.string(32),4)})
    archive.request_fingerprint([job], protocol.ARCHIVE_PORTRAIT, {'frame':frame}, schema)
    answer = checked(lambda p, **kw:ask(p, images=[('P1 当帧人体区域', image)], **kw),
                     protocol.ARCHIVE_PORTRAIT, {'人物':'P1'}, schema)
    with store._transaction(write=True) as db:
        if not answer['肖像所见'] or archive.obsolete(db, subject, job['version'], job['change']):
            archive.finish(db, job, '已跳过', '没有新增或证据已撤回')
        elif archive.finish(db, job, '已新增', pack(answer)):
            db.execute('''insert or ignore into field_portrait_jobs(subject,person,frame,captured,box,traits,description)
                        values(?,?,?,?,?,?,?)''', (subject, owner, frame, row['captured'], pack(track['box']),
                        pack(answer['肖像所见']), meta.get('原描述') or row['text']))


def deliver_portrait(store, job):
    from jshi.recognition.photos import PersonPhotos

    gallery = PersonPhotos(store.path.parent)
    with store._transaction() as db:
        pixels = place_recall.image(db, job['subject'], job['frame'])
    if pixels:
        gallery.put(
            job['subject'],
            job['person'],
            pixels,
            captured=job['captured'],
            frame=job['frame'],
            box=json.loads(job['box']),
            observations=json.loads(job['traits']),
            basis='observed_portrait',
            status='candidate',
            evidence=('环境场有据的当帧人体关联',),
        )
        gallery.note_frame(job['subject'], job['frame'], job['description'])
    with store._transaction(write=True) as db:
        db.execute(
            'update field_portrait_jobs set done=1 where subject=? and person=? and frame=?',
            (job['subject'], job['person'], job['frame']),
        )
