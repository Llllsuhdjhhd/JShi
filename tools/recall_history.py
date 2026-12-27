"""Real, locally tagged recall investigations. Never opens a memory backend or live writer."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import random
import sys
import time

REPO = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path.insert(0, str(REPO / 'src'))

from jshi.core.contracts import Provenance, SubjectState
from jshi.core.data_space import LOCK, _read
from jshi.core.lineage import _purpose
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import checked_path, database
from jshi.models import ModelRequest, ModelResponse
from jshi.models.prompt import build_system, build_user
from jshi.models.routing import ProviderModel
from jshi.models.schema_check import mlx_schema
from jshi.reflection.inquiry import InquiryThought, content, timestamp, unpack
from jshi.reflection.inquiry_replay import compare, replay
from jshi.reflection.inquiry_sources import _eligible, make_task, originals, parse_dialogue, target_for
from jshi.skill.base import SkillError

SUBJECT = 'stone'
MODEL = 'mlx-community/Qwen4-35B-A3B-4bit'
OUTPUT = REPO / 'test_runs' / 'recall-history'
QUIET = 30 * 60
ANSWER_TOKENS = 900
NATIVE_EXTRA_TOKENS = 8192
LEGACY_GENERATION = dict(enable_thinking=False, max_tokens=ANSWER_TOKENS)


class Pause(Exception):
    pass


def stamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@contextmanager
def reading(root):
    """Do not create a lock or retain it across inference. Yield to any active JShi host."""
    with checked_path(root, LOCK).open('rb') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Pause('档案正在使用，给前台让路。') from None
        yield


def checkpoint(root, marker=None):
    manifest = _read(root)
    if (manifest.get('subject_id') != SUBJECT or manifest.get('run_purpose') != 'live'
            or Path(manifest['root']) != root):
        raise Pause('档案归属无法核实。')
    policy = WithdrawalPolicy(root)
    if policy.quarantine_backend(SUBJECT):
        raise Pause('撤回核对尚未完成。')
    with database(root, False, 'subject.sqlite3') as db:
        last = db.execute('SELECT sequence,created_at FROM histories WHERE subject_id=? '
                          'ORDER BY sequence DESC LIMIT 1', (SUBJECT,)).fetchone()
    at = timestamp(last['created_at']) if last else None
    if not at or time.time() - at < QUIET:
        raise Pause('最近一条档案活动距今不足半小时，或时间无法核实。')
    token = dict(space=manifest['space_id'], through=last['sequence'],
                 withdrawals=digest(sorted(policy.refs.get(SUBJECT, ()))))
    if marker and token != marker:
        raise Pause('本批边界或撤回状态已改变，请重新核对。')
    return token


def history_view(data, assembled, details, status):
    """Presentation evidence only. Never put this view in a reflection request."""
    dialogue = parse_dialogue((data.get('envelope') or {}).get('delivery_context'))
    queries = [dict(query=q['query'], returned=q.get('returned'), status=q.get('status'))
               for q in details.get('query_runs') or [] if isinstance(q, dict) and q.get('query')]
    sources = [s for s in assembled.get('sources') or [] if s.get('source') == 'memory']
    source = sources[0] if len(sources) == 1 else {}
    reasons = dict(source.get('skipped_reasons') or [])
    skipped = {str(rank): reasons['memory:' + ident]
               for rank, ident in enumerate(details.get('candidate_ids') or [], 1)
               if isinstance(ident, str) and 'memory:' + ident in reasons}
    return dict(dialogue=dialogue, queries=queries, retrieval=status, budget=source.get('budget'),
                skipped=skipped)


def linked(root):
    """Bridge old receipts via exact IDs only, never by timestamps, speaker labels or text similarity."""
    manifest, policy = _read(root), WithdrawalPolicy(root)
    with database(root, False, 'reflection_memory.sqlite3') as db:
        observations = [dict(r) for r in db.execute(
            'SELECT * FROM observations WHERE subject=? ORDER BY created DESC LIMIT 500', (SUBJECT,))]
    with database(root, False, 'subject.sqlite3') as db:
        history = db.execute("""SELECT * FROM histories WHERE subject_id=? AND space_id=?
            AND event_type IN ('external_input','activity_created','current_state_assembled')
            ORDER BY sequence DESC LIMIT 3000""", (SUBJECT, manifest['space_id']))
        groups = defaultdict(list)
        for row in history:
            r = dict(row)
            if _purpose(root, manifest, r) != 'live':
                continue
            data, refs = unpack(r['content'], {}), unpack(r['source_ids'], [])
            key = {'external_input': r['id'], 'activity_created': data.get('activity_id'),
                   'current_state_assembled': data.get('recall_run_id')}[r['event_type']]
            if key and not policy.intersects(SUBJECT, [r['id'], data, refs]):
                groups[r['event_type'], key].append((r, data, refs))
    items = []
    for task in observations:
        details, out = unpack(task['details'], {}), unpack(task['outcome'], {})
        refs = details.get('input_revision')
        sources = [groups[k] for k in (('external_input', refs), ('activity_created', task['activity_id']),
                                        ('current_state_assembled', task['run_id'])) if isinstance(k[1], str)]
        if len(sources) != 3 or any(len(s) != 1 for s in sources):
            continue
        (r, data, _), (act, _, a_refs), (receipt, assembled, c_refs) = [g[0] for g in sources]
        if (len({r['run_id'], act['run_id'], receipt['run_id']}) != 1 or a_refs != [refs]
                or c_refs != [refs, *(assembled.get('segment_ids') or [])]
                or assembled.get('activity_id') not in (None, task['activity_id'])
                or details.get('mode') != 2 or out.get('activity_id') not in (None,task['activity_id'])
                or assembled.get('recall_status') != task['status'] or not data.get('text', '').strip()
                or policy.intersects(SUBJECT, [task, details, out, unpack(task['payload'], [])])):
            continue
        origin = {k:r[k] for k in ('space_id','run_id','run_purpose')}
        if details.get('origin') and any(details['origin'].get(k) != val for k,val in origin.items()):
            continue
        owner = data.get('object_id') if data.get('object_status') == 'confirmed' else ''
        if task.get('object_id') and task['object_id'] != owner:
            continue
        if out.get('response_status') == 'planned' and assembled.get('recalled_event_ids') != out.get('model_visible_ids'):
            continue
        item = dict(host=r['run_id'], origin=origin, input_id=refs, input_text=data['text'], revision=0,
                    anchor_sequence=r['sequence'], created=timestamp(r['created_at']), object_id=owner,
                    retrieval=task['status'], final_status=out.get('delivery_status','unknown'),
                    known_activity_ids=[task['activity_id']],
                    history=history_view(data, assembled, details, task['status']))
        if not item['created']:
            continue
        if policy.refs.get(SUBJECT) and not (data.get('envelope') or {}).get('delivery_source_ids'):
            item['history']['dialogue'] = []
        obs = dict(task, object_id=owner or '', details=dict(details, origin=origin, input_id=refs,
                                                           input_text=details.get('input_text') or data['text']),
                   source_ids=[refs,act['id'],receipt['id']])
        items.append((item, obs))
    return len(observations), items


def jobs(root, items):
    records = originals(root, SUBJECT, WithdrawalPolicy(root), limit=1024)
    checks = []
    for item, task in items:
        info = compare(task)
        if task['status'] == 'completed' and info['versions_known'] and info['candidate_count']:
            checks.append((item, task, dict(task, method='selection')))
    # Keep the normal ten-percent sample for independent questions; only compare confirmed identities.
    for method in ('forward', 'reverse'):
        pool = []
        for item, task in items:
            if not item['object_id']:
                continue
            if method == 'forward' and item['retrieval'] not in ('disabled','empty_query','empty'):
                continue
            target, reason = (target_for(item, records) if method == 'reverse' else (None, 'entry_sample'))
            if method == 'reverse' and not target:
                continue
            pool.append((item, task, make_task(SUBJECT, item, method, target, reason)))
        pool.sort(key=lambda entry: entry[2]['theme'])
        checks.extend(pool[:(len(pool)+9)//10])
    return checks


def local(path, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', 18765, timeout=120 if body else 5)
    try:
        raw = json.dumps(body, ensure_ascii=False).encode() if body else None
        conn.request('POST' if body else 'GET', path, raw, {'Content-Type':'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise Pause(f'本机接口返回 HTTP {response.status}，没有改用其他模型。')
        return json.loads(response.read())
    finally:
        conn.close()


def ready():
    health = local('/health')
    if not health.get('model_ready') or health.get('loaded_model') != MODEL or health.get('loaded_adapter'):
        raise Pause('本机 Qwen4 身份或就绪状态未通过检查。')
    server = local('/metrics').get('server', {})
    if server.get('loaded_model') != MODEL or server.get('request_queue_depth') != 0:
        raise Pause('本机模型有排队任务或状态未知，暂缓。')


def review_effort(root):
    """Honor an explicit local review choice without importing any connection settings."""
    from jshi.app.model_settings import effective_effort, effort_options, restored_profile
    default = 'high'  # Offline historical review has no live interaction budget.
    try:
        path = checked_path(root, 'model_settings.local.json')
        if not path.exists():
            return default
        saved = json.loads(path.read_text(encoding='utf-8-sig'))
        profile = saved.get('profiles', {}).get('introspection') or {}
        first = next(iter(profile.get('choices', [])), {})
        # Examine the original model before restored_profile can remap a
        # different local model to the one currently deployed.
        if (profile.get('effort_explicit') is not True or profile == saved.get('global_profile')
                or first.get('service') != 'mlx' or first.get('model') != MODEL):
            return default
        effort = effective_effort('mlx', MODEL, 'introspection', restored_profile(profile, MODEL))
        if effort not in effort_options('mlx', MODEL, 'introspection'):
            raise ValueError('invalid local effort')
        return effort
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        raise Pause('无法核实本地思考档位，未发送复查请求。') from None


class LocalQwen:
    name = MODEL

    def __init__(self, root, marker):
        self.root, self.marker, self.calls = root, marker, 0
        self.requests = []
        self.responses = []
        self.effort = review_effort(root)
        provider = ProviderModel({'protocol': 'mlx'}, MODEL, self.effort, route='introspection')
        self.generation = provider._mlx_thinking(None)
        # MLX counts reasoning and the JSON response together. Native effort
        # controls the model template, not the split within this total.
        extra = (NATIVE_EXTRA_TOKENS if 'reasoning_effort' in self.generation
                 else self.generation.get('thinking_budget', 0))
        self.generation['max_tokens'] = ANSWER_TOKENS + extra

    def generate(self, request):
        ready()
        with reading(self.root):
            checkpoint(self.root, self.marker)
        self.calls += 1
        # Only relax the MLX grammar. The unchanged skill and reference checks remain authoritative.
        schema = mlx_schema(request.output_schema)
        messages = [dict(role='system',content=build_system(request)),dict(role='user',content=build_user(request))]
        self.requests.append(messages)
        result = local('/v1/chat/completions', dict(model=MODEL, stream=False, temperature=0, **self.generation,
            messages=messages,
            response_format={'type':'json_schema','json_schema':{'name':'recall_inquiry','schema':schema}}))
        if result.get('model') != MODEL:
            raise Pause('返回的模型名称与指定的本机 Qwen4 不符。')
        choice = result['choices'][0]
        usage = result.get('usage') or {}
        self.responses.append(dict(finish=choice.get('finish_reason'), tokens=usage.get('completion_tokens'),
                                   prompt_tokens=usage.get('prompt_tokens')))
        if choice.get('finish_reason') == 'length':
            raise SkillError('incomplete inquiry response')
        return ModelResponse(text=choice['message']['content'] or '', model=MODEL)

    def ask(self, packet):
        state = SubjectState(SUBJECT, '', '', provenance=Provenance(source='introspection'))
        return InquiryThought(self).run(ModelRequest(purpose='introspection', cognition_mode='recall_inquiry',
            input_text=json.dumps(packet, ensure_ascii=False), subject_state=state))


def plan(root):
    with reading(root):
        marker = checkpoint(root)
        count, items = linked(root)
        batch = jobs(root, items)
    counts = dict(observations=count, linked=len(items), skipped=len(items)-len({i['input_id'] for i,_,_ in batch}),
                  eligible=len(batch), completed=0, calls=0, errors=0)
    return marker, counts, batch


NAMES = {'enough':'材料足够', 'irrelevant':'无需这段回忆', 'lookup':'需要补证',
         'inconsistent_selection':'判断和引用矛盾，未采纳', 'unverified_origin':'来源无法核实',
         'no_new_evidence':'未找到新证据', 'search_budget':'已达补查上限', 'repeated_query':'补查方向重复',
         'clarify':'需要澄清','forbidden':'不宜使用','unknown':'证据不足', 'withdrawn':'原件已撤回',
         'invalid_versions':'候选版本无法核实','material_budget':'材料超限', 'budget_exceeded':'选材超限',
         'missing_input':'缺少原话','unavailable_target':'旧事不可用'}


def presentation(item, task):
    at = timestamp((task.get('target') or {}).get('occurred_at'))
    return dict(history=item.get('history', {}), speaker_confirmed=bool(task.get('object_id')),
                target_at=datetime.fromtimestamp(at).astimezone().strftime('%Y-%m-%d %H:%M:%S') if at else '')


def investigation(item, obs, task, model):
    out = unpack(obs['outcome'], {})
    plan = out.get('planned_response') or []
    row = dict(at=datetime.fromtimestamp(item['created']).astimezone().strftime('%Y-%m-%d %H:%M:%S'),
               seq=item['anchor_sequence'], method=task['method'], question=item['input_text'],
               reply='\n'.join(p.get('text','') for p in plan if p.get('channel')=='verbal'),
               delivery={'played':'已播放','partially_played':'部分播放','text_dispatched':'文字已分发',
                         'sent':'已发送'}.get(out.get('delivery_status'), '仅能核实回应计划'),
               finding='', decision='', stop='', candidates=[], proposal='', target=content(task.get('target') or {}),
               budget_known=False, truncated=False, same=None, error='', searches=0, **presentation(item, task))
    start, calls = time.monotonic(), model.calls
    # A resumed batch's call count includes the previous process. Its
    # in-memory request and response lists contain only this process's calls.
    offset = len(getattr(model, 'requests', ()))

    def ask(packet):
        row['review_context'] = row.get('review_context', False) or bool(packet.get('context'))
        row.setdefault('steps', []).append(dict(stage=packet['task'], turns=len(packet.get('context') or []),
            shortened=bool(packet.get('dialogue_cut')), scene=packet.get('scene', '')))
        return model.ask(packet)

    try:
        result = replay(task, root=model.root, subject=SUBJECT, ask=ask, seed=item['anchor_sequence'])
        if result['stop'] == 'withdrawn':
            raise Pause('已检测到原件撤回。')
        row.update(finding=result.get('finding', ''), decision=NAMES.get(result.get('decision'), '待核实'),
                   stop=NAMES.get(result['stop'],'本题停止'), searches=len(result.get('searches', [])),
                   proposal='\n'.join(p['content'] for p in result.get('proposals', ())))
        if result['stop'] == 'inconsistent_selection':
            row['review_note'] = '判断与所列材料不一致，不能用这题证明原选择有误。'
        row['search_limited'] = any('unsupported' in q.get('errors', ()) for q in result.get('searches', ()))
        if not result.get('calls'):
            row['error'] = row['stop']
        cmp = result.get('comparison')
        if cmp:
            actual, main, alt = cmp['actual'], cmp['selected_ids'], cmp['alternative_ids']
            row.update(budget_known=cmp['budget'] is not None, truncated=bool(cmp.get('truncated')))
            if actual is not None and not cmp.get('selected_budget_exceeded'):
                row['same'] = (set(actual) == set(main) or bool(alt and set(actual) == set(alt)))
            for rank, event in enumerate(unpack(task['payload'], []), 1):
                ident = event['event_id']
                row['candidates'].append(dict(rank=rank, text=content(event), visible=None if actual is None else
                    ident in actual, selected=ident in main, alternative=ident in alt))
    except SkillError as exc:
        print('格式核对未通过', type(exc).__name__, str(exc)[:65], flush=True)
        row['error'] = '本机模型的输出或引用未通过检查，不作判断。'
    row.update(elapsed=round(time.monotonic() - start, 2), calls=model.calls - calls)
    if hasattr(model, 'requests'):
        row['requests'] = model.requests[offset:]
        row['responses'] = model.responses[offset:]
    return row


def replace_file(path, value):
    draft = path.with_name('.' + path.name + '.tmp')
    draft.write_text(value, encoding='utf-8')
    draft.chmod(0o600)
    draft.replace(path)


def fixed_cases(root, marker, batch, baseline, focus):
    """Recheck the exact old questions and versions. Directed probes stay outside that sample."""
    if baseline.get('marker') != marker or baseline.get('model') != MODEL:
        raise Pause('原批档案或模型不符，不能逐题比较。')
    pool = {(i['anchor_sequence'], t['method']): (i, o, t) for i, o, t in batch}
    fixed = []
    for old in baseline['rows']:
        # Directed questions are outside the fixed sample. Only --focus opts into them again.
        if old.get('directed'):
            continue
        key = (old['seq'], old['method'])
        if key not in pool:
            raise Pause('原样本无法完整定位。')
        item, obs, task = pool.pop(key)
        if (item['input_text'] != old['question'] or content(task.get('target') or {}) != old['target']
                or (old.get('candidates') and [content(e) for e in unpack(task['payload'], [])] != [c['text'] for c in old['candidates']])):
            raise Pause('原题、目标或候选版本已变化。')
        first = next((s for s in old.get('steps', ()) if s.get('stage') != 'situations'), {})
        fixed.append((item, obs, dict(task, previous=dict(decision=old['decision'], finding=old['finding'],
            error=old.get('error', ''),
            turns=first.get('turns'), selected=[c['rank'] for c in old['candidates'] if c['selected']]))))
    if not focus:
        return fixed
    with reading(root):
        checkpoint(root, marker)
        available = {i['anchor_sequence']:(i,o) for i,o in linked(root)[1]}
        records = originals(root, SUBJECT, WithdrawalPolicy(root), limit=1024)
        for spec in focus:
            # One input sequence for forward, or an earlier source and a later input for reverse.
            seqs = [int(v) for v in spec.split(',')]
            if len(seqs) not in (1,2) or not all(seq in available for seq in seqs):
                raise Pause('定向题的输入编号无法核实。')
            item, obs = available[seqs[-1]]
            target, method = None, 'forward'
            if len(seqs) == 2:
                source = available[seqs[0]][0]
                matched = [e for e in records if source['input_id'] in e['source_ids'] and _eligible(e, item)]
                if len(matched) != 1 or matched[0]['content'] != source['input_text']:
                    raise Pause('定向旧事的原段或时间无法唯一核实。')
                target, method = matched[0], 'reverse'
            task = make_task(SUBJECT, item, method, target, 'directed')
            fixed.append((item, obs, dict(task, directed=True)))
    return fixed


def review_history(root, destination, *, factory=LocalQwen, resume=None, baseline=None, focus=()):
    from tools.recall_history_report import render
    marker, counts, batch = plan(root)
    if baseline:
        previous = json.loads(checked_path(destination / baseline, '记录.json').read_text())
        if previous['tag'] != baseline:
            raise Pause('原批标记不符。')
        batch = fixed_cases(root, marker, batch, previous, focus)
        counts.update(eligible=len(batch), directed=len(focus),
                      skipped=counts['linked'] - len({i['input_id'] for i,_,_ in batch}))
    tag = resume or 'Q4-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    if datetime.strptime(tag, 'Q4-%Y%m%d-%H%M%S').strftime('Q4-%Y%m%d-%H%M%S') != tag:
        raise ValueError('标记无效')
    model = factory(root, marker)
    folder = destination / tag
    folder.mkdir(mode=0o700, exist_ok=bool(resume))
    state = dict(tag=tag, started=stamp(), model=MODEL, status='复核中', reason='', counts=counts,
                 marker=marker, rows=[], effort=getattr(model, 'effort', 'off'),
                 generation=getattr(model, 'generation', LEGACY_GENERATION))
    if baseline:
        state['baseline'] = baseline
        state['baseline_effort'] = previous.get('effort', 'off')
    index = (folder if baseline else destination) / '已处理.json'
    done = json.loads(index.read_text()) if index.exists() else {}
    tasks = {}
    for item, obs, task in batch:
        key = digest([marker['space'], SUBJECT, item['host'], item['input_id'], item['revision'], task['method'],
                      obs['run_id'], obs['activity_id'], task.get('target',{}).get('event_id') if task.get('target') else None])
        if key in tasks:
            raise Pause('有重复题目，未重复调用模型。')
        if key not in done:
            tasks[key] = item, obs, task
    counts['previous'] = counts['eligible'] - len(tasks)
    counts['eligible'] = len(tasks)
    if resume:
        prev = json.loads(checked_path(folder,'记录.json').read_text())
        if prev.get('marker') != marker or prev['model'] != MODEL or prev['tag'] != tag:
            raise Pause('记录边界或模型不符，不能接续。')
        if prev.get('baseline'):
            raise Pause('同题对照批次不能作为日常抽样接续，请用 --compare 重新对照。')
        if (prev.get('effort', 'off') != state['effort']
                or prev.get('generation', LEGACY_GENERATION) != state['generation']):
            raise Pause('思考档位或生成上限已改变，请恢复原设置再接续，或另开一批。')
        state['rows'] = [row for row in prev['rows'] if not row['error']]
        state['started'] = prev['started']
        model.calls = prev['counts']['calls']
        counts['previous'] -= len(state['rows'])
        counts['eligible'] += len(state['rows'])
        counts['completed'] = len(state['rows'])
        counts['errors'] = prev['counts']['errors']
    page = folder / '报告.html'
    print('pid', os.getpid(), '标记', tag, '待查', len(tasks), '报告', page, flush=True)

    def save():
        for row in state['rows']:
            if row.get('candidates'):
                order = list(range(len(row['candidates'])))
                random.Random(str(row['seq'])).shuffle(order)
                for n, rank in enumerate(order, 1):
                    row['candidates'][rank]['code'] = f'E{n}'
        counts['calls'] = model.calls
        state['updated'] = stamp()
        replace_file(folder / '记录.json', json.dumps(state, ensure_ascii=False, indent=2))
        replace_file(page, render(state))

    save()
    try:
        for key, args in tasks.items():
            with reading(root):
                checkpoint(root, marker)
            row = investigation(*args, model)
            if args[2].get('directed'):
                row['directed'] = True
            if args[2].get('previous'):
                row['previous'] = args[2]['previous']
            with reading(root):
                checkpoint(root, marker)
                state['rows'].append(row)
                if row['error']:
                    counts['errors'] += 1
                else:
                    counts['completed'] += 1
                    done[key] = tag
                save()
                replace_file(index, json.dumps(done, indent=2))
            print(row['seq'],row['method'],row['decision'],row['stop'],row['calls'],row['elapsed'],row['error'],flush=True)
            if len(state['rows']) >= 2 and all(x['error'] for x in state['rows'][-2:]):
                raise Pause('连续两题未能核实，已停止额外调用。')
        if any(r.get('error') for r in state['rows']):
            state.update(status='部分完成', reason='有题目未能通过校验，未作为判断依据。')
        else:
            state.update(status='本轮结束', reason='已处理本批可用材料，无新题时停止。')
    except Pause as exc:
        state.update(status='已暂缓', reason=str(exc))
    except KeyboardInterrupt:
        state.update(status='已中断', reason='保留已完成的题目。')
    except Exception as exc:
        state.update(status='已停止', reason=f'本地处理异常（{type(exc).__name__}），未切换服务。')
        raise
    finally:
        save()
        print(state['status'], state['reason'], counts, flush=True)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--resume')
    parser.add_argument('--compare', help='按原批标记核对同一批题，另存结果')
    parser.add_argument('--focus', action='append', default=[], help='另列定向题，传输入序号，或旧事序号,后续输入序号')
    args = parser.parse_args()
    if (args.compare and (args.resume or not args.compare.startswith('Q4-') or
                          datetime.strptime(args.compare,'Q4-%Y%m%d-%H%M%S').strftime('Q4-%Y%m%d-%H%M%S') != args.compare)
            or args.focus and not args.compare):
        parser.error('定向题须配合 --compare 原批标记使用，不能同时续跑。')
    root = args.root.resolve(strict=True)
    if not args.run:
        marker, counts, batch = plan(root)
        if args.compare:
            previous = json.loads(checked_path(OUTPUT / args.compare, '记录.json').read_text())
            print('同题与独立定向题合计',len(fixed_cases(root,marker,batch,previous,args.focus)))
        else:
            print(counts)
        return
    os.umask(0o077)
    OUTPUT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (OUTPUT / '.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        review_history(root, OUTPUT, resume=args.resume, baseline=args.compare, focus=args.focus)


if __name__ == '__main__':
    main()
