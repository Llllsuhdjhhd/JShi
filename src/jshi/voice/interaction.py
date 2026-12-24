"""JEV feedback grounded in completed playback, not generated intentions."""
from collections import deque
from threading import RLock
import re
from time import time


_INVITATION = re.compile(
    r'(?:^|[，,。！、\s])(?:那就|还|就|这就)?'
    r'(?:(?:得|需要|要靠|请|麻烦)(?:你|您)?(?:来|再|直接)?|(?:你|您)(?:来|再|直接|能不能|能))'
    r'(?:告诉我|跟我说说|给我讲讲|说说|讲讲)'
    r'|(?:^|[，,。！、\s])(?:请|你|您)?告诉我(?:这|那|你|您|吧)')


_PLACE = r'(?:哪(?:里|儿|个地方)?|什么地方|什么地点)'
_HERE = r'(?:这[里儿]?(?:是|在)|(?:(?:你|您|我们|咱们)(?:现在|此刻)?|现在|此刻)(?:身处|在))'
_PLACE_QUESTION = re.compile(
    r'(?:那|那么|请问)?(?:(?:你|您)?(?:还)?(?:知道|记得|认得|能认出|能看出))?'
    + _HERE + _PLACE + r'(?:吗|呢|啊|呀|么)?')


def current_place_question(text, names=()):
    """Only a standalone question about here. Leave other referents to JEV."""
    words = re.sub(r'[\s，,。.!！?？]', '', text)
    for name in names:
        if isinstance(name, str) and name and words.startswith(name):
            words = words[len(name):]
            break
    return bool(_PLACE_QUESTION.fullmatch(words))


_VISUAL_GROUNDING = re.compile(
    r'(?:'
    r'(?:周围|旁边|身后|背后|屋里|房间里?|这间房|这个房间|墙上|桌上|天花板|头顶|门口|镜头里|画面里|图[片里]|照片里|屏幕里)'
    r'|(?:(?:现在|此刻|刚才|到底)?(?:看到|看见|看得见|看得到|认得|认出)(?:了)?(?:吗|没有|啥|什么|这里|这儿|我|他|她))'
    r'|(?:(?:你|帮我)?(?:看看|看一下|瞧瞧|看一眼)(?:我|这里|这儿|周围|后面|前面|手里|脸上|这个|那个|画面|照片|图片))'
    r'|(?:(?:我|他|她)(?:手里|脸上|头上|身上|现在)(?:拿|戴|穿|做|是|有).{0,6}(?:什么|啥|吗|样|表情|动作|颜色))'
    r'|(?:什么表情|表情是什么|什么颜色|长什么样|这是什么(?:东西|地方|房间|字|图|照片))'
    r')'
)


def requires_visual_grounding(text, names=()):
    """Return True when answering reliably requires inspecting the live image/scene."""
    raw = str(text or '').strip()
    if not raw:
        return False
    if current_place_question(raw, names):
        return True
    words = re.sub(r'[\s，,。.!！?？]', '', raw)
    for name in names:
        if isinstance(name, str) and name and words.startswith(name):
            words = words[len(name):]
            break
    return bool(_VISUAL_GROUNDING.search(words))


_PERSON_REQUEST = re.compile(
    r'(?:那|那么)?(?:请|麻烦)?(?:你要)?(?:你|您)?(?:要|得|帮我|能不能|一定要)?'
    r'(?:把(?:他|她|它|这位|那位|[这那]个人)记住|记住(?:他|她|这位|那位|[这那]个人)(?:的(?:名字|长相|样子))?)'
    r'(?:吧|啊|呀|好吗|好不好|行不行|可以吗)?')
_INTRODUCTION = re.compile(
    r'(?:他|她|这位|那位|[这那]个人)(?:就是|叫|叫做|的名字是)'
    r'(?!很|太|有点|不|这么|那么|什么|怎么|一个)(?:[\u3400-\u9fff]{2,4}|[A-Za-z]{2,24})')


def explicit_person_review(text, names=()):
    """Hold speculative speech for standalone introductions and requests to remember.

    Never extract a name or bind a face from these patterns. Contextual cases
    (including references across turns) are for the entry model to interpret.
    """
    words = re.sub(r'[\s，,。.!！?？]', '', text)
    for name in names:
        if isinstance(name, str) and name and words.startswith(name):
            words = words[len(name):]
            break
    return bool(_PERSON_REQUEST.fullmatch(words) or _INTRODUCTION.fullmatch(words))


def asks_for_place(text):
    """A request for the name of this place, including an invitation without a '?'."""
    invited = _INVITATION.search(text)
    return bool((invited or re.search(r'[？?]', text)) and (
        re.search(r'(?:这[里儿]?(?:是|在)|(?:我们|咱们)(?:现在)?在|(?:^|[，。]|具体)在)'
                  + _PLACE + r'(?=[呢啊呀吗吧么，。！？!?]|$)', text)
        or invited and re.search(r'具体地点|这里的名字', text)))


def repeats_pending_place_request(material, spoken):
    waiting = material.get('正在等对方回应')
    recent = material.get('近期已播问题与随后回应')
    if not waiting or not recent or not spoken:
        return False
    last = recent[-1]
    return (last.get('已播问题') == waiting.get('已播问题') and last.get('距今秒数', float('inf')) <= 20
            and asks_for_place(last.get('已播问题', '')) and asks_for_place(spoken))


class InteractionFeedback:
    def __init__(self, *, clock=time):
        self.clock = clock
        self.lock = RLock()
        self.questions = deque(maxlen=8)
        self.notes = deque(maxlen=2)

    def played(self, reply_id, segment, text, targets, input_ids=()):
        if not (re.search(r'[？?]|怎么称呼|如何称呼|请告诉我|能否|是否', text) or _INVITATION.search(text)):
            return
        with self.lock:
            key = f'{reply_id}:{segment}'
            if any(row['id'] == key for row in self.questions):
                return
            self.questions.append({'id': key, 'reply_id': reply_id, 'segment': segment,
                'text': text[:240], 'target_ids': list(targets), 'input_ids': list(input_ids),
                'at_ms': self.clock()*1000, 'state': 'awaiting_answer', 'basis': '播放器确认完整播出'})

    def incoming(self, input_id, actor_id, text, *, directed, received_at_ms=None):
        if not directed:
            return
        at = received_at_ms if received_at_ms is not None else self.clock()*1000
        with self.lock:
            for row in self.questions:
                if (row['state'] == 'awaiting_answer' and 0 <= at-row['at_ms'] <= 120000
                    and actor_id in row['target_ids']):
                    row.update(state='possible_answer_received', answer_input_id=input_id,
                               answer_text=text[:160], answer_at_ms=at)

    def main(self, input_ids, note):
        with self.lock:
            for row in self.questions:
                if row.get('answer_input_id') in input_ids:
                    row['state'] = 'answer_candidate_processed'
                    row['processed_at_ms'] = self.clock()*1000
            if note:
                self.notes.append({'text': note[:120], 'input_ids': list(input_ids),
                                   'at_ms': self.clock()*1000, 'basis': '主流程短评，未对外说出'})

    def snapshot(self, *, cutoff_ms=None):
        now = self.clock()*1000
        cutoff = min(now, cutoff_ms) if cutoff_ms is not None else now
        with self.lock:
            questions = []
            for row in self.questions:
                if not 0 <= cutoff-row['at_ms'] <= 120000:
                    continue
                copy = dict(row)
                if copy.get('answer_at_ms', 0) > cutoff:
                    copy = {k:v for k,v in copy.items() if not k.startswith('answer_')}
                    copy['state'] = 'awaiting_answer'
                elif copy.get('processed_at_ms', 0) > cutoff:
                    copy.pop('processed_at_ms', None)
                    copy['state'] = 'possible_answer_received'
                questions.append(copy)
            return {'questions': questions, 'unfinished_notes': [dict(row) for row in self.notes
                    if 0 <= cutoff-row['at_ms'] <= 120000],
                    'rule': '回答候选不等于已解决；对话接续不证明姓名；短评不是人物原话或新的声音证据'}
