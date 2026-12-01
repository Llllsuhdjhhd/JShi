"""从认识场的实际修订取样，按多个可重叠的范围形成经验。"""
from datetime import datetime, timezone
import re

from jshi.core.params import reflection_param
from jshi.skill.base import SkillError
from jshi.situation import SPATIAL_SCOPE
from jshi.situation.review import excerpt
from .memory_store import dump

FILTER = {"journey": "process_id", "place": "place_id", "person": "person_id"}
LABEL = {"journey": "行程或连续过程", "place": "地点", "person": "人物"}
TASK = {"journey": "按经历的先后提炼下次仍有用的认识。有空间依据时，回顾我怎样弄清所处位置、周围布局或移动中的变化。地点尚未命名，也可以记下这段过程中已熟悉的空间特征。有独立依据的空间收获单独成条。人物称呼按当时已知的程度讲述。",
        "place": "提炼关于这个地点本身的认识，保留地点特征、来源和适用条件。把只涉及个人姓名、习惯的材料留给人物回顾。",
        "person": "提炼与这位已确认的人相处得到的认识。本人怎样介绍自己、愿意怎样被称呼，也可以是一次初识的收获。"}


def _membership(row):
    yield "journey", row["process_id"]
    for place in row.get("place_ids", (row["place_id"],)):
        if place:
            yield "place", place
    for person in row["person_ids"]:
        yield "person", person


def _person_attribution_supported(scope, key, content, cited, profiles, people):
    """A scoped synthesis may not retrospectively name someone in an anonymous source."""
    if profiles is None or scope == "person":
        return True
    from jshi.vision.scene import place_name
    if scope == "place":
        content = content.replace(place_name(key), '')
    for person in people:
        profile = profiles.get(person)
        if not profile:
            continue
        names = {profile.label, *getattr(profile, 'aliases', ())}
        for name in filter(None, names):
            pattern = re.escape(name)
            if name.isascii():
                pattern = r'(?<![a-z0-9_])' + pattern + r'(?![a-z0-9_])'
            if re.search(pattern, content, re.IGNORECASE) and (
                    scope == "place" or any(person not in row["person_ids"] for row in cited)):
                return False
    return True


def _observations(rows, withdrawn):
    """Keep each field with exactly the person, place, time and sources supporting it."""
    selected = []
    for row in rows:
        groups = {}
        for name, value in row["changes"].items():
            if name in withdrawn.get(row["revision"], ()):
                continue
            detail = (row.get("field_details") or {}).get(name, {})
            people = tuple(detail.get("person_ids", row["person_ids"]))
            place = detail.get("place_id", row["place_id"])
            refs = tuple(detail.get("evidence", row["evidence"]))
            occurred = detail.get("occurred_at", row["occurred_at"])
            groups.setdefault((people, place, refs, occurred, name == SPATIAL_SCOPE), {})[name] = value
        for (people, place, refs, occurred, _), changes in sorted(groups.items(), key=lambda pair: pair[0][3]):
            selected.append(dict(row, changes=changes, person_ids=list(people), place_id=place,
                                 evidence=list(refs), occurred_at=occurred))
    return selected


def _materials(rows, total, scope, key, profiles=None):
    from jshi.vision.scene import place_name

    def person_name(person):
        profile = profiles.get(person) if profiles is not None else None
        return profile.label if profile else ''

    name = place_name(key) if scope == 'place' else person_name(key) if scope == 'person' else ''
    label = ' · '.join(filter(None, (LABEL[scope], name[:80])))
    budget = int(reflection_param("REFLECTION_CONTEXT_CHARS"))
    count, chars = len(rows), 180
    spatial = next((i for i in reversed(range(len(rows))) if SPATIAL_SCOPE in rows[i]["changes"]), None)
    while count:
        positions = ([len(rows)-1] if count == 1 else [i*(len(rows)-1)//(count-1) for i in range(count)])
        if (scope != 'person' and 2 < count < len(rows) and spatial is not None and spatial not in positions
                and rows[spatial]['changes'][SPATIAL_SCOPE]):
            middle = min(range(1,count-1), key=lambda i: abs(positions[i]-spatial))
            positions[middle] = spatial
            positions.sort()
        references, evidence = {}, []
        for i, position in enumerate(positions, start=1):
            row = rows[position]
            ref = f"E{i}"
            references[ref] = row
            moment = datetime.fromtimestamp(row["occurred_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            changes = {name: (excerpt(value, chars) if value else "撤回此前认识")
                       for name, value in row["changes"].items()}
            entry = {"材料": ref, "发生": moment, "更新": changes}
            if scope == 'journey':
                names = list(filter(None, map(person_name, row["person_ids"])))
                entry["本段已确认的人物"] = names or "未提供实名归属"
                entry["本段已确认的地点"] = place_name(row["place_id"]) or "未提供地点归属"
            evidence.append(entry)
        payload = {"回顾范围": label, "本轮任务": TASK[scope], "实质更新总数": total, "本轮选取": len(evidence),
                   "过程材料": evidence}
        if len(dump(payload)) <= budget:
            return payload, references
        if chars > 45:
            chars //= 2
        else:
            count //= 2
    raise SkillError("单条认识材料超出自省上下文预算")


def review(executor, subject, task):
    scope, key = task["scope"], task["key"]
    if scope not in FILTER or not isinstance(key, str) or not key.strip():
        raise ValueError("回顾需要有效的地点、人物或过程范围")
    situation = executor.process.situation
    sample = situation.sample(subject, **{FILTER[scope]: key}, limit=12, include_latest_spatial=(scope != "person"))
    rows = sample["rows"]
    if not rows:
        return 0
    revision = rows[-1]["revision"]
    if executor.store.situation_review_revision(subject, scope, key) >= revision:
        return revision
    withdrawn = situation.invalidated_fields(subject, [row["revision"] for row in rows])
    usable = _observations(rows, withdrawn)
    if not usable:
        executor.store.save_situation_review(subject, scope, key, revision, [])
        return revision
    profiles = getattr(executor.process, "profiles", None)
    payload, references = _materials(usable, sample["total"], scope, key, profiles)
    # Keep the audit attached to this material even if the previous task evaluated another activity.
    previous_activity = getattr(executor, '_record_activity_id', '')
    executor._record_activity_id = f"situation-review-{scope}-{key}-{revision}"
    try:
        answer = executor.ask("situation", subject, payload)
    finally:
        executor._record_activity_id = previous_activity
    items = []
    people = {person for row in references.values() for person in row["person_ids"]}
    from jshi.vision.scene import place_name
    places = {place_name(row["place_id"]) for row in references.values() if row["place_id"]}
    for candidate in answer["experiences"]:
        if not isinstance(candidate, dict):
            raise SkillError("经验条目格式错误")
        refs, content = candidate.get("sources"), candidate.get("content")
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref in references for ref in refs):
            continue
        if not isinstance(content, str) or not content.strip():
            continue
        cited = [references[ref] for ref in dict.fromkeys(refs)]
        if not _person_attribution_supported(scope, key, content, cited, profiles, people):
            continue
        named_places = {name for name in places if name in content}
        if named_places and (any(not row["place_id"] for row in cited) or
                not named_places <= {place_name(row["place_id"]) for row in cited}):
            continue
        items.append({"scope": scope, "key": key, "content": content.strip(),
                      "source_refs": [{"revision": row["revision"], "process_id": row["process_id"],
                                       "source_id": row["source_id"], "evidence": row["evidence"],
                                       "fields": list(row["changes"])} for row in cited],
                      "person_ids": sorted({person for row in cited for person in row["person_ids"]}),
                      "place_ids": sorted({row["place_id"] for row in cited if row["place_id"]})})
    executor.checkpoint()
    if answer["experiences"] and not items:
        raise SkillError("返回的经验均缺少有效范围或范围内依据，保留作业重审")
    executor.store.save_situation_review(subject, scope, key, revision, items)
    return revision


def pending_process(executor, subject):
    store = getattr(executor.process, "situation", None)
    if store is None:
        return None
    start = cursor = executor.store.situation_cursor(subject)
    # Only advance past a row when ALL its overlapping scopes have been covered.
    # Review one scope per idle slot. A single rare stop in a long journey remains discoverable.
    for _ in range(24):
        row = store.next_process(subject, after_revision=cursor)
        if not row:
            break
        for kind, key in _membership(row):
            if executor.store.situation_review_revision(subject, kind, key) < row["revision"]:
                if cursor > start:
                    executor.store.situation_cursor(subject, advance=cursor)
                return {"scope": kind, "key": key}
        cursor = row["revision"]
    if cursor > start:
        executor.store.situation_cursor(subject, advance=cursor)
    return None
