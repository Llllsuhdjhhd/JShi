"""Anonymous tracker measurements. A track is scoped to a camera, not a person."""

import json

from . import field_journal as journal
from .field_protocol import TRACK_KIND, choices, contract, checked

TASK = (
    '轨迹摘要中的起止、折点和末见均为画面测量，各段可重叠。同号中断后的身份需另核。'
    '整理本批人体轨迹，与已有取样及本批较早的测量比较。每个E号选登记、复见或不写。'
    '首次可用取样、可见框明显移动、消失或重新出现、前后对应发生疑问，选登记。'
    '同一采集序列中仍看到相同状况可选复见。重复出处或没有可采纳的信息可选不写。'
    '框的变化只说明取景中测到了什么，不说明有几位不同的人，也不能确认进出房间。'
    '没有可见框也能登记当前未检出。只输出JSON。'
)


def anonymous(meta):
    tracks = meta.get('tracks')
    return (
        bool(tracks)
        and not meta.get('owners')
        and all(
            p.get('identity_status') in ('unknown', 'conflict')
            and not any(
                p.get(k)
                for k in (
                    'object_id',
                    'withheld_object_id',
                    'identity_evidence',
                    'before_crossing',
                    'disputed_frames',
                )
            )
            for p in tracks
        )
    )


def compact_observation(tracks):
    visible = [p for p in tracks if p.get('presence') == 'present']
    if not visible:
        return '本次取样未检出可见人体。'
    counts = {'左侧': 0, '中部': 0, '右侧': 0}
    for p in visible:
        box = p.get('box') or []
        cx = (box[0] + box[2]) / 2 if len(box) == 4 else 0.5
        side = '左侧' if cx < 0.35 else '右侧' if cx > 0.65 else '中部'
        counts[side] += 1
    parts = [f'{side}{n}' for side, n in counts.items() if n]
    text = f'画面检出{len(visible)}个可见人体（' + '、'.join(parts) + '）'
    if any(p.get('identity_status') == 'conflict' for p in visible):
        text += '；存在轨迹交叉待核'
    return text + '。'


def observation(tracks):
    return compact_observation(tracks)


def _latest(db, subject, session):
    row = db.execute(
        'select * from field_facts where subject=? and session=? and kind=? and active=1 '
        'order by captured desc,id desc limit 1',
        (subject, session, TRACK_KIND),
    ).fetchone()
    return dict(row) if row else None


def settle(store, subject, rows, ask=None):
    """Settle anonymous tracker measurements deterministically without an LLM call."""
    ordered = sorted(rows, key=lambda r: (r['captured'], r['id']))
    session = ordered[0]['session']
    with store._transaction() as db:
        previous = _latest(db, subject, session)
        base = journal.version(db, subject)
        last_capture = ''
        if previous:
            origin = db.execute(
                'select meta from field_inputs where id=?',
                (json.loads(previous['sources'])[-1],),
            ).fetchone()
            if origin:
                last_capture = json.loads(origin['meta']).get('capture_id', '')
    batch = {f'E{i}': r for i, r in enumerate(ordered, 1)}
    with store._transaction(write=True) as db:
        ids = [i for row in ordered for i in row.get('members', [row['id']])]
        if journal.version(db, subject) != base or db.execute(
            'select count(*) from field_inputs where done=0 and id in (select value from json_each(?))',
            (journal.pack(ids),),
        ).fetchone()[0] != len(ids):
            return
        for ref, row in batch.items():
            m = json.loads(row['meta'])
            current_capture = m.get('capture_id', '')
            summary = compact_observation(m['tracks']) if m.get('tracks') else row['text']
            targets = {'F1': previous} if previous else {}
            same_stream = bool(previous and current_capture and current_capture == last_capture)
            if same_stream and summary == previous['text']:
                op = '刷新'
            else:
                op = '修正' if previous else '新增'
            change = {
                '操作': op,
                '目标': 'F1' if previous else '新',
                '类别': TRACK_KIND,
                '对象': '最近人体取样',
                '内容': summary,
                '缺口': '',
                '依据性质': '识别结果',
                '实见人体': False,
                '依据': [ref],
                '细项': {},
                '关联经过': [],
            }
            journal.commit_field(
                db,
                subject,
                session,
                {ref: row},
                targets,
                {ref: [change]},
                journal.version(db, subject),
            )
            if previous and row['captured'] < previous['captured']:
                continue
            previous = _latest(db, subject, session)
            last_capture = current_capture
