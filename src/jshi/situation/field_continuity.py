"""Capture-time continuity for the environment field; original identifiers stay in storage."""
from datetime import datetime
import json

from jshi.core.params import period_change_chars
from .budget import cost

WINDOW = 30 * 60
LIMIT = 8
CHAR_LIMIT = 900
PERSON_GAP = '此处所见动作与所指人物的归属待核。回答某个特定的人是否完成此动作时，两者须分别说明。'


def initialize(db):
    migrate = not db.execute("select 1 from sqlite_master where type='table' and name='field_changes'").fetchone()
    db.execute('''create table if not exists field_changes(
        id integer primary key, subject text, session text, version integer, fact integer, at real,
        kind text, op text, owner text, content text, gap text, previous integer, binding text)''')
    if 'retracted' not in {row[1] for row in db.execute('pragma table_info(field_changes)')}:
        db.execute("alter table field_changes add column retracted text not null default ''")
    db.execute('create index if not exists field_changes_time on field_changes(subject,session,at,id)')
    db.execute('create index if not exists field_changes_fact on field_changes(fact,at,id)')
    if migrate:
        for version in db.execute('select * from field_versions order by subject,version'):
            save(db, version['subject'], version['session'], version['version'], json.loads(version['changes']))


def save(db, subject, session, version, changes):
    for change in changes:
        if change.get('处置') == '刷新' or not change.get('事实'):
            continue
        previous = change.get('前段')
        binding = change.get('轨迹对应') or {}
        if not previous and binding.get('state') != '待核':
            prior = db.execute('''select id from field_changes where fact=? and subject=? and session=? and at<=?
                                  order by at desc,id desc limit 1''',
                               (change['事实'],subject,session,change['时刻'])).fetchone()
            previous = prior[0] if prior else None
        gap = change.get('缺口','')
        if change.get('参与者待核'):
            gap = (gap + ' ' + PERSON_GAP).strip()
        db.execute('''insert into field_changes(subject,session,version,fact,at,kind,op,owner,content,gap,previous,binding,retracted)
                      values(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (subject, session, version, change['事实'], change['时刻'], change['类别'], change['处置'],
                    change['对象'], change['内容'], gap, previous,
                    json.dumps(change.get('轨迹对应'), ensure_ascii=False), change.get('纠正旧词', '')))


def _select_changes(rows, limit):
    """Give distinct facts and reversals room before repeated updates."""
    if len(rows) <= limit:
        return rows
    by_fact = {}
    for row in rows:
        by_fact.setdefault(row['fact'], []).append(row)
    latest = [group[-1] for group in by_fact.values()]
    def priority(row):
        return (row['op'] in ('撤回', '已解决', '修正'), row['at'], row['id'])
    selected = {rows[-1]['id']}
    for candidates in (sorted(latest, key=priority, reverse=True),
                       (group[0] for group in by_fact.values()),
                       sorted(rows, key=priority, reverse=True)):
        for row in candidates:
            if len(selected) == limit:
                break
            selected.add(row['id'])
    return [r for r in rows if r['id'] in selected]


def _trim_text(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + '…'


def recent(db, subject, session, at, targets=None, *, char_limit=None):
    """Bound the chronological view while retaining all original changes in storage."""
    cap = period_change_chars() if char_limit is None else char_limit
    rows = list(db.execute('''select * from field_changes where subject=? and session=? and at between ? and ?
                              and kind!='人体轨迹取样' order by at,id''', (subject,session,at-WINDOW,at)))
    from .field_places import last_boundary
    from .field_journal import _ROOM_KINDS
    from .place_segments import anonymous_scene_item, is_place_question, local_scene_facts
    if rows and (boundary := last_boundary(db, subject, session, at)):
        local = local_scene_facts(db, subject, session, [
            r['fact'] for r in rows if r['at'] < boundary and anonymous_scene_item(r['kind'], r['owner'])])
        rows = [r for r in rows if r['at'] >= boundary or not (
            r['fact'] in local or
            r['kind'] in _ROOM_KINDS or r['kind'] == '疑问' and is_place_question(r['owner'], r['content']))]
    total = len(rows)
    # Apply only corrections already known at this cutoff. Historical reads
    # before the correction and other facts mentioning the same object survive.
    retracted = {}
    visible = []
    for row in reversed(rows):
        if not (row['retracted'] and row['op'] == '撤回') and not any(
                term in row['content'] or term in row['owner'] or term in row['gap']
                for term in retracted.get(row['fact'], ())):
            visible.append(row)
        if row['retracted']:
            retracted.setdefault(row['fact'], set()).add(row['retracted'])
    selected = _select_changes(visible[::-1], LIMIT)
    facts = {row['id']:key for key,row in (targets or {}).items()}
    cutoff = datetime.fromtimestamp(at).strftime('%m-%d %H:%M:%S')

    def _pack_period(chosen):
        refs = {f'H{i}':dict(row) for i,row in enumerate(chosen,1)}
        codes = {row['id']:key for key,row in refs.items()}
        items = {}
        for code, row in refs.items():
            item = {'距批末秒':round(row['at']-at,1), '类别':row['kind'], '对象':row['owner'],
                    '变化':row['content'], '处置':row['op']}
            if row['gap']:
                item['缺口'] = row['gap']
            if row['fact'] in facts:
                item['旧项'] = facts[row['fact']]
            if row['previous']:
                item['前段'] = codes.get(row['previous'],'更早记录')
            if binding := json.loads(row['binding'] or 'null'):
                item['轨迹对应'] = describe_binding(binding)
            items[code] = item
        return {'窗口秒':WINDOW, '截至':cutoff, '变化':items, '另存变化数':total-len(chosen)}, refs

    period, refs = _pack_period(selected)
    if cap and cap > 0 and cost(period) > cap:
        compacted = [
            {
                **dict(row),
                'content': _trim_text(row['content'] or '', 60),
                'gap': _trim_text(row['gap'] or '', 40),
            }
            for row in selected
        ]
        period, refs = _pack_period(compacted)
        while len(compacted) > 1 and cost(period) > cap:
            drop_idx = next(
                (i for i, row in enumerate(compacted[:-1]) if row['op'] not in ('撤回', '已解决', '修正')),
                0,
            )
            compacted.pop(drop_idx)
            period, refs = _pack_period(compacted)
    return period, refs


def describe_binding(binding):
    value = {'状态':binding['state'], '依据':binding['reason']}
    if segment := binding.get('segment'):
        value.update(轨迹=f"T{segment['track']}", 从=datetime.fromtimestamp(segment['from']).strftime('%m-%d %H:%M:%S'),
                     至=datetime.fromtimestamp(segment['to']).strftime('%m-%d %H:%M:%S'))
    if binding.get('alternatives'):
        value['待核时段'] = [{'轨迹':f"T{s['track']}",'从':datetime.fromtimestamp(s['from']).strftime('%m-%d %H:%M:%S'),
                           '至':datetime.fromtimestamp(s['to']).strftime('%m-%d %H:%M:%S')} for s in binding['alternatives']]
    return value


def candidates(paths):
    """Bind each option to one observation interval, including its exact measurement frames."""
    segments, labels, by_input = {}, {}, {}
    for ref, path in paths.items():
        for part in path.get('segments', ()):
            signature = (part['run'], part['track'], part['start'], part['from'], part['to'], part['conflict'])
            code = labels.setdefault(signature, f'S{len(labels)+1}')
            segments[code] = part
            options = by_input.setdefault(ref, [])
            if code not in options:
                options.append(code)
    return segments, by_input


def show_segments(segments, at):
    return {code:{'轨迹':f"T{r['track']}", '距批末起止秒':[round(r['from']-at,1),round(r['to']-at,1)],
                  '画面中心百分比':r['points'], '前后归属':'待核' if r['conflict'] else '按本段核对'}
            for code,r in segments.items()}
