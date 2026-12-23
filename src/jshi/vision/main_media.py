"""Select original images once per cognition context; commit only after success."""
import base64
from hashlib import sha256
from threading import RLock
from time import monotonic


def map_picture(pictures, ref, role, *, frame='', target='', region=None, captured=None):
    """Keep the source of each attachment outside the request sent to the model."""
    if pictures is None:
        return
    sources = pictures.setdefault(ref, [])
    source = dict(ref=ref, role=role, frame=frame, target=target,
                  region=list(region) if region is not None else None, captured=captured)
    if source not in sources:
        sources.append(source)


def sent_pictures(parts, pictures):
    """Use the final request bytes. One attachment can represent multiple source frames."""
    for part in parts:
        if part.get('kind') != 'image':
            continue
        url = part.get('image_url') or ''
        if not url.startswith('data:image/') or ';base64,' not in url:
            continue
        sources = pictures.get(part.get('reference'))
        if sources:
            data = base64.b64decode(url.partition(';base64,')[2], validate=True)
            for source in sources:
                yield {**source, 'data': data}


class MainImageGate:
    def __init__(self):
        self.seen = {}
        self.lock = RLock()
        self.last_recalled = {}

    def prepare(self, parts, *, subject, context, allowed, store, force=False, recalled_allowed=False,
                delivered_overviews=None, delivered_recent=None, max_images=None, pictures=None):
        selected, tokens, references = [], [], []
        local = {}
        used_bytes = 0
        omitted = []
        with_memory = any(p.get("role") == "memory_overview" for p in parts)
        with self.lock:
            seen = self.seen.get((subject, context), set())
            for part in parts:
                if part.get('kind') != 'image':
                    selected.append(part)
                    continue
                role = part.get('role', 'current')
                historical = role in {'memory_overview', 'memory_crop'}
                if not (recalled_allowed if historical else allowed):
                    continue
                reference = part.get('reference', '')
                try:
                    if historical and reference:
                        data = store.memory_view(subject, reference, part.get('target',''), part.get('region'))
                    elif reference:
                        data = store.image(reference, subject)
                    else:
                        url = part.get('image_url', '')
                        if not url.startswith('data:image/') or ';base64,' not in url:
                            continue
                        data = base64.b64decode(url.split(';base64,', 1)[1], validate=True)
                except (KeyError, ValueError):
                    if historical:
                        omitted.append((part.get('label') or '历史画面') + '：像素不可用')
                    continue
                token = sha256(data).hexdigest()
                label = part.get('label') or '当前画面'
                if historical:
                    label = f"{label} · 回忆画面 · {part['time_label']}"
                recipients = delivered_overviews if role=='memory_overview' else delivered_recent if role=='recent' else None
                duplicate = local.get(token)
                if duplicate is None:
                    if role=='current' and token in seen and not (force or with_memory):
                        continue
                    if max_images is not None and len(local) >= max_images:
                        omitted.append(label + '：本轮图片已达上限')
                        continue
                    if used_bytes + len(data) > store.config.main_image_bytes:
                        omitted.append(label + '：图片预算已满')
                        continue
                if recipients is not None:
                    if role == 'recent':
                        alias = f'V{len(recipients) + 1}'
                        label = f'{alias} · {label}'
                        part = {**part, 'view_code': alias}
                    recipients.append(part)
                ref = duplicate['reference'] if duplicate is not None else f'M{len(local)+1}'
                map_picture(pictures, ref, role, frame=reference, target=part.get('target', ''),
                             region=part.get('region'), captured=part.get('handoff_at', part.get('captured')))
                if duplicate is not None:
                    if label not in duplicate['label']:
                        duplicate['label'] += ' / ' + label
                    continue
                used_bytes += len(data)
                if role=='current':
                    tokens.append(token)
                if reference and role=='current':
                    references.append(reference)
                selected.append({'kind':'image', 'reference':ref, 'label':label, 'role':role,
                                 'image_url':'data:image/jpeg;base64,' + base64.b64encode(data).decode()})
                local[token] = selected[-1]
        if omitted:
            selected.append({'kind':'media_status','text':'本次未附图：'+'；'.join(omitted)})
        return tuple(selected), tuple(tokens), tuple(references)

    def remember_recall(self, key, overviews):
        if isinstance(overviews, dict):
            overviews = (overviews,)
        by_frame = {p['reference']: dict(p) for p in overviews or ()}
        with self.lock:
            now = monotonic()
            self.last_recalled = {k:v for k,v in self.last_recalled.items() if now-v[0]<=60}
            if by_frame:
                self.last_recalled[key] = (now, tuple(by_frame.values()))
            else:
                self.last_recalled.pop(key, None)

    def recall_followups(self, key):
        with self.lock:
            saved = self.last_recalled.get(key)
            if not saved or monotonic() - saved[0] > 60:
                return ()
            return tuple(dict(part) for part in saved[1])

    def recall_followup(self, key):
        views = self.recall_followups(key)
        return views[0] if len(views) == 1 else None

    def commit(self, subject, context, tokens):
        with self.lock:
            self.seen.setdefault((subject, context), set()).update(tokens)

    def reset(self, subject, context):
        with self.lock:
            self.seen.pop((subject, context), None)
            for key in list(self.last_recalled):
                if key[:2] == (subject, context):
                    del self.last_recalled[key]


FOCUS_ACTIONS = {'细看视觉焦点': '当前全图', '细看前帧焦点': '最近的参照图', '细看前图': '前图'}


def focus_save_hint(frames):
    hints = []
    if '细看视觉焦点' in frames:
        hints.append('若需留存当前图的局部，用“保留视觉焦点 x1 y1 x2 y2 目标”。')
    if any(key.startswith('细看前图 ') for key in frames):
        hints.append('若需留存所选前图的局部，用“保留前图 V号 x1 y1 x2 y2 目标”。')
    return ''.join(hints)


def focus_hint(frames):
    options = []
    if '细看视觉焦点' in frames:
        options.append('“细看视觉焦点 x1 y1 x2 y2 目标”（当前全图）')
    has_recent = any(key.startswith('细看前图 ') for key in frames)
    if has_recent:
        options.append('“细看前图 V号 x1 y1 x2 y2 目标”（任选一张带 V 号的前图）')
    text = '需要先看清局部再回答时，本次只给一个 embodied 动作：' + ' 或 '.join(options) + '。坐标相对所指全图，左上到右下为0到1。'
    return {'kind': 'media_status', 'focus_hint': True, 'text': text + focus_save_hint(frames)}


def focus_feedback(parts, response, frames, store, subject, *, pictures=None):
    """Return one follow-up input for a pure inspection, bound to the presented frame."""
    from datetime import datetime

    items = response.response_plan.items
    if len(items) != 1 or items[0].channel != 'embodied' or response.tool_intent:
        return None
    command, _, args = items[0].text.strip().partition(' ')
    if command not in FOCUS_ACTIONS:
        return None
    inputs = [part for part in parts if not part.get('focus_hint')]
    action = command
    label = FOCUS_ACTIONS[command]
    if command == '细看前图':
        code, _, args = args.strip().partition(' ')
        action += ' ' + code
        label += ' ' + code
    fields = args.split(maxsplit=4)
    try:
        if action not in frames:
            raise ValueError('所指全图本轮未提供')
        if len(fields) != 5 or len(fields[-1]) > 80:
            raise ValueError('焦点区域或目标无效')
        box = [float(v) for v in fields[:4]]
        crop, captured = store.focus_detail(subject, frames[action], box)
        # The shared image budget applies to each request, including repeated pixels.
        used = sum(len(base64.b64decode(part['image_url'].partition(',')[2]))
                   for part in inputs if part.get('kind') == 'image' and part.get('image_url'))
        if used + len(crop) > store.config.main_image_bytes:
            raise ValueError('本轮图片预算不足')
    except (KeyError, ValueError) as exc:
        inputs.append({'kind': 'media_status', 'text': f'本次细看未取得局部：{exc.args[0]}。请按已有材料回应原问题。'})
    else:
        when = datetime.fromtimestamp(captured).astimezone().strftime('%Y-%m-%d %H:%M:%S')
        ref = f"M{1 + sum(p.get('kind') == 'image' for p in inputs)}"
        map_picture(pictures, ref, 'focus_detail', frame=frames[action], target=fields[4],
                     region=box, captured=captured)
        inputs.append({'kind': 'image', 'role': 'focus_detail', 'reference': ref,
                       'label': f'{label}的局部（{fields[4]}），拍摄于{when}，与对应全图为同一帧。',
                       'image_url': 'data:image/jpeg;base64,' + base64.b64encode(crop).decode()})
        inputs.append({'kind': 'media_status', 'focus_feedback': True, 'text': '本轮细看已完成，请结合局部和全图回应原问题。' + focus_save_hint(frames)})
    return tuple(inputs)
