"""Separate historical host formatting from the words sent to long-term memory."""
from __future__ import annotations

import re


PLAYED = '（播放器确认此句播放完成）'
PENDING = '（准备通过语音说，实际交付待播放器反馈）'
NO_ACTION = '（动作：无动作）'
_VISUAL_HEADER = '【环境观察变化或观察结果，不是人物发言】'
_VISUAL = '环境观察：' + _VISUAL_HEADER
_OVERLAP = '有的话在匠石上一轮回应生成之前就已说出。'
_SCENE = '语音现场'
_NAME = r'[^：\[\]\n]{1,80}'
_TRACK = re.compile(rf'^({_NAME}) \[对象=OBJ-[A-Za-z0-9_-]+；轨迹=\d+；\d+[–-]\d+ms\]：(.*)$')
_NUMBERED = re.compile(rf'^\d+\. ({_NAME})：(.*)$')
_ATTRIBUTED = re.compile(rf'^({_NAME})：')


def _numbered(name, speaker):
    # The old renderer attached its own line number. "1. 时间：..." can also be
    # someone's actual list, so require a matching name or a voice-scene role.
    return bool(speaker and (speaker in (_SCENE, name)
            or speaker == '声音归属待定' and name.startswith('待定声音')))


def _visual_passage(lines):
    """Only the system-created visual turn is a description. Keep adjacent speakers verbatim."""
    from jshi.memory.prose import description
    kept, visual = [], None
    for line in lines:
        if line in (_VISUAL, _SCENE + '：' + _VISUAL, _VISUAL_HEADER):
            if visual:
                kept.append(description('\n'.join(visual)))
            visual = []
            continue
        if visual is not None and _ATTRIBUTED.match(line) and not line.startswith(
                ('变化依据：', '交往线索：', '下一步观察：', '观察点相对环境：', '本地检测：', '视觉模块证据：')):
            kept.append(description('\n'.join(visual)))
            visual = None
        if visual is not None:
            visual.append(line)
        else:
            kept.append(line)
    if visual:
        kept.append(description('\n'.join(visual)))
    return [line for line in kept if line]


def _strip_embedded_host_visual(lines):
    """Strip standalone host telemetry / unchanged environment / sensor boilerplate blocks."""
    from jshi.memory.ambient import is_sensor_boilerplate
    from jshi.memory.prose import _OBSERVATION, is_machine_line
    kept = []
    skip_visual = False
    changed = False
    for line in lines:
        stripped = line.strip()
        if is_machine_line(stripped) or is_sensor_boilerplate(stripped):
            changed = True
            continue
        if header := _OBSERVATION.fullmatch(stripped):
            changed = True
            skip_visual = '环境变化 none】' in stripped or header[2] == '尚未完成'
            continue
        if skip_visual:
            if _ATTRIBUTED.match(line) and not line.startswith(
                    ('变化依据：', '交往线索：', '下一步观察：', '观察点相对环境：', '本地检测：', '视觉模块证据：', '末图朝向：')):
                skip_visual = False
                kept.append(line)
            else:
                changed = True
            continue
        kept.append(line)
    if not changed:
        return None
    return [line for line in kept if line.strip()]


def external_text(text, speaker):
    """Return a complete attributed passage when this is a known host format."""
    lines = text.splitlines()
    if not lines:
        return None
    if _VISUAL in lines or (speaker == '环境观察' and _VISUAL_HEADER in lines):
        return '\n'.join(_visual_passage(lines))
    cleaned_host = _strip_embedded_host_visual(lines)
    if cleaned_host is not None:
        if not cleaned_host:
            return ''
        lines = cleaned_host
    tracks = [_TRACK.fullmatch(line) for line in lines]
    if all(tracks):
        # The name in an old voice rendering may predate a profile rename.
        if len(tracks) == 1 and speaker and speaker not in (_SCENE, tracks[0][1]):
            return f'{speaker}（当时标作{tracks[0][1]}）：{tracks[0][2]}'
        return '\n'.join(f'{m[1]}：{m[2]}' for m in tracks)
    if lines[-1] == _OVERLAP:
        lines = lines[:-1]
    numbers = [_NUMBERED.fullmatch(line) for line in lines]
    if numbers and all(numbers) and any(_numbered(m[1], speaker) for m in numbers):
        return '\n'.join(f'{m[1]}：{m[2]}' for m in numbers)
    if speaker == _SCENE:
        # A room is not an additional speaker.
        return '\n'.join(lines)
    if len(lines) > 1 and speaker and all(_ATTRIBUTED.match(line) for line in lines):
        if any(line.startswith(speaker + '：') for line in lines):
            return '\n'.join(lines)
    if cleaned_host is not None:
        body = '\n'.join(lines)
        if speaker and not (body.startswith(f'{speaker}：') or body.startswith(f'{speaker}:')):
            return f'{speaker}：{body}'
        return body
    return None


def clean_recalled_text(text: str) -> str:
    """Best-effort projection of old, already attributed memory lines. No writes."""
    kept = []
    numbered = pending = False
    lines = text.splitlines()
    if _VISUAL in lines or _SCENE + '：' + _VISUAL in lines:
        lines = _visual_passage(lines)
    for line in lines:
        if pending:
            if _ATTRIBUTED.match(line.partition('（动作：')[0]):
                pending = False
            else:
                pending = not ('（动作：' in line and line.endswith('）'))
                continue
        if line in (_VISUAL, _SCENE + '：' + _VISUAL) or (numbered and line == _OVERLAP):
            continue
        if line.startswith('匠石：' + PENDING):
            pending = not ('（动作：' in line and line.endswith('）'))
            continue
        if line == '匠石：' + NO_ACTION:
            continue
        if line.startswith('匠石：' + PLAYED):
            kept.append('匠石：' + line.removeprefix('匠石：' + PLAYED))
            continue
        if line.startswith('匠石：'):
            kept.append(line.removesuffix(NO_ACTION))
            continue
        outer, sep, body = line.partition('：')
        inner = body if sep else ''
        track = _TRACK.fullmatch(line)
        nested = _TRACK.fullmatch(inner)
        if nested and outer in (nested[1], _SCENE):
            track = nested
        elif nested and 0 < len(outer) <= 80:
            kept.append(f'{outer}（当时标作{nested[1]}）：{nested[2]}')
            continue
        if track:
            kept.append(f'{track[1]}：{track[2]}')
            continue
        match = _NUMBERED.fullmatch(inner)
        if match and _numbered(match[1], outer):
            numbered = True
            kept.append(f'{match[1]}：{match[2]}')
            continue
        if numbered and (match := _NUMBERED.fullmatch(line)):
            kept.append(f'{match[1]}：{match[2]}')
            continue
        numbered = False
        kept.append(inner if outer == _SCENE and _ATTRIBUTED.match(inner) else line)
    return '\n'.join(kept)
