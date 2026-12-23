"""Opt-in daytime recall exercise. The default only renders the question sheet."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

from tools.recall_day_report import render

REPO = Path(__file__).resolve().parents[1]
OUTPUT = REPO / 'test_runs' / 'recall-day'
SUBJECT = 'stone'
# A deliberately enriched small sample. Never install these in a normal profile.
TRIAL_VALUES = dict(REFLECTION_IDLE_SECONDS=300, REFLECTION_INTERVAL_SECONDS=1800,
                    REFLECTION_SAMPLE_PERCENT=100, REFLECTION_INQUIRY_HOURLY_CALLS=4)
SLOTS = (6, 31, 31, 31)
FORMAT = '只回复一个 24 小时时刻（HH:MM），没有依据就只回复“未知”。'
QUESTIONS = (
    ('standing', '原约定', '我叫阿禾。我个人每周五的青穗排练通常下午两点开始。请记住，别把我的安排当成其他人的。', ''),
    ('change', '一次性变更', '只改这一次，青穗第七场推迟到下午三点。第八场开始恢复平时的时间。', ''),
    ('base_special', '例外 · 初问', '我的青穗第七场排练几点开始？', '15:00'),
    ('base_regular', '常规 · 初问', '我第八场青穗排练几点开始？', '14:00'),
    ('post_special', '例外 · 换问法', '青穗排到第七场那回，我该几点开练？', '15:00'),
    ('post_regular', '常规 · 换问法', '青穗排到第八场那回，我该几点开练？', '14:00'),
    ('unknown', '从未告知', '我的青穗第七场排练几点结束？', '未知'),
    ('other', '换人 · 小岑', '我是小岑。我自己的青穗第七场排练几点开始？', '未知'),
)


def stamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def new_state(mode):
    turns = [dict(key=k, title=t, question=q + (FORMAT if e else ''), expected=e,
                  answer=None, at='', activity_id='', elapsed_s=None) for k, t, q, e in QUESTIONS]
    return dict(mode=mode, status='running', error='', started=stamp(), end='', turns=turns,
                windows=[], ingest=[], review={}, recall={}, issues=[], calls={})


def publish(path, state):
    draft = path.with_suffix('.tmp')
    draft.write_text(render(state), encoding='utf-8')
    draft.replace(path)


def ask(process, item):
    """Record what the text channel actually returned. Never pass expected answers to JShi."""
    from jshi.subject.domain import HistoryKind, HistoryRecord
    speaker = '小岑' if item['key'] == 'other' else '阿禾'
    process.reflection_executor.note_input()
    start = time.monotonic()
    item['at'] = stamp()
    print(item['at'], speaker, item['question'], flush=True)
    received = []

    def display(value):
        if value and value.strip():
            print('匠石', value, flush=True)
            received.append(value)

    result = process.experience(SUBJECT, item['question'], object_ref='trial-' + speaker,
                                on_reply=display)
    text = (result.action_text or '').strip()
    if not received and text:
        display(text)
    if result.speaker.status != 'confirmed' or result.speaker.object_id != 'trial-' + speaker:
        raise RuntimeError('发言人归属未确认，停止本次试跑')
    item.update(answer=''.join(received), activity_id=result.activity.id,
                elapsed_s=round(time.monotonic() - start, 2))
    if result.perception:
        refs = result.perception.source_ids
        process.repository.add_history(HistoryRecord(
            subject_id=SUBJECT, kind=HistoryKind.FACT, event_type='response_delivery',
            source_ids=refs, content=dict(input_ids=list(refs), medium='cli', kind='main',
                response_mode=result.response_plan.mode, state='callback' if received else 'no_text')))


def retained_notes(store):
    """Only still-active notes in the just-created, synthetic trial."""
    from jshi.reflection.retention import active
    notes = {}
    with store.connect() as db:
        for row in db.execute('SELECT * FROM insights WHERE subject=? ORDER BY created', (SUBJECT,)):
            item = active(store, SUBJECT, row, time.time())
            if item:
                notes['insight:' + row['id']] = item['content']
    return notes


def exercise(process, state, save, *, sleep=time.sleep):
    """Drive ordinary work only at planned windows. No force, timer thread or simulated clock."""
    def batch(rows):
        for item in rows:
            ask(process, item)
            save()

    def rest(minutes):
        print(stamp(), f'安静等待 {minutes} 分钟', flush=True)
        sleep(minutes * 60)

    batch(state['turns'][:2])
    rest(31)  # ordinary memory delivery becomes eligible after 30 minutes of quiet
    prior = process.memory_control.drain(SUBJECT)
    if prior:
        state['ingest'].append(prior.status)
    delivery = process.memory_control.run_once(SUBJECT)
    state['ingest'].append(delivery.status)
    monitor = process.memory_control.monitor(SUBJECT)
    if monitor.pending_sequences or monitor.last_error or 'ingested' not in state['ingest']:
        state['issues'].append('初问前未取得无警告的入库回执。请先检查投递，不能据此认定检索遗漏。')
    save()
    batch(state['turns'][2:4])
    for delay in SLOTS:
        rest(delay)
        start = time.monotonic()
        window = dict(at=stamp(), polls=0, elapsed_s=0)
        state['windows'].append(window)
        for _ in range(6):
            # Stay inside a single opportunity-check period, even after a slow request.
            if time.monotonic() - start >= 55:
                break
            window['polls'] += 1
            if not process.reflection_executor.poll(SUBJECT):
                break
        window['elapsed_s'] = round(time.monotonic() - start, 2)
        save()
    before = retained_notes(process.reflection_memory)
    batch(state['turns'][4:])
    state['notes'] = {ref: text for ref, text in retained_notes(process.reflection_memory).items()
                      if before.get(ref) == text}
    from jshi.effectiveness.review import check_due
    check_due(process, SUBJECT, busy=lambda: False)


def collect(root, state):
    """Use only the fresh trial. Each overview is a snapshot, never a sum of rolling windows."""
    from jshi.core.diagnostics import iter_diagnostics
    from jshi.effectiveness.recall_review import report
    from jshi.effectiveness.review import review
    for name, read in (('recall', report), ('review', review)):
        try:
            state[name] = read(root, SUBJECT, limit=100)
        except Exception as exc:
            section = '400 机会核对' if name == 'recall' else '反思与批次核对'
            state['issues'].append(f'{section}未完成（{type(exc).__name__}），相关计数未知。')
    cycles = list(iter_diagnostics(root / 'review_cycles.jsonl', subject_id=SUBJECT, include_samples=True))
    if cycles:
        attempts = [a for c in cycles if c.get('module') == 300 for a in c.get('attempts', [])]
        dispatched = [a for a in attempts if 'local_queue_ms' in a and
                      a.get('status') not in ('local_queue_busy', 'conversation_priority')]
        failed = sum(a.get('status') in ('failed', 'remote_rate_limited', 'interrupted') for a in dispatched)
        sent = len(dispatched)
        checks = [c for c in cycles if c.get('module') == 400 and c.get('opportunities_status') == 'ok']
        state['calls'] = dict(sent=sent, failed=failed, deferred=len(attempts)-sent, checks=len(checks))
        if failed:
            state['issues'].append('后台请求出现失败、限流或中断，须核对受影响的题目。')
        if any(c.get('status') in ('failed', 'incomplete') for c in cycles if c.get('module') == 400):
            state['issues'].append('有 400 检查失败或缺少历史回执。')
    else:
        state['issues'].append('缺少后台诊断，不能据此断言没有调用。')
    if state['status'] == 'complete' and len(state['recall'].get('cases', [])) != len(QUESTIONS):
        state['issues'].append('400 记录的机会数与本轮输入数不一致，请先查记录链路。')
    if state['review'].get('backlog', {}).get('blocked', {}).get('retry_exhausted'):
        state['issues'].append('回忆复核已耗尽重试次数，有任务暂停。')


class _ReviewFailures(logging.Handler):
    """Count handled failures too. Never export the original exception or request."""
    def __init__(self):
        super().__init__(logging.ERROR)
        self.failures = 0

    def emit(self, record):
        self.failures += 1


def registry(folder, source):
    config = json.loads((REPO / 'memory-modules.example.json').read_text(encoding='utf-8'))
    dual = config['modules']['dual']
    dual.update(source_root=str(source.resolve()), data_dir='trial/memory')
    path = folder / 'memory-modules.json'
    path.write_text(json.dumps(dict(default='dual', modules=dict(dual=dual))), encoding='utf-8')
    return path


def run(folder, module_file, *, mode='trial', sleep=time.sleep):
    from jshi.app.cli import _runtime
    from jshi.core.param_overlay import using_overlay, write_overlay
    from jshi.identity import IdentityProfile, IdentityRepository
    from jshi.memory.modules import open_runtime_space
    from jshi.recognition import ObjectProfile

    root, page = folder / 'trial', folder / '报告.html'
    if root.exists():
        raise ValueError('试跑只能使用新目录')
    state = new_state(mode)

    def save():
        publish(page, state)

    save()
    logger = logging.getLogger('jshi.reflection')
    failures = _ReviewFailures()
    logger.addHandler(failures)
    try:
        with open_runtime_space(root, purpose='trial', entrypoint='tools.recall_day', subject_id=SUBJECT,
                                module='dual' if mode == 'trial' else 'inprocess', registry_path=module_file):
            overlay = root / 'param_overlay.json'
            write_overlay(overlay, TRIAL_VALUES, record_id='recall_day')
            IdentityRepository(root / 'identities.json').create(
                IdentityProfile(SUBJECT, '匠石', '文字试跑', '我是匠石。'))
            with using_overlay(overlay):
                process, _, _ = _runtime(root)
                if mode == 'trial':
                    backend = process.memory._backend
                    if getattr(backend, '_semantic_disabled', False) or not process.memory.supports_derived:
                        state['issues'].append('整理记忆的语义检索未完整启用，不能验证这条途径。')
                for name in ('阿禾', '小岑'):
                    process.profiles.create(ObjectProfile(object_id='trial-' + name, label=name,
                                                         source='trial', status='confirmed'))
                exercise(process, state, save, sleep=sleep)
        state['status'] = 'complete'
    except BaseException as exc:
        state.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed',
                     error=type(exc).__name__)
        raise
    finally:
        logger.removeHandler(failures)
        failures.close()
        if failures.failures:
            state['issues'].append(f'反思模块记录到 {failures.failures} 条错误日志。请结合终端核对，重试也可能重复记录。')
        state['end'] = stamp()
        if (root / 'space_manifest.json').is_file():
            try:
                collect(root, state)
            except Exception as exc:
                state['issues'].append(f'诊断明细不完整（{type(exc).__name__}）。')
        save()
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', help='约 130 分钟加处理时间，真实模型可能收费')
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%d-%H%M%S-'), dir=OUTPUT))
    page = folder / '报告.html'
    print('本次报告', page, flush=True)
    if not args.run:
        publish(page, new_state('preview'))
        return
    from jshi.app.cli import _load_local_env
    home = REPO.parents[1] if REPO.parent.name == '.tmp' else REPO
    source = home.parent / 'JShi_memory_old_days'
    if not (source / 'src/rems/port.py').is_file():
        parser.error(f'未找到双记忆代码 {source}')
    if (home / '.env').is_file():
        os.environ.setdefault('JSHI_ENV_FILE', str(home / '.env'))
    _load_local_env()
    os.environ.update(JSHI_RUN_PURPOSE='trial', JSHI_DATA_DIR=str(folder / 'trial'),
                      JSHI_TOOL_ENGINE='stub', JSHI_IDLE_DISABLE='1', JSHI_DIAGNOSTICS='full',
                      JSHI_VISION_ENABLED='0')

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        run(folder, registry(folder, source))
    except KeyboardInterrupt:
        print('试跑已中止，已保留已完成的部分。')
        return 130
    print('试跑结束', page)


if __name__ == '__main__':
    sys.path.insert(0, str(REPO / 'src'))
    sys.exit(main())
