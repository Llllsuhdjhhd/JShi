"""Select representative historical views from the already selected experiences."""
from datetime import datetime
from itertools import zip_longest
import re

from jshi.textutil import query_terms
from .scene import observation_excerpt


def focus_match(targets, question):
    """Only a uniquely identifiable saved region is safe to enlarge."""
    terms = {term for term in query_terms(question) if len(term) > 1}
    best, matches = (0, 0), []
    for target, box in targets:
        exact = bool(target and target.casefold() in question.casefold())
        target_terms = {term for term in query_terms(target) if len(term) > 1}
        overlap = len(terms.intersection(target_terms))
        if not exact and (overlap < 2 or overlap * 2 <= len(target_terms)):
            continue
        score = (int(exact), overlap)
        if score > best:
            best, matches = score, [(target, box)]
        elif score == best and score != (0, 0):
            matches.append((target, box))
    if len(matches) == 1:
        return matches[0]
    return None


def followup_view(views, store, subject, question):
    """Resolve an immediately preceding historical view without guessing among photos."""
    if not views:
        return None, None
    regions = store.focus_targets_many(subject, [p['reference'] for p in views])
    matches = [(p, focus_match(regions.get(p['reference'], ()), question)) for p in views]
    matched = [(p, crop) for p, crop in matches if crop is not None]
    if len(matched) == 1:
        return matched[0]
    if len(views) == 1 and re.search(r'(?:这|那|上)一?张(?:照片|图|[呢啊？?]|$)|(?:刚才|方才).{0,4}(?:照片|图|回忆)', question):
        return views[0], None
    return None, None


def _description(snapshot):
    if snapshot.get('reason') == 'main_image' or not snapshot.get('described_at'):
        return ''
    return ' '.join(snapshot.get('description', '').split())


def _bounded(text, size):
    return text if len(text) <= size else text[:size - 1] + '…'


def _record_time(captured):
    if captured is None:
        return '拍摄时间未知'
    return datetime.fromtimestamp(captured).astimezone().strftime('%Y-%m-%d %H:%M')


def select_recall_views(groups, store, subject, question, level, photo_limit, enabled):
    """Rank within each experience, then share the finite media budget across them."""
    overview_limit = min(photo_limit, {1: photo_limit, 2: 2, 3: 1}[level])
    description_limit = {1: 120, 2: 72, 3: 36}[level]
    terms = {term for term in query_terms(question) if len(term) > 1}
    by_frame = {}
    for snapshots in groups:
        for snap in snapshots:
            frame = snap['frame']
            if frame not in by_frame or (_description(snap) and not _description(by_frame[frame])):
                by_frame[frame] = snap
    targets_by_frame = store.focus_targets_many(subject, by_frame) if by_frame else {}
    matches = {frame: focus_match(targets, question) for frame, targets in targets_by_frame.items()}
    ranked, crop_scores = [], {}
    for snapshots in groups:
        frames = dict.fromkeys(snap['frame'] for snap in snapshots)
        chronological = sorted((by_frame[f] for f in frames), key=lambda s: s['captured'] or 0)
        # If the question gives no clue, retain both ends before intermediate samples.
        representatives = chronological[-1:] + chronological[:-1]
        scored = []
        for snap in representatives:
            frame = snap['frame']
            description = _description(snap)
            overlap = len(terms.intersection(query_terms(description)))
            match = matches.get(frame)
            if match:
                score = (2 if match[0].casefold() in question.casefold() else 1, overlap, True)
                crop_scores[frame] = score
            else:
                score = (0, overlap, bool(description or targets_by_frame.get(frame)))
            scored.append((score, snap))
        ranked.append(sorted(scored, key=lambda item: item[0], reverse=True))

    selected = {}
    for row in zip_longest(*ranked):
        for score, snap in sorted((item for item in row if item), key=lambda item: item[0], reverse=True):
            if len(selected) < overview_limit * 2:
                selected.setdefault(snap['frame'], len(selected) + 1)
        if len(selected) >= overview_limit * 2:
            break

    refs = {f'R{number}': frame for frame, number in selected.items()}
    overviews, descriptions, described = [], [], set()
    description_refs = {}
    instruction_added = False
    for group in ranked:
        ordered = sorted((s for _, s in group), key=lambda s: s['captured'] or 0)
        lines = []
        for snap in ordered:
            frame = snap['frame']
            number = selected.get(frame)
            if number is None:
                continue
            label = f'图片{number}'
            if frame in described:
                lines.append(f'关联{label}（R{number}）')
                continue
            described.add(frame)
            when = _record_time(snap['captured'])
            targets = targets_by_frame.get(frame, ())
            description = _description(snap)
            if not description and snap.get('reason')=='main_image':
                observation = store.prior_observation(subject, frame) or {}
                description = _description(observation)
            focus_note = ''
            if targets:
                names = dict.fromkeys(target for target, _ in targets)
                focus_note = '当时关注' + '、'.join(names) + ('。' if description else '')
            detail = _bounded(focus_note, description_limit)
            if len(detail) + 2 < description_limit:
                detail += observation_excerpt(description, terms, description_limit - len(detail))
            status = '，仅文字索引' if number > overview_limit or not enabled else ''
            previous_ref = description_refs.get(detail)
            if detail and previous_ref:
                detail = f'当时描述同{previous_ref}。'
            elif detail:
                description_refs[detail] = f'R{number}'
            lines.append(f'{label}（R{number}，{when}{status}）当时的画面：{detail}')
            if enabled and number <= overview_limit:
                overviews.append(dict(kind='image', role='memory_overview', reference=frame,
                                      label=label, time_label=when))
        omitted = len(ordered) - len(lines)
        if lines and not instruction_added:
            instruction_added = True
            lines.append('可用 embodied 动作“回看照片 R号：问题”查看对应画面。')
        if lines and not enabled:
            lines.append('本轮未提供原图。')
        if omitted:
            lines.append(f'另有{omitted}帧未列入本轮索引。')
        descriptions.append('\n'.join(lines))
    overviews.sort(key=lambda image: selected[image['reference']])
    if crop_scores:
        best = max(crop_scores.values())
        candidates = [frame for frame, score in crop_scores.items() if score == best]
        if len(candidates) == 1:
            frame = candidates[0]
            overview = next((part for part in overviews if part['reference'] == frame), None)
            if overview:
                target, box = matches[frame]
                overviews.append({**overview, 'role': 'memory_crop', 'label': overview['label'] + '的局部 ' + target,
                                  'target': target, 'region': box})
    return descriptions, overviews, refs
