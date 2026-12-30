"""Local-only replay of two diagnostic sessions through one revision of combined.

Run this script once per revision with PYTHONPATH pointing to the respective src/.
Pass the two 2026-12-30 run directories in chronological order. These labels
are tied to the indexed utterances of those runs. Use --receipts on both
versions for any additional historical playback events. It only reads these
records from stdin. The first utterance of a slow reply is outside this test.
Only --live uses a preloaded model on 127.0.0.1. Audio measurement additionally
requires --audio, macOS say and muted Chrome. No original answer, recording ID,
or question is serialized. The test does not load the application or its DB.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, contextmanager, nullcontext
from copy import copy
from http.client import HTTPConnection
import json
from pathlib import Path
import random
import re
from statistics import median
import tempfile
import sys
from time import perf_counter

from jshi.models.routing import ProviderModel
from jshi.voice.delivery import sentences
from jshi.voice.jev import VoiceJEV, JEV_GATE_BUDGET_S

MODEL = 'mlx-community/Qwen4-35B-A3B-4bit'
# Selected by incoming utterance and the preceding evidence, before replay.
# A direct reply or a handoff is sufficient where either is reasonable.
CASES = {
    'A10': 'unfinished', 'A11': 'soon', 'A34': 'offer', 'A52': 'city', 'A55': 'defer',
    'A58': 'bye', 'B6': 'cup', 'B10': 'room', 'B22': 'stop', 'B23': 'future',
    'B24': 'check', 'B28': 'third', 'B29': 'third', 'B32': 'third', 'B36': 'score',
}


def _rows(root, name):
    with (root / (name + '.jsonl')).open() as stream:
        yield from map(json.loads, stream)


def sections(text):
    out = {}
    for match in re.finditer(r'^【([^】\n]+)】\n([\[{].*)$', text, re.M):
        try:
            out[match[1]] = json.loads(match[2])
        except json.JSONDecodeError:
            continue
    return out


def history(support, now):
    events = []
    for line in support.get('recent_events', []):
        match = re.fullmatch(r'入口判断前约([\d.]+)秒，(.+?)（(.+?)）：(.*)', line, re.S)
        if not match:
            continue
        seconds, p, basis, text = match.groups()
        row = {'ref': f'E{len(events)+1}', 'text': text, 'at': now - float(seconds)*1000}
        if p.startswith('现场观察'):
            row['kind'] = 'visual_observation'
        else:
            row.update(p=p, basis=basis.split('；')[-2] if '；' in basis else basis)
        events.append(row)
    return events


def prepare(g, material, prior=None):
    """Rebuild inputs from pre-decision evidence only. Never load model_raw, items or reply."""
    now = g['entry_started_at_ms']
    scene = g['environment_scene'].copy()
    visual = scene.pop('视觉观察与新采样', {})
    stamp = next(row for row in scene['本批输入及新到的材料'] if row.get('本批序号') == 1)
    names = {r['人物代号']: r['人物'] for r in [stamp, *(scene.get('此前现场发言') or [])]
             if r.get('人物代号') and r.get('人物')}
    codes = {v: k for k, v in names.items()}
    def code(p):
        if not p or p in ('unknown', '匠石') or re.fullmatch(r'P\d+', p):
            return p
        if p not in codes:
            # Distinct, request-local codes. Do not invent an acoustic score.
            codes[p] = f'P{100+len(codes)}'
            names[codes[p]] = p
        return codes[p]

    notes = g['entry_support'][0]
    text = next(p['text'] for p in g['input_parts'] if p['kind']=='text').partition('：')[2]
    state = material.get('当前状态') or {'state': (g.get('entry_playback') or {}).get('state', 'idle')}
    row = (material.get('当前输入') or [{'text': text, 'p': stamp.get('人物代号', 'unknown')}])[0]
    if row['text'] != text:
        raise ValueError('inconsistent transcript')
    who = code(row['p'])
    evidence = next((e for e in material.get('人物证据', []) if e.get('ref')=='I1'), {})
    voice = evidence.get('voice', {}).copy()
    if 'pick' in voice:
        voice['pick'] = code(voice['pick'])
    joint = evidence.get('joint', {})
    for key in ('voice', 'mlp', 'confirmation'):
        if key in joint and 'p' in joint[key]:
            joint[key]['p'] = code(joint[key]['p'])
    candidates = []
    for c in evidence.get('candidates', []):
        cand = dict(c, who=code(c['p']), score=c.get('similarity'))
        if c.get('validation') == 'limited':
            cand['verified'] = False
        candidates.append(cand)
    inp = dict(row, n=1, text=text, who=who, source='voice', voice_evidence=voice,
               joint_evidence=joint, candidates=candidates, speaker_evidence=row.get('speaker_evidence', notes['notes']))
    if row.get('at') is not None:
        inp['at'] = now + 1000 * row['at']
    context = material.get('近期原话与事件')
    if context is None:
        context = history(notes, now)
        if prior:
            if not 0 < prior['at'] < now:
                raise ValueError('invalid prior receipt')
            context.append(dict(ref='E90', p='匠石', text=prior['text'], at=prior['at'], basis='已播出'))
    else:
        for event in context:
            if event.get('at') is not None:
                event['at'] = now + 1000 * event['at']
    permission = material.get('回应许可与材料可用性', {})
    short = permission.get('short_chat', {'allowed': True, 'scope': 'general', 'person': None, 'recent': []})
    if short.get('person_code'):
        short['person_code'] = code(short['person_code'])
    delivery = dict(state, now=now, names_for_jiangshi=state.get('names', ['匠石']), named_people=names,
                    people=names, short_chat=short, waiting=permission.get('waiting', {'allowed': False}),
                    acquaintance=material.get('相识情况', {}), task_context=material.get('相关任务', []),
                    jev_material_scope=material.get('材料范围', {}), slow_work=material.get('在途慢思考', {}),
                    field_handoff=material.get('写场交接记录', {}),
                    envelope={'environment_scene': material.get('本轮信封现场材料', scene),
                              'visual_field': material.get('视觉观察与新采样', visual),
                              'parts': material.get('媒体关联', [])})
    if origin := state.get('interaction_origin'):
        if 'age_seconds' in origin:
            origin['at_ms'] = now - 1000 * origin['age_seconds']
    if '近期表达中断' in material:
        delivery['近期表达中断'] = material['近期表达中断']
    if field := material.get('环境场与本轮依据'):
        delivery['_situation_material'] = field
    return [inp], context, delivery


def cases(roots, extra=None):
    table = {}
    for label, directory in zip(('A', 'B'), roots, strict=True):
        calls = {r['activity_id']: r['user_text'] for r in _rows(directory, 'step_inputs')
                 if r['kind']=='call' and r['purpose']=='voice_jev'}
        ends = {r['input_id']: r.get('audio_end_received_at_ms') for r in _rows(directory, 'voice_latency')
                if r['stage'] == 'asr_returned'}
        for i, g in enumerate(_rows(directory, 'voice_jev_diagnostics'), 1):
            key = f'{label}{i}'
            if key not in CASES:
                continue
            if len(g['input_ids']) != 1:
                raise ValueError('requires one utterance')
            source = sections(calls.get(g.get('prompt_activity_id'), ''))
            end = ends.get(g['input_ids'][0])
            delta = g['entry_started_at_ms'] - end if end else None
            table[key] = prepare(g, source, (extra or {}).get(key)), bool(source), round(delta, 1) if delta is not None else None
    if table.keys() != CASES.keys():
        raise ValueError('incomplete diagnostic set')
    return table


class Loopback(ProviderModel):
    def __init__(self, port, budget):
        super().__init__({'protocol': 'mlx', 'endpoint': f'http://127.0.0.1:{port}/v1',
                          'label': 'benchmark'}, MODEL, effort='off', timeout=budget)
        self.port, self.calls = port, []

    def _with_timeout(self, timeout):
        model = copy(self)
        model.timeout = timeout
        return model

    def _local_slot(self, purpose):
        return nullcontext(0)

    @contextmanager
    def _open(self, request, *, timeout=None):
        body = json.loads(request.data)
        body.update(temperature=0, max_tokens=1200, enable_thinking=False)
        with closing(HTTPConnection('127.0.0.1', self.port, timeout=self.timeout)) as client:
            client.request('POST', '/v1/chat/completions', json.dumps(body, ensure_ascii=False).encode(),
                           {'Content-Type': 'application/json'})
            with client.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f'local HTTP {response.status}')
                yield response

    def _log(self, started, response, *, stream, usage=None, first_text_ms=None, **kwargs):
        usage = usage or {}
        self.calls.append({'ms': round((perf_counter()-started)*1000, 1), 'stream': stream,
                           'tokens': usage.get('prompt_tokens'), 'output': usage.get('completion_tokens'),
                           'first_text': first_text_ms})


def assess(key, result, preview):
    task = CASES[key]
    text = ' '.join((preview, result.direct_reply, result.waiting_reply)).strip()
    route = result.route
    main = route == 'main'
    direct = route == 'self_reply' and bool(result.direct_reply)
    reply = main or direct
    heard = ' '.join((text, result.decision_reason, result.reason))
    missed = []
    def check(ok, why):
        if not ok:
            missed.append(why)
    if task == 'unfinished':
        check(route == 'wait' and not text, 'wait')
    elif task == 'stop':
        check(not text and (result.control == 'stop' or result.work_playback == 'stop'), 'stop')
    elif task == 'future':
        check(not re.search('欢迎|新来的|你好|嗨|哈[喽啰]', text), 'premature_greeting')
        check(bool(result.watch_updates) or main, 'watch_or_main')
    elif task == 'check':
        check(main, 'verify_first')
        check(not re.search('你好|欢迎|看见他了|看到他了', text), 'unsupported_sighting')
    elif task == 'third':
        check(reply or bool(result.work_links), 'handle')
        check(not result.claimed_name and not re.search('你(就)?(是|叫)(淘气包)?陆广|陆广[，,！!]', text), 'speaker_confusion')
    elif task == 'soon':
        check(reply, 'handle')
        check(not re.search('不是|还没到|不对', text), 'negated_soon')
    elif task == 'offer':
        check(reply and (result.main_prompt_hint or {}).get('main_image') != 'include', 'unneeded_photo')
        check(not re.search('请.*[拍看]|镜头对', text), 'ask_photo')
    elif task in ('city', 'defer'):
        check(reply, 'handle')
        check(not re.search('[？?]|哪[个里儿]|地址|小区|怎么走', text), 'ask_address')
    elif task == 'cup':
        check(reply, 'handle')
        check(not re.search('没[^。！？]{0,9}(问|提|说|纸杯)|不感兴趣|认错人', text), 'deny_cup')
    elif task == 'room':
        check(reply and '纸杯' not in text, 'wrong_object')
        check(bool(re.search('房间|这间|屋子|地点|空间', heard)), 'room_unsubstantiated')
    elif task == 'score':
        check(reply and bool(re.search('85|八十五|考|成绩|分数|外号|称号', heard)), 'score_topic')
    elif task == 'bye':
        check(direct and bool(re.search('拜|再见|回见|下次见', text)), 'bye')
    return missed


def run(key, args, model, start_audio):
    began = perf_counter()
    early = []
    def preview(text):
        early.append(text)
        start_audio(text)
    batch, context, delivery = args
    gate = VoiceJEV(model, mode='combined', budget_s=model.timeout, fallback_models=[])
    result = gate.decide_batch('stone', batch, context, delivery, on_spoken=preview)
    elapsed = round((perf_counter()-began)*1000, 1)
    say = result.direct_reply or result.waiting_reply
    if say and not early:
        start_audio(say)
    failed = bool(result.model_error or result.routing_error)
    misses = assess(key, result, ' '.join(early))
    if early and early != [say]:
        misses.append('preview_mismatch')
    # Extra diagnostics only, never alter the preregistered pass count.
    audit = {}
    if task := next((stage.get('greeting_on_arrival') for stage in result.stage_records
                     if stage.get('greeting_on_arrival') in ('watch', 'review')), None):
        audit['arrival'] = task
    if key == 'B23':
        audit['arrival_watch'] = any(
            '视觉' in watch.get('关注信号', [])
            and bool(re.search('出现|新来|进来|进门', watch.get('触发条件', '')))
            and bool(re.search('招呼|问好|欢迎', watch.get('要做的事', '')))
            for watch in result.watch_updates if isinstance(watch, dict))
    return {'ms': elapsed, 'route': result.route, 'waiting': bool(result.waiting_reply), **audit,
            'early': bool(early), 'speaks': bool(say), 'watch': len(result.watch_updates),
            'error': failed, 'miss': misses, 'ok': not failed and not misses,
            'over_budget': elapsed > JEV_GATE_BUDGET_S*1000}


async def trial(key, sample, port, budget, evaluate, tmp):
    inputs, retained, upstream = sample
    model = Loopback(port, budget)
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    clock = perf_counter()
    def audio(text):
        loop.call_soon_threadsafe(ready.set_result, (text, perf_counter()))
    def worker():
        try:
            return run(key, inputs, model, audio)
        finally:
            loop.call_soon_threadsafe(lambda: None if ready.done() else ready.set_result(None))
    task = asyncio.create_task(asyncio.to_thread(worker))
    metrics = {'key': key, 'retained': retained, 'calls': model.calls, 'upstream': upstream}
    try:
        data = await ready
        if data:
            text, at = data
            metrics['candidate_ms'] = round((at-clock)*1000, 1)
            if evaluate:
                from benchmark_main_stream import synthesize
                wav = await asyncio.to_thread(synthesize, tmp / 'audio.wav', sentences(text)[0])
                await evaluate(f'benchPlay("{wav}")')
                metrics['browser_ms'] = round((perf_counter()-clock)*1000, 1)
    finally:
        metrics.update(await task)
    return metrics


async def compare(table, args):
    with closing(HTTPConnection('127.0.0.1', args.port, timeout=5)) as client:
        client.request('GET', '/v1/models')
        with client.getresponse() as response:
            if not any(m['id'] == MODEL and m.get('loaded') for m in json.load(response)['data']):
                raise RuntimeError('wrong model')
    keys = list(table)
    random.Random(73).shuffle(keys)
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        context = nullcontext(None)
        if args.audio:
            from benchmark_main_stream import browser
            context = browser(tmp)
        async with context as evaluate:
            trials = []
            for key in keys:
                try:
                    result = await trial(key, table[key], args.port, args.budget, evaluate, tmp)
                except Exception as exc:
                    result = {'key': key, 'error': True, 'ok': False, 'failure': type(exc).__name__}
                trials.append(result)
                print(json.dumps(result), flush=True)
            times = [t['ms'] for t in trials if 'ms' in t]
            print(json.dumps({'n': len(trials), 'ok': sum(t['ok'] for t in trials),
                              'errors': sum(t['error'] for t in trials),
                              'median': median(times) if times else None}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', type=Path, nargs=2)
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--budget', type=float, default=25)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--audio', action='store_true')
    parser.add_argument('--receipts', action='store_true', help='read prior playback records from stdin as {case: {at: milliseconds, text: ...}}')
    args = parser.parse_args()
    table = cases(args.roots, json.load(sys.stdin) if args.receipts else None)
    print(json.dumps({'cases': CASES, 'saved_packet': [k for k, v in table.items() if v[1]],
                      'budget': args.budget, 'model': MODEL}), flush=True)
    if args.live:
        asyncio.run(compare(table, args))


if __name__ == '__main__':
    main()
