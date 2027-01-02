"""Evidence for a public greeting of an unnamed person entering the scene."""
import re
import sqlite3

from jshi.core.media import VISUAL_CONTACT_SECONDS
from jshi.vision.sampling import PERSON_INTERVAL


# A descriptive role is not a fallback for a missing profile. Only accept the
# generic addressee and a plain greeting, not arbitrary instructions about them.
_ROLE = re.compile(
    r'(?:(?:即将|待会儿?|等下|稍后|刚刚?|新)?(?:进来|进入画面|来到|入镜|出现|来)的)?'
    r'(?:另(?:外)?一[位个]|第二[位个]|下一[位个]|新来|新进来|新入镜|新出现)?'
    r'的?(?:人(?:员)?|朋友|来客|来人|访客|客人|新人|来者)?')
_ACTION = re.compile(
    rf'(?:请)?(?:看清|看到|见到|等)?{_ROLE.pattern}(?:后|时|进来后|进来时)?[，, ]?'
    rf'(?:主动)?(?:向|跟|同|和|对|给)?(?:他|她|对方|其|{_ROLE.pattern})'
    r'(?:主动)?(?:打个?招呼|问好|问候|说声?你好)')
_GREETING = re.compile(
    r'(?:你好|嗨|哈[喽啰]|欢迎)(?:呀|啊|哇|啦)?(?:[，, ]*(?:新来的|刚进来的)(?:朋友|小朋友|客人))?'
    r'|(?:新来的|刚进来的)(?:朋友|小朋友|客人)[，, ]*你好[呀啊]?')


def greeting_segment(words):
    return bool(_GREETING.fullmatch(words.strip().rstrip('。！!')))


def public_greeting(words, subject_name):
    """A standalone greeting can also include the speaker's own introduction."""
    text = words.strip().rstrip('。！!')
    if subject_name and text.endswith('我是' + subject_name):
        text = text[:-len(subject_name)-2].rstrip('，,。！! ')
    return greeting_segment(text)


def newcomer_greeting(row):
    """Identify a narrowly scoped visual watch. Keep names and IDs exact."""
    owner = row.get('owner') or ''
    goal = (row.get('goal') or '').rstrip('。！!')
    condition = row.get('condition') or ''
    if (not owner or not _ROLE.fullmatch(owner)
            or not re.search(r'另|第二|下一|新|进来|入镜|进入画面|来人|访客', owner)
            or not re.search(r'第二[个位]|另[外]?一[个位]|新(?:进|来|出现|入镜)|进来|入镜', condition)
            or not _ACTION.fullmatch(goal)
            or re.search(r'提醒|告诉|转达|悄悄|私下|不要|禁止|取消|别再|密码|秘密', condition)
            or set(row.get('trigger_kinds') or ()) != {'视觉'} or row.get('due_at')):
        return False
    return True


def arrival_time(store, subject, frame):
    """Find the start of the current uninterrupted 1 → 2 visibility change.

    A snapshot of two people alone is not an arrival. The preceding singleton
    can be just before the request, but the first pair must be after it.
    """
    if not frame or not callable(getattr(store, 'db', None)):
        return None
    try:
        with store.db() as db:
            rows = db.execute("""
                select f.id, f.captured, json_extract(d.data,'$.result.raw_person_count')
                from frames anchor
                join live_capture l on l.subject=anchor.subject and l.capture_id=anchor.capture_id
                join frames f on f.subject=anchor.subject and f.field_stream=anchor.field_stream
                    and f.capture_id=anchor.capture_id
                left join evidence d on d.frame=f.id and d.module='local_detection'
                    and json_extract(d.data,'$.status')='completed'
                    and json_extract(d.data,'$.observed_at')=f.captured
                where anchor.id=? and anchor.subject=? and anchor.source!='photo'
                    and anchor.capture_id!='' and anchor.field_stream!=''
                    and f.person_sample=1 and (f.captured,f.rowid)<=(anchor.captured,anchor.rowid)
                order by f.captured desc,f.rowid desc limit ?""",
                (frame, subject, int(VISUAL_CONTACT_SECONDS / PERSON_INTERVAL) + 2)).fetchall()
    except sqlite3.Error:
        return None
    if not rows or rows[0][0] != frame:
        return None
    gap = 2 * max(PERSON_INTERVAL, getattr(getattr(store, 'config', None), 'sample_seconds', 2.))
    first_pair = None
    for _, at, count in rows:
        if first_pair is not None and not 0 < first_pair - at <= gap:
            return None
        if count != 2:
            return first_pair if count == 1 else None
        if rows[0][1] - at > VISUAL_CONTACT_SECONDS:
            return None
        first_pair = at
    return None
