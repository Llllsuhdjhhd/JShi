from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from time import time
from uuid import uuid4
import re


_CLOSERS = "”’」』）)》〉】]\"'"
_PAIRS = dict(zip('“‘「『（(《〈【[', '”’」』）)》〉】]', strict=True))
_END = re.compile(rf'(?:[。！？!?][。！？!?…]*|\.(?=\s)|\n+)[{re.escape(_CLOSERS)}]*')
_ABBREVIATION = re.compile(r'(?:\b(?:[A-Za-z]|Dr|Mr|Mrs|Ms|Prof|Sr|Jr|vs|e\.g|i\.e)|(?:^|\n)\s*\d+)\.$', re.I)
_PAUSES = "，,；;：:、 "
_MAX_SEGMENT = 180


def _bounded(part: str) -> list[str]:
    chunks = []
    while len(part) > _MAX_SEGMENT:
        cut = max(part.rfind(mark, 0, _MAX_SEGMENT) for mark in _PAUSES)
        cut = cut + 1 if cut > 0 else _MAX_SEGMENT
        while cut < len(part) and part[cut] in _PAUSES + "。！？!?…" + _CLOSERS:
            cut += 1
        chunks.append(part[:cut])
        part = part[cut:]
    return [*chunks, part]


def sentence_ends(text: str):
    """Shared by the incremental reader and the final TTS segmenter."""
    closing = []
    scanned = 0
    for match in _END.finditer(text):
        end = match.end()
        for pos in range(scanned, end):
            char = text[pos]
            if closing and closing[-1] == char:
                closing.pop()
            elif char in _PAIRS:
                closing.append(_PAIRS[char])
            elif char == '"':
                closing.append(char)
        scanned = end
        if closing:
            continue
        if text[match.start()] == '.' and _ABBREVIATION.search(text[:end]):
            continue
        if text[match.start()] == '\n' and text[:match.start()].rstrip().endswith(tuple(_PAUSES)):
            continue
        yield end


def sentences(text: str, *, continuation=False) -> tuple[str, ...]:
    """Keep sentence order, quotes and punctuation; bound long TTS requests."""
    text = text.rstrip() if continuation else text.strip()
    merged: list[str] = []
    start = 0
    for end in (*sentence_ends(text), len(text)):
        part = text[start:end]
        if not part or (not merged and continuation and part.isspace()):
            continue
        start = end
        if merged and not re.search(r"\w", part):
            merged[-1] += part
        elif part.strip('。！？!?\n'):
            merged.append(part)
    return tuple(chunk for part in merged for chunk in _bounded(part) if chunk.strip())


@dataclass
class Delivery:
    reply_id: str
    object_id: str
    texts: tuple[str, ...]
    state: str = "queued"
    completed: set[int] = field(default_factory=set)
    current: int | None = None
    generated: bool = False
    reason: str = ""
    targets: tuple[tuple[str, ...], ...] = ()
    segment_matters: tuple[tuple[str, ...], ...] = ()
    started_at_ms: float | None = None
    reviewed_pause: bool = False
    recipient_pending: bool = False

    def segment_targets(self) -> tuple[str, ...]:
        segment = self.current if self.current is not None else len(self.completed)
        if segment >= len(self.texts):
            return ()
        return self.targets[segment] if self.targets else (self.object_id,)

    def receipt(self) -> dict:
        """Keep per-segment text private to receipt processing, outside prompt snapshots."""
        return dict(self.snapshot(), segment_texts=self.texts, current=self.current,
                    recipient_pending=self.recipient_pending)

    def snapshot(self) -> dict:
        return {"reply_id": self.reply_id, "object_id": self.object_id,
                "state": self.state, "completed": sorted(self.completed),
                "played_text": "".join(t for i, t in enumerate(self.texts) if i in self.completed),
                "partial_text": self.texts[self.current] if self.current is not None and self.current not in self.completed else "",
                "pending_text": "".join(t for i, t in enumerate(self.texts) if i not in self.completed and i != self.current),
                "reason": self.reason, "targets": [list(t) for t in self.targets],
                "segment_matters": [list(m) for m in self.segment_matters]}


class DeliveryTracker:
    """Only player acknowledgements can mark text as played."""
    def __init__(self) -> None:
        self.lock = RLock()
        self.current: Delivery | None = None
        self.previous: dict | None = None

    def begin(self, text: str, object_id: str, *, items=None) -> Delivery:
        with self.lock:
            if self.current:
                self.previous = self.current.snapshot()
            self.current = Delivery(uuid4().hex, object_id, sentences(text))
            if items is not None:
                texts, targets, matters = [], [], []
                for item in items:
                    item_matters = tuple(getattr(item, "matter_ids", ()) or ())
                    for segment in sentences(item.text):
                        texts.append(segment)
                        targets.append(item.target_ids)
                        matters.append(item_matters)
                self.current.texts = tuple(texts)
                self.current.targets = tuple(targets)
                self.current.segment_matters = tuple(matters)
            return self.current

    def accepts(self, reply_id: str) -> bool:
        with self.lock:
            return bool(self.current and self.current.reply_id == reply_id and self.current.state not in {"stopped", "failed", "completed"})

    def pause(self, *, reviewed=False) -> bool:
        with self.lock:
            if not self.current or not self.accepts(self.current.reply_id):
                return False
            # Listening may have paused before the content of the speech was known.
            self.current.reviewed_pause |= reviewed
            if self.current.state == "paused":
                return False
            self.current.state = "paused"
            return True

    def resume(self, *, automatic=False) -> bool:
        with self.lock:
            if not self.current or self.current.state != "paused":
                return False
            if automatic and self.current.reviewed_pause:
                return False
            self.current.reviewed_pause = False
            self.current.state = "playing"
            return True

    def stop(self, reason: str = "interrupted") -> str:
        with self.lock:
            if not self.current:
                return ""
            if self.current.state not in {"completed", "stopped", "failed"}:
                self.current.state = "stopped"
                self.current.reason = reason
            return self.current.reply_id

    def acknowledge(self, reply_id: str, segment: int, phase: str) -> bool:
        with self.lock:
            if not self.accepts(reply_id) or not 0 <= segment < len(self.current.texts):
                return False
            d = self.current
            if phase == "started":
                if d.started_at_ms is None:
                    d.started_at_ms = time() * 1000
                d.current = segment
                if d.state != "paused":
                    d.state = "playing"
            elif phase == "completed":
                if segment != len(d.completed):
                    return False  # acknowledgements must be ordered, not arbitrary
                d.completed.add(segment)
                d.current = None
                if len(d.completed) == len(d.texts) and d.generated:
                    d.state = "completed"
            else:
                return False
            return True

    def generated(self, reply_id: str) -> None:
        with self.lock:
            if self.accepts(reply_id):
                self.current.generated = True
                if len(self.current.completed) == len(self.current.texts):
                    self.current.state = "completed"

    def fail(self, reply_id: str, reason: str) -> None:
        with self.lock:
            if self.accepts(reply_id):
                self.current.state = "failed"
                self.current.reason = reason

    def snapshot(self) -> dict:
        with self.lock:
            return self.current.snapshot() if self.current else {}

    def context_note(self) -> str:
        import json
        with self.lock:
            snapshots = [v for v in (self.previous, self.snapshot()) if v]
        if not snapshots:
            return ""
        return ("【实际语音交付】以播放器反馈为准；partial_text 只表示该句部分播放，"
                "不代表整句已听到；pending_text 尚未播放。先前场中准备说的内容不等于已说完。\n"
                + json.dumps(snapshots, ensure_ascii=False))
