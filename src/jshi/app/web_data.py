"""Read-only, allowlisted data browser for the local web console."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from collections import deque
from pathlib import Path


SUBJECT_TABLES = {'histories': '输入输出与事件', 'activities': '主流程活动',
    'cognitive_contents': '认知内容', 'personal_items': '个人世界',
    'object_profiles': '人物档案', 'transitions': '状态变更', 'experience_segments': '经历账本 · 逐段',
    'experience_ingest': '经历账本 · 记忆入库', 'experience_ledger': '经历账本 · 游标与现场'}
MEMORY_TABLES = {'events': '长期记忆', 'object_portraits': '人物肖像',
    'portrait_summaries': '肖像摘要', 'object_traits': '人物特征',
    'object_states': '人物状态', 'object_dispositions': '人物倾向',
    'object_memory_entries': '人物记忆', 'person_experience_portraits': '人物经历肖像',
    'recall_traces': '回忆召回 · 后端候选', 'unclosed_events': '待整理记忆 · 未闭合事件'}
REFLECTION_TABLES = {'observations': '回忆评价 · 候选、可见与使用',
                    'recall_working_sets': '回忆工作集 · 会话范围',
                    'recall_working_items': '回忆工作集 · 保留证据',
                    'feedback': '回忆反馈 · 后续检索参考'}
FILES = {
    'gate_detail': ('diagnostics/voice_jev_diagnostics.jsonl', '调试', '语音入口判断明细'),
    'turn_detail': ('diagnostics/voice_turn_diagnostics.jsonl', '调试', '语音主流程明细'),
    'text_detail': ('diagnostics/text_jev_diagnostics.jsonl', '调试', '文字入口判断明细'),
    'clock': ('audio_clock.jsonl', '调试', '采集时钟'),
    'latency': ('voice_latency.jsonl', '调试', '语音延迟'),
    'voice_detail': ('voice_diagnostics.jsonl', '调试', '语音管线诊断'),
    'model_detail': ('model_calls.jsonl', '调试', '模型调用测量'),
    'decision_detail': ('decision_calls.jsonl', '调试', '辅助决策诊断'),
    'tool_work': ('tool_work.jsonl', '工具', '工件 / 工作事项'),
    'tool': ('tool.jsonl', '工具', '工具任务与结果'),
    'tool_metrics': ('tool_metrics.json', '工具', '工具运行指标'),
    'prompts': ('step_inputs.jsonl', '调试', '实际提示词与模型调用'),
    'timing': ('activity_timings.jsonl', '调试', '输入与主流程耗时'),
    'write_timing': ('write_timings.jsonl', '调试', '写场耗时'),
    'memory_phase_timing': ('memory_phase_timings.jsonl', '调试', '记忆与视觉关联耗时'),
    'recall': ('recall_traces.jsonl', '记忆', '回忆召回 · 主流程装入'),
    'zone': ('zone.json', '片场', '主认知片场'),
    'pending': ('pending_scene.json', '片场', '待写片场'),
    'effectiveness': ('effectiveness_reports.jsonl', '调试', '效果评估'),
    'tuning': ('tuning_suggestions.jsonl', '调试', '调优建议')}


DIAGNOSTICS = {'gate_detail', 'turn_detail', 'text_detail', 'clock', 'latency',
               'voice_detail', 'model_detail', 'decision_detail', 'timing',
               'memory_phase_timing', 'write_timing', 'recall', 'prompts'}


def unpack(value):
    if isinstance(value, str) and value[:1] in '{[':
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


class WebData:
    def __init__(self, root, subject_id, subject_path=None):
        self.root = Path(root).resolve()
        self.subject_id = subject_id
        from jshi.core.data_space import MANIFEST, _read, context_for
        space = context_for(self.root)
        manifest = space.manifest if space else (_read(self.root) if (self.root / MANIFEST).exists() else {})
        self.memory_path = self.root / 'rems' / 'rems.db'
        if manifest:
            backend = manifest['stores'].get(manifest.get('active_store'))
            self.memory_path = None
            if (backend and backend['backend'] == 'rems3' and Path(manifest['root']) == self.root
                    and manifest['subject_id'] in ('', subject_id)):
                candidate = self.root / backend['path'] / 'rems.db'
                if candidate.resolve().is_relative_to(self.root):
                    self.memory_path = candidate
        self.subject_path = Path(subject_path) if subject_path else self.root/'subject.sqlite3'

    def _readable(self, path, database):
        if not path or not path.is_file() or not path.resolve().is_relative_to(self.root):
            return False
        if database == 'memory':
            from jshi.core.withdrawal import WithdrawalPolicy
            return not WithdrawalPolicy(self.root).quarantine_backend(self.subject_id)
        return True

    def catalog(self):
        result = []
        for db, tables, group, relative in [('subject', SUBJECT_TABLES, '主流程', 'subject.sqlite3'),
                ('memory', MEMORY_TABLES, '记忆', self.memory_path.relative_to(self.root).as_posix() if self.memory_path else ''),
                ('reflection', REFLECTION_TABLES, '记忆', 'reflection_memory.sqlite3')]:
            path = self.subject_path if db == 'subject' else self.memory_path if db == 'memory' else self.root / relative
            available = set()
            if self._readable(path, db):
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
                    available = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, label in tables.items():
                result.append({'id': f'{db}:{table}', 'group': group, 'label': label,
                               'available': table in available, 'path': relative})
        from jshi.core.diagnostics import diagnostic_path
        for key, (name, group, label) in FILES.items():
            old = self.root / name
            path = diagnostic_path(old) if key in DIAGNOSTICS else old
            result.append({'id': key, 'group': group, 'label': label,
                           'available': path.is_file() or old.is_file(),
                           'path': str(path.absolute().relative_to(self.root.absolute()))})
        result.append({'id': 'jev_scenes', 'group': '片场', 'label': 'JEV 会话片场',
                       'available': (self.root/'jev_scenes').is_dir(), 'path': 'jev_scenes/'})
        result.append({'id':'memory_placement','group':'记忆','label':'输入落位 · 人物与来源',
                       'available':any(r['id']=='subject:histories' and r['available'] for r in result),
                       'path': '主体数据库 / histories（输入与人物落位）'})
        return result

    def diagnostics(self, *, section='turns', activity_id='', part='all', purpose='all'):
        timings = [r for r in self.read('timing', size=50)['rows']
                   if isinstance(r, dict) and r.get('activity_id') and r.get('subject_id', self.subject_id) == self.subject_id]
        if section == 'turns':
            return {'turns': [{'activity_id': r['activity_id'], 'label': r.get('started_at', '')}
                              for r in timings]}
        snapshot = next((r for r in timings if r['activity_id'] == activity_id), None) if activity_id else next(iter(timings), None)
        if snapshot is None and activity_id:
            snapshot = next((r for r in self.read('timing', query=activity_id, size=50)['rows']
                             if r.get('activity_id') == activity_id), None)
        activity_id = activity_id or (snapshot or {}).get('activity_id', '')
        sections = []
        if not activity_id:
            value = '还没有已保存的轮次记录。'
        elif section == 'timing':
            value = json.dumps(snapshot, ensure_ascii=False, indent=2) if snapshot else '本轮没有已保存的耗时记录。'
        elif section == 'prompt':
            import re
            from jshi.app.talk_session import _extract_prompt_section, _extract_json_schema, _PROMPT_SECTION_ALIASES
            ids = {activity_id}
            ids.update(c['prompt_activity_id'] for c in (snapshot or {}).get('voice', {}).get('jev_calls', []) if c.get('prompt_activity_id'))
            ids.update((snapshot or {}).get('end_to_end', {}).get('jev_prompt_activity_ids', []))
            # Older standalone text timings lack the voice snapshot. Follow the
            # exact activity trigger to its input envelope, never a nearby turn.
            if len(ids) == 1 and not activity_id.startswith('jev-'):
                activities = self.read('subject:activities', query=activity_id, size=50)['rows']
                for activity in activities:
                    if activity.get('id') != activity_id or not activity.get('trigger'):
                        continue
                    trigger = activity['trigger']
                    for event in self.read('subject:histories', query=trigger, size=50)['rows']:
                        if event.get('id') != trigger:
                            continue
                        content = event.get('content', {})
                        if isinstance(content, dict):
                            envelope = content.get('envelope', {})
                            ids.update(c['prompt_activity_id'] for c in envelope.get('jev_calls', [])
                                       if c.get('prompt_activity_id'))
            calls = []
            for linked in ids:
                calls.extend(r for r in self.read('prompts', query=linked, size=50)['rows']
                             if r.get('kind') == 'call' and r.get('activity_id') == linked
                             and r.get('subject_id', self.subject_id) == self.subject_id)
            rendered = []
            for r in calls:
                if purpose != 'all' and r.get('purpose') != purpose and not (purpose == 'voice_jev' and r.get('purpose') in {'voice_jev_entry','voice_jev_identity','voice_jev_prepare','voice_jev_handoff'}):
                    continue
                system, user = r.get('system_text', ''), r.get('user_text', '')
                sections.extend(re.findall(r'^【([^\n】]+)】\s*$', system+'\n'+user, re.M))
                if part == 'all': body = 'system\n'+system+'\nuser\n'+user
                elif part == 'system': body = system
                elif part == 'user': body = user
                elif part == 'schema': body = _extract_json_schema(system) or '没有找到 JSON Schema。'
                else:
                    name = _PROMPT_SECTION_ALIASES.get(part, part)
                    body = _extract_prompt_section(system, name) or _extract_prompt_section(user, name) or '没有找到区块：'+part
                rendered.append(f"[{r.get('purpose')} · {r.get('model')}]\n{body}")
            value = '\n\n'.join(rendered) or '本轮没有该调用的已保存提示词；后台JEV记录可在“保存数据 → 实际提示词”中查看。'
        elif section in {'tool','input','scene','identity','delivery','jev','jev_scene','response'}:
            source = {'tool':'tool','input':'subject:histories','scene':'zone','identity':'subject:histories',
                      'delivery':'subject:histories','jev':'timing','jev_scene':'jev_scenes','response':'subject:cognitive_contents'}[section]
            data = self.read(source, query='' if section in {'scene','jev_scene'} else activity_id, size=50)
            value = ('当前保存的片场（不是所选历史轮次的快照）：\n' if section in {'scene','jev_scene'} else '已保存记录（当前语音连接的完整快照需连接后查看）：\n')
            value += json.dumps(data['rows'],ensure_ascii=False,indent=2) if data['rows'] else '未找到对应保存记录。'
        else:
            raise ValueError('未知调试项目')
        return {'type':'debug','section':section,'activity_id':activity_id,'text':value,'sections':list(dict.fromkeys(sections))}

    def read(self, source, *, query='', page=0, size=20):
        if source not in {r['id'] for r in self.catalog()}:
            raise ValueError('未知数据分类')
        page, size = max(0, int(page)), min(50, max(1, int(size)))
        query = str(query).strip()[:200]
        placement = source == 'memory_placement'
        if placement:
            source = 'subject:histories'
        if ':' in source:
            db, table = source.split(':')
            relative = {'subject': 'subject.sqlite3', 'memory': 'rems/rems.db',
                        'reflection': 'reflection_memory.sqlite3'}[db]
            path = self.subject_path if db == 'subject' else self.memory_path if db == 'memory' else self.root / relative
            if not self._readable(path, db):
                return {'rows': [], 'total': 0, 'page': page, 'size': size}
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)) as conn:
                conn.row_factory = sqlite3.Row
                columns = [r['name'] for r in conn.execute(f'PRAGMA table_info("{table}")')]
                if not columns:
                    return {'rows': [], 'total': 0, 'page': page, 'size': size}
                conditions, args = [], []
                if table == 'experience_segments' and 'payload' in columns:
                    conditions.append("coalesce(json_extract(payload,'$.state_delta.withdrawn'),0)=0")
                if placement:
                    if 'event_type' not in columns:
                        return {'rows':[], 'total':0, 'page':page, 'size':size}
                    conditions.append("event_type IN ('external_input','object_resolved','object_rejected')")
                if 'subject_id' in columns:
                    conditions.append('subject_id = ?')
                    args.append(self.subject_id)
                elif 'subject' in columns:
                    conditions.append('subject = ?')
                    args.append(self.subject_id)
                if query:
                    conditions.append('(' + ' OR '.join(f'CAST("{col}" AS TEXT) LIKE ? ESCAPE char(92)' for col in columns) + ')')
                    escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                    args.extend(['%' + escaped + '%'] * len(columns))
                where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
                total = conn.execute(f'SELECT count(*) FROM "{table}"{where}', args).fetchone()[0]
                order = next((k for k in ('sequence', 'position', 'created_at', 'create_time', 'updated_at', 'id', 'event_id') if k in columns), columns[0])
                rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"{where} ORDER BY "{order}" DESC LIMIT ? OFFSET ?',
                                                    [*args, size, page*size])]
                rows = [{k: unpack(v) for k, v in row.items()} for row in rows]
            return {'rows': rows, 'total': total, 'page': page, 'size': size}
        rows, limited = [], False
        if source == 'jev_scenes':
            paths = sorted((self.root/'jev_scenes').glob('*/*.json'), key=lambda p:p.stat().st_mtime, reverse=True)
            for path in paths[:200]:
                rows.append({'file': path.relative_to(self.root).as_posix(), 'data': json.loads(path.read_text(encoding='utf-8'))})
            limited = len(paths) > 200
        else:
            path = self.root / FILES[source][0]
            if path.is_file() or source in DIAGNOSTICS:
                if path.suffix == '.jsonl':
                    tail = deque(maxlen=2000)
                    count = 0
                    from jshi.core.diagnostics import iter_diagnostics
                    if source in DIAGNOSTICS:
                        for item in iter_diagnostics(path, subject_id=self.subject_id):
                            tail.append(item)
                            count += 1
                    else:
                        with path.open(encoding='utf-8') as handle:
                            for line in handle:
                                try:
                                    item = json.loads(line)
                                except ValueError:
                                    continue
                                if isinstance(item, dict) and item.get('subject_id', self.subject_id) == self.subject_id:
                                    tail.append(item)
                                    count += 1
                    rows = list(reversed(tail))
                    limited = count > 2000
                    if source == 'prompts':
                        systems = {r.get('hash'): r.get('text') for r in rows if isinstance(r, dict) and r.get('kind') == 'prompt'}
                        rows = [{**r, 'system_text': systems.get(r.get('system_hash'), '系统正文不在当前日志窗口中')}
                                if isinstance(r, dict) and r.get('kind') == 'call' else r for r in rows]
                else:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    rows = data if isinstance(data, list) else [{'key': k, 'value': v} for k,v in data.items()] if isinstance(data, dict) else [data]
        if query:
            rows = [r for r in rows if query.casefold() in json.dumps(r, ensure_ascii=False).casefold()]
        return {'rows': rows[page*size:(page+1)*size], 'total': len(rows), 'page': page, 'size': size,
                'limited': limited, 'note': '日志检索范围为最近2000条；JEV片场最多200份。' if limited else ''}


def register_data_routes(app, process, subject_id):
    from aiohttp import web
    from jshi.recognition.photos import PersonPhotos
    from urllib.parse import quote
    browser = WebData(process.repository.path.parent, subject_id, process.repository.path)
    photos = PersonPhotos(browser.root)

    async def page(request):
        return web.FileResponse(Path(__file__).with_name('data_ui.html'))

    async def data(request):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden(text='数据查看需要同源请求')
        try:
            if not request.query.get('source'):
                value = await asyncio.to_thread(browser.catalog)
                return web.json_response({'sources': value}, headers={'Cache-Control': 'no-store'})
            value = await asyncio.to_thread(browser.read, request.query['source'],
                query=request.query.get('q',''), page=int(request.query.get('page',0)))
            for row in value['rows']:
                if isinstance(row, dict) and row.get('object_id'):
                    row['person_photo_url'] = '/api/person-photo/' + quote(row['object_id'], safe='')
            return web.json_response(value, headers={'Cache-Control': 'no-store'}, dumps=lambda x: json.dumps(x, ensure_ascii=False, default=str))
        except (ValueError, sqlite3.Error, OSError) as exc:
            raise web.HTTPBadRequest(text=str(exc))

    async def diagnostics(request):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden(text='调试查看需要同源请求')
        try:
            value = await asyncio.to_thread(browser.diagnostics, section=request.query.get('section','turns'),
                activity_id=request.query.get('activity_id',''), part=request.query.get('part','all'),
                purpose=request.query.get('purpose','all'))
            return web.json_response(value, headers={'Cache-Control':'no-store'})
        except (ValueError, sqlite3.Error, OSError) as exc:
            raise web.HTTPBadRequest(text=str(exc))

    async def person_photo(request):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden()
        object_id = request.match_info['object_id']
        if process.profiles.get(object_id) is None:
            raise web.HTTPNotFound(text='人物不存在')
        if request.method == 'POST':
            if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
                raise web.HTTPForbidden(text='人物照片需要同源请求')
            try:
                await asyncio.to_thread(photos.put, subject_id, object_id, await request.read())
            except (ValueError, OSError) as exc:
                raise web.HTTPBadRequest(text=str(exc))
            return web.json_response({'saved': True})
        image = await asyncio.to_thread(photos.get, subject_id, object_id)
        if image is None:
            raise web.HTTPNotFound(text='尚未设置人物照片')
        return web.Response(body=image, content_type='image/jpeg', headers={'Cache-Control': 'no-store'})

    app.router.add_get('/api/person-photo/{object_id}', person_photo)
    app.router.add_post('/api/person-photo/{object_id}', person_photo)
    app.router.add_get('/data', page)
    app.router.add_get('/api/data', data)
    app.router.add_get('/api/debug', diagnostics)
