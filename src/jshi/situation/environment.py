"""Two background lanes over the durable field inbox: settlement and slower review."""

import json
from math import isfinite
from threading import Condition, Thread
from time import time

from . import field_experience, field_journal as journal, field_tracks
from .field import EVENTS, PEOPLE, PLACE, feedback_schema, open_refs
from .field_protocol import (COLUMN, FIELD, FIRST_VIEW, SLOW, checked, choices, contract,
                             field_schema, slow_schema, visual_clauses)
from jshi.models.schema_check import validate

BATCH_SIZE = 8
OBSERVATION_BATCH_SIZE = 3
TRACK_BATCH_SIZE = 24
BATCH_WINDOW = 0.7


def group_tracks(rows):
    """Batch equal consecutive tracker reports; the model still decides their disposition."""
    grouped = []
    last = None
    for raw in rows:
        row = dict(raw)
        meta = json.loads(row['meta'])
        signature = None
        if row['source'] == '人物' and not row['urgent'] and meta.get('suggestion') == '刷新':
            signature = (
                row['part'],
                meta.get('capture_id'),
                row['text'],
                [
                    (
                        p['track'],
                        p['presence'],
                        p['identity_status'],
                        p['box'],
                        p.get('object_id'),
                        p.get('identity_evidence'),
                    )
                    for p in meta.get('tracks', [])
                ],
            )
        if signature is not None and last == signature:
            prior = grouped[-1]
            row['members'] = prior.get('members', [prior['id']]) + [row['id']]
            row['start'] = prior.get('start', prior['captured'])
            grouped[-1] = row
        elif len(grouped) < BATCH_SIZE:
            grouped.append(row)
        else:
            break
        last = signature
    return grouped


def field_port(process, snapshot):
    running = getattr(getattr(process, 'vision', None), 'field_organizer', None)
    if running:
        return running
    if snapshot and 'field_state' in snapshot:
        return FieldInbox(process.situation)
    return None


class FieldInbox:
    """A frozen reading can return evidence even when the background model is stopped."""

    def __init__(self, store, *, original=None):
        self.store = store
        self.original = original
        self.condition = Condition()

    def submit(self, subject, session, source, event, at, material):
        parts = {
            k: v
            for k, v in material.items()
            if k in (PLACE, PEOPLE, EVENTS) and isinstance(v, str) and v.strip()
        }
        if not parts or not session or not event or not isfinite(at) or at <= 0:
            return
        meta = {k: v for k, v in material.items() if k not in (PLACE, PEOPLE, EVENTS)}
        meta.setdefault('evidence', [event])
        if source in ('快看','慢看','固定场景','人物'):
            meta.setdefault('sample_frame',event)
        by_part = meta.pop('evidence_by_part', {})
        key = meta.get('material_id', event)
        lane = meta.pop('lane', 'field')
        images = {}
        if self.original and source in ('快看', '慢看', '固定场景', '人物'):
            for ref in dict.fromkeys(
                [*meta['evidence'], *([meta['sample_frame']] if meta.get('sample_frame') else [])]
            ):
                image = self.original(subject, ref)
                if image:
                    images[ref] = image
        urgent = bool(meta.get('feedback') or meta.get('urgent') or
                      meta.get('conflicts') and not (source == '人物' and field_tracks.anonymous(meta)))
        with self.store._transaction(write=True) as db:
            journal.save_pixels(db, subject, images)
            for part, text in parts.items():
                db.execute(
                    """insert or ignore into field_inputs(subject,session,source,event,part,captured,
                    received,text,meta,lane,urgent) values(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        subject,
                        session,
                        source,
                        key,
                        part,
                        at,
                        time(),
                        text,
                        journal.pack({**meta,'evidence':by_part[part]} if part in by_part else meta),
                        lane,
                        int(urgent),
                    ),
                )
        with self.condition:
            self.condition.notify_all()

    def conversation(self, subject, session, event, at, text, evidence):
        self.submit(subject, session, '交谈', event, at, {PEOPLE: text, 'evidence': evidence})

    def feedback(self, subject, session, source, event, snap, frozen, refs, feedback):
        state = snap.get('field_state', {})
        version = state.get('version', 0)
        schema = feedback_schema(
            open_refs(frozen['context']),
            version=version,
            evidence=refs,
            facts=snap.get('environment_fact_refs', ()),
            native=True,
            slow=source == '慢思考',
        )
        for index, row in enumerate(feedback):
            if not schema['maxItems']:
                return
            try:
                validate(row, schema['items'])
            except (TypeError, ValueError):
                continue
            if row['类型'] == '暂无线索':
                target = state.get('facts', {}).get(row['问题'])
                if target:
                    at = time()
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """insert or ignore into field_inputs(subject,session,source,event,part,captured,
                            received,text,meta,lane,urgent,done,receipt) values(?,?,?,?,?,?,?,?,?,'field',0,1,?)""",
                            (
                                subject,
                                session,
                                source,
                                f'{event}:{index}',
                                '疑问',
                                at,
                                at,
                                '核对后暂无线索',
                                journal.pack(
                                    {'evidence': [], 'target': target['id'], 'read_version': version}
                                ),
                                journal.pack([{'操作': '暂无线索', '目标': target['id']}]),
                            ),
                        )
                continue
            if row['类型'] == '现场陈述':
                for code in row['新证据']:
                    utterance = refs[code]
                    if not utterance.text or row['摘录'] not in utterance.text:
                        continue
                    owners = (
                        {p: '本句已确认发言人' for p in utterance.people}
                        if len(utterance.people) == 1
                        else {}
                    )
                    self.submit(
                        subject,
                        session,
                        '交谈陈述',
                        utterance.material_id + ':' + row['摘录'],
                        utterance.at,
                        {
                            EVENTS: '自述：' + row['摘录'],
                            'evidence': [utterance.material_id],
                            'owners': owners,
                        },
                    )
                continue
            target = state.get('facts', {}).get(row.get('事实') or row.get('问题'))
            if not target:
                continue
            cited = [refs[c] for c in row['新证据']]
            raw = list(
                dict.fromkeys(
                    i for r in cited for i in (r.related if r.visual and r.related else (r.material_id,))
                )
            )
            conflict = row['类型'] == '矛盾'
            text = (
                row['对象'] + '。原说法：' + row['原说法'] + '。新线索：' + row['新线索']
                if conflict
                else row['进度']
                + '。'
                + row['内容']
                + ('。仍待解：' + row['仍待解'] if row.get('仍待解') else '')
            )
            self.submit(
                subject,
                session,
                source,
                f'{event}:{index}',
                max(r.at for r in cited),
                {
                    EVENTS: text,
                    'evidence': raw,
                    'feedback': {
                        'target': target['id'],
                        'text': target['text'],
                        'sources': json.loads(target['sources']),
                        '新证据原话': [r.text for r in cited if not r.visual and getattr(r, 'text', '')],
                        '新观察': [r.text for r in cited if r.visual and getattr(r, 'text', '')],
                        'version': version,
                        'kind': row.get('进度', row['类型']),
                        'verdict': row.get('复核结论', ''),
                        'reason': row.get('复核理由', ''),
                        'section': row.get('记入', ''),
                    },
                    'lane': 'slow' if source == '快思考' and conflict else 'field',
                },
            )

    def live(self, *args, **kwargs):
        # Native readers freeze the inbox and the accepted state in the same SQLite transaction.
        return ()


class EnvironmentField(FieldInbox):
    def __init__(self, store, ask, slow_ask, *, original=None, session_for_time=None, on_error=None, trajectory_reader=None):
        super().__init__(store, original=original)
        self.trajectory_reader = trajectory_reader
        self.ask, self.slow_ask = ask, slow_ask
        self.session_for_time, self.on_error = session_for_time, on_error
        self.closed = False
        self.threads = []
        self.review_retry = 0
        with store._transaction() as db:
            journal.initialize(db)
        from .field_upgrade import import_existing

        with store._transaction(write=True) as db:
            import_existing(db)
        store.environment_field = self
        for lane in ('field', 'review'):
            thread = Thread(target=self._worker, args=(lane,), name='environment-' + lane, daemon=True)
            self.threads.append(thread)
            thread.start()

    def summary(self, subject, at, capture='', place_start=0):
        from jshi.vision.look_result import LookSummary

        session = self.session_for_time(at) if self.session_for_time else ''
        with self.store._transaction() as db:
            rows = db.execute(
                """with past as (
                select h.*,row_number() over(partition by fact order by captured desc,version desc) as n
                from field_fact_history h where subject=? and session=? and captured<=?)
                select snapshot from past where n=1 and json_extract(snapshot,'$.active')=1
                and exists(select 1 from field_inputs i where i.id in
                   (select value from json_each(json_extract(snapshot,'$.sources')))
                   and json_extract(i.meta,'$.capture_id')=? and i.captured<=?
                   and (coalesce(json_extract(i.meta,'$.look.place_start'),0)=? or json_extract(snapshot,'$.kind')='人物现况'))
                order by captured desc,fact desc limit 8""",
                (subject, session, at, capture, at, place_start),
            ).fetchall()
        facts = []
        for row in rows:
            item = json.loads(row['snapshot'])
            facts.append({'event': str(item['id']), 'section': item['kind'], 'text': item['text']})
        return LookSummary({}, facts, place_start)

    def _worker(self, lane):
        while True:
            with self.condition:
                if self.closed:
                    return
                try:
                    job, delay = self._next(lane)
                except Exception as exc:
                    if self.on_error:
                        self.on_error('', exc)
                    self.condition.wait(timeout=1)
                    continue
                if job is None:
                    self.condition.wait(timeout=delay)
                    continue
            kind, subject, rows = job
            try:
                if kind == 'experience':
                    field_experience.review(self.store, subject, self.ask)
                elif kind == 'portrait':
                    field_experience.deliver_portrait(self.store, rows[0])
                elif kind == 'slow':
                    self._review_dispute(rows[0])
                else:
                    sources = {ref for row in rows for ref in json.loads(row['meta']).get('evidence', ())}
                    with self.store.writers.writing(subject, '环境场整理', sources, rows[0]['text']):
                        self._settle(subject, rows)
            except Exception as exc:
                if kind in ('experience', 'portrait'):
                    self.review_retry = time() + 30
                else:
                    ids = [i for r in rows for i in r.get('members', [r['id']])]
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """update field_inputs set attempts=attempts+1,last_error=?,isolated_retry=?,
                            retry=?+min(60,2*(attempts+1)) where done=0 and id in
                            (select value from json_each(?))""",
                            (str(exc)[:240], int(isinstance(exc, ValueError)), time(), journal.pack(ids)),
                        )
                if self.on_error:
                    self.on_error(subject, exc)
            with self.condition:
                self.condition.notify_all()

    def _next(self, lane):
        now = time()
        with self.store._transaction() as db:
            kind = 'field' if lane == 'field' else 'slow'
            first = db.execute(
                """select * from field_inputs where lane=? and done=0 and retry<=?
                order by urgent desc,case when attempts=0 then received else retry end,id limit 1""",
                (kind, now),
            ).fetchone()
            if first:
                rows = db.execute(
                    """select * from field_inputs where lane=? and subject=? and session=? and done=0
                    and retry<=? order by urgent desc,case when attempts=0 then received else retry end,id limit ?""",
                    (
                        kind,
                        first['subject'],
                        first['session'],
                        now,
                        1 if kind == 'slow' or first['isolated_retry'] else BATCH_SIZE * 8,
                    ),
                ).fetchall()
                if kind == 'field':
                    # Anonymous boxes have a compact per-sample model contract. Keep
                    # semantic observations on their own contract, including known faces.
                    def measured(row):
                        return row['source'] == '人物' and field_tracks.anonymous(json.loads(row['meta']))
                    def visual_group(row):
                        if row['source'] == '慢看' and 'observed_since' in json.loads(row['meta']):
                            return ('慢看',row['event'])
                        return ()
                    group = visual_group(first)
                    tracks_only = measured(first)
                    rows = [row for row in rows if measured(row) == tracks_only and visual_group(row) == group and
                            (row['id'] == first['id'] or not row['isolated_retry'])]
                    limit = TRACK_BATCH_SIZE if tracks_only else OBSERVATION_BATCH_SIZE
                    rows = rows[:limit] if tracks_only else group_tracks(rows)[:limit]
                wait = first['received'] + BATCH_WINDOW - now
                if (
                    kind == 'field'
                    and not first['urgent']
                    and len(rows) < limit
                    and wait > 0
                    and db.execute(
                        'select 1 from field_versions where subject=? and session=? limit 1',
                        (first['subject'], first['session']),
                    ).fetchone()
                ):
                    return None, wait
                return (kind, first['subject'], [dict(r) for r in rows]), None
            if lane == 'review' and now >= self.review_retry:
                portrait = db.execute(
                    'select * from field_portrait_jobs where done=0 order by captured limit 1'
                ).fetchone()
                if portrait:
                    return ('portrait', portrait['subject'], [dict(portrait)]), None
            if lane == 'review' and now >= self.review_retry and (row := field_experience.due(db, now)):
                return ('experience', row['subject'], []), None
            retry = db.execute(
                'select min(retry) from field_inputs where lane=? and done=0', (kind,)
            ).fetchone()[0]
        delays = [max(0.05, retry - now)] if retry else []
        if lane == 'review':
            delays.append(5)
        return None, min([5, *delays])

    def _review_dispute(self, row):
        meta = json.loads(row['meta'])
        f = meta['feedback']
        with self.store._transaction() as db:
            old = db.execute(
                'select text,source,captured from field_inputs where subject=? and id in (select value from json_each(?))',
                (row['subject'], journal.pack(f['sources'])),
            ).fetchall()
        material = {
            '原认识': f['text'],
            '当时依据': [
                {
                    '来源': r['source'],
                    '原描述': r['text'][:400],
                    '相对新证据秒': round(r['captured'] - row['captured'], 1),
                }
                for r in old
            ],
            '新证据原话': f.get('新证据原话', []),
            '新观察': f.get('新观察', []),
            '快思考提请': row['text'],
            '所读场版本': f['version'],
        }
        result = checked(
            lambda *a, **k: self.slow_ask(row['subject'], *a, **k), SLOW, material, slow_schema()
        )
        meta['feedback'] = {**f, 'kind': '矛盾复核', 'verdict': result['结论']}
        with self.store._transaction(write=True) as db:
            db.execute(
                """insert or ignore into field_inputs(subject,session,source,event,part,captured,received,
                text,meta,lane,urgent) values(?,?,?,?,?,?,?,?,?,'field',1)""",
                (
                    row['subject'],
                    row['session'],
                    '慢思考复核',
                    str(row['id']),
                    EVENTS,
                    row['captured'],
                    time(),
                    journal.pack(result),
                    journal.pack(meta),
                ),
            )
            db.execute(
                'update field_inputs set done=1,receipt=? where id=?', (journal.pack(result), row['id'])
            )

    def _settle(self, subject, rows):
        if rows[0]['source'] == '人物' and field_tracks.anonymous(json.loads(rows[0]['meta'])):
            return field_tracks.settle(self.store, subject, rows, self.ask)
        session = rows[0]['session']
        batch = {'E' + str(i): row for i, row in enumerate(rows, 1)}
        metas = {k: json.loads(r['meta']) for k, r in batch.items()}
        from .place_recall import recognize

        verified = {}
        for key, row in batch.items():
            m = metas[key]
            if row['source'] in ('慢看', '固定场景'):
                identity = (row['event'], row['source'])
                if identity not in verified:
                    verified[identity] = recognize(self.store, subject, row, m, self.ask) or {}
                m.update(verified[identity])
        latest = max(r['captured'] for r in rows)
        with self.store._transaction() as db:
            base = journal.version(db, subject)
            facts = journal.facts(db, subject, session)
            tracker = next((r for r in facts if r['kind'] == field_tracks.TRACK_KIND), None)
            facts = [r for r in facts if r['kind'] != field_tracks.TRACK_KIND]
            important = {m['feedback']['target'] for m in metas.values() if m.get('feedback')}
            targets = journal.aliases(
                [r for r in facts if r['id'] in important]
                + [r for r in facts if r['id'] not in important][:80]
            )
            history = field_experience.recall(db, subject, field_experience.anchors(metas.values()))
            past = {}
            if not facts:
                prior = db.execute(
                    'select session from field_versions where subject=? and session<>? order by version desc limit 1',
                    (subject, session),
                ).fetchone()
                if prior:
                    past['上次会话末次记录'] = [
                        journal.describe_fact(r) for r in journal.facts(db, subject, prior['session'])[:6]
                    ]
                head = self.store._head(db, subject)
                fields = self.store._fields(db, subject, head['process_id'])
                past.update(
                    {
                        k: r['value']
                        for k, r in fields.items()
                        if r['session_id'] == session and r.get('value')
                    }
                )
        # The organizer pulls trajectories as of the observation, even between scheduled updates.
        paths = {}
        for key, row in batch.items():
            m = metas[key]
            if self.trajectory_reader and row['source'] in ('快看', '慢看'):
                query = (m.get('sample_frame') or row['event'], m.get('observed_since'))
                if query not in paths:
                    paths[query] = self.trajectory_reader(subject, *query)
                if path := paths[query]:
                    m['aligned_path'] = path
        path_images = {}
        for path in paths.values():
            if path and self.original:
                for ref in path['evidence']:
                    if ref not in path_images and (image := self.original(subject, ref)):
                        path_images[ref] = image
        pictures = {
            ref: '图' + str(i)
            for i, ref in enumerate(dict.fromkeys(ref for m in metas.values() for ref in (*m['evidence'], *m.get('aligned_path', {}).get('evidence', []))), 1)
        }
        evidence = {}
        path_refs = {}
        for key, row in batch.items():
            meta = metas[key]
            item = {
                '来源': row['source'],
                '栏目': row['part'],
                '原描述': row['text'][:600],
                '相对本批末条秒': round(row['captured'] - latest, 1),
                '共同出处': [pictures[r] for r in meta['evidence']],
            }
            if path := meta.get('aligned_path'):
                signature = (tuple(path['evidence']),path['text'])
                first = path_refs.setdefault(signature,key)
                item['同期人物轨迹'] = ({'轨迹':path['text'], '取样':[pictures[r] for r in path['evidence']]}
                                    if first == key else '同'+first)
            if row['source'] == '慢看' and row['part'] == PLACE and meta.get('原描述'):
                item['末图原描述'] = meta['原描述']
            if row.get('last_error'):
                item['上次未采纳的原因'] = row['last_error']
            if look := meta.get('look'):
                item['观察建议'] = {
                    k: v for k, v in look.items() if k in ('delta', 'visibility', 'position', 'judgment')
                }
                target = look.get('target')
                if target:
                    item['参照'] = next(
                        (k for k, r in targets.items() if str(r['id']) == str(target[0])), '此前观察'
                    )
            if meta.get('room_anchor') is not None:
                item['已有房间关联'] = meta['room_anchor']
            if 'unit_basis' in meta:
                item['地点复核'] = {'所在单位': meta.get('unit_name') or '待辨', '依据': meta['unit_basis']}
            if meta.get('tracks'):
                item['人体轨迹'] = [
                    {
                        '本次轨迹': p['track'],
                        '画面位置百分比': [round(v * 100) for v in p['box']],
                        '可见': p['presence'] == 'present',
                        '距末见秒': round(row['captured'] - p['last_seen'], 1),
                        '身份状态': p['identity_status'],
                        **(
                            {
                                '交叉前依据': '已回查原帧与人体对应',
                                '前后身份归属': '相同'
                                if p['before_crossing']['object_id'] == p['object_id'] and p['object_id']
                                else '分别记录',
                            }
                            if p.get('before_crossing')
                            else {}
                        ),
                        '称呼': meta.get('owners', {}).get(p.get('object_id'), ''),
                    }
                    for p in meta['tracks']
                ]
            if meta.get('conflicts'):
                item['争议对象'] = meta['conflicts']
            if f := meta.get('feedback'):
                item['反馈'] = {
                    '类型': f['kind'],
                    '所读版本': f['version'],
                    '原认识': f['text'],
                    '新证据原话': f.get('新证据原话', []),
                    '新观察': f.get('新观察', []),
                    '复核结论': f.get('verdict', ''),
                    '复核理由': f.get('reason', ''),
                    '记入': f['section'],
                    '对应项': next((k for k, r in targets.items() if r['id'] == f['target']), '原项已撤回'),
                }
            if len(row.get('members', [])) > 1:
                item['连续采样数'] = len(row['members'])
                item['连续采样起点距批末秒'] = round(row['start'] - latest, 1)
            evidence[key] = item
        material = {'旧场': {k: journal.describe_fact(r) for k, r in targets.items()}, '新材料': evidence}
        if tracker and tracker['captured'] <= latest:
            material['最近人体取样'] = {'内容': tracker['text'], '距本批末秒':round(latest-tracker['captured'],1)}
        if history:
            material['历史经验'] = history
        if past:
            material['旧场参考（按原时段理解）'] = past
        if all(row['source'] == '慢看' and 'observed_since' in metas[key]
               for key, row in batch.items()):
            from . import field_visual
            answer = field_visual.settle(self.ask, material, batch, targets)
        else:
            answer = checked(self.ask, FIELD, material, field_schema(batch, targets))
        if not any(COLUMN[r['kind']] == PLACE for r in facts) and not any(
            item['操作'] in ('新增', '待核') and COLUMN.get(item.get('类别')) == PLACE
            for items in answer.values() for item in items
        ):
            self._first_view(batch, answer)

        with self.store._transaction(write=True) as db:
            if db.execute(
                'select count(*) from field_inputs where done=0 and id in (select value from json_each(?))',
                (journal.pack([r['id'] for r in rows]),),
            ).fetchone()[0] == len(rows):
                journal.save_pixels(db, subject, path_images)
                for key, meta in metas.items():
                    db.execute(
                        'update field_inputs set meta=? where id=?', (journal.pack(meta), batch[key]['id'])
                    )
                journal.commit_field(db, subject, session, batch, targets, answer, base)

    def _first_view(self, batch, answer):
        excerpts = {}
        for ref, row in batch.items():
            if row['source'] in ('快看', '慢看') and row['part'] == PLACE:
                for clause in visual_clauses(row['text']):
                    excerpts[f'句{len(excerpts) + 1}'] = (ref, clause)
        if not excerpts:
            return
        selected = checked(
            self.ask, FIRST_VIEW, {code: clause for code, (_, clause) in excerpts.items()},
            contract('environment_first_view', {'所见依据': choices((*excerpts, '未知'))}),
        )['所见依据']
        if selected == '未知':
            return
        ref, clause = excerpts[selected]
        # Preserve the observer's actual words. The model chose this basis for the first view.
        changes = [item for item in answer[ref] if item['操作'] != '不写']
        changes.append({'操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '镜头所见',
                        '内容': clause, '缺口': '', '依据性质': '目击', '实见人体': False,
                        '依据': [ref], '细项': {}, '关联经过': []})
        answer[ref] = changes

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        for thread in self.threads:
            thread.join()
