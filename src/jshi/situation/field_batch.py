"""Choose one evidence batch without changing receipts or removing pending material."""
import json
import re
import sqlite3
from collections import defaultdict

from . import field_tracks, field_watches

WINDOW = 10.0
WATCH_WINDOW = 6.0
DIALOGUE_WINDOW = 2.5
FAST_GROUNDING_WINDOW = 0.4
ROUND_LIMIT = {'快看': 5, '慢看': 1}
CARRY_LIMIT = 16

_FAST_GROUNDING_RE = re.compile(
    r'这(?:里|儿|边|间|个)?(?:是|就是|不是|不算|算)|那(?:里|儿|边|间|个)?(?:是|不是)|'
    r'我家|我叫|中文名|名字(?:叫|是)|同一个房间|同一间|另一个房间|另一间|不算房间|不是房间|'
    r'(?:我(?:们)?(?:现在|已经)?(?:站|坐)?在|回到?了?)(?:[^，。！？]{0,5})(?:卧室|书房|客厅|房间|厨房|卫生间|办公室)|'
    r'说错|纠正|改叫|也叫'
)
_QUESTION = re.compile(r'[?？]|吗|是不是|是否|什么|哪[儿里间个]|怎么|干嘛|谁|好不好')


def _is_fast_grounding(row) -> bool:
    if row['source'] != '交谈陈述' or row['event'].startswith('played:'):
        return False
    meta = json.loads(row['meta'])
    words = (meta.get('speaker_words') or '').strip()
    if not words or meta.get('more_speech'):
        return False
    # This is a scheduling hint only. A trailing “你看到了吗？” should not
    # delay the preceding correction; a question alone is ordinary dialogue.
    return bool(meta.get('place_receipt') or any(
        _FAST_GROUNDING_RE.search(part) and not _QUESTION.search(part)
        for part in re.split(r'(?<=[，,。；;！？!?])', words)
    ))


def _open_signals(db, subject, session, now):
    try:
        return field_watches.open_signals(db, subject, session, now)
    except sqlite3.OperationalError:
        return set()  # Older stores without the watch ledger use the normal window.


def _family(row, meta):
    if row['source'] in ROUND_LIMIT and 'observed_since' in meta:
        return '观察'
    if row['source'] == '人物' and field_tracks.anonymous(meta):
        return '观察'
    return '专项'


def _reason(row):
    meta = json.loads(row['meta'])
    if meta.get('feedback'):
        return '思考反馈'
    if meta.get('trigger'):
        return meta['trigger']
    if row['source'] == '人物':
        return '人物身份依据变化'
    return '疑似冲突' if meta.get('look', {}).get('judgment') == '疑似冲突' else '上游紧急证据'


def choose(db, now, *, exclude_ids=()):
    # Consider every ready scope before sleeping. An ordinary timer in one visit
    # must not hide an urgent change or a retry in another.
    pending = db.execute("""select * from field_inputs where lane='field' and done=0
                          and retry<=? order by received,id""", (now,))
    groups = defaultdict(list)
    watching = {}
    latest_session = {}
    excluded = set(exclude_ids)
    for record in pending:
        if record['id'] in excluded:
            continue
        row = dict(record)
        meta = json.loads(row['meta'])
        family = _family(row, meta)
        isolation = (row['source'], row['event']) if row['isolated_retry'] else ()
        groups[row['subject'], row['session'], meta.get('capture_id', ''), family, isolation].append(row)
        prev = latest_session.get(row['subject'])
        if prev is None or (row['received'], row['id']) > prev[0]:
            latest_session[row['subject']] = ((row['received'], row['id']), row['session'])
    options = []
    for (subject, session, capture, family, _), rows in groups.items():
        first = rows[0]
        urgent = next((row for row in rows if row['urgent']), None)
        retry = next((row for row in rows if row['attempts']), None)
        dialogue = next((r for r in rows if r['source'] == '交谈陈述'
                         and not r['event'].startswith('played:')
                         and json.loads(r['meta']).get('speaker_words')), None)
        fast_dialogue = next((r for r in rows if _is_fast_grounding(r)), None)
        if urgent or retry:
            trigger = urgent or retry
            deadline = trigger['retry'] if trigger['attempts'] else trigger['received']
            reason = '重试' if trigger['attempts'] else _reason(trigger)
        else:
            visual = any(row['source'] in ROUND_LIMIT for row in rows)
            initialized = db.execute("""select 1 from field_inputs where subject=? and session=?
                and done=1 and lane='field' and (source in ('快看','慢看') or ?=0) limit 1""",
                (subject, session, int(visual))).fetchone()
            has_earlier = db.execute('select 1 from field_inputs where subject=? and session=? '
                "and id<? and lane='field' limit 1", (subject,session,first['id'])).fetchone() if not visual else None
            bootstrap = not initialized and (visual or family == '专项' and not has_earlier)
            effective_window = WINDOW
            reason = f'普通材料等待{int(WINDOW)}秒'
            if not bootstrap:
                visit = subject, session
                if visit not in watching:
                    watching[visit] = _open_signals(db, subject, session, now)
                if watching[visit] & field_watches.batch_signals(rows):
                    effective_window = WATCH_WINDOW
                    reason = f'留心快速合批（{int(WATCH_WINDOW)}秒）'
                if dialogue and DIALOGUE_WINDOW < effective_window:
                    effective_window = DIALOGUE_WINDOW
                    reason = f'交谈陈述合批（{DIALOGUE_WINDOW:g}秒）'
            deadline = first['received'] + (0 if bootstrap else effective_window)
            trigger = first
            if bootstrap:
                reason = '首轮建立现场'
                trigger = next((row for row in rows if row['source'] in ROUND_LIMIT), first)
            elif fast_dialogue and fast_dialogue['received'] + FAST_GROUNDING_WINDOW < deadline:
                deadline = fast_dialogue['received'] + FAST_GROUNDING_WINDOW
                reason = f'指认与纠错快速合批（{FAST_GROUNDING_WINDOW:g}秒）'
                trigger = fast_dialogue
        is_latest_sess = 0 if (latest_session.get(subject) or (None, ''))[1] == session else 1
        # Once due, a person's words compete by time with urgent visual events.
        # Keep them in the bounded batch even after many played receipts.
        priority_dialogue = dialogue
        dialogue_due = dialogue['received'] + DIALOGUE_WINDOW if dialogue else float('inf')
        if fast_dialogue and fast_dialogue['received'] + FAST_GROUNDING_WINDOW < dialogue_due:
            priority_dialogue = fast_dialogue
            dialogue_due = fast_dialogue['received'] + FAST_GROUNDING_WINDOW
        due_words = priority_dialogue and dialogue_due <= now
        if due_words:
            deadline = min(deadline, dialogue_due)
            if not urgent:
                trigger = priority_dialogue
            elif priority_dialogue is not trigger:
                rows = [priority_dialogue, *(r for r in rows if r is not priority_dialogue)]
        options.append((is_latest_sess, 0 if urgent or due_words else 1, deadline, first['id'], reason, family, rows, trigger))
    due = [option for option in options if option[2] <= now]
    if not due:
        return None, min((o[2]-now for o in options), default=None)
    _, _, _, _, reason, family, rows, trigger = min(due)
    if family == '观察':
        meta = json.loads(trigger['meta'])
        keep = {}
        for source, limit in ROUND_LIMIT.items():
            events = db.execute('''select event from field_inputs where subject=? and session=?
                and source=? and coalesce(json_extract(meta,'$.capture_id'),'')=?
                group by event order by max(captured) desc,max(id) desc limit ?''',
                (trigger['subject'], trigger['session'], source, meta.get('capture_id',''), limit))
            keep[source] = {r['event'] for r in events}
        rows = visual_window(rows, trigger, keep)
    else:
        # Keep a bounded semantic contract, always including the urgent item.
        rows = list({r['id']:r for r in [trigger, *rows]}.values())[:8]
    rows[0]['batch_reason'] = reason
    rows[0]['trigger_id'] = trigger['id']
    return ('field', rows[0]['subject'], rows), None


def visual_window(rows, trigger, keep):
    selected, carry, tracks = [], [], []
    for row in rows:
        source = row['source']
        if source == '人物':
            tracks.append(row)
        elif row['event'] in keep[source]:
            selected.append(row)
        else:
            # Keep the original description, capture time and references until the
            # organizer gives this item a receipt, even after a newer round arrives.
            row['carry'] = True
            carry.append(row)
    # Drop quick looks already covered by the latest slow look in this batch,
    # and collapse consecutive no-change quick looks after the slow look to the latest one.
    slow_rows = [row for row in selected if row['source'] == '慢看']
    if slow_rows:
        latest_slow = max(slow_rows, key=lambda r: (r['captured'], r['id']))
        slow_cutoff = latest_slow['captured']
        kept_selected = []
        for row in selected:
            if row['source'] == '快看' and row['captured'] <= slow_cutoff and not row['urgent']:
                latest_slow.setdefault('members', [latest_slow['id']]).append(row['id'])
            else:
                kept_selected.append(row)
        selected = kept_selected
    latest_quiet = {}
    collapsed = []
    for row in sorted(selected, key=lambda r: (r['captured'], r['id']), reverse=True):
        if row['source'] == '快看' and not row['urgent']:
            meta = json.loads(row['meta'])
            if meta.get('suggestion') == '无':
                slot = row['part']
                if slot in latest_quiet:
                    latest_quiet[slot].setdefault('members', [latest_quiet[slot]['id']]).append(row['id'])
                    continue
                latest_quiet[slot] = row
        collapsed.append(row)
    selected = list(reversed(collapsed))

    # Suppress only identical statements with identical provenance. Different
    # pictures may establish continuity; similar phrasing alone proves nothing.
    def same_evidence(row):
        meta = json.loads(row['meta'])
        return (row['source'], row['part'], row['captured'], row['text'],
                tuple(sorted(meta['evidence'])), meta.get('原描述',''),
                json.dumps(meta.get('look',{}),sort_keys=True), meta.get('room_anchor'),
                meta.get('observed_since'))

    covered = {same_evidence(row):row for row in selected}
    remaining = []
    for row in carry:
        if slow_rows and row['source'] == '快看' and row['captured'] <= slow_cutoff and not row['urgent']:
            latest_slow.setdefault('members', [latest_slow['id']]).append(row['id'])
            continue
        current = covered.get(same_evidence(row))
        if current is not None and not row['urgent']:
            current.setdefault('members',[current['id']]).append(row['id'])
        else:
            remaining.append(row)
    carry = remaining
    def order(r):
        return (r['id'] != trigger['id'], r['received'], r['id'])
    return sorted([*selected, *sorted(carry,key=order)[:CARRY_LIMIT],
                   *sorted(tracks,key=order)[:24]], key=lambda r:(r['captured'],r['id']))
