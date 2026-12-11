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


def observation(tracks):
    visible = [p for p in tracks if p['presence'] == 'present']
    boxes = [
        '[' + ','.join(str(round(v * 100)) for v in p['box']) + ']' for p in visible
    ]
    text = (
        ('画面检出人体框，位置百分比' + '、'.join(boxes))
        if boxes
        else '本次取样未检出可见人体框'
    )
    if any(p['identity_status'] == 'conflict' for p in visible):
        text += '；可见人体与先前轨迹的对应待核'
    return text + '。'


def _latest(db, subject, session):
    row = db.execute(
        'select * from field_facts where subject=? and session=? and kind=? and active=1 '
        'order by captured desc,id desc limit 1',
        (subject, session, TRACK_KIND),
    ).fetchone()
    return dict(row) if row else None


def settle(store, subject, rows, ask):
    ordered = sorted(rows, key=lambda r: (r['captured'], r['id']))
    session = ordered[0]['session']
    with store._transaction() as db:
        previous = _latest(db, subject, session)
        base = journal.version(db, subject)
        from .field_continuity import recent
        period, _ = recent(db,subject,session,ordered[-1]['captured'])
        last_capture = ''
        if previous:
            origin = db.execute(
                'select meta from field_inputs where id=?',
                (json.loads(previous['sources'])[-1],),
            ).fetchone()
            if origin:
                last_capture = json.loads(origin['meta']).get('capture_id', '')
    batch = {f'E{i}': r for i, r in enumerate(ordered, 1)}
    captures, frames, observations, fields = {}, {}, {}, {}
    if last_capture:
        captures[last_capture] = '镜头1'
    prior_streams = {last_capture} if last_capture else set()
    for ref, row in batch.items():
        m = json.loads(row['meta'])
        capture = m.get('capture_id', '')
        stream = (
            captures.setdefault(capture, f'镜头{len(captures) + 1}')
            if capture
            else '序列未知'
        )
        image = m.get('sample_frame') or row['event']
        observations[ref] = {
            '序列': stream,
            '出处': frames.setdefault(image, f'图{len(frames) + 1}'),
            '距本批末秒': round(row['captured'] - ordered[-1]['captured'], 2),
            '取样': row['text'] if m.get('trajectory') else observation(m['tracks']),
        }
        if not m.get('trajectory'):
            observations[ref]['可见框依次对应的本序列轨迹'] = [
                p['track'] for p in m['tracks'] if p['presence'] == 'present'
            ]
        if row.get('last_error'):
            observations[ref]['上次未采纳原因'] = row['last_error']
        fields[ref] = choices(
            ('登记', '复见', '不写')
            if capture and capture in prior_streams
            else ('登记', '不写')
        )
        prior_streams.add(capture)
    material = {
        '已有取样': {
            '内容': previous['text'],
            '序列': captures.get(last_capture, '序列未知'),
            '距批末秒': round(previous['captured'] - ordered[-1]['captured'], 2),
        }
        if previous
        else None,
        '本批取样': observations, '近半小时变化':period,
    }
    result = checked(
        ask, TASK, material, contract('environment_track_observations', fields)
    )
    with store._transaction(write=True) as db:
        ids = [i for row in ordered for i in row.get('members', [row['id']])]
        if journal.version(db, subject) != base or db.execute(
            'select count(*) from field_inputs where done=0 and id in (select value from json_each(?))',
            (journal.pack(ids),),
        ).fetchone()[0] != len(ids):
            return
        for ref, row in batch.items():
            action = result[ref]
            targets = {'F1': previous} if previous else {}
            current_capture = json.loads(row['meta']).get('capture_id', '')
            if action == '复见' and (
                not previous or not current_capture or current_capture != last_capture
            ):
                raise ValueError('复见须有同一采集序列内已采纳的取样；首次请登记或不写')
            op = {
                '登记': '修正' if previous else '新增',
                '复见': '刷新',
                '不写': '不写',
            }[action]
            change = {
                '操作': op,
                '目标': 'F1' if previous else '新',
                '类别': TRACK_KIND,
                '对象': '最近人体取样',
                '内容': observations[ref]['取样'],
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
            if action == '不写' or previous and row['captured'] < previous['captured']:
                continue
            previous = _latest(db, subject, session)
            last_capture = current_capture
