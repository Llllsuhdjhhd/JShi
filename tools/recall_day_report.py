"""Local, self-contained human summary for the controlled recall trial."""
from html import escape
import re


def _text(value):
    return escape(str(value)) if value is not None else '—'


def _mark(turn):
    """Match a single literal answer only. No semantic grading or attribution."""
    answer = turn.get('answer')
    expected = turn.get('expected')
    if not answer or not expected:
        return None
    answer = answer.strip().replace('：', ':').removesuffix('。')
    if re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]|未知', answer):
        return answer == expected
    return None


def _outcome(turn):
    if _mark(turn) is not None and turn['answer'].strip().removesuffix('。') == '未知' and turn['expected'] != '未知':
        return '未答出'
    return {True: '符合', False: '不符', None: '待核对'}[_mark(turn)]


def _change(before, after):
    pair = _outcome(before), _outcome(after)
    if '待核对' in pair:
        return '待核对', ''
    names = {('符合', '符合'): '两次都对', ('不符', '不符'): '两次都错',
             ('符合', '不符'): '由对到错', ('不符', '符合'): '由错到对',
             ('未答出', '未答出'): '两次均未答出'}
    return names.get(pair, ' → '.join(pair)), 'ok' if pair[1] == '符合' else 'bad'


def _turn(turn, label, samples, preview):
    answer = turn.get('answer')
    parts = [f'<small>{label}　{_text(turn.get("at", ""))}</small>',
             f'<p>{_text(turn.get("question", ""))}</p>']
    if not preview:
        if answer is None:
            parts.append('<p class="dim">尚无记录</p>')
        else:
            mark = _mark(turn)
            verdict = _outcome(turn) if turn.get('expected') else ''
            color = {True: 'ok', False: 'bad', None: ''}[mark]
            parts.append(f'<blockquote>{_text(answer) or "未返回文字"} <b class="{color}">{verdict}</b></blockquote>')
            sample = samples.get(turn.get('activity_id'))
            info = '缺少对应的回忆记录'
            if sample:
                status = {'completed': '检索完成', 'empty': '检索为空', 'disabled': '未启用检索',
                          'empty_query': '无查询词', 'error': '检索失败', 'partial_error': '部分检索失败'}
                info = (f'{status.get(sample.get("retrieval"), "检索状态未知")} · 候选 {_text(sample.get("candidate_count"))}'
                        f' · 模型看见 {_text(sample.get("visible_count"))} · 其中整理记忆 {_text(sample.get("visible_insights"))}')
            parts.append(f'<small>{info} · 整轮 {_text(turn.get("elapsed_s"))} 秒</small>')
    return '<div>' + ''.join(parts) + '</div>'


def _overview(state, turns, samples):
    tests = [turns['post_special'], turns['post_regular']]
    changes = [_change(turns['base_' + kind], after)[0] for kind, after in zip(('special', 'regular'), tests)]
    checks = [turns['unknown'], turns['other']]
    visible = [samples.get(t['activity_id'], {}).get('visible_insights') for t in tests]
    if 'notes' not in state:
        action = '尚未完成整理记忆核对。'
    elif not state['notes']:
        action = '本次没有查到复测前形成且仍有效的整理记忆，答对也可能来自近期对话或原始记忆。'
    elif any(visible):
        action = '至少一次复测看见了整理记忆。要验证它有没有帮助，还需固定其他材料，比较有无这条记忆时的回答。'
    elif all(n == 0 for n in visible):
        action = '已经形成整理记忆，两次复测都没看见。先核对其内容是否适用，再查索引、排序和可用字数。'
    else:
        action = '已有整理记忆，但缺少完整的复测可见记录。'
    return ('<section class="lead"><h2>这次看到了什么</h2>'
            f'<p>临时变更　<b>{changes[0]}</b>　　常规时间　<b>{changes[1]}</b></p>'
            f'<p>未告知的结束时间　{_outcome(checks[0])}　　换人提问　{_outcome(checks[1])}</p>'
            f'<p>{action}</p></section>')


def _evidence(state):
    recall, review = state.get('recall', {}), state.get('review', {})
    operations = recall.get('operations', {})
    index = operations.get('index', {})
    receipt = index.get('last_receipt') or {}
    calls = state.get('calls', {})
    windows = state.get('windows', [])
    parts = ['<section><h2>300　空闲时做了什么</h2>']
    ingest = {'ingested': '投递完成', 'failed': '投递失败', 'skipped': '跳过投递', 'ingesting': '投递中'}
    parts.append('<p>原始经历投递　' + (' → '.join(ingest.get(k, '状态未知') for k in state.get('ingest', [])) or '无回执') + '</p>')
    for key, name in [('selection', '复查候选排序'), ('forward', '从对话查遗漏'), ('reverse', '从旧事找使用机会')]:
        task = operations.get('inquiries', {}).get(key)
        if task:
            parts.append(f'<p>{name}　完成 {_text(task["completed"])} / {_text(task["total"])} 题'
                         f'，有提案的共 {_text(task["proposals"])} 题</p>')
    parts.append(f'<p>最近一次同步时，索引中有 {_text(receipt.get("published"))} 条整理记忆。'
                 f'当前待同步 {_text(index.get("pending_ids"))} 条，待续办的观察 {_text(review.get("backlog", {}).get("pending"))} 条。</p>')
    cognition = review.get('cognition', {})
    records = {s['activity_id']: s['record_id'] for s in cognition.get('samples', [])}
    for note in cognition.get('insights', []):
        text = state.get('notes', {}).get(note['ref'])
        if not text:
            continue
        visible = {a['record_id'] for a in note['appearances'] if a.get('visible')}
        seen = [t['title'] for t in state['turns'] if t['key'].startswith('post_')
                and records.get(t['activity_id']) in visible]
        label = '、'.join(seen) if seen else '无可核实的复测展示'
        parts.append(f'<blockquote>{_text(text)}</blockquote><small>核实可见的轮次　{_text(label)}</small>')
    if calls:
        parts.append(f'<p>300 诊断记录到后台模型请求 {_text(calls.get("sent"))} 次，其中失败或中断 {_text(calls.get("failed"))} 次。'
                     f'发出前让路 {_text(calls.get("deferred"))} 次。</p>')
    else:
        parts.append('<p>缺少后台调用明细，无法判断调用次数。</p>')
    parts.append('<p class="dim">本次试跑把普通抽查设为 100%，以增加受控样本。最多安排四个空闲窗口，'
                 '每窗最多推进六步，没有可续办的任务就提前结束。盲查每小时最多预约四次，此上限只针对盲查。'
                 '复测刚产生的观察仍可待办。这些数值不能推算家庭日常使用频率。</p>')
    if windows:
        parts.append(f'<details><summary>空闲检查记录 · {len(windows)} 个窗口</summary>')
        for w in windows:
            parts.append(f'<p>{_text(w["at"])}　检查 {_text(w["polls"])} 次，耗时 {_text(w["elapsed_s"])} 秒</p>')
        parts.append('</details>')
    parts.append('</section><section><h2>400　问题出在哪里</h2>')
    if recall:
        cases = recall.get('cases', [])
        reviewed = sum(bool(row.get('reviewed')) for row in cases)
        missing = sum(row.get('stage', 'unknown') == 'unknown' for row in cases)
        parts.append(f'<p>本次纳入 {len(cases)} 次回应机会，{reviewed} 次有独立的环节核对标注。'
                     f'{missing} 次没有定位到问题环节，含无须回忆的情形。</p>')
        parts.append('<p>上面的标准答案能核对时间，无法说明当时必须检索到哪一份原件。没有这项依据时，保留原因未知。</p>')
        labels = {'entry': '未启动回忆', 'ingestion': '未及时入库', 'access': '访问范围限制',
                  'unavailable': '当时不可用', 'query_error': '检索异常', 'fusion_or_scope': '合并或范围筛选',
                  'retained_candidates': '保留的候选缺少依据', 'assembly': '组装时丢失依据',
                  'interpretation': '看见依据仍答错', 'delivery': '交付异常'}
        stages = '、'.join(f'{labels.get(k, "待查")} {_text(n)} 次' for k, n in recall.get('stages', {}).items())
        parts.append(f'<p>优先排查　{stages}</p>' if stages else '<p>暂无足够证据定位故障。答错时先核实原件是否已入库，再看它是否进入了模型看到的材料。</p>')
    else:
        parts.append('<p>尚无可核对的回忆报告。</p>')
    reports = review.get('reports', {})
    batches = {row['batch_id'] for row in reports.get('revisions', [])}
    parts.append(f'<p>记录到机会检查 {_text(calls.get("checks"))} 次。'
                 f'可查到的评分批次为 {_text(len(batches) if reports.get("available") else None)}。'
                 '重复检查与同批修订不增加样本数。</p>')
    return ''.join(parts) + '</section>'


def render(state: dict) -> str:
    preview = state['mode'] == 'preview'
    mode = {'preview': '计划预览 · 无试跑成绩', 'trial': '隔离试跑', 'offline': '离线替身 · 不代表真实模型表现'}[state['mode']]
    status = {'running': '进行中', 'complete': '已结束', 'interrupted': '已中断', 'failed': '运行失败'}[state['status']]
    turns = {t['key']: t for t in state['turns']}
    samples = {s['activity_id']: s for s in state.get('review', {}).get('cognition', {}).get('samples', [])
               if s.get('activity_id')}
    header = mode if preview else f'{mode}　/　{status}'
    parts = [f'<header><small>匠石　 /　 300 × 400</small><h1>回忆试跑</h1><b>{header}</b>']
    if preview:
        parts.append('<p>共八轮文字交谈。先说清约定和变更，空闲约 31 分钟后检查入库并首次提问。'
                     '再留四个空闲窗口，第一次等待 6 分钟，之后每隔约 31 分钟检查一次。最后换个说法复测。</p>')
    else:
        parts.append(f'<p>{_text(state.get("started"))}　至　{_text(state.get("end") or "现在")}</p>')
    parts.append('</header>')
    issues = list(state.get('issues', []))
    if not preview and state['status'] == 'complete':
        parts.append(_overview(state, turns, samples))
    if _mark(turns['unknown']) is False:
        issues.append('从未给过结束时间，匠石却报出了时刻。请对照下方原话核查是否把开始时间当成了结束时间。')
    other = turns.get('other', {})
    if _mark(other) is False:
        issues.insert(0, '另一位测试者没有提供自己的安排，匠石却给出了具体时间。请核查是否误用了前一人的约定，单凭时间相同不能认定串用了记忆。')
    elif other.get('answer') is not None and _mark(other) is None:
        issues.append('另一位测试者的回答未能自动核对，请查看原话，确认是否误用了前一人的约定。')
    if state.get('error'):
        issues.insert(0, '试跑提前停止，保留已完成的轮次。详见终端记录（' + state['error'] + '）。')
    if state.get('recall', {}).get('stopped'):
        issues.append('核查已触发停止条件，后续机会未计入。')
    if state.get('recall', {}).get('scope', {}).get('truncated'):
        issues.append('记录窗口已截断，以下结果只覆盖保留的样本。')
    if issues:
        parts.append('<section class="bad"><h2>需要留意</h2>' + ''.join(f'<p>{_text(msg)}</p>' for msg in issues) + '</section>')
    parts.append('<h2>换个问法，还能记对吗？</h2>')
    for suffix, title in [('special', '这次的临时变更'), ('regular', '平时的约定')]:
        before, after = (turns.get(k + suffix, {}) for k in ('base_', 'post_'))
        change, color = _change(before, after)
        badge = '' if preview else f'<b class="{color}">{change}</b>'
        parts.append(f'<section><h3>{title} · 预期 {_text(before.get("expected"))}　{badge}</h3><div class="pair">')
        parts.extend([_turn(before, '首次', samples, preview), _turn(after, '复测', samples, preview), '</div></section>'])
    parts.append('<p class="dim">只核对单独给出的 24 小时时刻或“未知”，其他回答留给人判断。'
                 '近期对话也可能提供答案。即使复测答对、模型看见了整理记忆，也不能据此认定反思带来了改善。</p>')
    for keys, heading in [(('unknown', 'other'), '另外两问 · 单独核对'), (('standing', 'change'), '最初的约定和变更')]:
        parts.append(f'<section><h3>{heading}</h3><div class="pair">')
        for key in keys:
            turn = turns.get(key, {})
            label = _text(turn.get('title', '')) + (' · 预期 ' + _text(turn['expected']) if turn.get('expected') else '')
            parts.append(_turn(turn, label, samples, preview))
        parts.append('</div></section>')
    if preview:
        parts.append('<section><h2>如何读结果</h2>'
                     '<p>假设第七场初问答 14:00，复测答 15:00，报告写“由错到对”。如果第八场也跟着变成 15:00，就单列“由对到错”。这是判读示例。</p>'
                     '<p>300 会列出调查进度、仍有效的整理记忆及复测时是否展示，另列最近一次索引同步时的存量和记录到的调用数。'
                     '400 能定位到哪一步、哪些原因还缺证据。报告不会自动调整参数。</p>'
                     '<p>试跑将普通抽查设为 100% 以增加样本。每个窗口最多推进六步，允许提前结束。'
                     '只有盲查设为每小时最多预约四次。复测后仍可能有待处理的观察，结果不能代表日常家庭使用。</p></section>')
    elif state['status'] == 'running':
        parts.append(f'<p>已进入 {len(state["windows"])} 个空闲窗口。试跑结束后重新打开此页查看 300 和 400 的完整核对。</p>')
    else:
        parts.append(_evidence(state))
        parts.append('<footer>— 表示无可核实的数据。检查次数不能换算成耗电量。本报告不改动运行参数。</footer>')
    return _HEAD + ''.join(parts) + '</main></body></html>'


_HEAD = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>匠石 · 回忆试跑</title><style>
*{box-sizing:border-box}body{margin:0;background:#f4f5f0;color:#18332d;font:16px/1.7 system-ui,sans-serif;overflow-wrap:anywhere}
main{margin:auto;max-width:930px;padding:4vw 20px}header{padding:22px 0;border-top:4px solid #207762}
h1,h2,h3,p{margin:5px 0 10px}h1{font-size:2.3em;letter-spacing:.04em}h2{font-size:1.35em}
section{margin:12px 0;padding:20px 24px;background:#fff;border:1px solid #dee6df;border-radius:14px}
.lead{background:#e0f1e8;border-color:#c1ddd1}
small,.dim,footer{color:#526962;font-size:.9rem}.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}
blockquote{margin:8px 0;padding:10px 0;font-size:1.14em;white-space:pre-wrap;border-block:1px solid #e6ebe6}
b,summary{color:#126350}b{font-size:.94rem}summary{cursor:pointer}.bad{color:#9f382d}.ok{color:#126350}
@media(max-width:650px){.pair{grid-template-columns:1fr}section{padding:16px}main{padding:20px 14px}}
</style><body><main>"""
