"""Project the shared situation into one model request, retaining the evidence in storage."""

from .store import SPATIAL_SCOPE, SUMMARY_SCOPE, VISUAL_INTERACTION


def thinking_fields(snapshot, *, scene_text='', inputs=None):
    """Omit verbatim copies already delivered with this turn, preserving scoped conclusions."""
    inputs = inputs or {}
    scene_lines = {line.strip() for line in (scene_text or '').splitlines()}
    result = {}
    for group, items in snapshot.get('context', {}).items():
        visible = {}
        for name, value in items.items():
            field = snapshot.get('fields', {}).get(name, {})
            if (name not in (SPATIAL_SCOPE, SUMMARY_SCOPE, VISUAL_INTERACTION)
                    and group == '本次现场线索' and field.get('live')):
                refs = field.get('evidence', ())
                same_input = (len(refs) == 1 and refs[0] in inputs and
                              inputs[refs[0]] == value and field.get('value') == value)
                if same_input or f'{name}：{value}' in scene_lines:
                    continue
            visible[name] = value
        if visible:
            result[group] = visible
    return result


def question_context(frozen, labels_by_id):
    """Keep the frozen question codes and add only person labels available in this request."""
    material = {}
    for code, item in (frozen or {}).get('context', {}).items():
        targets = frozen.get('targets_by_ref', {}).get(code, ())
        labels = list(dict.fromkeys(labels_by_id[target] for target in targets
                                   if labels_by_id.get(target) and labels_by_id[target] != target))
        material[code] = {**item, '所涉人物':labels} if labels else item
    return material
