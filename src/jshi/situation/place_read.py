"""Select visual evidence for a question without altering the journal or its identifiers."""
from datetime import datetime
import json
import re


def independent_view(source, frame, meta):
    """A final-frame citation alone doesn't say what else the observer saw."""
    return bool(frame and source in ('快看', '慢看') and meta.get('independent_view') is True
                and meta.get('sample_frame') == frame and meta.get('evidence') == [frame]
                and meta.get('observation_frames', [frame]) == [frame]
                and not meta.get('visual_correction') and not meta.get('visual_recheck'))


# A location question ("这里是哪里") needs recognition. Only a request to
# inspect what is visible needs an observation-only view. A recall request
# can coexist with a visual question, including in another utterance.
_POSITION = (
    r'(?:镜头|画面|眼前|面前|周围|旁边|附近|左边|右边|上面|下面|前面|后面|身后|背后|头顶|'
    r'天花板|墙面|角落|门口|这个房间|这间屋|房间里|屋里|这里|这儿|那里|那儿|这边|那边)'
)
_DETAIL = (
    r'(?:有(?:没有|哪些|什么|多少|几|啥)|有.{1,12}(?:吗|没[？?。]?$|[？?])|'
    r'是(?:什么|啥)(?!地方|地点|场所|房间|屋子|区域|名字|称呼)|什么样|什么东西|什么颜色|'
    r'(?:放|摆|挂|贴|立|坐|站|装)(?:了|着|的))'
)
_SIGHT = re.compile(
    r'(?:看到|看见|看得见|看得到|看不看得见|能不能看见|看清|看得清)(?:了|楚)?'
    r'(?:吗|么|没|没有|不|什么|啥|哪|几|有|我|这|那|它|他|她)'
    r'|(?:你|您|现在|此刻|眼前|还能|能否|能不能|有没有|有没).{0,6}(?:看到|看见|看得到|看得见|看清)'
    rf'|{_POSITION}.{{0,12}}{_DETAIL}'
    # Match spatial grammar ("…上有没有…", "…旁放着什么") independently of the object's name.
    rf'|[\u3400-\u9fff](?:上|下|侧|旁|前|后|里|外)(?:面|边|方|头|侧)?(?:还|都|又|现在)?{_DETAIL}'
    r'|(?:描述|看看|看下|看一下|看一眼|说说).{0,8}(?:画面|镜头|眼前|周围|身后|房间|环境|这里|手里|手上)'
    r'|(?:看到|看见|看得到|看得见|看清楚?).{1,16}(?:吗|没有|了没|[？?])'
    r'|(?:摆设|陈设|布局|布置|摆放|放着|挂着|摆着).{0,10}(?:怎样|如何|什么|怎么样|哪些|哪种|[？?])'
)
_NOW = re.compile(r'现在|此刻|目前|眼前|这会儿|这一刻|这次|本帧|当下')
_RECENT = re.compile(r'刚才|刚刚|方才|上一帧|上一间|前一间|上个房间|转身前')
_PAST = re.compile(r'之前|以前|从前|上次|那次|昨天|前天|原来|当时|曾经|记得|记忆|回忆|回顾|回看|历史|过去|平时|通常|照片|录像|视频里')
_LATER = re.compile(r'(?:下次|以后|如果|等你|一旦).{0,8}(?:看见|看到)|(?:看到|看见).{0,8}(?:以后|之后|的时候|时|就)(?:你|请|要|记得|再|先|就)*(?:提醒|告诉|叫|说|打招呼)')
_VISUAL_CONDITION = re.compile(
    r'(?:看见|看到|认出)我(?:时|以后|之后|的时候)?(?:你)?(?:就|要|请|能不能|记得|直接|先|马上|立刻)*'
    r'(?:跟我|和我|向我)?(?:打(?:个)?招呼|问好|提醒我|叫我)')
_REQUEST = re.compile(r'[?？]|吗|么|什么|啥|哪|几|多少|如何|怎样|能否|能不能|有没有|看不看|看得|看一|看看|看下|描述|说说|(?:没(?:有)?|不)[。！!]*$')


# Distinguish familiarity with the room from an inventory of what the
# camera shows. Do not infer either from a bare "还有什么？".
_ROOM = r'(?:(?:我的?)?这(?:[个间]房间?|间屋子?)|这里|这儿)'
_KNOW = r'(?:你|您)?(?:现在|这次)?(?:还|能|还能)?(?:认识|认得|记得|认出|认出来)'
_ROOM_RECALL = re.compile(
    rf'(?P<identity>(?:那|还有|请问)*(?:{_KNOW}{_ROOM}|{_ROOM}{_KNOW})(?:了)?(?:吗|么|呢|吧)?)'
    rf'|(?P<contents>(?:那|还有|请问)*(?:你|您)?(?:还)?(?:知道|记得)?{_ROOM}(?:里|里面)?还(?:有|摆着|放着)'
    r'(?:些|什么|哪些|啥)?(?:别的|其他的?|别的什么)(?:东西|物件|摆设)?(?:吗|么|呢)?'
    rf'|(?:你|您)?(?:还)?记得{_ROOM}(?:里面?|内)?(?:还)?(?:有|摆着|放着)'
    r'(?:些)?(?:什么|哪些|啥)(?:东西|物件|摆设|陈设)?(?:吗|么|呢)?'
    r'|(?:除了这些)*(?:我)?(?:之前|上次|以前)带你看过(?:别的|其他的)(?:东西|角落)?(?:了|呀|吗)?)')
_RESTATE = re.compile(r'(?:^|[，,。.!！])(?:我的意思是|我是问|我(?:想|刚才)?问的是)[：:]?')


def room_recall_kind(text):
    """Match a whole utterance or its explicit first-person restatement."""
    words = (text or '').strip()
    if rephrase := _RESTATE.search(words):
        # Do not extract a question from a quotation or another speaker's turn.
        if re.search(r'[\n：:“”「」"‘’]|(?:说|转述|问我|举例|翻译)', words[:rephrase.start()]):
            return ''
        words = words[rephrase.end():]
    words = re.sub(r'[，。！？、,.!?\s]', '', words)
    match = _ROOM_RECALL.fullmatch(words.lstrip('嗯呃啊唉哎诶'))
    return match.lastgroup if match else ''


def room_recall_request(text):
    return bool(room_recall_kind(text))


def recall_clarification(text):
    """An explicit shift to remembering with the object left to the previous turn."""
    words = re.sub(r'[，。！？、,.!?\s]', '', text or '').lstrip('嗯呃啊唉哎诶')
    return bool(re.fullmatch(
        r'(?:我(?:没(?:有)?|不是)(?:说|问)你(?:能)?(?:看到|看见)(?:的)?)?'
        r'(?:我是(?:说|问)|我问的是|我的意思是)?(?:你|您)?(?:还)?(?:记得(?:吗|么|呢)|记不记得(?:呢)?)', words))


def past_room_views(db, subject, candidates, latest, room):
    """Only independently described, confirmed views from the selected room."""
    frames = {r['frame']: r['hash'] for r in candidates
              if r['profile'] == room and not r['reasons'] and r['confirmed']
              and r['frame'] != latest['frame']}
    if not frames:
        return []
    result, texts, photos = [], set(), set()
    # Slow observations include speech, faces and clothing in the full
    # description. Only use the environment excerpt from that exact picture.
    rows = db.execute("""select o.frame,o.captured,i.text,o.source,i.meta
        from field_place_observations o join field_inputs i on i.id=o.input_id and i.subject=o.subject
        where o.subject=? and o.frame in (select value from json_each(?))
        and o.captured>0 and o.captured<? and i.part='所处环境' and instr(o.original,i.text)>0
        order by o.captured desc, o.source='慢看' desc, o.input_id desc""", (subject, json.dumps(list(frames)), latest['captured']))
    for item in rows:
        frame = item['frame']
        text = item['text'].strip()
        if (not text or text in texts or frames[frame] in photos
                or not independent_view(item['source'], frame, json.loads(item['meta']))):
            continue
        texts.add(text)
        photos.add(frames[frame])
        result.append({'采集': datetime.fromtimestamp(item['captured']).strftime('%Y-%m-%d %H:%M:%S'),
                       '旧图所见': text if len(text) <= 120 else text[:119] + '…'})
        if len(result) == 3:
            break
    return result


def without_visual_condition(text):
    """A greeting or reminder triggered by a future sighting is not a request to look now."""
    return _VISUAL_CONDITION.sub('', text)


def sight_scope(text):
    """Return the time range of an explicit visual question, or '' for normal reading."""
    if room_recall_request(text):
        return ''
    text = without_visual_condition(re.sub(r'\s+', '', text or ''))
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


def _observations(rows, frame=None, *, as_of=None):
    from jshi.vision.store import image_current
    result = []
    for row in rows:
        if frame is not None and (not frame or row.get('frame') != frame):
            continue
        stamp = row.get('captured')
        if row.get('independent') is not True or not row.get('text') or not stamp:
            continue
        if as_of and not image_current(row, as_of):
            continue
        result.append({'来源': row['source'], '采集': datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M:%S'),
                       '所见': row['text']})
    return result


def field_for_question(state, scope, frame=''):
    """Keep long-lived spatial summaries and testimony separate from frame evidence."""
    if not scope:
        history = state.get('past_room_views')
        if history:
            from .field_journal import _place_projection
            _, live = _place_projection(state, state['facts'].items())
            if live.get('location_status') in ('已确认', '视觉暂认'):
                return state, {'房间历史参照（非本帧）': {'对应关系': live['location_status'], '旧图': history}}
        return state, {}
    from .field_journal import _ROOM_KINDS
    from .place_segments import is_place_question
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
        reading['本帧所见'] = _observations(current, frame, as_of=state.get('captured_at')) or '本帧暂无可核对的空间描述'
        reading['本帧依据'] = ('只据本帧所见或本轮实际附上的当前图回答。能看清的先说，'
                             '具体物件或陈设缺少依据时保留不确定。未提到不等于不存在，问法和旧说法都不是目击。')
    if scope != 'current' and earlier:
        if observations := _observations(earlier):
            reading['本段较早所见'] = observations
    # The working card may combine observations with different source times.
    # Retain reference codes for other facts. Never relabel the card as an observation.
    facts = {}
    for code, fact in state['facts'].items():
        if fact['kind'] in _ROOM_KINDS or fact['kind'] == '经过':
            continue
        if fact['kind'] == '疑问' and is_place_question(fact.get('owner'), fact.get('text'), fact.get('details')):
            continue
        # A person can be identified without resending the whole room caption
        # from which the person was originally extracted.
        facts[code] = {k: v for k, v in fact.items() if k not in ('events', 'proof')}
    projected = {**state, 'period': {}, 'facts': facts,
                 'pending': [r for r in state['pending'] if r.get('来源') not in ('快看', '慢看', '固定场景')]}
    # The live overlay can include an earlier frame or a multi-frame summary.
    # Scoped sight questions already have their own verified observations above.
    projected.pop('live_space', None)
    projected.pop('past_room_views', None)
    projected.pop('stated_room', None)
    projected.pop('stated_place', None)
    if scope != 'mixed':
        projected['experience'] = [r for r in state.get('experience', ()) if r.get('档案类型') != '地点']
    return projected, reading
