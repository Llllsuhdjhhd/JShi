"""Time-bounded visual attention within one capture."""

def visual_cue(environment):
    field = environment.get('field') or {}
    cue = field.get('initiative')
    if cue:
        return cue
    if field and environment.get('reason') == 'initial':
        return '首次观察当前现场'
    if field and environment.get('change_degree') in ('medium', 'high'):
        return '现场出现变化'
    return ''


def contact_context(cue):
    return '现场观察线索：' + cue + '。结合此前互动、当前人物与环境，自行判断此刻是否参与以及如何表达。'


class ContactContinuity:
    def __init__(self):
        self.scope = None
        self.contact = None
        self.first = self.last = 0.
        self.reviewed_at = None

    def observe(self, scope, at, cue, detections, has_previous):
        tracks = [d.get('track') for d in detections if d.get('class') == 'person']
        track = tracks[0] if len(tracks) == 1 else None
        key = (cue, track)
        if scope == self.scope and at <= self.last:
            return ''
        if scope != self.scope or key != self.contact or at-self.last > 8:
            self.first, self.reviewed_at = at, None
        self.scope, self.contact, self.last = scope, key, at
        if not scope[-1] or (self.reviewed_at is not None and at-self.reviewed_at < 12):
            return ''
        if cue == '看向镜头' and at-self.first >= 3:
            cue = ('同一人物在相隔数秒的采样中多次看向镜头' if track is not None
                   else '同一取景中多次有人看向镜头，是否同一人待核对')
        elif cue not in ('朝镜头挥手', '朝镜头微笑') and not (cue == '近距离相遇' and has_previous):
            return ''
        self.reviewed_at = at
        return cue
