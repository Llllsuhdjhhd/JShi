"""Material for persona, cognition and scene-writing requests."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Mapping, Sequence
from jshi.experienceledger import ContextViewState
from jshi.assembly import AssemblyFragment
from jshi.memory import RecalledFragment
from jshi.models import format_unsaid_zone_block, format_turn_input, STIMULUS_IDLE
from jshi.models.prompt import interaction_scene_text
from jshi.style import format_zone_budget_note, is_first_style_turn, is_persona, reply_instruction_for, reply_schema_for, zone_chars_for

if TYPE_CHECKING:
    from .process import AssembledCurrentState


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _input_identity(speaker, overlap, annotated_level=None):
    method = speaker.method
    if method == "user_selected":
        bound = speaker.object_id and speaker.object_id != "unknown" and speaker.status in {"recognized", "confirmed"}
        level = "确定" if bound and not overlap else "不确定"
        basis = "文字输入由用户选择人物" if bound else "文字输入的人物绑定未确认"
    else:
        if speaker.status == "recognized" or method == "manual_annotation":
            level = "确定"
        elif method in {"self_report", "context_attribution"} or (method == 'jev_attribution' and speaker.status == 'provisional'):
            level = "可能"
        else:
            level = "不确定"
        basis = {
            "self_report": "对方自报称呼，尚未核定", "context_attribution": "入口上下文推测",
            "voiceprint_match": "入口声纹匹配", "manual_annotation": "人工关联",
            "jev_attribution": "快思考给出的本句人物判断",
            "personal_classifier": "个人声音分类器判断，不是身份概率",
            "voice_continuity": "声音连续性，仅关联同一声音",
            "unassigned_audio": "声音归属未确认", "unidentified": "入口未确认姓名",
        }.get(method, "入口提供的对象归属，未提供具体依据")
    return {"level": annotated_level or level, "evidence": basis}


class TurnPromptMixin:
    def _persona_user_text(
        self,
        current: AssembledCurrentState,
        *,
        boot: bool,
        include_tool: bool = True,
        now: datetime | None = None,
        live_zone: bool = False,
        include_turn: bool = True,
    ) -> str:
        label = current.speaker.label if current.speaker else "对方"
        stamp = now or datetime.now().astimezone()
        memories = self._memory_lines(current.fragments, now=stamp)
        experiences = self._person_experience_lines(current.fragments, dict(getattr(current, 'object_codes', ())))
        from jshi.style.packs import SMITH
        profile = self._prompt_profile(current)
        portrait_budget = (800 if live_zone else {1: 800, 2: 400, 3: 200}[profile.level]) if self.style_packs.get(current.subject_state.subject_id) == SMITH else None
        portraits = [*self._person_portrait_lines(current.fragments, budget_chars=portrait_budget),
                     *self._address_notes(current)]
        if boot:
            return self._boot_user_text(current, label, memories, experiences=experiences,
                                        portraits=portraits, now=stamp)
        subject_id = current.subject_state.subject_id
        graded = self.style_packs.get(subject_id) == SMITH and not live_zone
        if graded:
            if not profile.includes("memory"):
                memories = []
        from jshi.core.scene_text import observation_text
        scene = self._zone_text_for_turn(subject_id, stamp, live=live_zone, session_id=current.source_session_id,
            max_tier=profile.scene_view if graded else 3,
            show_tiers=self.style_packs.get(subject_id) == SMITH and live_zone)
        scene = observation_text(scene)
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        cap = zone_chars_for(pack_id, registry=registry)
        tool_chars = self._tool_block_chars(subject_id)
        parts = [
            f"【此时的片场】\n{scene or '（片场为空）'}",
        ]
        if current.interaction_scene and not live_zone:
            parts.append(interaction_scene_text(current.interaction_scene, current.cognition_mode))
        if not graded:
            parts.append(format_zone_budget_note(
                self.zone_store.body_chars(subject_id),
                cap,
                tool_chars=tool_chars,
                tool_cap=self._tool_block_cap(),
                pending_chars=sum(len(block) for block in current.pending_write_blocks),
                grade_blocks=live_zone and pack_id == SMITH,
            ))
        if live_zone and pack_id == SMITH:
            stored = self.zone_store.blocks(subject_id)
            if stored:
                first = 2 if self.zone_store.value_narration(subject_id) else 1
                parts.append(f"本次可编辑的已有块：B{first}至B{first + len(stored) - 1}。")
        turn = (current.input_text or "").strip()
        if not current.audio_delivery or current.stimulus == STIMULUS_IDLE:
            turn = format_turn_input(label, current.input_text, stimulus=current.stimulus)
        if current.input_items and not live_zone:
            from jshi.core.main_input import render_inputs
            from .situation import numbered_inputs
            refs = [code for code, item in numbered_inputs(current) if item.get('input_id')] if (
                (current.situation_snapshot or {}).get('field_feedback_version') is not None) else ()
            normalized = render_inputs(current.input_items, evidence_refs=refs)
            turn = normalized
        if include_turn:
            parts.append("【此时的输入】\n" + turn)
        if memories:
            parts.append("【你此时的回忆】\n" + "\n".join(memories))
        if profile.recall_memory and any(r.source == 'memory' and r.error for r in current.source_report):
            parts.append('【回忆可用性】\n本轮历史回忆未能及时取得；不能据此断言不存在过去经历，不编造缺失的往事。')
        if portraits:
            parts.append(
                "【人物肖像·可修订】\n这是过往白描形成的描述，需以本轮信息为准。\n"
                + "\n".join(portraits)
            )
        if (current.speaker and current.speaker.object_id and include_turn
                and not any(item.get('source') == 'tool' for item in current.input_items)):
            from jshi.recognition.acquaintance import acquaintance_store
            acquaintance = acquaintance_store(self)
            person = current.speaker.object_id
            from jshi.voice.name_spelling import acquaintance_material
            state = acquaintance_material(acquaintance, current.subject_state.subject_id, person)
            from jshi.core.scene_context import KNOWN_PERSON_TASK, has_name_material
            guidance = (KNOWN_PERSON_TASK if has_name_material(state)
                        else '这是已记录的交往状态；结合本轮话题自然了解对方，已问过不反复追问。')
            parts.append('【相识情况】\n' + json.dumps(state, ensure_ascii=False) + '\n' + guidance)
        if experiences:
            parts.append(
                "【人物相处经验·可修订】\n"
                "这是基于过往事件形成的相处认识，不能当作此人的绝对事实或某次具体往事。"
                "以本轮明确请求为先，只在相关情境使用，不要自动套用旧偏好。\n"
                + "\n".join(experiences)
            )
        extra = (current.tool_input or "").strip() if include_tool and profile.includes("tool") else ""
        if extra:
            parts.append(extra)
        hot = (current.tool_hot_state or "").strip() if include_tool and profile.includes("tool") else ""
        if hot:
            parts.append(hot)
        from jshi.core.person_names import known_names, PersonNames
        names = known_names({code: oid for oid, code in current.object_codes}, self.profiles)
        return PersonNames(names).material("\n\n".join(parts))

    def _boot_user_text(
        self,
        current: AssembledCurrentState,
        label: str,
        memories: Sequence[str],
        *,
        experiences: Sequence[str] = (),
        portraits: Sequence[str] = (),
        now: datetime | None = None,
    ) -> str:
        subject_id = current.subject_state.subject_id
        parts: list[str] = []
        active: list[str] = []
        # 只取最近一段素材窗口，避免拿全量历史拖慢 boot / 触发超时。
        recent: list[tuple[datetime | None, str]] = []
        total = 0
        from jshi.experienceledger.port import segment_view_text
        fetch_recent = getattr(self.activity_ledger, 'recent_experiences', None)
        rows = (fetch_recent(subject_id, 12, with_text=True) if fetch_recent
                else self.activity_ledger.list_experiences(subject_id))
        for segment in reversed(rows):
            text = segment_view_text(segment).strip()
            if not text:
                continue
            total += len(text)
            recent.append((segment.occurred_at, text))
            if total >= 1200 or len(recent) >= 12:
                break
        from jshi.models.prompt import relative_time_label

        stamp_now = now or datetime.now().astimezone()
        for when, text in reversed(recent):
            stamp = relative_time_label(when, now=stamp_now)
            active.append(f"[{stamp}] {text}" if stamp else text)
        if active:
            parts.append("【素材·活跃区】\n" + "\n".join(active))
        if memories:
            parts.append("【素材·回忆】\n" + "\n".join(memories))
        if portraits:
            parts.append("【素材·人物肖像（可修订）】\n" + "\n".join(portraits))
        if experiences:
            parts.append("【素材·人物相处经验（可修订）】\n" + "\n".join(experiences))
        values = [
            str(item).strip()
            for item in current.subject_state.salient_values
            if str(item).strip()
        ]
        if values:
            parts.append("【素材·价值】\n" + "\n".join(values))
        if not parts:
            parts.append(f"【素材·活跃区】\n{label}：{current.input_text}")
        return "\n\n".join(parts)

    def _memory_lines(
        self,
        fragments: Sequence[AssemblyFragment],
        *,
        now: datetime | None = None,
    ) -> list[str]:
        """把组装里的 memory 片段转成「[时间]（名字）正文」行。"""
        from jshi.models.prompt import format_memory_line

        lines: list[str] = []
        for fragment in fragments:
            if getattr(fragment, "source", None) != "memory":
                continue
            content = str(getattr(fragment, "content", "") or "").strip()
            if not content:
                continue
            label = self._memory_source_label(fragment)
            historical_ids = getattr(fragment, "interlocutor_object_ids", ()) or ()
            if not historical_ids and getattr(fragment, "interlocutor", None):
                historical_ids = (fragment.interlocutor,)
            historical_interlocutors = tuple(self._historical_interlocutor(object_id)
                                             for object_id in historical_ids if object_id)
            line = format_memory_line(
                content,
                label=label,
                object_role=getattr(fragment, "query_object_role", None),
                historical_interlocutors=historical_interlocutors,
                occurred_at=getattr(fragment, "occurred_at", None),
                now=now,
            )
            if line:
                if fragment.status not in {'active', ''}:
                    line = ('（存在冲突）' if fragment.status == 'conflict' else '（待核实）') + line
                lines.append(f'[M{len(lines) + 1}] ' + line)
        return lines

    def _memory_source_label(self, fragment):
        if getattr(fragment, 'memory_event_type', '') == 'language_action':
            return '匠石当时形成的回复计划，受话者和是否播出以当次记录为准'
        return self._object_display(getattr(fragment, 'object_id', None))

    def _historical_interlocutor(self, object_id):
        profile = self.profiles.get(object_id)
        return (profile.label if profile and profile.label else '此前的交谈者（姓名未核实）')

    @staticmethod
    def _scope_old_utterances(current, pending_rows):
        if not current.source_session_id:
            return current
        pending = {key: row['text'] for row in pending_rows for key in row.get('input_ids', ())
                   if row.get('session_id') and row['session_id'] != current.source_session_id}
        projected = []
        for fragment in current.fragments:
            if (fragment.source == 'memory' and fragment.source_session_id
                    and fragment.source_session_id != current.source_session_id):
                words, newline, remainder = fragment.content.partition('\n')
                if words and any(words in pending.get(key, '') for key in fragment.source_utterance_ids):
                    words = '此条原话已列在另一场交谈的未整理记录中。'
                fragment = replace(fragment, content='【以前会话的记录】' + words + newline + remainder)
            projected.append(fragment)
        return replace(current, fragments=tuple(projected))

    def _person_experience_lines(
        self, fragments: Sequence[AssemblyFragment], codes: Mapping[str, str] | None = None
    ) -> list[str]:
        lines = []
        for fragment in fragments:
            if fragment.source != "person_experience" or not fragment.content.strip():
                continue
            label = self._object_display(fragment.object_id)
            code = (codes or {}).get(fragment.object_id)
            who = f"{code}（{label}）" if code else label
            lines.append(f"{who}：{fragment.content}")
        return lines

    def _person_portrait_lines(
        self, fragments: Sequence[AssemblyFragment], *, budget_chars: int | None = None
    ) -> list[str]:
        lines = []
        for fragment in fragments:
            if fragment.source != "person_portrait" or not fragment.content.strip():
                continue
            content = fragment.content
            choices = [s for s in fragment.alternatives if s.strip()]
            if budget_chars is not None and choices:
                fitting = [s for s in choices if len(s) <= budget_chars]
                content = max(fitting, key=len) if fitting else min(choices, key=len)
            selected = dict(fragment.portrait_levels).get({800:'L1',400:'L2',200:'L3'}.get(budget_chars,''))
            if isinstance(selected,str) and selected.strip() and len(selected) <= budget_chars:
                content = selected
            if budget_chars is not None:
                from jshi.memory.portrait_views import bounded_portrait
                content = bounded_portrait(content, budget_chars)
            lines.append(f"{self._object_display(fragment.object_id)}：{content}")
        return lines

    def _address_notes(self, current) -> list[str]:
        profiles = self.profiles
        if profiles is None or not hasattr(profiles, "address_line"):
            return []
        lines = []
        people = getattr(self, "_voice_party_ids", ())
        candidates = tuple(dict.fromkeys(row['actor_id'] for row in current.input_items
                           if row.get('source') == 'audio' and row.get('identity_level') == '可能'
                           and row.get('actor_id') and row['actor_id'] not in people))
        from jshi.recognition.acquaintance import acquaintance_store
        from jshi.voice.name_spelling import acquaintance_material
        involved = (*people, *candidates)
        state = acquaintance_store(self) if involved else None
        for object_id in involved:
            relation = acquaintance_material(state, current.subject_state.subject_id, object_id)
            excluded = (state.spelling_options(current.subject_state.subject_id, object_id)
                        if relation.get('name_spelling_question') else ())
            line = profiles.address_line(object_id, exclude_spellings=excluded) if excluded else profiles.address_line(object_id)
            if line:
                reported = relation.get('reported_name')
                if object_id in candidates:
                    line = '本句可能对应的人物资料。' + line
                if relation.get('name_spelling_question'):
                    line += '；此人的称呼我记得读音，具体用字尚待本人说明。'
                elif reported:
                    line += f'；此人亲自告诉过我，称呼是“{reported}”。和此人交谈时默认这样称呼，问起就直接回答。'
                if relation.get('confirmed_name_spelling') == reported and reported:
                    line += '本人已明确这个称呼的用字。'
                if relation.get('name_spelling_question'):
                    line += ' ' + relation['name_spelling_question']
                if relation.get('possible_reported_names'):
                    line += '；此前可能是此人自报的称呼：' + '、'.join(relation['possible_reported_names'])
                lines.append(line)
        return lines

    def _style_fields(
        self, subject_id: str, view
    ) -> tuple[str, bool]:
        """旧「写法槽」已废弃：人格自带整份提示词，注入槽恒空。first 仅供审计。"""
        pack_id = self.style_packs.get(subject_id)
        text = ""
        zone_pack = ""
        if view is not None:
            text = getattr(view, "context_text", "") or ""
            zone_pack = getattr(view, "style_pack_id", "") or ""
        first = is_first_style_turn(text, zone_pack, pack_id)
        return "", first

    def _persona_fields(
        self,
        subject_id: str,
        current: AssembledCurrentState | None = None,
    ) -> tuple[str, Mapping | None, bool, int]:
        """非木头人格：返回 (instruction, schema, boot, zone_chars)。

        选了人格就用人格的整份提示词（不因素材不足退回木头）。
        boot 标志 = 当前无片场；真正发 boot 请求只在 ``_maybe_boot``，
        且仅当片场仍为空。
        """
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        if not is_persona(pack_id, registry=registry):
            return "", None, False, 0
        zone_chars = zone_chars_for(pack_id, registry=registry)
        instruction = reply_instruction_for(
            pack_id, registry=registry, zone_chars=zone_chars,
            prompt_level=self._prompt_profile(current).level if current else 1,
            prompt_modules=self._prompt_profile(current).modules if current else (),
        )
        return (
            instruction,
            reply_schema_for(pack_id, registry=registry, prompt_level=self._prompt_profile(current).level if current else 1),
            self.zone_store.empty(subject_id),
            zone_chars,
        )

    def _wood_write_user_text(
        self, current: AssembledCurrentState, reply_text: str, unsaid_text: str = ""
    ) -> str:
        """木头写场调用的 user：与写场提示词逐项对应（含上一份现场 / 本轮原话 / 你的回应 / 未说出口 / 新回忆 / 说话人）。

        ``build_user`` 遇非空 ``persona_user_text`` 会原样返回，故木头写场用它承载
        「你的回应」这一项（否则 ``build_user`` 只渲染 说话人/活跃区/回忆/本轮，丢掉落回应）。
        """
        label = current.speaker.label if current.speaker else "对方"
        parts: list[str] = [f"【说话人】{label}"]
        prev = (
            current.context_view.context_text.strip()
            if current.context_view is not None and current.context_view.context_text
            else ""
        )
        if prev:
            parts.append(f"【上一份主认知片场】\n{prev}")
        parts.append(f"【本轮原话】{label}：{current.input_text}")
        if current.input_review_text:
            parts.append("【归属说明】沿用逐句的姓名和确定程度，保留“上下文推测”等标记。人物候选和快思考的判断只作判断依据，与人物原话分开。")
        if reply_text:
            prefix = "我准备说" if current.audio_delivery else "我说"
            parts.append(f"【你的回应】{prefix}：{reply_text}")
        unsaid_block = format_unsaid_zone_block(unsaid_text)
        if unsaid_block:
            parts.append(f"【未说出口】{unsaid_block}")
        memories = self._memory_lines(current.fragments)
        if memories:
            parts.append("【本轮新回忆】\n" + "\n".join(memories))
        return "\n".join(parts)

    def _smith_write_events(self, current, response):
        """One event list for both one-turn and multi-turn writes and A tiers."""
        blocks = self._zone_append_texts(current, response)
        count = len(current.pending_write_ids) or 1
        times = current.pending_write_block_times
        lines = ["【本次合批整理的输入输出】", f"合批次数：{count}"]
        from jshi.core.scene_text import observation_text
        for i, block in enumerate(blocks, 1):
            block_chars = len(block)
            block = observation_text(block)
            recorded = times[i-1] if i <= len(times) else ""
            label = f"[记录于{recorded}]" if recorded else ""
            if recorded and block.startswith(f"[记录于{recorded}] "):
                block = block[len(f"[记录于{recorded}] "):]
            lines.append(f"A{i}{label}[{block_chars}字]：{block}")
        if not blocks:
            lines.append("（没有待追加事件）")
        return "\n".join(lines)

    def _model_context(
        self,
        subject_id: str,
        recalled: Sequence[RecalledFragment],
        fragments: Sequence[AssemblyFragment],
        context_view: ContextViewState | None = None,
        *, record_mappings: bool = True,
    ) -> tuple[dict[str, object], ...]:
        items: list[dict[str, object]] = []
        segment_map = {}
        memory_map = {}

        actor_by_segment: dict[str, str | None] = {}
        time_by_segment: dict[str, datetime | None] = {}
        if context_view is not None and context_view.segment_texts:
            lookup = getattr(self.activity_ledger, 'source_segments', None)
            records = (lookup(subject_id, (ref for ref, _ in context_view.segment_texts))
                       if lookup else self.activity_ledger.list_experiences(subject_id))
            for segment in records:
                actor_by_segment[segment.segment_id] = segment.actor_object_id
                time_by_segment[segment.segment_id] = segment.occurred_at

        m_counter = 0
        utterance_counter = 0
        for fragment in fragments:
            if fragment.source == "tool":
                continue
            if fragment.source in {"manual_history", "voice_link_history"}:
                utterance_counter += 1
                items.append({"id": f"U{utterance_counter}", "kind": "recall_excerpt",
                    "content": fragment.content, "source": fragment.source,
                    "label": self._object_display(fragment.object_id), "status": "active"})
                continue
            if fragment.source == "memory":
                m_counter += 1
                short_id = f"M{m_counter}"
                memory_map[short_id] = fragment.id
                memory_content = fragment.content
                if fragment.status not in {'active', ''}:
                    memory_content = ('（存在冲突）' if fragment.status == 'conflict' else '（待核实）') + memory_content
                label = self._memory_source_label(fragment)
                if fragment.interlocutor_object_ids:
                    previous = '、'.join(dict.fromkeys(self._historical_interlocutor(oid)
                                                     for oid in fragment.interlocutor_object_ids))
                    label += f'；当时的交谈对象：{previous}'
                items.append(
                    {
                        "id": short_id,
                        "kind": fragment.kind,
                        "content": memory_content,
                        "status": fragment.status,
                        "source": "memory",
                        "label": label,
                        "occurred_at": _iso(fragment.occurred_at),
                    }
                )
                continue
            if fragment.source == "person_experience":
                items.append(
                    {
                        "id": fragment.id,
                        "kind": "person_experience",
                        "content": fragment.content,
                        "status": fragment.status,
                        "source": fragment.source,
                        "object_id": fragment.object_id,
                        "label": self._object_display(fragment.object_id),
                        "source_event_ids": fragment.source_ids,
                        "variant": fragment.variant,
                        "updated_at": _iso(fragment.occurred_at),
                    }
                )
                continue
            if fragment.source == "person_portrait":
                items.append(
                    {
                        "id": fragment.id,
                        "kind": "portrait",
                        "content": fragment.content,
                        "status": fragment.status,
                        "source": fragment.source,
                        "object_id": fragment.object_id,
                        "label": self._object_display(fragment.object_id),
                        "updated_at": _iso(fragment.occurred_at),
                    }
                )
                continue
            items.append(
                {
                    "id": fragment.id,
                    "kind": fragment.kind,
                    "content": fragment.content,
                    "status": fragment.status,
                    "source": fragment.source,
                }
            )

        if context_view is not None:
            segments = []
            counter = 0
            for segment_id, text in context_view.segment_texts:
                counter += 1
                short_id = f"S{counter}"
                segment_map[short_id] = segment_id
                segments.append(
                    {
                        "id": short_id,
                        "text": text,
                        "label": self._object_display(actor_by_segment.get(segment_id)),
                        "occurred_at": _iso(time_by_segment.get(segment_id)),
                    }
                )
            if not segments and (context_view.context_text or "").strip():
                segments.append(
                    {
                        "id": "zone",
                        "text": context_view.context_text,
                        "label": "",
                        "occurred_at": "",
                    }
                )
            items.append(
                {
                    "id": f"context-v{context_view.version}",
                    "kind": "active_zone_refs",
                    "content": "",
                    "status": "active",
                    "source": "activity",
                    "segment_refs": list(context_view.segment_refs),
                    "segments": segments,
                    "recall_refs": [ref for ref, _text in context_view.recall_excerpts],
                    "speaker_object_id": context_view.speaker_object_id,
                }
            )

        for item in recalled:
            m_counter += 1
            short_id = f"M{m_counter}"
            ref = f"memory:{item.event_id}"
            memory_map[short_id] = ref
            items.append(
                {
                    "id": short_id,
                    "kind": "recalled_fact",
                    "content": item.content or item.text,
                    "status": "active",
                    "source": "memory",
                    "event_type": item.event_type,
                    "label": self._object_display(item.object_id),
                    "occurred_at": _iso(item.occurred_at),
                }
            )
        if record_mappings:
            self._segment_short_map = segment_map
            self._memory_short_map = memory_map
        return tuple(items)

    def _governing_rules(self, subject_id: str) -> tuple[str, ...]:
        """把超级权限用户写入的提示词规则格式化成可渲染的附加规则行。"""
        if self.prompt_rules is None:
            return ()
        rules: list[str] = []
        for rule in self.prompt_rules.list(subject_id):
            if rule.section == "general":
                rules.append(rule.content)
            else:
                rules.append(f"[{rule.section}] {rule.content}")
        return tuple(rules)

    def _input_items(self, current, envelope, speaker, text, fact, object_codes, internal_tool, idle):
        from jshi.core.main_input import make_input
        if not idle:
            parts = tuple(asdict_part for asdict_part in (
                {"kind": p.kind, "reference": p.reference, "media_type": p.media_type}
                for p in envelope.parts)) if envelope else ()
            if envelope and envelope.visual_frames:
                from jshi.vision.contact_sheet import sample_time
                frames = dict(envelope.visual_frames)
                parts = tuple({**p, 'handoff_at': frames[p['reference']],
                               'label': ('本轮最新采样' if p['reference'] == envelope.visual_field_anchor else '本轮起始观察')
                                        + ' · ' + sample_time(frames[p['reference']])}
                              if p['kind'] == 'image' and p['reference'] in frames else p for p in parts)
            incoming = envelope.current_utterances if envelope else ()
            annotations = {row['input_id']: row for row in envelope.input_annotations} if envelope else {}
            items = tuple(make_input(u.input_id, u.speaker.object_id,
                (dict(object_codes or {}).get(u.speaker.object_id, "") + "（" + u.speaker.label + "）") if object_codes else u.speaker.label, u.text,
                source=("视觉观察" if u.speaker.method == "visual_scene" else
                        "text" if (envelope.source in ("web_text","text","cli") or u.speaker.method == "user_selected"
                                   or "文字输入" in u.identity_note) else "audio"),
                **_input_identity(u.speaker, u.overlap, annotations.get(u.input_id, {}).get("speaker_level")),
                parts=parts, number=annotations.get(u.input_id, {}).get('n', ''),
                direction='yes' if u.speaker.method == 'user_selected' else annotations.get(u.input_id, {}).get('direction', ''),
                relevance=annotations.get(u.input_id, {}).get('relevance', '')) for u in incoming)
            if not items:
                items = (make_input(envelope.input_id if envelope else fact.id, speaker.object_id,
                    speaker.label, text, source=next((p.kind for p in envelope.parts if p.kind != "text"), "text") if envelope else "text",
                    **(_input_identity(envelope.speaker, envelope.overlap) if envelope and envelope.speaker.method == "user_selected"
                       else {"level": "确定" if speaker.status == "confirmed" else "不确定", "evidence": "入口提供的对象归属"}),
                    direction="yes" if envelope and envelope.speaker.method == "user_selected" else "", parts=parts),)
            if internal_tool:
                items = (make_input(fact.id, '', '工具事件', text, source='tool',
                    evidence='内部事项事实，不是用户发言；服务对象为' + speaker.label),)
            if envelope and envelope.source == 'slow_revision':
                items = (make_input(fact.id, '', '匠石续办', text, source='slow_revision',
                                    evidence='按已收到的材料和播放回执续办，受话人为' + speaker.label),)
            current = replace(current, input_items=items, input_parts=parts, media_source_ids=(fact.id,))
            if envelope and envelope.source != 'slow_revision' and envelope.speaker.status == "unknown" and not incoming:
                self.unknown_inputs.append(envelope.input_id, envelope.speaker.object_id,
                    text, envelope.session_id, envelope.start_ms, envelope.end_ms)
        return current

    def _visual_material(self, current, observed_environment, subject_id, text, profile, object_codes, retained,
                         *, visual_anchor=None):
        from jshi.situation.place_read import sight_scope
        from .situation import question_text
        native = 'field_state' in (current.situation_snapshot or {})
        scope = sight_scope(question_text(current)) if native or getattr(self.vision, 'field_organizer', None) else ''
        if scope in ('current', 'mixed'):
            anchor = visual_anchor or (observed_environment or {}).get('frame')

            def selected(parts):
                return tuple(part for part in parts if part.get('kind') != 'image'
                             or 'handoff_at' not in part or part.get('reference') == anchor)

            current = replace(current, input_parts=selected(current.input_parts),
                              input_items=tuple({**row, 'parts': selected(row['parts'])} if 'parts' in row else row
                                                for row in current.input_items))
        if observed_environment and self.vision and observed_environment.get('reason') == 'recall_image':
            # The result of an explicit reread is history even if the picture is seconds old.
            when = datetime.fromtimestamp(observed_environment['captured']).astimezone().strftime('%Y-%m-%d %H:%M')
            parts = tuple(p for p in current.input_parts if p.get('kind') != 'image')
            remembered = {'kind':'image','role':'memory_overview','reference':observed_environment['frame'],
                          'label':'重新查看的照片','time_label':when}
            current = replace(current, input_parts=(*parts, remembered), visual_snapshot=None, visual_material_note='回看照片的历史描述',
                              transport_context=(current.transport_context+'\n'+observed_environment['description']).strip())
        elif observed_environment and self.vision:
            from jshi.vision.store import description_current, image_current
            now = datetime.now().timestamp()
            valid_image = image_current(observed_environment, now)
            if native and not scope:
                # Keep the source snapshot intact for evidence handling.
                observed_environment = {**observed_environment, 'environment_experience': {},
                    'analysis': [row for row in observed_environment.get('analysis', ())
                                 if row.get('module') != 'fixed_room']}
            if scope:
                frame = observed_environment['frame']
                anchor = visual_anchor or frame
                independent = (observed_environment.get('field') or {}).get('independent_view') is True
                if independent and getattr(self, 'situation', None):
                    from .situation import live_sample
                    independent = live_sample(self, subject_id, frame) is not None
                # The current sample can inherit the description of a different
                # photo while its own interpretation is pending. Keep the image.
                observed_environment = {
                    **observed_environment, 'field': {}, 'change_reason': '', 'change_degree': 'unknown',
                    'environment_experience': {},
                    'analysis': [row for row in observed_environment.get('analysis', ())
                                 if row.get('module') != 'fixed_room' and row.get('frame', frame) == frame],
                }
                if (not independent or scope == 'recent' or anchor != frame
                        or not valid_image or not description_current(observed_environment, now)
                        or observed_environment.get('description_frame') != frame):
                    observed_environment.update(description='', described_at=None)
                else:
                    observed_environment['independent_view'] = True
            valid_description = description_current(observed_environment, now)
            note = "以下是视觉环境材料，不是人物发言；观察时间可能早于本轮。\n" + self.vision.store.render(observed_environment, ((code, oid) for oid, code in (object_codes or {}).items()))
            if self.vision.config.face_enabled and self.vision.config.portrait_enabled:
                note += '\n有明确视觉身份依据时，可用embodied动作“关联面孔 F代号 P代号：依据”关联人物参考；声音归属不单独证明脸的身份，无依据不关联。'
            if not valid_description:
                note = '' if scope else "【当前视觉】无有效描述；旧描述不代表当前现场。"
            note += '\n' + ('本轮画面已作为这段经历的照片候选暂存，待记忆写入决定是否长期保留。' if retained else '本轮尚未为这段输入保留照片候选。')
            note += '视觉经历由记忆系统归档。照片暂存、长期归档和下次认出地点是三件事，按实际依据回答。'
            if scope in ('current', 'mixed') and visual_anchor and visual_anchor != observed_environment['frame']:
                valid_image = False
            if not valid_image:
                current = replace(current, input_parts=tuple(p for p in current.input_parts
                    if p.get('kind') != 'image' or p.get('reference') != observed_environment.get('frame')))
            if not scope and valid_image and observed_environment.get('reason') not in ('recall_image','observation_result'):
                from jshi.vision.scene import WITNESSED_LAYOUT_NOTE, scene_history, scene_materials, participant_context
                frame = observed_environment['frame']
                recent = scene_history(self.vision.store, subject_id, frame)
                for presence in participant_context(recent, observed_environment, (object_codes or {}).items()):
                    note += '\n' + presence
                source = (observed_environment.get('envelope') or {}).get('source','')
                viewpoint = '手机摄像头' if source.startswith('phone-') else {'browser':'本机摄像头','photo':'选取的照片'}.get(source)
                if viewpoint:
                    note += '\n观察视角：' + viewpoint
                history_notes, pictures = scene_materials(
                    recent, observed_environment, text, profile.scene_view,
                    profile.main_image == 'include' and self.vision.config.cognition_images
                    and not any('handoff_at' in p for p in current.input_parts))
                if history_notes:
                    note += '\n' + '\n'.join(history_notes)
                    current = replace(current, input_parts=(*current.input_parts, *pictures))
                experience = observed_environment.get('environment_experience', {})
                familiarity = experience.get('familiarity', '')
                witnessed = (WITNESSED_LAYOUT_NOTE if experience.get('status') == 'unknown'
                             and observed_environment.get('witnessed_place') else '')
                if experience.get('status') == 'consistent':
                    note += f"\n本帧画面与本次确认地点时的观察相符，沿用地点：{experience['place']}。"
                elif experience.get('status') == 'candidate':
                    if experience.get('basis'):
                        note += (f"\n{experience['basis']}，这里可能是{experience['place']}，地点待核实。"
                                 "下列陈述来自上次到访。这一帧仍只能推测地点，旧原话的说话人与眼前人是否相同须另行核对。")
                    else:
                        note += f"\n本帧布局与{experience['place']}相似，地点待核实。"
                elif experience.get('status') == 'previously_reported':
                    note += '\n此前的地点有陈述依据，本帧所在地点待核实。'
                elif experience.get('status') == 'unknown' and not (familiarity or witnessed):
                    note += '\n本帧没有辨认出地点。说明眼下能看到什么时，以这次观察为准；早先到过的地点及其中陈设属于另一次经历。'
                for place_fact in experience.get('references', ()):
                    spoken_at = place_fact.get('spoken_at') or place_fact['captured']
                    recorded = datetime.fromtimestamp(spoken_at).astimezone().strftime('%Y-%m-%d %H:%M')
                    speaker_name = place_fact.get('speaker_label')
                    if experience.get('status') in ('candidate', 'previously_reported'):
                        source = f"当时已核实名为{speaker_name}" if speaker_name else "当时未核实姓名"
                        note += f"\n此前那一次的说话者（{recorded}，{source}）说：“{place_fact['observation']}”"
                    elif speaker_name:
                        note += f"\n地点陈述（{recorded}，当时的说话者：{speaker_name}）：{place_fact['observation']}"
                    else:
                        note += f"\n地点陈述（{recorded}）：{place_fact['observation']}"
                    if place_fact.get('feature_source') == 'visual':
                        feature_at = place_fact.get('feature_captured')
                        if feature_at is not None and feature_at > place_fact['captured']:
                            seconds = max(0, round(feature_at - spoken_at))
                            note += f"\n随后同一现场观察（约{seconds}秒后）：{place_fact['feature']}"
                        else:
                            note += f"\n同次历史画面特征：{place_fact['feature']}"
                    elif place_fact.get('feature_source') == 'pending':
                        note += '\n当时没有可核实的画面特征。'
                if experience.get('status') == 'candidate' and experience.get('references'):
                    sources = {row.get('speaker_label') for row in experience['references']}
                    name = sources.pop() if len(sources) == 1 else None
                    name = name or '上次到访时说明地点的人'
                    current = replace(current, input_items=tuple(
                        {**item, 'identity_evidence': f"{item.get('identity_evidence', '')}；"
                         f"旧地点陈述出自{name}，本句说话者与其是否同一人未知。"
                         "向眼前人转述时，仍用此前说话者的称呼指明来源。"}
                        if item.get('source') != 'tool' and item.get('identity_level') != '确定' else item
                        for item in current.input_items))
                if (current.input_items and experience.get('status') in ('candidate', 'unknown')
                        and valid_description and observed_environment.get('description_frame') == frame):
                    from jshi.vision.scene import observation_excerpt
                    from jshi.textutil import query_terms
                    sight = observation_excerpt(observed_environment.get('description', ''), query_terms(text), 120)
                    refs = experience.get('references', ())
                    if experience['status'] == 'candidate':
                        source = refs[0].get('speaker_label') if len(refs) == 1 else None
                        judgment = (f"地点候选为{experience['place']}，依据是本帧与过去相似。"
                                    f"这是{source or '此前到访时的说话者'}曾指认的地方，地点仍待核实。")
                    else:
                        judgment = familiarity or witnessed or "这次观察没有匹配到地点。"
                    if any(item.get('identity_level') != '确定' for item in current.input_items):
                        judgment += "眼前说话者的身份没有核实，不能把旧陈述中的所属关系认到眼前人身上。"
                    current = replace(current, current_place_note=(
                        f"本帧所见：{sight}\n地点判断：{judgment}\n"
                        "分清人在哪、哪间房和家在哪，先答能确认的范围。镜头所见不等于人所在。不逐级追问住址，对方想改天再说就停止追问。"))
                if witnessed and witnessed not in current.current_place_note:
                    note += '\n' + witnessed
                if familiarity and familiarity not in current.current_place_note:
                    note += '\n空间熟悉感：' + familiarity
                archives = getattr(self.vision, 'archive_experience', None)
                if archives and experience.get('status') in ('reported','consistent'):
                    place = experience.get('place') or next((r['place'] for r in experience.get('references', ())), '')
                    archived = archives.note(subject_id,'place',place) if place else ''
                    if archived:
                        note += f'\n历史地点视觉经验（{place}）：' + archived
                if not native:
                    note += '\n本轮有人首次说清眼前地点的名称或纠正旧地名，又有可辨认的实物或布局时，在动作项写“记录地点 地点｜特征｜原话”。地点照抄此人用的地名，原话照抄本轮说地名的整句。特征只取一个以后还能看见的细节；地名及其归属不能当作特征。原话只交代了地名，就从与发言对得上的同场当前帧描述逐字复制一段连续原文，保留字词次序，不拼接。若人已在原话中描述了实物或布局，也可直接从原话中摘录。当下缺少可辨认的细节，仍要接住对方说清的地名，同一处空间后续取得的观察可以补上布局。具体已保存的内容以程序记录为准。'
            current = replace(current, visual_snapshot=observed_environment if valid_image else None,
                              visual_material_note='有时间范围的视觉描述' if valid_description else '没有有效的当前视觉描述',
                              transport_context=(current.transport_context + '\n' + note).strip())
        return current
