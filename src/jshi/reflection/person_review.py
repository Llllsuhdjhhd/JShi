"""Route reflection and person-portrait revisions to the same scoped experience reviewer."""
from . import experience_intake as intake
from . import experience_updates as updates


def pending(executor, subject, *, reflection_only=False, failures=None, now=None):
    import time as _time
    stamp = _time.time() if now is None else now
    def is_blocked(pair):
        if not failures:
            return False
        count, until = failures.get((subject, pair[0], pair[1]), (0, 0.0))
        return count >= 3 or stamp < until
    namespace = getattr(getattr(executor.process, 'activity_ledger', None), 'memory_namespace', None)
    portrait_origin = 'portrait:' + namespace if namespace else 'portrait'
    with executor.store.connect() as db:
        cursor = db.execute("""select coalesce(max(seq),0) from person_review_receipts
                               where subject=? and origin=?""", (subject, portrait_origin)).fetchone()[0]
    candidates = []
    reflection = intake.pending_reflection(executor.store, subject, skip=is_blocked)
    if reflection:
        candidates.append(reflection)
    reader = getattr(getattr(executor.process, 'long_term_experience', None), 'next_portrait_review', None)
    policy = getattr(executor.store, 'withdrawal_policy', None)
    if reflection_only or policy and policy.quarantine_backend(subject):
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
        pair = (portrait.get('scope','person'), portrait.get('owner',portrait['person']))
        if is_blocked(pair):
            if portrait['seq'] <= cursor:
                raise ValueError('人物修订序号没有前进')
            cursor = portrait['seq']
            continue
        candidates.append(portrait)
        break
    if candidates:
        source = min(candidates, key=lambda item:item['at'])
        return {'scope':source.get('scope','person'), 'key':source.get('owner',source['person']), 'external':source}


def observation(process, subject, source):
    """Resolve each cited event to original inputs where the field has a grounded link."""
    ids = source['sources']
    scope = source.get('scope','person')
    place = source['owner'] if scope == 'place' else ''
    person = source['person'] if scope == 'person' else None
    links_for = intake.source_links(process, subject, ids, source['person'])
    scene = getattr(process, 'situation', None)
    roots = set()
    dependencies = {}
    for ident in ids:
        links = links_for[ident]
        linked = scene.for_sources(subject, links | {ident}, person_id=person, place_id=place or None,
                                   limit=16) if scene else []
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
                person_ids=[person] if person else [], place_id=place,
                named_here=False, witnessed=False, live=False, historical=False)


def _protect_scope(operations, source, rows, profiles):
    """A short view or cue must respect the same identity boundaries as the long view."""
    from .situation import _person_attribution_supported
    from jshi.vision.scene import place_name
    scope = source['scope']
    if scope == 'person':
        return
    place = place_name(source['place']) if source['place'] else ''
    for op in operations:
        if op['op'] in ('skip', 'withdraw'):
            continue
        text = '\n'.join([op['content'], op.get('brief',''), op.get('essence',''), *op.get('cues',())])
        if ((scope == 'self' and place and place in text)
                or source['person'] and not _person_attribution_supported(
                    scope, source['owner'], text, rows, profiles, {source['person']})):
            op.update(op='skip', reason='该表述包含原对象的专属信息，不能扩大适用范围。')


def review(executor, subject, source):
    from .situation import _decisions, _materials
    owner = (subject, source.get('scope','person'), source.get('owner',source['person']))
    with executor.store.connect() as db:
        base = updates.checkpoint(db, owner)
        if db.execute('SELECT 1 FROM person_review_receipts WHERE subject=? AND origin=? AND source_key=?',
                      (subject, source.get('receipt_origin', source['origin']), source['key'])).fetchone():
            return base
        if source['origin'] == 'reflection' and not intake.still_accepted(executor.store, db, subject, source):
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
    if owner[1] == 'place' and intake.place_scope(executor.store, subject, source['sources'],
            process=executor.process, person=source['person']) != owner[2]:
        # Its original place is disputed. Do not retry indefinitely or substitute today's location.
        inputs = []
    rows = [observation(executor.process, subject, item) for item in inputs]
    profiles = getattr(executor.process, 'profiles', None)
    if profiles and owner[1] == 'person' and getattr(profiles.get(owner[2]), 'status', '') == 'rejected':
        rows = []
    visible = {k:v for k,v in archive.items() if not executor.store.invalid_experience(subject,v)}
    payload, refs, targets = _materials(rows, *owner[1:], profiles, visible,
                                        portrait=source['material'] if pieces else None)
    operations = []
    if any(row['support_roots'] for row in rows) and not any(
            executor.store.invalid_experience(subject, dict(scope=owner[1], person_ids=row['person_ids'],
                source_refs=[row])) for row in rows):
        previous = getattr(executor, '_record_activity_id', '')
        executor._record_activity_id = owner[1] + '-review-' + source['key']
        try:
            answer = executor.ask('situation', subject, payload)
        finally:
            executor._record_activity_id = previous
        operations = _decisions(answer, refs, targets, *owner[1:], profiles)
        if source['origin'] == 'reflection':
            _protect_scope(operations, source, rows, profiles)
    executor.checkpoint()
    return updates.commit(executor.store, owner, base, base, operations, external=source, generation=generation)
