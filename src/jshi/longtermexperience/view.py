"""Select complete, qualified experience statements for a single person or place."""
LEVELS = {'L0':3000, 'L1':900, 'L2':270}


def experience_text(row, level, remaining):
    """Select an intact version. Missing summaries never justify slicing off a condition."""
    options = ('essence','brief','content') if level == 'L2' else (
              ('brief','content','essence') if level == 'L1' else ('content','brief','essence'))
    return next((row[k].strip() for k in options if row.get(k) and
                 0 < len(row[k].strip()) <= remaining), '')


def object_view_level(budget):
    """按可用字符预算映射到五档对象级经验视图（L0 详档 -> L4 要点）。"""
    if budget <= 200:
        return 'L4'
    if budget <= 400:
        return 'L3'
    if budget <= 1000:
        return 'L2'
    if budget <= 2500:
        return 'L1'
    return 'L0'


def select_object_view(view, level, remaining):
    """从对象级五档视图（l0/l1/l2/l3/l4）选出首个完整且不超余量的版本，并附更短备选。"""
    if not view or remaining <= 0:
        return '', ()
    orders = {
        'L0': ('l0', 'l1', 'l2', 'l3', 'l4'),
        'L1': ('l1', 'l2', 'l3', 'l4', 'l0'),
        'L2': ('l2', 'l3', 'l4', 'l1', 'l0'),
        'L3': ('l3', 'l4', 'l2', 'l1', 'l0'),
        'L4': ('l4', 'l3', 'l2', 'l1', 'l0'),
    }
    options = orders.get(level, orders['L2'])
    chosen = next((view[k].strip() for k in options if view.get(k) and
                   0 < len(view[k].strip()) <= remaining), '')
    if not chosen:
        return '', ()
    alts = tuple(dict.fromkeys(
        view[k].strip() for k in ('l1', 'l2', 'l3', 'l4')
        if view.get(k) and 0 < len(view[k].strip()) < len(chosen)
    ))
    return chosen, alts


def experience_sections(sections, level):
    remaining = LEVELS[level]
    seen = set()
    result = []
    for title, rows in sections:
        lines = []
        for row in rows:
            text = row['content'].strip()
            if not text or text in seen:
                continue
            value = experience_text(row, level, remaining)
            if value and value not in seen:
                lines.append(value)
                remaining -= len(value)
                seen.update((text, value))
        if lines:
            result.append((title, lines))
    return result
