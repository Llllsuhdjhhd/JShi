"""Local-only paired JEV benchmark checks. No model server required."""
import json

import pytest

from tests.test_jev_split_modes import entry, preparation
from tools import benchmark_jev_modes as bench


def case(key='a'):
    return {'id': key, 'batch': [{'n': 1, 'who': 'P1', 'text': '请解释一下'}],
            'delivery': {'state': 'completed'},
            'expected': {'route': 'main', 'recall': False}}


def test_counterbalanced_same_pairs_reverse_on_repeat():
    cases = [case(i) for i in range(6)]
    plan = list(bench.plan(cases, seed=57, repeats=2))
    assert plan == list(bench.plan(cases, seed=57, repeats=2))
    first = {(r, c['id']): order[0] for r, c, order in plan}
    assert len(first) == 12
    assert sum(first[0, i] == 'split' for i in range(6)) == 3
    assert all(first[0, i] != first[1, i] for i in range(6))
    with pytest.raises(ValueError):
        list(bench.plan([case(), case()], seed=57, repeats=1))


def test_benchmark_compares_decisions_without_logging_input_or_output(monkeypatch):
    bodies = []

    def local(port, path, timeout, data):
        bodies.append(data)
        key = 'front' if len(bodies) == 1 else 'preparation'
        decision = dict(entry(), **{key: preparation()})
        return {'choices': [{'message': {'content': json.dumps(decision)}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 180, 'completion_tokens': 66}}

    monkeypatch.setattr(bench, '_local_json', local)
    raw = case()
    records = [bench.trial(raw, mode, bench.LocalGate(1, bench.MODEL, 8), 8) for mode in bench.MODES]
    assert raw == case()
    assert len(bodies) == 2
    for body in bodies:
        assert all(body[k] == v for k, v in bench.OPTIONS.items())
    assert all(len(r['calls']) == 1 and r['correct'] for r in records)
    assert bench.summarize(records)['completion_tokens'] == 132
    report = json.dumps(records, ensure_ascii=False)
    assert '请解释一下' not in report and '需要展开理解' not in report


def test_model_failure_is_not_a_correct_background_decision(monkeypatch):
    def unavailable(*args):
        raise TimeoutError('do not log me')

    monkeypatch.setattr(bench, '_local_json', unavailable)
    row = dict(case(), expected={'route': 'background'})
    record = bench.trial(row, 'split', bench.LocalGate(1, bench.MODEL, 8), 8)
    assert record['error'] and not record['correct']
    assert len(record['calls']) >= 1
    assert 'do not log me' not in json.dumps(record)
    assert bench.summarize([record])['route_correct'] == 0


def test_paired_latency_excludes_error_shortcuts_but_keeps_misses_in_scores():
    records = [
        dict(id='a', repeat=0, mode='combined', ms=200, error=False, correct=True),
        dict(id='b', repeat=0, mode='split', ms=140, error=False, correct=True),
        dict(id='a', repeat=0, mode='split', ms=400, error=False, correct=False),
        dict(id='b', repeat=0, mode='combined', ms=2, error=True, correct=False),
    ]
    result = bench.paired_summary(records)
    assert result['correct'] == {'combined_only': 1, 'split_only': 1}
    assert result['error_free_correct'] == {'combined': 1, 'split': 0}
    assert result['median_split_minus_combined_ms'] == 200
    assert result['combined_faster'] == result['error_free_pairs'] == 1
    with pytest.raises(ValueError):
        bench.paired_summary(records[:-1])
