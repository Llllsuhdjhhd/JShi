"""Common scene and participant fields for fast judgment."""
def shared_material(scene_view, codes, labels, *, short_chat, now):
    return {
        'short_chat': short_chat,
        'jev_scene': scene_view['scene'],
        'jev_material_scope': {key: scene_view[key] for key in ('version', 'generation', 'archived_unread_count')},
        'people': {code: labels.get(owner, code) for code, owner in codes.items()},
        'now': now,
    }
