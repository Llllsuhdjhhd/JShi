"""Translate visual candidates without losing the source's audience and state."""
from dataclasses import replace

from .models import MatterForm, Opportunity, PrivacyLevel, ScopeKind, SourceKind


def question_ref(raw):
    key = raw.get("id")
    if isinstance(key, int) or (raw.get("inferred") and str(key).startswith("place-")):
        return f"Q{key}"
    return ""


def question_link(item):
    """Minimal playback key. The generated wording and the user's reply stay in the field."""
    if item.source_kind == SourceKind.FIELD and item.opportunity_id.startswith("field_q:"):
        return dict(ref=item.source_ref, version=item.source_version, session=item.session_id,
                    target=item.target_object_id,
                    **{k: item.meta[k] for k in ("segment", "visit") if k in item.meta})


def visual_opportunity(registry, subject, item, index, scene, now):
    raw = item.raw if isinstance(getattr(item, "raw", None), dict) else {}
    instant = item.kind in ("instant", "initial_greeting")
    watch = item.kind == "watch"
    if item.kind == "watch_hint":
        # Pending evaluation is not permission to prompt a reminder.
        return None
    ref = str(item.fingerprint or index)
    oid = f"visual:{item.kind}:{ref}"
    target = str(raw.get("target_object_id") or (raw.get("owner") if watch else "") or "").strip()
    if instant and scene.identity_confirmed and len(scene.identified_object_ids) == 1 and not scene.unknown_person_present:
        target = scene.identified_object_ids[0]
    if watch and raw.get("id"):
        ref = "W" + str(raw["id"]).removeprefix("W")
        oid = f"watch:{subject}:{ref}"
        current = registry.get(oid)
        if current is not None:
            stale = (int(raw.get("revision") or current.source_version) != current.source_version
                     or bool(target and current.target_object_id and target != current.target_object_id))
            return replace(current, target_object_id=raw.get("audience_id") or current.target_object_id or target,
                           do_not_mention=current.do_not_mention or stale,
                           context_text=item.text, captured_at=now)
    elif item.kind == "question" and (ref := question_ref(raw)):
        oid = f"field_q:{subject}:{ref}"
        current = registry.get(oid)
        if current is None:
            return None
        version = (raw.get("place_offer") or {}).get("target") if raw.get("inferred") else raw.get("version")
        if ((version and current.source_version != version)
                or (current.target_object_id and target and current.target_object_id != target)
                or (raw.get("text") and current.goal != raw["text"].strip()[:160])):
            return None
        return replace(current, target_object_id=current.target_object_id or target,
                       context_text=item.text, captured_at=now)
    return Opportunity(
        opportunity_id=oid, subject_id=subject,
        source_kind=SourceKind.PERCEPTION if instant else SourceKind.WATCH if watch else SourceKind.FIELD,
        source_ref=ref, source_version=int(raw.get("revision") or 1),
        form=MatterForm.INSTANT if instant else MatterForm.COMMITMENT,
        scope=ScopeKind.MOMENT if instant else ScopeKind.SESSION,
        session_id=scene.session_id, scene_scope=scene.scene_scope,
        target_object_id=raw.get("audience_id") or target,
        privacy=PrivacyLevel.PUBLIC if instant else PrivacyLevel(raw.get("privacy") or "normal"),
        goal=(item.summary or item.text)[:160], summary=(item.summary or item.text)[:240],
        context_text=item.text, priority=int(item.priority), urgency=2 if item.urgent else 0,
        needs_main_cognition=bool(raw.get("needs_main_cognition")) or (watch and not item.summary),
        requires_confirmation=watch, captured_at=now, created_at=now, expires_at=raw.get("expires_at"),
    )


def compose_focus(ordered, allow_merge):
    if not ordered:
        return (None, '', ())
    primary = ordered[0]
    merged = []
    context = primary.text
    if allow_merge and primary.kind in ('instant', 'initial_greeting'):
        for cand in ordered[1:]:
            if cand.kind in ('watch', 'watch_hint') and cand.summary:
                merged.append(cand)
                label = '【顺带一并关注的留心事项】' if cand.kind == 'watch' else '【留心中待核对事项】'
                hint_tail = (
                    '\n若时机自然，可在本次回应中顺带一起处理，不必拆成两次开口。'
                    if cand.kind == 'watch'
                    else '\n该项仍在评估中；结合本次回归与条件判断，若条件已满足可顺带一起提醒，否则只正常打招呼。'
                )
                context = primary.text + '\n' + label + cand.summary + hint_tail
                break
    return (primary, context, tuple(merged))
