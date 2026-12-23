"""Character budgets for the working view. Selection never changes stored evidence."""
import json


FIELD_CHARS = 1000
QUESTION_CHARS = 800
REVIEW_CHARS = 1350


def recency(now, occurred_at, half_life):
    return half_life / (half_life + max(0, now - occurred_at))


def cost(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')))


def field_budget_summary(old_field, limit):
    """Describe rendered total character budget and per-item sizes for the field organizer."""
    total = cost(old_field)
    summary = {
        '当前总字数': total,
        '总字数上限': limit,
        '剩余字数': max(0, limit - total),
    }
    if total > limit:
        summary['已超出字数'] = total - limit
    if old_field:
        summary['各条字数'] = {k: cost(v) for k, v in old_field.items()}
    return summary


def projected_field_chars(old_field, answer):
    """Estimate rendered total chars after applying proposed settlement actions."""
    projected = {k: dict(v) for k, v in old_field.items()}
    new_idx = 1
    for items in answer.values():
        for item in items:
            op = item.get('操作')
            target = item.get('目标')
            if op == '不写':
                continue
            if op in ('撤回', '已解决'):
                projected.pop(target, None)
                continue
            if target in projected:
                row = dict(projected[target])
                content = item.get('内容') or ''
                if op == '补充' and item.get('追加') and content:
                    existing = row.get('内容') or ''
                    if content not in existing:
                        row['内容'] = f'{existing}；{content}'.strip('；') if existing else content
                elif op in ('补充', '修正', '待核') and content:
                    row['内容'] = content
                if item.get('对象'):
                    row['对象'] = item['对象']
                if '缺口' in item:
                    if item['缺口']:
                        row['缺口'] = item['缺口']
                    else:
                        row.pop('缺口', None)
                for dk, dv in (item.get('细项') or {}).items():
                    if dv:
                        row[dk] = dv
                projected[target] = row
            elif op in ('新增', '待核') and target == '新':
                row = {
                    '类别': item.get('类别', ''),
                    '对象': item.get('对象', ''),
                    '内容': item.get('内容', ''),
                    '依据性质': item.get('依据性质', ''),
                    '依据时间': '00:00',
                }
                if item.get('缺口'):
                    row['缺口'] = item['缺口']
                for dk, dv in (item.get('细项') or {}).items():
                    if dv:
                        row[dk] = dv
                projected[f'新{new_idx}'] = row
                new_idx += 1
    return cost(projected), {k: cost(v) for k, v in projected.items()}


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
