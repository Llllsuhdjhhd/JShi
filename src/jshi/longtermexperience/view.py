"""Select complete, qualified experience statements for a single person or place."""
LEVELS = {'L0':3000, 'L1':900, 'L2':270}


def experience_text(row, level, remaining):
    """Select an intact version. Missing summaries never justify slicing off a condition."""
    options = ('essence','brief','content') if level == 'L2' else (
              ('brief','content','essence') if level == 'L1' else ('content','brief','essence'))
    return next((row[k].strip() for k in options if row.get(k) and
                 0 < len(row[k].strip()) <= remaining), '')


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
