"""Paired, local-only VoiceJEV replay. No data-space or production clients.

Run `python3 tools/benchmark_jev_modes.py [--live] < cases.json`.
Feed a JSON array on stdin. Each row needs a non-sensitive id, batch and
expected, with optional context, delivery and overlap as for decide_batch.
The only mandatory key in expected is route.

[{"id":"g1","batch":[{"n":1,"text":"你好，匠石。","who":"unknown"}],
  "delivery":{"state":"idle","short_chat":{"allowed":true}},
  "expected":{"route":"self_reply"}}]

Expected keys are route, control, recall, image and level. Label only what
the example establishes. Do not include media bytes, credentials, original
model outputs or recording IDs. Run with --live for two warmups plus one
trial per mode per case per repeat. Without --live this only prints the plan.
Timing covers the final non-streaming gate decision including retry costs.
Audio playback and downstream answer quality are out of scope.
Pass local, de-identified data only. The tool prints case IDs and decisions.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from http.client import HTTPConnection
import json
from math import ceil
from pathlib import Path
import random
import statistics
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from jshi.models import ModelResponse
from jshi.models.routing import ProviderModel
from jshi.voice.jev import JEV_GATE_BUDGET_S, VoiceJEV

MODES = ('split', 'combined')
MODEL = 'mlx-community/Qwen4-35B-A3B-4bit'
SERVER = '127.0.0.1'
OPTIONS = {'enable_thinking': False, 'temperature': 0, 'max_tokens': 1200}


def _local_json(port, path, timeout, data=None):
    # No environment proxy, redirection, fallback provider, or external URL.
    client = HTTPConnection(SERVER, port, timeout=timeout)
    try:
        body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        client.request('POST' if body else 'GET', path, body, {'Content-Type': 'application/json'})
        with client.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f'local HTTP {response.status}')
            return json.load(response)
    finally:
        client.close()


class LocalGate(ProviderModel):
    """Use production MLX message + schema construction, but a loopback-only transport."""
    def __init__(self, port, model, timeout):
        super().__init__({'protocol': 'mlx', 'endpoint': f'http://{SERVER}:{port}/v1',
                          'label': 'local-benchmark'}, model, effort='off', timeout=timeout)
        self.port = port
        self.calls = []

    def _with_timeout(self, timeout):
        limited = LocalGate(self.port, self.name, timeout)
        limited.calls = self.calls
        return limited

    def generate(self, request):
        payload = self._payload(self._messages(request), **self._generation_options(request))
        data = json.loads(payload.data)
        data.update(OPTIONS)
        sample = {'purpose': request.purpose}
        self.calls.append(sample)
        start = perf_counter()
        try:
            reply = _local_json(self.port, '/v1/chat/completions', self.timeout, data)
        finally:
            sample['http_ms'] = round((perf_counter() - start) * 1000, 1)
        choice = reply['choices'][0]
        usage = reply.get('usage') or {}
        sample.update(prompt_tokens=usage.get('prompt_tokens'), completion_tokens=usage.get('completion_tokens'),
                      finish=choice.get('finish_reason'))
        return ModelResponse(text=choice['message']['content'], model=self.name,
                             metadata={'usage': usage, 'finish_reason': sample['finish']})


def plan(cases, seed, repeats):
    if not cases or len({row['id'] for row in cases}) != len(cases):
        raise ValueError('Expected a nonempty set of distinct case IDs')
    for row in cases:
        expected = row['expected']
        if (not row['batch'] or expected.get('route') not in {'wait', 'main', 'background', 'self_reply'}
                or set(expected) - {'route', 'control', 'recall', 'image', 'level'}):
            raise ValueError('Invalid batch or expected labels')
    order = list(cases)
    rng = random.Random(seed)
    rng.shuffle(order)
    first = {row['id']: i % 2 for i, row in enumerate(order)}
    for repeat in range(repeats):
        rng.shuffle(order)
        for row in order:
            modes = MODES[::-1] if (first[row['id']] + repeat) % 2 else MODES
            yield repeat, row, modes


def trial(case, mode, model, budget):
    gate = VoiceJEV(model, mode=mode, budget_s=budget, fallback_models=[])
    batch, context, delivery = deepcopy((case['batch'], case.get('context', []), case.get('delivery', {})))
    start = perf_counter()
    try:
        result = gate.decide_batch('benchmark', batch, context, delivery, overlap=case.get('overlap', False))
        elapsed = perf_counter() - start
        hint = result.main_prompt_hint or {}
        actual = {'route': result.route, 'control': result.control, 'level': hint.get('level'),
                  'recall': hint.get('recall_memory'), 'image': hint.get('main_image')}
        error = bool(result.model_error or result.routing_error or
                     (result.route == 'self_reply' and not result.direct_reply.strip()))
        fields = {'waiting': bool(result.waiting_reply), 'direct': bool(result.direct_reply),
                  'stages': [{k: stage[k] for k in ('stage', 'status', 'error_kind', 'ms') if k in stage}
                             for stage in result.stage_records]}
        if error:
            fields['failure'] = (result.model_error or result.routing_error or 'no_reply').partition(':')[0][:40]
            if not fields['failure'].isidentifier():
                fields['failure'] = 'invalid_decision'
    except Exception as exc:
        elapsed = perf_counter() - start
        actual, error, fields = {}, True, {'exception': type(exc).__name__}
    mismatches = [k for k, v in case['expected'].items() if actual.get(k) != v]
    return {'id': case['id'], 'mode': mode, 'ms': round(elapsed * 1000, 1), 'calls': model.calls,
            'error': error, 'correct': not error and not mismatches, 'mismatches': mismatches,
            'expected': case['expected'], 'actual': actual, **fields}


def summarize(records):
    times = sorted(row['ms'] for row in records)
    calls = [call for row in records for call in row['calls']]
    n = len(times)
    correct = sum(r['correct'] for r in records)
    return {
        'total': n, 'correct': correct, 'accuracy': round(correct/n, 4),
        'route_correct': sum(not r['error'] and 'route' not in r['mismatches'] for r in records),
        'errors': sum(r['error'] for r in records),
        'over_default_budget_count': sum(t > JEV_GATE_BUDGET_S*1000 for t in times),
        'calls_over_default_budget': sum(c.get('http_ms', 0) > JEV_GATE_BUDGET_S*1000 for c in calls),
        'length_stops': sum(c.get('finish') == 'length' for c in calls),
        'calls': len(calls), 'calls_by_purpose': Counter(c['purpose'] for c in calls),
        'prompt_tokens': sum(c.get('prompt_tokens') or 0 for c in calls),
        'completion_tokens': sum(c.get('completion_tokens') or 0 for c in calls),
        'waiting': sum(bool(r.get('waiting')) for r in records),
        'mean_ms': round(statistics.mean(times), 1), 'median_ms': round(statistics.median(times), 1),
        'p95_ms': times[ceil(0.95*n)-1],
    }


def paired_summary(records):
    groups = {}
    for row in records:
        pair = groups.setdefault((row['repeat'], row['id']), {})
        if row['mode'] in pair:
            raise ValueError('Repeated trial within pair')
        pair[row['mode']] = row
    if not groups or any(set(pair) != set(MODES) for pair in groups.values()):
        raise ValueError('Unpaired trials')
    outcomes = Counter()
    valid_correct = dict.fromkeys(MODES, 0)
    savings = []
    for pair in groups.values():
        a, b = pair['split'], pair['combined']
        key = ('both' if a['correct'] and b['correct'] else
               'split_only' if a['correct'] else 'combined_only' if b['correct'] else 'neither')
        outcomes[key] += 1
        if not (a['error'] or b['error']):
            for mode in MODES:
                valid_correct[mode] += int(pair[mode]['correct'])
            savings.append(a['ms'] - b['ms'])
    return {'correct': outcomes, 'error_free_pairs': len(savings),
            'error_free_correct': valid_correct,
            'combined_faster': sum(t > 0 for t in savings),
            'median_split_minus_combined_ms': round(statistics.median(savings), 1) if savings else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--repeats', type=int, choices=range(1, 11), default=1)
    parser.add_argument('--seed', type=int, default=73)
    parser.add_argument('--budget', type=float, default=JEV_GATE_BUDGET_S)
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--model', default=MODEL)
    args = parser.parse_args()
    schedule = list(plan(json.load(sys.stdin), args.seed, args.repeats))
    report = {'model': args.model, 'port': args.port, 'seed': args.seed, 'budget_s': args.budget,
              'options': OPTIONS, 'repeats': args.repeats,
              'order': [(r, c['id'], modes) for r, c, modes in schedule]}
    if args.live:
        health = _local_json(args.port, '/health', 5)
        if not health.get('model_ready') or health.get('loaded_model') != args.model:
            parser.error('The requested model is not loaded locally')
        def run(case, mode):
            return trial(case, mode, LocalGate(args.port, args.model, args.budget), args.budget)
        warmup = {'id': 'warmup', 'batch': [{'n': 1, 'text': '你好，请解释一下什么是太阳。'}],
                  'delivery': {'state': 'idle'}, 'expected': {'route': 'main'}}
        report['warmup'] = [run(warmup, m) for m in MODES]
        records = []
        for repeat, case, modes in schedule:
            for mode in modes:
                row = run(case, mode)
                records.append(dict(row, repeat=repeat))
                print(case['id'], mode, row['ms'], row['correct'], len(row['calls']),
                      row.get('failure', ''), row.get('actual', {}).get('route'), row['mismatches'],
                      file=sys.stderr, flush=True)
        report['summary'] = {m: summarize([r for r in records if r['mode'] == m]) for m in MODES}
        report['paired'] = paired_summary(records)
        report['trials'] = records
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
