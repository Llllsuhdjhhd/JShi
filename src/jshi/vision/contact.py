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
