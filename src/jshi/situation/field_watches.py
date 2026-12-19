"""Independent follow-up/watch ledger mounted under EnvironmentField."""

import json
import re
from time import time

from .field_protocol import checked

OPEN = '留心中'
READY = '待兑现'
DONE = '已兑现'
CANCELLED = '已取消'
EXPIRED = '已过期'
ACTIVE_STATUSES = (OPEN, READY)

SIGNAL_VISUAL = '视觉'
SIGNAL_DIALOGUE = '对话'
SIGNAL_TIME = '时间'
VALID_SIGNALS = (SIGNAL_VISUAL, SIGNAL_DIALOGUE, SIGNAL_TIME)

DEFAULT_TTL_SECONDS = 1800.0
MAX_ACTIVE_PER_SESSION = 6
MAX_PROGRESS_ENTRIES = 6

WATCH_ACTION_NOTE = (
    '本轮答应稍后跟进或等条件满足再行动，在“留心”列表同轮新增，已有同项按W编号更新。'
    '写清对象、触发条件的先后顺序和要做的事。按条件选视觉、对话或时间，等画面变化时关注信号选视觉。'
    '仅有疑问时不新增。已履行或撤销的按编号提交兑现或取消。普通对话省略。'
)

WATCH_EVAL_INSTRUCTION = (
    '根据“本批新线索”和“当前环境场简况”，评估“当前留心事项”里的每条留心事项。'
    '按事项指定的触发条件和已收集进展分阶段判断：若条件包含多个前后步骤且只完成前段，'
    '把阶段变化记入进展并保持“继续留心”；只有当已收集进展与本批新线索共同满足完整触发条件时，'
    '才选“条件已成熟”。若新线索表明该事已不再需要或已作废，选“已无需再办”。'
    '与某项无关时保持“继续留心”且进展留空。只输出符合格式的JSON。'
)

_WATCH_ID_RE = re.compile(r'W?(\d+)')
_READY_CUE_PREFIX = '【留心事项条件已成熟】'


def initialize(db):
    db.executescript(
        """
        create table if not exists field_watches(
            id integer primary key autoincrement,
            subject text not null,
            session text not null,
            status text not null,
            origin text not null,
            owner text not null default '',
            goal text not null,
            condition text not null,
            trigger_kinds text not null,
            due_at real,
            progress text not null default '[]',
            created_at real not null,
            updated_at real not null,
            expires_at real not null
        );
        create index if not exists idx_field_watches_active
            on field_watches(subject, session, status, updated_at);
        """
    )


def _pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _loads_list(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def parse_watch_id(ref):
    if isinstance(ref, int) and ref > 0:
        return ref
    if not isinstance(ref, str):
        return None
    m = _WATCH_ID_RE.fullmatch(ref.strip())
    return int(m.group(1)) if m else None


def extract_watch_id(text):
    """Extract numeric watch id from a 【留心事项条件已成熟】 wakeup cue."""
    if not isinstance(text, str) or _READY_CUE_PREFIX not in text:
        return None
    match = re.search(r'"留心编号"\s*:\s*"?(W?\d+)"?', text)
    return parse_watch_id(match.group(1)) if match else None


def watch_action_schema(active_refs=()):
    id_prop = {'type': 'string', 'maxLength': 16}
    if active_refs:
        id_prop['description'] = '已有编号，如 ' + '、'.join(str(r) for r in active_refs[:6])
    return {
        'type': 'array',
        'maxItems': 3,
        'items': {
            'type': 'object',
            'properties': {
                '操作': {'type': 'string', 'enum': ['新增', '更新', '兑现', '取消']},
                '编号': id_prop,
                '要做的事': {'type': 'string', 'maxLength': 80},
                '触发条件': {'type': 'string', 'maxLength': 100},
                '关注信号': {
                    'type': 'array',
                    'items': {'type': 'string', 'enum': list(VALID_SIGNALS)},
                    'minItems': 1,
                    'maxItems': 3,
                },
                '对象': {'type': 'string', 'maxLength': 40},
                '多少秒后': {'type': 'number', 'minimum': 1, 'maximum': 86400},
                '进展': {'type': 'string', 'maxLength': 80},
            },
            'required': ['操作'],
            'additionalProperties': False,
        },
    }


def watch_eval_schema(watch_codes):
    codes = list(watch_codes)
    return {
        'name': 'field_watch_evaluation',
        'strict': True,
        'schema': {
            'type': 'object',
            'properties': {
                '评估': {
                    'type': 'array',
                    'minItems': len(codes),
                    'maxItems': len(codes),
                    'items': {
                        'type': 'object',
                        'properties': {
                            '编号': {'type': 'string', 'enum': codes},
                            '状态': {'type': 'string', 'enum': ['继续留心', '条件已成熟', '已无需再办']},
                            '进展': {'type': 'string', 'maxLength': 80},
                            '原因': {'type': 'string', 'maxLength': 80},
                        },
                        'required': ['编号', '状态', '进展', '原因'],
                        'additionalProperties': False,
                    },
                }
            },
            'required': ['评估'],
            'additionalProperties': False,
        },
    }


def _row_to_dict(row, *, now=None):
    due_at = row['due_at']
    status = row['status']
    if now is not None and status == OPEN and due_at is not None and float(due_at) <= float(now):
        status = READY
    return {
        'id': int(row['id']),
        'subject': row['subject'],
        'session': row['session'],
        'status': status,
        'persisted_status': row['status'],
        'origin': row['origin'],
        'owner': row['owner'] or '',
        'goal': row['goal'],
        'condition': row['condition'],
        'trigger_kinds': [s for s in _loads_list(row['trigger_kinds']) if s in VALID_SIGNALS],
        'due_at': float(due_at) if due_at is not None else None,
        'progress': _loads_list(row['progress']),
        'created_at': float(row['created_at']),
        'updated_at': float(row['updated_at']),
        'expires_at': float(row['expires_at']),
    }


def expire_stale(db, subject=None, session=None, *, now=None):
    """Expire overdue active watches. Must run inside a write transaction."""
    ts = float(time() if now is None else now)
    if subject and session:
        cur = db.execute(
            "update field_watches set status=?, updated_at=? "
            "where subject=? and session=? and status in (?,?) and expires_at<=?",
            (EXPIRED, ts, subject, session, OPEN, READY, ts),
        )
    elif subject:
        cur = db.execute(
            "update field_watches set status=?, updated_at=? "
            "where subject=? and status in (?,?) and expires_at<=?",
            (EXPIRED, ts, subject, OPEN, READY, ts),
        )
    else:
        cur = db.execute(
            "update field_watches set status=?, updated_at=? "
            "where status in (?,?) and expires_at<=?",
            (EXPIRED, ts, OPEN, READY, ts),
        )
    return cur.rowcount


def promote_due_time_watches(db, subject=None, session=None, *, now=None):
    """Promote open time-triggered watches whose due_at has arrived. Write transaction required."""
    ts = float(time() if now is None else now)
    if subject and session:
        rows = db.execute(
            "select id,subject,session,progress from field_watches "
            "where subject=? and session=? and status=? and due_at is not null and due_at<=? and expires_at>?",
            (subject, session, OPEN, ts, ts),
        ).fetchall()
    else:
        rows = db.execute(
            "select id,subject,session,progress from field_watches "
            "where status=? and due_at is not null and due_at<=? and expires_at>?",
            (OPEN, ts, ts),
        ).fetchall()
    promoted = []
    for row in rows:
        prog = _append_progress(_loads_list(row['progress']), '已到约定时间', ts)
        db.execute(
            "update field_watches set status=?, progress=?, updated_at=? where id=? and status=?",
            (READY, _pack(prog), ts, row['id'], OPEN),
        )
        pair = (row['subject'], row['session'])
        if pair not in promoted:
            promoted.append(pair)
    return promoted


def list_active(db, subject, session, *, now=None):
    """Read-only safe active watches for (subject, session), reflecting virtual due_at promotion."""
    if not subject or not session:
        return []
    ts = float(time() if now is None else now)
    rows = db.execute(
        "select * from field_watches where subject=? and session=? and status in (?,?) and expires_at>? "
        "order by case when status=? then 0 else 1 end, updated_at desc, id desc",
        (subject, session, OPEN, READY, ts, READY),
    ).fetchall()
    result = [_row_to_dict(r, now=ts) for r in rows]
    result.sort(key=lambda w: (0 if w['status'] == READY else 1, -w['updated_at'], -w['id']))
    return result


def ready_watches(db, subject, session, *, now=None):
    """Read-only safe list of mature (待兑现) watches."""
    ts = float(time() if now is None else now)
    return [w for w in list_active(db, subject, session, now=ts) if w['status'] == READY]


def format_for_prompt(rows, *, now=None):
    ts = float(time() if now is None else now)
    out = {}
    for w in rows:
        entry = {
            '状态': w['status'],
            '要做的事': w['goal'],
            '触发条件': w['condition'],
            '关注信号': w['trigger_kinds'],
        }
        if w.get('owner'):
            entry['对象'] = w['owner']
        notes = [p.get('note') for p in (w.get('progress') or ()) if isinstance(p, dict) and p.get('note')]
        if notes:
            entry['已收集进展'] = notes[-4:]
        if w.get('due_at') is not None:
            entry['距到期秒'] = round(max(0.0, float(w['due_at']) - ts), 1)
        out[f'W{w["id"]}'] = entry
    return out


def _append_progress(existing, note, ts):
    cleaned = ' '.join(str(note or '').split())[:80]
    items = [p for p in (existing or []) if isinstance(p, dict) and p.get('note')]
    if cleaned and (not items or items[-1].get('note') != cleaned):
        items.append({'at': round(float(ts), 1), 'note': cleaned})
    return items[-MAX_PROGRESS_ENTRIES:]


def _normalize_signals(raw_signals, has_due):
    signals = []
    if isinstance(raw_signals, (list, tuple)):
        for s in raw_signals:
            if s in VALID_SIGNALS and s not in signals:
                signals.append(s)
    if not signals:
        signals = [SIGNAL_TIME] if has_due else [SIGNAL_VISUAL, SIGNAL_DIALOGUE]
    elif has_due and SIGNAL_TIME not in signals:
        signals.append(SIGNAL_TIME)
    return signals


def resolve_watch(db, subject, session, watch_id, *, status=DONE, note='', now=None):
    """Transition an active watch to 已兑现 or 已取消. Write transaction required."""
    if not subject or not session or not watch_id or status not in (DONE, CANCELLED):
        return False
    ts = float(time() if now is None else now)
    row = db.execute(
        "select id, progress from field_watches where id=? and subject=? and session=? and status in (?,?)",
        (int(watch_id), subject, session, OPEN, READY),
    ).fetchone()
    if not row:
        return False
    prog = _append_progress(_loads_list(row['progress']), note, ts) if note else _loads_list(row['progress'])
    db.execute(
        "update field_watches set status=?, progress=?, updated_at=? where id=?",
        (status, _pack(prog), ts, int(watch_id)),
    )
    return True


def apply_actions(db, subject, session, actions, *, origin='', now=None):
    """Apply model-emitted watch actions inside a write transaction. Returns (changed, became_ready)."""
    if not subject or not session or not actions:
        return (False, False)
    ts = float(time() if now is None else now)
    expire_stale(db, subject, session, now=ts)
    changed = False
    became_ready = False

    for raw in actions[:3]:
        if not isinstance(raw, dict):
            continue
        op = str(raw.get('操作') or '').strip()
        if op not in ('新增', '更新', '兑现', '取消'):
            continue
        owner = ' '.join(str(raw.get('对象') or '').split())[:40]
        goal = ' '.join(str(raw.get('要做的事') or '').split())[:80]
        condition = ' '.join(str(raw.get('触发条件') or '').split())[:100]
        note = ' '.join(str(raw.get('进展') or '').split())[:80]
        delay_s = raw.get('多少秒后')
        due_at = None
        if isinstance(delay_s, (int, float)) and not isinstance(delay_s, bool) and delay_s > 0:
            due_at = ts + min(max(float(delay_s), 1.0), 86400.0)

        if op in ('兑现', '取消'):
            wid = parse_watch_id(raw.get('编号'))
            if wid is None and goal:
                match = db.execute(
                    "select id from field_watches where subject=? and session=? and status in (?,?) and goal=? order by id desc limit 1",
                    (subject, session, OPEN, READY, goal),
                ).fetchone()
                wid = int(match['id']) if match else None
            if wid is not None:
                target_status = DONE if op == '兑现' else CANCELLED
                if resolve_watch(db, subject, session, wid, status=target_status, note=note or op, now=ts):
                    changed = True
            continue

        if op == '更新':
            wid = parse_watch_id(raw.get('编号'))
            if wid is None:
                continue
            row = db.execute(
                "select * from field_watches where id=? and subject=? and session=? and status in (?,?)",
                (wid, subject, session, OPEN, READY),
            ).fetchone()
            if not row:
                continue
            new_goal = goal or row['goal']
            new_cond = condition or row['condition']
            new_owner = owner or row['owner']
            new_due = due_at if due_at is not None else row['due_at']
            raw_sig = raw.get('关注信号')
            new_signals = (
                _normalize_signals(raw_sig, new_due is not None)
                if raw_sig
                else _normalize_signals(_loads_list(row['trigger_kinds']), new_due is not None)
            )
            prog = _append_progress(_loads_list(row['progress']), note, ts) if note else _loads_list(row['progress'])
            expires_at = max(float(row['expires_at']), ts + DEFAULT_TTL_SECONDS, (new_due + 300.0) if new_due else 0.0)
            new_status = READY if (row['status'] == READY or (new_due is not None and new_due <= ts)) else OPEN
            db.execute(
                "update field_watches set owner=?, goal=?, condition=?, trigger_kinds=?, due_at=?, progress=?, "
                "status=?, updated_at=?, expires_at=? where id=?",
                (new_owner, new_goal, new_cond, _pack(new_signals), new_due, _pack(prog), new_status, ts, expires_at, wid),
            )
            if new_status == READY and row['status'] != READY:
                became_ready = True
            changed = True
            continue

        # op == '新增'
        if not goal:
            continue
        if not condition:
            if due_at is not None:
                condition = f'约{int(round(due_at - ts))}秒后'
            else:
                continue
        signals = _normalize_signals(raw.get('关注信号'), due_at is not None)
        dup = db.execute(
            "select id, progress, due_at, expires_at, status from field_watches "
            "where subject=? and session=? and status in (?,?) and goal=? and condition=? limit 1",
            (subject, session, OPEN, READY, goal, condition),
        ).fetchone()
        if dup:
            prog = _append_progress(_loads_list(dup['progress']), note, ts) if note else _loads_list(dup['progress'])
            merged_due = due_at if due_at is not None else dup['due_at']
            expires_at = max(float(dup['expires_at']), ts + DEFAULT_TTL_SECONDS, (merged_due + 300.0) if merged_due else 0.0)
            db.execute(
                "update field_watches set owner=?, trigger_kinds=?, due_at=?, progress=?, updated_at=?, expires_at=? where id=?",
                (owner or '', _pack(signals), merged_due, _pack(prog), ts, expires_at, dup['id']),
            )
            changed = True
            continue

        active_rows = db.execute(
            "select id, status from field_watches where subject=? and session=? and status in (?,?) "
            "order by updated_at asc, id asc",
            (subject, session, OPEN, READY),
        ).fetchall()
        while len(active_rows) >= MAX_ACTIVE_PER_SESSION:
            victim = next((r for r in active_rows if r['status'] == OPEN), active_rows[0])
            db.execute("update field_watches set status=?, updated_at=? where id=?", (EXPIRED, ts, victim['id']))
            active_rows = [r for r in active_rows if r['id'] != victim['id']]

        status = READY if (due_at is not None and due_at <= ts) else OPEN
        prog = _append_progress([], note, ts) if note else []
        expires_at = max(ts + DEFAULT_TTL_SECONDS, (due_at + 300.0) if due_at else 0.0)
        db.execute(
            "insert into field_watches(subject,session,status,origin,owner,goal,condition,trigger_kinds,due_at,progress,"
            "created_at,updated_at,expires_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (subject, session, status, str(origin or '系统'), owner, goal, condition, _pack(signals), due_at,
             _pack(prog), ts, ts, expires_at),
        )
        if status == READY:
            became_ready = True
        changed = True

    return (changed, became_ready)


def _batch_signals(batch):
    signals = set()
    for row in batch.values():
        src = row.get('source', '')
        if src in ('快看', '慢看', '人物', '固定场景'):
            signals.add(SIGNAL_VISUAL)
        elif src == '交谈陈述':
            signals.add(SIGNAL_DIALOGUE)
    return signals


def field_summary_for_watches(facts, max_items=6):
    summary = {}
    for row in (facts or [])[:max_items]:
        kind = row.get('kind', '')
        owner = row.get('owner', '')
        key = f'{kind}·{owner}' if owner else kind
        summary[key] = (row.get('text') or '')[:140]
    return summary


def evaluate_watches(store, subject, session, ask, *, batch, metas, field_summary, now=None):
    """Evaluate open watches against newly arrived batch clues. Zero LLM cost when no matching watches exist."""
    if not subject or not session or not batch or ask is None:
        return (False, False)
    signals = _batch_signals(batch)
    if not signals:
        return (False, False)
    ts = float(time() if now is None else now)
    with store._transaction() as db:
        active = list_active(db, subject, session, now=ts)
    candidates = [
        w for w in active
        if w['persisted_status'] == OPEN
        and w['status'] == OPEN
        and (set(w['trigger_kinds']) & signals)
    ]
    if not candidates:
        return (False, False)

    from . import field_tracks
    latest = max(float(r['captured']) for r in batch.values())
    clues = []
    for key, row in batch.items():
        meta = metas.get(key) or {}
        text = (row.get('text') or '').strip()
        if row.get('source') == '人物' and meta.get('tracks') and field_tracks.anonymous(meta):
            text = field_tracks.observation(meta['tracks'])
        if not text:
            continue
        clues.append({
            '来源': row.get('source', ''),
            '相对批末秒': round(float(row['captured']) - latest, 1),
            '内容': text[:300],
        })
    if not clues:
        return (False, False)

    watch_map = {f'W{w["id"]}': w for w in candidates}
    material = {
        '当前留心事项': format_for_prompt(candidates, now=ts),
        '当前环境场简况': field_summary or {},
        '本批新线索': clues,
    }
    schema = watch_eval_schema(list(watch_map))
    result = checked(ask, WATCH_EVAL_INSTRUCTION, material, schema)

    any_updated = False
    any_ready = False
    eval_ts = float(time() if now is None else now)
    with store._transaction(write=True) as db:
        for item in result.get('评估', ()):
            code = item.get('编号')
            watch = watch_map.get(code)
            if not watch:
                continue
            verdict = item.get('状态')
            note = (item.get('进展') or '').strip()
            row = db.execute(
                "select status, progress from field_watches where id=? and status=?",
                (watch['id'], OPEN),
            ).fetchone()
            if not row:
                continue
            old_prog = _loads_list(row['progress'])
            new_prog = _append_progress(old_prog, note, eval_ts) if note else old_prog
            if verdict == '条件已成熟':
                if not note and item.get('原因'):
                    new_prog = _append_progress(new_prog, item['原因'], eval_ts)
                db.execute(
                    "update field_watches set status=?, progress=?, updated_at=? where id=?",
                    (READY, _pack(new_prog), eval_ts, watch['id']),
                )
                any_updated = True
                any_ready = True
            elif verdict == '已无需再办':
                if not note and item.get('原因'):
                    new_prog = _append_progress(new_prog, item['原因'], eval_ts)
                db.execute(
                    "update field_watches set status=?, progress=?, updated_at=? where id=?",
                    (CANCELLED, _pack(new_prog), eval_ts, watch['id']),
                )
                any_updated = True
            elif new_prog != old_prog:
                db.execute(
                    "update field_watches set progress=?, updated_at=? where id=?",
                    (_pack(new_prog), eval_ts, watch['id']),
                )
                any_updated = True
    return (any_updated, any_ready)
