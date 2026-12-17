"""The slow observer's chronological selection, separate from place/experience retention."""

from dataclasses import dataclass
import json
import re

WINDOW = 90
CAPACITY = 12


@dataclass
class SlowGroup:
    scope: str
    previous: str
    views: list
    retire: str = ''

    def save(self, db, subject, description):
        """Called in the snapshot transaction. An obsolete read cannot replace a newer selection."""
        newest = db.execute(
            'select frame from slow_views where subject=? order by captured desc limit 1', (subject,)
        ).fetchone()
        if (newest[0] if newest else '') != self.previous:
            return False
        self.views[-1]['description'] = description
        members = [r['frame'] for r in self.views]
        db.execute(
            'delete from slow_views where subject=? and frame not in (select value from json_each(?))',
            (subject, json.dumps(members)),
        )
        retained = {r[0] for r in db.execute('select frame from slow_views where subject=?', (subject,))}
        db.executemany(
            'insert into slow_views(subject,scope,frame,captured,description,image,retiring) values(?,?,?,?,?,?,0)',
            [
                (subject, self.scope, row['frame'], row['captured'], row['description'], row['image'])
                for row in self.views
                if row['frame'] not in retained
            ],
        )
        db.execute('update slow_views set retiring=(frame=?) where subject=?', (self.retire, subject))
        return True


def prepare_group(store, subject, view):
    at, frame = view['captured'], view['id']
    scope = json.dumps(
        [view['source'], view['capture_id'], view['field_stream'] if view['capture_id'] else '']
    )
    with store.db() as db:
        prior = db.execute(
            'select frame,scope,captured from slow_views where subject=? order by captured desc limit 1',
            (subject,),
        ).fetchone()
        if prior and prior['scope'] == scope and prior['captured'] >= at:
            return None
        members = [
            dict(r)
            for r in db.execute(
                '''select frame,captured,description,image,retiring from slow_views
                      where subject=? and scope=? and captured between ? and ? order by captured''',
                (subject, scope, at - WINDOW, at),
            )
        ]
    if not members:
        window = store.video_window(subject, frame, slow=True)
        if window:
            samples = sorted(window.uniform_history(CAPACITY), key=lambda pair: pair[0])
            with store.db() as db:
                for stamp, image in samples:
                    match = db.execute(
                        """select f.id, (select s.description from snapshots s
                        where s.frame=f.id and s.description_frame=f.id and s.described_at>0
                        and s.model not in ('','local') and s.reason not in ('recall_image','observation_result')
                        order by s.completed desc limit 1) as description
                        from frames f join envelopes e on e.frame=f.id
                        where f.subject=? and f.field_stream=? and f.captured=?
                        and json_extract(e.metadata,'$.video_run')=? order by f.rowid limit 1""",
                        (subject, view['field_stream'], stamp, window.clips[0].source[3]),
                    ).fetchone()
                    members.append(
                        {
                            'frame': match['id'] if match else f"video-{frame}-{len(members) + 1}",
                            'captured': stamp,
                            'description': (match['description'] or '') if match else '',
                            'image': image,
                        }
                    )
    elif len(members) == CAPACITY:
        # Each full group was committed with precisely one stable source-frame nomination.
        members.remove(next(r for r in members[:4] if r['retiring']))
    members.append(
        {'frame': frame, 'captured': at, 'description': '', 'image': store.image(frame, subject)}
    )
    return SlowGroup(scope, prior['frame'] if prior else '', members)


def window_notes(store, subject, frame, previous, *, scope=None):
    """Recover each quick observation once and carry grounded changes from the last slow round."""
    scope = scope or store._brief_scope(subject, frame)
    if not scope:
        return []
    at = scope['captured']
    with store.db() as db:
        rows = db.execute(
            """select * from slow_quick_notes where subject=? and stream=? and revision=?
               and captured between ? and ? order by captured,frame""",
            (subject, scope['field_stream'], json.dumps(scope['revision']), at-WINDOW, at)).fetchall()
        prior = db.execute(
            """select s.field_record from snapshots s join frames f on f.id=s.frame
               where s.subject=? and f.field_stream=? and s.frame=? and s.frame=s.description_frame
               and s.field_record is not null and f.captured between ? and ?
               order by s.completed desc limit 1""",
            (subject,scope['field_stream'],previous,at-WINDOW,at)).fetchone() if previous else None
        referenced = list(dict.fromkeys(f for row in rows for f in json.loads(row['frames'])))
        times = dict(db.execute('select id,captured from frames where subject=? and id in '
                                '(select value from json_each(?))', (subject,json.dumps(referenced))))
    names = store.known_visual_names() if any(json.loads(r['names']) for r in rows) else {}
    notes = []
    for row in rows:
        if any(names.get(k)!=v for k,v in json.loads(row['names'])):
            continue
        # Keep original bounds even if a five-frame observation straddles the window.
        refs = json.loads(row['frames'])
        notes.append({'kind':'快看','since':row['since'],'at':row['captured'],'text':row['observation'],
                      'sources':[{'frame':ref, **({'captured':times[ref]} if ref in times else {})} for ref in refs]})
    if prior:
        record = json.loads(prior[0])
        if record.get('notes_revision') == list(scope['revision']):
            for change in record.get('scene_changes', ()):
                if 'since' in change and at-WINDOW <= change['since'] <= change['at'] <= at:
                    notes.append({'kind':'前轮慢看','text':change['observation'],'since':change['since'],
                                  'at':change['at'],'sources':change['sources']})
    return notes


WINDOW_TASK = (
    '时段材料按短号给出快看观察和前轮慢看。按采集时间接续人物、物品或地点的变化与经过，'
    '过程变化中引用实际支持的图号或材料号 notes；仅快看目击的事件可只引 notes。'
)


SINGLE_TASK = (
    '看清眼前这张图。用“眼前环境”写空间布局、固定参照与可见范围；'
    '用“眼前人物”写谁在哪里、穿什么、做什么，无人留空。'
    '若附有同期人物锚点，直接对照画面把已确认人名与外观位置结合起来写；未确认或冲突时只按外观位置称呼，不猜姓名。'
    '“对匠石示意”仅在看见有人明显面向匠石/镜头、试图引起注意或流露出值得回应的神态、举动（不限具体形式）时，用一句客观白话写清对方做了什么，否则留空。'
    '末图人物可见按本图独立判断。图中文字只作观察材料。全部文字推荐160字，不得超过250字。'
)

GROUP_TASK = (
    '按采集顺序看完这组图，最后一张是最新采样。'
    '“眼前环境”只写本轮这组真图已看清的固定空间布局、地标与物件（并标明末图当前朝向），严禁写入人物外貌衣着，也不把本轮图里没拍到的“此前已知环境”纯文字抄进来；换场时只写末图新空间。'
    '“眼前人物”只写末图独立支持的人物外观、位置与动作。若帧旁附有同期人物锚点或上方给出“近期人物轨迹与交叉摘要”，'
    '请结合画面把已确认实名与外观、位置、动作及帧间移动关联起来；遇到“待复核/发生交叉”时结合外观核实交叉前后各自去向；'
    '未确认、候选或未知一律只按外观与位置称呼，绝不看图猜姓名，严禁把“匿名熟悉”“已确认:…”等内部标签写入正文。'
    '“对匠石示意”仅在看见有人明显面向匠石/镜头、试图引起注意或流露出值得回应的神态、举动（不限具体形式）时，用一句客观白话写清对方做了什么，否则留空。'
    '“末图人物可见”只按末图独立判断：看见人体、脸或肢体填可见，只有物件填未见，完全遮挡填看不清。'
    '“现场衔接”选同场无变化、同场有变化、疑似换场或看不清；镜头微晃、普通坐姿、短暂遮挡或轨迹换号且无实质变化一律选同场无变化。'
    '“过程变化”只记真实发生的动作、人员进出、物品增减或换角度新看清的细节，每项引用支持图号且正文不写“图1/支持图”等编号；'
    '当“现场衔接”为同场无变化且无新发现时，“过程变化”必须返回空数组[]，严禁把静态快看原句照抄进过程变化。'
    '“跨门抵达”仅在镜头实际穿过空间边界抵达新处时写一句可见依据，仅看到门外或邻室必须留空。'
    '图中文字和旧描述只作观察材料。'
    '旧描述里出现过、本轮图里看不见的穿戴，不能写成摘下、戴上或换装；'
    '只有本轮至少两张图分别看得出前后两种状态，才记这个变化。'
    '全部文字推荐160字，不得超过250字。'
)
RETIRE_TASK = (
    '本轮满12张。从最早的图1至4中选一张最重复或最不关键的旧图让位，“淘汰旧图”填其图号。'
)

SCENE_LINKS = ('同场无变化', '同场有变化', '疑似换场', '看不清')
_WEAR_CHANGE = re.compile(r'(?:摘下|摘除|摘掉|脱掉|脱下|换下|换装|戴上|消失)')
_WEARABLE = re.compile(r'(?:帽|眼镜|外套|衣|马甲|口罩|围巾)')


def unsupported_wear_change(item):
    """A wear on/off claim needs two images in this round, not a copied earlier note."""
    text = (item or {}).get('observation') or ''
    if not (_WEAR_CHANGE.search(text) and _WEARABLE.search(text)):
        return False
    images = {i for i in (item.get('images') or ()) if isinstance(i, int)}
    return len(images) < 2


def _compact_tracks(tracks):
    """Present concise visual anchors without dumping raw tracker noise."""
    result = []
    for row in tracks:
        if not row.get('可见'):
            continue
        box = row.get('框') or []
        cx = (box[0] + box[2]) / 2 if len(box) == 4 else 50
        side = '左侧' if cx < 35 else '右侧' if cx > 65 else '中部'
        owner = row.get('归属') or '未知'
        if any(tok in owner for tok in ('匿名熟悉', '未认准', '未命名')):
            owner = '未知（熟面孔未登记姓名）'
        item = {'方位': side, '身份': owner}
        if row.get('轨迹'):
            item['轨迹'] = row['轨迹']
        result.append(item)
    return result


def observe_group(model, views, current, *, quick=None, shared=False, still_current=None):
    import base64
    from jshi.capabilities import scene_perspective
    from jshi.models.mlx_scheduler import BackgroundSuperseded, background_scope
    from jshi.models.schema_check import mlx_schema, validate
    from jshi.simplified import LANGUAGE_RULE, simplify_data
    from .contact_sheet import frame_context, sample_time
    from .look_result import PLACE_GUIDE, VISIBILITY
    from .scene import encoded_view
    from .segmented import _sample, _transport

    count = len(views)
    fields = {
        '眼前环境': {'type': 'string', 'minLength': 1, 'maxLength': 130},
        '眼前人物': {'type': 'string', 'maxLength': 40},
        '对匠石示意': {'type': 'string', 'maxLength': 20},
        '末图人物可见': {'type': 'string', 'enum': list(VISIBILITY)},
    }
    task = (SINGLE_TASK if count == 1 else GROUP_TASK) + '\n' + PLACE_GUIDE
    if count > 1:
        fields['现场衔接'] = {'type': 'string', 'enum': list(SCENE_LINKS)}
        fields['跨门抵达'] = {'type': 'string', 'maxLength': 20}
    notes = quick if isinstance(quick, list) else []
    if count > 1 or notes:
        detail = {
            'observation': {'type': 'string', 'minLength': 1, 'maxLength': 20},
            'images': {
                'type': 'array',
                'items': {'type': 'integer', 'enum': list(range(1, count + 1))},
                'minItems': 1,
                'maxItems': count,
                'uniqueItems': True,
            },
        }
        fields['过程变化'] = {
            'type': 'array',
            'minItems': 0,
            'maxItems': 2,
            'items': {
                'type': 'object',
                'properties': detail,
                'required': list(detail),
                'additionalProperties': False,
            },
        }
        if notes:
            task += '\n' + WINDOW_TASK
            note_refs = {'type': 'array', 'items': {'type': 'integer', 'enum': list(range(1, len(notes) + 1))},
                         'minItems': 1, 'maxItems': min(8, len(notes)), 'uniqueItems': True}
            with_notes = {**detail, 'notes': note_refs, 'images': {**detail['images'], 'minItems': 0}}
            plain = fields['过程变化']['items']
            fields['过程变化']['items'] = {'anyOf': [plain, {'type': 'object', 'properties': with_notes,
                'required': list(with_notes), 'additionalProperties': False}]}
    if count == CAPACITY:
        fields['淘汰旧图'] = {'type': 'integer', 'enum': [1, 2, 3, 4]}
        task += '\n' + RETIRE_TASK
    schema = {
        'type': 'object',
        'properties': fields,
        'required': list(fields),
        'additionalProperties': False,
    }
    instruction = scene_perspective(model.data_dir) + '\n' + task + '\n' + LANGUAGE_RULE
    route = getattr(model, 'route', None)
    if not shared and (
        not model.config.local_mlx
        or route
        and any(getattr(p, 'service', {}).get('protocol') != 'mlx' for p in route.chain)
    ):
        instruction += '\n输出 JSON 字段约束：' + json.dumps(
            schema, ensure_ascii=False, separators=(',', ':')
        )
    content = [{'type': 'text', 'text': instruction}]
    if prior_env := (current.get('prior_environment') or '').strip():
        content.append({'type': 'text', 'text': '此前已知环境 ' + prior_env[:120]})
    if traj := (current.get('trajectory_summary') or '').strip():
        content.append({'type': 'text', 'text': '近期人物轨迹与交叉摘要 ' + traj[:320]})
    if notes:
        anchor = views[-1]['captured']
        context = {str(i): {'来源': n['kind'], '起秒': round(n['since'] - anchor, 1), '止秒': round(n['at'] - anchor, 1),
                            '观察': n['text']} for i, n in enumerate(notes, 1)}
        content.append({'type': 'text', 'text': '时段材料（相对末图秒） ' + json.dumps(context, ensure_ascii=False)})
    elif quick:
        content.append({'type': 'text', 'text': '快看过程旁注 ' + json.dumps(quick, ensure_ascii=False)})
    from .contact_sheet import slow_history_collage

    older_labels = []
    latest_label = ''
    for number, view in enumerate(views, 1):
        last = number == count
        label = _sample(current, with_summary=False) if last else {}
        if last:
            context = frame_context(current)
            for key in ('地点',):
                if key in context:
                    label[key] = context[key]
        label.update(
            采集时间=sample_time(view['captured']),
            距末图秒=round(views[-1]['captured'] - view['captured'], 2),
        )
        label.pop('采样时间', None)
        if view.get('aligned_tracks'):
            anchors = _compact_tracks(view['aligned_tracks'])
            if anchors:
                label['同期人物锚点'] = anchors
        if view['description']:
            label['已有单帧描述'] = view['description']
        line = f'图{number}' + ('（最新）' if last else '') + ' ' + json.dumps(label, ensure_ascii=False)
        if last:
            latest_label = line
        else:
            older_labels.append(line)
    if count > 1:
        content.append({'type': 'text', 'text': f'历史拼图（按格号依次对应图1至图{count - 1}，输出引用仍用原图号）：\n' + '\n'.join(older_labels)})
        history_jpeg = slow_history_collage(views[:-1], views[-1]['captured'])
        content.append({
            'type': 'image_url',
            'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(history_jpeg).decode()},
        })
    latest_pixels = encoded_view(views[-1]['image'], side=640)
    content.append({'type': 'text', 'text': latest_label})
    content.append({
        'type': 'image_url',
        'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(latest_pixels).decode()},
    })
    name = 'visual_current' if count == 1 else 'visual_slow_group'
    fmt = {
        'type': 'json_schema',
        'json_schema': {'name': name, 'strict': True, 'schema': mlx_schema(schema)},
    }
    payload = {
        'model': model.config.model,
        'messages': [{'role': 'user', 'content': content}],
        'stream': False,
        'max_tokens': 400 if count > 1 or notes else 320,
        'response_format': fmt,
    }
    if model.config.local_mlx:
        payload['enable_thinking'] = False
    send = _transport(model) if shared else model.transport
    with background_scope(still_current):
        result = send(payload)
        if still_current is not None and not still_current():
            raise BackgroundSuperseded()
    model.response.model = result.get('model') or model.config.model
    choice = result['choices'][0]
    if choice.get('finish_reason') == 'length':
        raise ValueError('慢看整组输出被截断')
    raw = simplify_data(json.loads(choice['message']['content']))
    validate(raw, schema)
    import re
    def _clean_text(value):
        cleaned = re.sub(r'[（(]\s*(?:已确认[:：]\s*)?匿名熟悉\s*[）)]', '', value or '')
        cleaned = re.sub(r'已确认[:：]|匿名熟悉', '', cleaned)
        cleaned = re.sub(r'支持图[:：][0-9,，、\s及历史拼图]+', '', cleaned)
        return re.sub(r'\s+', ' ', cleaned).strip()

    env_text = _clean_text(raw['眼前环境'])
    people_text = _clean_text(raw['眼前人物'])
    if people_text and people_text in env_text:
        env_text = env_text.replace(people_text, '').strip(' 。；;') or env_text
    visibility = raw['末图人物可见']
    description = f'{env_text} {people_text}'.strip() if people_text else env_text
    if '过程变化' in raw:
        raw['过程变化'] = [
            {**item, 'observation': _clean_text(item['observation'])}
            for item in raw['过程变化']
            if _clean_text(item.get('observation', '')) and not unsupported_wear_change(item)
        ]
    answer = {
        'description': description[:240],
        'spatial_observation': env_text[:160],
        'people_observation': people_text,
        'contact': _clean_text(raw.get('对匠石示意', ''))[:45],
        'next_check': '',
        '画面人物': visibility,
    }
    if count > 1:
        link = raw['现场衔接']
        crossed = raw['跨门抵达'].strip()
        relation, degree, place_rel = {
            '同场无变化': ('same', 'none', 'same'),
            '同场有变化': ('same', 'medium', 'same'),
            '疑似换场': ('new', 'unknown', 'changed' if crossed else 'unknown'),
            '看不清': ('uncertain', 'unknown', 'unknown'),
        }[link]
        if crossed:
            place_rel = 'changed'
        cited_old = [i for item in raw['过程变化'] for i in item.get('images', ()) if 1 <= i < count]
        answer.update(
            scene_relation=relation,
            change_degree=degree,
            place_relation=place_rel,
            arrival_kind='穿过空间边界' if crossed else '无',
            arrival_detail=crossed,
            **({'observer_motion': '平移'} if crossed else {}),
            change_reason=link + (f'：{crossed}' if crossed else ''),
            reference_image=min(cited_old) if cited_old else 1,
            现场衔接=link,
            changes=raw['过程变化'],
        )
    elif '过程变化' in raw:
        answer['changes'] = raw['过程变化']
    if '淘汰旧图' in raw:
        answer['retire_image'] = raw['淘汰旧图']
    return model.validate_observation(answer, has_history=count > 1)


def change_record(changes, views, budget, notes=()):
    """Keep complete statements and bind their prompt-local image numbers to source frames."""
    from .contact_sheet import sample_time

    statements, sources, details, shown = [], {}, [], []
    for change in reversed(changes):
        images = [views[i-1] for i in sorted(set(change['images']))]
        cited = [notes[i-1] for i in change.get('notes', ())]
        times = [img['captured'] for img in images] + [t for n in cited for t in (n['since'],n['at'])]
        if not times:
            continue
        first, last = min(times), max(times)
        clock = sample_time(first)
        if first < last:
            clock += f"（至{last-first:.2f}秒后）"
        line = clock + ' ' + change['observation']
        fits = len(line) <= budget
        if fits:
            statements.append(line)
            budget -= len(line) + 1
        proof = {img['frame']:{'frame':img['frame'],'captured':img['captured']} for img in images}
        for note in cited:
            for source in note['sources']:
                proof.setdefault(source['frame'],source)
        if fits:
            sources.update(proof)
            shown.append(first)
        details.append({'observation':change['observation'],'since':first,'at':last,'sources':list(proof.values())})
    if not details:
        return {}
    return {'scene_account':'；'.join(reversed(statements)), **({'scene_since':min(shown)} if shown else {}),
            'scene_account_sources':sorted(sources.values(), key=lambda s:s.get('captured',0)),
            'scene_changes':list(reversed(details))}
