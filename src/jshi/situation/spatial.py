"""Keep witnessed views and the subject's interpretation together for one live place."""

VISUAL_SOURCE = 'visual_space'
NAMING_SOURCE = 'spoken_place'


def prior_views(original, session_id):
    if original.get('session_id') == session_id:
        return original.get('support', {}).get('space', {})
    return {}


def named(state, label, place_id, refs, at):
    state = dict(state)
    if state.get('label') != label:
        state.pop('understanding', None)
        state.pop('understanding_refs', None)
    state.update(label=label, place_id=place_id, label_refs=list(refs), label_at=at)
    return state


def observe(previous, original, meta, assertion):
    scene = meta['scene']
    continuous = previous.get('scene') == scene
    state = dict(previous) if continuous else {'scene': scene}
    same_reference = (meta['compared_frame'] in original.get('evidence', ()) or
                      bool(assertion['place_id'] and assertion['place_id'] == original.get('place_id')))
    if not previous and original.get('session_id') == assertion['session_id'] and same_reference:
        state['understanding'] = original.get('value') or ''
        state['understanding_refs'] = original.get('evidence', [])
        state['understanding_revision'] = original['revision']
    if meta['compared_frame'] and not state.get('comparison_refs'):
        state['comparison_refs'] = [meta['compared_frame'], *assertion['evidence']]
    if meta.get('label'):
        if state.get('place_id') != assertion['place_id'] or state.get('label') != meta['label']:
            state = named(state, meta['label'], assertion['place_id'], meta.get('label_refs') or assertion['evidence'],
                          assertion['occurred_at'])
    if assertion['place_id'] and not state.get('place_id'):
        state['place_id'] = assertion['place_id']
    views = list(state.get('views', []))
    text = assertion['value']
    if not any(v['text'] == text for v in views):
        views.append({'text': text, 'refs': assertion['evidence']})
    state['views'] = [views[0], *views[-2:]] if len(views) > 3 else views
    return state


def compose(state):
    parts = [state.get('label', ''), state.get('understanding', ''),
             '前后取景的环境参照能对上' if state.get('comparison_refs') else '']
    text = '。'.join(p.rstrip('。；') for p in parts if p)
    visible = '；'.join(v['text'].rstrip('。；') for v in state['views'] if v['text'].rstrip('。；') not in text)
    return '。'.join(p for p in (text, '取景所见：' + visible if visible else '') if p)


def citations(state):
    return list(dict.fromkeys((*state.get('understanding_refs', ()), *state.get('label_refs', ()), *state.get('comparison_refs', ()),
                               *(ref for v in state['views'] for ref in v['refs']))))
