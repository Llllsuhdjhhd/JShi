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
    recognized_again: bool = False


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


def recognized_return(connection, subject, frame, sample_seconds):
    """A particular person can come back while other bodies remain in view."""
    from .faces import _face_overlap

    # Read just this live capture, newest first. The usual case stops at the
    # preceding measurement because the same body is still visible.
    rows = connection.execute("""select f.id, f.captured,
        json_extract(d.data,'$.result.raw_person_count'),
        json_extract(d.data,'$.result.detections'), json_extract(v.data,'$.result.faces')
        from frames anchor join frames f on f.field_stream=anchor.field_stream
            and f.capture_id=anchor.capture_id and f.subject=anchor.subject and f.source=anchor.source
        left join evidence d on d.frame=f.id and d.module='local_detection'
            and json_extract(d.data,'$.status')='completed'
        left join evidence v on v.frame=f.id and v.module='face'
            and json_extract(v.data,'$.status')='completed'
        where anchor.id=? and anchor.subject=? and anchor.source!='photo' and anchor.capture_id!=''
          and f.person_sample=1 and f.captured>=anchor.captured-60
          and (f.captured,f.rowid)<=(anchor.captured,anchor.rowid)
        order by f.captured desc,f.rowid desc limit 320""", (frame, subject))
    candidates = {}
    missing = []
    previous = None
    for fid, at, count, detections, raw_faces in rows:
        # The ordinary empty-to-occupied transition has its own signal. An
        # incomplete measurement cannot show that a specific track was absent.
        if not count or not detections or (previous is not None and not 0 < previous-at <= 2*sample_seconds):
            return None
        bodies = {p['track']: p['box'] for p in json.loads(detections)
                  if p.get('class') == 'person' and p.get('track') is not None and len(p.get('box') or ()) == 4}
        if len(bodies) != count:
            return None
        faces = json.loads(raw_faces or '[]')
        confirmed = {p['object_id']: p for p in faces
                     if p.get('object_id') and p.get('face') and p.get('track') in bodies
                     and p.get('identity_status') == 'confirmed' and p.get('basis') != '人体轨迹延续'
                     and not p.get('ambiguous') and not p.get('track_disagreement')
                     and sum(other.get('object_id') == p['object_id'] for other in faces) == 1}
        if previous is None:
            if fid != frame or not confirmed:
                return None
            now = at
            candidates = {owner: (p, bodies[p['track']]) for owner, p in confirmed.items()}
        else:
            for owner, (current, box) in list(candidates.items()):
                if owner in confirmed:
                    # Require a sustained gap, not a single missed frame or a
                    # turned head. Track numbers may be reused or reassigned.
                    prior_track = confirmed[owner]['track']
                    if (len(missing) >= 2 and now - missing[-1][0] >= 1
                            and all(prior_track not in tracks for _, tracks in missing)):
                        span = missing[0][0] - missing[-1][0]
                        text = (f'同一镜头此前已认出本帧{current["face"]}对应的人。随后连续{len(missing)}次采样'
                                f'（跨度{span:.1f}秒）未见此人的身体轨迹，仍有其他人体检测。'
                                '本帧人脸再次确认是同一人，有重新入镜的依据。')
                        return PresenceChange(frame, now, text, True, at, recognized_again=True)
                    del candidates[owner]
                elif (current['track'] in bodies or not raw_faces
                      or any(p.get('object_id') == owner for p in faces)
                      or any(_face_overlap(box, other) >= .12 for other in bodies.values())):
                    # A replacement track in the same position could be the
                    # original person with a new tracker ID.
                    del candidates[owner]
            if not candidates:
                return None
            missing.append((at, bodies))
        previous = at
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


def contact_context(cue, *, presence_change='', initial=False, changed=False):
    raw = (cue or '').strip()
    if presence_change in ('detected', 'recognized_again'):
        trigger = '人物重新入镜'
        question = '刚有人重新回到镜头前，结合旧环境场与之前聊过的话，现在该如何自然打招呼或接上？'
    elif presence_change == 'not_detected':
        trigger = '未检测到人'
        question = '结合本次采样和交往经过，能确认什么变化，对当前交谈有什么影响？'
    elif initial:
        trigger = '首次照面'
        question = '刚看清眼前现场，结合画面里是否有人在场，现在是否适合自然打招呼？'
    elif changed:
        trigger = '现场明显变化'
        question = '眼前画面刚发生明显变化，现在是否需要自然反应或确认一下？'
    else:
        trigger = '现场观察'
        question = '结合现场和此前交谈，谁在向谁表达，这次观察是否需要回应？'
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
