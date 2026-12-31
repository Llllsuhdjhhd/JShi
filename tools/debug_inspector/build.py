#!/usr/bin/env python3
"""Build a local, static snapshot of the repository's diagnostic records."""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import wave

from prompt_catalog import current_requests, fenced, native_entry, part, prompt_usage, section

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
BEIJING = timezone(timedelta(hours=8))
PROMPT_DIR = Path('doc/提示词')
CODE = r'P\d{2}-\d{2,3}(?:\.\d+)*\.0'
GROUPS = {'P10': '输入与现场判断', 'P20': '主认知', 'P30': '语音表达', 'P40': '工具',
          'P50': '人格片场', 'P60': '交往片场', 'P70': '人物肖像',
          'P75': '外部记忆', 'P80': '自省与回顾', 'P90': '模型工具'}
PURPOSES = {
    'voice_jev_entry': ('P10-30.0', '快思考'), 'voice_jev_handoff': ('P10-35.0', '快思考交接'),
    'voice_jev': ('', '快思考聊天请求'),
    'voice_jev_reply': ('', '现场回应或原生短答'), 'voice_jev_prepare': ('P10-100.0', '原生处理需求'),
    'voice_jev_scene': ('P60-10.0', '交往片场'), 'subject_activity': ('', '主认知'),
    'write_zone': ('', '写场'), 'visual_current': ('P10-21.0', '当前图观察'),
    'visual_observation': ('P10-20.0', '实时慢看'),
    'visual_relation': ('P10-24.0', '现场比较'), 'visual_fast': ('P10-22.0', '快看'),
    'visual_evidence': ('P10-23.0', '较早图独立补读'),
    'voice_jev_identity': ('P10-90.0', '人物核对'), 'voice_jev_work_review': ('P10-36.0', '续办交付核对'),
    'voice_preparation': ('P20-30.0', '提前回应准备'), 'introspection': ('P80-10.0', '自省'),
    'collision': ('P10-50.0', '撞车决策'), 'entry': ('P10-80.0', '决策入口'),
    'continuation': ('P10-60.0', '后续表达影响决策'),
    'voice_person_review': ('P10-95.0', '旧独立人物复核'),
    'reflection': ('P80-20.0', '兼容反思'),
}
TABLES = {
    'subject.sqlite3': {
        'histories': ('输入输出与事件', 'sequence'), 'activities': ('主流程活动', 'created_at'),
        'cognitive_contents': ('认知内容', 'created_at'), 'situation_events': ('环境场修订', 'recorded_at'),
        'situation_fields': ('环境场栏目', 'occurred_at'), 'situation_questions': ('环境场疑问', 'at'),
        'experience_segments': ('经历账本', 'sequence'),
    },
    'dialogue-recordings.sqlite3': {'events': ('对话原话', 'seq'), 'jobs': ('对话记录任务', 'rowid')},
    'reflection_memory.sqlite3': {'observations': ('回忆观察', 'created'), 'feedback': ('回忆反馈', 'created')},
    'vision/vision.sqlite3': {'snapshots': ('视觉场景', 'captured')},
}


def key(*parts):
    return hashlib.sha256('\0'.join(map(str, parts)).encode()).hexdigest()[:18]


def source(path):
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def read_json(text, fallback=None):
    try:
        return json.loads(text, parse_constant=lambda _: None)
    except (TypeError, ValueError):
        return fallback


def date(value, *, millis=False):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / (1000 if millis else 1), BEIJING).isoformat(timespec='milliseconds')
        if isinstance(value, str) and value:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is not None:
                return stamp.astimezone(BEIJING).isoformat(timespec='milliseconds')
    except (ValueError, OverflowError, OSError):
        pass
    return None


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def label(value, default=''):
    return str(value) if isinstance(value, (str, int, float)) and value != '' else default


def record(path, identity, title, group, *, at=None, **fields):
    return {'id': key(source(path), identity), 'title': title, 'group': group,
            'source': source(path), 'date': at, **fields}


def sort_recent(rows):
    return sorted(rows, key=lambda row: row['date'] or row.get('day') or '', reverse=True)


def references(row):
    result = []
    scopes = (row, row.get('end_to_end') or {})
    for scope in scopes:
        if not isinstance(scope, dict):
            continue
        for name in ('activity_id', 'voice_activity_id', 'input_id', 'event_id', 'session_id',
                     'voice_session_id', 'prompt_activity_id', 'source_id', 'input_ids',
                     'voice_input_ids', 'jev_prompt_activity_ids'):
            values = scope.get(name)
            for value in values if isinstance(values, list) else [values]:
                if isinstance(value, str) and value and value not in result:
                    result.append(value)
    return result


@lru_cache(maxsize=192)
def git(*args):
    try:
        result = subprocess.run(['git', '-C', str(REPO), *args], capture_output=True, check=True, timeout=15)
        return result.stdout.decode('utf-8', errors='replace')
    except (OSError, subprocess.SubprocessError):
        return ''


def prompt_sections(index):
    matches = [m for m in re.finditer(r'^#{2,3} .+$', index, re.M)
               if len(re.findall(r'^\x60{3}', index[:m.start()], re.M)) % 2 == 0]
    sections = {}
    for start, end in zip(matches, [*matches[1:], None]):
        title = start[0].lstrip('# ').strip()
        body = index[start.start():end.start() if end else len(index)].strip()
        identifiers = list(dict.fromkeys(re.findall(rf'({CODE})\s*·', title)))
        if title == '人物肖像浓缩':
            identifiers = ['P70-10.0']
        for code in identifiers:
            clean = re.search(rf'{code}\s*·\s*([^\]／（\n|]+)', title)
            if clean is None:
                clean = re.search(rf'{code}\s*[· ]\s*([^\]／（\n|：]+)', body)
            name = clean[1].strip() if clean and code != 'P70-10.0' else title
            linked = re.search(r'\]\(([^\n)]+\.md)(?:#([^\n)]+))?\)', title)
            sections[code] = (name, body, linked[1] if linked else None, linked[2] if linked else None)
    # Some requests are listed in a purpose table and have no dedicated index heading.
    for match in re.finditer(rf'^\|\s*(?:\[)?({CODE})\s*·\s*([^\]\n|]+)(?:\]\(([^\n)]+)\))?\s*\|([^\n]+)', index, re.M):
        code, name, link, _ = match.groups()
        doc, _, anchor = (link or '').partition('#')
        sections.setdefault(code, (name.strip(), match[0], doc or None, anchor or None))
    return sections


def document_section(content, code, anchor):
    start = re.search(rf'^## {re.escape(code)}\s*·.*$', content, re.M)
    if not start:
        tag = re.search(rf'^.*id=["\']{re.escape(anchor)}["\'].*$', content, re.M)
        if tag:
            start = re.compile(r'^## .+$', re.M).search(content, tag.end())
    if not start:
        return ''
    end = re.compile(r'^## ', re.M).search(content, start.end())
    return content[start.start():end.start() if end else len(content)].strip()


def revision_rows(relative, code, count, *, index_section=False, anchor=None, is_current=''):
    log = git('log', f'-{count + 8}', '--format=%H%x09%aI%x09%s', '--', str(relative))
    output = []
    seen = set()
    for line in log.splitlines():
        sha, stamp, summary = line.split('\t', 2)
        content = git('show', f'{sha}:{relative.as_posix()}')
        if index_section:
            content = prompt_sections(content).get(code, ('', ''))[1]
        elif anchor:
            content = document_section(content, code, anchor)
        content = content.rstrip()
        if not content or content in seen:
            continue
        output.append({'sha': sha, 'date': date(stamp), 'title': summary, 'text': content,
                       'current': content == is_current.rstrip()})
        seen.add(content)
        if len(output) == count:
            break
    return output


def saved_settings(root, filename):
    try:
        settings = json.loads((root / filename).read_text(encoding='utf8'))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def prompt_usage_states(roots):
    models = [saved_settings(root, 'model_settings.local.json') for root in roots]
    decisions = [saved_settings(root, 'decision_settings.local.json') for root in roots] or [{}]

    def state(status, note, *, archived=False):
        return {'status': status, 'usageNote': note, 'archived': archived}

    states = {
        'P10-21.0': state('已冻结', '旧分段视觉观察分支，当前已冻结，日常实时慢看统一走 P10-20.0。', archived=True),
        'P10-23.0': state('已冻结', '旧分段视觉较早图补读分支，当前已冻结，日常实时慢看统一走 P10-20.0。', archived=True),
        'P10-24.0': state('已冻结', '旧分段视觉现场比较分支，当前已冻结，日常实时慢看统一走 P10-20.0。', archived=True),
        'P10-27.0': state('视觉触发', '收到需要单独审视的视觉线索时可调用，普通语音和文字走快思考。'),
        'P10-40.0': state('已退役', '旧版回应准备已由 P10-30.0 快思考和按需的 P10-35.0 快思考交接接替。', archived=True),
        'P10-80.0': state('可选决策模式', '模型设置切到原生决策时按条件调用。当前入口使用原生 v3。'),
        'P10-90.0': state('旧协议', '仅旧 entry-v2 桥接会另发这次人物核对，正式入口使用原生 v3，人物判断并入入口。', archived=True),
        'P10-70.0': state('单条兼容接口', '宿主遇到只实现 decide 的判断器时使用单条入口；内置判断器提供批量接口。', archived=True),
        'P10-95.0': state('旧实现', '独立复核器仍可单独构造。当前后台任务构造 JEVSceneWriter，使用交往片场请求。', archived=True),
        'P20-10.0': state('已冻结', '木头独立人格主认知已冻结暂不开发，主力保留斯密斯（P20-20.0）；底层原始材料记录照常运行。', archived=True),
        'P20-50.0': state('已冻结', '苏西坡人格主认知已冻结暂不开发，主力保留斯密斯（P20-20.0）。', archived=True),
        'P20-60.0': state('已冻结', '阿丘人格主认知已冻结暂不开发，主力保留斯密斯（P20-20.0）。', archived=True),
        'P50-20.0': state('已冻结', '苏西坡初始化片场已冻结暂不开发，主力保留斯密斯（P50-10.0）。', archived=True),
        'P50-40.0': state('已冻结', '木头写场已冻结暂不开发，主力保留斯密斯写场（P50-50.0）。', archived=True),
        'P50-60.0': state('已冻结', '苏西坡写场已冻结暂不开发，主力保留斯密斯写场（P50-50.0）。', archived=True),
        'P50-70.0': state('已冻结', '阿丘写场已冻结暂不开发，主力保留斯密斯写场（P50-50.0）。', archived=True),
        'P60-10.0': state('已冻结', '独立交往片场写场已冻结暂不开发，交往信息统一收口到环境场。', archived=True),
        'P80-80.0': state('按样本调查', '后台有已抽取的新问题和可用预算时，逐步检查当时的取舍或遗漏。'),
        'P80-20.0': state('显式注入的兼容端口', '仅选用 PlaceholderReflection 的调用方使用。默认是进程内自省。', archived=True),
        'P80-60.0': state('按需', '已接纳的自省按人物、地点和自身复核。旧环境场扫描仅限无环境场整理器的兼容部署。'),
        'P80-65.0': state('按需', '对象经验多条或超阈值时按需生成 L0–L4 五档视图（5000–100 字）；单类经验超长期字节预算时由匠石自主压缩或退场。'),
        'P10-100.0': state('可选决策模式', '原生入口选出待处理原话后按需调用。'),
        'P70-05.0': state('外部记忆按需使用', '外部记忆配置启用相应角色流程时调用，也作为事件摘要与角色整理的解析兜底。'),
        'P75-40.0': state('默认关闭', '匠石的外部记忆由带对象的记忆入口写入。本提示词只用于外部引擎开启装饰的普通事件分支。', archived=True),
        'P80-40.0': state('兼容回顾', '回忆评价后走旧回顾执行路径时仍可调用。统一入口把后续问题交给自省，旧队列仍可接续。'),
        'P90-10.0': state('仅手动测试', '点击「测试首选连接」才发送，不进入正常交谈或后台整理。', archived=True),
        'P90-30.0': state('仅手动测试', '仅本机回放脚本指定 --live 时发送。正式交谈不会调用。', archived=True),
        'P90-20.0': state('启动时按需使用', '启动本机 MLX 时按首选路由预热 35B 的匹配前缀，并同时启动快看 4B。'),
    }
    if any(config.get('jev_mode') == 'legacy' for config in models):
        states['P10-75.0'] = state('旧版批量模式', '快照覆盖的设置选用了 legacy，旧批量入口仍可实际调用。')
    else:
        states['P10-75.0'] = state('旧版批量模式', 'legacy 模式使用旧批量请求，涉及面孔称呼核对时转入串行入口。', archived=True)

    collision = [config for config in decisions if config.get('mode') != 'off' and config.get('collision', True)]
    if any(config.get('mode') == 'active' and config.get('collision_apply', False) for config in collision):
        states['P10-50.0'] = state('按需采用结果', '新旧话语并发时调用。启用「采用撞车结果」的流程可按核对结果处置旧工作。')
    elif collision:
        states['P10-50.0'] = state('结果仅记录', '新旧话语并发时仍可发送模型请求并留痕。「采用撞车结果」未生效，结果不改变主流程。', archived=True)
    else:
        states['P10-50.0'] = state('当前未启用', '已保存的设置关闭了自动撞车决策，手动连接测试仍可使用这个请求。', archived=True)

    preparation = any(config.get('mode') == 'active' and config.get('preparation', False)
                      and config.get('continuation', True) for config in decisions)
    for code in ('P10-60.0', 'P20-30.0'):
        states[code] = (state('提前准备开启', '决策模式生效、提前准备与后续影响开关都打开时，按条件触发。')
                        if preparation else state('当前未启用' if roots else '默认未启用',
                            '提前准备链路需要主动决策、提前准备与后续影响三个条件，本快照归类时未同时启用。', archived=True))
    return states


def collect_prompts(versions, roots=()):
    root = REPO / PROMPT_DIR
    index = root / 'README.md'
    index_text = index.read_text(encoding='utf8')
    sections = prompt_sections(index_text)
    reviews = {}
    for line in (root / '逐项评审.md').read_text(encoding='utf8').splitlines():
        key_cell = re.match(rf'^\| (?:\[({CODE})\]\([^)]+\)|({CODE})) \|', line)
        if not key_cell:
            continue
        code = key_cell[1] or key_cell[2]
        purpose, basis, advice = (cell.strip() for cell in line[key_cell.end():].rstrip('|').split('|'))
        if code in reviews or not all((purpose, basis, advice)):
            raise ValueError(f'请核对逐项评审的 {code} 行')
        reviews[code] = {'purpose': purpose, 'basis': basis, 'advice': advice}
    retired = set(re.findall(rf'({CODE})\s*已退役', index_text))
    documents = {p.name.split('-', 2)[0] + '-' + p.name.split('-', 2)[1]: p
                 for p in root.glob('P*.md') if re.match(CODE, p.name)}
    doc_texts = {code: file.read_text(encoding='utf8') for code, file in documents.items()}
    states = prompt_usage_states(roots)
    results, revisions = [], {}
    for code in sorted(sections.keys() | documents.keys(), key=lambda value: tuple(map(int, re.findall(r'\d+', value)))):
        name, overview, linked, anchor = sections.get(code, ('', '', None, None))
        doc = root / linked if linked else documents.get(code)
        if doc is not None and (not doc.is_file() or not doc.resolve().is_relative_to(root.resolve())):
            doc = None
        if code not in sections and doc is not None:
            name = doc.stem[len(code) + 1:]
        usage = states.get(code, {})
        if code in retired:
            usage = {**usage, 'status': '已退役', 'archived': True}
        path = doc or index
        content = doc.read_text(encoding='utf8') if doc else overview
        if anchor:
            content = document_section(content, code, anchor) or content
        current = [] if code in retired else current_requests(REPO, code, content, overview, doc_texts)
        current = [variant for variant in current if variant['parts']]
        for note in fenced(content, '配对手机的镜头关系'):
            for variant in current:
                variant['condition'] += '仅在配对手机采集已启用时追加镜头关系。载体取当前部署登记，是否有图按实际取材判断。'
                variant['parts'].append(part('部署 · 配对手机的镜头关系', note, optional=True))
        if code in ('P10-27.0', 'P10-30.0', 'P10-35.0', 'P10-80.0',
                    'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
            for sample in fenced(content, '已确认房间的档案归属'):
                for variant in current:
                    variant['condition'] += '房间已确认、当前住宅未确认时，单列房间的档案归属。住宅仍待现场确认。'
                    variant['parts'].append(part('User · 已确认房间的档案归属', sample, optional=True))
        for variant in current:
            if code in ('P10-27.0', 'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
                variant['condition'] += ('仅视觉暂认的住宅与房间同列暂认。无房名时只提示有独立参考的具体类别。待识别新帧最多沿用同段 10 秒内的有效档案历史。'
                                         '连续布局未能单独认出地点时，保留环境场已确认的范围。')
                if code.startswith('P20-'):
                    variant['condition'] += '正式回忆分别核对原话和最终检索词，只有两者、说话人、版本和检索范围都一致，才复用就绪的预读结果。仅流式改写检索词时，若主体的事件总数或预读命中数达到候选上限，只复用同一查询的向量。主认知正式回忆时仍查当前索引、过滤和核实。未就绪、过期或不匹配时按正式请求检索。预读候选不发给快思考。'
                    variant['condition'] += ('同期地点判断已列出的布局说明不在视觉段重复。'
                                             '有本轮人物原话和同帧有效描述，且本帧仅得候选或未辨认地点时，附答复范围。'
                                             '装入工具时，仅省略超过 24 小时未更新且无关的待补信息。追问、话题命中或指定交付仍可取回。')
                labels = ('暂认住宅和房间（择一）', '连续布局的适用范围', '同期地点判断的答复范围')
                blocks = fenced(content, '暂认房间与连续观察')
                variant['parts'].extend(part('User · ' + label, body, optional=True)
                                        for label, body in zip(labels, blocks))
            if code == 'P10-27.0':
                variant['condition'] += ('有人在场时优先选已有疑问。同段多次慢看达到停留时长仍未认回时，可临时询问地点、住宅内哪一间或与前一间的关系。'
                                         '临时询问不带问题编号。已确认房间没有专名也不追问。已选问题优先于原画面的唤醒线索。'
                                         '同段新角度稳定且明显有别于已确认原图时可比较。需复核的最新慢看原图在 30 秒内、同源不同图像达到停留时长且未确认房间时，也可询问。旧推断和猜测的档名不入问题。'
                                         '用户说话、尚在播报或已有紧急唤醒时让位。排队只限频，静默后可凭新图重试。完整播出才核对实际问句和原图。'
                                         '回执携带原提议的观察段和目标时，采图至播出上限为 90 秒。过期或换段不得改绑新图。'
                                         '历史经验排除暂认、撤回及冲突依据。暂认只在另有合格参考时可取可靠旧档，不补成当前目击。'
                                         '原生环境场不另读旧地点反思，切换观察段后不沿用旧房间卡和地点疑问。无单独对象且只据本地环境画面的疑问和经过随段到期，引文号不算对象。')
            elif code in ('P10-30.0', 'P10-35.0', 'P10-80.0', 'P10-90.0',
                          'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
                variant['condition'] += ('原生环境场按问题区分本帧所见与本段较早所见，均须有独立单帧依据。'
                                         '问及眼前时附本帧依据，过期观察、地点疑问和卡片原文不作目击。只问眼前时不附旧地点经验。')
                if code.startswith('P20-'):
                    variant['condition'] += '当前图未随请求发出且缺少独立描述时，可调用 P10-10.0 核对本轮有效原图。省去冲突的无描述提示，返回时再查原图有效性。'
                else:
                    variant['condition'] += '入口不另附快慢看旧文字、待判断线索和语音所附的画面描述。'
                labels = ('本帧与较早所见（按提问时段选用）', '本帧描述缺失时替换前两项')
                blocks = fenced(content, '新版环境场中的地点经验与本轮目击')
                variant['parts'].extend(part('User · ' + label, body, optional=True)
                                        for label, body in zip(labels, blocks))

        review = reviews.pop(code, None)
        if review is None and not code.startswith(('P40-', 'P70-', 'P75-')) and code not in ('P80-30.0', 'P80-40.0'):
            raise ValueError(f'{code} 缺少逐项评审，请同步 doc/提示词/逐项评审.md')
        other_modes = []
        if code == 'P10-22.0' and current:
            # Mirror VisionConfig without requiring the application or its
            # model dependencies in the standalone documentation builder.
            mode = os.environ.get('JSHI_VISION_PROCESSING_MODE', 'standard')
            active = '五帧连续观察' if mode == 'five_frame' else '结构化 · 只有当前图'
            other_modes = [v for v in current if v['label'] != active]
            current = [v for v in current if v['label'] == active]
        elif code == 'P10-30.0' and current:
            first_step, *other_modes = current
            current = [first_step]
        elif code == 'P80-70.0' and current:
            current, other_modes = current[:4], current[4:]
        elif code == 'P10-29.0' and current:
            frozen_29 = {'仅有匿名轨迹', '核对人物原词和出处'}
            other_modes = [v for v in current if v['label'] in frozen_29]
            current = [v for v in current if v['label'] not in frozen_29]
        elif code == 'P20-20.0' and current:
            other_modes = [v for v in current if '准备后收尾' in v['label']]
            current = [v for v in current if '准备后收尾' not in v['label']]
        elif code == 'P50-10.0' and current:
            other_modes = [v for v in current if v['label'].startswith('阿丘')]
            current = [v for v in current if not v['label'].startswith('阿丘')]
        elif code == 'P90-20.0' and current:
            frozen_labels = {'木头主认知', '苏西坡主认知', '阿丘主认知', '快思考合并模式', '木头写场', '交往片场写场', '苏西坡写场', '阿丘写场'}
            other_modes = [v for v in current if v['label'] in frozen_labels]
            current = [v for v in current if v['label'] not in frozen_labels]
        updated_match = re.search(r'(?:最近更新时间：|本项更新于\s*)(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})', content)
        updated_at = updated_match[1] if updated_match else ''
        result = record(path, code, name, GROUPS.get(code[:3], '其他'), code=code,
                        format=('已收录正文' if current else '仅登记组成') if code not in retired else '',
                        overview=(review['purpose'] if review else prompt_usage(code)), current=current, text=content,
                        **({'updatedAt': updated_at} if updated_at else {}), **usage)
        if other_modes:
            result['otherModes'] = other_modes
        if code in ('P10-80.0', 'P10-100.0'):
            result['otherModeOnly'] = True
        guide = section(content, '分步模式的材料与读法')
        if guide:
            for variant in current:
                variant['materialGuide'] = guide.strip()
        if review:
            result['review'] = review
        if code == 'P10-80.0' and (legacy := native_entry(content, 2)):
            result['legacyParts'] = legacy
        if overview and doc and overview != content:
            result['archiveIndex'] = overview
        results.append(result)
        if versions:
            revision_key = f'{source(path)}#{code}' if anchor or not doc else source(path)
            result['revisionKey'] = revision_key
            if revision_key not in revisions:
                revisions[revision_key] = revision_rows(path.relative_to(REPO), code, versions,
                    index_section=doc is None, anchor=anchor, is_current=content)
            if not result.get('updatedAt') and revisions[revision_key]:
                latest_date = revisions[revision_key][0].get('date')
                if latest_date:
                    result['updatedAt'] = latest_date[:16].replace('T', ' ')
    if reviews:
        raise ValueError(f'评审编号未登记到目录：{", ".join(reviews)}')
    return results, revisions


def json_lines(path, warnings):
    if not path.is_file():
        return
    invalid = 0
    try:
        with path.open(encoding='utf8', errors='replace') as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                row = read_json(line)
                if isinstance(row, dict):
                    yield line_number, row
                else:
                    invalid += 1
    except OSError:
        warnings.append(f'读取失败：{source(path)}')
    if invalid:
        warnings.append(f'{source(path)} 有 {invalid} 行无法读取')


def call_identity(purpose, system):
    code, title = PURPOSES.get(purpose, ('', label(purpose, '模型调用')))
    if not isinstance(system, str):
        return code, title
    if purpose == 'introspection':
        for phrase, result in (
                ('评价匠石这次看到的自省候选', ('P80-50.0', '压力容器比较')),
                ('先读这个人、地点或行程已有的经验', ('P80-60.0', '按范围回顾环境场')),
                ('将同一对象（人物、地点或匠石自身）的活跃经验按需压缩为比原文更短的完整中文视图', ('P80-65.0', '经验分档与预算取舍')),
                ('当某类经验（人物、地点或匠石自身）超出长期存储字节预算', ('P80-65.0', '经验分档与预算取舍')),
                ('只调查当时处理这句话需要什么', ('P80-80.0', '回忆调查')),
                ('评价一次回忆，为后续检索', ('P80-30.0', '回忆评价')),
                ('你在回顾几段旧经历', ('P80-40.0', '旧经历再加工'))):
            if phrase in system:
                return result
    if purpose == 'voice_jev_reply':
        if '按已接受的入口和短答许可生成自然短答' in system:
            return 'P10-100.0', '原生短答生成'
        if '先弄清这次为什么值得回看现场' in system:
            return 'P10-27.0', '现场回应'
    if purpose == 'voice_jev':
        if '你是匠石第一次JEV：在主认知之前，对本批信封' in system:
            return 'P10-75.0', '旧批量入口'
        if '单条兼容JEV' in system:
            return 'P10-70.0', '单条兼容 JEV'
        if ('【preparation】' in system
                or '于同一次请求决定是否直接回应' in system
                or '在同一次请求里决定' in system):
            return 'P10-30.0', '快思考 · 合并'
    return code, title


def _local_file(root, path):
    """Confine offline reads to ordinary files in the selected tree."""
    try:
        return (path.is_file() and path.stat().st_nlink == 1
                and path.resolve() == root.resolve() / path.relative_to(root))
    except (OSError, ValueError):
        return False


def _manifest(root, path):
    if _local_file(root, path):
        try:
            payload = read_json(path.read_text(encoding='utf8'))
            if isinstance(payload, dict):
                return payload
        except (OSError, UnicodeError):
            pass
    return {}


def diagnostic_files(root, name, warnings):
    """Include the two hot generations. Never count samples as additional calls."""
    marker = root / 'space_manifest.json'
    if not marker.exists() and not marker.is_symlink():
        # Only explicitly selected legacy roots can reach this branch.
        path = root / name
        for item in (path.with_suffix('.jsonl.1'), path.with_suffix('.previous.jsonl'), path):
            if _local_file(root, item):
                yield item
        return
    space = _manifest(root, marker)
    directory = root / 'diagnostics'
    if not space.get('space_id') or not directory.is_dir() or directory.is_symlink():
        return
    runs = []
    for folder in directory.iterdir():
        if not re.fullmatch('[0-9a-f]{32}', folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        run = _manifest(root, root / 'runs' / folder.name / 'run_manifest.json')
        if (run.get('run_id') != folder.name or run.get('space_id') != space['space_id']
                or run.get('run_purpose') != space.get('run_purpose')):
            warnings.append(f'运行清单缺失或归属不符，跳过 {source(folder)}')
            continue
        runs.append((run.get('started_at') or '', folder))
    for _, folder in sorted(runs):
        path = folder / name
        for item in (path.with_suffix('.previous.jsonl'), path):
            if _local_file(root, item):
                yield item


def collect_calls(root, limit, warnings):
    history = []
    calls = deque(maxlen=limit)
    for path in diagnostic_files(root, 'step_inputs.jsonl', warnings):
        systems = {}
        for line, row in json_lines(path, warnings):
            if row.get('kind') == 'prompt':
                systems[row.get('hash')] = row.get('text')
            elif row.get('kind') == 'call':
                calls.append((path, line, row, systems))
    for path, line, row, systems in reversed(calls):
        purpose = row.get('purpose')
        system = systems.get(row.get('system_hash'))
        code, title = call_identity(purpose, system)
        history.append(record(path, line, title, '提示词实录', at=date(row.get('at')), code=code,
            model=row.get('model'), status='已记录', purpose=purpose,
            system=system, user=row.get('user_text'),
            refs=references(row), data=row))

    calls_by_id = {}
    for path in diagnostic_files(root, 'decision_calls.jsonl', warnings):
        for line, row in json_lines(path, warnings):
            if (call_id := label(row.get('id'))) and row.get('kind') in ('request', 'result'):
                identity = (path.parent, call_id)
                entry = calls_by_id.pop(identity, {})
                entry[row['kind']] = (path, line, row)
                calls_by_id[identity] = entry
    for (_, call_id), entry in list(reversed(calls_by_id.items()))[:limit]:
        path, line, row = entry.get('request') or entry['result']
        result = entry.get('result', (None, None, {}))[2]
        body = row.get('body') or {}
        purpose = row.get('purpose')
        code, title = PURPOSES.get(purpose, ('', label(purpose, '原生决策')))
        history.append(record(path, call_id, title, '原生决策实录', code=code,
            model=result.get('model') or (body.get('model') if isinstance(body, dict) else None),
            status=result.get('status') or '仅有请求', duration=number(result.get('elapsed_ms')),
            refs=[call_id, *references(row)], data=row, response=result or None))
    return history


def collect_timings(root, limit, warnings):
    results = []
    definitions = [
        ('model_calls.jsonl', '模型响应', 'total_ms'), ('activity_timings.jsonl', '流程耗时', 'total_ms'),
        ('write_timings.jsonl', '写场耗时', 'total_ms'), ('voice_latency.jsonl', '语音延迟', None),
        ('memory_phase_timings.jsonl', '记忆阶段', 'total_ms'),
        ('summary.jsonl', '运行分钟汇总', None),
    ]
    for filename, group, duration_field in definitions:
        entries = deque(maxlen=limit)
        for path in diagnostic_files(root, filename, warnings):
            for line, row in json_lines(path, warnings):
                if row.get('kind') != 'prewarm':
                    entries.append((path, line, row))
        for path, line, row in reversed(entries):
            purpose = row.get('purpose') or row.get('operation') or row.get('stage') or row.get('phase')
            code, title = PURPOSES.get(purpose, ('', label(purpose, group)))
            if filename == 'summary.jsonl' and number(row.get('minute_utc')) is not None:
                results.append(record(path, line, label(row.get('stream'), group), group,
                    at=date(row['minute_utc'] * 60), data=row, refs=[]))
                continue
            end = row.get('end_to_end') or {}
            elapsed = number(row.get(duration_field))
            basis = duration_field
            if group == '流程耗时' and isinstance(end, dict) and number(end.get('complete_ms')) is not None:
                elapsed, basis = end['complete_ms'], 'end_to_end.complete_ms'
            if group == '语音延迟':
                for field in ('elapsed_ms', 'audio_end_received_to_display_ack_upper_ms',
                              'audio_end_received_to_text_sent_ms', 'audio_end_received_to_result_ready_ms'):
                    if number(row.get(field)) is not None:
                        elapsed, basis = row[field], field
                        break
            results.append(record(path, line, title, group, code=code, purpose=purpose,
                at=date(row.get('at_ms'), millis=True) or date(row.get('started_at')),
                duration=elapsed, basis=basis, model=row.get('model'), status=row.get('status'),
                refs=references(row), data=row))
    return results


def file_signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def copy_database(path, directory):
    files = (path, path.with_name(path.name + '-wal'))
    for _ in range(2):
        before = [file_signature(file) for file in files]
        if before[0] is None:
            raise FileNotFoundError(path)
        try:
            for file, signature in zip(files, before):
                copy = directory / file.name
                if signature is None:
                    copy.unlink(missing_ok=True)
                else:
                    shutil.copyfile(file, copy)
        except FileNotFoundError:
            continue
        if before == [file_signature(file) for file in files]:
            return directory / path.name
    raise sqlite3.OperationalError('数据库在复制过程中变动')


@contextmanager
def db_open(path):
    with ExitStack() as stack:
        db = None
        with path.open('rb') as handle:
            wal_mode = handle.read(20)[18:20] == b'\x02\x02'
        sidecars_exist = all(path.with_name(path.name + suffix).is_file() for suffix in ('-wal', '-shm'))
        if not wal_mode or sidecars_exist:
            try:
                direct = stack.enter_context(closing(sqlite3.connect(
                    path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)))
                direct.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
                db = direct
            except sqlite3.OperationalError as exc:
                if not any(text in str(exc) for text in ('unable to open database file', 'readonly database')):
                    raise
        if db is None:
            # Missing WAL sidecars would be created by some SQLite versions, even on read.
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='jshi-inspector-db-')))
            db = stack.enter_context(closing(sqlite3.connect(copy_database(path, directory), timeout=1)))
            db.execute('PRAGMA query_only=ON')
        db.row_factory = sqlite3.Row
        yield db


def decode_fields(row):
    return {name: (read_json(value, value) if isinstance(value, str) and value[:1] in '[{'
                   else f'二进制数据（{len(value)} 字节）' if isinstance(value, bytes) else value)
            for name, value in dict(row).items()}


def visual_asset(db, row, identifier, target):
    frame = row.get('description_frame') or row.get('frame')
    result = db.execute('SELECT a.data FROM frames f JOIN assets a ON a.id=f.asset '
                        'WHERE f.id=? AND f.subject=? AND length(a.data)<=? LIMIT 1',
                        (frame, row.get('subject'), 2 * 1024**2)).fetchone()
    if not result or not isinstance(result[0], bytes):
        return None
    content = result[0]
    if content.startswith(b'\xff\xd8\xff'):
        extension = 'jpg'
    elif content.startswith(b'\x89PNG\r\n\x1a\n'):
        extension = 'png'
    elif content.startswith(b'RIFF') and content[8:12] == b'WEBP':
        extension = 'webp'
    else:
        return None
    name = f'media/{identifier}.{extension}'
    (target / name).write_bytes(content)
    return name


def collect_db(root, target, limit, warnings):
    output = []
    for relative, tables in TABLES.items():
        path = root / relative
        if not path.is_file():
            continue
        try:
            with db_open(path) as db:
                existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                pictures = 0
                for table, (title, order) in tables.items():
                    if table not in existing:
                        continue
                    columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
                    order = order if order in columns else 'rowid'
                    query = f'SELECT rowid AS _rowid_, * FROM "{table}" ORDER BY {order} DESC LIMIT ?'
                    for row in db.execute(query, (limit,)):
                        data = decode_fields(row)
                        preview = next((data[k] for k in ('text', 'description', 'content', 'original', 'value')
                                        if isinstance(data.get(k), str) and data[k]), '')
                        stamp = next((data[k] for k in ('created_at', 'recorded_at', 'occurred_at',
                                      'stamp', 'captured', 'created', 'at') if data.get(k) is not None), None)
                        identity = f"{table}:{data.pop('_rowid_')}"
                        refs = references(data)
                        if isinstance(data.get('id'), str):
                            refs.insert(0, data['id'])
                        item = record(path, identity, preview[:110] or label(data.get('kind'), title),
                            title, at=date(stamp), table=table, status=data.get('status') or data.get('state'),
                            refs=refs, data=data)
                        if table == 'snapshots' and {'frames', 'assets'} <= existing and pictures < 24:
                            if media := visual_asset(db, data, item['id'], target):
                                item['image'] = media
                                pictures += 1
                        output.append(item)
        except (sqlite3.Error, OSError):
            warnings.append(f'无法只读打开或查询：{source(path)}')
    return output


def json_file(path, warnings):
    try:
        with path.open(encoding='utf8') as handle:
            value = read_json(handle.read())
            if value is not None:
                return value
    except OSError:
        pass
    warnings.append(f'无法读取 JSON：{source(path)}')
    return None


def fresh_files(paths, limit):
    dated = []
    for path in paths:
        try:
            if path.is_file():
                dated.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    return [path for _, path in sorted(dated, reverse=True)[:limit]]


def collect_scenes(root, limit, warnings):
    results = []
    for path in fresh_files((root / 'jev_scenes').glob('*/*.json'), limit):
        row = json_file(path, warnings)
        if not isinstance(row, dict):
            continue
        revisions = []
        for suffix in ('.history.jsonl', '.archive.jsonl'):
            related = path.with_suffix(suffix)
            entries = deque((item for _, item in json_lines(related, warnings)), maxlen=30)
            if entries:
                revisions.append({'title': '历史修订' if 'history' in suffix else '已归档事件',
                                  'source': source(related), 'data': list(entries)})
        scene = row.get('scene')
        stored_revisions = row.get('revisions') or []
        revision = next((r for r in reversed(stored_revisions)
                         if isinstance(r, dict) and r.get('version') == row.get('version')), {})
        results.append(record(path, path.stem, label(scene, '会话片场')[:110], 'JEV 会话片场',
            at=date(revision.get('at'), millis=True), version=row.get('version'),
            refs=[path.stem, *references(row)], data=row, sections=revisions))
    return results


def audio_wav(db, root, row, duration):
    if duration is None or duration == 0 or duration > 300_000 or row['start_ms'] < 0:
        return None
    begin, end = row['start_ms'] * 32, row['end_ms'] * 32
    cursor, segments = begin, []
    digest = hashlib.sha256(str(row['capture']).encode()).hexdigest()
    for start, size in db.execute('SELECT start,size FROM chunks WHERE capture=? AND start<? '
                                  'AND start+size>? ORDER BY start', (row['capture'], end, begin)):
        stop = min(end, start + size)
        if start > cursor:
            return None
        if stop <= cursor:
            continue
        path = root / f'{digest}-{start}.pcm'
        if not path.resolve().is_relative_to(root.resolve()):
            return None
        try:
            with path.open('rb') as handle:
                handle.seek(cursor - start)
                segment = handle.read(stop - cursor)
        except OSError:
            return None
        if len(segment) != stop - cursor:
            return None
        segments.append(segment)
        cursor = stop
        if cursor == end:
            output = io.BytesIO()
            with wave.open(output, 'wb') as handle:
                handle.setparams((1, 2, 16_000, 0, 'NONE', 'not compressed'))
                handle.writeframes(b''.join(segments))
            return output.getvalue()
    return None


def collect_audio(root, target, limit, warnings):
    results = []
    audio_root = root / 'recent_audio'
    indexes = [audio_root / 'index.sqlite3', *sorted(audio_root.glob('*/index.sqlite3'))]
    for path in (db for db in indexes if db.is_file()):
        try:
            with db_open(path) as db:
                query = 'SELECT * FROM inputs ORDER BY created DESC LIMIT ?'
                for row in db.execute(query, (limit,)):
                    data = decode_fields(row)
                    metadata = data['metadata'] if isinstance(data['metadata'], dict) else {}
                    transcript = metadata.get('transcript')
                    transcript = transcript if isinstance(transcript, dict) else {}
                    title = transcript.get('text') or transcript.get('transcript') or '麦克风片段'
                    start, end = row['start_ms'], row['end_ms']
                    duration = number(end - start) if isinstance(start, int) and isinstance(end, int) else None
                    item = record(path, row['id'], label(title, '麦克风片段'), '麦克风录音', at=date(row['created']),
                                  duration=duration, data=data, refs=[row['id'], *references(metadata)])
                    wav = audio_wav(db, path.parent, row, duration)
                    if wav:
                        name = f'media/{item["id"]}.wav'
                        (target / name).write_bytes(wav)
                        item['media'] = name
                    results.append(item)
        except (sqlite3.Error, OSError):
            warnings.append(f'无法读取录音索引：{source(path)}')
    return results


def filename_day(path):
    match = re.search(r'(?<!\d)(20\d{2})-?(\d{2})-?(\d{2})(?!\d)', path.stem)
    if match:
        try:
            return datetime(*map(int, match.groups())).date().isoformat()
        except ValueError:
            pass
    return None


def collect_reports(target, limit, warnings, *, with_work):
    history, reports = [], []
    folders = [(REPO / PROMPT_DIR / '实际例子', '真实调用示例'),
               (REPO / PROMPT_DIR / '历史例子', '历史调用示例')]
    if with_work:
        folders.append((REPO / 'work', '测试报告'))
    for folder, group in folders:
        paths = list(folder.glob('*.json'))
        if group != '测试报告':
            paths.extend(folder.glob('*.md'))
        for path in fresh_files(paths, limit):
            code = re.match(CODE, path.name)
            fields = {'code': code[0] if code else '', 'day': filename_day(path)}
            if path.suffix == '.md':
                fields['text'] = path.read_text(encoding='utf8')
            else:
                data = json_file(path, warnings)
                if data is None:
                    continue
                fields['data'] = data
            item = record(path, path.name, path.stem, group, **fields)
            (reports if group == '测试报告' else history).append(item)
    if with_work:
        for path in fresh_files((REPO / 'work').glob('*.wav'), limit):
            if not path.stat().st_size <= 32 * 1024**2:
                continue
            item = record(path, path.name, path.stem, '测试录音', day=filename_day(path))
            item['media'] = f'media/{item["id"]}.wav'
            shutil.copyfile(path, target / item['media'])
            reports.append(item)
    return history, reports


def test_roots(parents, count):
    roots = set()
    for parent in parents:
        for path in parent.rglob('space_manifest.json'):
            manifest = _manifest(parent, path)
            if (manifest.get('run_purpose') in ('test', 'benchmark', 'replay')
                    and manifest.get('space_id') and manifest.get('root') == str(path.parent.resolve())):
                roots.add(path.parent)
    return sorted(roots, key=lambda p: p.stat().st_mtime, reverse=True)[:count]


def write_data(target, name, value):
    content = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    (target / 'data' / f'{name}.js').write_text(
        f'window.inspectorData[{json.dumps(name)}]={content};\n', encoding='utf8')


def snapshot_counts(sets):
    counts = {name: len(rows) for name, rows in sets.items()}
    counts['prompt-archive'] = sum(row.get('archived', False) for row in sets['prompts'])
    counts['prompts'] = sum(not row.get('archived') and not row.get('otherModeOnly') for row in sets['prompts'])
    return counts


def refresh_prompts(target, previous):
    """Reuse the captured runtime records and update the prompt library in the new snapshot."""
    def saved(name):
        raw = (previous / 'data' / f'{name}.js').read_text(encoding='utf8').strip()
        prefix = f'window.inspectorData[{json.dumps(name)}]='
        if not raw.startswith(prefix) or not raw.endswith(';'):
            raise ValueError(f'无法读取已有快照中的 {name}')
        return json.loads(raw[len(prefix):-1])

    manifest = saved('manifest')
    roots = [REPO / path for path in manifest.get('roots', [])]
    prompts, revisions = collect_prompts(manifest['versions'], roots)
    shutil.copytree(previous, target, dirs_exist_ok=True)
    shutil.copytree(HERE / 'web', target, dirs_exist_ok=True)
    warnings = []
    examples, _ = collect_reports(target, manifest['limit'], warnings, with_work=False)
    history = [r for r in saved('history') if r['group'] not in ('真实调用示例', '历史调用示例')]
    for row in history:
        if row['group'] == '提示词实录' and row.get('purpose'):
            row['code'], row['title'] = call_identity(row['purpose'], row.get('system'))
    history = sort_recent([*history, *examples])
    manifest['counts'].update(snapshot_counts({'prompts': prompts, 'history': history}))
    manifest['promptsBuilt'] = datetime.now(BEIJING).isoformat(timespec='seconds')
    manifest['warnings'] = list(dict.fromkeys([*manifest['warnings'], *warnings]))
    for name, data in (('prompts', prompts), ('revisions', revisions), ('history', history), ('manifest', manifest)):
        write_data(target, name, data)


def build(target, args, roots):
    shutil.copytree(HERE / 'web', target, dirs_exist_ok=True)
    target.chmod(0o700)
    (target / 'data').mkdir()
    (target / 'media').mkdir()
    (target / '.jshi-debug-inspector').touch()
    prompts, versions = collect_prompts(args.versions, roots)
    warnings = []
    test_paths = test_roots(args.test_dir, args.test_limit)
    history, reports = collect_reports(target, args.limit, warnings, with_work=bool(args.test_dir))
    metrics, scenes, audio, database = [], [], [], []
    for root in dict.fromkeys([*roots, *test_paths]):
        history.extend(collect_calls(root, args.limit, warnings))
        metrics.extend(collect_timings(root, args.limit, warnings))
        scenes.extend(collect_scenes(root, args.limit, warnings))
        audio.extend(collect_audio(root, target, args.audio_limit, warnings))
        rows = collect_db(root, target, args.limit, warnings)
        scenes.extend(row for row in rows if row['table'] in ('situation_events', 'situation_fields', 'snapshots'))
        database.extend(rows)
    audio.extend(row for row in reports if row.get('media'))
    database.extend(row for row in reports if not row.get('media'))
    sets = {'prompts': prompts, 'history': sort_recent(history), 'scenes': sort_recent(scenes),
            'audio': sort_recent(audio), 'timings': sort_recent(metrics), 'database': sort_recent(database)}
    for name, rows in sets.items():
        write_data(target, name, rows)
    write_data(target, 'revisions', versions)
    write_data(target, 'manifest', {'built': datetime.now(BEIJING).isoformat(timespec='seconds'),
        'counts': snapshot_counts(sets), 'limit': args.limit,
        'audioLimit': args.audio_limit, 'versions': args.versions, 'docsOnly': args.docs_only,
        'roots': [source(p) for p in roots], 'tests': [source(p) for p in test_paths], 'warnings': warnings})


def positive(raw):
    value = int(raw)
    if not 1 <= value <= 100_000:
        raise argparse.ArgumentTypeError('请输入 1–100000 之间的整数')
    return value


def main():
    parser = argparse.ArgumentParser(description='生成独立的本地调试查看器，不启动匠石或模型。')
    parser.add_argument('--output', type=Path, default=REPO / 'dist/debug-inspector')
    parser.add_argument('--data-dir', type=Path, action='append', default=[], help='运行数据目录，可重复')
    parser.add_argument('--test-dir', type=Path, action='append', default=[], help='隔离测试目录，可重复')
    parser.add_argument('--docs-only', action='store_true', help='只导出项目提示词文档、例子和 Git 版本')
    parser.add_argument('--refresh-prompts', action='store_true', help='更新已有快照的提示词与文档示例；首次生成文档快照')
    parser.add_argument('--limit', type=positive, default=250, help='每份日志、每张表和各报告目录的条目上限')
    parser.add_argument('--audio-limit', type=positive, default=40, help='每个录音索引的片段上限')
    parser.add_argument('--test-limit', type=positive, default=8, help='每次导出包括的测试数据目录数')
    parser.add_argument('--versions', type=int, default=6, help='每份文档导出的最近 Git 版本数，0 跳过')
    args = parser.parse_args()
    if not 0 <= args.versions <= 100:
        parser.error('--versions 必须在 0–100 之间')
    if args.refresh_prompts:
        args.docs_only = True
    if args.docs_only and (args.data_dir or args.test_dir):
        parser.error('--docs-only 无法和数据目录选项一起使用')
    # A fresh export must not silently combine live profiles and tests, or
    # discover private data left behind by an earlier checkout.
    if not args.data_dir and not args.test_dir:
        args.docs_only = True
    roots = [p.resolve() for p in args.data_dir]
    args.test_dir = [p.resolve() for p in args.test_dir]
    for path in [*roots, *args.test_dir]:
        if not path.is_dir():
            parser.error(f'数据目录不存在：{path}')
    for root in roots:
        if any((p / 'space_manifest.json').exists() for p in root.parents):
            parser.error('请指定完整的数据空间，不能单独导出运行子目录')
    output = args.output.expanduser().resolve()
    if output.exists() and (not output.is_dir() or not (output / '.jshi-debug-inspector').is_file()):
        parser.error(f'输出必须是新目录或此前生成的查看器目录：{output}')
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in [*roots, *args.test_dir]):
        parser.error('输出目录与数据目录不能重叠')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix='.debug-inspector-') as work:
        target = Path(work) / 'snapshot'
        target.mkdir()
        if args.refresh_prompts and output.exists():
            refresh_prompts(target, output)
        else:
            build(target, args, roots)
        old = Path(work) / 'previous'
        if output.exists():
            output.rename(old)
        try:
            target.rename(output)
        except BaseException:
            if old.exists() and not output.exists():
                old.rename(output)
            raise
    print(output / 'index.html')


if __name__ == '__main__':
    main()
