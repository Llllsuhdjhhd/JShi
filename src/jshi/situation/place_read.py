"""Select visual evidence for a question without altering the journal or its identifiers."""
from datetime import datetime
import re


# A location question ("这里是哪里") needs recognition. Only a request to
# inspect what is visible needs an observation-only view. A recall request
# can coexist with a visual question, including in another utterance.
_SIGHT = re.compile(
    r'(?:看到|看见|看得见|看得到|看不看得见|能不能看见|看清|看得清)(?:了|楚)?'
    r'(?:吗|么|没|没有|不|什么|啥|哪|几|有|我|这|那|它|他|她)'
    r'|(?:你|您|现在|此刻|眼前|还能|能否|能不能|有没有|有没).{0,6}(?:看到|看见|看得到|看得见|看清)'
    r'|(?:镜头[里中内前]|画面[里中上]|眼前|面前|周围|旁边|桌上|墙上|身后|背后|屋里|房间里|这里|这儿|头顶|天花板|手里|手上)'
    r'.{0,12}(?:有什么|有啥|有没有|有几|有多少|是什么|是啥|什么样|什么东西|什么颜色|放着什么|挂着什么|摆着什么|有.{1,10}吗)'
    r'|(?:描述|看看|看下|看一下|看一眼|说说).{0,8}(?:画面|镜头|眼前|周围|身后|房间|环境|这里|手里|手上)'
)
_NOW = re.compile(r'现在|此刻|目前|眼前|这会儿|这一刻|这次|本帧|当下')
_RECENT = re.compile(r'刚才|刚刚|方才|上一帧|上一间|前一间|上个房间|转身前')
_PAST = re.compile(r'之前|以前|从前|上次|那次|昨天|前天|原来|当时|曾经|记得|记忆|回忆|回顾|回看|历史|过去|平时|通常|照片|录像|视频里')
_LATER = re.compile(r'(?:下次|以后|如果|等你|一旦).{0,8}(?:看见|看到)|(?:看到|看见).{0,8}(?:以后|之后|的时候|时|就)(?:你|请|要|记得|再|先|就)*(?:提醒|告诉|叫|说|打招呼)')
_REQUEST = re.compile(r'[?？]|吗|么|没|什么|啥|哪|几|多少|能否|能不能|有没有|看不看|看得|看一|看看|看下|描述|说说|不[。！!]*$')


def sight_scope(text):
    """Return the time range of an explicit visual question, or '' for normal reading."""
    text = re.sub(r'\s+', '', text or '')
    text = re.sub(r'转(?:身|过来)之前', '转身前', text)
    recent = _RECENT.search(text)
    if not _REQUEST.search(text) or _LATER.search(text):
        return ''
    if not _SIGHT.search(text) and not (recent and '见过' in text):
        return ''
    if _PAST.search(text):
        return 'mixed' if _NOW.search(text) else ''
    if recent:
        return 'mixed' if _NOW.search(text) else 'recent'
    return 'current'


def _observations(rows, frame=None):
    result = []
    for row in rows:
        if frame is not None and (not frame or row.get('frame') != frame):
            continue
        stamp = row.get('captured')
        if not row.get('text') or not stamp:
            continue
        result.append({'来源': row['source'], '采集': datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M:%S'),
                       '所见': row['text']})
    return result


def field_for_question(state, scope, frame=''):
    """Keep long-lived spatial summaries and testimony separate from frame evidence."""
    if not scope:
        return state, {}
    from .field_journal import _ROOM_KINDS
    reading = {}
    current = state.get('current_view', ())
    earlier = state.get('earlier_views', ())
    # A new sample may have arrived between the question and the handoff.
    # In that case the anchor is now in the previous views of the same segment.
    for i, row in enumerate(earlier):
        if frame and row.get('frame') == frame:
            current, earlier = [row], earlier[i+1:]
            break
    if scope != 'recent':
        reading['本帧所见'] = _observations(current, frame) or '本帧暂无可核对的空间描述'
    if scope != 'current' and earlier:
        reading['本段较早所见'] = _observations(earlier)
    # The working card may combine observations with different source times.
    # Retain reference codes for other facts. Never relabel the card as an observation.
    projected = {**state, 'period': {},
                 'facts': {k: {key: value for key, value in v.items() if key != 'events'}
                           for k, v in state['facts'].items()
                           if v['kind'] not in _ROOM_KINDS and v['kind'] != '经过'},
                 'pending': [r for r in state['pending'] if r.get('涉及') == '现场人物与关系'
                             or r.get('来源') not in ('快看', '慢看', '固定场景')]}
    projected.pop('stated_room', None)
    projected.pop('stated_place', None)
    if scope != 'mixed':
        projected['experience'] = [r for r in state.get('experience', ()) if r.get('档案类型') != '地点']
    return projected, reading
