"""Ground each disputed assertion and its decision in the same bounded process."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import unicodedata

from . import budget


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def normalized(name):
    return ' '.join(unicodedata.normalize('NFKC', name).casefold().split())


def initialize(c):
    c.executescript("""
        begin immediate;
        create table if not exists situation_scopes (
            subject text not null, process text not null, field text not null, number integer not null, introduced integer not null,
            primary key(subject,process,field), unique(subject,process,number));
        create table if not exists situation_aliases (
            subject text not null, process text not null, alias text not null, field text not null,
            primary key(subject,process,alias));
        create table if not exists situation_conflicts (
            id integer primary key, subject text not null, process text not null, field text not null,
            original text not null, proposal text not null, source text not null, source_id text not null,
            base_revision integer not null, recorded_at real not null, reviewable integer not null,
            decision text, resolution text, unique(subject,process,field,source,source_id));
        create index if not exists situation_pending on situation_conflicts(subject,process,reviewable,decision,id);
        create table if not exists situation_invalidations (
            subject text not null, revision integer not null, field text not null, replaced_by integer not null,
            primary key(subject,revision,field,replaced_by));
        create index if not exists situation_replacements on situation_invalidations(subject,replaced_by);
        commit;
    """)
    c.execute('begin immediate')
    repair_aliases = 'accepted_revision' not in {r[1] for r in c.execute('pragma table_info(situation_aliases)')}
    if repair_aliases:
        c.execute('alter table situation_aliases add column accepted_revision integer')
    columns = {r[1] for r in c.execute('pragma table_info(situation_events)')}
    if 'field_details' not in columns:
        c.execute("alter table situation_events add column field_details text not null default '{}'")
        for row in c.execute('select subject_id,process_id,name from situation_fields order by subject_id,process_id,revision,name'):
            register(c,*row,0)
    if 'event_refs' not in columns:
        c.execute("alter table situation_events add column event_refs text not null default '[]'")
    if not c.execute("select 1 from sqlite_master where type='table' and name='situation_claim_material'").fetchone():
        c.execute("""create table situation_claim_material(subject text not null, process text not null, field text not null,
            source text not null, digest text not null, source_id text not null, primary key(subject,process,field,source,digest))""")
        for row in c.execute('select * from situation_events order by event_id'):
            for field, value in json.loads(row['changes']).items():
                detail = json.loads(row['field_details']).get(field,{})
                claim_material(c,row['subject_id'],row['process_id'],field,row['source'],row['source_id'],
                               detail.get('evidence',json.loads(row['evidence'])))
    if 'granular' not in columns:
        c.execute("alter table situation_events add column granular integer not null default 0")
    c.execute("""create table if not exists situation_field_members(subject text not null, kind text not null,
        reference text not null, event_id integer not null, field text not null,
        primary key(subject,kind,reference,event_id,field))""")
    if 'support' not in {r[1] for r in c.execute('pragma table_info(situation_fields)')}:
        c.execute("alter table situation_fields add column support text not null default '{}'")
    if repair_aliases:
        # Earlier hosts could register an alias before rejecting its proposal.
        # Only an adopted change can establish that two names mean the same thing.
        c.execute('delete from situation_aliases')
        for row in c.execute('select subject,process,field,introduced from situation_scopes order by number'):
            alias(c, row['subject'], row['process'], row['field'], row['field'], row['introduced'])
        for row in c.execute("""select subject_id,process_id,revision,field_details from situation_events
                where field_details!='{}' order by event_id"""):
            for name, detail in json.loads(row['field_details']).items():
                if not detail.get('historical_only'):
                    alias(c, row['subject_id'], row['process_id'], detail.get('submitted', name), name, row['revision'])
    c.commit()


def register(c, subject, process, name, revision):
    c.execute("""insert or ignore into situation_scopes(subject,process,field,number,introduced)
        select ?,?,?,coalesce(max(number),0)+1,? from situation_scopes where subject=? and process=?""",
        (subject,process,name,revision,subject,process))
    alias(c,subject,process,name,name,revision)


def alias(c, subject, process, submitted, canonical, revision):
    c.execute('insert or ignore into situation_aliases(subject,process,alias,field,accepted_revision) values(?,?,?,?,?)',
              (subject,process,normalized(submitted),canonical,revision))


def lookup(c, subject, process, submitted):
    row = c.execute('select field from situation_aliases where subject=? and process=? and alias=?',
                    (subject,process,normalized(submitted))).fetchone()
    return row[0] if row else ''


def claim_material(c, subject, process, field, source, source_id, evidence):
    """A retry may carry a new activity ID while using exactly the same recorded inputs."""
    if not evidence:
        return True
    digest = sha256(encoded(sorted(set(evidence))).encode()).hexdigest()
    key = (subject,process,field,source,digest)
    c.execute('insert or ignore into situation_claim_material values(?,?,?,?,?,?)',(*key,source_id))
    first = c.execute("""select source_id from situation_claim_material where subject=? and process=?
        and field=? and source=? and digest=?""",key).fetchone()
    return first['source_id'] == source_id


def state(row):
    if not row:
        return {}
    support = json.loads(row['support'])
    return {**{k:row[k] for k in ('value','revision','occurred_at','source','source_id','session_id')},
            'live':bool(row['live']), 'evidence':json.loads(row['evidence']), 'support':support,
            'person_ids':support.get('person_ids',[]),'place_id':support.get('place_id','')}


def challenge(c, p, target, name, old, assertion, recorded_at, *, reviewable):
    c.execute("""insert or ignore into situation_conflicts
        (subject,process,field,original,proposal,source,source_id,base_revision,recorded_at,reviewable)
        values(?,?,?,?,?,?,?,?,?,?)""",
        (p.subject_id,target,name,encoded(state(old)),encoded(assertion),p.source,p.source_id,p.base_revision,
         recorded_at,int(reviewable)))


def excerpt(text, limit=400):
    if len(text) <= limit:
        return text
    # Keep complete statements, including their conditions and negations.
    boundary = max(text.rfind(mark, 0, limit-30) for mark in '。！？!?\n')
    return (text[:boundary+1] if boundary >= 0 else '') + '〔此条认识超出展示范围，余文省略〕'


def _display(assertion, session):
    if not assertion:
        return '该范围此前没有已登记判断'
    value = assertion.get('value')
    if value is None:
        value = '撤回这项判断'
    moment = datetime.fromtimestamp(assertion['occurred_at'],timezone.utc).astimezone().strftime('%m-%d %H:%M')
    source = assertion['source']
    label = {'quick_speech':'语音快思考','main_cognition':'主体认知','quick_visual':'画面快思考',
             'interaction_writer':'交往快思考','program':'程序判断'}.get(source,source[:30])
    relation = '本会话' if session and assertion['session_id'] == session else '此前会话'
    text = f"{relation}，{moment}，{label}：{excerpt(value)}"
    reason = (assertion.get('support') or {}).get('reason')
    return text + ('（依据：' + excerpt(reason,200) + '）' if reason else '')


def material(c, subject, process, session, visible, fields, *, now, chars, excluded=(), visual_initiative=False):
    """Select live disputes and bind only the references that fit this request."""
    if not process:
        return {}
    rows = c.execute("""select c.*,f.revision as current_revision from situation_conflicts c
        left join situation_fields f on f.subject_id=c.subject and f.process_id=c.process and f.name=c.field
        where c.subject=? and c.process=? and c.reviewable=1 and c.decision is null""",(subject,process))
    ranked = []
    for row in rows:
        if row['field'] in excluded:
            continue
        original, proposed = json.loads(row['original']), json.loads(row['proposal'])
        involves_field = row['field'] in visible
        if visual_initiative and (not involves_field or not session or any(
                assertion and assertion.get('session_id') != session
                for assertion in (original, proposed, fields.get(row['field'])))):
            continue
        unresolved_here = involves_field and row['current_revision'] == original.get('revision')
        # A disagreement about the current version remains relevant. A dispute
        # about a superseded moment recedes even when it is filed late.
        score = budget.recency(now, proposed['occurred_at'], 1200) * (1 + involves_field) + unresolved_here
        if score >= 0.25:
            ranked.append((score, row, original, proposed))
    ranked.sort(key=lambda item:(item[0],item[1]['id']),reverse=True)
    refs, views = {}, {}
    for _, row, original, proposed in ranked:
        latest = fields.get(row['field'])
        code = f'核{len(views)+1}'
        item = {'范围':row['field'],'原先所据的判断':_display(original,session),'待复核的提议':_display(proposed,session)}
        if not latest and row['current_revision']:
            item['此后登记的判断'] = '当前已撤回该范围的判断'
        elif latest and latest['revision'] != original.get('revision'):
            item['此后登记的判断'] = _display(latest,session)
        if proposed.get('reason'):
            item['提议依据'] = excerpt(proposed['reason'],200)
        size = budget.cost({code:item})
        if size > chars:
            continue
        chars -= size
        refs[code] = {'id':row['id'],'process_id':process,'field':row['field'],'revision':row['current_revision'] or 0}
        views[code] = item
    wanted = set(visible) | {r['field'] for r in refs.values()}
    if not wanted:
        return {'has_pending_reviews':True} if ranked else {}
    scopes = {f"知{row['number']}":row['field'] for row in c.execute("""select number,field from situation_scopes where
        subject=? and process=? and field in (select value from json_each(?)) order by number""",
        (subject,process,encoded(sorted(wanted))))}
    context = {'已有认识范围':scopes}
    if views:
        context['待重审'] = views
    return {'scope_refs':scopes, 'review_refs':refs, 'review_context':context, 'has_pending_reviews':bool(ranked)}


def pending_decision(c, p, target, name, meta, old):
    token = meta.get('recheck')
    if not isinstance(token,dict) or token.get('field') != name or token.get('process_id') != target:
        return None
    revision = old['revision'] if old else 0
    if token.get('revision') != revision or revision > p.base_revision:
        return None
    return c.execute("""select * from situation_conflicts where id=? and subject=? and process=? and field=?
        and decision is null and reviewable=1""",(token.get('id'),p.subject_id,target,name)).fetchone()


def invalidate(c, subject, assertion, name, revision):
    if assertion.get('revision'):
        chain = set(assertion.get('support',{}).get('upheld_revisions',()))
        chain.add(assertion['revision'])
        c.executemany('insert or ignore into situation_invalidations values(?,?,?,?)',
                      ((subject,old_revision,name,revision) for old_revision in chain))


def resolve(c, conflict_id, decision, resolution):
    c.execute('update situation_conflicts set decision=?, resolution=? where id=? and decision is null',
              (decision,encoded(resolution),conflict_id))
