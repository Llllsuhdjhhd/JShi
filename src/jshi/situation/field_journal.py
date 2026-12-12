"""Durable evidence, versioned facts, and request-local views. All writes use the subject DB."""

import json
import re
from hashlib import sha256
from time import time

from .field_protocol import COLUMN, COLUMNS, TRACK_KIND, frame_refs
from .budget import cost
from . import field_continuity as continuity


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def initialize(db):
    db.executescript("""
        create table if not exists field_inputs(
          id integer primary key, subject text not null, session text not null, source text not null,
          event text not null, part text not null, captured real not null, received real not null,
          text text not null, meta text not null, lane text not null, urgent integer not null,
          done integer not null default 0, retry real not null default 0, attempts integer not null default 0,
          receipt text, unique(subject,session,source,event,part));
        create index if not exists field_work on field_inputs(done,retry,urgent,id);
        create index if not exists field_visit on field_inputs(subject,session,done,id);
        create table if not exists field_dispatches(id integer primary key, subject text not null,
          session text not null, started real not null, reason text not null, trigger_input integer not null,
          inputs text not null, finished real, error text);
        create table if not exists field_pixels(hash text primary key, data blob not null);
        create table if not exists field_frames(subject text, frame text, hash text not null, primary key(subject,frame));
        create table if not exists field_facts(
          id integer primary key, subject text not null, session text not null, version integer not null,
          kind text not null, owner text not null, text text not null, gap text not null, captured real not null,
          first_seen real, last_seen real, sources text not null, active integer not null);
        create index if not exists field_fact_visit on field_facts(subject,session,active);
        create table if not exists field_versions(
          subject text, version integer, session text not null, created real not null, changes text not null,
          inputs text not null, primary key(subject,version));
        create table if not exists field_review_cursor(subject text primary key,version integer not null);
        create table if not exists field_profiles(
          id integer primary key,subject text not null,kind text not null,anchor text not null,name text not null,
          category text not null default '',parent integer,relation text not null default '',active integer not null default 1);
        create unique index if not exists field_owner_anchor on field_profiles(subject,kind,anchor) where anchor!='' and active=1;
        create table if not exists field_experiences(
          id integer primary key, profile integer not null,category text not null,content text not null,
          basis text not null, active integer not null default 1);
        create index if not exists field_experience_owner on field_experiences(profile,active);
        create table if not exists field_review_receipts(subject text,through_version integer,
          result text not null,primary key(subject,through_version));
    """)

    from .place_recall import initialize as initialize_places

    initialize_places(db)
    if 'last_error' not in {r[1] for r in db.execute('pragma table_info(field_inputs)')}:
        db.execute("alter table field_inputs add column last_error text not null default ''")
    if 'isolated_retry' not in {r[1] for r in db.execute('pragma table_info(field_inputs)')}:
        db.execute('alter table field_inputs add column isolated_retry integer not null default 0')
    columns = {r[1] for r in db.execute('pragma table_info(field_facts)')}
    continuity.initialize(db)
    if 'track_binding' not in columns:
        db.execute("alter table field_facts add column track_binding text not null default 'null'")
    if 'details' not in columns:
        db.execute("alter table field_facts add column details text not null default '{}'")
    if 'question_state' not in columns:
        db.execute("alter table field_facts add column question_state text not null default '待弄清'")
    if 'selected_quotes' not in columns:
        db.execute("alter table field_facts add column selected_quotes text not null default '[]'")
    if 'basis_type' not in columns:
        db.execute("alter table field_facts add column basis_type text not null default ''")
    db.execute('''create table if not exists field_portrait_jobs(subject text,person text,frame text,
        captured real,box text,traits text,description text,done integer default 0,primary key(subject,person,frame))''')
    db.execute(
        'create table if not exists field_fact_evidence(fact integer,input integer,primary key(fact,input))'
    )
    db.execute('''create table if not exists field_fact_history(subject text,session text,fact integer,version integer,
        captured real not null,snapshot text not null,primary key(fact,version))''')
    db.execute(
        'create index if not exists field_history_at on field_fact_history(subject,session,captured,fact)'
    )
    db.execute(
        'create table if not exists field_event_links(fact integer,event integer,primary key(fact,event))'
    )


def save_pixels(db, subject, frames):
    for frame, image in frames.items():
        digest = sha256(image).hexdigest()
        db.execute('insert or ignore into field_pixels values(?,?)', (digest, image))
        db.execute('insert or ignore into field_frames values(?,?,?)', (subject, frame, digest))


def version(db, subject):
    return db.execute(
        'select coalesce(max(version),0) from field_versions where subject=?', (subject,)
    ).fetchone()[0]


def facts(db, subject, session):
    return [
        dict(r)
        for r in db.execute(
            'select * from field_facts where subject=? and session=? and active=1 order by captured desc,id',
            (subject, session),
        )
    ]


def aliases(rows):
    result = {}
    counts = {'Q': 0, 'F': 0}
    for r in rows:
        prefix = 'Q' if r['kind'] == '疑问' else 'F'
        counts[prefix] += 1
        result[prefix + str(counts[prefix])] = r
    return result


def attach_events(db, subject, session, rows):
    by_id = {r['id']: code for code, r in rows.items()}
    for fact, event in db.execute(
        'select l.fact,l.event from field_event_links l join field_facts f on l.fact=f.id where f.subject=? and f.session=? and f.active=1',
        (subject, session),
    ):
        if fact in by_id and event in by_id:
            rows[by_id[fact]].setdefault('events', []).append(by_id[event])
            person = rows[by_id[fact]]
            if person['kind']=='人物现况':
                binding = json.loads(person.get('track_binding') or 'null') or {}
                rows[by_id[event]].setdefault('participants', {})[by_id[fact]] = binding.get('state','未知')


def snapshot(db, subject, session):
    from datetime import datetime
    rows = aliases(facts(db, subject, session))
    proof_ids = {json.loads(r['sources'])[-1] for r in rows.values() if json.loads(r['sources'])}
    proof = {
        r['id']: r
        for r in db.execute(
            'select id,source,captured,text from field_inputs where subject=? and id in (select value from json_each(?))',
            (subject, pack(sorted(proof_ids))),
        )
    }
    for r in rows.values():
        refs = json.loads(r['sources'])
        quotes = json.loads(r['selected_quotes'])
        if quotes:
            r['proof'] = [{'来源':q['来源'],'采集':datetime.fromtimestamp(q['采集']).strftime('%m-%d %H:%M:%S'),
                           '原句':q['原句']} for q in sorted(quotes, key=lambda value:value['采集'], reverse=True)]
        elif refs and (source := proof.get(refs[-1])):
            r['proof'] = {'来源':source['source'],'采集':datetime.fromtimestamp(source['captured']).strftime('%m-%d %H:%M:%S')}
            if len(source['text']) <= 72 and source['text'].strip() != (r.get('text') or '').strip():
                r['proof']['材料原文'] = source['text']
    attach_events(db, subject, session, rows)
    pending = db.execute(
        """select id,event,source,part,captured,text,lane,meta from field_inputs
                    where subject=? and session=? and done=0 order by urgent desc,id""",
        (subject, session),
    )
    unprocessed = []
    bindings = {}
    last_signature = None
    from . import field_tracks

    for row in pending:
        evidence = json.loads(row['meta'])
        text = row['text']
        if row['source'] == '人物' and not evidence.get('trajectory') and field_tracks.anonymous(evidence):
            text = field_tracks.observation(evidence['tracks'])
        item = {
            '来源': row['source'],
            '涉及': row['part'],
            '采集': row['captured'],
            '线索': text,
            '状态': '待慢思考复核' if row['lane'] == 'slow' else '待整理',
        }
        if evidence.get('conflicts') and not (row['source']=='人物' and field_tracks.anonymous(evidence)):
            item['待核身份'] = evidence['conflicts']
        frames = evidence.get('evidence') or [evidence.get('sample_frame') or row['event']]
        if row['source'] in ('人物', '快看', '慢看', '固定场景') and row['captured'] > 0:
            signature = {k:v for k,v in item.items() if k != '采集'}
            if signature != last_signature:
                code = f'D{len(bindings)+1}'
                bindings[code] = {'event':row['event'], 'at':row['captured'], 'frames':[], 'text':text}
            bound = bindings[code]
            bound['at'] = max(bound['at'],row['captured'])
            bound['frames'] = list(dict.fromkeys([*bound['frames'], *frames]))
            item['引用'] = code
            last_signature = signature
        else:
            last_signature = None
        unprocessed.append(item)
    now = time()
    period, _ = continuity.recent(db, subject, session, now, rows)
    return {'period':period, 'version': version(db, subject), 'facts': rows,
            'pending': unprocessed, 'pending_refs':bindings, 'captured_at': now}


def coverage(db, subject, session, refs):
    if not refs:
        return {}
    rows = db.execute(
        """select distinct src.value as origin,i.part,i.done,i.receipt,i.lane
        from field_inputs i join json_each(i.meta,'$.evidence') src
        where i.subject=? and i.session=? and src.value in (select value from json_each(?)) order by i.id""",
        (subject, session, pack(list(refs))),
    )
    result = {}
    for row in rows:
        status = '待慢思考复核' if row['lane'] == 'slow' else '待整理'
        if row['done']:
            receipt = json.loads(row['receipt'] or '[]')
            status = (
                '、'.join(dict.fromkeys(r.get('处置',r.get('操作', '已处理')) for r in receipt))
                if isinstance(receipt, list)
                else '已处理'
            )
        label = row['part'] + ' · ' + status
        values = result.setdefault(row['origin'], [])
        if label not in values:
            values.append(label)
    return result


def describe_fact(row):
    out = {'类别': row['kind'], '对象': row['owner'], '内容': row['text']}
    if row.get('basis_type'):
        out['依据性质'] = row['basis_type']
    if row.get('proof'):
        out['最近依据'] = row['proof']
    if detail := json.loads(row.get('details', '{}')):
        out['细项'] = detail
    if binding := json.loads(row.get('track_binding') or 'null'):
        out['轨迹对应'] = continuity.describe_binding(binding)
    if row.get('participants'):
        out['参与人物'] = row['participants']
        if '待核' in row['participants'].values():
            out['归属缺口'] = continuity.PERSON_GAP
    if row.get('events'):
        out['关联经过'] = row['events']
    if row['kind'] == '疑问':
        out['疑问'] = out.pop('内容')
        out['状态'] = row.get('question_state', '待弄清')
    if row['gap']:
        out['缺口'] = row['gap']
    from datetime import datetime

    for key, label in (('captured', '依据时刻'), ('first_seen', '首次实见'), ('last_seen', '末次实见')):
        if row.get(key):
            out[label] = datetime.fromtimestamp(row[key]).strftime('%Y-%m-%d %H:%M:%S')
    return out


def clarity_header(state):
    """One-line situational clarity header so fast/slow thinking knows its grounding confidence."""
    facts_rows = list((state.get('facts') or {}).values())
    if not facts_rows:
        return ''
    places = [r for r in facts_rows if r.get('kind') == '地点识别']
    if places and any(r.get('basis') != '待核' and not r.get('gap') for r in places):
        place_text = '已确认（' + next(r['owner'] for r in places if r.get('basis') != '待核' and not r.get('gap')) + '）'
    elif places or any(r.get('kind') in ('所在与所见', '布局与地标') for r in facts_rows):
        place_text = '待确认'
    else:
        place_text = '未知'
    people = [r for r in facts_rows if r.get('kind') == '人物现况']
    if people:
        known = [r['owner'] for r in people if r.get('basis') != '待核' and not r.get('gap')]
        unknown_count = len(people) - len(known)
        parts = []
        if known:
            parts.append('、'.join(known[:3]))
        if unknown_count:
            parts.append(f'{unknown_count}人待核')
        people_text = '，'.join(parts)
    else:
        people_text = '暂无在场记录'
    questions = [r for r in facts_rows if r.get('kind') == '疑问']
    q_text = f'{len(questions)}条' if questions else '无'
    return f'地点：{place_text}；人物：{people_text}；未解疑问：{q_text}'


def view(state, limit):
    header = clarity_header(state)
    result = ({'现场清晰度': header} if header else {}) | {k: {} for k in COLUMNS}
    grouped = {k: [] for k in COLUMNS}
    for ref, row in state['facts'].items():
        grouped[COLUMN[row['kind']]].append((ref, row))
    ordered = [
        (section, ref, describe_fact(row))
        for index in range(max(map(len, grouped.values()), default=0))
        for section, rows in grouped.items() if index < len(rows)
        for ref, row in (rows[index],)
    ]
    # Make the facts and their uncertainty visible before spending the same
    # character budget on repeated excerpts of a shared source observation.
    extras = ('最近依据', '细项', '首次实见', '末次实见')
    # Give each nonempty column its first fact. Reserve room for the selected
    # clause on one event and one person before filling the rest of a dense view.
    first_count = sum(bool(rows) for rows in grouped.values())
    for index, (section, ref, fact) in enumerate(ordered):
        result[section][ref] = {k:v for k,v in fact.items() if k not in extras}
        if cost(result) > limit:
            del result[section][ref]
        if index + 1 == first_count:
            for category in ('近期经过', '现场人物'):
                candidate = next(((code, record) for column, code, record in ordered
                                  if column == category and code in result[column]
                                  and isinstance(record.get('最近依据'), list) and record['最近依据']), None)
                if candidate:
                    code, record = candidate
                    result[category][code]['最近依据'] = record['最近依据'][:1]
                    if cost(result) > limit:
                        del result[category][code]['最近依据']
    # A movement or disputed identity needs its own selected clause even when many
    # scene facts share one image. Give each visible fact one quote before adding more.
    proof_order = sorted(ordered, key=lambda entry: (not bool(entry[2].get('缺口')), entry[0] != '近期经过'))
    for section, ref, fact in proof_order:
        proof = fact.get('最近依据')
        if ref not in result[section] or not proof:
            continue
        if '最近依据' in result[section][ref]:
            continue
        value = proof[:1] if isinstance(proof, list) else proof
        result[section][ref]['最近依据'] = value
        if cost(result) > limit:
            del result[section][ref]['最近依据']
    for key in extras:
        for section, ref, fact in ordered:
            if ref in result[section] and key in fact:
                current = result[section][ref]
                previous = current.get(key)
                if previous == fact[key]:
                    continue
                current[key] = fact[key]
                if cost(result) > limit:
                    if previous is None:
                        del current[key]
                    else:
                        current[key] = previous
    return result


def pending_evidence(state):
    from jshi.voice.situation import Evidence
    return {code:Evidence(row['event'], row['at'], related=tuple(row['frames']), visual=True, text=row['text'])
            for code,row in state.get('pending_refs', {}).items()}


def uncovered(state, current_frames=(), *, max_items=8, max_chars=1200, max_age_s=180.0, now=None):
    from datetime import datetime

    result = []
    item_times = []
    latest = None
    for row in state['pending']:
        signature = {k: v for k, v in row.items() if k != '采集'}
        raw_ts = float(row.get('采集') or 0)
        stamp = datetime.fromtimestamp(raw_ts).strftime('%m-%d %H:%M:%S')
        if signature == latest:
            result[-1]['重复采样数'] = result[-1].get('重复采样数', 1) + 1
            result[-1]['末次采集'] = stamp
            item_times[-1] = max(item_times[-1], raw_ts)
        else:
            result.append({**signature, '采集': stamp})
            item_times.append(raw_ts)
            latest = signature
    # Frame numbers share one namespace for this reading, including overlapping track windows.
    numbers = {}
    for item in result:
        bound = state.get('pending_refs', {}).get(item.get('引用'))
        if bound:
            ids = bound['frames']
            item['出处图号'] = [numbers.setdefault(frame,len(numbers)+1) for frame in ids]
            if current_frames and not set(current_frames).isdisjoint(ids):
                item['与本轮视觉依据共用原图'] = True
    if not result:
        return result
    # 1) Freshness constraint (TTL): drop stale pending visual observations older than max_age_s,
    #    while always preserving items sharing current_frames or pending slow-review disputes.
    if max_age_s is not None:
        latest_ts = max(item_times, default=0.0)
        if now is not None:
            ref_ts = float(now)
        elif (state.get('captured_at') is not None and latest_ts >= 1_000_000_000
              and 0 <= float(state['captured_at']) - latest_ts < 86400 * 30):
            ref_ts = max(float(state['captured_at']), latest_ts)
        else:
            ref_ts = latest_ts
        fresh_pairs = [
            (item, ts) for item, ts in zip(result, item_times)
            if (ref_ts - ts) <= max_age_s
            or item.get('与本轮视觉依据共用原图')
            or item.get('状态') == '待慢思考复核'
        ]
        result = [item for item, _ in fresh_pairs]
        if not result:
            return []
    # 2) Character & item count budget: keep high-priority and newest entries within max_chars.
    if len(result) > max_items or len(pack(result)) > max_chars:
        chosen_idx = []
        used = 0
        order = sorted(
            range(len(result)),
            key=lambda i: (
                2 if result[i].get('状态') == '待慢思考复核' else 1 if result[i].get('与本轮视觉依据共用原图') else 0,
                i,
            ),
            reverse=True,
        )
        for idx in order:
            if len(chosen_idx) >= max_items:
                break
            entry = result[idx]
            size = len(pack(entry))
            if size > max_chars and isinstance(entry.get('线索'), str) and len(entry['线索']) > 120:
                entry = {**entry, '线索': entry['线索'][:120] + '…'}
                result[idx] = entry
                size = len(pack(entry))
            if chosen_idx and used + size > max_chars:
                continue
            chosen_idx.append(idx)
            used += size
        result = [result[i] for i in sorted(chosen_idx)]
    return result


def questions(state, previous, limit):
    shown = view(state, limit)['未解疑问']
    rows = {key: state['facts'][key] for key in shown}
    return {
        **previous,
        'refs': {key: r['id'] for key, r in rows.items()},
        'versions': {r['id']: r['version'] for r in rows.values()},
        'targets_by_ref': {},
        'ask_guard': (),
        'context': {
            key: {
                '疑问': r['text'],
                '对象': r['owner'],
                '缺口': r['gap'],
                '状态': r.get('question_state', '待弄清'),
            }
            for key, r in rows.items()
        },
    }


def only_track_number(owner):
    return re.fullmatch(r'(?:T\d+|轨迹\s*T?\d+)', owner.strip(), re.IGNORECASE) is not None


def commit_field(db, subject, session, batch, targets, actions, base_version):
    if version(db, subject) != base_version:
        return False
    number = base_version + 1
    changes = []
    event_ids = {}
    links = []
    for key, items in actions.items():
        origin = batch[key]
        receipt = []
        # Two readers may answer one question in the same batch. Commit the
        # location and question together only while that question is still open.
        question_code = next((item['目标'] for item in items if item.get('答复进度')), None)
        if question_code:
            original = targets[question_code]
            live = db.execute('select active,version from field_facts where id=?',(original['id'],)).fetchone()
            if not live['active'] or live['version'] != original['version'] or origin['captured'] < original['captured']:
                receipt.append({'操作':'补记当时','目标':original['id'],'依据':[origin['id']]})
                items = []
        for item in items:
            op = item['操作']
            target = targets.get(item.get('目标'))
            cited = [batch[c] for c in dict.fromkeys(item['依据'])]
            if key not in item['依据']:
                raise ValueError('处置须引用本条材料')
            basis = list(dict.fromkeys(i for r in cited for i in r.get('members', [r['id']])))
            stamp = max(r['captured'] for r in cited)
            receipt.append({'操作': op, '目标': target['id'] if target else None, '依据': basis})
            if op == '不写':
                continue
            if item['依据性质'] == '自述' and all(
                r['source'] in ('人物', '快看', '慢看', '固定场景') for r in cited
            ):
                raise ValueError('自述须引用人物原话。画面和人体框只能提供观察、识别或推测依据。')
            if item['细项'].get('在场') == '确认离场' and all(
                r['source'] == '人物' and json.loads(r['meta']).get('tracks') for r in cited
            ):
                raise ValueError('人体检测只提供识别结果和可见性；确认离场须另引对应证据')
            if item['类别'] == '人物现况' and op in ('新增', '补充', '修正', '待核') and only_track_number(item['对象']):
                raise ValueError('人物对象须有外观、位置或有据的称呼。只有轨迹代号时可不写。')
            if not target and item['类别'] == '人物现况' and all(r['source'] in ('快看', '慢看') for r in cited):
                if item['细项'].get('在场') == '确认离场' and len(frame_refs(cited)) < 2:
                    raise ValueError('新出现的人物只有一帧视觉依据，无法确认其已经离场。')
                phrase = item['对象'].strip()
                if (not item.get('视觉人物依据') and
                        (not phrase or not any(phrase in r['text'] for r in cited))):
                    raise ValueError('新人物的对象请摘录原描述中指向此人的连续短语，已有对应人物请指向旧项。')
            if op in ('修正', '补充', '刷新', '撤回', '已解决') and not target:
                raise ValueError('变更缺少原条目')
            if op == '新增' and target or target and target['kind'] != item['类别']:
                raise ValueError('事实类别或新增目标无效')
            question_sources = [json.loads(r['meta']).get('feedback', {}) for r in cited]
            answers = {f['target'] for f in question_sources if f.get('kind') in ('部分解决', '已解决')}
            if item['类别'] == '疑问' and answers and target and target['id'] not in answers:
                raise ValueError('答复只能处置对应疑问')
            if op == '已解决' and item['类别'] != '疑问':
                raise ValueError('已解决须引用原疑问')
            if target:
                current = db.execute('select * from field_facts where id=?', (target['id'],)).fetchone()
                if not current['active'] or stamp < current['captured']:
                    receipt[-1]['处置'] = '补记当时'
                    changes.append(
                        {
                            '处置': '补记当时',
                            '类别': current['kind'],
                            '对象': current['owner'],
                            '事实': target['id'],
                            '内容': item['内容'],
                            '依据': basis,
                            '时刻': stamp, '前段': item.get('前段'), '轨迹对应': item.get('轨迹对应'),
                        }
                    )
                    continue
            seen = stamp if item['实见人体'] and item['类别'] == '人物现况' else None
            first_seen = min(r.get('start', r['captured']) for r in cited) if seen else None
            if target:
                updated = op not in ('刷新', '撤回', '已解决')
                measurement = op == '刷新' and current['kind'] == TRACK_KIND
                text = item['内容'] if updated or measurement else current['text']
                if op == '补充' and item.get('追加'):
                    addition = text.strip()
                    text = current['text']
                    if addition and addition not in text:
                        text = text.rstrip('。') + '。' + addition
                        if len(text) > 260:
                            raise ValueError('追加后的事实超过260字，请用修正提交保留已有要点的完整短句')
                owner = item['对象'] if updated else current['owner']
                gap = item['缺口'] if updated else current['gap']
                merged = list(dict.fromkeys([*json.loads(current['sources']), *basis]))
                db.execute(
                    """update field_facts set version=?,owner=?,text=?,gap=?,captured=?,
                      first_seen=coalesce(first_seen,?),last_seen=coalesce(?,last_seen),sources=?,active=? where id=?""",
                    (
                        number,
                        owner,
                        text,
                        gap,
                        stamp,
                        first_seen,
                        seen,
                        pack(merged[-32:]),
                        int(op not in ('撤回', '已解决')),
                        target['id'],
                    ),
                )
                ident = target['id']
            else:
                if not item['内容'].strip():
                    raise ValueError('新增认识为空')
                ident = db.execute(
                    'insert into field_facts(subject,session,version,kind,owner,text,gap,captured,first_seen,last_seen,sources,active) values(?,?,?,?,?,?,?,?,?,?,?,1)',
                    (
                        subject,
                        session,
                        number,
                        item['类别'],
                        item['对象'],
                        item['内容'],
                        item['缺口'],
                        stamp,
                        first_seen,
                        seen,
                        pack(basis),
                    ),
                ).lastrowid
            if not target or updated:
                db.execute(
                    'update field_facts set details=?,basis_type=? where id=?',
                    (pack(item['细项']), item['依据性质'], ident),
                )
            if item.get('选中原句') or not target or updated:
                selected = item.get('选中原句', [])
                if target and op in ('刷新','补充'):
                    previous_quotes = json.loads(current['selected_quotes'])
                    selected = [*previous_quotes, *(q for q in selected if q not in previous_quotes)]
                db.execute('update field_facts set selected_quotes=? where id=?',(pack(selected[-8:]),ident))
            if binding := item.get('轨迹对应'):
                db.execute('update field_facts set track_binding=? where id=?', (pack(binding),ident))
            if slot := item.get('本批经过'):
                event_ids.setdefault(slot, []).append(ident)
            if item['类别'] == '经过':
                event_ids.setdefault(key, []).append(ident)
            links.extend((ident, ref) for ref in item['关联经过'])
            if item['类别'] == '疑问' and target:
                progress = next(
                    (
                        f.get('kind')
                        for f in question_sources
                        if f.get('target') == ident and f.get('kind') == '部分解决'
                    ),
                    None,
                )
                progress = item.get('答复进度', progress)
                if op == '已解决' or progress and updated:
                    db.execute(
                        'update field_facts set question_state=? where id=?',
                        ('已解决' if op == '已解决' else progress, ident),
                    )
            receipt[-1]['目标'] = ident
            db.executemany(
                'insert or ignore into field_fact_evidence values(?,?)', [(ident, i) for i in basis]
            )
            saved = dict(db.execute('select * from field_facts where id=?', (ident,)).fetchone())
            db.execute(
                'insert or replace into field_fact_history values(?,?,?,?,?,?)',
                (subject, session, ident, number, stamp, pack(saved)),
            )
            changes.append(
                {
                    '处置': op,
                    '事实': ident,
                    '类别': saved['kind'],
                    '对象': saved['owner'],
                    '内容': saved['text'],
                    '缺口': saved['gap'],
                    '依据': basis,
                    '时刻': stamp,
                    '快照': saved,
                    '前段': item.get('前段'), '轨迹对应': item.get('轨迹对应'),
                }
            )
        db.executemany(
            "update field_inputs set done=1,receipt=?,last_error='',retry=0 where id=?",
            [(pack(receipt), i) for i in origin.get('members', [origin['id']])],
        )
    for ident, ref in links:
        related = [targets[ref]['id']] if ref in targets else event_ids.get(ref, [])
        for event in related:
            if event != ident:
                db.execute('insert or ignore into field_event_links values(?,?)', (ident, event))
    if changes:
        for change in changes:
            if change['类别']=='经过' and db.execute(
                "select 1 from field_event_links l join field_facts p on p.id=l.fact where l.event=? "
                "and p.kind='人物现况' and json_extract(p.track_binding,'$.state')='待核' limit 1", (change['事实'],)
            ).fetchone():
                change['参与者待核'] = True
        continuity.save(db, subject, session, number, changes)
        db.execute(
            'insert into field_versions values(?,?,?,?,?,?)',
            (
                subject,
                number,
                session,
                time(),
                pack(changes),
                pack([i for r in batch.values() for i in r.get('members', [r['id']])]),
            ),
        )
    return True
