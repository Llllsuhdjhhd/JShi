"""Time-bounded visual attention within one capture."""
from itertools import groupby
import json
from typing import NamedTuple

from jshi.core.media import VISUAL_CONTACT_SECONDS


class PresenceChange(NamedTuple):
    frame: str
    captured: float
    text: str
    present: bool
    since: float


def recent_presence(connection, subject, frame, sample_seconds):
    """Measure changes in who is visible, without inferring identity or physical departure."""
    bound = connection.execute("""select field_stream,captured,rowid from frames where id=? and subject=?
        and source!='photo' and capture_id!=''""", (frame, subject)).fetchone()
    if not bound:
        return None
    # The stream changes when the source switches, including a switch away and back.
    # Keep unmeasured frames in the sequence so a dropped detection breaks the comparison.
    rows = connection.execute("""select f.id,f.captured,
        json_extract(d.data,'$.result.raw_person_count'), json_array_length(v.data,'$.result.faces')
        from frames f left join evidence d on d.frame=f.id and d.module='local_detection'
            and json_extract(d.data,'$.status')='completed'
        left join evidence v on v.frame=f.id and v.module='face' and json_extract(v.data,'$.status')='completed'
        where f.field_stream=? and f.person_sample=1 and (f.captured,f.rowid)<=(?,?)
        order by f.captured desc,f.rowid desc limit 32""", tuple(bound)).fetchall()
    samples = []
    for fid, at, bodies, faces in rows:
        if (bodies is None and not faces) or (samples and not 0 < samples[-1][1] - at <= 2 * sample_seconds):
            break
        samples.append((fid, at, bool(bodies or faces), bool(bodies and faces)))
    previous = change = None
    for present, group in groupby(reversed(samples), key=lambda sample: sample[2]):
        run = list(group)
        # Require two successive measurements, or simultaneous body and face detection.
        if not run[0][3] and len(run) == 1:
            continue
        if previous and previous[-1][2] != present:
            fid, at = (run[0] if run[0][3] else run[1])[:2]
            if present:
                since, end = previous[0][1], previous[-1][1]
                text = (f'此前连续{len(previous)}次采样（跨度{end-since:.0f}秒）未检出人，'
                        '随后镜头内检测到人。')
            else:
                since = previous[-1][1]
                text = f'此前镜头内有人，随后连续2次采样（跨度{at-run[0][1]:.0f}秒）未检出人。'
            change = PresenceChange(fid, at, text, present, since)
        previous = run
    if change and samples[0][2] == change.present and samples[0][1] - change.captured < VISUAL_CONTACT_SECONDS:
        return change
    return None

def visual_cue(environment):
    field = environment.get('field') or {}
    cue = field.get('initiative')
    if cue:
        return cue
    if field and environment.get('reason') == 'initial':
        return '首次观察当前现场'
    if field and environment.get('change_degree') == 'high':
        return '现场出现变化'
    return ''


def contact_context(cue):
    raw = (cue or '').strip()
    if '检测到人' in raw or '入镜' in raw:
        trigger = '人物重新入镜'
        question = '刚有人重新回到镜头前，结合旧环境场与之前聊过的话，现在该如何自然打招呼或接上？'
    elif '首次' in raw:
        trigger = '首次照面'
        question = '刚看清眼前现场，结合画面里是否有人在场，现在是否适合自然打招呼？'
    elif '现场出现变化' in raw:
        trigger = '现场明显变化'
        question = '眼前画面刚发生明显变化，现在是否需要自然反应或确认一下？'
    else:
        trigger = '面向匠石互动'
        question = '对方刚才明显面向我做出了互动举动，我现在该如何得体回应？'
    payload = {
        '触发': trigger,
        '眼前刚发生': raw,
        '当前处境问题': question,
    }
    return (
        '【即时视觉处境问题】'
        + json.dumps(payload, ensure_ascii=False)
        + '\n环境场可能滞后5至15秒，瞬时反应请以本帧所见与待整理证据为准；'
          '结合此前交往判断此刻是否适合自然打招呼或回应，时机不合适选 quiet。'
    )


class ContactContinuity:
    """Forward a new observation for review; the cognitive entry decides its significance."""
    def __init__(self):
        self.scope = None
        self.last_at = 0.
        self.image = None
        self.evidence = ('', '')
        self.reviewed_at = None

    def observe(self, scope, at, *, interaction, question, image):
        if not scope[-1] or (scope == self.scope and at <= self.last_at):
            return ''
        previous = self.evidence if scope == self.scope else ('', '')
        same_image = scope == self.scope and self.image is not None and image == self.image
        if scope != self.scope:
            self.reviewed_at = None
        self.scope, self.last_at, self.image = scope, at, image
        self.evidence = interaction, question
        if same_image:
            return ''
        if interaction and (interaction != previous[0] or self.reviewed_at is None or at - self.reviewed_at >= 12):
            self.reviewed_at = at
            return interaction
        if question and question != previous[1]:
            return '待观察核对：' + question
        return ''
