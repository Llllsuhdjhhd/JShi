from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from .port import AssemblyContext, AssemblyFragment, AssemblySpeaker, LoadResult

if TYPE_CHECKING:
    from jshi.longtermexperience import LongTermExperiencePort
    from jshi.memory import MemoryPort
    from jshi.identity import IdentityRepository
    from jshi.personalworld import PersonalWorldPort
    from jshi.recognition import ObjectProfileRepository
    from jshi.subject.repository import SubjectRepository
    from jshi.tool.service import ToolService


class ManualInputSource:
    """Read attributed utterances with the source of each identity decision."""

    name = "manual_history"
    status = "implemented"

    def __init__(self, path, *, links_path=None):
        self.path = path
        self.links_path = links_path
        self.store = None

    def load(self, ctx: AssemblyContext) -> LoadResult:
        speaker = ctx.speaker
        if (not ctx.recall_enabled or speaker is None or not self.path.exists() or speaker.reason in {
                "voice_unknown", "voice_pending", "voice_scene", "context_attribution", "main_context_attribution"}):
            return LoadResult()
        if self.store is None:
            from jshi.core.unknown_inputs import UnknownInputs
            self.store = UnknownInputs(self.path, initialize=False, links_path=self.links_path)
        rows = self.store.for_person(speaker.object_id, ctx.input_text)
        fragments = []
        for row in rows:
            basis = row['binding_source']
            source = self.name if basis == 'manual' else 'voice_link_history'
            attribution = {'manual': '人工已将此句关联为' + speaker.label,
                           'verified_voice': '本句经声纹和当句归属核对，自动关联为' + speaker.label,
                           'legacy_voice': '旧版凭声簇推测来自' + speaker.label}[basis]
            fragments.append(AssemblyFragment(source=source, id='manual-input:' + row['input_id'], kind="recall_excerpt",
                content=attribution + '；' + ('原话节选：' if row['excerpted'] else '原话：') + row['text'],
                object_id=speaker.object_id, source_ids=(row['input_id'],)))
        return LoadResult(fragments=tuple(fragments))


def speaker_summary(speaker: AssemblySpeaker) -> str:
    alias_text = "、".join(speaker.aliases)
    return (
        f"名字={speaker.label}；称呼={alias_text}；"
        f"状态={speaker.status}；object_id={speaker.object_id}"
    )


def memory_display_text(
    text: str,
    *,
    label: str,
    aliases: tuple[str, ...],
) -> str:
    alias_text = "、".join(aliases)
    return f"{label}（{alias_text}）：{text}"


class IdentitySource:
    """主体身份源：匠石档案与叙事。不是 01。"""

    name = "identity"
    status = "implemented"

    def __init__(self, identities: IdentityRepository) -> None:
        self._identities = identities

    def load(self, ctx: AssemblyContext) -> LoadResult:
        profile = self._identities.get(ctx.subject_id)
        summary = f"{profile.name}；来源：{profile.origin}"
        return LoadResult(
            fragments=(
                AssemblyFragment(
                    source="identity",
                    id=f"identity:{ctx.subject_id}",
                    content=summary,
                    kind="identity_summary",
                    status="active",
                    importance=1.0,
                    source_ids=(),
                    always=True,
                ),
                AssemblyFragment(
                    source="identity",
                    id=f"stance:{ctx.subject_id}",
                    content=profile.narrative,
                    kind="stance",
                    status="active",
                    importance=1.0,
                    source_ids=(),
                    always=True,
                ),
            )
        )


class ObjectSource:
    """对象源（01）：消费已解析的 SpeakerCandidate，不再 resolve。"""

    name = "object"
    status = "implemented"

    def load(self, ctx: AssemblyContext) -> LoadResult:
        speaker = ctx.speaker
        if speaker is None or not speaker.object_id:
            return LoadResult()
        return LoadResult(
            fragments=(
                AssemblyFragment(
                    source="object",
                    id=f"object:{speaker.object_id}",
                    content=speaker_summary(speaker),
                    kind="speaker",
                    status=speaker.status,
                    importance=1.0,
                    source_ids=(speaker.object_id,),
                    always=True,
                ),
            )
        )


class ActivityWindowSource:
    """上一活跃区源（02）：只翻译已读入的 ContextViewState，不调用 load。"""

    name = "activity"
    status = "implemented"

    def load(self, ctx: AssemblyContext) -> LoadResult:
        view = ctx.context_view
        if view is None:
            return LoadResult()
        fragments: list[AssemblyFragment] = []
        text = view.context_text or ""
        if view.recall_excerpts:
            suffix = '\n'.join(f'[回忆 {ref}] {value}' for ref, value in view.recall_excerpts if value)
            if suffix and text.endswith(suffix):
                text = text[:-len(suffix)].rstrip()
        if text:
            fragments.append(
                AssemblyFragment(
                    source="activity",
                    id=f"context-v{view.version}",
                    content=text,
                    kind="context_view",
                    status="active",
                    importance=1.0,
                    source_ids=tuple(view.segment_refs),
                    always=True,
                )
            )
        for ref, excerpt in view.recall_excerpts if ctx.recall_request is None or ctx.recall_request.mode == 1 else ():
            from jshi.memory.prose import recalled_text
            excerpt = recalled_text(excerpt)
            if not excerpt:
                continue
            fragments.append(
                AssemblyFragment(
                    source="activity",
                    id=ref,
                    content=excerpt,
                    kind="recall_excerpt",
                    status="active",
                    importance=1.0,
                    source_ids=(ref,),
                    always=False,
                )
            )
        return LoadResult(fragments=tuple(fragments))


class PersonalWorldSource:
    """个人世界源（08）：每轮装真源，供 05 按风格重写。不再与活跃区 id 去重。"""

    name = "personal"
    status = "implemented"

    def __init__(self, personal_world: PersonalWorldPort) -> None:
        self._personal_world = personal_world

    def load(self, ctx: AssemblyContext) -> LoadResult:
        from jshi.personalworld.values import is_binding, is_boundary

        from jshi.reflection.experience_intake import view_level
        select = getattr(self._personal_world, 'select_for_turn', None)
        selected = tuple(select(ctx.subject_id, ctx.input_text, experience_level=view_level(ctx.portrait_budget_chars))
                         if select else self._personal_world.select(ctx.subject_id))
        fragments = tuple(
            AssemblyFragment(
                source="personal",
                id=f"personal:{item.id}",
                content=item.content,
                kind="boundary" if is_boundary(item) else item.kind.value,
                status=item.status.value,
                importance=float(item.metadata.get("importance", 1.0)),
                source_ids=item.source_ids,
                variant='personal_experience' if item.entry_type == 'personal_experience' else '',
                alternatives=item.metadata.get('alternatives', ()) if item.entry_type == 'personal_experience' else (),
                always=item.kind.value == "commitment"
                or (is_boundary(item) and is_binding(item)),
            )
            for item in selected
        )
        return LoadResult(fragments=fragments, raw_items=selected)


class MemorySource:
    """记忆源（09）：透传 recall；展示名用 01 档案或当前说话人 join。"""

    name = "memory"
    status = "implemented"

    def __init__(
        self,
        repository: SubjectRepository,
        memory: MemoryPort | None = None,
        profiles: ObjectProfileRepository | None = None,
    ) -> None:
        from jshi.memory import InProcessHistoryMemory

        self._memory = memory or InProcessHistoryMemory(repository)
        self._profiles = profiles
        self.recall_flow = None

    def load(self, ctx: AssemblyContext) -> LoadResult:
        if ctx.recall_request is not None and self.recall_flow is not None:
            legacy = (ctx.context_view.recall_excerpts if ctx.context_view is not None
                      and ctx.speaker is not None and ctx.context_view.speaker_object_id == ctx.speaker.object_id else ())
            batch = None
            if ctx.recall_prefetch is not None:
                batch = ctx.recall_prefetch.take(ctx.recall_request, ctx.extra_queries, legacy)
            if batch is None:
                batch = self.recall_flow.load_candidates(ctx.recall_request, ctx.extra_queries, legacy)
            if ctx.recall_request.mode == 1:
                local = getattr(self._memory, '_reflection_local', None)
                previous = getattr(local, 'internal', False) if local else False
                try:
                    if local:
                        local.internal = True
                    result = self._load(ctx) if ctx.recall_enabled else LoadResult()
                    from dataclasses import replace
                    return replace(result, recall_batch=batch)
                finally:
                    if local:
                        local.internal = previous
            seen, fragments = set(), []
            self._absorb(fragments, seen, batch.candidates)
            from dataclasses import replace
            return LoadResult(fragments=tuple(replace(f, recall_run_id=batch.request.run_id) for f in fragments),
                              recall_batch=batch)
        if not ctx.recall_enabled:
            return LoadResult()
        # Read-only previews/internal assembly must not create a second evaluation run.
        from jshi.core.params import reflection_param
        local = getattr(self._memory, '_reflection_local', None)
        suppress = self.recall_flow is not None and int(reflection_param('RECALL_FLOW_MODE')) >= 1 and local is not None
        previous = getattr(local, 'internal', False) if local else False
        try:
            if suppress:
                local.internal = True
            return self._load(ctx)
        finally:
            if suppress:
                local.internal = previous

    def _load(self, ctx: AssemblyContext) -> LoadResult:
        seen: set[str] = set()
        fragments: list[AssemblyFragment] = []
        object_id = ctx.speaker.object_id if ctx.speaker else None
        involved_ids = tuple(
            dict.fromkeys(
                oid for oid in (
                    object_id,
                    *((ctx.speaker.mentioned_object_ids) if ctx.speaker else ()),
                ) if oid
            )
        )
        def load_query(text, **scope):
            # The shadow route still shows the legacy result to the user.
            # Its audience must match the foreground request on every query.
            from jshi.memory.shell import MemoryShell, visible_to_request
            audience = ctx.recall_request
            if audience is not None and isinstance(self._memory, MemoryShell):
                scope['_derived_request'] = audience
            rows = self._memory.recall(ctx.subject_id, text, level=ctx.recall_level, limit=ctx.recall_limit, **scope)
            self._absorb(fragments, seen, (item for item in rows
                         if audience is None or visible_to_request(audience, item)))

        if involved_ids:
            load_query(ctx.input_text, object_ids=involved_ids, interlocutor_object_id=object_id)
        for query in ctx.extra_queries:
            if text := (query or "").strip():
                load_query(text, object_id=None)
        return LoadResult(fragments=tuple(fragments))

    def _absorb(self, fragments, seen, recalled) -> None:
        for item in recalled:
            if item.event_id in seen:
                continue
            seen.add(item.event_id)
            fragments.append(
                AssemblyFragment(
                    source="memory",
                    id=f"memory:{item.event_id}",
                    # 用 content（按 summary_level 选的摘要）装配；进程内无摘要则落回原文。
                    content=item.content or item.text,
                    object_id=item.object_id,
                    query_object_role=item.query_object_role,
                    memory_event_type=item.event_type,
                    interlocutor_object_ids=item.interlocutor_object_ids or ((item.interlocutor,) if item.interlocutor else ()),
                    source_session_id=item.source_session_id,
                    source_utterance_ids=item.source_utterance_ids,
                    kind=item.kind or "fact",
                    status=getattr(item, 'validity', 'active'),
                    importance=0.5,
                    source_ids=(item.event_id, *item.source_ids),
                    always=False,
                    occurred_at=item.occurred_at,
                )
            )

    def _with_names(
        self,
        text: str,
        object_id: str | None,
        speaker: AssemblySpeaker | None,
    ) -> str:
        label = ""
        aliases: tuple[str, ...] = ()
        if object_id and self._profiles is not None:
            profile = self._profiles.get(object_id)
            if profile is not None:
                label = profile.label
                aliases = profile.aliases
        if not label and speaker is not None and speaker.object_id == object_id:
            label = speaker.label
            aliases = speaker.aliases
        if not label:
            return text
        return memory_display_text(text, label=label, aliases=aliases)


class PersonExperienceSource:
    """按本轮已确认的对话对象读取可修订的长期相处经验。"""

    name = "person_experience"
    status = "implemented"

    def __init__(self, experience: LongTermExperiencePort | None, *, budget_chars: int = 500,
                 reflection_store=None) -> None:
        self._experience = experience
        self._budget_chars = max(0, budget_chars)
        self._reflection_store = reflection_store

    def load(self, ctx: AssemblyContext) -> LoadResult:
        speaker = ctx.speaker
        if (
            speaker is None
            or not speaker.object_id
            or speaker.status != "confirmed"
            or self._budget_chars == 0
        ):
            return LoadResult()
        owner = speaker.object_id
        from jshi.longtermexperience.view import experience_text
        from jshi.reflection.experience_intake import for_turn, view_level
        grade = getattr(ctx, 'portrait_budget_chars', 800)
        remaining = min(self._budget_chars, grade)
        fragments = []
        seen = set()
        maintained = False
        rows = []
        if self._reflection_store is not None:
            from jshi.reflection.experience_updates import sources
            maintained, _ = self._reflection_store.person_review_state(ctx.subject_id, owner)
            rows = self._reflection_store.situation_experiences(ctx.subject_id, 'person', owner,
                                                                people=(owner,), places=(), limit=64)
            matched = for_turn(rows, ctx.input_text)
            used_view = False
            if matched and hasattr(self._reflection_store, 'object_experience_view'):
                from jshi.longtermexperience.view import object_view_level, select_object_view
                view = self._reflection_store.object_experience_view(
                    ctx.subject_id, 'person', owner, active_rows=rows
                )
                if view:
                    view_remaining = grade if self._budget_chars == 500 else min(self._budget_chars, grade)
                    content, alts = select_object_view(view, object_view_level(view_remaining), view_remaining)
                    if content and content not in seen:
                        fragments.append(AssemblyFragment(
                            source=self.name,
                            id=f'experience-view:person:{owner}',
                            content=content,
                            kind=self.name,
                            object_id=owner,
                            query_object_role='interlocutor',
                            status='active',
                            importance=0.7,
                            variant='reviewed_view',
                            source_ids=tuple(view['source_ids']),
                            alternatives=alts,
                        ))
                        seen.add(content)
                        remaining = max(0, remaining - len(content))
                        used_view = True
                        if hasattr(self._reflection_store, 'touch_experience_view'):
                            self._reflection_store.touch_experience_view(ctx.subject_id, 'person', owner)
            if not used_view:
                for row in matched:
                    content = experience_text(row, view_level(grade), remaining)
                    if not content or content in seen:
                        continue
                    fragments.append(AssemblyFragment(source=self.name, id='experience:'+str(row['entry_id'] or row['revision']),
                        content=content, kind=self.name, object_id=owner, query_object_role='interlocutor',
                        status='active', importance=0.7, variant='reviewed', source_ids=tuple(sorted(sources(row['source_refs']))),
                        alternatives=tuple(row[k] for k in ('brief','essence') if row.get(k) and len(row[k]) < len(content))))
                    seen.update((row['content'], content))
                    remaining -= len(content)
        if self._experience and remaining and not rows and not maintained:
            hits = self._experience.recall_experience(ctx.subject_id, ctx.input_text,
                                                      object_ids=(owner,), budget_chars=remaining)
            for item in hits:
                if item.object_id != owner or not item.content.strip() or item.content in seen or len(item.content) > remaining:
                    continue
                fragments.append(AssemblyFragment(source=self.name, id=f'person-experience:{owner}',
                    content=item.content, kind=item.type, object_id=owner, query_object_role='interlocutor',
                    status='active', importance=0.7, source_ids=item.source_event_ids,
                    occurred_at=item.updated_at, variant=item.variant))
                seen.add(item.content)
                remaining -= len(item.content)
        return LoadResult(fragments=tuple(fragments))


class PersonPortraitSource:
    """仅为已确认的当前说话人装载描述性肖像。"""

    name = "person_portrait"
    status = "implemented"

    def __init__(self, memory: object, *, budget_chars: int = 800) -> None:
        self._memory = memory
        self._budget_chars = max(0, budget_chars)

    def load(self, ctx: AssemblyContext) -> LoadResult:
        speaker = ctx.speaker
        if (
            speaker is None
            or not speaker.object_id
            or speaker.status != "confirmed"
            or self._budget_chars == 0
        ):
            return LoadResult()
        read = getattr(self._memory, "portrait", None)
        if not callable(read):
            return LoadResult()
        portrait = read(ctx.subject_id, speaker.object_id)
        if not isinstance(portrait, dict):
            return LoadResult()
        if (
            portrait.get("subject_id") != ctx.subject_id
            or portrait.get("object_id") != speaker.object_id
        ):
            return LoadResult()
        levels = portrait.get("levels") or {}
        texts: list[str] = []
        if isinstance(levels, dict):
            texts = [
                value.strip()
                for value in levels.values()
                if isinstance(value, str) and value.strip()
            ]
        if not texts:
            text = str(portrait.get("visible_summary") or "").strip()
        else:
            fitting = [item for item in texts if len(item) <= min(self._budget_chars, ctx.portrait_budget_chars)]
            text = max(fitting, key=len) if fitting else min(texts, key=len)
            selected = levels.get({800:'L1',400:'L2',200:'L3'}.get(ctx.portrait_budget_chars,''))
            if isinstance(selected,str) and selected.strip() and len(selected) <= min(self._budget_chars,ctx.portrait_budget_chars):
                text = selected
        from jshi.memory.portrait_views import bounded_portrait
        text = bounded_portrait(text, min(self._budget_chars, ctx.portrait_budget_chars))
        if not text:
            return LoadResult()
        # Prefer an existing shorter summary; never cut an identity/qualifier mid-sentence.
        updated_at = portrait.get("updated_at")
        return LoadResult(
            fragments=(
                AssemblyFragment(
                    source=self.name,
                    id=f"person-portrait:{speaker.object_id}",
                    content=text,
                    kind="portrait",
                    alternatives=tuple(texts),
                    portrait_levels=tuple((k,v) for k,v in levels.items() if isinstance(v,str)) if isinstance(levels,dict) else (),
                    object_id=speaker.object_id,
                    query_object_role="interlocutor",
                    status="active",
                    importance=0.65,
                    occurred_at=updated_at if isinstance(updated_at, datetime) else None,
                ),
            )
        )


class ToolSource:
    """200 工具源：按本轮话题装载账本条目，供组装报告追溯。"""

    name = "tool"
    status = "implemented"

    def __init__(self, service: ToolService) -> None:
        self._service = service

    def load(self, ctx: AssemblyContext) -> LoadResult:
        speaker = ctx.speaker
        if speaker is None or not speaker.object_id:
            return LoadResult()
        items = ctx.tool_entries
        if items is None:
            items = self._service.list_tool_related_entries(
                ctx.subject_id, speaker.object_id, query=ctx.input_text
            )
        fragments = tuple(
            AssemblyFragment(
                source="tool",
                id=f"tool:{item['id']}",
                content=str(item.get("new_info") or item.get("final_result") or item.get("status") or ""),
                kind=str(item.get("section") or ""),
                object_id=speaker.object_id,
                status="active",
                importance=0.6,
                source_ids=(str(item["id"]),),
                always=False,
            )
            for item in items
        )
        return LoadResult(fragments=fragments)
