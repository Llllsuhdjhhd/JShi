"""One receipt per image role and cognition invocation, backed by the existing visual store."""
from hashlib import sha256
from io import BytesIO
import json
import math
from time import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from .scene import encoded_view, retain_view


_HISTORY = {'memory_overview', 'memory_crop'}
_CROPS = {'focus_detail', 'memory_crop'}


def receipts(db, subject, activity, attempt=None):
    rows = db.execute("""select i.*, (i.retention in ('saved','reused') and exists(
            select 1 from visual_views v join assets a on a.id=v.asset join frames f on f.id=v.frame
            where v.subject=i.subject and f.subject=i.subject and v.frame=i.frame
            and v.target=i.target and v.region=i.region)) as available
        from cognition_images i where i.subject=? and i.activity_id=? and (? is null or i.attempt=?)
        order by i.attempt,i.ordinal""", (subject, activity, attempt, attempt))
    result = []
    for item in rows:
        row = dict(item)
        # A storage hash is neither a user-facing reference nor an authorization to read pixels.
        row.pop('sent_asset')
        row['available'] = bool(row['available'])
        row['source_ids'] = json.loads(row['source_ids'])
        row['region'] = json.loads(row['region'])
        result.append(row)
    return result


def _snapshot(db, subject, frame, captured):
    item = db.execute("""select id from snapshots where subject=? and frame=? and reason='main_image'
                       order by completed desc limit 1""", (subject, frame)).fetchone()
    if item:
        return item[0]
    sid = uuid4().hex
    # A receipt must not publish a new current observation, even for a video still.
    db.execute("""insert into snapshots(id,subject,frame,captured,completed,description,detections,reason,
               model,described_at,description_frame) values(?,?,?,?,?,'','[]','main_image','',0,?)""",
               (sid, subject, frame, captured, time(), frame))
    return sid


def _import_still(db, subject, frame, captured, data, digest):
    """An extracted video still has no camera frame row. Never make it a live sample."""
    from PIL import Image
    with Image.open(BytesIO(data)) as image:
        if image.format != 'JPEG' or image.width * image.height > 24_000_000:
            raise ValueError('invalid_jpeg')
        image.load()
    db.execute('insert or ignore into assets values(?,?,?)', (digest, data, len(data)))
    db.execute("""insert into frames(id,subject,source,captured,received,asset,source_asset,
                  field_stream,environment_sample,person_sample) values(?,?,?,?,?,?,?,?,0,0)""",
               (frame, subject, 'cognition_still', captured, time(), digest, digest, frame))


def _save(db, config, subject, sources, frame, data, digest, target, box, captured, role, imported):
    if not data or len(data) > config.main_image_bytes:
        return 'unavailable', 'missing_or_oversized_pixels'
    if role not in _HISTORY | {'current', 'recent', 'focus_detail', 'video_frame'}:
        return 'unavailable', 'unknown_role'
    if role in _CROPS and (not target or len(target) > 80 or not box):
        return 'unavailable', 'invalid_crop'
    if not frame:
        return 'unavailable', 'missing_frame'
    row = db.execute('select captured,asset,source_asset from frames where subject=? and id=?',
                     (subject, frame)).fetchone()
    if not row:
        if not imported:
            return 'unavailable', 'missing_frame'
        _import_still(db, subject, frame, captured, data, digest)
    region = json.dumps(box, separators=(',', ':'))
    view = db.execute("""select v.asset from visual_views v join assets a on a.id=v.asset
          where v.subject=? and v.frame=? and v.target=? and v.region=?""",
                      (subject, frame, target, region)).fetchone()
    if role in _HISTORY:
        # An old image is evidence for its original event, never a new observation.
        if not view and role == 'memory_overview':
            # Imported legacy photos can still have only an original in rolling storage.
            if not db.execute("""select 1 from snapshots s where s.subject=? and s.description_frame=?
                and (exists(select 1 from events e where e.snapshot=s.id and e.retain_photo=1)
                  or exists(select 1 from bindings b where b.snapshot=s.id and b.retain_photo=1))""",
                              (subject, frame)).fetchone():
                return 'unavailable', 'missing_view'
            if not retain_view(db, subject, frame, '', None, config):
                return 'unavailable', 'capacity'
            view = db.execute("select asset from visual_views where subject=? and frame=? and target=''",
                              (subject, frame)).fetchone()
        if not view or view[0] != digest:
            return 'unavailable', 'missing_view' if not view else 'pixels_mismatch'
        return 'reused', 'historical'
    if role == 'focus_detail':
        if view:
            if view[0] != digest:
                return 'unavailable', 'pixels_mismatch'
        elif row[1] != row[2]:
            return 'unavailable', 'original_released'
        else:
            original = db.execute('select data from assets where id=?', (row[1],)).fetchone()
            if not original or encoded_view(original[0], box) != data:
                return 'unavailable', 'pixels_mismatch'
    elif row and digest not in (row[1], row[2]):
        return 'unavailable', 'pixels_mismatch'
    if not retain_view(db, subject, frame, '', None, config):
        return 'unavailable', 'capacity'
    if box and not retain_view(db, subject, frame, target, box, config):
        return 'unavailable', 'capacity'
    sid = _snapshot(db, subject, frame, captured)
    for source in sources:
        key = source + ':photo:' + frame
        db.execute('insert or ignore into bindings values(?,?,?,1)', (subject, key, sid))
        binding = db.execute('select snapshot,retain_photo from bindings where subject=? and source_id=?',
                             (subject, key)).fetchone()
        if not binding[1] or binding[0] != sid:
            return 'unavailable', 'binding_conflict'
        db.execute('insert or ignore into media_sources values(?,?,?)', (subject, source, sid))
        if box:
            db.execute('insert or ignore into focus_bindings values(?,?,?,?,?)',
                       (subject, frame, target, region, key))
    return ('reused', 'existing_view') if view else ('saved', 'crop' if box else 'overview')


def record(store, subject, source_ids, activity, attempt, pictures, status):
    if not subject or not activity or type(attempt) is not int or attempt < 1:
        raise ValueError('invalid cognition image identity')
    if status not in ('accepted', 'rejected', 'unknown'):
        raise ValueError('invalid cognition image status')
    sources = tuple(dict.fromkeys(s for s in source_ids if s)) or ('activity:' + activity,)
    encoded_sources = json.dumps(sources, ensure_ascii=False)
    now = time()
    with store.db() as db:
        # This runs on the foreground model return path. Let its caller log a
        # missed receipt instead of holding up speech behind a long maintenance job.
        db.execute('pragma busy_timeout=200')
        db.execute('begin immediate')
        if db.execute("""select 1 from cognition_withdrawals where subject=? and kind='source'
            and id in (select value from json_each(?))""", (subject, encoded_sources)).fetchone():
            return []
        for number, item in enumerate(pictures, 1):
            role, ref = item.get('role') or '', item.get('ref') or ''
            frame, data = item.get('frame') or '', item.get('data') or b''
            target = (item.get('target') or '') if role in _CROPS else ''
            box = item.get('region') if role in _CROPS else None
            if box is not None and not (isinstance(box, (list, tuple)) and len(box) == 4
                    and all(type(x) in (int, float) and math.isfinite(x) for x in box)
                    and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
                box = None
            captured = item.get('captured')
            if type(captured) not in (int, float) or not 0 < captured <= now + 60:
                captured = None
            digest = sha256(data).hexdigest() if data else ''
            imported = not frame and role in ('video_frame', 'current') and captured is not None and bool(digest)
            if imported:
                frame = uuid5(NAMESPACE_URL, json.dumps([subject, captured, digest])).hex
            if frame and db.execute("""select 1 from cognition_withdrawals where subject=?
                       and kind='frame' and id=?""", (subject, frame)).fetchone():
                continue
            actual = db.execute('select captured from frames where subject=? and id=?', (subject, frame)).fetchone()
            if actual:
                captured = actual[0]
            key = subject, activity, attempt, number
            prior = db.execute("""select source_ids,ref,role,frame,target,region,status,sent_asset
                from cognition_images where subject=? and activity_id=? and attempt=? and ordinal=?""", key).fetchone()
            region = json.dumps(box, separators=(',', ':'))
            if prior:
                if tuple(prior) != (encoded_sources, ref, role, frame, target, region, status, digest):
                    raise ValueError('conflicting cognition image receipt')
                continue
            retention, reason = 'skipped', status
            if status == 'accepted':
                db.execute('savepoint picture')
                try:
                    retention, reason = _save(db, store.config, subject, sources, frame, data, digest,
                                              target, box, captured, role, imported)
                except (ValueError, OSError, OverflowError):
                    retention, reason = 'unavailable', 'invalid_image'
                if retention == 'unavailable':
                    db.execute('rollback to picture')
                db.execute('release picture')
            db.execute("""insert into cognition_images values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (*key, encoded_sources, ref, role, frame, captured, target, region, status, retention,
                        reason, now, digest))
        return receipts(db, subject, activity, attempt)
