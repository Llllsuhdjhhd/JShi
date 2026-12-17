"""Pick a finished spoken sentence out of a JSON stream. Unfinished text stays silent."""
import json
import re

from jshi.models.base import iter_top_level_json_values

_SPEECH_KEYS = {'front', 'preparation', 'reply'}
_KEY_VALUE = re.compile(r'"(front|preparation|reply)"\s*:')
_ROUTE = re.compile(r'"route"\s*:\s*"(self_reply|main)"')


def spoken_in(text):
    """Return the sentence, '' when this reply will not be spoken, or None while it is still open.

    A direct reply is ready once its JSON string has closed. Silence is ready once
    the speech field itself has closed as null, main, or an empty reply.
    """
    def once():
        yield text

    for key, raw in iter_top_level_json_values(once()):
        if key in _SPEECH_KEYS:
            return _from_complete(key, raw)
    return _from_partial(text)


def consume_spoken(chunks, on_spoken):
    """Read the stream. Call on_spoken once with a non-empty sentence, and return the full text."""
    parts = []
    fired = False
    for piece in chunks:
        if not piece:
            continue
        parts.append(piece)
        if fired or on_spoken is None:
            continue
        spoken = spoken_in(''.join(parts))
        if spoken is None:
            continue
        fired = True
        if spoken:
            on_spoken(spoken)
    return ''.join(parts)


def _from_complete(key, raw):
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if key == 'reply':
        return value.strip() if isinstance(value, str) else ''
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict) or value.get('route') != 'self_reply':
        return ''
    reply = value.get('reply')
    return reply.strip() if isinstance(reply, str) else ''


def _closed_string(text, start):
    index = start
    while index < len(text):
        char = text[index]
        if char == '\\':
            if index + 1 >= len(text):
                return None
            index += 2
            continue
        if char == '"':
            try:
                return json.loads('"' + text[start:index] + '"')
            except json.JSONDecodeError:
                return None
        index += 1
    return None


def _depth(text, end):
    depth = 0
    index = 0
    in_string = False
    escape = False
    while index < end:
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == '\\':
                escape = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
        index += 1
    return depth


def _from_partial(text):
    """Speak only a closed string. An open quote is not a sentence yet."""
    match = None
    for candidate in _KEY_VALUE.finditer(text):
        match = candidate
    if match is None:
        return None
    index = match.end()
    while index < len(text) and text[index] in ' \t\r\n':
        index += 1
    if index >= len(text):
        return None
    key = match.group(1)
    nested = _depth(text, match.start()) > 1
    if text[index] == '"':
        spoken = _closed_string(text, index + 1)
        if spoken is None:
            return None
        if key != 'reply':
            return spoken.strip()
        if not nested:
            return spoken.strip()
        route = _ROUTE.search(text, 0, match.start())
        if route is None:
            return None
        return spoken.strip() if route.group(1) == 'self_reply' else ''
    if text.startswith('null', index):
        return ''
    if text[index] != '{':
        return None
    route = _ROUTE.search(text, index)
    reply_at = re.search(r'"reply"\s*:\s*"', text[index:])
    if reply_at is None or route is None or route.start() > index + reply_at.start():
        return None
    spoken = _closed_string(text, index + reply_at.end())
    if spoken is None:
        return None
    return spoken.strip() if route.group(1) == 'self_reply' else ''
