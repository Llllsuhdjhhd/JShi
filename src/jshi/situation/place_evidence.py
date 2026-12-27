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
    db.execute("""create trigger if not exists field_evidence_withdraw after delete on field_frames
        begin update field_place_evidence set status='已撤回', facts=null, detail='原图已撤回'
          where subject=old.subject and exists(
            select 1 from json_each(originals) where json_extract(value,'$.frame')=old.frame);
        end""")


def frame_of(row):
    meta = json.loads(row['meta'])
    return meta.get('sample_frame') or next(iter(meta.get('evidence') or ()), '')


def withdrawn(db, subject, frame):
    return bool(frame and db.execute("select 1 from sqlite_master where name='withdrawn_frames'").fetchone()
                and db.execute('select 1 from withdrawn_frames where subject=? and frame=?',
                               (subject, frame)).fetchone())


def _originals(db, subject, ids):
    originals = []
    for ident in ids:
        row = db.execute("select source,meta from field_inputs where subject=? and id=?",
                         (subject, ident)).fetchone()
        if not row or row['source'] not in VISUAL:
            raise ValueError('核验需要本主体的原始视觉观察')
        frame = frame_of(row)
        if withdrawn(db, subject, frame) or (place_segments.owner(db, subject, ident) or {}).get('held'):
            raise ValueError('观察已撤回或暂停使用')
        digest = db.execute("""select f.hash from field_frames f join field_pixels p on f.hash=p.hash
            where f.subject=? and f.frame=?""", (subject, frame)).fetchone() if frame else None
        originals.append(dict(frame=frame, digest=digest[0] if digest else '', input=ident))
    return originals


def queue(db, subject, input_ids):
    """Deduplicate by source, not by the room a caller would like to prove."""
    ids = list(input_ids)
    if not 1 <= len(ids) <= 2 or any(type(i) is not int for i in ids):
        raise ValueError('核验限一至两项视觉观察')
    ids = sorted(set(ids))
    originals = _originals(db, subject, ids)
    if len(ids) == 2 and originals[0]['digest'] and originals[0]['digest'] == originals[1]['digest']:
        ids, originals = ids[:1], originals[:1]
    missing = any(not r['digest'] for r in originals)
    db.execute("""insert or ignore into field_place_evidence
        (subject,input_ids,originals,status,detail,updated) values(?,?,?,?,?,?)""",
        (subject, pack(ids), pack(originals), '待补证' if missing else '待处理',
         '原图不可用' if missing else '', time()))
    return db.execute("select id from field_place_evidence where subject=? and originals=?",
                      (subject, pack(originals))).fetchone()[0]


def _current(db, row):
    try:
        return pack(_originals(db, row['subject'], json.loads(row['input_ids']))) == row['originals']
    except ValueError:
        return False


def status(db, subject, ident):
    row = db.execute('select * from field_place_evidence where subject=? and id=?',
                     (subject, ident)).fetchone()
    if row and row['status'] in ('已核验', '待处理', '核验中') and not _current(db, row):
        return '已失效'
    return row['status'] if row else None


def read(db, subject, ident):
    row = db.execute("select * from field_place_evidence where subject=? and id=? and status='已核验'",
                     (subject, ident)).fetchone()
    if row and _current(db, row):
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
        if not _current(db, row):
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
        state, data, detail = ('待处理' if row['attempts'] < 2 else '失败待复核'), None, '本机模型繁忙'
        retry = time() + 30 * (2 ** row['attempts'])
    except (ValueError, TypeError, OSError, RuntimeError, KeyError) as exc:
        state, data, detail = '失败待复核', None, type(exc).__name__
    with store._transaction(write=True) as db:
        if not _current(db, row):
            revoke(db, subject, row['id'], '核验期间原始依据失效')
            return
        db.execute("""update field_place_evidence set status=?,facts=?,detail=?,updated=?,retry=?
            where subject=? and id=? and status='核验中'""", (state, data, detail, time(), retry, subject, row['id']))
