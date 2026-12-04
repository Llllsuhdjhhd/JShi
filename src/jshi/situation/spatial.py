"""Ground the current physical place, its viewpoints and the recent route separately."""

import re

from jshi.textutil import query_terms

VISUAL_SOURCE = 'visual_space'
NAMING_SOURCE = 'spoken_place'
ROUTE_SECONDS = 60 * 60
PENDING_SECONDS = 90
MAX_VIEWS = 6


def prior_views(original, session_id):
    if original.get('session_id') == session_id:
        return original.get('support', {}).get('space', {})
    return {}


def named(state, label, place_id, refs, at):
    state = dict(state)
    pending = next((v for v in [state.get('pending'), *state.get('earlier_pending', ())]
                    if v and set(v['refs']).intersection(refs)), None)
    if pending:
        # A report anchored to a previously unplaced view grounds that view.
        # Older views require independent support to belong to the named place.
        if state.get('place_id') == place_id and state.get('label') == label:
            state['views'] = _add_view(state['views'], pending)
            state['latest'] = pending
            state.pop('pending')
            state.pop('earlier_pending', None)
        else:
            state = {'scene':state['scene'], 'views':[pending], 'latest':pending, 'route':state.get('route', [])}
    if state.get('place_id') != place_id or state.get('label') != label:
        state.pop('known_features', None)
        state.pop('understanding', None)
        state.pop('understanding_refs', None)
    prior = state.get('prior_capture') or {}
    if prior.get('kind') == 'report' and (prior.get('place_id') == place_id or set(prior['refs']).intersection(refs)):
        state.pop('prior_capture')
    state.update(label=label, place_id=place_id, label_refs=list(refs), label_at=at)
    return state


def _brief(text, budget):
    # Prefer complete clauses; mark even a single long clause as an excerpt.
    if len(text) <= budget:
        return text
    cuts = [m.end() for m in re.finditer('[。；，、！？]', text[:budget-1])]
    end = cuts[-1] if cuts and cuts[-1] > budget // 2 else budget-1
    return text[:end].rstrip('。；，、') + '…'


def _add_view(views, view):
    # Keep a bounded set of different viewpoints. Rephrasing the same view
    # repeatedly should displace redundant descriptions before a different room feature.
    views = list(views)
    if any(item['text'] == view['text'] for item in views):
        return views
    views.append(view)
    if len(views) > MAX_VIEWS:
        terms = [{t for t in query_terms(v['text']) if len(t) > 1} for v in views]
        def redundancy(i):
            return max(len(terms[i] & other) / max(len(terms[i] | other), 1)
                       for j, other in enumerate(terms) if j != i)
        # Preserve the establishing view and the newest view.
        del views[max(range(1, len(views)-1), key=redundancy)]
    return views


def _compact_views(earlier, latest):
    # Reserve the longest excerpt for the viewpoint that adds the most unseen
    # detail. Otherwise five rephrasings of a fixture can hide a whole other wall.
    known = query_terms(latest)
    options = [(text, query_terms(text)) for text in earlier]
    selected = []
    for budget in (56, 34, 24):
        if not options:
            break
        i = max(range(len(options)), key=lambda i:len(options[i][1] - known))
        text, terms = options.pop(i)
        selected.append(_brief(text, budget))
        known |= terms
    return selected


def recent_route(state, at):
    return [row for row in state.get('route', ()) if 0 <= at - row['at'] <= ROUTE_SECONDS]


def _previous_stop(previous, original):
    if not previous.get('views'):
        return None
    anchor = previous['views'][0]
    parts = [previous.get('label', ''), _brief(previous.get('understanding', ''), 32),
             _brief(anchor['text'], 42)]
    at = previous.get('latest', {}).get('at') or original['occurred_at']
    return {'text': _brief('。'.join(p.rstrip('。；') for p in parts if p), 80),
            'at': max(at, previous.get('label_at', 0)),
            'refs':list(dict.fromkeys((*previous.get('label_refs', ()), *previous.get('understanding_refs', ()), *anchor['refs'])))}


def last_refs(state):
    last = state.get('pending') or state.get('latest') or (state.get('views') or [{}])[-1]
    return last.get('refs', ()) or state.get('match_refs', ())


def nameable_refs(state):
    refs = set(citations(state))
    for view in [*state.get('earlier_pending', ()), state.get('pending')]:
        if view:
            refs.update(view['refs'])
    return refs


def observe(previous, original, meta, assertion):
    scene = meta['scene']
    same_segment = previous.get('scene') == scene
    at = assertion['occurred_at']
    view = {'text': assertion['value'], 'refs': assertion['evidence'], 'at': at}
    relation = meta.get('place_relation') or ('same' if same_segment else 'changed')
    same_capture = bool(previous and previous['scene'][0] == scene[0])
    if same_capture and relation != 'changed':
        state = dict(previous)
        state['scene'] = scene
        pending = state.get('pending')
        known_refs = set(citations(state))
        compared = meta['compared_frame']
        # A comparison within an unplaced run proves those views are related to
        # one another. It does not connect that run to the older known place.
        ungrounded = (relation == 'unknown' or (pending and compared not in known_refs))
        if ungrounded and not meta.get('label'):
            recent = [*state.get('earlier_pending', ()), *([pending] if pending else [])]
            state['earlier_pending'] = [v for v in recent if v['text'] != view['text'] and at-v['at'] <= PENDING_SECONDS][-2:]
            state['pending'] = view
            return state
        if ungrounded and (not previous.get('label') or previous.get('place_id') != assertion['place_id']):
            state = {'scene':scene, 'route':recent_route(previous, at)}
    else:
        state = {'scene': scene}
        route = recent_route(previous, at)
        if same_capture and relation == 'changed':
            stop = _previous_stop(previous, original)
            if stop and 0 <= at - stop['at'] <= ROUTE_SECONDS:
                route.append(stop)
        if previous and not same_capture:
            prior_capture = _previous_stop(previous, original)
            if prior_capture and 0 <= at - prior_capture['at'] <= ROUTE_SECONDS:
                state['prior_capture'] = prior_capture
        if route:
            state['route'] = route[-3:]

    state.pop('pending', None)
    state.pop('earlier_pending', None)
    same_reference = (meta['compared_frame'] in original.get('evidence', ()) or
                      bool(assertion['place_id'] and assertion['place_id'] == original.get('place_id')))
    if not previous and original.get('session_id') == assertion['session_id'] and same_reference:
        state['understanding'] = original.get('value') or ''
        state['understanding_refs'] = original.get('evidence', [])
        state['understanding_revision'] = original['revision']
    elif not previous and original.get('session_id') == assertion['session_id'] and original.get('source') == 'place_statement':
        state['prior_capture'] = {'kind':'report', 'text':original['value'], 'at':original['occurred_at'],
                                  'refs':original['evidence'], 'place_id':original['place_id']}
    if meta['compared_frame'] and relation == 'same' and not state.get('comparison_refs'):
        state['comparison_refs'] = [meta['compared_frame'], *assertion['evidence']]
    if meta.get('label'):
        if state.get('place_id') != assertion['place_id'] or state.get('label') != meta['label']:
            state = named(state, meta['label'], assertion['place_id'], meta.get('label_refs') or assertion['evidence'], at)
    if meta.get('label') and 'known_features' in meta:
        state['known_features'] = meta['known_features']
    if assertion['place_id'] and not state.get('place_id'):
        state['place_id'] = assertion['place_id']
    if meta.get('place_only'):
        state.setdefault('views', [])
        state['match_refs'] = list(assertion['evidence'])
    else:
        state['views'] = _add_view(state.get('views', []), view)
        state['latest'] = view
    return state


def compose(state, *, compact=False):
    parts = [state.get('label', ''), state.get('understanding', ''),
             '前后取景的环境参照能对上' if state.get('comparison_refs') else '']
    latest = state.get('latest') or (state.get('views') or [{}])[-1]
    earlier = list(dict.fromkeys(v['text'].rstrip('。；') for v in state['views'] if v['text'] != latest.get('text')))
    if compact:
        parts[0] = _brief(parts[0], 32)
        parts[1] = _brief(parts[1], 80)
        # Leave room in fast and slow thought for the latest view AND distinct
        # earlier references, even when detailed descriptions are long.
        earlier = _compact_views(earlier, latest.get('text', ''))
    if earlier:
        parts.append('此前视角所见：' + '；'.join(earlier))
    if latest.get('text'):
        text = latest['text'].rstrip('。；')
        parts.append('最近已归入此处的取景：' + (_brief(text, 70) if compact else text))
    return '。'.join(p.rstrip('。；') for p in parts if p)


def material(state, at, *, compact):
    text = compose(state, compact=compact)
    earlier = [r['text'] for r in state.get('known_features', ()) if r.get('text') and r.get('source')]
    # Reflected entries are checked against the archive on read. Neither source
    # is part of this exposure or of the observations written back to reflection.
    earlier.extend(state.get('reflected', ()))
    if earlier and state.get('label'):
        title = '上次确认地点的既有经验' if state.get('pending') else '此处的既有经验'
        history = '；'.join(dict.fromkeys(earlier))
        prefix, sep, rest = text.partition('。')
        background = title + '：' + (_brief(history, 90) if compact else history)
        text = prefix + '。' + background + sep + rest
    pending = state.get('pending')
    if pending and 0 <= at - pending['at'] <= PENDING_SECONDS:
        recent = [v for v in [*state.get('earlier_pending', ()), pending] if 0 <= at - v['at'] <= PENDING_SECONDS]
        notes = [_brief(v.get('understanding') or v['text'], (60 // len(recent)) if compact else 240) for v in recent]
        text += '。新视角与此处的关系待核（按先后）：' + '；'.join(notes)
    route = recent_route(state, at)
    prior = state.get('prior_capture')
    if prior and not 0 <= at - prior['at'] <= ROUTE_SECONDS:
        prior = None
    if route:
        prefix = '。此前经过（按先后）：'
        available = 480 - len(text) - len(prefix) - (49 if prior else 0) - 3*(len(route)-1)
        budget = min(24, max(8, available // len(route)))
        text += prefix + ' → '.join(_brief(r['text'], budget) if compact else r['text'] for r in route)
    if prior:
        source = '此前地点陈述' if prior.get('kind') == 'report' else '上段采集所见'
        text += '。' + source + '（地点关系待核）：' + _brief(prior['text'], 32 if compact else 80)
    return text


def citations(state):
    return list(dict.fromkeys((*state.get('understanding_refs', ()), *state.get('label_refs', ()), *state.get('match_refs', ()), *state.get('comparison_refs', ()),
                               *(ref for v in state.get('views', ()) for ref in v['refs']),
                               *state.get('latest', {}).get('refs', ()))))

def reported_place(snapshot, visual_place='', sampled_at=0):
    """Resolve the latest explicit place report for this session against its camera evidence."""
    from .store import SPATIAL_SCOPE
    if not snapshot.get('session_id'):
        return visual_place
    fields = snapshot.get('fields', {})
    rows = (fields[k] for k in (SPATIAL_SCOPE, '地点陈述') if k in fields)
    for row in sorted(rows, key=lambda r:r['revision'], reverse=True):
        if row['session_id'] != snapshot.get('session_id'):
            continue
        support = row['support']
        space = support.get('space') or {}
        key = space.get('place_id') or support.get('place_id')
        if key and not space.get('pending') and (
                not visual_place or row['source_id'].startswith('sidebar-place:') and row['occurred_at'] >= sampled_at):
            return key
        break
    return visual_place


def report_key(subject, snapshot, label, origin, *, visual=None):
    """Continue this grounded visit, even when its name is reported several times."""
    from jshi.vision.scene import current_place_id, new_place_id, place_name
    observed = current_place_id(visual or {})
    current = reported_place(snapshot, observed, (visual or {}).get('captured', 0))
    if visual and not observed:
        from .store import SPATIAL_SCOPE
        row = snapshot['fields'].get(SPATIAL_SCOPE) or {}
        state = row.get('support', {}).get('space') or {}
        if row.get('session_id') != snapshot['session_id'] or state.get('pending') or visual.get('frame') not in last_refs(state):
            current = ''
    if current and place_name(current) == label:
        return current
    return new_place_id(subject, label, origin)
