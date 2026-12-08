"""Associate the original anonymous face only after an attributable spoken answer."""
from dataclasses import dataclass
import re
from time import time

from .evidence import contemporaneous_faces


def asks_identity(text, name):
    # Match a direct identity question, excluding questions about somebody else.
    who = re.escape(name)
    return bool(re.search(rf'(?:^|[，,。！？!?])\s*(?:你(?:就是|是)|是)\s*{who}\s*(?:本人)?[吗嗎么][？?]|'
                          rf'(?:^|[，,。！？!?])\s*{who}[，,]\s*(?:是你|是你本人)[吗嗎么][？?]|(?:^|[，,。！？!?])是你[吗嗎么][，,]\s*{who}[？?]',
                          text, re.I))


_ADDRESSEE_NAME = r'(?:(?:怎么|如何|怎样)称呼[你您]|[你您](?:叫(?:什么|啥)(?:名字)?|怎么称呼|是哪位)|[你您]的(?:名字|姓名|称呼))'
_DIRECT_NAME = re.compile(r'(?:^|[，,。！？!?—])\s*(?:(?:我还不知道|我该|请问|请|方便|能不能|能否|能|可以|可否|再|说一遍|'
                          r'说说|告诉我|一下|请教|该)\s*)*' + _ADDRESSEE_NAME + r'(?:吗|呢|呀|啊|么)?[？?]')
_NAME_REMINDER = re.compile(
    r'(?:^|[，,。！？!?])\s*(?:(?:我)?(?:之前|刚才|先前|刚刚|前面)?(?:我)?问过(?:[你您])?(?:该)?' + _ADDRESSEE_NAME +
    r'[，,]\s*[你您](?:还|仍)?(?:没有|没|未)(?:回(?:答)?我|告诉我|说)|'
    r'(?:[你您](?:还|仍)(?:没有|没|未)(?:告诉我|说)|我还在等[你您](?:告诉我|说))[，,\s]*(?:我)?(?:该)?'
    + _ADDRESSEE_NAME + r')[。！!.？?\s]*$')


def asks_addressee_name(text):
    return bool(_DIRECT_NAME.search(text))


def single_face(store, subject, frame):
    scope = store._brief_scope(subject, frame)
    if not scope:
        return None
    evidence = store.evidence(frame, subject)
    found = []
    for row in evidence:
        if row['status'] != 'completed' or row['observed_at'] != scope['captured']:
            continue
        result = row.get('result') or {}
        if row['module'] == 'local_detection' and (result.get('raw_person_count', 0) > 1 or sum(
                obj.get('class') == 'person' for obj in result.get('detections', ())) > 1):
            return None
        if row['module'] == 'face':
            found.extend(result.get('faces', ()))
    if len(found) != 1:
        return None
    face = found[0]
    if (not face.get('face') or face.get('ambiguous') or face.get('track_disagreement') or face.get('object_id')
            or not re.fullmatch(r'F[0-9]+',face['face'])):
        return None
    return (scope['field_stream'], scope['start_seq']), face['face'], scope['captured']


def answer_samples(store, subject, anchor, utterance, *, open_question):
    start, end = utterance.recorded_start_at_ms, utterance.recorded_end_at_ms
    if not start or not end or start > end:
        return []
    with store.db() as c:
        rows = c.execute("""select f.id,f.captured from frames f join frames bound on bound.id=?
            join live_capture l on l.subject=f.subject and l.capture_id=f.capture_id
            where f.subject=? and f.field_stream=bound.field_stream and f.sample_ready=1
            and f.source!='photo' and (f.captured,f.rowid)<=(bound.captured,bound.rowid)
            and f.captured between ? and ? order by f.captured,f.rowid""",
            (anchor,subject,start/1000-2,end/1000+2)).fetchall()
    if not rows:
        return []
    inside = [r for r in rows if start <= r[1]*1000 <= end]
    if inside or not open_question:
        nearest = min(inside or rows, key=lambda r: abs(r[1] - (start+end)/2000))
        if open_question and len(inside) > 1:
            measured = {r[0]: single_face(store, subject, r[0]) for r in inside}
            if any(not sample for sample in measured.values()) or len({sample[:2] for sample in measured.values()}) != 1:
                return []
            return [(nearest[0], measured[nearest[0]])]
        chosen = [nearest]
    else:
        before = [r for r in rows if r[1]*1000 < start]
        after = [r for r in rows if r[1]*1000 > end]
        if not before or not after:
            return []
        chosen = [before[-1], after[0]]
    return [(r[0], single_face(store,subject,r[0])) for r in chosen]


def name_exchange(store, subject, question, answer, samples):
    if not samples or not all(question.same_encounter(answer, sample) for _, sample in samples):
        return
    exchange = observed_name_exchange(store, subject, answer, samples, question.face)
    if exchange:
        exchange['played'] = question.spoken
        if all(frame != question.frame for frame, _ in samples):
            seen = store.prior_observation(subject, question.frame, independent=True)
            if seen and seen.get('description'):
                exchange['问话时所见'] = seen['description'][:240]
        if question.name:
            exchange['候选称呼'] = question.name
        if question.prior_check:
            exchange['上次待核对的已播原话'] = question.prior_check
        if question.earlier_spoken:
            exchange['此前对同一面孔已播的称呼问题'] = question.earlier_spoken
    return exchange


def observed_name_exchange(store, subject, answer, samples, face):
    observations = []
    bracket = len(samples) == 2
    for i, (frame, sample) in enumerate(samples):
        row = store.prior_observation(subject, frame, independent=True)
        description = (row or {}).get('description', '')
        if not description:
            brief = store.jev_background(subject, frame)
            if not brief or brief['frame'] != frame or brief['kind'] == 'same' or brief['frames'] != [frame]:
                return
            description = brief['text']
        description = description[:480]
        if bracket:
            boundary = answer.recorded_end_at_ms if i else answer.recorded_start_at_ms
            offset = abs(sample[2]-boundary/1000)
            age = '不足0.1秒' if offset < .1 else f'{offset:.1f}秒'
            observations.append(f'录音{"结束后" if i else "开始前"}{age}：{description}')
        else:
            observations.extend(s.strip() for s in re.findall(r'[^。！？!?；;\n]+[。！？!?；;]?', description) if s.strip())
    if observations:
        exchange = {'face_ref': face, 'observations': observations}
        if bracket:
            exchange['timing'] = '两张静态采样分别在录音前后。只有前后具体的交流变化能把这句答话归给眼前人时才确认；不能从这两帧推断嘴形与原话同步。'
        return exchange


@dataclass(frozen=True)
class VisibleIntroduction:
    frame: str
    face: str
    scene: tuple
    frames: tuple[str, ...]


def visible_introduction(store, subject, anchor, utterance):
    """Freeze consecutive singleton samples for this utterance, even without a prior question."""
    samples = answer_samples(store, subject, anchor, utterance, open_question=True)
    if not samples or not all(sample for _, sample in samples):
        return
    frame, (scene, face, captured) = samples[0]
    if any(sample[:2] != (scene, face) for _, sample in samples):
        return
    reference = frame
    if len(samples) == 1:
        with store.db() as db:
            previous = db.execute("""SELECT id FROM frames WHERE subject=? AND field_stream=?
                AND sample_ready=1 AND source!='photo' AND captured>=?
                AND captured<? ORDER BY captured DESC,rowid DESC LIMIT 1""",
                (subject, scene[0], captured-3, captured)).fetchone()
        prior = single_face(store, subject, previous[0]) if previous else None
        if not prior or prior[:2] != (scene, face):
            return
        reference = previous[0]
    exchange = observed_name_exchange(store, subject, utterance, samples, face)
    if exchange:
        exchange['kind'] = 'possible_self_introduction'
        return VisibleIntroduction(reference, face, scene, tuple(f for f, _ in samples)), exchange


@dataclass
class FaceQuestion:
    frame: str
    face: str
    scene: tuple
    owner: str
    name: str
    turn: str | tuple
    created: float
    played: float = 0
    spoken: str = ''
    earlier_spoken: str = ''
    clarification_pending: bool = False
    prior_check: str = ''

    def name_request(self):
        if self.earlier_spoken:
            return self.earlier_spoken
        return next((sentence.strip() for sentence in re.findall(r'[^。！？!?]+[？?]', self.spoken)
                     if asks_addressee_name(sentence) or self.name and asks_identity(sentence,self.name)), '')

    def renewed_by(self, spoken):
        return bool(self.played and _NAME_REMINDER.search(spoken))

    def acknowledge(self, turn, segment, *, finished=False):
        if turn == self.turn and not self.played and finished:
            self.played = time()

    def same_encounter(self, answer, sample):
        start = answer.recorded_start_at_ms
        return bool(self.played and start and self.played <= start / 1000 <= time() <= self.created + 120
                    and not answer.overlap and sample and sample[:2] == (self.scene, self.face)
                    and sample[2] >= self.played and contemporaneous_faces({'captured':sample[2]}, answer))
