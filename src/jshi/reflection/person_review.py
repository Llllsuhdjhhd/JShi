"""Bring accepted reflection and person-portrait decisions to the same scoped experience reviewer."""
import json

from . import experience_updates as updates


def pending(executor, subject):
    namespace = getattr(getattr(executor.process, 'activity_ledger', None), 'memory_namespace', None)
    portrait_origin = 'portrait:' + namespace if namespace else 'portrait'
    with executor.store.connect() as db:
        row = db.execute("""select i.id,i.created,i.payload from insights i
            where i.subject=? and exists(select 1 from json_each(i.outlets) where value='person_experience')
            and json_extract(i.payload,'$.object_id') != '' and not exists(
                select 1 from person_review_receipts r where r.subject=i.subject and r.origin='reflection'
                and r.source_key=i.id) order by i.created,i.id limit 1""", (subject,)).fetchone()
        cursor = db.execute("""select coalesce(max(seq),0) from person_review_receipts
                               where subject=? and origin=?""", (subject, portrait_origin)).fetchone()[0]
    candidates = []
    if row:
        item = json.loads(row['payload'])
        candidates.append(dict(origin='reflection', key=row['id'], person=item['object_id'], seq=0,
                               at=row['created'], sources=item['source_ids'], material=item['content']))
    reader = getattr(getattr(executor.process, 'long_term_experience', None), 'next_portrait_review', None)
    policy = getattr(executor.store, 'withdrawal_policy', None)
    if policy and policy.quarantine_backend(subject):
        reader = None
    while reader and (portrait := reader(subject, cursor)):
        if namespace:
            # Match pre-namespace receipts by stable revision AND person. Never
            # advance a new store from the old store's numeric high-water mark.
            with executor.store.connect() as db:
                legacy = db.execute("""SELECT 1 FROM person_review_receipts
                    WHERE subject=? AND origin='portrait' AND person=? AND source_key=?""",
                    (subject, portrait['person'], portrait['key'])).fetchone()
            if legacy:
                if portrait['seq'] <= cursor:
                    raise ValueError('人物修订序号没有前进')
                cursor = portrait['seq']
                continue
            portrait = dict(portrait, receipt_origin=portrait_origin)
        candidates.append(portrait)
        break
    if candidates:
        source = min(candidates, key=lambda item:item['at'])
        return {'scope':'person', 'key':source['person'], 'external':source}


def observation(process, subject, source):
    """Resolve each cited event to original inputs where the field has a grounded link."""
    ids = source['sources']
    expand = getattr(getattr(process, 'long_term_experience', None), 'event_sources', None)
    events = expand(subject, ids) if expand else {}
    lookup = getattr(getattr(process, 'activity_ledger', None), 'experiences_by_ids', None)
    candidates = {key for ident in ids for key in (events.get(ident) or (ident,))}
    segments = {s.segment_id:s.source_ids for s in lookup(subject, tuple(candidates))} if lookup else {}
    links_for = {ident:{key for link in (events.get(ident) or (ident,)) for key in (segments.get(link) or (link,))}
                 for ident in ids}
    inputs = getattr(getattr(process, 'repository', None), 'input_sources', None)
    raw_inputs = inputs(subject,source['person'],set().union(*links_for.values())) if inputs else {}
    roots = set()
    dependencies = {}
    for ident in ids:
        links = {key for link in links_for[ident] for key in (raw_inputs.get(link) or (link,))}
        linked = process.situation.for_sources(subject, links, person_id=source['person'])
        for row in linked:
            fields = set(row['field_details']).intersection(row['changes'])
            dependencies.setdefault(row['revision'],set()).update(fields)
        raw = {ref for row in linked for detail in row['field_details'].values() for ref in detail['evidence']}
        roots.update(raw or links)
    field = ('本次修订采用的人物白描' if source.get('painting') else '人物白描的经验修订'
             if source['origin'] == 'portrait' else '已接纳的自省')
    return dict(revision=None, process_id='', source=source['origin'], source_id=source['key'],
                changes={field:source['material']}, occurred_at=source['at'], evidence=ids,
                support_roots=sorted(roots),
                dependencies=[{'revision':rev,'fields':sorted(fields)} for rev,fields in dependencies.items()],
                person_ids=[source['person']], place_id='',
                named_here=False, witnessed=False, live=False, historical=False)


def review(executor, subject, source):
    from .situation import _decisions, _materials
    owner = (subject, 'person', source['person'])
    with executor.store.connect() as db:
        base = updates.checkpoint(db, owner)
        if db.execute('SELECT 1 FROM person_review_receipts WHERE subject=? AND origin=? AND source_key=?',
                      (subject, source.get('receipt_origin', source['origin']), source['key'])).fetchone():
            return base
        archive = updates.load_archive(db, owner)
        generation = updates.person_generation(db, owner)
    pieces = source.get('paintings') or ()
    inputs = [dict(source, material=text, sources=[event], painting=True) for event,text in pieces]
    # Older archives can have a revision receipt without all of its white paintings.
    missing = set(source['sources']).difference(event for event,_ in pieces)
    if missing or not inputs:
        inputs.append(dict(source, sources=sorted(missing), material=source['material'] if not inputs else
                           {'修订理由':source['material'].get('修订理由',''), '依据范围':'仅有本次修订的整体关联'}))
    rows = [observation(executor.process, subject, item) for item in inputs]
    profiles = getattr(executor.process, 'profiles', None)
    visible = {k:v for k,v in archive.items() if not executor.store.invalid_experience(subject,v)}
    payload, refs, targets = _materials(rows, *owner[1:], profiles, visible,
                                        portrait=source['material'] if pieces else None)
    operations = []
    if any(row['support_roots'] for row in rows):
        previous = getattr(executor, '_record_activity_id', '')
        executor._record_activity_id = 'person-review-' + source['key']
        try:
            answer = executor.ask('situation', subject, payload)
        finally:
            executor._record_activity_id = previous
        operations = _decisions(answer, refs, targets, *owner[1:], profiles)
    executor.checkpoint()
    return updates.commit(executor.store, owner, base, base, operations, external=source, generation=generation)
