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
                    'identity_pending',
                    'before_crossing',
                    'disputed_frames',
                )
            )
            for p in tracks
        )
    )


def _binding(fact):
    return json.loads(fact.get('track_binding') or 'null') or {}


def _hide(key, target, fact):
    """End the visible interval without claiming that the person left the scene."""
    return {
        '操作': '待核', '目标': target, '类别': '人物现况', '对象': fact['owner'],
        '内容': '原轨迹已中断，暂不可见。', '缺口': '', '依据性质': '识别结果',
        '实见人体': False, '依据': [key], '关联经过': [],
        '轨迹对应': {**_binding(fact), 'local_hidden': True, 'reason': '对应此前末见，当前轨迹已中断。'},
        '细项': {'在场': '暂不可见', '身份': '待核'},
    }


def _new_candidate(key, segment, candidate):
    # Keep this interval separate, including its sources and event links.
    # The cue is only a constraint on subsequent comparisons, never a visual owner.
    return {
        '操作': '待核', '目标': '新', '类别': '人物现况', '对象': '画面人物（身份待核）',
        '内容': '当前画面可见一人，身份待核。', '缺口': '', '依据性质': '识别结果',
        '实见人体': True, '依据': [key], '关联经过': [],
        '轨迹对应': {'state': '本段对应', 'segment': segment, 'candidate_only': candidate,
                    'reason': '新段有独立的面孔候选，前后是否同一人待核。'},
        '细项': {'在场': '可见', '身份': '待核'},
    }


def confirmed_presence(batch, metas, targets):
    """Use the face update for a single sample when its body callback is also queued."""
    if len(batch) == 1:
        return _one_presence(batch, metas, targets)
    if len(batch) != 2 or any(r['source'] != '人物' or not r.get('id') for r in batch.values()):
        return None
    first, last = sorted(batch, key=lambda k: batch[k]['id'])
    before, after = metas[first], metas[last]
    frame = after.get('sample_frame')
    if (not frame or not before.get('trajectory') or before.get('sample_frame') != frame
            or before.get('capture_id') != after.get('capture_id')
            or batch[first]['captured'] != batch[last]['captured']
            or before.get('material_id') != f'{frame}:track:'
            or after.get('material_id') != f'{frame}:identity:{frame}'
            or before.get('feedback') or before.get('trigger')
            or any(t.get('withheld_object_id') or t.get('disputed_frames') for t in before.get('tracks', ()))):
        return None
    earlier = [t for t in before.get('tracks', ()) if t.get('presence') == 'present']
    visible = [t for t in after.get('tracks', ()) if t.get('presence') == 'present']
    if len(earlier) != 1 or len(visible) != 1 or len(after.get('segments', ())) != 1:
        return None
    old, current = earlier[0], visible[0]
    owner = current.get('object_id')
    if (not owner or any(old.get(k) != current.get(k) for k in ('track', 'segment_start'))
            or old.get('object_id') and old['object_id'] != owner
            or set(before.get('owners') or ()) - {owner}
            or any(s.get('run') != after['segments'][0].get('run') or s.get('confirmed_owner') not in (None, owner)
                   for s in before.get('segments', ()))):
        return None
    # A track callback can carry a previous positive face measurement. The
    # comparison from this frame may withdraw it but cannot advance its time.
    checked, at = current.get('identity_at'), batch[last]['captured']
    if checked != at and not (checked and checked == old.get('identity_at') < at
                              and old.get('identity_status') == 'confirmed' and old.get('object_id') == owner
                              and current.get('identity_status') == 'candidate' and current.get('identity_pending')
                              and not current.get('identity_evidence')):
        return None
    result = _one_presence({last: batch[last]}, metas, targets)
    if result:
        return {first: [{'操作': '不写', '依据': [first]}], **result}


def _one_presence(batch, metas, targets):
    """A current positive match, a same-segment downgrade or a fresh, separate hint."""
    key, row = next(iter(batch.items()))
    meta = metas[key]
    tracks, segments = meta.get('tracks', ()), meta.get('segments', ())
    visible = [t for t in tracks if t.get('presence') == 'present']
    if (row['source'] != '人物' or not meta.get('trajectory')
            or meta.get('feedback') or meta.get('trigger') or len(visible) != 1 or len(segments) != 1):
        return None
    person, segment = visible[0], segments[0]
    owner = person.get('object_id')
    name = journal.speaker_label((meta.get('owners') or {}).get(owner), owner)
    at = row['captured']
    checked = person.get('identity_at')
    direct = (checked == at and owner and person.get('identity_status') == 'confirmed'
              and meta.get('sample_frame') in person.get('identity_evidence', ()))
    if (person.get('last_seen') != at or person.get('conflicted_at') or person.get('withheld_object_id')
            or not segment.get('run') or segment.get('conflict')
            or segment.get('track') is None or segment.get('track') != person.get('track')
            or segment.get('start') is None or segment['start'] != person.get('segment_start')
            or segment.get('to') != at or meta.get('sample_frame') not in segment.get('frames', ())
            or checked is not None and not segment['start'] <= checked <= at):
        return None
    # The tracker retains absent tracks for 30 seconds. A leftover dispute
    # on a *different*, invisible number cannot cancel a fresh face hit.
    if len(tracks) > 1 or meta.get('conflicts') or person.get('before_crossing'):
        absent = [p for p in tracks if p is not person]
        if (not direct or any(p.get('presence') != 'not_seen' or p.get('last_seen', at) >= at
                              or p.get('withheld_object_id') or p.get('object_id')
                              or p.get('disputed_frames') or p.get('identity_evidence') for p in absent)
                or set(meta.get('conflicts') or ()) - {f"T{p['track']}" for p in absent}
                or (person.get('before_crossing') or {}).get('object_id', owner) != owner):
            return None

    # No unverified transfer across segments. A direct match may start a
    # new observation after an unrelated person has long since left.
    people = [(code, fact) for code, fact in targets.items()
              if fact['kind'] == '人物现况' and not _binding(fact).get('local_hidden')]
    closing = []
    if direct:
        people = [(code, f) for code, f in people if journal.visible_person(f)
                  or at - max(f['captured'], f.get('last_seen') or 0) <= 30
                  or journal._binding_owner(_binding(f)) == owner]
        # A provisional observation is not a second named person. Resume a
        # still-available verified card only from the new direct comparison.
        if len(people) == 1 and _binding(people[0][1]).get('candidate_only') == owner:
            code, pending = people[0]
            previous = _binding(pending)['segment']
            changed = any(previous.get(k) != segment[k] for k in ('run', 'track', 'start'))
            old = [(c, f) for c, f in targets.items() if f['kind'] == '人物现况'
                   and (b := _binding(f)).get('local_hidden')
                   and (journal._binding_owner(b) or b.get('withdrawn_owner')) == owner]
            if len(old) > 1 or at < max(pending['captured'], pending.get('last_seen') or 0):
                return None
            if changed or old:
                closing.append(_hide(key, code, pending))
                people = old
    op, target = '新增', '新'
    if people:
        if len(people) != 1:
            return None
        target, fact = people[0]
        prior = _binding(fact)
        previous = prior.get('segment') or {}
        changed = any(previous.get(k) != segment[k] for k in ('run', 'track', 'start'))
        known = journal._binding_owner(prior) or prior.get('withdrawn_owner') or prior.get('candidate_only')
        if (prior.get('state') != '本段对应' or previous.get('conflict')
                or max(fact['captured'], fact.get('last_seen') or 0, previous.get('to', 0)) > at):
            return None
        if changed and not direct:
            if (not owner or owner != known or checked != at or person.get('identity_status') != 'candidate'
                    or not segment.get('identity_pending') or segment.get('confirmed_owner')
                    or segment.get('candidate_owner') != owner or previous.get('run') != segment['run']
                    or previous.get('to', at) >= segment['start']
                    or not journal.visible_person(fact) or meta.get('owners')):
                return None
            return {key: [_hide(key, target, fact), _new_candidate(key, segment, owner)]}
        if not journal.visible_person(fact) and not (direct and known == owner):
            return None
        if segment.get('identity_pending') and not segment.get('confirmed_owner'):
            # An anonymous face on the same body withdraws certainty, even
            # when the organizer is unavailable. Never name a new person here.
            candidate = segment.get('candidate_owner')
            if ((owner or None) != candidate
                    or (candidate and (candidate != known or person.get('identity_status') != 'candidate'
                                       or checked is None))
                    or (not candidate and (not person.get('identity_pending') or
                                           person.get('identity_status') not in ('unknown', 'familiar')))):
                return None
            constraint = 'candidate_only' if prior.get('candidate_only') else 'withdrawn_owner'
            binding = {'state': '本段对应', 'segment': segment, constraint: known,
                       'reason': '同段人体仍可见，当前身份待核。'}
            return {key: [{
                '操作': '刷新', '目标': target, '类别': '人物现况', '对象': fact['owner'],
                '内容': fact['text'], '缺口': '', '依据性质': '识别结果', '仅更新在场': True,
                '实见人体': True, '依据': [key], '关联经过': [], '轨迹对应': binding,
                '细项': {'在场': '可见', '身份': '待核'},
            }]}
        # A withdrawn name is only a constraint on which old card can be
        # refreshed. Require a fresh direct hit on the very frame being used.
        rechecked = (previous.get('identity_pending')
                     and (known or previous.get('candidate_owner')) == owner
                     and checked == at and meta.get('sample_frame') in person.get('identity_evidence', ()))
        if journal._binding_owner(prior) != owner and not rechecked:
            return None
        op = '修正' if changed or prior.get('candidate_only') or not journal.visible_person(fact) else '刷新'

    if (not owner or not name or checked is None or segment.get('identity_pending')
            or person.get('identity_status') != 'confirmed' or not person.get('identity_evidence')
            or segment.get('confirmed_owner') != owner):
        return None
    reason = '本帧人脸与已登记人物匹配。' if checked == at else '同段人体持续可见，沿用本段较早的人脸比对。'
    binding = {'state': '本段对应', 'segment': segment, 'visual_owner': owner, 'reason': reason,
               'direct_at': checked}
    return {key: [*closing, {
        '操作': op, '目标': target, '类别': '人物现况', '对象': name,
        '内容': '画面中可见一人。', '缺口': '', '依据性质': '识别结果',
        '实见人体': True, '依据': [key], '关联经过': [], '轨迹对应': binding, '仅更新在场': True,
        '细项': {'在场': '可见', '身份': name},
    }]}


def _presence_action(db, row):
    targets = journal.aliases(journal.facts(db, row['subject'], row['session']))
    meta = json.loads(row['meta'])
    batch, metas = {'E1': row}, {'E1': meta}
    frame = meta.get('sample_frame')
    if frame and row['event'] == f'{frame}:identity:{frame}':
        # Otherwise a stale, urgent body callback can remain in the inbox
        # until the provider returns and contradict the newer face result.
        previous = db.execute(
            """select * from field_inputs where subject=? and session=? and source='人物'
               and event=? and part=? and id<? and done=0 and lane='field'""",
            (row['subject'], row['session'], f'{frame}:track:', row['part'], row['id'])).fetchone()
        if previous:
            batch = {'E1': dict(previous), 'E2': row}
            metas = {'E1': json.loads(previous['meta']), 'E2': meta}
    return targets, batch, confirmed_presence(batch, metas, targets)


def _latest_people(db, now):
    # Don't fall back to an earlier clear face if the latest image is a
    # crossing, a disappearance or another observation that needs review.
    return db.execute(
        """select * from field_inputs i where lane='field' and source='人物' and done=0
           and retry<=? and captured between ? and ? and session=(
               select session from field_inputs where subject=i.subject order by id desc limit 1)
           and id=(select id from field_inputs where subject=i.subject and session=i.session
                   and source='人物' order by captured desc,id desc limit 1)
           order by captured desc,id desc limit 8""", (now, now - 20, now))


def local_during_outage(db, now):
    """Only schedule a deterministic live identity update while the model is cooling down."""
    for record in _latest_people(db, now):
        row = dict(record)
        _, batch, actions = _presence_action(db, row)
        if actions:
            row.update(local_presence=True, batch_reason='本地人物轨迹复核', trigger_id=row['id'])
            if len(batch) > 1:
                row['members'] = [r['id'] for r in batch.values()]
            return 'field', row['subject'], [row]
    return None


def settle_local_presence(store, row, now):
    """Recheck the evidence in the write transaction, never fall through to a model or watch."""
    with store._transaction(write=True) as db:
        record = next((r for r in _latest_people(db, now) if r['id'] == row['id']), None)
        if not record:
            return False
        current = dict(record)
        targets, batch, actions = _presence_action(db, current)
        if not actions:
            return False
        return journal.commit_field(db, current['subject'], current['session'], batch, targets,
                                    actions, journal.version(db, current['subject']),
                                    labels=json.loads(current['meta']).get('owners'))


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
