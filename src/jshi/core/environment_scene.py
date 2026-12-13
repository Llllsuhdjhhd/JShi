"""Session-local environmental observations. Updating the field never schedules a turn."""
from copy import deepcopy
from dataclasses import replace
from time import time

from jshi.vision.contact_sheet import sample_time
from jshi.vision.jev_field import BRIEF_HEADINGS

from .envelope import SceneUtterance, normalize_envelope_observations


HISTORY = '此前现场发言'
ADDITIONS = '本批输入及新到的材料'


class EnvelopeJournal:
    """Only the session's event loop writes this journal. Workers receive snapshots."""

    def __init__(self):
        self.rows = {}
        self.sequence = 0
        self.revision = 0
        self.covered = {}
        self.view_key = None
        self.version = 0

    def observe(self, utterance, sound='', code_of=None):
        iid = utterance.input_id
        speaker = utterance.speaker
        if not iid or speaker.method in {'voice_scene', 'visual_scene'}:
            return
        previous = self.rows.get(iid)
        if previous:
            # Retrying a judgment must preserve the original attribution and any later correction.
            event = previous['event'].copy()
        else:
            self.sequence += 1
            typed = speaker.method == 'user_selected'
            stamp = utterance.recorded_start_at_ms or (utterance.received_at_ms if typed else None)
            event = {'条目': f'言{self.sequence}', '来源': '键入' if typed else '声音转写',
                     '发生时间': sample_time(stamp / 1000 if stamp else None)}
            if not typed and speaker.status == 'unknown':
                event['声音归属'] = '叠音，归属未分清' if utterance.overlap else '姓名待定'
            if speaker.status in {'recognized', 'introduced', 'confirmed', 'provisional'}:
                event.update(人物=speaker.label, 归属依据=speaker.method, 归属状态=speaker.status)
                if code_of and speaker.object_id:
                    event['人物代号'] = code_of(speaker.object_id, speaker.label)
        if utterance.overlap:
            event.pop('匿名声纹', None)
            event['叠音'] = True
        elif sound and event['来源'] == '声音转写' and not event.get('叠音'):
            event['匿名声纹'] = sound
        if previous and previous['text'] == utterance.text and previous['event'] == event:
            return
        self.revision += 1
        self.rows[iid] = {'event': event, 'text': utterance.text, 'updated': time(), 'revision': self.revision}
        if len(self.rows) > 128:
            oldest = next(iter(self.rows))
            self.rows.pop(oldest)
            self.covered.pop(oldest, None)

    def revise_transcript(self, ids, text, *, unaligned=False):
        # The host has resolved which input IDs the ASR revision replaces.
        # In a cross-speaker revision the text cannot be attributed to any one line.
        if unaligned:
            for iid in ids:
                row = self.rows.get(iid)
                if row and not row['event'].get('转写待重新对齐'):
                    self.revision += 1
                    row['event']['转写待重新对齐'] = True
                    row.update(revision=self.revision, updated=time())
            return
        first = self.rows.get(ids[0])
        if first and (first['text'] != text or first['event'].get('转写待重新对齐')):
            self.revision += 1
            first['event'].pop('转写待重新对齐', None)
            first.update(text=text, revision=self.revision, updated=time())
        for iid in ids[1:]:
            self.rows.pop(iid, None)
            self.covered.pop(iid, None)

    def feedback(self, iid, person, status, reason, source, code='', *, revoked=False):
        row = self.rows.get(iid)
        if not row:
            return
        note = {'人物': person, '状态': status, '依据': reason[:200], '来源': source}
        if code:
            note['人物代号'] = code
        if revoked:
            note['已撤销原标注'] = True
        slot = '复核建议' if source == '人物复核' else '归属更新'
        prior = row['event'].get(slot)
        if prior:
            if {k: v for k, v in prior.items() if k != '获知时间'} == note:
                return
            if prior['来源'] == '人工标注' and not prior.get('已撤销原标注') and source != '人工标注':
                return
        if source == '人工标注':
            row['event'].pop('复核建议', None)
        self.revision += 1
        row.update(revision=self.revision, updated=time())
        row['event'][slot] = {**note, '获知时间': sample_time(row['updated'])}

    def freeze(self, envelope, visual_field, *, sound_code=None, code_of=None):
        if envelope.environment_scene:
            return envelope
        lines = envelope.current_utterances
        if not lines and envelope.source == 'web_text' and envelope.text:
            lines = (SceneUtterance(envelope.text, envelope.speaker, 0, 0, input_id=envelope.input_id,
                                    received_at_ms=envelope.entry_timing.get('received_at_ms')),)
        current = {}
        for n, line in enumerate(lines, 1):
            self.observe(line, sound_code(line) if sound_code else '', code_of)
            current[line.input_id] = n
        cutoff = time() - 90
        recent = {iid: row for iid, row in self.rows.items() if row['updated'] >= cutoff or iid in current}
        visual = {k: v for k, v in (visual_field or {}).items() if k != '待判断的视觉线索'}
        key = ([(iid, row['revision']) for iid, row in recent.items()],
               envelope.visual_field_anchor or envelope.visual_snapshot_id,
               {k: v for k, v in visual.items() if k != '最新采样距今秒数'})
        if key != self.view_key:
            self.version += 1
            self.view_key = deepcopy(key)
        field = {'版本': self.version}
        history, additions = [], []
        for iid, row in recent.items():
            item = deepcopy(row['event'])
            if '归属更新' in item and '人物' in item:
                item['初始归属'] = {k: item.pop(k) for k in ('人物', '人物代号', '归属依据', '归属状态') if k in item}
            if iid in current:
                item['本批序号'] = current[iid]
            else:
                item['原话摘录'] = row['text'][:160]
            if iid in current or self.covered.get(iid) != row['revision']:
                additions.append(item)
            else:
                history.append(item)
            self.covered[iid] = row['revision']
        if history:
            field[HISTORY] = history[-6:]
        if additions:
            field[ADDITIONS] = additions
        if visual:
            field['视觉观察与新采样'] = deepcopy(visual)
        return replace(envelope, environment_scene=field)


# Previous import path used by existing integrations.
EnvironmentScene = EnvelopeJournal


def main_scene(calls, current):
    """Rebind per-gate ordinals after the host combines batches or filters individual lines."""
    positions = {line.input_id: n for n, line in enumerate(current, 1)}
    relevant = [call for call in calls if positions.keys() & set(call.get('input_ids', ()))
                and call.get('environment_scene')]
    if not relevant:
        return {}, None
    scene = deepcopy(relevant[-1]['environment_scene'])
    refs, prior = {}, {}
    for call in relevant:
        ids = call['input_ids']
        for row in call['environment_scene'].get(ADDITIONS, ()):
            n = row.get('本批序号')
            if n and 1 <= n <= len(ids):
                refs[row['条目']] = ids[n - 1]
                if ids[n - 1] in positions:
                    prior[row['条目']] = row
    additions = []
    history = []
    for section, output in ((HISTORY, history), (ADDITIONS, additions)):
        for row in scene.pop(section, []):
            ref = row['条目']
            if refs.get(ref) in positions:
                prior[ref] = row
            elif '本批序号' not in row:
                output.append(row)
    for ref, row in sorted(prior.items(), key=lambda item: positions[refs[item[0]]]):
        row = {k: v for k, v in row.items() if k != '原话摘录'}
        additions.append({**row, '本批序号': positions[refs[ref]]})
    if history:
        scene[HISTORY] = history
    if additions:
        scene[ADDITIONS] = additions
    return scene, relevant[-1]


def subject_scene(scene):
    """Present frozen observations as text. Attached images travel in separate input parts."""
    result = dict(normalize_envelope_observations(scene))
    if '视觉观察与新采样' in result:
        visual = dict(result.pop('视觉观察与新采样') or {})
        if older := _earlier_quick_look(visual):
            visual[older] = {'采样时所见': visual[older], '此后的画面': '本条没有后续观察，无法判断是否变化或变成什么样。'}
        result['视觉观察文字'] = visual
    for section in (HISTORY, ADDITIONS):
        if section in result:
            result[section] = [{k: v for k, v in row.items() if k != '复核建议'} for row in result[section]]
    return result


def _earlier_quick_look(field):
    if field.get('较早采样的快看结果'):
        return '较早采样的快看结果'
    if field.get('快看结果') and (field.get('背景依据') or {}).get('范围') == '截至较早采样':
        return '快看结果'
    return ''


def subject_quick_look_scope(field):
    """Report the quick look's own coverage, independently of other cues or attachments."""
    scope = (field.get('背景依据') or {}).get('范围')
    unlabelled = field.get('快看结果')
    if _earlier_quick_look(field):
        return '信封中的快看止于较早采样'
    if any(field.get(key) for key in BRIEF_HEADINGS.values()) or (unlabelled and scope == '包含本次最新采样'):
        return '信封中的快看涵盖本次最新采样'
    return ''


def dedup_envelope_scene(scene, *, has_environment_field=False, scene_texts=()):
    """Drop envelope history entries already carried by the EnvironmentField or scene text."""
    if not isinstance(scene, dict) or not scene:
        return {}
    out = dict(scene)
    if HISTORY in out and (has_environment_field or scene_texts):
        normalized_texts = [
            ' '.join(str(t).split())
            for t in scene_texts
            if isinstance(t, str) and t.strip()
        ]
        kept = []
        for row in out[HISTORY]:
            if not isinstance(row, dict):
                continue
            attr_update = row.get('归属更新')
            is_manual_update = isinstance(attr_update, dict) and attr_update.get('来源') == '人工标注'
            if is_manual_update or '复核建议' in row:
                kept.append(row)
                continue
            if not has_environment_field:
                quote = ' '.join(str(row.get('原话摘录') or '').split())
                if quote and not any(quote in t for t in normalized_texts):
                    kept.append(row)
        if kept:
            out[HISTORY] = kept
        else:
            out.pop(HISTORY, None)
    if set(out.keys()) <= {'版本'}:
        return {}
    return out
