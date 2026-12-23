"""重放用的模型输入。系统提示词按哈希存储；自省可按活动读取能力记录。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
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
        from jshi.core.diagnostics import diagnostic_path
        from jshi.core.data_space import context_for
        source = Path(path)
        self._space = context_for(source)
        self._root = self._space.root if self._space else source.parent.resolve()
        self.path = diagnostic_path(source)
        self._receipts = (source.parent / 'evidence.sqlite3'
                          if source.name == 'step_inputs.jsonl' else None)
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
        visibility=None,
        session_id: str = "",
    ) -> None:
        if purpose not in {"subject_activity", "write_zone", "voice_jev", "voice_jev_entry", "voice_jev_identity", "voice_jev_prepare", "voice_jev_handoff", "voice_person_review", "voice_jev_scene", "voice_jev_reply", "voice_jev_work_review", "voice_preparation", "introspection"}:
            return
        self._save_receipt(subject_id, activity_id, purpose, capability, source_refs,
                           'call', visibility, session_id=session_id)
        if not self.enabled:
            return
        self._prepare(self.path)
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
                **({"session_id": session_id} if session_id else {}),
                **({"capability": capability, "source_refs": list(source_refs)} if capability else {}),
                "user_text": user_text,
                "at": _now(),
            }
        )
        if self.path.stat().st_size > self._limit():
            self._compact()

    @property
    def enabled(self):
        return os.getenv('JSHI_DIAGNOSTICS', 'full').strip().lower() not in ('off', 'no', 'false', '0', 'summary')

    def _prepare(self, path):
        from jshi.core.diagnostics import _checked
        _checked(self._space, path)
        path.parent.mkdir(parents=True, exist_ok=True)

    def _save_receipt(self, subject, activity_id, purpose, capability, refs, kind,
                      visibility=None, *, session_id=""):
        if not self._receipts or not (capability or visibility):
            return
        from jshi.core.evidence import origin, save_capability
        payload = {'kind':kind, 'subject_id':subject, 'activity_id':activity_id, 'purpose':purpose,
                   'source_refs':list(refs), 'at':_now(), 'capability':capability,
                   **origin(self._receipts)}
        if visibility:
            payload['visibility'] = visibility
        if session_id:
            payload['session_id'] = session_id
        self._prepare(self._receipts)
        with closing(sqlite3.connect(self._receipts, timeout=3)) as db, db:
            save_capability(db, payload)

    def _receipt_rows(self, subject, refs):
        from jshi.core.diagnostics import _checked
        if self._receipts:
            _checked(self._space, self._receipts)
        if not self._receipts or not self._receipts.is_file():
            _checked(self._space, self.path)
            return reversed(self._read())
        from jshi.core.evidence import capability_rows
        with closing(sqlite3.connect(self._receipts.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='capability_receipts'").fetchone():
                return capability_rows(db, subject, refs)
        return []

    def confirm_capabilities(self, subject, activity_id, purpose, capability, refs, *, session_id=""):
        if capability:
            with self._lock:
                self._save_receipt(subject, activity_id, purpose, capability, refs, 'capability_receipt',
                                   session_id=session_id)
                if not self.enabled:
                    return
                self._append({'kind':'capability_receipt', 'subject_id':subject, 'activity_id':activity_id,
                              **({'session_id': session_id} if session_id else {}),
                              'purpose':purpose, 'source_refs':list(refs), 'at':_now(), 'capability':capability})
                if self.path.stat().st_size > self._limit():
                    self._compact()

    def capabilities_for(self, subject, refs, *, run_id=None, session_id=None, summary=None):
        """Return model-facing text. Optional summary contains only host-side lookup status."""
        from jshi.core.evidence import resolve_capabilities
        try:
            rows, ambiguous = resolve_capabilities(
                self._root, subject, refs, lambda keys: self._receipt_rows(subject, keys),
                run_id=run_id, session_id=session_id)
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError):
            # A missing or unverifiable original must not supply present-day facts.
            if summary is not None:
                summary.update(status='unavailable', confirmed=0, unconfirmed=0)
            return ''
        # A later assembly (e.g. an interrupted retry) cannot supersede a
        # confirmed return for this same run, session, activity and purpose.
        confirmed = {(r.get('run_id'), r.get('session_id'), r['activity_id'], r['purpose'])
                     for r in rows if r['kind'] == 'capability_receipt'}
        selected = {}
        for row in rows:
            key = row.get('run_id'), row.get('session_id'), row['activity_id'], row['purpose']
            if key in selected or (key in confirmed and row['kind'] != 'capability_receipt'):
                continue
            facts = row['capability']
            stage = {'subject_activity': '主认知', 'voice_jev_entry': '入口判断',
                     'voice_jev_prepare': '回应准备', 'voice_jev_handoff': '快思考交接', 'voice_jev_identity': '人物核对',
                     'voice_jev_reply': '快答', 'voice_jev_work_review': '续办交付核对', 'voice_jev_scene': '交往写场'}.get(row['purpose'], '快思考')
            status = '模型已返回' if row['kind'] == 'capability_receipt' else '请求已组装，返回未确认'
            try:
                moment = datetime.fromisoformat(row['at']).astimezone().strftime('%Y-%m-%d %H:%M')
            except (TypeError, KeyError, ValueError, OverflowError):
                continue
            selected[key] = (f'{moment} {stage}（{status}）：' +
                             '；'.join(f'{k}：{v}' for k, v in facts.items()))
            if len(selected) == 3:
                break
        if summary is not None:
            returned = len(confirmed.intersection(selected))
            outcome = ('partial' if selected else 'ambiguous') if ambiguous else ('matched' if selected else 'missing')
            summary.update(status=outcome, confirmed=returned, unconfirmed=len(selected) - returned)
        return '\n'.join(reversed(selected.values()))

    def _append(self, payload: dict) -> None:
        from jshi.core.evidence import origin
        self._prepare(self.path)
        payload = {**payload, **origin(self.path)}
        if self._space:
            payload.update(code_version=self._space.code_version, config_version=self._space.config_version)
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
        self._prepare(self.path)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            temporary.write_text(''.join((*needed.values(), *reversed(retained))), encoding='utf-8')
            self._prepare(self.path)
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
