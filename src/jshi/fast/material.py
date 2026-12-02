"""Common scene and participant fields for fast judgment."""
def shared_material(scene_view, codes, labels, *, short_chat, now):
    scene = scene_view['scene']
    written = scene_view.get('scene_written_at')
    if scene and written is not None:
        scene = (f"这段交往片场写于{max(0, now-written)/1000:.1f}秒前，文中的相对时间以当时为准。"
                 f"依据新原话或新观察判断对方是否在接续先前的话题。\n{scene}")
    return {
        'short_chat': short_chat,
        'jev_scene': scene,
        'jev_material_scope': {key: scene_view[key] for key in ('version', 'generation', 'archived_unread_count')},
        'people': {code: labels.get(owner, code) for code, owner in codes.items()},
        'now': now,
    }
