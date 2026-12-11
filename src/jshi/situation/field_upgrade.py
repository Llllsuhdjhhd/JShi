"""Preserve accepted records and their original time when opening an existing field."""

import json
from time import time

from .field import PLACE, PEOPLE, EVENTS
from .field_journal import pack, version
from .questions import CLOSED


def import_existing(db):
    db.execute('create table if not exists field_upgrades(id text primary key)')
    if not db.execute("insert or ignore into field_upgrades values('organizer-to-journal')").rowcount:
        return
    columns = {PLACE: '所在与所见', PEOPLE: '关系', EVENTS: '经过'}
    for head in db.execute('select * from situation_heads').fetchall():
        subject, process = head['subject_id'], head['process_id']
        groups = {}

        def add(session, event, kind, owner, text, at, refs, details=None, seen=None, gap=''):
            if not session or not text:
                return
            source = db.execute(
                """insert into field_inputs(subject,session,source,event,part,captured,received,
                text,meta,lane,urgent,done,receipt) values(?,?,'此前环境场',?,?,?,?,?,?,'field',0,1,?)""",
                (
                    subject,
                    session,
                    event,
                    kind,
                    at,
                    time(),
                    text,
                    pack({'evidence': refs}),
                    pack({'处置': '承接旧记录'}),
                ),
            ).lastrowid
            number = version(db, subject) + 1
            saved = db.execute(
                """insert into field_facts(subject,session,version,kind,owner,text,gap,captured,
                first_seen,last_seen,sources,active,details) values(?,?,?,?,?,?,?,?,null,?,?,1,?)""",
                (
                    subject,
                    session,
                    number,
                    kind,
                    owner,
                    text,
                    gap,
                    at,
                    seen,
                    pack([source]),
                    pack(details or {}),
                ),
            ).lastrowid
            groups.setdefault(session, []).append(
                {
                    '处置': '承接旧记录',
                    '事实': saved,
                    '类别': kind,
                    '对象': owner,
                    '内容': text,
                    '依据': [source],
                    '时刻': at,
                }
            )

        summary = db.execute(
            'select * from environment_assessments where subject=? and process=?', (subject, process)
        ).fetchone()
        observed = set()
        if summary:
            data = json.loads(summary['data'])
            for section, row in data.get('概况', {}).items():
                if section in columns:
                    add(
                        summary['session'],
                        'summary:' + section,
                        columns[section],
                        '',
                        row['text'],
                        row['at'],
                        data.get('evidence', []),
                    )
                    observed.update((r['source'], r['event'], section) for r in row.get('basis', []))
            for idx, row in enumerate(data.get('现场人物', [])):
                public = {
                    k: v
                    for k, v in row.items()
                    if k in ('身份', '在场', '最后所见', '观察', '推测', '候选', '交往', '过去关系')
                }
                add(
                    summary['session'],
                    'person:' + str(idx),
                    '人物现况',
                    row['对象'],
                    '。'.join(str(v) for v in public.values() if v),
                    row.get('captured_at') or summary['at'],
                    row.get('evidence', []),
                    public,
                    row.get('last_seen_at'),
                )
        for r in db.execute(
            'select rowid,* from environment_material where subject=? and process=? order by at',
            (subject, process),
        ):
            if r['section'] in columns and (r['source'], r['event'], r['section']) not in observed:
                add(
                    r['session'],
                    'material:' + str(r['rowid']),
                    columns[r['section']],
                    '',
                    r['text'],
                    r['at'],
                    [r['event']],
                )
        if db.execute("select 1 from sqlite_master where name='situation_questions'").fetchone():
            for q in db.execute(
                '''select q.*,d.object,d.gap,(select session from situation_question_event_sessions e
                where e.subject=q.subject and e.evidence=q.last_evidence limit 1) as session from situation_questions q
                left join environment_question_details d on d.question_id=q.id where q.subject=? and q.process=?''',
                (subject, process),
            ):
                if q['state'] not in CLOSED:
                    add(
                        q['session'] or (summary['session'] if summary else ''),
                        'question:' + q['id'],
                        '疑问',
                        q['object'] or '',
                        q['original'],
                        q['at'],
                        [q['last_evidence']],
                        gap=q['gap'] or q['basis'],
                    )
        for session, changes in groups.items():
            number = version(db, subject) + 1
            for change in changes:
                db.execute('update field_facts set version=? where id=?', (number, change['事实']))
                db.execute('insert into field_fact_evidence values(?,?)', (change['事实'], change['依据'][0]))
                change['快照'] = dict(
                    db.execute('select * from field_facts where id=?', (change['事实'],)).fetchone()
                )
                db.execute(
                    'insert into field_fact_history values(?,?,?,?,?,?)',
                    (subject, session, change['事实'], number, change['时刻'], pack(change['快照'])),
                )
            from .field_continuity import save
            save(db, subject, session, number, changes)
            db.execute(
                'insert into field_versions values(?,?,?,?,?,?)',
                (subject, number, session, time(), pack(changes), pack([c['依据'][0] for c in changes])),
            )
