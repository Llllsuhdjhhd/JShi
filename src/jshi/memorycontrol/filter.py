"""Three-tier low-value / invalid information filter for episodic memory.

Tier 1 (deterministic rules): blocks unambiguous program shells, sensor
boilerplate, pure single-word phatic fillers, and optional mic/system debug
phrases—never dropping anything containing names, dates/times, places,
numbers, commitments, preferences, or emotional cues.

Tier 2 (session-level A/B/C grading): grades a whole session batch rather than
isolated sentences. Only Tier C (entire session is pure filler/debug) is
withheld from long-term memory while staying intact in the raw activity ledger.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Callable, Sequence


_PROTECTED_SIGNAL = re.compile(
    r"(?:"
    r"\d+"  # numbers, times, dates, prices
    r"|今天|明天|后天|昨天|前天|下周|上周|周一|周二|周三|周四|周五|周六|周日|星期|点钟|分钟|小时"
    r"|喜欢|讨厌|爱吃|不吃|习惯|偏好|决定|打算|计划|约定|记得|提醒|别忘|答应|要买|需要"
    r"|开心|高兴|难过|生气|焦虑|累|烦|紧张|害怕|崩溃|抑郁|委屈|舒服|头疼|发烧|生病"
    r"|家里|客厅|书房|卧室|厨房|公司|办公室|学校|医院|机场|车站|老家"
    r")"
)

_PHATIC_FILLERS = frozenset(
    {
        "嗯",
        "嗯嗯",
        "啊",
        "啊啊",
        "哦",
        "哦哦",
        "噢",
        "呃",
        "额",
        "喂",
        "喂喂",
        "哈喽",
        "你好",
        "您好",
        "在吗",
        "在不在",
        "在呢",
        "好的",
        "好",
        "行",
        "行吧",
        "可以",
        "没事",
        "没事了",
        "知道了",
        "明白了",
        "谢谢",
        "拜拜",
        "再见",
        "ok",
        "hi",
        "hello",
    }
)

_DEBUG_CHATTER = re.compile(
    r"^(?:"
    r"(?:喂+[\s，,]*)?(?:能)?听(?:得)?见吗"
    r"|听(?:得)?清吗"
    r"|测试(?:一下)?(?:麦克风|麦|声音|语音|视觉|摄像头)?"
    r"|试一下(?:麦克风|麦|声音)?"
    r"|(?:你)?刚才卡了(?:吗)?"
    r"|声音(?:归属|识别)?对吗"
    r"|能看到我吗"
    r")$"
)

_EMPTY_SUBJECT_SHELL = re.compile(
    r"^(?:保持安静(?:，不插话)?|暂不插话|先不打扰|不插话|继续观察|等待对方说完|无动作)$"
)


def _strip_speaker_and_punct(text: str) -> str:
    body = (text or "").strip()
    if "：" in body:
        prefix, _, rest = body.partition("：")
        if 0 < len(prefix) <= 32 and "\n" not in prefix:
            body = rest.strip()
    elif ":" in body:
        prefix, _, rest = body.partition(":")
        if 0 < len(prefix) <= 32 and "\n" not in prefix:
            body = rest.strip()
    return body.strip(" 。，！？!?.,~～…·\"'“”‘’()（）[]【】")


def has_protected_signal(text: str) -> bool:
    """Any concrete fact, time, place, commitment, preference, or emotion is protected."""
    if not text:
        return False
    return bool(_PROTECTED_SIGNAL.search(text))


def is_phatic_filler(text: str) -> bool:
    cleaned = _strip_speaker_and_punct(text).lower()
    if not cleaned:
        return True
    if cleaned in _PHATIC_FILLERS:
        return True
    return len(cleaned) <= 2 and not has_protected_signal(cleaned)


def is_debug_chatter(text: str) -> bool:
    cleaned = _strip_speaker_and_punct(text)
    if not cleaned or has_protected_signal(cleaned):
        return False
    return bool(_DEBUG_CHATTER.fullmatch(cleaned))


def is_empty_subject_shell(text: str) -> bool:
    cleaned = _strip_speaker_and_punct(text)
    if not cleaned:
        return True
    return bool(_EMPTY_SUBJECT_SHELL.fullmatch(cleaned))


def is_trivial_exchange(
    user_text: str,
    reply_text: str = "",
    *,
    filter_debug: bool | None = None,
) -> bool:
    """Return True when a single exchange carries no durable human memory signal."""
    if filter_debug is None:
        filter_debug = os.getenv("JSHI_MEMORY_FILTER_DEBUG", "1").strip() != "0"
    u = (user_text or "").strip()
    r = (reply_text or "").strip()
    if has_protected_signal(u) or has_protected_signal(r):
        return False
    user_trivial = is_phatic_filler(u) or (filter_debug and is_debug_chatter(u))
    reply_trivial = not r or is_phatic_filler(r) or is_empty_subject_shell(r)
    return user_trivial and reply_trivial


@dataclass(frozen=True)
class SessionGrade:
    tier: str  # 'A' (core), 'B' (ordinary), 'C' (ephemeral noise)
    reason: str
    keep_for_long_term: bool


class SessionFilter:
    """Grades a whole memory batch before long-term ingest (pluggable scorer)."""

    def __init__(
        self,
        *,
        filter_debug: bool | None = None,
        scorer: Callable[[Sequence[object]], SessionGrade | None] | None = None,
    ) -> None:
        self._filter_debug = filter_debug
        self._scorer = scorer

    def _debug_enabled(self) -> bool:
        if self._filter_debug is not None:
            return bool(self._filter_debug)
        return os.getenv("JSHI_MEMORY_FILTER_DEBUG", "1").strip() != "0"

    def grade(self, experiences: Sequence[object]) -> SessionGrade:
        from jshi.memory.ambient import is_sensor_boilerplate

        if not experiences:
            return SessionGrade("C", "empty_session", False)

        # Any real image that entered slow thinking elevates the session to core memory.
        if any(getattr(e, "media", ()) for e in experiences):
            return SessionGrade("A", "contains_cognition_media", True)

        if self._scorer is not None:
            custom = self._scorer(experiences)
            if custom is not None:
                return custom

        debug_on = self._debug_enabled()
        meaningful_count = 0
        protected_count = 0
        total_chars = 0

        for e in experiences:
            text = (getattr(e, "text", "") or "").strip()
            if not text or is_sensor_boilerplate(text) or is_empty_subject_shell(text):
                continue
            if has_protected_signal(text):
                protected_count += 1
                meaningful_count += 1
                total_chars += len(_strip_speaker_and_punct(text))
                continue
            if is_phatic_filler(text) or (debug_on and is_debug_chatter(text)):
                continue
            meaningful_count += 1
            total_chars += len(_strip_speaker_and_punct(text))

        if protected_count > 0 or total_chars >= 40:
            return SessionGrade("A", "core_signals_or_substantive_dialogue", True)
        if meaningful_count > 0:
            return SessionGrade("B", "ordinary_dialogue", True)
        return SessionGrade("C", "ephemeral_filler_or_debug_only", False)
