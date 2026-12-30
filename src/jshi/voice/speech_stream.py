"""Extract permitted speech from streamed JSON, retaining the original model response."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re

from jshi.models.base import iter_top_level_json_values
from .delivery import sentence_ends
from .interaction import unverified_record_claim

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


def _recall_plan(raw):
    """A closed top-level plan only. It permits no delivery or memory writes."""
    from .jev_combined import expand_preparation
    from .jev_serial import preparation_schema, validate
    start = raw.find('{')
    if start < 0 or raw[:start].strip().lower() not in ('', '```', '```json'):
        return None
    fields = dict(iter_top_level_json_values(iter((raw,))))
    if 'preparation' not in fields:
        return None
    for name, allowed in (('route', ('prepare',)), ('interaction', ('direct',)),
                          ('control', ('keep', 'redirect')), ('utterance_complete', ('complete',))):
        if name in fields and json.loads(fields[name]) not in allowed:
            return None
    if 'pending_refs' in fields and json.loads(fields['pending_refs']):
        return None
    plan = expand_preparation(json.loads(fields['preparation']))
    if not isinstance(plan, dict) or plan.get('route') != 'main' or plan.get('recall_memory') is not True:
        return None
    try:
        validate(plan, preparation_schema(embedded=True))
    except ValueError:
        return None
    if not plan['reply'].strip():
        return plan['recall_query'].strip()
    return None


def consume_spoken(chunks, on_spoken, feed=None, *, combined_compact=None, on_recall=None):
    try:
        return _consume(chunks, on_spoken, feed, combined_compact, on_recall)
    finally:
        if feed:
            feed.close()


def _consume(chunks, on_spoken, feed, combined_compact, on_recall=None):
    """Read the stream. Call on_spoken once with a non-empty sentence, and return the full text."""
    parts = []
    fired = False
    for piece in chunks:
        if not piece:
            continue
        parts.append(piece)
        if fired or on_spoken is None:
            continue
        raw = ''.join(parts)
        if combined_compact is not None:
            from .jev_combined import early_reply
            spoken = early_reply(raw, compact=combined_compact)
            if spoken is None:
                continue
            fired = True
            if spoken:
                on_spoken(spoken)
            elif on_recall is not None:
                # early_reply waits for the whole preparation value, including
                # the final query. Leave the rest of JEV and the audio untouched.
                query = _recall_plan(raw)
                if query is not None:
                    on_recall(query)
            continue
        if feed:
            feed.read(raw, on_spoken)
            # The entry feed reads only the actual top-level front. Do not let
            # the legacy free-form extractor mistake nested metadata for speech.
            fired = feed.closed
            continue
        spoken = spoken_in(raw)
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


# Only the voice player opts in. Other callers still get one complete string.

_main_speech = ContextVar('main_speech', default=None)


@contextmanager
def main_speech(feed):
    token = _main_speech.set(feed)
    try:
        yield
    finally:
        _main_speech.reset(token)


def current_main_speech():
    return _main_speech.get()


# Do not match quoted examples, other objects, or a reply before its permission.
_END = re.compile(r'(?:[。！？!?\n]+|\.(?=\s))[”’」』）)》〉】"]*')
_MEMBER = re.compile(r'\s*"([^"\\]+)"\s*:\s*')
_DECODER = json.JSONDecoder()

# These openings can precede a disclaimer about unverified personal history.
# Keep the proposed answer together until its JSON string closes. This only
# affects speculative playback, never the route or the caller's question.
_PROVISIONAL_OPENING = re.compile(
    r'^(?:我(?:再)?(?:想想|想一想|想一下|查一下|查查)[。！!]|'
    r'[^。！？!?\n]{0,32}(?:(?:名字|取名|起名|命名)[^。！？!?\n]{0,16}(?:取|起|典故|由来|出自|源自|来自|因为)'
    r'|(?:创建|创造|发明)我的|我的(?:创建|创造|发明)者))'
)


def _members(raw, pos):
    """Yield a member's value position before its value has finished streaming."""
    if raw[pos:pos+1] != '{':
        return
    pos += 1
    while member := _MEMBER.match(raw, pos):
        key, pos = member.group(1), member.end()
        yield key, pos
        try:
            _, pos = _DECODER.raw_decode(raw, pos)
        except json.JSONDecodeError:
            return
        while pos < len(raw) and raw[pos].isspace():
            pos += 1
        if raw[pos:pos+1] != ',':
            return
        pos += 1


def _speech_offset(raw, quick):
    """Locate front anywhere in the entry, without searching inside other fields."""
    pos = len(raw) - len(raw.lstrip())
    if quick:
        for key, offset in _members(raw, pos):
            if key == 'route' and not raw.startswith('"prepare"', offset):
                return None
            if key == 'front':
                pos = offset
                break
        else:
            return None
        if raw[pos:pos+1] == '"':
            return pos
    gate, expected = ('route', '"self_reply"') if quick else ('mode', '"respond"')
    permitted = False
    reply = None
    for key, offset in _members(raw, pos):
        if key == gate:
            if (permitted and not quick) or not raw.startswith(expected, offset):
                return None
            permitted = True
        elif key == 'reply':
            if raw[offset:offset+1] == '"':
                if reply is not None and not quick:
                    return None
                reply = offset
            elif not quick:
                return None
        if quick and permitted and reply is not None:
            return reply
    return reply if permitted else None


class SentenceFeed:
    """Single producer (model thread), one delivery on the player loop."""

    def __init__(self, loop, *, quick=False):
        self.loop = loop
        self.quick = quick
        self.more = asyncio.Queue()
        self.first = self.text = ''
        self.closed = False
        self._offset = None
        self.guard = None
        self.held = False

    def resolve(self, spoken):
        """A reviewed plan may complete the prefix once. Never replay a correction."""
        if self.closed:
            return
        if self.held and self.first and spoken.startswith(self.text):
            tail = spoken[len(self.text):]
            self.text = spoken
            if re.search(r'\w', tail) and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.more.put_nowait, tail)
        self.held = False
        self.close()

    def close(self):
        # A producer reaching EOF must not mark the player complete while the
        # final reviewed plan still owes it a suffix. resolve('') cancels it.
        if not self.closed and not self.held:
            self.closed = True
            if self.first and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.more.put_nowait, None)

    def read(self, raw, start):
        if self.closed or self.held or not start:
            return
        if not self.quick or self._offset is None:
            self._offset = _speech_offset(raw, self.quick)
            if self._offset is None:
                return
        # Decode only complete escapes. Never pass half a Unicode escape,
        # the closing quote or the next JSON member to speech synthesis.
        try:
            value, _ = _DECODER.raw_decode(raw, self._offset)
            final = True
        except json.JSONDecodeError:
            try:
                value = json.loads(raw[self._offset:] + '"')
            except json.JSONDecodeError:
                return
            final = False
        if not isinstance(value, str):
            return
        value = value.strip() if final else value.lstrip()
        if not value.startswith(self.text):
            self.close()
            return
        if not self.quick:
            self._read_main(value, final, start)
            return
        tail = value[len(self.text):]
        if not final:
            ends = list(_END.finditer(tail))
            if not ends:
                return
            tail = tail[:ends[-1].end()]
            prefix = self.text + tail
            if prefix.count('"') % 2 or any(prefix.count(a) > prefix.count(b)
                    for a,b in [('“','”'),('「','」'),('（','）'),('『','』')]):
                return
        if self.quick and (len(value)>160 or re.search(r'(?<![A-Za-z0-9_])[PS]\d+(?![A-Za-z0-9_])', value)
                           or unverified_record_claim(value)):
            self.close()
            return
        if self.quick and not self.first and not final and _PROVISIONAL_OPENING.match(value):
            return
        if self.first and final and not re.search(r'\w', tail):
            # A separately tokenized closing mark must not replay the whole reply.
            self.text = value
        elif tail and re.search(r'\w', tail):
            self.text += tail
            if not self.first:
                self.first = self.text
                start(self.first)
            elif not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.more.put_nowait, tail)
        if final:
            self.close()

    def _read_main(self, value, final, start):
        # Providers can coalesce many sentences into one chunk or split a
        # closing quote across chunks. Check each *cumulative* candidate.
        offset = len(self.text)
        tail = value[offset:]
        ends = list(sentence_ends(tail))
        if final:
            ends.append(len(tail))
        for end in ends:
            candidate = value[:offset + end].rstrip()
            extra = candidate[len(self.text):]
            if not re.search(r'\w', extra):
                continue
            allowed = not self.guard or self.guard(candidate)
            if self.closed:
                return
            if not allowed:
                self.held = True
                return
            self.text = candidate
            if not self.first:
                self.first = candidate
                start(candidate)
            elif not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.more.put_nowait, extra)
        if final:
            # Keep trailing punctuation for plan matching, but don't send it
            # on its own to the synthesizer.
            if self.first:
                self.text = value
            self.close()
