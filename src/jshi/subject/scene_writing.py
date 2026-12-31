"""Stage scene events, render them for the next turn, and commit covered batches."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Sequence

from jshi.memory import RecalledFragment
from jshi.models import ModelRequest, ModelResponse, ModelSpeaker, format_unsaid_zone_block
from jshi.recognition import SpeakerCandidate
from jshi.style.zone import InvalidZoneEdit, ZoneBudgetExceeded
from jshi.style import (
    WOOD,
    ZoneBlock,
    boot_instruction_for,
    boot_schema_for,
    is_persona,
    value_narration_chars_for,
    write_instruction_for,
    write_schema_for,
    zone_chars_for,
)

from .domain import Activity

if TYPE_CHECKING:
    from jshi.style import StylePackRegistry
    from .process import AssembledCurrentState


logger = logging.getLogger(__name__)


def _plain_turn_input(text: str) -> str:
    """写入记忆和片场的输入原话，不含入口的 JEV 初判。"""
    return "\n".join(
        line for line in (text or "").splitlines() if not line.startswith(("JEV 初判", "（程序说明）"))
    ).strip()


def _scene_input(text: str, label: str) -> str:
    """Render already attributed numbered utterances without attributing metadata."""
    plain = _plain_turn_input(text)
    lines = plain.splitlines()
    if lines and all(re.match(r"^\d+\. .+?：", line) for line in lines):
        return "\n".join(re.sub(r"^\d+\. ", "", line) for line in lines)
    return f'{label}说：“{plain}”' if plain else ""


def _scene_turn(current, label, restore=None):
    """Persist attributed utterance fields; rendered routing notes are separate."""
    if current.audio_delivery and current.input_items:
        from jshi.core.scene_text import scoped_voice_label
        rows = []
        for item in current.input_items:
            display = item.get('display') or label
            if restore:
                display = restore(display)
            display = scoped_voice_label(display, item.get('actor_id', ''),
                provisional=item.get('source') == 'audio' and item.get('identity_level') == '可能')
            rows.append(f"{display}：{item['text']}")
        return '\n'.join(rows)
    return _scene_input(current.input_text, label)


class SceneWritingMixin:
    """SubjectProcess owns the scene stores, write payloads, reader lock and writer lock."""

    def _maybe_boot(
        self, subject_id: str, current: AssembledCurrentState, activity_id: str
    ) -> None:
        """非木头人格且无片场：跑一次性 boot（写场景）并存入块级片场。

        已有片场不得再 boot：``_persona_ready`` 在已有现场时为真（本轮走
        续写），不能当作 boot 条件，否则会整份覆盖现场。
        """
        pack_id = self.style_packs.get(subject_id)
        registry = getattr(self.style_packs, "registry", None)
        if not is_persona(pack_id, registry=registry):
            return
        if not self.zone_store.empty(subject_id):
            return
        if not self._persona_ready(subject_id, current):
            return
        boot_instruction = boot_instruction_for(pack_id, registry=registry)
        boot_instruction = boot_instruction.replace(
            "{zone_chars}", str(zone_chars_for(pack_id, registry=registry))
        )
        boot_schema = boot_schema_for(pack_id, registry=registry)
        if not boot_instruction or not boot_schema:
            return
        speaker = current.speaker
        model_speaker = None
        if speaker is not None:
            model_speaker = ModelSpeaker(
                object_id=speaker.object_id,
                label=speaker.label,
                aliases=speaker.aliases,
                status=speaker.status,
                reason=speaker.reason,
            )
        from jshi.core.person_names import known_names
        person_names = known_names({code: oid for oid, code in current.object_codes}, self.profiles)
        from jshi.capabilities import bind
        request = bind(ModelRequest(
            person_name_codes=tuple((name, code) for code, name in person_names.items()),
            purpose="subject_activity",
            input_text=current.input_text,
            subject_state=current.subject_state,
            speaker=model_speaker,
            persona_instruction=boot_instruction,
            persona_schema=boot_schema,
            boot=True,
            persona_user_text=self._persona_user_text(current, boot=True),
        ), self)
        pack = (registry or self.style_packs.registry).resolve(pack_id)
        for attempt in (1, 2):
            try:
                self._record_step_input(request, self.cognition, subject_id=subject_id, activity_id=activity_id)
                response = self.cognition.generate(request)
                if self.zone_store.empty(subject_id):
                    self.zone_store.boot(subject_id, value=pack.value_narration, scene=getattr(response, "scene", ()) or (),
                        value_cap=value_narration_chars_for(pack_id, registry=registry),
                        max_chars=zone_chars_for(pack_id, registry=registry))
                self.last_boot = "是"
                return
            except ZoneBudgetExceeded as exc:
                if attempt == 1:
                    request = replace(request, persona_user_text=request.persona_user_text +
                                      f'\n\n【片场字数复核】{exc}请重新整理初始化正文。')
            except Exception:
                logger.exception("boot scene failed")
                break
        self.last_boot = "失败"

    def _zone_append_texts(
        self,
        current: AssembledCurrentState,
        reply_response,
        code_restore: Callable[[str], str] | None = None,
    ) -> tuple[str, ...]:
        """One append order for both writer A references and actual persistence."""
        plan = reply_response.response_plan
        reply_text = plan.verbal_text().strip()
        action_text = plan.embodied_text().strip()
        unsaid_block = format_unsaid_zone_block(plan.unsaid_text())
        parts: list[str] = []
        if reply_text:
            prefix = "我准备说" if current.audio_delivery else "我说"
            parts.append(f"{prefix}：“{reply_text}”")
        if action_text and action_text != "无动作":
            parts.append(action_text)
        reply_block = " ".join(parts).strip()
        restore = code_restore
        if restore is not None:
            reply_block = restore(reply_block)
            unsaid_block = restore(unsaid_block)
        label = current.speaker.label if current.speaker else "对方"
        inbound = (current.input_text or "").strip()
        restore = code_restore
        if restore is not None and inbound:
            inbound = restore(inbound)
        input_block = _scene_turn(current, label, code_restore)
        if current.pending_write_text:
            input_block = current.pending_write_text.split("\n", 1)[-1]
            reply_block = unsaid_block = ""
        return current.pending_write_blocks or tuple(value for value in (input_block, reply_block, unsaid_block) if value)

    def _apply_zone_edit(self, subject_id, reply_response, current, write_result, code_restore=None, *, max_chars=None):
        append_texts = self._zone_append_texts(current, reply_response, code_restore)
        if max_chars is not None or append_texts or getattr(write_result, "zone_edit", ()):
            edits = tuple(getattr(write_result, "zone_edit", ()) or ())
            restore = code_restore
            if restore is not None and edits:
                restored = []
                for op in edits:
                    item = dict(op)
                    if item.get("text"):
                        item["text"] = restore(str(item["text"]))
                    restored.append(item)
                edits = tuple(restored)
            self.zone_store.apply_edit(
                subject_id,
                edits,
                max_chars=max_chars,
                covered_event_ids=current.pending_write_ids,
                append_blocks_with_time=tuple(
                    ZoneBlock(text=item, origin=(
                        "speech_plan" if item.startswith("我准备说") else
                        "delivery_fact" if item.startswith("（播放器") else ""))
                    for item in append_texts
                ),
            )

    def schedule_scene_write(self, subject_id: str) -> None:
        """Interactive text host: coalesced wakeups on an independent writer."""
        with self._write_lock:
            self._scene_subjects.add(subject_id)
            self._scene_wakeup.set()
            if self._scene_thread is None or not self._scene_thread.is_alive():
                self._scene_thread = threading.Thread(target=self._scene_writer, daemon=True,
                                                      name="jshi-scene-writer")
                self._scene_thread.start()

    def _scene_writer(self) -> None:
        while True:
            self._scene_wakeup.wait()
            with self._write_lock:
                subjects = tuple(self._scene_subjects)
                self._scene_subjects.clear()
                self._scene_wakeup.clear()
            for subject_id in subjects:
                self._flush_pending_scene(subject_id)
            with self._write_lock:
                if not self._scene_subjects:
                    self._scene_thread = None
                    return

    def take_deferred_write(self):
        job = self._deferred_write
        self._deferred_write = None
        return job

    def _zone_text_for_turn(self, subject_id: str, now: datetime, *, live: bool, max_tier: int = 3, show_tiers: bool = False, session_id="") -> str:
        """认知读取已提交片场与未整理输入输出；写场只读已提交版本。"""
        with self._write_lock:
            scene = self.zone_store.render(subject_id, now=now, max_tier=max_tier, show_tiers=show_tiers, show_chars=live)
            self._reconcile_pending_scene(subject_id)
            pending = "" if live else self.pending_scene.render(subject_id, session_id=session_id)
            return "\n\n".join(part for part in (scene, pending) if part)

    def _reconcile_pending_scene(self, subject_id: str) -> None:
        ids = self.zone_store.covered_event_ids.get(subject_id, ())
        ids = (*ids, *getattr(self.activity_ledger.current_context_view(subject_id), "covered_event_ids", ()))
        if ids:
            self.pending_scene.complete(ids)
            for event_id in ids:
                self._write_payloads.pop(event_id, None)

    def pending_scene_kind(self, subject_id: str) -> str:
        """Choose when to compact. Each row is already durable and visible to readers."""
        with self._write_lock:
            rows = self.pending_scene.snapshot(subject_id)
            if not rows or sum(len(row['text']) for row in rows) >= 6000:
                return 'priority'  # Avoid accumulating a second 12k writer batch.
            for row in rows:
                if ':understanding:' in row['id']:
                    return 'priority'
                payload = self._write_payloads.get(row['id'])
                if payload:
                    response = payload[3]
                    if ((response.metadata or {}).get('has_previous_correction')
                            or response.memory_ratings.previous_correction or response.watch_updates
                            or response.field_feedback or response.question_update or response.tool_intent
                            or response.tool_handling or response.tool_consumed or response.response_plan.unsaid):
                        return 'priority'
            return 'receipts' if all(row['id'].startswith('played:') for row in rows) else 'ordinary'

    def _flush_pending_scene(self, subject_id: str) -> bool:
        # Drain the snapshot present on entry. New arrivals belong to the next
        # job, so a busy microphone cannot keep this worker running forever.
        target = {row['id'] for row in self.pending_scene.snapshot(subject_id)}
        while target:
            if not self._flush_pending_scene_batch(subject_id, target):
                return False
            remaining = target & {row['id'] for row in self.pending_scene.snapshot(subject_id)}
            if remaining == target:
                return False  # Never spin if a failed/no-op commit kept its rows.
            target = remaining
        return True

    def _flush_pending_scene_batch(self, subject_id: str, eligible_ids=None) -> bool:
        # Only one scene writer, but never hold the reader lock during a model call.
        with self._scene_writer_lock:
            with self._write_lock:
                self._reconcile_pending_scene(subject_id)
                available = tuple(row for row in self.pending_scene.snapshot(subject_id)
                                  if eligible_ids is None or row['id'] in eligible_ids)
                rows, chars = [], 0
                for row in available:
                    cost = sum(map(len, row.get('blocks', (row['text'],))))
                    if rows and chars + cost > 12000:
                        break
                    rows.append(row)
                    chars += cost
                if not rows:
                    return True
                payload = next((self._write_payloads.get(row["id"]) for row in reversed(rows)
                                if row["id"] in self._write_payloads), self._latest_write_payloads.get(subject_id))
                if payload is None:
                    return False  # Restored records stay visible until a new turn supplies a writer.
                sid, activity, current, response, speaker, recalled, restore, pack, registry = payload
                current = replace(current, context_view=self.active_zone.load(subject_id), pending_write_text=self.pending_scene.render_rows(rows),
                                  prompt_level=min(row.get("prompt_level", 1) for row in rows),
                                  pending_write_ids=tuple(row["id"] for row in rows),
                                  pending_write_blocks=tuple(block for row in rows for block in row.get("blocks", (row["text"],))),
                                  pending_write_block_times=tuple(row.get('recorded_at', '')
                                      for row in rows for block in row.get('blocks',(row['text'],))),
                                  pending_through_sequence=max((row.get("sequence", 0) for row in rows), default=0))
            try:
                ids = (iid for row in rows for iid in row.get('input_ids', ()))
                with self.field_writers.writing(subject_id, '慢思考写主任知片场', ids, rows[-1]['text']):
                    wrote = self._commit_zone(sid, activity, current, response, speaker, recalled,
                                              restore, pack, registry)
            except Exception:
                logger.exception("pending scene batch failed; keeping input/output")
                return False
            if wrote:
                with self._write_lock:
                    for event_id in current.pending_write_ids:
                        self._write_payloads.pop(event_id, None)
            return wrote

    def note_scene_delivery(self, subject_id: str, event_id: str, text: str) -> None:
        with self._write_lock:
            self.pending_scene.append(subject_id, event_id, text)

    def note_entry_background(self, subject_id: str, utterance) -> None:
        """Retained entry observations live in scene history, never future new input."""
        if not utterance.input_id:
            return
        with self._write_lock:
            event_id = 'entry:' + utterance.input_id
            covered = (*self.zone_store.covered_event_ids.get(subject_id, ()),
                       *getattr(self.activity_ledger.current_context_view(subject_id), 'covered_event_ids', ()))
            if event_id in covered:
                return
            from datetime import timezone, timedelta
            stamp = utterance.received_at_ms
            recorded = datetime.fromtimestamp(stamp / 1000, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S') if stamp is not None and stamp > 0 else ''
            from jshi.core.scene_text import scoped_voice_label
            label = scoped_voice_label(utterance.speaker.label, utterance.speaker.object_id,
                provisional=utterance.speaker.status == 'provisional')
            text = (f"[记录于{recorded}] " if recorded else "") + f"{label}：{utterance.text}（未触发回应）"
            self.pending_scene.append(subject_id, event_id, text, blocks=(text,), input_ids=(utterance.input_id,), recorded_at=recorded)

    def person_review_scene(self, subject_id: str) -> dict:
        with self._write_lock:
            self._reconcile_pending_scene(subject_id)
            scene = self.zone_store.render(subject_id, now=datetime.now().astimezone())
            if not scene:
                scene = self.active_zone.load(subject_id).context_text or ''
            pending = self.pending_scene.render(subject_id)
            return {'committed_scene': scene[:12000], 'pending_events': pending[:16000],
                    'scene_excerpted': len(scene) > 12000, 'pending_excerpted': len(pending) > 16000}

    def _commit_zone(
        self, subject_id, activity, current, response, speaker, working_recalled,
        code_restore, pack_id, registry,
    ) -> bool:
        started_at = datetime.now().astimezone().isoformat()
        began = time.perf_counter()
        self._record_write_timing(subject_id, activity.id, "write", "started", started_at)
        status = "error"
        try:
            wrote = self._commit_zone_impl(
                subject_id, activity, current, response, speaker, working_recalled,
                code_restore, pack_id, registry,
            )
            status = "succeeded" if wrote else "failed"
            return wrote
        finally:
            self._record_write_timing(subject_id, activity.id, "write", status, started_at,
                finished_at=datetime.now().astimezone().isoformat(),
                total_ms=round((time.perf_counter() - began) * 1000, 3))

    def _record_write_timing(self, subject_id, activity_id, phase, status, started_at, **extra):
        """写场独立实测；挂起时仍能查到开始记录，记录失败不阻断写场。"""
        payload = dict(subject_id=subject_id, activity_id=activity_id,
            phase=phase, status=status, started_at=started_at, **extra)
        from jshi.core.diagnostics import append_diagnostic
        append_diagnostic(self._write_timings_path, payload)

    def _commit_zone_impl(
        self, subject_id, activity, current, response, speaker, working_recalled,
        code_restore, pack_id, registry,
    ) -> bool:
        written = current
        if code_restore is not None:
            written = replace(current, input_text=code_restore(_plain_turn_input(current.input_text or "")))
        # 素材未达到人格初始化门槛时，沿用木头的整份写场；请求和提交共用这次选择。
        persona = is_persona(pack_id, registry=registry) and self._persona_ready(subject_id, written)
        correction = ''
        for attempt in (1, 2):
            try:
                write_result = (self._write_zone(subject_id, activity, written, response, speaker, working_recalled,
                                persona_pack_id=pack_id if persona else None, registry=registry,
                                attempt=attempt, correction=correction)
                                if self.write_zone is not None else response)
            except Exception:
                logger.exception("write_zone attempt %s failed", attempt)
                continue
            self.last_write_response = write_result
            with self._write_lock:
                if persona:
                    try:
                        self._apply_zone_edit(subject_id, response, written, write_result, code_restore,
                                              max_chars=zone_chars_for(pack_id, registry=registry))
                    except InvalidZoneEdit as exc:
                        correction = f'【片场字数复核】{exc}请按原编号重新给出一份完整编辑方案。'
                        logger.info("write_zone attempt %s: %s", attempt, exc)
                        if self.write_zone is None:
                            return False
                        continue
                else:
                    text = getattr(write_result, "rewritten_context", "") or ""
                    if not text.strip():
                        return False
                    if code_restore is not None:
                        text = code_restore(text)
                    self.activity_ledger.save_rewritten_context(
                        subject_id, text, speaker_object_id=speaker.object_id if speaker is not None else None,
                        style_pack_id=WOOD, covered_event_ids=current.pending_write_ids,
                        through_sequence=current.pending_through_sequence)
                self.pending_scene.complete(current.pending_write_ids)
                return True
        self.last_write_response = ModelResponse(model=getattr(self.write_zone, "name", "write_zone"),
            metadata={"skill_fallback":"write_zone_retry_failed"}, rewritten_context="", zone_edit=())
        return False

    def _write_zone(
        self,
        subject_id: str,
        activity: Activity,
        current: AssembledCurrentState,
        response,
        speaker: SpeakerCandidate | None,
        working_recalled: Sequence[RecalledFragment],
        *,
        persona_pack_id: str | None,
        registry: StylePackRegistry | None,
        attempt: int,
        correction: str,
    ) -> ModelResponse:
        """写场调用（②）：木头整份 ``rewritten_context`` / 人格 `edit`。

        与回复调用独立：本轮回复已由调用①交出（``response_plan``），这里只整理现场/片场。
        失败重试一次；仍失败 → 空写场结果（木头沿用上一份 / 人格片场不动），不吞回复。
        """
        model_speaker = None
        if speaker is not None:
            model_speaker = ModelSpeaker(
                object_id=speaker.object_id,
                label=speaker.label,
                aliases=speaker.aliases,
                status=speaker.status,
                reason=speaker.reason,
            )
        reply_text = (
            response.response_plan.verbal_text().strip()
            if response.response_plan is not None
            else ""
        )
        unsaid_text = (
            response.response_plan.unsaid_text()
            if response.response_plan is not None
            else ""
        )
        now = datetime.now().astimezone()
        if persona_pack_id is not None:
            persona_instruction = write_instruction_for(
                persona_pack_id,
                registry=registry,
                zone_chars=zone_chars_for(persona_pack_id, registry=registry),
                has_fixed_intro=bool(self.zone_store.value_narration(subject_id)),
            )
            append_only_ids = None
            if (persona_pack_id == "smith" and not self.zone_store.blocks(subject_id)
                    and not self._memory_lines(current.fragments, now=now)):
                blocks = self._zone_append_texts(current, response)
                append_only_ids = tuple(f"A{i}" for i in range(1, len(blocks) + 1))
                if append_only_ids:
                    persona_instruction += "\n本次只有清单中的新块需要整理，逐个按编号分档或舍弃。"
            persona_schema = write_schema_for(persona_pack_id, registry=registry, append_only_ids=append_only_ids)
            persona_user_text = self._persona_user_text(
                current, boot=False, include_tool=False, now=now, live_zone=True, include_turn=persona_pack_id != "smith"
            )
            if persona_pack_id != "smith":
                plan = response.response_plan
                persona_user_text += "\n\n【你的回应】\n" + json.dumps(
                    {
                        "mode": plan.mode if plan is not None else "wait",
                        "items": [
                            {"channel": item.channel, "text": item.text,
                             "target_ids": [dict(current.object_codes).get(oid, self._object_display(oid)) for oid in item.target_ids]}
                            for item in plan.items
                        ] if plan is not None else [],
                        "unsaid": unsaid_text,
                    }, ensure_ascii=False,
                )
        else:
            persona_instruction = ""
            persona_schema = None
            persona_user_text = self._wood_write_user_text(
                current, reply_text, unsaid_text
            )

        if persona_pack_id == "smith":
            persona_user_text += "\n\n" + self._smith_write_events(current, response)
        elif current.pending_write_text:
            persona_user_text += "\n\n【本次合批整理的输入输出】\n" + current.pending_write_text.split("\n", 1)[-1]
            persona_user_text += "\n只将以上合批时间线作为本次新增事件；其他本轮原话、回应是对照材料，已包含的或此前已提交的内容不再追加。按时间顺序一起整理，计划与实际交付须区分。"
        context = self._model_context(
            subject_id, working_recalled, current.fragments, current.context_view, record_mappings=False
        )
        if reply_text:
            # 木头整份重写需要知道本轮回应（写"我说：…"），并入上下文。
            context = (*context, {"kind": "subject_reply", "text": reply_text})
        if unsaid_text:
            context = (
                *context,
                {
                    "kind": "subject_unsaid",
                    "text": format_unsaid_zone_block(unsaid_text),
                },
            )
        from jshi.capabilities import bind
        request = bind(ModelRequest(
            purpose="write_zone",
            transport_context="" if persona_pack_id == "smith" else current.transport_context,
            input_text=current.input_text,
            subject_state=current.subject_state,
            speaker=model_speaker,
            now=now,
            governing_rules=self._governing_rules(subject_id),
            style_instruction="",
            style_first=False,
            persona_instruction=persona_instruction,
            persona_schema=persona_schema,
            persona_user_text=persona_user_text,
            stimulus=current.stimulus,
            cognition_mode=current.cognition_mode,
            wake_context=current.wake_context,
            context=context,
        ), self)
        if getattr(self, 'voice_dialogue', None) is not None:
            request = self.voice_dialogue.request(request)
        if correction:
            request = replace(request, persona_user_text=request.persona_user_text + "\n\n" + correction)
        from jshi.recognition.face_register import ground_face_names
        request = ground_face_names(self, subject_id, request)
        if attempt == 1 or correction:
            self._record_step_input(request, self.write_zone, subject_id=subject_id, activity_id=activity.id)

        started_at = datetime.now().astimezone().isoformat()
        began = time.perf_counter()
        status = "error"
        self._record_write_timing(subject_id, activity.id, "model", "started", started_at,
            attempt=attempt, model=getattr(self.write_zone, "name", "write_zone"))
        try:
            result = self.write_zone.generate(request)
            if (result.metadata or {}).get("skill_fallback"):
                raise ValueError("写场结果无法解析")
            status = "succeeded"
            return result
        finally:
            self._record_write_timing(subject_id, activity.id, "model", status, started_at,
                attempt=attempt, model=getattr(self.write_zone, "name", "write_zone"),
                finished_at=datetime.now().astimezone().isoformat(),
                total_ms=round((time.perf_counter() - began) * 1000, 3))
