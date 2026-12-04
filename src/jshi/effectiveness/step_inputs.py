"""重放用的模型输入。系统提示词按哈希存储；自省可按活动读取能力记录。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from jshi.core.params import step_inputs_max_bytes


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class StepInputStore:
    """含完整对话，不外传。超出上限后按调用时间删最旧的一行。"""

    def __init__(self, path: Path | str, *, max_bytes: int | None = None) -> None:
        self.path = Path(path)
        self._max_bytes = max_bytes
        self._lock = RLock()

    def _limit(self) -> int:
        if self._max_bytes is not None:
            return self._max_bytes
        return step_inputs_max_bytes()

    def append_call(
        self,
        **kwargs,
    ) -> None:
        # JEV, cognition and background writing may record concurrently.
        with self._lock:
            self._append_call(**kwargs)

    def _append_call(
        self,
        *,
        subject_id: str,
        activity_id: str,
        purpose: str,
        model: str,
        system_text: str,
        user_text: str,
        capability: dict | None = None,
        source_refs=(),
    ) -> None:
        if purpose not in {"subject_activity", "write_zone", "voice_jev", "voice_jev_entry", "voice_jev_identity", "voice_jev_prepare", "voice_jev_handoff", "voice_person_review", "voice_jev_scene", "voice_jev_reply", "voice_jev_work_review", "voice_preparation", "introspection"}:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        digest = _hash(system_text)
        existing = self._read()
        if not any(
            row.get("kind") == "prompt" and row.get("hash") == digest for row in existing
        ):
            self._append(
                {"kind": "prompt", "hash": digest, "text": system_text}
            )
        self._append(
            {
                "kind": "call",
                "subject_id": subject_id,
                "activity_id": activity_id,
                "purpose": purpose,
                "model": model,
                "system_hash": digest,
                **({"capability": capability, "source_refs": list(source_refs)} if capability else {}),
                "user_text": user_text,
                "at": _now(),
            }
        )
        if self.path.stat().st_size > self._limit():
            self._compact()

    def confirm_capabilities(self, subject, activity_id, purpose, capability, refs):
        if capability:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._append({'kind':'capability_receipt', 'subject_id':subject, 'activity_id':activity_id,
                              'purpose':purpose, 'source_refs':list(refs), 'at':_now(), 'capability':capability})
                if self.path.stat().st_size > self._limit():
                    self._compact()

    def capabilities_for(self, subject, refs):
        wanted = {ref for ref in refs if ref}
        if not wanted:
            return ''
        selected = {}
        for row in reversed(self._read()):
            if row.get('subject_id') != subject or not row.get('capability'):
                continue
            if row.get('activity_id') not in wanted and not wanted.intersection(row.get('source_refs', ())):
                continue
            key = row['activity_id'], row['purpose']
            if key in selected:
                continue
            facts = row['capability']
            stage = {'subject_activity': '主认知', 'voice_jev_entry': '入口判断',
                     'voice_jev_prepare': '回应准备', 'voice_jev_handoff': '快思考交接', 'voice_jev_identity': '人物核对',
                     'voice_jev_reply': '快答', 'voice_jev_work_review': '续办交付核对', 'voice_jev_scene': '交往写场'}.get(row['purpose'], '快思考')
            status = '模型已返回' if row['kind'] == 'capability_receipt' else '请求已组装，返回未确认'
            moment = datetime.fromisoformat(row['at']).astimezone().strftime('%Y-%m-%d %H:%M')
            selected[key] = (f'{moment} {stage}（{status}）：' +
                             '；'.join(f'{k}：{v}' for k, v in facts.items()))
            if len(selected) == 3:
                break
        return '\n'.join(reversed(selected.values()))

    def _append(self, payload: dict) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _read(self) -> list[dict]:
        with self._lock:
            return self._read_unlocked()

    def _read_unlocked(self) -> list[dict]:
        if not self.path.exists():
            return []
        rows: list[dict] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows

    def _compact(self) -> None:
        rows = self._read()
        prompts = {r['hash']: r for r in rows if r.get('kind') == 'prompt'}
        remaining = self._limit() // 2
        needed = {}
        retained = []

        def line(row):
            return json.dumps(row, ensure_ascii=False) + "\n"

        for row in reversed(rows):
            if row.get('kind') not in {'call', 'capability_receipt'}:
                continue
            body = line(row)
            digest = row.get('system_hash')
            prompt = line(prompts[digest]) if digest in prompts and digest not in needed else ''
            cost = len(body.encode()) + len(prompt.encode())
            if cost > remaining:
                break
            retained.append(body)
            if prompt:
                needed[digest] = prompt
            remaining -= cost
        temporary = self.path.with_suffix('.compact.tmp')
        temporary.write_text(''.join((*needed.values(), *reversed(retained))), encoding='utf-8')
        temporary.replace(self.path)
