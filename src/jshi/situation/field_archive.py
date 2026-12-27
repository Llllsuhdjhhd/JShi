"""Durable intake. The high-water mark means enrolled, never that every entry succeeded."""
import json
from hashlib import sha256

from .field_journal import _ROOM_KINDS, pack, speaker_words
from .field_protocol import TRACK_KIND
from . import place_evidence


def initialize(db):
    place_evidence.initialize(db)
    db.execute("""create table if not exists field_review_backoff(
        subject text, lane text, retry real, reason text, primary key(subject,lane))""")
    db.execute("""create table if not exists field_review_items(
        subject text not null,lane text not null,version integer not null,change_idx integer not null,
        fact integer,owner text,status text not null,detail text not null,batch_limit integer default 12,
        fingerprint text default '', primary key(subject,lane,version,change_idx))""")
    db.execute("""create index if not exists review_pending on field_review_items(status,subject,version,change_idx)""")
    db.execute("""create index if not exists review_dependencies on field_review_items(subject,lane,fact,owner)
        where status='失败待复核'""")


def _classify(c, sources):
    kind = c.get('类别')
    lane = 'place' if kind in _ROOM_KINDS else 'person' if kind else 'import'
    if kind == TRACK_KIND or c.get('处置') in ('刷新','不写','待核','已解决') or kind == '疑问':
        return lane, '无可归档增量'
    if not sources or not all(sources):
        return lane, '原始依据缺失'
    # A late observation only skips stale visual poses; a confirmed human
    # statement carries durable personal information even when a newer frame arrived first.
    has_human_speech = any(r['source'] == '交谈陈述' and speaker_words(r) for r in sources)
    if c.get('处置') == '补记当时' and not (lane == 'person' and has_human_speech):
        return lane, '无可归档增量'
    if lane == 'place' and all(r['source'] == '人物' for r in sources):
        return lane, '人物轨迹不能证明地点'
    if not any(r['source'] != '交谈陈述' or speaker_words(r) for r in sources):
        return lane, '无对方原话'
    if lane == 'person' and not any(json.loads(r['meta']).get('owners') for r in sources):
        return lane, '无确认归属'
    return lane, ''


def obsolete(db, subject, version, c):
    if not c.get('事实'):
        return False
    return any((op == '撤回' and v > version) or (term and (term in c.get('内容','') or term in c.get('对象','')))
               for op, v, term in db.execute("""select op,version,retracted from field_changes
                   where subject=? and fact=? and version>=? and (op='撤回' or retracted!='')""",
                                             (subject, c['事实'], version)))


def enroll(db, subject, limit=10):
    cursor = db.execute('select version from field_review_cursor where subject=?', (subject,)).fetchone()
    rows = db.execute("""select version,changes from field_versions where subject=? and version>?
                         order by version limit ?""", (subject, cursor[0] if cursor else 0, limit)).fetchall()
    for version, raw in rows:
        changes = json.loads(raw)
        ids = sorted({i for c in changes for i in c.get('依据', ())})
        sources = {r['id']:r for r in db.execute("""select id,source,meta,text from field_inputs
                   where subject=? and id in (select value from json_each(?))""", (subject, pack(ids)))}
        for idx, c in enumerate(changes):
            cited = [sources.get(i) for i in c.get('依据', ())]
            lane, reason = _classify(c, cited)
            if not reason and obsolete(db, subject, version, c):
                reason = '已撤回或已纠正'
            status = '已跳过' if reason else '待处理'
            lanes = [lane]
            if (lane == 'person' and not reason and c.get('类别') == '人物现况'
                    and any(portrait_candidate(json.loads(r['meta'])) for r in cited)):
                lanes.append('portrait')
            db.executemany("""insert or ignore into field_review_items
                (subject,lane,version,change_idx,fact,owner,status,detail) values(?,?,?,?,?,?,?,?)""",
                [(subject, channel, version, idx, c.get('事实'), c.get('对象',''), status, reason)
                 for channel in lanes])
    if rows:
        db.execute('insert or replace into field_review_cursor values(?,?)', (subject, rows[-1][0]))
    return len(rows)


def portrait_candidate(meta):
    present = [t for t in meta.get('tracks', ()) if t.get('presence') == 'present']
    if len(present) != 1 or not meta.get('evidence'):
        return None
    t = present[0]
    box = t.get('box') or ()
    if (t.get('identity_status') == 'confirmed' and t.get('object_id') and not t.get('conflicted_at')
            and t.get('identity_evidence') and len(box) == 4 and (box[2]-box[0])*(box[3]-box[1]) >= .06):
        return t


# A rejected person edit with a known fact must not block every future
# observation of that person. Preserve the old owner guard for unknown facts
# and for place jobs, where separate observations can reassign one room.
_READY = """ from field_review_items j where j.status='待处理' and not exists(
    select 1 from field_review_items bad where bad.subject=j.subject and bad.lane=j.lane
    and bad.status='失败待复核' and (bad.version,bad.change_idx)<(j.version,j.change_idx)
    and (bad.fact=j.fact or (bad.owner<>'' and bad.owner=j.owner
         and (j.lane<>'person' or coalesce(bad.fact,0)<=0 or coalesce(j.fact,0)<=0))))"""


def due(db):
    return (db.execute("select j.subject,0 as first,1 as n" + _READY + " order by j.version limit 1").fetchone()
            or place_evidence.due(db))


def page(db, subject, limit, *, preferred_lane=''):
    jobs = db.execute("select j.*" + _READY + """ and j.subject=?
        order by j.lane=? desc,j.lane='portrait',j.version,j.change_idx limit ?""",
        (subject, preferred_lane, limit)).fetchall()
    result = []
    if jobs and jobs[0]['lane'] != 'import':
        limit = min(limit, 5)
    for job in jobs:
        if job['lane'] != jobs[0]['lane'] or len(result) >= min(limit, job['batch_limit'],jobs[0]['batch_limit']):
            break
        changes = db.execute("select changes from field_versions where subject=? and version=?",
                             (subject, job['version'])).fetchone()
        c = json.loads(changes[0])[job['change_idx']]
        if obsolete(db, subject, job['version'], c):
            finish(db, dict(job), '已跳过', '已撤回或已纠正')
            continue
        result.append({**job, 'change': c})
        if job['lane'] == 'portrait':
            break
    return result


def request_fingerprint(jobs, prompt, material, schema):
    fingerprint = sha256(pack([prompt, material, schema]).encode()).hexdigest()
    for job in jobs:
        job['fingerprint'] = fingerprint


def pending(db, job):
    return db.execute('''select 1 from field_review_items where subject=? and lane=?
        and version=? and change_idx=? and status='待处理' ''',
        (job['subject'],job['lane'],job['version'],job['change_idx'])).fetchone()


def finish(db, job, status, detail, *, limit=None):
    digest = job.get('fingerprint', '')
    return db.execute("""update field_review_items set status=?, detail=?, fingerprint=?,
            batch_limit=coalesce(?,batch_limit) where subject=? and lane=? and version=? and change_idx=?
            and status='待处理'""", (status, detail, digest, limit, job['subject'], job['lane'],
                                    job['version'], job['change_idx'])).rowcount


def split_or_isolate(store, jobs, error):
    """A truncated batch says nothing about the validity of any individual change."""
    with store._transaction(write=True) as db:
        for job in jobs:
            finish(db, job, '待处理' if len(jobs)>1 else '失败待复核', str(error)[:240],
                   limit=max(1, len(jobs)//2))
