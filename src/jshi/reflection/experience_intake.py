"""Link accepted reflection to the existing per-owner experience reviewer."""
import json

from jshi.textutil import query_terms


# The original portrait and person reflection receipts keep their existing keys.
ROUTES = {
    'person_experience': ('person', 'reflection'),
    'place_experience': ('place', 'reflection:place'),
    'personal_experience': ('self', 'reflection:self'),
}


def source_links(process, subject, ids, person=''):
    """Resolve event, segment and history identifiers without treating a summary as new evidence."""
    expand = getattr(getattr(process, 'long_term_experience', None), 'event_sources', None)
    events = expand(subject, ids) if expand else {}
    lookup = getattr(getattr(process, 'activity_ledger', None), 'experiences_by_ids', None)
    candidates = {key for ident in ids for key in (events.get(ident) or (ident,))}
    segments = {s.segment_id:s.source_ids for s in lookup(subject, tuple(candidates))} if lookup else {}
    links = {ident:{key for link in (events.get(ident) or (ident,)) for key in (segments.get(link) or (link,))}
             for ident in ids}
    inputs = getattr(getattr(process, 'repository', None), 'input_sources', None)
    raw = inputs(subject, person, set().union(*links.values())) if inputs and person else {}
    return {ident:{key for link in roots for key in (raw.get(link) or (link,))} for ident,roots in links.items()}


def place_scope(store, subject, source_ids, *, process=None, person=''):
    """Require a single evidenced place across the whole citation. Never borrow the live location."""
    scene = getattr(store, 'situation', None)
    if not scene or not source_ids or store.withdrawal_policy.intersects(subject, source_ids):
        return ''
    process = process or getattr(store, 'experience_process', None)
    links = source_links(process, subject, source_ids, person)
    places = set()
    for ident, roots in links.items():
        # An overfull page is ambiguous until we can bound it more narrowly.
        rows = scene.for_sources(subject, roots | {ident}, limit=17)
        if not rows or len(rows) > 16 or store.withdrawal_policy.intersects(subject, roots):
            return ''
        invalid = scene.invalidated_fields(subject, [row['revision'] for row in rows])
        for row in rows:
            if invalid.get(row['revision'], set()).intersection(row['changes']):
                return ''
            places.update(row.get('place_ids') or (row['place_id'],))
    return next(iter(places)) if len(places) == 1 else ''


def accepted_source(store, subject, row):
    try:
        item, origin = json.loads(row['payload']), json.loads(row['origin'])
    except (TypeError, ValueError):
        return None
    if not isinstance(item, dict) or not isinstance(origin, dict) or item.get('id') != row['id']:
        return None
    if store._local[1] and (origin.get('space_id'), origin.get('run_purpose')) != store._local[1:]:
        return None
    scope, receipt = ROUTES[row['outlet']]
    person = item.get('person_scope') or ''
    owner = {'person':person, 'place':item.get('place_id'), 'self':subject}[scope]
    ids = item.get('source_ids')
    if (not isinstance(person, str) or not isinstance(item.get('place_id') or '', str)
            or not isinstance(owner, str) or not owner.strip() or not isinstance(ids, list) or not ids
            or not all(isinstance(k, str) and k and not k.startswith('insight:') for k in ids)
            or not isinstance(item.get('content'), str) or not item['content'].strip()
            or person and person != item.get('object_id')
            or store.withdrawal_policy.intersects(subject, (row['id'], 'insight:' + row['id'], ids))):
        return None
    return dict(origin='reflection', receipt_origin=receipt, key=row['id'], seq=0, at=row['created'],
                scope=scope, owner=owner, outlet=row['outlet'], person=person,
                place=item.get('place_id') or '', sources=ids, material=item['content'])


def pending_reflection(store, subject, *, skip=()):
    """An entry can have several destinations. Consume each independently, with no additional queue."""
    with store.connect() as db:
        rows = db.execute("""SELECT i.id,i.created,i.payload,i.origin,o.value AS outlet FROM insights i, json_each(CASE WHEN json_valid(i.outlets) THEN i.outlets ELSE '[]' END) o
            WHERE i.subject=? AND o.value IN ('person_experience','personal_experience','place_experience')
            AND NOT EXISTS (SELECT 1 FROM person_review_receipts r
                WHERE r.subject=i.subject AND r.source_key=i.id AND r.origin=CASE o.value
                    WHEN 'personal_experience' THEN 'reflection:self'
                    WHEN 'place_experience' THEN 'reflection:place' ELSE 'reflection' END)
            ORDER BY i.created,i.id,o.key""", (subject,))
        for row in rows:
            if source := accepted_source(store, subject, row):
                key = (source['scope'], source['owner'])
                blocked = skip(key) if callable(skip) else (key in skip)
                if blocked:
                    continue
                return source


def still_accepted(store, db, subject, source):
    """Check the same handoff under the write lock, after an interruptible model call."""
    row = db.execute("""SELECT i.id,i.created,i.payload,i.origin,o.value AS outlet FROM insights i, json_each(i.outlets) o
        WHERE i.subject=? AND i.id=? AND o.value=?""", (subject, source['key'], source['outlet'])).fetchone()
    return bool(row and accepted_source(store, subject, row) == source)


def for_turn(rows, query, *, require_match=False):
    """Rank only already authorized versions. Self experience needs an actual situational cue."""
    def terms(text):
        return {term for term in query_terms(text) if len(term) > 1}
    topic = terms(query or '')
    scored = []
    for row in rows:
        cues = row.get('cues') or ()
        matches = len(topic.intersection(set().union(*(terms(cue) for cue in cues))))
        overlap = len(topic.intersection(terms(row['content'])))
        # Self cues prioritize a match. A concrete phrase in the reviewed text also
        # qualifies. Keep person and place restrictions for explicitly scoped cues.
        if matches or (overlap if require_match else not cues):
            scored.append(((matches, overlap), row))
    return [row for _,row in sorted(scored, key=lambda pair:pair[0], reverse=True)]


def view_level(budget):
    return 'L2' if budget <= 200 else 'L1' if budget <= 400 else 'L0'
