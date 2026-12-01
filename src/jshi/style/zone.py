"""人格块级片场：按 subject_id 存「价值叙述 + 一组有序块」，落盘 JSON。

- 价值叙述（value）：boot 时单独生成，有独立字数上限（魔法数），作为片场开头 B1，
  不参与场景块的增删改，也不被预算裁掉。
- 场景块（blocks）：由模型的 edit（增删改）驱动，保留最有价值的；程序只忠实应用模型
  给出的 del/mod，不做「删开头」这类机械裁剪。
- 块号在每次渲染时按当前位置重排（B1..Bn）；模型只引用「当前这一份编号」。
- **每个块带时间（`at`）**：片场是不断重写的，写的时候都是「当下」；若不留时间，
  后接的块与先前的块就分不出先后，模型会拿隔日的旧结论当刚发生的事。渲染时按
  「相对现在」显示（`B3[3小时前] 我说：…`），精确时间仍存在这里。

模型决定如何编辑；调用方指定正文预算时，在写盘前校验整份结果。

例外：`mod` 若把原块的具体事实（标题、数字、名字、引文、链接）大多压掉，或声称已删的
内容仍在（「都取到了」「链接还在」），按 `del` 处理。片场高于回忆，空话留在片场里，
下一轮会信它而不再去找原文；整块删掉，下一轮才会回忆或重取。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from dataclasses import replace as _replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from jshi.models.prompt import relative_time_label

_LEADING_BLOCK_ID = re.compile(r"^B\d+\s+")
_LEADING_BLOCK_TIME = re.compile(r"^\[[^\]]{1,24}\]\s*")
_LEADING_BLOCK_REF = re.compile(r"^(?:B\d+)?(?:\[[^\]]{1,24}\])?\s*")

logger = logging.getLogger(__name__)

class InvalidZoneEdit(ValueError):
    """The proposed edits cannot be applied to this frozen scene."""


class ZoneBudgetExceeded(InvalidZoneEdit):
    def __init__(self, actual: int, limit: int):
        self.actual = actual
        self.limit = limit
        super().__init__(f'计算后的片场正文共{actual}字，上限{limit}字，还需减少{actual-limit}字。')


def check_zone_budget(value, blocks, limit):
    if limit is not None:
        size = len(value) + sum(len(block.text) for block in blocks)
        if size > limit:
            raise ZoneBudgetExceeded(size, limit)


_FACT_PATTERNS = (
    re.compile(r"https?://\S+"),
    re.compile(r"[A-Za-z][A-Za-z0-9&.'+-]+"),
    re.compile(r"\d+(?:[.:：/-]\d+)*%?"),
    re.compile(r"[《「『]([^》」』]{2,60})[》」』]"),
)
_INNER_QUOTE = re.compile(r"“([^“”]{2,60})”")
_POSSESSION_CLAIM = re.compile(
    r"都取到|全都取到|已经取到|都拿到|一条不差|一个不差|一字不差|都在|全在|还在|都记着|都记下"
    r"|详见|见上文|如上|已列出|都列过|齐全|原样保存"
)
MOD_FACT_MIN = 3
MOD_KEEP_RATIO = 0.25


def block_facts(text: str) -> set[str]:
    """块里可核对的具体事实：链接、外文词、数字、书名号与引号里的短引文。"""
    body = str(text or "")
    facts: set[str] = set()
    for pattern in _FACT_PATTERNS:
        for match in pattern.finditer(body):
            value = (match.group(1) if match.groups() else match.group(0)).strip()
            if value:
                facts.add(value.lower())
    # 「我说：“……”」这层外引号包的是整段话，不是引文；只取里面较短的引号。
    for match in _INNER_QUOTE.finditer(body):
        start = match.start()
        if start <= 16 and match.end() >= len(body.rstrip()) - 16:
            continue
        facts.add(match.group(1).strip().lower())
    return facts


def hollow_mod(old: str, new: str) -> bool:
    """mod 是否把原块压成了空话：事实大多丢了，或已丢事实却声称仍在。"""
    facts = block_facts(old)
    if len(facts) < MOD_FACT_MIN:
        return False
    lowered = str(new or "").lower()
    kept = sum(1 for fact in facts if fact in lowered)
    ratio = kept / len(facts)
    if ratio < MOD_KEEP_RATIO:
        return True
    claim = _POSSESSION_CLAIM.search(str(new or ""))
    return bool(claim and ratio < 1 and claim.group(0) not in str(old or ""))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ZoneBlock:
    """片场里的一个块：正文 + 这个块是什么时候写下的。"""

    text: str
    at: datetime | None = None
    origin: str = ""
    tier: int = 1

    def label(self, *, now: datetime | None = None) -> str:
        """提示词里显示的相对时间标签（无时间则空）。"""
        return relative_time_label(self.at, now=now) if self.at else ""


def delivery_origin(text: str) -> str:
    # These prefixes are emitted by the program, including before provenance
    # was persisted. Ordinary input blocks start with their speaker's label.
    return "speech_plan" if text.startswith("我准备说") else "delivery_fact" if text.startswith("（播放器") else ""


def coerce_block(raw: object) -> ZoneBlock:
    """把落盘/调用方给的东西统一成 ``ZoneBlock``（兼容旧的裸字符串）。"""
    if isinstance(raw, ZoneBlock):
        return raw
    if isinstance(raw, Mapping):
        text = str(raw.get("text") or "").strip()
        stamp = raw.get("at") or raw.get("at_iso") or ""
        return ZoneBlock(text=text, at=_parse_at(stamp), origin=str(raw.get("origin") or delivery_origin(text)), tier=valid_tier(raw.get("tier")) or 1)
    text = str(raw or "").strip()
    return ZoneBlock(text=text, at=None, origin=delivery_origin(text))


def valid_tier(value):
    return value if type(value) is int and value in (1, 2, 3) else None


def _parse_at(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _clean_block_text(raw: object) -> str:
    """去掉模型误写在正文开头的块号（如「B5 lux说」）与渲染用的时间方括号。"""
    text = str(raw or "").strip()
    text = _LEADING_BLOCK_ID.sub("", text)
    text = _LEADING_BLOCK_TIME.sub("", text)
    return text.strip()


def _block_index(raw: object) -> int | None:
    """把 ``B2`` / ``b2`` / ``2`` 解析成 0-based 下标；解析不了返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    body = text[1:] if text[0].lower() == "b" else text
    try:
        n = int(body)
    except ValueError:
        return None
    return n - 1


class ZoneStore:
    """块级片场存储（内存 + 可选 JSON 落盘）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.covered_event_ids: dict[str, tuple[str, ...]] = {}
        self._zones: dict[str, tuple[str, tuple[ZoneBlock, ...]]] = {}
        # 最近一次 apply_edit 里被改判为 del 的 mod：(块号, 原文, 模型给的改写)。
        self.last_hollow_mods: tuple[tuple[str, str, str], ...] = ()
        if self.path is not None and self.path.is_file():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, value in data.items():
                    if not isinstance(value, dict):
                        continue
                    narration = str(value.get("value", "") or "")
                    blocks = tuple(
                        block
                        for block in (coerce_block(item) for item in (value.get("blocks") or ()))
                        if block.text
                    )
                    self._zones[str(key)] = (narration, blocks)
                    self.covered_event_ids[str(key)] = tuple(value.get("covered_event_ids") or ())

    def _state(self, subject_id: str) -> tuple[str, tuple[ZoneBlock, ...]]:
        return self._zones.get(subject_id, ("", ()))

    def blocks(self, subject_id: str) -> tuple[ZoneBlock, ...]:
        """场景块（不含价值叙述），含各自的写入时间。"""
        return self._state(subject_id)[1]

    def get(self, subject_id: str) -> tuple[str, ...]:
        """只返回场景块正文（不含价值叙述、不含时间标签）。"""
        return tuple(block.text for block in self._state(subject_id)[1])

    def value_narration(self, subject_id: str) -> str:
        return self._state(subject_id)[0]

    def empty(self, subject_id: str) -> bool:
        value, blocks = self._state(subject_id)
        return not value and not blocks

    def body_chars(self, subject_id: str) -> int:
        """价值叙述 + 各场景块正文，不含 B 编号、不含时间标签。与提示词「片场总长」同一口径。"""
        value, blocks = self._state(subject_id)
        return len(value) + sum(len(block.text) for block in blocks)

    def _block_offset(self, subject_id: str) -> int:
        """渲染时价值叙述占 B1，场景块从 B2 起 → 场景块下标偏移 1。"""
        return 1 if self.value_narration(subject_id) else 0

    def save(
        self,
        subject_id: str,
        blocks: Iterable[object],
        *,
        at: datetime | None = None,
        keep_time: bool = True,
        covered_event_ids: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        """整份保存场景块。

        传进来的可以是 ``ZoneBlock``、``{"text","at"}`` 或裸字符串。裸字符串在
        ``keep_time=False`` 时按 ``at``（缺省现在）打时间戳；``keep_time=True`` 时
        保留原有块的时间（按正文原样匹配）。
        """
        value = self.value_narration(subject_id)
        previous = {block.text: block.at for block in self._state(subject_id)[1]}
        stamp = at or _utc_now()
        cleaned: list[ZoneBlock] = []
        for raw in blocks:
            block = coerce_block(raw)
            if not block.text:
                continue
            if block.at is None:
                if keep_time and block.text in previous:
                    block = _replace(block, at=previous[block.text])
                else:
                    block = _replace(block, at=stamp)
            cleaned.append(block)
        old = self._zones.get(subject_id)
        old_ids = self.covered_event_ids.get(subject_id, ())
        self._zones[subject_id] = (value, tuple(cleaned))
        if covered_event_ids is not None:
            self.covered_event_ids[subject_id] = covered_event_ids
        try:
            self._flush()
        except Exception:
            if old is None:
                self._zones.pop(subject_id, None)
            else:
                self._zones[subject_id] = old
            self.covered_event_ids[subject_id] = old_ids
            raise
        return tuple(block.text for block in cleaned)

    def boot(
        self,
        subject_id: str,
        value: str = "",
        scene: Iterable[object] = (),
        *,
        value_cap: int = 0,
        replace: bool = False,
        max_chars: int | None = None,
    ) -> tuple[str, ...]:
        """一次性写场景：设价值叙述（按 value_cap 裁）+ 场景块。

        已有片场默认不覆盖（``replace=False``），避免续写轮误把现场整份抹掉。
        超出给定预算则拒绝本次初始化。
        """
        if not replace and not self.empty(subject_id):
            return self.get(subject_id)
        narration = (value or "").strip()
        if value_cap and len(narration) > value_cap:
            narration = narration[:value_cap]
        stamp = _utc_now()
        blocks = tuple(
            _replace(block, at=block.at or stamp)
            for block in (coerce_block(item) for item in scene)
            if block.text
        )
        check_zone_budget(narration, blocks, max_chars)
        self._zones[subject_id] = (narration, blocks)
        self._flush()
        return tuple(block.text for block in blocks)

    def render(self, subject_id: str, *, now: datetime | None = None, max_tier: int = 3, show_tiers: bool = False, show_chars: bool = False) -> str:
        """渲染片场：``B{n}[时间] 正文``。时间缺失的块不显示方括号。"""
        value, blocks = self._state(subject_id)
        rows: list[str] = []
        n = 0
        if value:
            n += 1
            size = f"[{len(value)}字]" if show_chars else ""
            rows.append(f"B{n}{size}  {value}")
        for block in blocks:
            n += 1
            if block.tier > (valid_tier(max_tier) or 3):
                continue
            label = block.label(now=now)
            stamp = f"[{label}]" if label else ""
            tier = f"[档位{block.tier}]" if show_tiers else ""
            size = f"[{len(block.text)}字]" if show_chars else ""
            rows.append(f"B{n}{stamp}{tier}{size}  {block.text}")
        return "\n".join(rows)

    def apply_edit(
        self,
        subject_id: str,
        edits: Sequence[Mapping[str, object]],
        *,
        append_text: str = "",
        append_blocks: Sequence[str] = (),
        append_blocks_with_time: Sequence[ZoneBlock] = (),
        covered_event_ids: tuple[str, ...] | None = None,
        max_chars: int | None = None,
    ) -> tuple[str, ...]:
        """按原始编号一次性应用模型给出的增/删/改，再追加程序块；不自动删开头。

        顺序：del/mod 已有块 → 模型 add → append_blocks → append_text。
        ``add`` 只应用 ``text``，忽略 ``id``。
        时间：`mod` **保留原块时间**（内容改了，但「什么时候知道的」不该刷新）；
        `add` 与程序追加的块用当前时间。
        压成空话的 `mod`（见 ``hollow_mod``）改判为 `del`，记在 ``last_hollow_mods``。
        """
        current = list(self.blocks(subject_id))
        offset = self._block_offset(subject_id)
        del_indices: set[int] = set()
        mods: dict[int, str] = {}
        tiers: dict[int, int] = {}
        append_tiers: dict[int, int] = {}
        append_deleted: set[int] = set()
        add_blocks: list[ZoneBlock] = []
        hollow: list[tuple[str, str, str]] = []
        for edit in edits or ():
            if not isinstance(edit, Mapping):
                continue
            op = str(edit.get("op") or "").strip()
            tier = valid_tier(edit.get("tier"))
            ref = str(edit.get("id") or "").strip()
            if op == "del" and ("," in ref or "-" in ref):
                # A grouped deletion is atomic. Never act on a partially understood range.
                for span in ref.split(","):
                    match = re.fullmatch(r"([AB])([1-9]\d*)(?:-([AB])([1-9]\d*))?", span.strip())
                    if not match:
                        raise InvalidZoneEdit(f"无法解析整块删除编号：{ref}。")
                    kind, start, end_kind, end = match.groups()
                    first, last = int(start), int(end or start)
                    count = (offset + len(current) if kind == "B" else
                             len(append_blocks_with_time) + len(append_blocks) + bool(append_text.strip()))
                    minimum = offset + 1 if kind == "B" else 1
                    if end_kind not in (None, kind) or not minimum <= first <= last <= count:
                        raise InvalidZoneEdit(f"整块删除编号{span}无效。本批可编辑{kind}编号为{minimum}至{count}。")
                    if kind == "B":
                        del_indices.update(range(first - offset - 1, last - offset))
                    else:
                        append_deleted.update(range(first - 1, last))
                continue
            if ref.startswith("A"):
                if op == "del" and ref[1:].isdigit():
                    append_deleted.add(int(ref[1:]) - 1)
                if op == "tier" and ref[1:].isdigit() and tier is not None:
                    append_tiers[int(ref[1:]) - 1] = tier
                continue
            if op == "add":
                text = _clean_block_text(edit.get("text"))
                if text:
                    add_blocks.append(ZoneBlock(text=text, tier=tier or 1))
                continue
            index = _block_index(edit.get("id"))
            if index is None:
                continue
            scene_index = index - offset
            if scene_index < 0 or scene_index >= len(current):
                continue  # 引用价值叙述(B1)或不存在块 → 忽略
            if op in {"tier", "mod"} and tier is not None:
                tiers[scene_index] = tier
            if op == "del":
                del_indices.add(scene_index)
            elif op == "mod":
                if current[scene_index].origin in {"speech_plan", "delivery_fact"}:
                    continue  # Only player events establish or change delivery facts.
                text = _clean_block_text(edit.get("text"))
                if not text:
                    continue
                if hollow_mod(current[scene_index].text, text):
                    del_indices.add(scene_index)
                    hollow.append((f"B{index + 1}", current[scene_index].text, text))
                    continue
                mods[scene_index] = text
        self.last_hollow_mods = tuple(hollow)
        for block_id, _old, new in hollow:
            logger.warning("片场 %s 的 mod 丢了原块大部分事实，改为整块删除：%s", block_id, new[:80])
        stamp = _utc_now()
        result: list[ZoneBlock] = []
        for i, block in enumerate(current):
            if i in del_indices:
                continue
            if i in mods:
                result.append(_replace(block, text=mods[i], at=block.at or stamp, tier=tiers.get(i, block.tier)))
            else:
                result.append(_replace(block, tier=tiers.get(i, block.tier)))
        result.extend(_replace(block, at=stamp) for block in add_blocks)
        result.extend(_replace(block, tier=append_tiers.get(i, block.tier)) for i, block in enumerate(append_blocks_with_time or ()) if i not in append_deleted)
        extra = [*(append_blocks or ()), append_text]
        for i, text in enumerate(extra, start=len(append_blocks_with_time or ())):
            cleaned = str(text or "").strip()
            if cleaned and i not in append_deleted:
                result.append(ZoneBlock(text=cleaned, at=stamp, tier=append_tiers.get(i, 1)))
        check_zone_budget(self.value_narration(subject_id), result, max_chars)
        return self.save(subject_id, result, keep_time=False, covered_event_ids=covered_event_ids)

    def _flush(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            key: {
                "value": value,
                "covered_event_ids": self.covered_event_ids.get(key, ()),
                "blocks": [
                    {"text": block.text, "at": block.at.isoformat() if block.at else "", "origin": block.origin, "tier": block.tier}
                    for block in blocks
                ],
            }
            for key, (value, blocks) in self._zones.items()
        }
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.path)
