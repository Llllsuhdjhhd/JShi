"""Independent visual checks of disputed observations, separate from text archiving.

A result describes pixels, not their owner. Reassigning a segment cannot move a
room entry via this table. Both review and consumption check the original sources.
"""

from hashlib import sha256
from io import BytesIO
import json
from time import time

from jshi.models.schema_check import validate
from jshi.models.mlx_scheduler import LocalQueueBusy, BackgroundSuperseded

from . import field_protocol as protocol, place_recall, place_segments
from .field_journal import pack

VISUAL = ('慢看', '固定场景', '快看')


def initialize(db):
    db.execute("""create table if not exists field_place_evidence(
        id integer primary key, subject text not null, input_ids text not null,
        originals text not null, status text not null, facts text, detail text not null,
        updated real not null, retry real not null default 0, attempts integer not null default 0,
        unique(subject,originals))""")
    db.execute("""create index if not exists field_evidence_ready
        on field_place_evidence(status,subject,id)""")
    first_install = not db.execute("select 1 from sqlite_master where name='field_place_followups'").fetchone()
    db.execute("""create table if not exists field_place_followups(
        subject text not null, evidence integer primary key, segment integer, versions text not null,
        status text not null, reason text not null, next_evidence integer)""")
    db.execute("""create index if not exists place_waiting_for_image
        on field_place_followups(subject,segment,status)""")
    db.execute("""create index if not exists place_followup_origin
        on field_place_followups(subject,next_evidence)""")
    db.execute("""create trigger if not exists field_evidence_withdraw after delete on field_frames
        begin update field_place_evidence set status='已撤回', facts=null, detail='原图已撤回'
          where subject=old.subject and exists(
            select 1 from json_each(originals) where json_extract(value,'$.frame')=old.frame);
        end""")
    if first_install and db.execute("select 1 from sqlite_master where name='field_place_proposals'").fetchone():
        _restore_waiting(db)


def frame_of(row):
    meta = json.loads(row['meta'])
    return meta.get('sample_frame') or next(iter(meta.get('evidence') or ()), '')


def withdrawn(db, subject, frame):
    return bool(frame and db.execute("select 1 from sqlite_master where name='withdrawn_frames'").fetchone()
                and db.execute('select 1 from withdrawn_frames where subject=? and frame=?',
                               (subject, frame)).fetchone())


def _originals(db, subject, ids, *, investigation=False):
    originals = []
    for ident in ids:
        row = db.execute("select source,meta from field_inputs where subject=? and id=?",
                         (subject, ident)).fetchone()
        if not row or row['source'] not in VISUAL:
            raise ValueError('核验需要本主体的原始视觉观察')
        frame = frame_of(row)
        owner = place_segments.owner(db, subject, ident) or {}
        if withdrawn(db, subject, frame) or (owner.get('held') and not (
                investigation and db.execute("""select 1 from field_place_assignments
                    where subject=? and input_id=? and revision=? and profile is null""",
                    (subject, ident, owner['revision'])).fetchone())):
            raise ValueError('观察已撤回或暂停使用')
        digest = db.execute("""select f.hash from field_frames f join field_pixels p on f.hash=p.hash
            where f.subject=? and f.frame=?""", (subject, frame)).fetchone() if frame else None
        originals.append(dict(frame=frame, digest=digest[0] if digest else '', input=ident))
        if investigation:
            # Part of the immutable identity, never sent to the image model.
            # A later reassignment must not make a private investigation public.
            originals[-1]['investigation'] = True
    return originals


def queue(db, subject, input_ids):
    """Deduplicate by source, not by the room a caller would like to prove."""
    return _queue(db, subject, input_ids, investigation=False)


def queue_investigation(db, subject, input_ids):
    """Allow held originals for an explicit investigation only. Withdrawal still wins."""
    return _queue(db, subject, input_ids, investigation=True)


def _queue(db, subject, input_ids, *, investigation):
    ids = list(input_ids)
    if not 1 <= len(ids) <= 2 or any(type(i) is not int for i in ids):
        raise ValueError('核验限一至两项视觉观察')
    ids = sorted(set(ids))
    originals = _originals(db, subject, ids, investigation=investigation)
    if len(ids) == 2 and originals[0]['digest'] and originals[0]['digest'] == originals[1]['digest']:
        ids, originals = ids[:1], originals[:1]
    missing = any(not r['digest'] for r in originals)
    inserted = db.execute("""insert or ignore into field_place_evidence
        (subject,input_ids,originals,status,detail,updated) values(?,?,?,?,?,?)""",
        (subject, pack(ids), pack(originals), '待补证' if missing else '待处理',
         '原图不可用' if missing else '', time()))
    ident = db.execute("select id from field_place_evidence where subject=? and originals=?",
                       (subject, pack(originals))).fetchone()[0]
    if missing and inserted.rowcount:
        _action(db, subject, ident, ids, '待新观察', '原图不可用')
    return ident


def _current(db, row, *, investigation=False):
    try:
        private = bool(json.loads(row['originals'])[0].get('investigation'))
        if private and not investigation:
            return False
        return pack(_originals(db, row['subject'], json.loads(row['input_ids']),
                               investigation=private)) == row['originals']
    except ValueError:
        return False


def status(db, subject, ident):
    row = db.execute('select * from field_place_evidence where subject=? and id=?',
                     (subject, ident)).fetchone()
    if row and row['status'] in ('已核验', '待处理', '核验中', '待补证') and not _current(db, row, investigation=True):
        return '已失效'
    return row['status'] if row else None


def read(db, subject, ident):
    return _read(db, subject, ident, investigation=False)


def review_facts(db, subject, ident):
    """For the independent reflection worker only, never the live field or recall."""
    return _read(db, subject, ident, investigation=True)


def _read(db, subject, ident, *, investigation):
    row = db.execute("select * from field_place_evidence where subject=? and id=? and status='已核验'",
                     (subject, ident)).fetchone()
    if row and _current(db, row, investigation=investigation):
        return json.loads(row['facts'])


def latest(db, subject, limit=3):
    result = []
    if limit <= 0:
        return result
    for row in db.execute("""select * from field_place_evidence
                              where subject=? and status='已核验' order by id desc""", (subject,)):
        if _current(db, row):
            result.append(dict(id=row['id'], input_ids=json.loads(row['input_ids']), facts=json.loads(row['facts'])))
            if len(result) == limit:
                break
    return result


def revoke(db, subject, ident, reason=''):
    return db.execute("""update field_place_evidence set status='已撤回',facts=null,detail=?,updated=?
        where subject=? and id=? and status!='已撤回'""", (reason[:240], time(), subject, ident)).rowcount


def due(db):
    return db.execute("""select subject,0 as first,1 as n from field_place_evidence
        where (status='待处理' and retry<=?) or (status='核验中' and updated<?)
        order by id limit 1""", (time(), time()-600)).fetchone()


def _versions(db, subject, ids):
    return {str(i): (place_segments.owner(db, subject, i) or {}).get('revision', 0) for i in ids}


def _restore_waiting(db):
    """Register existing unresolved work once, without re-running either model."""
    for row in db.execute("""select e.*,p.result,p.versions from field_place_evidence e
        left join field_place_proposals p on e.subject=p.subject and e.id=p.evidence
        where e.status='待补证' or (e.status='已核验' and json_valid(e.facts)
        and json_valid(p.result) and json_valid(p.versions))"""):
        subject, ids = row['subject'], json.loads(row['input_ids'])
        if not _current(db, row, investigation=True):
            continue
        if row['status'] == '待补证':
            _action(db, subject, row['id'], ids, '待新观察', '既有原图仍需补证')
        elif json.loads(row['versions']) == _versions(db, subject, ids):
            facts, proposal = json.loads(row['facts']), json.loads(row['result'])
            if isinstance(facts, dict) and '空间关系' in facts and isinstance(proposal, dict):
                record_action(db, subject, row['id'], facts, proposal.get('判断'))


def _action(db, subject, ident, ids, status, reason):
    segments = [r[0] for r in db.execute("""select segment from field_place_observations
        where subject=? and input_id in (select value from json_each(?))""", (subject, pack(ids)))]
    segment = segments[0] if len(segments) == len(ids) and len(set(segments)) == 1 else None
    if status == '待新观察':
        if not segment:
            status, reason = '需复核', '无唯一观察段可补证'
        elif db.execute("""select 1 from field_place_followups where subject=? and
                (next_evidence=? or (evidence=? and next_evidence is not null))""", (subject, ident, ident)).fetchone():
            status, reason = '需复核', '补证后仍不确定'
    db.execute("""insert into field_place_followups(subject,evidence,segment,versions,status,reason)
        values(?,?,?,?,?,?) on conflict(evidence) do update set segment=excluded.segment,
        versions=excluded.versions,status=excluded.status,reason=excluded.reason""",
        (subject, ident, segment, pack(_versions(db, subject, ids)), status, reason))


def record_action(db, subject, ident, facts, judgment=''):
    """Index a disagreement for inspection. Never change a profile, assignment or live fact."""
    ids = json.loads(db.execute("select input_ids from field_place_evidence where subject=? and id=?",
                                (subject, ident)).fetchone()[0])
    rooms = [(place_segments.owner(db, subject, i) or {}).get('room') for i in ids]
    if (len(rooms) == 2 and all(rooms) and facts['空间关系'] in ('同处', '异处')
            and (rooms[0] == rooms[1]) != (facts['空间关系'] == '同处')):
        _action(db, subject, ident, ids, '需复核', '原图空间关系与已有归属冲突')
    elif judgment == '仍待核':
        _action(db, subject, ident, ids, '待新观察', '反思仍需补证')
    elif judgment in ('过去误归', '现实变化'):
        _action(db, subject, ident, ids, '需复核', '反思建议核查' + judgment)


def _valid_action(db, row):
    ids = json.loads(row['input_ids'])
    return (row['state'] in ('待补证', '已核验')
            and json.loads(row['versions']) == _versions(db, row['subject'], ids)
            and _current(db, row, investigation=True))


_ACTIONS = """select a.*,e.status state,e.input_ids,e.originals
    from field_place_followups a join field_place_evidence e on e.subject=a.subject and e.id=a.evidence"""


def _concerns(db, row, target):
    ids = json.loads(row['input_ids'])
    if target not in ids or not _valid_action(db, row):
        return False
    for ident in ids:
        owner = place_segments.owner(db, row['subject'], ident)
        if not owner or owner['segment'] != row['segment'] or owner['held']:
            return False
    return True


def review_target(db, subject, session, segment_id, at, dwell):
    """A live question may ask about the current original, never suggest its old attribution."""
    actions = db.execute(_ACTIONS + """ where a.subject=? and a.segment=? and a.status='需复核'
        and e.status='已核验'
        and not exists(select 1 from field_place_proposals p where p.subject=a.subject
            and p.evidence=a.evidence and json_extract(p.result,'$.判断')='现实变化')
        order by a.evidence desc limit 8""", (subject, segment_id)).fetchall()
    if not actions:
        return None
    active = place_segments.active(db, subject, session, at)
    if not active or active['id'] != segment_id:
        return None
    # Ignore quick duplicates. A newer slow observation, even an unfinished
    # one, must not inherit a question intended for a different picture.
    samples = db.execute("""select o.input_id,o.captured,o.capture,o.stream,o.original,
            p.hash,i.done,json_extract(i.meta,'$.place_recall') status
        from field_place_observations o join field_inputs i on i.subject=o.subject and i.id=o.input_id
        left join field_frames f on f.subject=o.subject and f.frame=o.frame
        left join field_pixels p on p.hash=f.hash
        where o.subject=? and o.session=? and o.segment=? and o.source='慢看'
          and o.captured between ? and ? order by o.captured desc,o.input_id desc limit 24""",
        (subject, session, segment_id, at-max(90, 3*dwell), at))
    target, related = None, set()
    for sample in samples:
        if (not sample['done'] or not sample['original'] or not sample['hash']
                or sample['status'] not in ('matched', 'unknown', 'no_reference')):
            return None
        owner = place_segments.owner(db, subject, sample['input_id'])
        if not owner or owner['held']:
            return None
        # A confirmed earlier frame can supply the comparison only when it
        # is the other original in this dispute. Never question it again.
        if owner['room'] and not owner['tentative'] and sample['input_id'] not in related:
            return None
        if not target:
            if at-sample['captured'] > 30:
                return None
            for row in actions:
                if _concerns(db, row, sample['input_id']):
                    related.update(json.loads(row['input_ids']))
            if not related:
                return None
            target = sample
        elif target['capture'] != sample['capture'] or target['stream'] != sample['stream']:
            return None
        elif target['hash'] != sample['hash'] and target['captured'] - sample['captured'] >= dwell:
            return dict(input_id=target['input_id'], captured=target['captured'])
    return None


def _stated_room(db, subject, segment, target, statement=None):
    """A binding must cite the person's statement about this exact picture."""
    owner = place_segments.owner(db, subject, target)
    if not owner or owner['segment'] != segment or not owner['room'] or owner['tentative'] or owner['held']:
        return None
    proof = db.execute("""select 1 from field_place_assignments a join json_each(a.basis) b
        join field_place_statements s on s.input_id=b.value and s.subject=a.subject and s.target=a.input_id
        join field_inputs i on i.id=s.input_id and i.subject=s.subject
        where a.subject=? and a.revision=? and a.reason in ('现场回答','现场自述')
          and s.segment=? and (? is null or s.input_id=?) and i.source='交谈陈述'
          and json_extract(i.meta,'$.speaker_object')!='' and json_extract(i.meta,'$.speaker_words')!=''""",
        (subject, owner['revision'], segment, statement, statement)).fetchone()
    return owner['room'] if proof else None


def confirmed(db, subject, target, statement):
    """Retire attribution-only work. Never move an image or infer a room for its neighbour."""
    owner = place_segments.owner(db, subject, target)
    if not owner or not owner['room'] or not statement:
        return
    rows = db.execute(_ACTIONS + """ where a.subject=? and a.segment=?
        and a.status in ('需复核','待新观察') and e.status='已核验'
        and ? in (select value from json_each(e.input_ids))""", (subject, owner['segment'], target)).fetchall()
    for row in rows:
        if not _current(db, row, investigation=True):
            continue
        ids = json.loads(row['input_ids'])
        rooms = [_stated_room(db, subject, row['segment'], i, statement if i == target else None) for i in ids]
        if not all(rooms):
            continue
        relation, judgment = db.execute("""select json_extract(e.facts,'$.空间关系'),json_extract(p.result,'$.判断')
            from field_place_evidence e left join field_place_proposals p on e.subject=p.subject and e.id=p.evidence
            where e.subject=? and e.id=?""", (subject, row['evidence'])).fetchone()
        if judgment == '现实变化' or (len(rooms) == 2 and relation in ('同处','异处')
                and (rooms[0] == rooms[1]) != (relation == '同处')):
            continue
        db.execute("""update field_place_followups set status='已确认',reason='原图已有现场确认',versions=?
            where subject=? and evidence=?""", (pack(_versions(db, subject, ids)), subject, row['evidence']))


def resolved(db, subject, evidence):
    row = db.execute(_ACTIONS + """ where a.subject=? and a.evidence=? and a.status='已确认'""",
                     (subject, evidence)).fetchone()
    return bool(row and _valid_action(db, row))


def followups(db, subject, limit=20):
    """Read-only audit summary, excluding stale results, picture data, quotes and free text."""
    if limit <= 0 or not db.execute(
            "select 1 from sqlite_master where name='field_place_followups'").fetchone():
        return []
    result = []
    for row in db.execute(_ACTIONS + """ where a.subject=? and a.status!='已确认'
            order by a.evidence desc""", (subject,)):
        if _valid_action(db, row):
            result.append({key: row[key] for key in ('evidence', 'status', 'next_evidence', 'reason')})
            if len(result) == limit:
                break
    return result


def on_observation(db, subject, ident):
    """Only an arriving, distinct original in the same segment can wake one waiting check."""
    sample = db.execute("""select o.segment,o.frame,o.captured,f.hash from field_place_observations o
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        join field_pixels p on p.hash=f.hash
        where o.subject=? and o.input_id=? and o.source in ('慢看','固定场景')""", (subject, ident)).fetchone()
    if not sample:
        return
    waiting = db.execute(_ACTIONS + """ where a.subject=? and a.segment=? and a.status='待新观察'
        order by a.evidence limit 4""", (subject, sample['segment'])).fetchall()
    if not waiting or withdrawn(db, subject, sample['frame']):
        return
    # A long backlog cannot fill the image worker's queue on every camera tick.
    if db.execute("""select 1 from field_place_followups a join field_place_evidence e
            on e.subject=a.subject and e.id=a.next_evidence where a.subject=?
            and e.status in ('待处理','核验中') limit 1""", (subject,)).fetchone():
        return
    for row in waiting:
        if not _valid_action(db, row):
            db.execute("delete from field_place_followups where evidence=?", (row['evidence'],))
            continue
        originals = json.loads(row['originals'])
        if any(old['digest'] == sample['hash'] or old['frame'] == sample['frame'] for old in originals):
            continue
        prior = db.execute("""select input_id,captured,segment from field_place_observations
            where subject=? and input_id in (select value from json_each(?)) order by captured desc""",
            (subject, row['input_ids'])).fetchall()
        if (not prior or prior[0]['captured'] >= sample['captured']
                or any(o['segment'] != sample['segment'] for o in prior)):
            continue
        usable = {o['input'] for o in originals if o['digest']}
        previous = next((o['input_id'] for o in prior if o['input_id'] in usable), None)
        # A missing old picture cannot be synthesized or attributed by a newer one.
        child = queue_investigation(db, subject, [previous, ident] if previous else [ident])
        db.execute("""update field_place_followups set status='已补送',next_evidence=?
            where subject=? and evidence=? and status='待新观察'""", (child, subject, row['evidence']))
        return child


def _pixels(data, digest):
    """Re-encode the visible image without retaining filenames or EXIF captions."""
    from PIL import Image, ImageOps
    if not data or sha256(data).hexdigest() != digest:
        raise ValueError('缺少原图或内容已改变')
    with Image.open(BytesIO(data)) as src:
        src.thumbnail((512, 512))
        picture = ImageOps.exif_transpose(src).convert('RGB')
        picture.info.clear()
        output = BytesIO()
        picture.save(output, 'JPEG', quality=85)
        return output.getvalue()


def _verify(ask, originals, pixels):
    images = [(f'图{i+1}', _pixels(data, ref['digest']))
              for i, (ref, data) in enumerate(zip(originals, pixels))]
    labels = [label for label, _ in images]
    schema = protocol.place_image_schema(len(images))
    facts = ask(protocol.ARCHIVE_PLACE_IMAGES, images=images, material={'图序':labels}, response_schema=schema)
    # Never coerce unsupported, truncated or incomplete visual answers into facts.
    validate(facts, schema['schema'])
    for label in labels:
        view = facts[label]
        if view['可辨程度'] == '不可辨' and (view['固定参照'] or view['位置关系']):
            raise ValueError('不可辨画面不可补写结构')
        if any(not text.strip() for text in view['固定参照'] + view['位置关系']):
            raise ValueError('空白核验内容')
    if facts['空间关系'] != '无法确定' and (not any(t.strip() for t in facts['依据'])
            or any(not facts[k]['固定参照'] or not facts[k]['位置关系'] for k in labels)):
        raise ValueError('空间比对缺少独立依据')
    return facts


def review(store, subject, ask):
    """Consume at most one check per idle slot. Failed checks never become hot retries."""
    with store._transaction(write=True) as db:
        db.execute("""update field_place_evidence set status='失败待复核',detail='上次核验中断'
            where subject=? and status='核验中' and updated<?""", (subject, time()-600))
        row = db.execute("""select * from field_place_evidence where subject=? and status='待处理'
                            and retry<=? order by id limit 1""", (subject, time())).fetchone()
        if not row:
            return
        if not _current(db, row, investigation=True):
            revoke(db, subject, row['id'], '原始依据已失效')
            return
        originals = json.loads(row['originals'])
        pixels = [place_recall.image(db, subject, ref['frame']) for ref in originals]
        db.execute("update field_place_evidence set status='核验中',updated=?,attempts=attempts+1 where id=?",
                   (time(), row['id']))
    retry = 0
    try:
        facts = _verify(ask, originals, pixels)
        usable = any(facts[f'图{i+1}']['固定参照'] for i in range(len(originals)))
        state, data, detail = ('已核验', pack(facts), '') if usable else ('待补证', None, '画面不足以核验')
    except (LocalQueueBusy, BackgroundSuperseded):
        # No conclusion was returned. Yield to live work without ever turning
        # contention into a terminal judgement on the evidence.
        state, data, detail = '待处理', None, '本机模型繁忙'
        retry = time() + 10 * (2 ** min(4, row['attempts']))
    except (ValueError, TypeError, OSError, RuntimeError, KeyError) as exc:
        state, data, detail = '失败待复核', None, type(exc).__name__
    with store._transaction(write=True) as db:
        if not _current(db, row, investigation=True):
            revoke(db, subject, row['id'], '核验期间原始依据失效')
            return
        saved = db.execute("""update field_place_evidence set status=?,facts=?,detail=?,updated=?,retry=?
            where subject=? and id=? and status='核验中'""", (state, data, detail, time(), retry, subject, row['id']))
        if saved.rowcount and state == '待补证':
            _action(db, subject, row['id'], json.loads(row['input_ids']), '待新观察', detail)
        elif saved.rowcount and state == '已核验':
            record_action(db, subject, row['id'], facts)
