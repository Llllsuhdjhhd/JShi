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
        if row['module'] == 'local_detection' and sum(
                obj.get('class') == 'person' for obj in result.get('detections', ())) > 1:
            return None
        if row['module'] == 'face':
            found.extend(result.get('faces', ()))
    if len(found) != 1:
        return None
    face = found[0]
    if (not face.get('face') or face.get('ambiguous') or face.get('object_id')
            or not re.fullmatch(r'F[0-9]+',face['face'])):
        return None
    return (scope['field_stream'], scope['start_seq']), face['face'], scope['captured']


def answer_sample(store, subject, anchor, utterance):
    start, end = utterance.recorded_start_at_ms, utterance.recorded_end_at_ms
    if not start or not end or start > end:
        return None
    with store.db() as c:
        row = c.execute("""select f.id from frames f join frames bound on bound.id=?
            join live_capture l on l.subject=f.subject and l.capture_id=f.capture_id
            where f.subject=? and f.field_stream=bound.field_stream and f.sample_ready=1
            and f.source!='photo' and (f.captured,f.rowid)<=(bound.captured,bound.rowid)
            and f.captured between ? and ? order by abs(f.captured-?),f.rowid desc limit 1""",
            (anchor,subject,start/1000-2,end/1000+2,(start+end)/2000)).fetchone()
    if row:
        return row[0], single_face(store,subject,row[0])


@dataclass
class FaceQuestion:
    frame: str
    face: str
    scene: tuple
    owner: str
    name: str
    turn: str
    created: float
    played: float = 0

    def acknowledge(self, turn, segment):
        if turn == self.turn and asks_identity(segment, self.name) and not self.played:
            self.played = time()

    def accepts(self, answer, owner, sample):
        start = answer.recorded_start_at_ms
        if (not self.played or not start or not self.played <= start / 1000 <= time() <= self.created + 120
                or answer.overlap or owner != self.owner or not sample or sample[:2] != (self.scene, self.face)
                or sample[2] < self.played or not contemporaneous_faces({'captured':sample[2]}, answer)):
            return False
        name = re.escape(self.name)
        return bool(re.fullmatch(rf'(?:是我(?:本人)?[，,、\s]*(?:我是)?(?:{name})?|(?:对[，,、\s]*)?我是{name})[。！!.\s]*',
                                 answer.text.strip(), re.I))
