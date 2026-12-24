from __future__ import annotations

from typing import Protocol, Sequence

from jshi.core.params import value_load_char_budget
from jshi.subject.domain import PersonalItem, PersonalKind, PersonalStatus
from jshi.subject.repository import SubjectRepository

from .values import InProcessValues, ValuesPort, is_boundary, item_importance

ITEM_LEVELS = ("低", "中", "高")
DEFAULT_LEVEL = "中"
LOAD_QUOTAS = {
    "低": {"高": 2, "中": 1, "低": 0},
    "中": {"高": 8, "中": 8, "低": 2},
    "高": {"高": 16, "中": 12, "低": 4},
}
_REMAINDER_KINDS = frozenset(
    {
        PersonalKind.RELATIONSHIP,
        PersonalKind.CAPABILITY,
        PersonalKind.AESTHETIC,
        PersonalKind.SELF_UNDERSTANDING,
    }
)


class PersonalWorldModule(Protocol):
    name: str

    def list_standing(self, subject_id: str) -> Sequence[PersonalItem]: ...

    def list_ordered(self, subject_id: str) -> Sequence[PersonalItem]: ...


class PersonalWorldPort(Protocol):
    """08 薄壳：合并子模块有序列表，按 id 去重，按等级取量。"""

    def select(
        self,
        subject_id: str,
        query: str = "",
        *,
        load_level: str = DEFAULT_LEVEL,
    ) -> Sequence[PersonalItem]: ...

    def standing_constraints(self, subject_id: str) -> Sequence[PersonalItem]: ...

    def select_boundaries(self, subject_id: str) -> Sequence[PersonalItem]: ...


class InProcessPersonalWorld:
    """08 保留各模块顺序，只对已复核的自身经验按本轮输入选材。"""

    def __init__(
        self,
        repository: SubjectRepository,
        values: ValuesPort | None = None,
        modules: Sequence[PersonalWorldModule] | None = None,
        reflection_store=None,
    ) -> None:
        self._repository = repository
        self._values = values or InProcessValues(repository)
        self._modules = tuple(modules) if modules is not None else (
            ValuesModule(self._values),
            CommitmentModule(repository),
            RemainderModule(repository, reflection_store),
        )

    @property
    def values(self) -> ValuesPort:
        return self._values

    def select(
        self,
        subject_id: str,
        query: str = "",
        *,
        load_level: str = DEFAULT_LEVEL,
    ) -> Sequence[PersonalItem]:
        return self.select_for_turn(subject_id, query, load_level=load_level,
                                    experience_level={"高":"L0", "中":"L1", "低":"L2"}.get(load_level, "L1"))

    def select_for_turn(self, subject_id, query, *, experience_level, load_level=DEFAULT_LEVEL):
        standing = self.standing_constraints(subject_id)
        seen = {item.id for item in standing}
        ordinary: list[PersonalItem] = []
        for module in self._modules:
            ordered = module.list_ordered(subject_id)
            if isinstance(module, RemainderModule):
                ordered = (*ordered, *module.experiences(subject_id, query, experience_level))
            for item in ordered:
                if item.id in seen:
                    continue
                seen.add(item.id)
                ordinary.append(item)
        values: list[PersonalItem] = []
        rest: list[PersonalItem] = []
        for item in ordinary:
            if item.kind is PersonalKind.VALUE and not is_boundary(item):
                values.append(item)
            else:
                rest.append(item)
        return standing + tuple(values) + _take_by_level(rest, load_level)

    def standing_constraints(self, subject_id: str) -> Sequence[PersonalItem]:
        seen: set[str] = set()
        items: list[PersonalItem] = []
        for module in self._modules:
            for item in module.list_standing(subject_id):
                if item.id in seen:
                    continue
                seen.add(item.id)
                items.append(item)
        return tuple(items)

    def select_boundaries(self, subject_id: str) -> Sequence[PersonalItem]:
        return tuple(self._values.select_boundaries(subject_id))


class ValuesModule:
    name = "values"

    def __init__(self, values: ValuesPort) -> None:
        self._values = values

    def list_standing(self, subject_id: str) -> Sequence[PersonalItem]:
        return tuple(self._values.standing_constraints(subject_id))

    def list_ordered(self, subject_id: str) -> Sequence[PersonalItem]:
        values = self._values
        should_reload = getattr(values, "should_reload_values", None)
        if callable(should_reload) and not should_reload(subject_id):
            hydrate = getattr(values, "hydrate_loaded_values", None)
            items = tuple(hydrate(subject_id)) if callable(hydrate) else ()
        else:
            items = tuple(values.list_ordered(subject_id))
            mark = getattr(values, "mark_catalog_loaded", None)
            budgeted = _take_by_char_budget(items, value_load_char_budget())
            if callable(mark):
                mark(subject_id, [item.id for item in budgeted])
            return budgeted
        return _take_by_char_budget(items, value_load_char_budget())


class CommitmentModule:
    """101 未展开前的承诺占位：只交已有承诺，排序在本适配器内。"""

    name = "commitment"

    def __init__(self, repository: SubjectRepository) -> None:
        self._repository = repository

    def list_standing(self, subject_id: str) -> Sequence[PersonalItem]:
        return self.list_ordered(subject_id)

    def list_ordered(self, subject_id: str) -> Sequence[PersonalItem]:
        items = [
            item
            for item in self._repository.list_personal_items(
                subject_id, kind=PersonalKind.COMMITMENT, active_only=True
            )
            if item.status is PersonalStatus.ACTIVE
        ]
        items.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
        return tuple(items)


class RemainderModule:
    """102–104 未展开前的占位：只交已有条目，按重要程度排序。"""

    name = "remainder"

    def __init__(self, repository: SubjectRepository, reflection_store=None) -> None:
        self._repository = repository
        self._reflection_store = reflection_store

    def list_standing(self, subject_id: str) -> Sequence[PersonalItem]:
        del subject_id
        return ()

    def list_ordered(self, subject_id: str) -> Sequence[PersonalItem]:
        items = [
            item
            for item in self._repository.list_personal_items(
                subject_id, active_only=True
            )
            if item.kind in _REMAINDER_KINDS
        ]
        items.sort(
            key=lambda item: (item_importance(item), item.id),
            reverse=True,
        )
        return tuple(items)

    def experiences(self, subject, query, level):
        if self._reflection_store is None or not query.strip():
            return
        from datetime import datetime, timezone
        from jshi.longtermexperience.view import experience_text
        from jshi.reflection.experience_intake import for_turn
        from jshi.reflection.experience_updates import sources
        rows = self._reflection_store.situation_experiences(subject, 'self', subject,
                                                           people=(), places=(), limit=64)
        remaining = {'L0':240, 'L1':150, 'L2':80}[level]
        matched = for_turn(rows, query, require_match=True)
        if not matched:
            return
        raw_matched_chars = sum(len((row.get('content') or '').strip()) for row in matched)
        if (len(matched) >= 2 or raw_matched_chars > remaining) and hasattr(self._reflection_store, 'object_experience_view'):
            from jshi.longtermexperience.view import select_object_view
            view = self._reflection_store.object_experience_view(subject, 'self', subject, active_rows=rows)
            if view:
                # 兼容旧 L0/L1/L2 调用者（对应 800/300/100），避免常规对话误载入 2000/5000 字详档。
                tier_map = {'L0': ('L2', 800), 'L1': ('L3', 300), 'L2': ('L4', 100), 'L3': ('L3', 300), 'L4': ('L4', 100)}
                view_tier, view_budget = tier_map.get(level, ('L2', 800))
                text, alts = select_object_view(view, view_tier, view_budget)
                if text:
                    formed = datetime.fromtimestamp(view['updated_at'] or max(
                        (r.get('valid_from') or 0) for r in rows
                    ), timezone.utc)
                    if hasattr(self._reflection_store, 'touch_experience_view'):
                        self._reflection_store.touch_experience_view(subject, 'self', subject)
                    yield PersonalItem(
                        subject_id=subject,
                        id='reflection:view:self',
                        kind=PersonalKind.SELF_UNDERSTANDING,
                        content=text,
                        source_ids=tuple(view['source_ids']),
                        entry_type='personal_experience',
                        created_at=formed,
                        updated_at=formed,
                        revision=view['entry_count'],
                        metadata={'alternatives': alts, 'variant': 'reviewed_view'},
                    )
                    return
        for row in matched:
            text = experience_text(row, level, remaining)
            if not text or not row.get('entry_id') or row.get('valid_from') is None:
                continue
            formed = datetime.fromtimestamp(row['valid_from'], timezone.utc)
            yield PersonalItem(subject_id=subject, id='reflection:' + row['entry_id'],
                kind=PersonalKind.SELF_UNDERSTANDING, content=text,
                source_ids=tuple(sorted(sources(row['source_refs']))),
                entry_type='personal_experience', created_at=formed, updated_at=formed,
                revision=row['version'], metadata={'alternatives':tuple(
                    row[k] for k in ('brief','essence') if row.get(k) and len(row[k]) < len(text))})
            remaining -= len(text)
            if not remaining:
                break


def normalize_level(level: str) -> str:
    return level if level in ITEM_LEVELS else DEFAULT_LEVEL


def _take_by_char_budget(
    items: Sequence[PersonalItem], budget: int
) -> tuple[PersonalItem, ...]:
    taken: list[PersonalItem] = []
    used = 0
    for item in items:
        size = len(item.content)
        if taken and used + size > budget:
            break
        taken.append(item)
        used += size
    return tuple(taken)


def _take_by_level(
    items: Sequence[PersonalItem], load_level: str
) -> tuple[PersonalItem, ...]:
    quotas = dict(LOAD_QUOTAS[normalize_level(load_level)])
    taken: list[PersonalItem] = []
    for item in items:
        band = normalize_level(item.level)
        remaining = quotas.get(band, 0)
        if remaining <= 0:
            continue
        taken.append(item)
        quotas[band] = remaining - 1
    return tuple(taken)
