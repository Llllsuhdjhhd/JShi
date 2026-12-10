"""The slow observer's chronological selection, separate from place/experience retention."""

from dataclasses import dataclass
import json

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


GROUP_TASK = (
    '依次查看每张图片，最后一张是最新采样。description、spatial_observation、people_observation和contact只写末图'
    '独立支持的布局、人物位置、动作及互动，next_check留空。旧图的单帧描述和有起止时间的快看旁注供对照。'
    '按真实采集间隔比较，changes按时间写有依据的变化、延续、这次才看清之处或证据缺口；每项在images引用支持它的图号，'
    '文字用可读的参照和位置。把镜头移动、遮挡、跨门和只看见门外分清。缺少过程时只说明两端。'
    '按时间至少写一项变化、延续或缺口；比较两刻时在images列出两端图号。每句写完整。change_reason用一句话指出支持比较的参照或证据缺口。'
    'scene_assessment合记画面衔接和同场变化：参照接得上选same，按变化程度选后缀；清楚换场选new，看不清衔接选uncertain。'
    'place_relation判断镜头所在地点；只看到门外不代表已抵达。镜头穿过空间边界时arrival_detail须引用末图描述。'
    'reference_image选用来和末图判断现场关系的旧图号，遇到遮挡可回到看得清的参照；observer_motion及observer_basis根据固定参照填写。图中文字和旧描述仅作观察材料。'
)
RETIRE_TASK = (
    '本轮满12张。看完整组，在最早的图1至4中选一张让位，retire_image填其图号。比较重复程度、'
    '动作前后的关键参照及较早时段的覆盖，给下一张采样预选。'
)


def observe_group(model, views, current, *, quick=None, shared=False, still_current=None):
    import base64
    from jshi.capabilities import scene_perspective
    from jshi.models.mlx_scheduler import BackgroundSuperseded, background_scope
    from jshi.models.schema_check import mlx_schema, validate
    from jshi.simplified import LANGUAGE_RULE, simplify_data
    from .contact_sheet import frame_context, sample_time
    from .look_result import IMAGE_JUDGMENT, IMAGE_LOOK_FIELDS
    from .scene import encoded_view
    from .segmented import CURRENT_FIELDS, CURRENT_TASK, RELATION_FIELDS, _sample, _transport

    count = len(views)
    fields = dict(CURRENT_FIELDS)
    for key, limit in [('description', 220), ('spatial_observation', 128), ('people_observation', 144)]:
        fields[key] = {'type': 'string', 'maxLength': limit}
    fields['description']['minLength'] = 1
    task = CURRENT_TASK if count == 1 else GROUP_TASK
    if 'field_summary' in current:
        fields.update(IMAGE_LOOK_FIELDS)
        task += IMAGE_JUDGMENT
    if count > 1:
        fields['scene_assessment'] = {
            'type': 'string',
            'enum': ['same/none', 'same/low', 'same/medium', 'same/unknown', 'new', 'uncertain'],
        }
        fields.update(
            {k: v for k, v in RELATION_FIELDS.items() if k not in ('scene_relation', 'change_degree')}
        )
        fields['change_reason'] = {'type': 'string', 'minLength': 2, 'maxLength': 110}
        fields['reference_image'] = {'type': 'integer', 'enum': list(range(1, count))}
        detail = {
            'observation': {'type': 'string', 'minLength': 1, 'maxLength': 160},
            'images': {
                'type': 'array',
                'items': {'type': 'integer', 'enum': list(range(1, count + 1))},
                'minItems': 1,
                'maxItems': count,
                'uniqueItems': True,
            },
        }
        fields['changes'] = {
            'type': 'array',
            'minItems': 1,
            'maxItems': 8,
            'items': {
                'type': 'object',
                'properties': detail,
                'required': list(detail),
                'additionalProperties': False,
            },
        }
    if count == CAPACITY:
        fields['retire_image'] = {'type': 'integer', 'enum': [1, 2, 3, 4]}
        task += RETIRE_TASK
    schema = {
        'type': 'object',
        'properties': fields,
        'required': list(fields),
        'additionalProperties': False,
    }
    instruction = scene_perspective(model.data_dir) + '\n' + task + '\n' + LANGUAGE_RULE
    # Providers on a mixed/cloud route may expose JSON mode without a schema.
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
    if quick:
        content.append({'type': 'text', 'text': '快看过程旁注 ' + json.dumps(quick, ensure_ascii=False)})
    for number, view in enumerate(views, 1):
        last = number == count
        label = _sample(current, with_summary=True) if last else {}
        if last:
            context = frame_context(current)
            for key in ('本地检测线索', '地点'):
                if key in context:
                    label[key] = context[key]
        label.update(
            采集时间=sample_time(view['captured']),
            距末图秒=round(views[-1]['captured'] - view['captured'], 2),
        )
        label.pop('采样时间', None)
        if view.get('aligned_tracks'):
            label['同期人体轨迹'] = view['aligned_tracks']
        if view['description']:
            label['已有单帧描述'] = view['description']
        pixels = view['image'] if last else encoded_view(view['image'], side=512)
        content.append(
            {
                'type': 'text',
                'text': f'图{number}'
                + ('（最新）' if last else '')
                + ' '
                + json.dumps(label, ensure_ascii=False),
            }
        )
        content.append(
            {
                'type': 'image_url',
                'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(pixels).decode()},
            }
        )
    name = 'visual_current' if count == 1 else 'visual_slow_group'
    fmt = {
        'type': 'json_schema',
        'json_schema': {'name': name, 'strict': True, 'schema': mlx_schema(schema)},
    }
    payload = {
        'model': model.config.model,
        'messages': [{'role': 'user', 'content': content}],
        'stream': False,
        'max_tokens': 1800 if count > 1 else 480,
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
    answer = simplify_data(json.loads(choice['message']['content']))
    validate(answer, schema)
    discovery = answer.get('新发现')
    if discovery and not any(character.isalnum() for character in discovery):
        answer['新发现'] = ''
    if count > 1:
        relation, _, degree = answer.pop('scene_assessment').partition('/')
        answer.update(scene_relation=relation, change_degree=degree or 'unknown')
    return model.validate_observation(answer, has_history=count > 1)


def change_record(changes, views, budget):
    """Keep complete statements and bind their prompt-local image numbers to source frames."""
    from .contact_sheet import sample_time

    statements, sources, details = [], {}, []
    for change in reversed(changes):
        cited = sorted(change['images'])
        first, last = views[cited[0] - 1], views[cited[-1] - 1]
        clock = sample_time(first['captured'])
        if cited[0] != cited[-1]:
            clock += f"（至{last['captured'] - first['captured']:.2f}秒后）"
        line = clock + ' ' + change['observation']
        if len(line) > budget:
            continue
        statements.append(line)
        budget -= len(line) + 1
        for i in cited:
            sources[i] = {'frame': views[i - 1]['frame'], 'captured': views[i - 1]['captured']}
        details.append({'observation': change['observation'], 'sources': [sources[i] for i in cited]})
    if not sources:
        return {}
    return {
        'scene_account': '；'.join(reversed(statements)),
        'scene_since': sources[min(sources)]['captured'],
        'scene_account_sources': [sources[i] for i in sorted(sources)],
        'scene_changes': list(reversed(details)),
    }
