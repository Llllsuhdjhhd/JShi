"""Independent follow-up/watch ledger mounted under EnvironmentField."""

import json
import logging
import re
from time import time

from .field_protocol import checked

OPEN = '留心中'
READY = '待兑现'
DONE = '已兑现'
PROMPTED = '已补说'
CANCELLED = '已取消'
EXPIRED = '已过期'
ACTIVE_STATUSES = (OPEN, READY)

SIGNAL_VISUAL = '视觉'
SIGNAL_DIALOGUE = '对话'
SIGNAL_TIME = '时间'
VISUAL_SOURCES = ('快看', '慢看', '人物', '固定场景')
VALID_SIGNALS = (SIGNAL_VISUAL, SIGNAL_DIALOGUE, SIGNAL_TIME)

DEFAULT_TTL_SECONDS = 1800.0
CURRENT_POINTER_SECONDS = 60.0
PROMPT_LIMIT = 6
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
    columns = {r[1] for r in db.execute('pragma table_info(field_watches)')}
    if 'revision' not in columns:
        db.execute('alter table field_watches add column revision integer not null default 1')
    if 'delivery_id' not in columns:
        db.execute("alter table field_watches add column delivery_id text not null default ''")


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


def return_fragment(text):
    return bool(re.search(r'(回来|回去|回到.{0,6})(时|的时候|后)?[，, ]*你(要|就|记得|帮我)?$',
                          text.strip().rstrip('，。！？…,.!? ')))


def completed_actions(actions, completeness, words, *, continuation_owner=''):
    """Never infer the missing request after “等我回来，你…”. Keep explicit speech conditions."""
    text = ''.join(words).strip().rstrip('，。！？…,.!? ')
    if completeness == 'incomplete' or return_fragment(text):
        return ()
    if (not re.search(r'(打个?招呼|问候我|跟我说声你好)', text)
            or re.search(r'(开口|说话|出声|听到|叫你|我说|不要|别|等我喊)', text)):
        return actions
    if (continuation_owner and not actions and len(words) == 2 and return_fragment(words[0])
            and re.fullmatch(r'你?(?:就|要|记得|尽快|赶紧|先|主动|马上|立刻|请|可以|帮我|跟我|向我|和我|给我|[，, ])*打个?招呼[啊呀吧哦。！!，, ]*(?:好不好|可以吗|行吗)?[？?。！! ]*', words[-1])):
        return [dict(操作='新增', 对象=continuation_owner, 要做的事='对方回来时主动打招呼',
                     触发条件='对方离开后重新出现在画面中', 关注信号=[SIGNAL_VISUAL])]
    normalized = []
    for item in actions or ():
        if (item.get('操作') in ('新增','更新') and not item.get('多少秒后')
                and re.search(r'回来|返回|回到|再次出现', item.get('触发条件','') + text)
                and re.search(r'问候|招呼', item.get('要做的事',''))):
            item = dict(item, 触发条件='对方离开后重新出现在画面中', 关注信号=[SIGNAL_VISUAL])
        normalized.append(item)
    return normalized


def visual_greeting(goal, signals):
    """Identify a greeting for review, without deciding its condition or recipient."""
    return signals == [SIGNAL_VISUAL] and any(word in goal for word in ('招呼', '问候', '问好'))


def speech_actions(actions, snapshot, wake_context=''):
    """Separate a spoken fulfillment from edits, retaining the version shown to the model."""
    revisions = ((snapshot or {}).get('field_state') or {}).get('watch_revisions', {})
    refs = {}
    cue = extract_watch_id(wake_context)
    if cue:
        version = re.search(r'"条件版本"\s*:\s*(\d+)', wake_context)
        refs[cue] = int(version[1]) if version else 1
    edits = []
    for item in actions or ():
        if not isinstance(item, dict):
            continue
        wid = parse_watch_id(item.get('编号'))
        if str(item.get('操作') or '').strip() == '兑现':
            if wid:
                refs.setdefault(wid, revisions.get(wid, revisions.get(str(wid), 0)))
        else:
            edits.append(item)
    return edits, refs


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
        'revision': row['revision'],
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
        "select * from field_watches where subject=? and session=? and status in (?,?) and expires_at>? and delivery_id='' "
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


def rows_for_sync(db, subject, session, *, updated_at=None):
    """Project committed changes, including terminal rows hidden from list_active."""
    query = "select * from field_watches where subject=? and session=?"
    args = (subject, session)
    if updated_at is not None:
        query += " and updated_at=?"
        args += (updated_at,)
    return [_row_to_dict(row) for row in db.execute(query, args)]


def recent_speech(db, subject, session, at):
    """Short, same-session receipts. Only include speech completed by the read cutoff."""
    rows = db.execute(
        "select owner,goal,updated_at from field_watches where subject=? and session=? and status=? "
        "and delivery_id<>'' and updated_at between ? and ? order by updated_at desc,id desc limit 3",
        (subject, session, DONE, at - 1800, at),
    )
    return [{'已兑现': r['goal'], '距当时秒': round(at - r['updated_at'], 1),
             **({'对象': r['owner']} if r['owner'] else {})} for r in rows]


def prior_closures(db, subject, session, at):
    """Match the historical scene's scope. A legacy DONE is not a playback receipt."""
    rows = db.execute(
        "select owner,goal,condition,status from field_watches where subject=? and session=? "
        "and status in (?,?,?) and updated_at<=? order by updated_at desc,id desc limit 6",
        (subject, session, DONE, PROMPTED, CANCELLED, at),
    )
    return [{'事项': r['goal'], '结束状态': r['status'],
             **({'当时条件': r['condition']} if r['condition'] else {}),
             **({'对象': r['owner']} if r['owner'] else {})} for r in rows]


def format_for_prompt(rows, *, now=None):
    ts = float(time() if now is None else now)
    out = {}
    for w in rows[:PROMPT_LIMIT]:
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


def speech_rows(db, subject, session, refs, reply_id='', *, reserving=False, now=None):
    """Read unreserved versions before playback, or exact reservations for a receipt."""
    ts = time() if now is None else now
    rows = {}
    for wid, revision in refs.items():
        row = db.execute(
            "select * from field_watches where id=? and subject=? and session=? and revision=? "
            "and status in (?,?) and expires_at>? and (delivery_id=? or (? and delivery_id=''))",
            (wid, subject, session, revision, OPEN, READY, ts, reply_id, reserving),
        ).fetchone()
        if row:
            rows[row['id']] = _row_to_dict(row, now=ts)
    return rows


def reserve_speech(db, subject, session, refs, reply_id, *, now=None):
    """Claim all referenced versions in one write transaction, immediately before audio."""
    if not refs or not reply_id:
        return False
    if len(speech_rows(db, subject, session, refs, reply_id, reserving=True, now=now)) != len(refs):
        return False
    db.executemany('update field_watches set delivery_id=? where id=?', [(reply_id, wid) for wid in refs])
    return True


def complete_speech(db, subject, session, reply_id, note='', *, confirmed_ids=None, prompted_ids=(), now=None):
    """Settle a final receipt. A partial reply releases every unconfirmed reservation."""
    if not reply_id:
        return False
    rows = db.execute('select id from field_watches where subject=? and session=? and delivery_id=? '
                      'and status in (?,?)', (subject, session, reply_id, OPEN, READY)).fetchall()
    confirmed = None if confirmed_ids is None else {parse_watch_id(wid) for wid in confirmed_ids}
    prompted = {parse_watch_id(wid) for wid in prompted_ids}
    changed = False
    for row in rows:
        status = PROMPTED if row['id'] in prompted else DONE
        if status == DONE and confirmed is not None and row['id'] not in confirmed:
            db.execute("update field_watches set delivery_id='' where id=?", (row['id'],))
        elif resolve_watch(db, subject, session, row['id'], status=status, note=note, now=now, delivery_id=reply_id):
            changed = True
    return changed


def resolve_watch(db, subject, session, watch_id, *, status=DONE, note='', now=None, delivery_id=''):
    """Close an active watch. Write transaction required."""
    watch_id = parse_watch_id(watch_id)
    if not subject or not session or not watch_id or status not in (DONE, PROMPTED, CANCELLED):
        return False
    ts = float(time() if now is None else now)
    row = db.execute(
        "select id, progress, delivery_id from field_watches where id=? and subject=? and session=? and status in (?,?)",
        (int(watch_id), subject, session, OPEN, READY),
    ).fetchone()
    if not row or (status == PROMPTED and not delivery_id) or (status != CANCELLED and row['delivery_id'] != delivery_id):
        return False
    prog = _append_progress(_loads_list(row['progress']), note, ts) if note else _loads_list(row['progress'])
    db.execute(
        "update field_watches set status=?, progress=?, updated_at=? where id=?",
        (status, _pack(prog), ts, int(watch_id)),
    )
    return True


def _watch_expiry(goal, condition, signals, due_at, now, previous=0.):
    # A pointer to "this side" only survives the current camera demonstration.
    # Repeated observation notes must not turn it into a renewed promise.
    if (due_at is None and SIGNAL_VISUAL in signals and SIGNAL_TIME not in signals
            and re.search(r'这边|那边|这里|那里|哪一侧|哪边', goal + condition)
            and re.search(r'所指|指向|侧位|指的|指哪', goal)
            and re.search(r'画面|镜头|转向', goal + condition)
            and not re.search(r'回来|再次|下次|稍后|待会|过会|以后|明天|提醒|招呼', goal + condition)):
        deadline = now + CURRENT_POINTER_SECONDS
        return min(previous, deadline) if previous else deadline
    return max(previous, now + DEFAULT_TTL_SECONDS, due_at + 300. if due_at else 0.)


def apply_actions(db, subject, session, actions, *, origin='', now=None):
    """Apply model-emitted watch actions inside a write transaction. Returns (changed, became_ready)."""
    if not subject or not session or not actions:
        return (False, False)
    ts = float(time() if now is None else now)
    changed = bool(expire_stale(db, subject, session, now=ts))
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
            raw_sig = raw.get('关注信号')
            changed_terms = (new_goal, new_cond, new_owner) != (row['goal'], row['condition'], row['owner'])
            new_due = due_at if due_at is not None else row['due_at']
            if due_at is None and ((raw_sig and SIGNAL_TIME not in raw_sig)
                                   or (changed_terms and new_due is not None and new_due <= ts)):
                new_due = None
            new_signals = (
                _normalize_signals(raw_sig, new_due is not None)
                if raw_sig
                else _normalize_signals([s for s in _loads_list(row['trigger_kinds'])
                                         if s != SIGNAL_TIME or new_due is not None], new_due is not None)
            )
            changed_terms |= new_due != row['due_at'] or set(new_signals) != set(_loads_list(row['trigger_kinds']))
            prog = _append_progress([] if changed_terms else _loads_list(row['progress']), note, ts)
            expires_at = _watch_expiry(new_goal, new_cond, new_signals, new_due, ts,
                                       0. if changed_terms else float(row['expires_at']))
            # When a conversational/visual reviewer updates a READY watch with a
            # note instead of fulfilling/cancelling it, return it to OPEN so live
            # observation continues. Unattributed programmatic updates keep READY.
            reopen = changed_terms or (
                row['status'] == READY
                and bool(note)
                and origin in ('主认知', '快思考', '视觉快思考')
            )
            new_status = OPEN if reopen else row['status']
            if new_due is not None and new_due <= ts:
                new_status = READY
            # Repeating an unchanged note is not a newer observation. Moving
            # updated_at here would discard a camera batch still in flight.
            if not reopen and new_status == row['status'] and prog == _loads_list(row['progress']):
                continue
            db.execute(
                "update field_watches set owner=?, goal=?, condition=?, trigger_kinds=?, due_at=?, progress=?, "
                "status=?, updated_at=?, expires_at=?, revision=revision+?, delivery_id=? where id=?",
                (new_owner, new_goal, new_cond, _pack(new_signals), new_due, _pack(prog), new_status, ts, expires_at,
                 int(changed_terms), '' if reopen else row['delivery_id'], wid),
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
            "where subject=? and session=? and status in (?,?) and goal=? and condition=? and owner=? limit 1",
            (subject, session, OPEN, READY, goal, condition, owner),
        ).fetchone()
        if dup:
            old_prog = _loads_list(dup['progress'])
            prog = _append_progress(old_prog, note, ts)
            if prog == old_prog:
                continue
            expires_at = _watch_expiry(goal, condition, signals, dup['due_at'], ts, float(dup['expires_at']))
            db.execute(
                "update field_watches set progress=?, updated_at=?, expires_at=? where id=?",
                (_pack(prog), ts, expires_at, dup['id']),
            )
            changed = True
            continue

        status = READY if (due_at is not None and due_at <= ts) else OPEN
        prog = _append_progress([], note, ts) if note else []
        expires_at = _watch_expiry(goal, condition, signals, due_at, ts)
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


def batch_signals(rows):
    """The scheduler and the watch evaluator must agree on relevant evidence."""
    signals = set()
    for row in rows:
        src = row.get('source', '')
        if src in VISUAL_SOURCES:
            signals.add(SIGNAL_VISUAL)
        elif src == '交谈陈述':
            signals.add(SIGNAL_DIALOGUE)
    return signals


def open_signals(db, subject, session, now):
    """Only watches still waiting for observations can accelerate a batch."""
    rows = db.execute(
        "select trigger_kinds from field_watches where subject=? and session=? "
        "and status=? and expires_at>? and delivery_id='' and (due_at is null or due_at>?)",
        (subject, session, OPEN, now, now),
    )
    return {kind for row in rows for kind in _loads_list(row[0]) if kind in VALID_SIGNALS}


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
    signals = batch_signals(batch.values())
    if not signals:
        return (False, False)
    ts = float(time() if now is None else now)
    with store._transaction() as db:
        active = list_active(db, subject, session, now=ts)
    if not active:
        return (False, False)
    # A delayed camera batch can settle after newer progress or even a change
    # of terms. It still belongs in the field, but cannot advance that watch.
    # Dialogue and corrections may deliberately refer to an earlier view.
    latest = max(float(r['captured']) for r in batch.values())
    visual_only = all(row.get('source') in VISUAL_SOURCES and not any(
        (metas.get(key) or {}).get(k) for k in ('feedback', 'visual_correction', 'visual_recheck')
    ) for key, row in batch.items())
    candidates = [
        w for w in active
        if w['persisted_status'] == OPEN
        and w['status'] == OPEN
        and (set(w['trigger_kinds']) & signals)
        and (not visual_only or latest >= w['updated_at'] - 0.5)
    ]
    if not candidates:
        return (False, False)

    from . import field_tracks
    clues = []
    for key, row in batch.items():
        meta = metas.get(key) or {}
        text = (row.get('text') or '').strip()
        if row.get('source') == '人物' and meta.get('tracks') and field_tracks.anonymous(meta):
            text = field_tracks.observation(meta['tracks'])
        if not text:
            continue
        clues.append({
            'captured': float(row['captured']),
            '来源': row.get('source', ''),
            '相对批末秒': round(float(row['captured']) - latest, 1),
            '内容': text[:300],
        })
    if not clues:
        return (False, False)

    updated = ready = False
    for start in range(0, len(candidates), PROMPT_LIMIT):
        page = candidates[start:start + PROMPT_LIMIT]
        # Exclude observations captured before the watch existed so an earlier
        # frame cannot prematurely mark a "wait until leave and return" watch READY.
        min_created = min(float(w['created_at']) for w in page)
        page_clues = [
            {k: v for k, v in c.items() if k != 'captured'}
            for c in clues
            if c['captured'] >= min_created - 0.5
        ]
        if not page_clues:
            continue
        # When evaluating a mixed page, keep only watches whose creation time
        # precedes at least one clue in this batch.
        eligible = [w for w in page if any(c['captured'] >= float(w['created_at']) - 0.5 for c in clues)]
        if not eligible:
            continue
        try:
            changed, matured = _evaluate_page(store, ask, eligible,
                                              field_summary, page_clues, ts, now)
        except Exception:
            if not updated:
                raise
            # Earlier pages have committed. Preserve their promotion and wake
            # signal even if a later page fails to produce a valid evaluation.
            logging.getLogger(__name__).warning('Later watch evaluation page failed', exc_info=True)
            break
        updated |= changed
        ready |= matured
    return updated, ready


def _evaluate_page(store, ask, candidates, field_summary, clues, ts, now):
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
                "select status, progress from field_watches where id=? and status=? and revision=? "
                "and updated_at=? and delivery_id='' and expires_at>?",
                (watch['id'], OPEN, watch['revision'], watch['updated_at'], eval_ts),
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
