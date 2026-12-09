"""Character budgets for the working view. Selection never changes stored evidence."""
import json


FIELD_CHARS = 1000
QUESTION_CHARS = 800
REVIEW_CHARS = 1350


def recency(now, occurred_at, half_life):
    return half_life / (half_life + max(0, now - occurred_at))


def cost(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')))


VIEW_CHARS = 3000
SHORT_VIEW_CHARS = 1600


def freeze_view(snapshot, questions, *, chars=VIEW_CHARS, labels=None):
    """Fit one shared reading. Keep the write baseline, hidden questions and delivery guards intact."""
    from .material import question_context

    fields = snapshot['context']
    reviews = snapshot.get('review_context', {})
    scopes = reviews.get('已有认识范围', {})
    context = {'已有认识': fields, '相关疑问': {}, **({'已有认识范围': scopes} if scopes else {})}
    room = chars - cost(context)
    open_rows = question_context(questions, labels or {})
    kept = {}
    # Reserve room for complete questions even if a single dispute is very long.
    reserve = min(cost(open_rows), chars // 3)
    checks = {}
    for ref, row in reviews.get('待重审', {}).items():
        size = cost({ref:row}) + (cost('待重审') + 2 if not checks else 0)
        if size <= room - reserve:
            checks[ref] = row
            room -= size
    for ref, row in open_rows.items():
        lean = {k:v for k,v in row.items() if k != '依据'}
        size = cost({ref:lean})
        if size <= room:
            kept[ref] = lean
            room -= size
    for ref, row in kept.items():
        basis = open_rows[ref].get('依据')
        if basis and cost({'依据':basis}) <= room:
            row['依据'] = basis
            room -= cost({'依据':basis})
    reviews = {**({'已有认识范围': scopes} if scopes else {}), **({'待重审': checks} if checks else {})}
    snap = dict(snapshot, review_context=reviews, review_refs={
        ref:snapshot['review_refs'][ref] for ref in checks}, view_limit=chars)
    # Person labels belong to each caller's own set of disclosed identities.
    for row in kept.values():
        row.pop('所涉人物', None)
    frozen = dict(questions, context=kept, refs={r:questions['refs'][r] for r in kept},
                  targets_by_ref={r:questions.get('targets_by_ref', {}).get(r, ()) for r in kept})
    if 'field_state' in snap:
        from .field_journal import questions as field_questions
        frozen = field_questions(snap['field_state'], frozen, chars)
    return snap, frozen
