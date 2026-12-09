"""Extract the current request blocks without importing the inference runtime."""
from __future__ import annotations

import ast
from functools import lru_cache
import json
import re


FENCE = re.compile(r'^ {0,3}(\x60{3,}|~{3,})[^\n]*\n(.*?)^ {0,3}\1[ \t]*$', re.M | re.S)
HEAD = re.compile(r'^(#{1,6}) +(.*)$', re.M)


@lru_cache(maxsize=128)
def headings(text):
    masked = FENCE.sub(lambda match: re.sub(r'[^\n]', ' ', match[0]), text)
    return tuple(HEAD.finditer(masked))


def section(text, pattern, occurrence=0):
    titles = headings(text)
    matches = [i for i, title in enumerate(titles) if re.fullmatch(pattern, title[2])]
    if occurrence >= len(matches):
        return ''
    start = matches[occurrence]
    heading = titles[start]
    end = next((other.start() for other in titles[start + 1:] if len(other[1]) <= len(heading[1])), len(text))
    return text[heading.end():end]


def blocks(text):
    return [m[2].rstrip('\n') for m in FENCE.finditer(text)]


def after(text, marker, position=0):
    start = text.find(marker)
    items = blocks(text[start + len(marker):]) if start >= 0 else []
    return items[position] if position < len(items) else ''


def fenced(text, pattern, occurrence=0):
    return blocks(section(text, pattern, occurrence))


def join_blocks(*items):
    return '\n\n'.join(item for item in items if item)


@lru_cache(maxsize=60)
def syntax(path):
    if not path.is_file():
        return None
    return ast.parse(path.read_text(encoding='utf8'), filename=str(path))


def assignments(tree, owner=None):
    if tree is None:
        return {}
    if owner:
        tree = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner), None)
        if tree is None:
            return {}
    return {target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)}


def literal_text(node, values):
    if isinstance(node, ast.Name):
        return literal_text(values.get(node.id), values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return literal_text(node.left, values) + literal_text(node.right, values)
    if isinstance(node, ast.JoinedStr):
        return ''.join('{' + ast.unparse(part.value) + '}' if isinstance(part, ast.FormattedValue)
                       else literal_text(part, values) for part in node.values)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if node is None:
        return ''
    raise ValueError(f'提示词不是可直接读取的字符串：{ast.unparse(node)}')


def literal(path, name, owner=None):
    root = syntax(path)
    values = assignments(root, owner)
    return literal_text(values.get(name), assignments(root) | values).strip()


def sent_text(path, task):
    """Read fixed strings and placeholders from a complete_json call with inline messages."""
    root = syntax(path)
    if root is None:
        return {}
    for node in ast.walk(root):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'complete_json' and len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == task
                and isinstance(node.args[1], ast.List)):
            return {item.values[0].value: literal_text(item.values[1], assignments(root)).strip()
                    for item in node.args[1].elts if isinstance(item, ast.Dict)}
    return {}


def function_text(path, name, variable=None):
    tree = syntax(path)
    node = next((node for node in getattr(tree, 'body', ())
                 if isinstance(node, ast.FunctionDef) and node.name == name), None)
    if node is None:
        return ''
    selected = (assignments(node).get(variable) if variable else
                next((item.value for item in node.body if isinstance(item, ast.Return)), None))
    return literal_text(selected, assignments(tree)).strip()


def part(label, text, *, optional=False):
    return {'label': label, 'text': text, 'optional': optional}


def choice(label, *parts, condition='', links=()):
    return {'label': label, 'condition': condition,
            'parts': [item for item in parts if item['text']], 'links': list(links)}


def pair(label, system, user, **options):
    return choice(label, part('System', system), part('User', user), **options)


def first(items):
    return items[0] if items else ''


def last(items):
    return items[-1] if items else ''


def documented_pair(text, code, label='当前请求', occurrence=0):
    base = re.escape(code.removesuffix('.0'))
    system = fenced(text, rf'{base}\.1 · .*', occurrence)
    user = fenced(text, rf'{base}\.2 · .*', occurrence)
    return pair(label, first(system), first(user) if len(user) == 1 else last(user))


def quick_view(text):
    # Both the text-only path and the structured path have current callers.
    single = blocks(text.split('**当前 P10-22.0 请求模板。**', 1)[1].split('**旧版', 1)[0])
    structured = blocks(text.split('新版公开实录待补', 1)[0])
    five, five_schema, current_task, compare_task, single_schema, double_schema = structured
    plain_task, plain_compare, image, old_image, old_text, ending = single
    variants = [choice('五帧连续观察', part('User · 五组文字与 JPEG', five),
                       part('传输 Schema', five_schema, optional=True),
                       condition='五帧按采样时刻排序，末图决定当前人物可见性。')]
    for label, initial, comparison in (('结构化', current_task, compare_task), ('纯文字', plain_task, plain_compare)):
        for name, pieces in (('只有当前图', (initial, image)),
                             ('附旧场图', (comparison, image, old_image, ending)),
                             ('只有旧场文字作参照', (comparison, image, old_text, ending))):
            schema = double_schema if name == '附旧场图' else single_schema
            variants.append(choice(f'{label} · {name}', part('User · 按顺序发送', '\n'.join(pieces)),
                part('传输 Schema', schema if label == '结构化' else '', optional=True),
                condition='常规快看已接环境场整理器。' if label == '结构化' else '常规快看未接环境场整理器。'))
    return variants


def native_entry(text, protocol=1):
    materials = fenced(text, '实际提示词全文')
    if len(materials) < 3:
        return ()
    return part('原生 State.material', materials[0]), part('原生 Questions', materials[protocol])


def native_prepare(text):
    fields = fenced(text, '实际提示词全文')
    if len(fields) < 5:
        return ()
    return (part('处理需求 · State.material', fields[0]), part('处理需求 · Questions', fields[1]),
            part('短答生成 · System', first(fenced(text, '短答生成 · system')), optional=True),
            part('短答生成 · User', last(fenced(text, '短答生成 · user')), optional=True))


def fast_thinking(text, docs):
    system = fenced(text, r'P10-30\.1\.0 · .*')
    split_user = fenced(text, r'P10-30\.2\.0 · .*')
    combined_user = last(fenced(text, r'P10-30\.2\.1 · .*'))
    face = part('按需追加 · User 面孔登记', first(split_user), optional=True)
    appendix = fenced(text, '默认分步模式 · 第一步提示词全文')
    additions = [part(label, body, optional=True) for label, body in zip(
        ('有在途事项 · System', '有待判断的播放 · System', '有写场记录 · System',
         '收到仍需判断的原话 · System'), appendix[:4])]
    handoff = documented_pair(docs['P10-35.0'], 'P10-35.0')
    prep = native_prepare(docs['P10-100.0'])
    return [
        choice('模式一 · 常规分步',
               part('第一步 · System', first(system)), part('第一步 · User', last(split_user)), face,
               part('单句点名快答 · System 替换段', last(system) if len(system) > 1 else '', optional=True),
               *additions,
               *(part('第二步 · ' + block['label'], block['text'], optional=True) for block in handoff['parts']),
               condition='默认模式。先判断本批原话，仍需补齐交接条件时再发第二步。'),
        choice('模式二 · 合并',
               part('System', first(fenced(text, r'P10-30\.1\.1 · .*'))),
               part('User', combined_user), face, *additions,
               condition='一次聊天请求完成入口判断与回应准备，使用 preparation 字段。'),
        choice('模式三 · 原生决策', *native_entry(docs['P10-80.0']), *prep,
               part('原生入口未通过 · 兼容 System',
                    first(fenced(text, r'P10-30\.1\.2 · .*')), optional=True),
               part('原生入口未通过 · 兼容 User', combined_user, optional=True),
               condition='先做原生入口。进入 prepare 才判断处理需求，获准短答时再生成文字。'
                         '入口不适用时走兼容判断，已有有效入口后续处理失败则交主认知。',
               links=(('P10-80.0', '原生入口'), ('P10-100.0', '处理需求与短答'))),
    ]


def optional_source(system, user=''):
    return [pair('当前固定指令', system, user)] if system else []


def rems_prompt(repo, code):
    root = repo.parent / 'JShi_memory/src/rems'
    prompts = root / 'llm/prompts.py'
    if not prompts.is_file():
        return []
    if code == 'P70-05.0':
        return optional_source(literal(prompts, 'ROLE_EXTRACTION_SYSTEM'),
                               literal(prompts, 'ROLE_EXTRACTION_USER'))
    if code in ('P70-20.0', 'P70-30.0'):
        path, task = (('services/white_painting_portrait.py', 'person_portrait') if code == 'P70-20.0'
                      else ('experience/person_composer.py', 'experience_portrait'))
        sent = sent_text(root / path, task)
        return optional_source(sent.get('system', ''), sent.get('user', ''))
    if code == 'P75-05.0':
        def rule(name):
            return literal(prompts, name)

        full = join_blocks(rule('ENRICHMENT_FULL_SUMMARY_SECTION'), rule('ENRICHMENT_FULL_ROLE_BRIDGE'),
                           rule('ROLE_EXTRACTION_CORE_RULES'), rule('ENRICHMENT_FULL_ROLE_FOOTER'))
        summary = join_blocks(rule('ENRICHMENT_SUMMARY_ONLY_INTRO'), rule('ENRICHMENT_SUMMARY_A_RULES'),
                              rule('ENRICHMENT_SUMMARY_ONLY_SYSTEM_SUFFIX'))
        return [pair(label, system, rule(user), condition='System 开头按记忆引擎的单人或多人配置追加说明。')
                for label, system, user in (
                    ('摘要与完整角色', full, 'ENRICHMENT_FULL_USER'),
                    ('摘要与角色名', rule('ENRICHMENT_SUMMARY_AND_NAMES_SYSTEM'), 'ENRICHMENT_SUMMARY_AND_NAMES_USER'),
                    ('仅生成摘要', summary, 'ENRICHMENT_SUMMARY_ONLY_USER'),
                    ('提取记忆事实', rule('ENRICHMENT_MEMORY_SYSTEM'), 'ENRICHMENT_MEMORY_USER'))]
    if code == 'P75-10.0':
        system = function_text(prompts, 'small_event_boundary_system')
        return [
            pair('按来源时段切小事件', system, '## Memory Buffer（时间段提示间隔，明确延续关系可跨段）\n'
                 '[{句号}] 时间段{段号}｜{来源时刻}｜{原话}',
                 condition='已启用轻量记忆提炼，且原话有时段记录。'),
            pair('仅按句号切小事件', system, '## Memory Buffer（时间未知，不推断连续发生）\n{带编号的原话列表}',
                 condition='已启用轻量记忆提炼，此次缺少时段记录。'),
            pair('兼容完整事件模式', literal(prompts, 'BOUNDARY_SYSTEM'), literal(prompts, 'BOUNDARY_USER')),
        ]
    if code == 'P75-15.0':
        return [
            pair('按目标长度切前段', function_text(prompts, 'overlong_length_split_messages', 'system'),
                 function_text(prompts, 'overlong_length_split_messages', 'user')),
            pair('兼容比例区间', literal(prompts, 'OVERLONG_UC_SPLIT_SYSTEM'),
                 literal(prompts, 'OVERLONG_UC_SPLIT_USER')),
        ]
    if code == 'P75-20.0':
        sent = sent_text(root / 'services/refinement_service.py', 'boundary_detection')
        return optional_source(sent.get('system', ''), '[{事件序号}] 来源时间：{起点} 至 {终点}\n{原文或已提炼的L1}')
    if code == 'P75-30.0':
        return optional_source(literal(prompts, 'ENRICHMENT_MEMORY_SYSTEM'), literal(prompts, 'ENRICHMENT_MEMORY_USER'))
    if code == 'P75-40.0':
        return optional_source(literal(prompts, 'DECORATION_SYSTEM'), literal(prompts, 'DECORATION_USER'))
    return []


def current_requests(repo, code, text, overview, docs):
    rendered = []
    for heading in headings(text):
        if heading[2].startswith('组包模板 · '):
            system, user = fenced(text, re.escape(heading[2]))
            rendered.append(pair(heading[2].removeprefix('组包模板 · '), system, user,
                                 condition='按标示配置离线展开，变量来自本次取材；模型实录见相关实录。'))
    if rendered and code not in ('P10-27.0', 'P10-30.0', 'P60-10.0'):
        return rendered
    if code == 'P10-22.0':
        return quick_view(overview)
    if code == 'P10-30.0':
        return rendered + fast_thinking(text, docs)
    if code in ('P10-10.0', 'P10-20.0'):
        area = section(text, rf'{re.escape(code)} · 最终完整请求')
        cases = [h[2] for h in headings(area) if h[2].startswith('情况')]
        if code == 'P10-10.0':
            return [choice(name, part('User · 文字，随后附一张 JPEG', first(fenced(area, re.escape(name)))))
                    for name in cases]
        ordinary, with_views = fenced(text, '传输格式按后端和旧图数量选择')[:2]
        variants = []
        for index, name in enumerate(cases):
            task, *labels = fenced(area, re.escape(name))
            parts = [part('User · 首个文字块', task)]
            if index == 3:
                labels.append('图片2：当前现场。')
            for label in labels:
                parts.append(part('User · 标签，随后附对应 JPEG', label))
            parts.append(part('传输 Schema · 示例为两张旧场图' if index == 4 else '本机 MLX 传输 Schema',
                              with_views if index == 4 else ordinary, optional=True))
            variants.append(choice(name, *parts, condition=(
                '按旧场页、较早图、当前图的顺序排列。' if index == 4 else
                '较早图在前，当前图在后。' if index == 3 else
                '当前图在前，较早图在后。' if index == 1 else '只附一张当前图。')))
        return variants
    if code in ('P10-21.0', 'P10-23.0', 'P10-24.0'):
        marker = f'**{code.removesuffix(".0")}.2 user**'
        body = blocks(text.split(marker, 1)[1])
        if code == 'P10-23.0':
            return [choice('独立读旧图', part('User · 文字，随后一张较早 JPEG', body[0]),
                           part('传输 Schema', body[1], optional=True))]
        media = 'User · 文字，随后一张当前 JPEG' if code == 'P10-21.0' else 'User · 仅文字'
        labels = (('独立观察', '没有历史参照且接入环境场') if code == 'P10-21.0'
                  else ('比较采样', '比较采样与环境场增量'))
        return [choice(label, part(media, body[offset]), part('传输 Schema', body[offset+1], optional=True))
                for label, offset in zip(labels, (0, 2))]
    if code in ('P10-25.0', 'P10-26.0'):
        content = blocks(overview)[1]
        label = 'User · 文字，随后依次附当前脸和参考脸 JPEG' if code == 'P10-25.0' else 'User · 文字与逐图附件'
        return [choice('当前请求', part(label, content))]
    if code in ('P10-28.0', 'P10-29.0'):
        label = 'User · 文字与分组原图' if code == 'P10-28.0' else 'User · 指令与材料 JSON'
        user, schema = blocks(overview)[:2]
        schema_label = ('传输 Schema · 一个候选房间、两张当前图' if code == 'P10-28.0'
                        else '传输 Schema · E1、E2、F1、Q1，含房间依据 E1')
        return [choice('当前请求', part(label, user), part(schema_label, schema, optional=True),
                       condition='仅发 User。展开的 Schema 对应所列条件，实际约束随本批材料生成。')]
    if code == 'P10-27.0':
        return rendered + [choice('条件与可选材料', part('System', after(overview, 'P10-27.1 system 全文')),
                       part('User', after(overview, 'P10-27.2 user 是一份 JSON')),
                       part('User · 面孔登记', after(overview, '在 user 正文前核对现有关联'), optional=True))]
    if code == 'P10-36.0':
        items = blocks(overview)[:4]
        return [pair('续修候选待交付', *items[:2]), pair('旧答已交付后核对原话', *items[2:])] if len(items) == 4 else []
    if code in ('P10-50.0', 'P10-60.0'):
        found = fenced(text, '最终完整请求')
        labels = ('新旧话语撞车',) if code == 'P10-50.0' else ('提前准备前', '完整输入到齐后')
        return [choice(name, part('原生请求体', body)) for name, body in zip(labels, found)]
    if code == 'P10-80.0':
        return [choice('原生 v3', *native_entry(text))]
    if code == 'P10-90.0':
        return [pair('旧原生入口 · 人物核对', first(fenced(text, r'P10-90\.0 · system')),
                     last(fenced(text, r'P10-90\.0 · user')))]
    if code == 'P10-100.0':
        return [choice('确定处理需求及按需生成短答', *native_prepare(text))]
    if code == 'P50-50.0':
        system = fenced(text, r'P50-50\.1 · .*')
        user = last(fenced(text, r'P50-50\.2 · .*'))
        variants = [pair('有旧块或回忆 · 完整编辑', first(system), user)]
        if len(system) >= 3:
            variants.append(choice('仅待追加 A 块',
                                   part('System · 固定正文', system[0]),
                                   part('System · 加在固定业务指令后', system[1]),
                                   part('Schema · 待编辑编号随本批变化', system[2], optional=True),
                                   part('User', user)))
        return variants
    if code in ('P10-35.0', 'P10-70.0', 'P20-30.0', 'P50-10.0', 'P50-20.0',
                'P50-40.0', 'P50-60.0', 'P60-10.0'):
        return rendered + [documented_pair(text, code)]
    if code in ('P10-05.0', 'P10-06.0'):
        config = repo / 'src/jshi/voice/config.py'
        words = ast.literal_eval(assignments(syntax(config))['ASR_HOTWORDS'])
        if code == 'P10-06.0':
            vocabulary = {word: 3 for word in words}
            return [choice('默认词表', part('parameters.vocabulary', json.dumps(vocabulary, ensure_ascii=False)),
                           condition='设置可更换词表，空表时省略此字段。')]
        context = {'hotwords': [{'word': word} for word in words], 'context_type': 'dialog_ctx',
                   'context_data': [{'text': literal(config, 'ASR_CONTEXT')}]}
        return [choice('默认词表与语境', part('request.corpus.context · 字符串内容', json.dumps(context, ensure_ascii=False)),
                       condition='语境与热词按部署设置独立取用，两者均空时省略 corpus。')]
    if code == 'P30-10.0':
        return [choice('火山在线 TTS', part('req_params.text', '{待合成的已定稿文字}'),
                       part('additions.context_texts', json.dumps([first(blocks(overview))], ensure_ascii=False)),
                       condition='读法来自部署设置，以下展开默认读法。')]
    if code == 'P40-10.0':
        return optional_source(literal(repo / 'src/jshi/skill/tool_plan.py', 'instruction', 'ToolPlanSkill'),
                               '{当次任务、已知事实、工具清单和执行条件 JSON}')
    if code == 'P40-20.0':
        path = repo / 'src/jshi/tool/pi_engine.py'
        return [choice('工具执行', part('User · 文件核验约束', literal(path, 'FILE_VERIFICATION_NOTE')),
                       condition='显示宿主可核对的固定约束。User 的任务、参数和验收要求按分支加入，System 由 Pi 引擎生成。')]
    if code == 'P40-60.0':
        path = repo / 'src/jshi/skill/tool_wrap.py'
        variants = [pair(label, literal(path, key), user)
                    for label, key, user in (
                        ('策划', 'PLANNING_PROMPT', '{任务需求和策划结果 JSON}'),
                        ('进展', 'PROGRESS_PROMPT', '{阶段进展及已有反馈计划 JSON}'),
                        ('结果', 'RESULT_PROMPT', '{工具结果及已有反馈计划 JSON}'))]
        variants.append(pair('执行监督', literal(repo / 'src/jshi/tool/supervision.py', 'REVIEW_PROMPT'),
                             '{原始要求、观察、验收条件和待核材料 JSON}'))
        return variants
    if code == 'P70-10.0':
        found = sent_text(repo / 'src/jshi/memory/portrait_views.py', 'person_portrait')
        if not found:
            tree = syntax(repo / 'src/jshi/memory/portrait_views.py')
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict) and len(node.keys) == 2 and isinstance(node.values[0], ast.Constant):
                    if node.values[0].value == 'system' and isinstance(node.values[1], ast.Constant):
                        found['system'] = node.values[1].value
                        break
        return optional_source(found.get('system', ''), '{已有文字肖像}')
    thoughts = {'P80-30.0': 'RecallEvaluationThought', 'P80-40.0': 'RecallReprocessingThought'}
    if code in thoughts:
        system = literal(repo / 'src/jshi/reflection/thoughts.py', 'instruction', thoughts[code])
        return optional_source(system, '{本次实际评审的材料 JSON}')
    if code == 'P90-10.0':
        return [choice('当前请求', part('User', 'Reply with OK only.'))]
    if code.startswith(('P70-', 'P75-')):
        return rems_prompt(repo, code)
    return []


USAGE = {
    'P10-05.0': '火山转写前接入部署热词与语境，帮助识别“匠石”的写法。',
    'P10-10.0': '输入照片或主动询问画面时使用。按是否附有观察问题选择文字模板。',
    'P10-20.0': '后台慢看整理空间、人物和变化，按历史图与文字是否可用选择本次取材。',
    'P10-21.0': '共享本机端点的分段慢看先读当前采样，留下该帧独立观察。',
    'P10-22.0': '实时采样时快速留下现场文字，供快思考读取。通常用当前图，必要时附旧场或五帧材料。',
    'P10-23.0': '分段慢看需要较早图的独立文字时，逐张补读可用采样。',
    'P10-24.0': '分段慢看汇合当前图和旧图的独立观察，判断场景关系和变化。',
    'P10-25.0': '分数接近门槛或候选难分时，用本帧人脸与一张参考照做成对复核。',
    'P10-26.0': '读取档案时按拍摄顺序逐图描述，并给跨图认识保留来源。',
    'P10-27.0': '独立视觉材料触发现场审视时，决定安静、表达、示意或交主认知。',
    'P10-30.0': '语音或键入进入快思考时，判断人物、交往方向、内容完整度和表达控制。按本次配置选择三种模式。',
    'P10-35.0': '常规分步的第一步已选定原话、仍缺交接条件时使用。',
    'P10-36.0': '核对部分交付后的续修候选，或在旧答播完后逐句结算挂靠原话。',
    'P10-40.0': '早期快思考的回应准备请求。保存在版本和相关实录中。',
    'P10-50.0': '处理、思考或播放期间收到新话时，核对它和旧话的关系及旧工作去向。',
    'P10-60.0': '提前准备前核对受话对象，完整原话到齐后判断能否复用前段成果。',
    'P10-70.0': '单条兼容入口按原话、当前表达与上下文选择下一步动作。',
    'P10-80.0': '决策模式原生入口按当次候选和证据判断归属、交往、完整度与控制。',
    'P10-90.0': '旧原生协议取得有效入口结果后，按需核对逐句人物归属。',
    'P10-100.0': '原生 v3 入口选出待处理原话后判断处理需求，满足短答许可时生成文字。',
    'P20-10.0': '木头的主认知。按本轮普通交谈、主动审视或准备后收尾选择请求。',
    'P20-20.0': '斯密斯的主认知。按本轮入口和 L1、L2、L3 档位选择请求。',
    'P20-30.0': '稳定的未完长句足够明确且主认知空闲时，先做只读的候选准备。',
    'P20-50.0': '苏西坡以本轮片场、输入和可用回忆形成这一次回应。',
    'P20-60.0': '阿丘按场景与本轮材料决定回应、等待或主动开口。',
    'P40-10.0': '把主认知交出的工具需求化成可执行定义或放弃理由。',
    'P40-20.0': '工具执行器按任务及技能组装 User。Pi 引擎负责生成实际 System。',
    'P40-60.0': '按任务阶段整理工具策划、进展、结果或执行监督，供后续认知取用。',
    'P50-10.0': '斯密斯没有已就绪的主认知片场时，用现有材料初始化。',
    'P50-20.0': '苏西坡没有已就绪的主认知片场时，用现有材料初始化。',
    'P50-40.0': '从本轮追加的交往事实和未完事项更新木头的主认知片场。',
    'P50-50.0': '整理斯密斯的合批输入输出。仅有待追加 A 块时，启用对应编辑分支。',
    'P50-60.0': '按苏西坡的文风和编辑契约续写已有主认知片场。',
    'P50-70.0': '用阿丘的人格规则续写自身片场，沿用共用的材料组包和编辑契约。',
    'P60-10.0': '后台整理交往片场，用新事件更新所处空间、人物关系和交往进程。',
    'P70-05.0': '外部记忆对一段事件提取角色、白描和情绪，供后续人物资料使用。',
    'P70-10.0': '把已有文字肖像浓缩为 L1、L2、L3 三档，供按容量读取。',
    'P70-20.0': '新增人物白描达到触发条件时，用已有肖像和待处理白描续写人物肖像。',
    'P70-30.0': '按已有相处经验和新增白描形成、确认或修订相处经验。',
    'P75-05.0': '外部记忆在基本事件形成后按当前管道选择摘要和角色整理方式。',
    'P75-10.0': '从新到的句子缓存识别已闭合的小事件，保留剩余未闭合编号。',
    'P75-15.0': '单段事件过长时，在句子边界切出可独立理解的前段，剩余原文继续处理。',
    'P75-20.0': '历史事件达到提炼周期后，用来源时间和内容分组。',
    'P75-30.0': '对子事件分组产生叙述、情绪及对象事实，保留各来源的范围。',
    'P75-40.0': '启用外部记忆装饰时，为已形成的事件生成简短文字片段。',
    'P80-10.0': '将一个自省问题、待证事项与相关证据交给六问流程。',
    'P80-30.0': '评价一次回忆的实际可见、使用与交付结果。',
    'P80-40.0': '兼容旧经历再加工，从已有事件发现新关系或修正旧理解。',
    'P80-50.0': '比较自省候选，给出去留、依据和可接纳的经验出口。',
    'P80-60.0': '按地点、人物或行程回顾新修订和已有经验，决定保留或修订。',
    'P90-10.0': '点测试首选连接时向所选模型发送固定短句。',
    'P90-20.0': '启动本机 MLX 时为实际启用的用途预热。System 取对应用途的固定前缀，User 是一个句号。',
}


def prompt_usage(code):
    return USAGE.get(code, '')
