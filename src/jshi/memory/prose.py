"""自然语言正文与主机记录的边界。只处理有明确来源和格式的附加材料。"""
from __future__ import annotations

from dataclasses import replace
import json
import re

_DETECTION = re.compile(r'【(本地检测|视觉模块证据|本地画面位置观察，时间 [\d.]+)】(\[.*\])')
_STAMP = r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)'
_OBSERVATION = re.compile(rf'【环境观察 ({_STAMP})；描述依据 ({_STAMP}|尚未完成)；环境变化 [^】\n]+】')
_NOTE = re.compile(r'【匠石(当时已有的现场认识|稍后对这份材料的理解)】[^·\n]+ · (.+)')
_RECENT = re.compile(r'〔(?:近期原文|原始经历) \d{4}-\d\d-\d\d \d\d:\d\d(?:；(?:外部经历|梦境记录|内部记录))?〕')
_PENDING = {'尚未完成线上环境描述。', '尚未完成线上环境描述', '暂无描述', '描述尚未完成',
            '仅有本地视觉检测，尚未完成语义观察。'}
_CURRENT = '匠石当时看到，'
_PAST = '匠石先前看到，'


def is_machine_line(line: str) -> bool:
    match = _DETECTION.fullmatch(line.strip())
    if not match:
        return False
    try:
        rows = json.loads(match[2])
    except (ValueError, RecursionError):
        return False
    field = 'module' if match[1] == '视觉模块证据' else 'class'
    return isinstance(rows, list) and all(isinstance(r, dict) and field in r for r in rows)


def _sentence(text):
    return text if text.endswith(tuple('。！？…!?')) else text + '。'


def description(text):
    """Only for a generated description, never for the user's own words."""
    if not isinstance(text, str):
        return ''
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line in _PENDING or line.startswith(('【', '变化依据：', '下一步观察：', '交往线索：')):
            continue
        if line.startswith(('{', '[', '```')):
            # A generated object can span more than one line. Never append its tail.
            break
        if line.startswith(('匠石内部记录', '本地检测：', '视觉模块证据：', '观察点相对环境：')):
            continue
        if re.search(r'OBJ-[0-9a-fA-F]{24,}|轨迹=\d+|【(?:本地检测|视觉模块证据)】|[\[{]\s*"\w+"\s*:', line):
            continue
        lines.append(line)
    return ' '.join(lines)


def visual_sentence(snapshot):
    if not snapshot.get('described_at'):
        return ''
    words = description(snapshot.get('description'))
    if not words:
        return ''
    prefix = _CURRENT if snapshot['frame'] == snapshot['description_frame'] else _PAST
    return prefix + _sentence(words)


def understanding(value, *, known):
    words = description(value)
    return (('匠石当时认为，' if known else '匠石稍后认为，') + _sentence(words)) if words else ''


def recalled_text(text):
    """Read old snapshots without rewriting their source, dates or selected summary level."""
    if not text:
        return text
    from jshi.memorycontrol.narrative import clean_recalled_text
    text = clean_recalled_text(text)
    if '【' not in text and '〔近期原文' not in text and '〔原始经历' not in text:
        return text
    lines = []
    visual = False
    prefix = ''
    for line in text.split('\n'):
        if header := _OBSERVATION.fullmatch(line):
            visual = True
            prefix = '' if header[2] == '尚未完成' else (_CURRENT if header[1] == header[2] else _PAST)
            continue
        if is_machine_line(line):
            continue
        if match := _NOTE.fullmatch(line):
            visual, prefix = False, ''
            if note := understanding(match[2], known=match[1]=='当时已有的现场认识'):
                lines.append(note)
            continue
        if visual:
            if (line in _PENDING or line.startswith(('变化依据：','下一步观察：','交往线索：','观察点相对环境：'))
                    or re.match(r'^截至本帧约[\d.]+秒内的场：', line)):
                continue
            if prefix and line.strip():
                line, prefix = prefix + line, ''
        lines.append(line)
    body = '\n'.join(lines).strip()
    return '' if _RECENT.fullmatch(body) else body


def readable_fragments(fragments):
    """Sanitize a projection only. A machine-only result must not fall back to its raw text."""
    for item in fragments:
        text, content = recalled_text(item.text), recalled_text(item.content)
        if not ((content if item.content else text) or '').strip():
            continue
        yield replace(item, text=text, content=content) if (text, content) != (item.text, item.content) else item
