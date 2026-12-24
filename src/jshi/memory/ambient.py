"""Whitelist-based ambient context anchor & delta tracker for episodic memory.

Separates useful human-like situational anchors (time of day, confirmed place
name, weather/temperature when grounded, confirmed people present) from
high-frequency sensor boilerplate (static room descriptions, frame-to-frame
person-detection jitter).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import re
from typing import Iterable, Mapping, Sequence


_SENSOR_BOILERPLATE_PATTERNS = (
    re.compile(r"前后取景的环境参照能对上"),
    re.compile(r"此前视角所见[:：]"),
    re.compile(r"最近已归入此处的取景[:：]"),
    re.compile(r"末图朝向[:：]"),
    re.compile(r"此前连续\s*\d+\s*次采样（跨度\s*[\d.]+\s*秒）未检出人"),
    re.compile(r"随后连续\s*\d+\s*次采样（跨度\s*[\d.]+\s*秒）未检出人"),
    re.compile(r"匠石从绑定镜头看到，此前.*(?:未检出人|镜头内有人)"),
    re.compile(r"主认知实际接收的图片；未由此记录补造视觉描述"),
)

_NON_PERSON_LABELS = frozenset(
    {
        "",
        "现场",
        "声音归属待定",
        "待定声音",
        "语音现场",
        "环境观察",
        "未知来源",
        "未知人物",
    }
)


def is_sensor_boilerplate(text: str | None) -> bool:
    """Return True when text is generated camera/sensor tracking noise."""
    if not text or not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    return any(pattern.search(stripped) for pattern in _SENSOR_BOILERPLATE_PATTERNS)


def time_of_day_label(at: datetime | None) -> str:
    if at is None:
        return ""
    local = at.astimezone() if at.tzinfo is not None else at
    hour = local.hour
    if 5 <= hour < 8:
        return "清晨"
    if 8 <= hour < 11:
        return "上午"
    if 11 <= hour < 14:
        return "中午"
    if 14 <= hour < 17:
        return "下午"
    if 17 <= hour < 19:
        return "傍晚"
    if 19 <= hour < 23:
        return "晚上"
    return "深夜"


def _clean_place_label(raw: object) -> str:
    text = str(raw or "").strip().strip("。；，, ")
    if not text or len(text) > 15:
        return ""
    if text.startswith("未命名地点") or is_sensor_boilerplate(text):
        return ""
    return text


def _clean_people(names: Iterable[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in names:
        name = str(raw or "").strip()
        if (
            not name
            or name in _NON_PERSON_LABELS
            or name.startswith(("未命名访客", "待定声音", "OBJ-", "input:"))
        ):
            continue
        if name not in cleaned:
            cleaned.append(name)
    return tuple(sorted(cleaned))


def _parse_temp(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) and math.isfinite(raw):
        return float(raw)
    if isinstance(raw, str):
        match = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:°C|℃|度)", raw)
        if match:
            value = float(match.group(1))
            if -60.0 <= value <= 60.0:
                return value
    return None


@dataclass(frozen=True)
class AmbientSnapshot:
    place: str = ""
    time_of_day: str = ""
    weather: str = ""
    temperature_c: float | None = None
    present_people: tuple[str, ...] = ()

    def has_context(self) -> bool:
        return bool(
            self.place
            or self.weather
            or self.temperature_c is not None
            or self.present_people
        )

    def format_weather(self) -> str:
        parts = []
        if self.weather:
            parts.append(self.weather)
        if self.temperature_c is not None:
            temp = (
                f"{int(self.temperature_c)}°C"
                if self.temperature_c.is_integer()
                else f"{self.temperature_c:.1f}°C"
            )
            parts.append(temp)
        return " ".join(parts)

    def format_anchor(self) -> str:
        parts = []
        if self.time_of_day:
            parts.append(self.time_of_day)
        if self.place:
            parts.append(f"在{self.place}")
        weather_text = self.format_weather()
        if weather_text:
            parts.append(weather_text)
        if self.present_people:
            parts.append("在场：" + "、".join(self.present_people))
        if not parts:
            return ""
        return "【当时环境】" + "，".join(parts)


def extract_ambient_snapshot(
    situation_rows: Sequence[Mapping[str, object]],
    *,
    occurred_at: datetime | None = None,
    participants: Iterable[str] = (),
    weather: str = "",
    temperature_c: float | None = None,
) -> AmbientSnapshot:
    """Extract only whitelisted human-readable context from situation rows."""
    place = ""
    found_weather = str(weather or "").strip()
    found_temp = _parse_temp(temperature_c)

    for row in situation_rows or ():
        details = row.get("field_details") or {}
        if isinstance(details, Mapping):
            spatial = details.get("所处空间")
            if isinstance(spatial, Mapping) and not place:
                support = spatial.get("support") or {}
                space = support.get("space") if isinstance(support, Mapping) else {}
                if isinstance(space, Mapping):
                    place = _clean_place_label(space.get("label"))
        changes = row.get("changes") or {}
        if isinstance(changes, Mapping):
            if not place and "地点" in changes:
                place = _clean_place_label(changes.get("地点"))
            if not found_weather and "天气" in changes:
                raw_w = str(changes.get("天气") or "").strip()
                if raw_w and len(raw_w) <= 20 and not is_sensor_boilerplate(raw_w):
                    found_weather = raw_w
            if found_temp is None:
                for key in ("温度", "室温", "气温", "天气"):
                    if key in changes:
                        parsed = _parse_temp(changes.get(key))
                        if parsed is not None:
                            found_temp = parsed
                            break

    return AmbientSnapshot(
        place=place,
        time_of_day=time_of_day_label(occurred_at),
        weather=found_weather,
        temperature_c=found_temp,
        present_people=_clean_people(participants),
    )


@dataclass
class _SubjectAmbientState:
    last_snapshot: AmbientSnapshot
    last_at: float
    pending_people: tuple[str, ...] | None = None
    pending_people_since: float = 0.0


class AmbientTracker:
    """Emits a session anchor once, then only meaningful deltas."""

    def __init__(
        self,
        *,
        session_gap_seconds: float = 1800.0,
        temp_delta_c: float = 2.0,
        people_debounce_seconds: float = 30.0,
    ) -> None:
        self._session_gap_seconds = max(0.0, float(session_gap_seconds))
        self._temp_delta_c = max(0.1, float(temp_delta_c))
        self._people_debounce_seconds = max(0.0, float(people_debounce_seconds))
        self._states: dict[str, _SubjectAmbientState] = {}

    def render(
        self,
        subject_id: str,
        snapshot: AmbientSnapshot,
        occurred_at: float,
    ) -> str:
        if not snapshot.has_context():
            return ""
        state = self._states.get(subject_id)
        if state is None or (occurred_at - state.last_at) >= self._session_gap_seconds:
            self._states[subject_id] = _SubjectAmbientState(snapshot, occurred_at)
            return snapshot.format_anchor()

        prev = state.last_snapshot
        deltas: list[str] = []
        next_place = prev.place
        next_weather = prev.weather
        next_temp = prev.temperature_c
        next_people = prev.present_people

        if snapshot.place and snapshot.place != prev.place:
            next_place = snapshot.place
            deltas.append(f"来到{snapshot.place}")

        if snapshot.weather and snapshot.weather != prev.weather:
            next_weather = snapshot.weather
            deltas.append(f"天气变为{snapshot.weather}")

        if snapshot.temperature_c is not None:
            if prev.temperature_c is None:
                next_temp = snapshot.temperature_c
                temp_str = (
                    f"{int(next_temp)}°C"
                    if next_temp.is_integer()
                    else f"{next_temp:.1f}°C"
                )
                deltas.append(f"温度{temp_str}")
            elif abs(snapshot.temperature_c - prev.temperature_c) >= self._temp_delta_c:
                next_temp = snapshot.temperature_c
                temp_str = (
                    f"{int(next_temp)}°C"
                    if next_temp.is_integer()
                    else f"{next_temp:.1f}°C"
                )
                deltas.append(f"温度变为{temp_str}")

        if snapshot.present_people != prev.present_people:
            if self._people_debounce_seconds <= 0:
                stable = True
            elif state.pending_people != snapshot.present_people:
                state.pending_people = snapshot.present_people
                state.pending_people_since = occurred_at
                stable = False
            else:
                stable = (occurred_at - state.pending_people_since) >= self._people_debounce_seconds
            if stable:
                added = [p for p in snapshot.present_people if p not in prev.present_people]
                left = [p for p in prev.present_people if p not in snapshot.present_people]
                if added:
                    deltas.append("在场新增：" + "、".join(added))
                if left:
                    deltas.append("离开：" + "、".join(left))
                next_people = snapshot.present_people
                state.pending_people = None
        else:
            state.pending_people = None

        if not deltas:
            state.last_at = max(state.last_at, occurred_at)
            return ""

        updated = AmbientSnapshot(
            place=next_place,
            time_of_day=snapshot.time_of_day or prev.time_of_day,
            weather=next_weather,
            temperature_c=next_temp,
            present_people=next_people,
        )
        state.last_snapshot = updated
        state.last_at = occurred_at
        return "【环境变化】" + "，".join(deltas)
