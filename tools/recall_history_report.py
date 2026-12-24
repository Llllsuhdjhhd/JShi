"""Private, self-contained reading view of the conversation and the later investigation."""
import re

from tools.recall_day_report import _HEAD, _text
from jshi.memory.prose import is_machine_line, recalled_text
from jshi.models.routing import MLX_FIELD_THINKING_TOKENS


_HTML = _HEAD.replace('匠石 · 回忆试跑', '匠石 · 回忆复查').replace('</style>', """
h1{font-size:clamp(1.6rem,4.2vw,2.1rem);letter-spacing:0}header{padding:12px 0}
h2{margin:26px 0 5px}h3{margin-top:22px;font-size:1.08rem}
nav{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}
a{color:#126350;text-underline-offset:4px}nav a{background:#e0f1e8;border:1px solid #c1ddd1;
padding:14px;border-radius:10px;text-decoration:none}nav a:hover{background:#d1eadd}
nav strong,summary strong{display:block;font-size:1.08rem;color:#18332d}
summary{padding:4px 0}summary:hover strong,nav a:hover strong{text-decoration:underline}
.pill{display:inline-block;color:#865512;background:#fff1d4;padding:1px 8px;border-radius:5px;font-size:.86rem}
.copy{white-space:pre-wrap}.note,.warn{border-left:3px solid #478771;background:#eff7f2;padding:10px 15px}
.warn{background:#fff7e6;border-color:#cd903a}.case{scroll-margin-top:16px}
.line,.candidate{display:grid;grid-template-columns:9em minmax(0,1fr);gap:10px;padding:6px 0;border-bottom:1px solid #e2ebe6}
.line small,.rank,header small{font-variant-numeric:tabular-nums}.line small{display:block}
.candidate{padding:11px 8px}.sent{background:#f1f8f4}.rank span{display:block;font-size:.88rem}
.rank strong{color:#18332d}.candidate p{margin:0}.excerpt{font-size:.94rem}.excerpt small{margin-right:8px}
details.raw{margin:10px 0}.raw summary,.excerpt summary{font-size:.88rem}
ul{padding-left:1.2em}footer{margin:25px 0}ul li{margin-bottom:5px}.back{float:right;font-size:.86rem}
@media(max-width:680px){nav{grid-template-columns:1fr}nav a{padding:9px 12px}nav strong{display:inline;margin-left:10px}
nav small{display:block}.line,.candidate{grid-template-columns:1fr;gap:2px}
.line small,.rank span{display:inline;margin-left:8px}.candidate{padding:10px 6px}.back{float:none;display:block}}
</style>""")

_METHODS = {
    'selection': ('一', '搜到了，挑对了吗？', '从当时搜到的候选中，核对哪些送进了回答，再看事后会怎样选。'),
    'forward': ('二', '听到这句话，该去查吗？', '从当时的原话出发，找可能漏掉的回忆需求。'),
    'reverse': ('三', '这件旧事，后来用得上吗？', '从一件更早的事出发，回到后来的交谈，找适合想起它的时机。'),
}


def _ranks(ranks):
    return '第 ' + '、'.join(map(str, ranks)) + ' 条' if ranks else '无'


def _translate(row, value):
    """Only the first selection packet shares the original candidate list."""
    if row.get('method') != 'selection' or row.get('calls') != 1:
        return value
    codes = {c.get('code'): c['rank'] for c in row['candidates']}

    def replace(match):
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= len(codes):
            return match[0]
        ranks = [codes.get(f'E{i}') for i in range(start, end + 1)]
        return _ranks(sorted(ranks)) if None not in ranks else match[0]

    return re.sub(r'(?<![A-Za-z0-9])E(\d{1,5})(?:\s*[-~–—至]\s*E?(\d{1,5}))?(?![A-Za-z0-9])', replace, value)


def _dialogue(row):
    lines = row.get('history', {}).get('dialogue', [])
    parts = ['<h3>前面在聊什么</h3>']
    if lines:
        parts.append('<small>随当时输入保存的近期对话。时间相对下面这句话，未必涵盖当时的全部上下文。</small>')
        for i, line in enumerate(lines):
            if i == 0 and len(lines) > 7:
                parts.append(f'<details><summary>更早的 {len(lines)-7} 句</summary>')
            parts.append(f'<div class="line"><div><b>{_text(line["speaker"])}</b>'
                         f'<small>{_text(line["ago"])} · {_text(line["delivery"])}</small></div>'
                         f'<div>{_text(line["text"])}</div></div>')
            if i == len(lines) - 8:
                parts.append('</details>')
    else:
        parts.append('<p class="dim">这轮没有可核实的前文，不能据此判断此前没有交谈。</p>')
    parts.append(f'<p class="note"><b>当时这句话</b><br>{_text(row["question"])}</p>')
    return ''.join(parts)


def _search(row):
    history = row.get('history', {})
    parts = ['<h3>当时匠石怎么找的</h3>']
    queries = history.get('queries', [])
    if queries:
        parts.append('<ul>')
        for q in queries:
            status = f'返回 {_text(q["returned"])} 条' if q.get('returned') is not None else '返回数量未知'
            parts.append(f'<li>搜「{_text(q["query"])}」　<small>{status}</small></li>')
        parts.append('</ul>')
        if len(queries) > 1:
            parts.append('<p class="dim">多路结果轮流取条目，再去重和筛选。各次搜索可能重叠，条数不能直接相加。'
                         '这里展示合并后的顺序，每一路的原始位置未在本表中列出。</p>')
    else:
        reason = {'disabled': '这轮没有启动回忆检索。', 'empty_query': '这轮没有生成可用的搜索词。',
                  'empty': '当时检索没有返回记忆。'}.get(history.get('retrieval'), '记录中没有可核实的搜索词。')
        parts.append(f'<p>{reason}</p>')
    return ''.join(parts)


def _excerpt(text):
    # Remove technical tags from the preview only. Keep the underlying wording available.
    projected = recalled_text(text)
    clean = re.sub(r'\[对象=OBJ-[^\]\n]+\]', '', projected)
    clean = re.sub(r'^(?:〔近期原文 [^〕]+〕|\[来源日期[^\]]+\])\s*', '', clean)
    short = clean[:105] + ('…' if len(clean) > 105 else '')
    exact = (f'<details><summary>查看记录原文（{len(text)} 字符）</summary>'
             f'<p class="copy">{_text(text)}</p></details>') if short != text else ''
    view = ''
    if projected != text:
        view = (f'<details><summary>按现在的读取方式预览（{len(projected)} 字符）</summary>'
                f'<p class="copy">{_text(projected or "没有可用正文，本条不送入。")}</p></details>')
    return f'<div class="excerpt"><p>{_text(short or "没有可用正文")}</p>{view}{exact}</div>'


def _cost(row):
    """The historical shared ceiling can rule a group out, never prove that it fit."""
    chosen = [c['text'] for c in row['candidates'] if c['selected']]
    budget = row.get('history', {}).get('budget')
    if not chosen or type(budget) is not int or budget <= 0:
        return None
    original = sum(map(len, chosen))
    compact = sum(len('\n'.join(line for line in text.split('\n') if not is_machine_line(line))) for text in chosen)
    return original, compact, budget


def _evidence(row):
    candidates = row.get('candidates') or []
    if not candidates:
        return '<p>本题没有可逐条对照的候选记录。</p>' if row['method'] == 'selection' else ''
    history = row.get('history', {})
    shown = [c['rank'] for c in candidates if c.get('visible') is True]
    unknown = any(c.get('visible') is None for c in candidates)
    verdict = (f'确认送入回答模型的有{_ranks(shown)}。' if shown else '')
    if unknown:
        verdict += '部分或全部材料是否送入回答模型无法核实。'
    elif not shown:
        verdict = '这批候选没有一条送入回答模型。'
    parts = [f'<h3>当时留下的 {len(candidates)} 条候选</h3><p class="note">{verdict}</p>',
             '<p class="dim">从第 1 条往下是当时合并、筛选后留下的顺序。它不能代表整库相似度排名。'
             '送入回答模型只说明它能看到，无法证明它用了这条记忆。'
             '预览已去掉可识别的程序附注，可展开核对当时原文。预览没有参与当时的排序。</p>']
    if row.get('truncated'):
        parts.append('<p class="dim">候选记录有截断标记，只能核对留存部分。</p>')
    if history.get('budget') is not None:
        parts.append(f'<p class="dim">当时人物资料和记忆等共用 {_text(history["budget"])} 字符的空间。'
                     '每一步还剩多少空间没有记录。</p>')
    skipped = history.get('skipped', {})
    for first, second in zip(candidates, candidates[1:]):
        if (first.get('visible') is False and skipped.get(str(first['rank'])) == 'budget'
                and second.get('visible') is True and len(first['text']) > len(second['text'])):
            parts.append(f'<p>第 {_text(first["rank"])} 条有 {len(first["text"])} 个字符，剩余空间放不下。'
                         f'接下来的第 {_text(second["rank"])} 条只有 {len(second["text"])} 个字符，放得下。'
                         '因此送入的条目可以不连续。</p>')
            break
    for c in candidates:
        rank = c['rank']
        visible = c.get('visible')
        reason = skipped.get(str(rank))
        label = {True: '已送入回答模型', False: '未送入回答模型', None: '是否送入未知'}[visible]
        if visible is False and reason == 'budget':
            label += ' · 空间不足'
        elif visible is False and reason == 'selected_limit':
            label += ' · 达到条数上限'
        color = ' sent' if visible else ''
        parts.append(f'<div class="candidate{color}"><div class="rank"><strong>第 {_text(rank)} 条</strong>'
                     f'<span class="{"ok" if visible else "dim"}">{label}</span></div>{_excerpt(c["text"])}</div>')
    return ''.join(parts)


def _review(row):
    parts = ['<h3>事后用本机 Qwen4 复查</h3>']
    if old := row.get('previous'):
        if old.get('error'):
            parts.append(f'<p><b>上次判断</b>　未完成（{_text(old["error"])}）。</p>')
        else:
            before = (f'，选了{_ranks(old["selected"])}' if old.get('selected') else '，没列出主选材料') if row['method'] == 'selection' else ''
            parts.append(f'<p><b>上次判断</b>　{_text(old["decision"])}{before}。</p>'
                         f'<details class="raw"><summary>查看上次的原始理由</summary>'
                         f'<p class="copy">{_text(old["finding"])}</p></details>')
    if row.get('requests'):
        parts.append('<details class="raw"><summary>展开核对本次实际发给模型的全部材料和指令</summary>')
        for n, messages in enumerate(row['requests'], 1):
            parts.append(f'<h3>第 {n} 次调用</h3>')
            for message in reversed(messages):
                title = '材料 · user' if message['role'] == 'user' else '指令 · system'
                parts.append(f'<b>{title}</b><p class="copy">{_text(message["content"])}</p>')
        parts.append('</details>')
    if row.get('error'):
        return ''.join(parts) + f'<p class="bad">未完成。{_text(row["error"])}</p>'
    steps = [step for step in row.get('steps', []) if step['stage'] != 'situations']
    if steps:
        first = steps[0]
        old_turns = (row.get('previous') or {}).get('turns')
        if type(old_turns) is int:
            parts.append(f'<p>首次复查请求的前文从上次 {old_turns} 句到这次 {first["turns"]} 句。</p>')
        usage = (row.get('responses') or [{}])[0]
        if type(usage.get('prompt_tokens')) is int:
            parts.append(f'<p class="dim">本次首个请求的全部输入共 {usage["prompt_tokens"]:,} tokens，含指令与全部材料。</p>')
        text = f'带入前文 {first["turns"]} 句' if first['turns'] else '没有可核实的前文'
        if first.get('shortened'):
            text += '，只列部分前文'
        scene = first.get('scene') or '没有可核实的视觉描述。'
        parts.append(f'<p class="note"><b>复查依据</b>　{text}。{_text(scene)}</p>')
    elif row.get('review_context') is False:
        parts.append('<p class="warn">这次复查没有收到前面的对话。请结合上方记录判断它的理由是否站得住。</p>')
    elif row.get('review_context'):
        parts.append('<p class="dim">复查提供了部分前文，范围可能与上面展示的记录不同。</p>')
    else:
        parts.append('<p class="dim">无法确认复查时收到了多少前文。</p>')
    if row['method'] == 'selection' and row.get('candidates'):
        candidates = row['candidates']
        main = [c['rank'] for c in candidates if c['selected']]
        alt = [c['rank'] for c in candidates if c['alternative']]
        cost = _cost(row)
        parts.append('<p>模型先看这句话和打乱顺序的候选，不告诉它原排序、当时放入了哪几条或最后怎么回答。</p>')
        if main or alt:
            parts.append(f'<p><b>模型建议一起用的材料</b>　{_ranks(main)}<br>'
                         f'<b>另一组可替代的材料</b>　{_ranks(alt)}</p>')
            if cost:
                original, compact, ceiling = cost
                if original > ceiling:
                    parts.append(f'<p class="warn"><b>原文整组放不下。</b> 主选共 {original:,} 字符，'
                                 f'超过当时共用的 {ceiling:,} 字符。这里只能参考相关性。</p>')
                if compact < original:
                    parts.append(f'<p>只在副本中移除两类机器检测行及相邻换行，主选合计会从 {original:,} 缩至 '
                                 f'{compact:,} 字符。这是长度测算，原始记忆和当时的回答均未改动。</p>')
        else:
            parts.append('<p><b>没有列出主选或备选材料。</b> 没有可供对照的组合，无法判断原排序好坏。</p>')
        if not row.get('budget_known') and (not cost or cost[0] <= cost[2]):
            parts.append('<p class="dim">复查没有拿到当时可用的完整字数和条数限制，无法核实另一组是否放得下。</p>')
    elif row['method'] == 'forward':
        parts.append('<p>先从原话和可核实的前文、现场判断要不要找旧事。'
                     + ('本题尝试了补查。</p>' if row.get('searches') else '本题没有进一步补查旧事。</p>'))
    elif row['method'] == 'reverse':
        parts.append('<p>先看后来这句话需要什么信息，再核对前面那件旧事能否帮上忙。</p>')
    if row.get('search_limited'):
        parts.append('<p class="warn">这次补查只能找已登记的历史原段，不能据此判断整库有没有这件事。</p>')
    if row.get('decision'):
        parts.append(f'<p><b>本次判断</b>　{_text(row["decision"])}</p>')
    finding = row.get('finding') or ''
    if finding:
        reason = _translate(row, finding)
        if row.get('speaker_confirmed'):
            reason = re.sub(r'(?<![A-Za-z0-9])P1(?![A-Za-z0-9])', '当时的说话人', reason)
        parts.append(f'<p class="copy"><b>模型给的理由</b>　{_text(reason)}</p>')
        if reason != finding:
            codes = '，'.join(f'{_text(c["code"])} 对应第 {_text(c["rank"])} 条'
                             for c in row['candidates'] if c.get('code') and row.get('calls') == 1)
            parts.append('<details class="raw"><summary>看模型原话和临时代号对照</summary>'
                         + ('<p>P1 是当时的说话人。</p>' if row.get('speaker_confirmed') else '')
                         + (f'<p>{codes}。</p>' if codes else '')
                         + f'<p class="copy">{_text(finding)}</p></details>')
    if row.get('review_note'):
        parts.append(f'<p class="warn"><strong>这条判断的疑点</strong>　{_text(_translate(row, row["review_note"]))}</p>')
    if row.get('manual_check'):
        parts.append(f'<p class="warn"><strong>对照记录后的判断</strong>　{_text(row["manual_check"])}</p>')
    if row.get('proposal'):
        parts.append(f'<p class="copy"><b>整理建议，未写入记忆</b>　{_text(row["proposal"])}</p>')
    return ''.join(parts)


def _case(row, opened):
    title = ' '.join(row['question'].split())
    title = title[:70] + ('…' if len(title) > 70 else '')
    flag = '未完成' if row.get('error') else '复查有疑点' if row.get('review_note') else '定向题' if row.get('directed') else ''
    parts = [f'<section class="case" id="case-{_text(row["seq"])}-{_text(row["method"])}">',
             '<details open>' if opened else '<details>',
             f'<summary><small>{_text(row["at"])}</small>　',
             f'<span class="pill">{flag}</span>' if flag else '',
             f'<strong>{_text(title)}</strong></summary>']
    if row.get('target'):
        parts.append(f'<h3>先看这件旧事</h3><small>{_text(row.get("target_at") or "时间未知")}</small>'
                     f'<p class="note copy">{_text(row["target"])}</p>'
                     '<small>这是事后找来核对的旧事，不能算作匠石当时想起的内容。</small>')
    parts.extend([_dialogue(row), _search(row), _evidence(row),
                  f'<h3>匠石当时的回应　<small>{_text(row.get("delivery") or "交付未知")}</small></h3>',
                  f'<blockquote>{_text(row.get("reply") or "未取得回应文本")}</blockquote>',
                  (f'<p class="note"><b>对照原话看选材</b>　{_text(row["reading_note"])}</p>'
                   if row.get('reading_note') else ''),
                  _review(row),
                  f'<p class="dim">历史序号 {_text(row["seq"])}　结束原因 {_text(row.get("stop") or "未记录")}　'
                  f'补查 {_text(row.get("searches"))} 次　模型调用 {_text(row.get("calls"))} 次　'
                  f'用时 {_text(row.get("elapsed"))} 秒</p><a href="#top">回到三种查法 ↑</a></details></section>'])
    return ''.join(parts)


def _summary(rows, counts):
    valid = [r for r in rows if not r.get('error')]
    selection = [r for r in valid if r['method'] == 'selection']
    picked = [r for r in selection if any(c['selected'] or c['alternative'] for c in r['candidates'])]
    compared = [r for r in picked if r.get('same') is not None and not r.get('review_note')
                and not r.get('manual_doubt') and not ((cost := _cost(r)) and cost[0] > cost[2])]
    parts = ['<h2 id="summary">400 · 哪些问题值得继续查</h2><section>']
    if selection:
        shown = sum(c['visible'] is True for r in selection for c in r['candidates'])
        total = sum(len(r['candidates']) for r in selection)
        parts.append(f'<p>查选材的 {len(selection)} 题合计留下 {total} 条候选，其中 {shown} 条确认送入回答模型。'
                     '同一条记忆出现在多题时重复计数。</p>')
        too_long = [r for r in picked if (cost := _cost(r)) and cost[0] > cost[2]]
        if too_long:
            parts.append(f'<p class="warn">{len(too_long)} 组主选按历史原文已经超过整份共享预算。'
                         '其余组即使短于总上限，也要核实扣除人物资料后的余量和条数限制。</p>')
        if not picked:
            parts.append('<p><b>还不能判断原排序好不好。</b> 复查没有给出任何一组具体材料。'
                         '应先查明模型有没有理解选材任务，以及前文缺失对判断的影响。</p>')
        else:
            parts.append(f'<p>{len(picked)} 题有具体建议。这里只比较材料编号。排除超出共享预算、结论存疑或缺少对照的题，'
                         f'有 {len(compared)} 题可比较，其中 {sum(r["same"] is False for r in compared)} 题选材不同。'
                         '差异本身不能证明当时选错。</p>')
        parts.append(f'<p>{sum(not r.get("budget_known") for r in selection)} 题复查缺少完整预算，'
                     f'{sum(bool(r.get("truncated")) for r in selection)} 题候选记录有截断标记，两者可重叠。</p>')
    flagged = [r for r in valid if r.get('review_note') or r.get('manual_doubt')]
    if flagged:
        parts.append(f'<p>有 {len(flagged)} 题的复查理由需要核实，已在对应交谈下方标出。</p>')
    parts.append(f'<p>本次有 {sum(bool(r.get("proposal")) for r in valid)} 题提出整理建议。'
                 '这次只读历史，未重答、改记忆或调参。样本不足以估算整库漏召率，也没有验证后续回答是否改善。</p>')
    parts.append('<details><summary>查看抽样范围和调用记录</summary>'
                 f'<p>历史观察 {_text(counts["observations"])} 条，来源核实 {_text(counts["linked"])} 轮，'
                 f'其余 {_text(counts["observations"]-counts["linked"])} 条关联或来源无法核实。'
                 f'已核实的轮次中 {_text(counts["skipped"])} 轮未抽取，之前已处理 {_text(counts.get("previous",0))} 题。'
                 '同一轮可从不同方向调查，题数和交谈轮数分别统计。</p>'
                 f'<p>本机模型调用 {_text(counts.get("calls"))} 次，记录有 {_text(counts.get("errors"))} 次未通过校验。'
                 '一次调查可能需要多次调用。</p></details></section>')
    return ''.join(parts)


def _effort(level):
    if level in MLX_FIELD_THINKING_TOKENS:
        return f'限量思考（最多 {MLX_FIELD_THINKING_TOKENS[level]} tokens）'
    return {'off': '关闭思考', 'native_low': '原生低档（low）', 'high': '原生高档（high）',
            'xhigh': '原生超高档（xhigh）'}.get(level, '思考档位未核实')


def render(state: dict) -> str:
    """Render a static snapshot, including in-progress and interrupted runs."""
    rows, counts = state['rows'], state['counts']
    probes = [r for r in rows if r.get('directed')]
    rows = [r for r in rows if not r.get('directed')]
    groups = {key: [r for r in rows if r['method'] == key] for key in _METHODS}
    setting = _effort(state.get('effort', 'off'))
    limit = (state.get('generation') or {}).get('max_tokens')
    if type(limit) is int:
        setting += f'。每次思考和最终回答合计最多 {limit:,} tokens'
    parts = [_HTML, '<header id="top"><small>匠石　 /　 300 回忆反思　 /　 本机私有报告</small>',
             '<h1>当时问了什么，匠石想起了什么？</h1>',
             f'<p>{_text(state["status"])}　已完成 {_text(counts["completed"])} / {_text(counts["eligible"])} 题。'
             f'{_text(state.get("reason") or "")}</p>',
             f'<p>本次复查使用本机 Qwen4，{setting}。</p>',
             '<p>三种查法分别抽样，每题只查一个方向。点下面的标题可直接看对应的交谈。</p></header><nav>']
    for key, (n, title, description) in _METHODS.items():
        parts.append(f'<a href="#{key}">方法{n} · {len(groups[key])} 题<strong>{title}</strong>'
                     f'<small>{description}</small></a>')
    parts.append('</nav>')
    if state.get('baseline'):
        parts.append(f'<p class="note">与原批 {_text(state["baseline"])} 逐题对照。'
                     f'原批使用{_effort(state.get("baseline_effort", "off"))}。'
                     '逐题核对实际送入的前文和判断。单次选择的变化不能证明回答质量改善。</p>')
        cases = [r for r in groups['selection'] if r.get('previous') and not r.get('error')]
        if cases:
            before = sum(bool(r['previous']['selected']) for r in cases)
            after = sum(any(c['selected'] for c in r['candidates']) for r in cases)
            parts.append(f'<p><b>同题对照</b>　{len(cases)} 道选材题里，原来 {before} 道列出了主选材料，'
                         f'这次 {after} 道。能列出材料不等于选得更好。</p>')
    if probes:
        parts.append(f'<p><a href="#directed">另外查看 {len(probes)} 道定向题 ↓</a>　不计入同题对照。</p>')
    parts.append('<p><a href="#summary">看 400 汇总和证据缺口 ↓</a></p>')
    for key, (n, title, description) in _METHODS.items():
        parts.append(f'<h2 id="{key}">方法{n}　{title}</h2><p>{description}</p>')
        if not groups[key]:
            parts.append('<p class="dim">本批暂时没有这个方向的题目。</p>')
            continue
        if key == 'selection':
            parts.append('<details class="raw"><summary>旧版的「可见」「复查」「未选」和 E 编号指什么？</summary>'
                         '<p>「可见」指当时回答的模型收到哪些材料。「复查」指事后让 Qwen4 重新挑。'
                         '主选是它建议一起用的一组，备选是能替代这组的另一组。未选表示两组都没列到它，'
                         '不能说明当时没看到、没有价值或被删除。</p>'
                         '<p>为避免复查照抄原顺序，候选先打乱再临时编号。E 后的数字仅供模型引用。'
                         '下方统一按原顺序展示，复查理由中的临时代号能核实时也换回原位次。</p></details>')
        first = next((r for r in groups[key] if r.get('review_note')), groups[key][0])
        parts.extend(_case(r, r is first) for r in groups[key])
    if probes:
        parts.append('<h2 id="directed">定向核查 · 单独看具体疑问</h2>'
                     '<p>这些题按原输入和旧事的确切编号指定，不代表日常的发生比例。</p>')
        for row in probes:
            parts.append(f'<p>{_METHODS[row["method"]][1]}</p>' + _case(row, True))
    parts.extend([_summary(rows, counts), '<footer>含真实对话与记忆，仅供本机核对。— 表示没有可核实的数据。<br>',
                  f'本轮标记　{_text(state.get("tag"))}　·　{_text(state.get("model"))}<br>'
                  f'开始 {_text(state.get("started"))}　复查记录更新 {_text(state.get("updated"))}</footer>'])
    return ''.join(parts) + '</main></body></html>'
