"""Isolated clocks and files, no live subject or model required."""
import json
import threading

import pytest

from jshi.core import diagnostics as d
from jshi.core.data_space import prepare_space
from jshi.evaluation.inprocess import InProcessEvaluationSystem
from jshi.evaluation.port import EvaluationEvent
from jshi.memory.traces import JsonlRecallTraceStore, RecallTrace
from jshi.voice.diagnostics import diagnostic_log


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


@pytest.fixture
def space(tmp_path, monkeypatch):
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'full')
    with prepare_space(tmp_path / 'profile', run_purpose='test', subject_id='s') as current:
        yield current
    assert current.run_id not in d._writers


def test_boundaries_and_metadata(space, monkeypatch):
    path = space.root / 'recall_traces.jsonl'
    directory = space.root / 'diagnostics' / space.run_id
    monkeypatch.setattr(d, 'time', lambda: 600.01)
    monkeypatch.setattr(d, '_selected_minute', lambda *args: 10)
    store = JsonlRecallTraceStore(path)
    store.append(RecallTrace('s', 'activity', 'private', run_id='recall', elapsed_ms=250))
    path2 = space.root / 'diagnostics' / 'voice_jev_diagnostics.jsonl'
    d.append_diagnostic(path2, {'purpose': 'jev', 'content': 'secret'}, subject_id='s')
    monkeypatch.setattr(d, 'time', lambda: 660)
    d.append_diagnostic(path2, {'purpose': 'other'}, subject_id='s')
    d.flush_diagnostics(space.root)
    assert not path.exists() and not path2.exists()
    assert d.diagnostic_path(path) == directory / path.name
    assert d.diagnostic_path(path2) == directory / path2.name
    window = rows(directory / 'window-10.jsonl')
    assert [r['_diagnostic']['stream'] for r in window] == ['recall_traces', 'voice_jev_diagnostics']
    assert window[0]['run_id'] == 'recall'
    assert window[0]['_diagnostic']['run_id'] == space.run_id
    assert window[0]['_diagnostic']['space_id'] == space.space_id
    assert window[0]['_diagnostic']['run_purpose'] == 'test'
    assert [r['purpose'] for r in d.iter_diagnostics(path2, include_samples=True)] == ['jev', 'other']
    assert not list(d.iter_diagnostics(path2, subject_id='someone'))
    records = rows(directory / 'summary.jsonl')
    assert 'private' not in str(records) and 'secret' not in str(records)
    summary = next(r for r in records if r['stream'] == 'recall_traces')
    assert sum(summary['durations_ms']['elapsed_ms']) == 1
    assert summary['durations_ms']['elapsed_ms'][summary['bounds_ms'].index(250)] == 1


def test_summary_and_disabled_do_not_serialize_content(space, monkeypatch):
    path = space.root / 'model_calls.jsonl'
    monkeypatch.setattr(d, '_snapshot', lambda *_: pytest.fail('should not inspect body'))
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'off')
    assert not d.append_diagnostic(path, {'body': 'first'})
    assert not d.diagnostic_path(path).parent.exists()
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'summary')
    assert d.append_diagnostic(path, {'body': 'private', 'status': 'error', 'total_ms': 10,
                                      'prompt_tokens': 40, 'completion_tokens': 8})
    d.flush_diagnostics(path)
    summary, = rows(d.diagnostic_path(path).parent / 'summary.jsonl')
    assert 'private' not in str(summary)
    assert not d.diagnostic_path(path).exists()
    assert summary['counts'] == {'received': 1, 'exceptions': 1, 'error': 1, 'summary_only': 1,
                                 'prompt_tokens': 40, 'completion_tokens': 8}
    assert sum(summary['durations_ms']['total_ms']) == 1


def test_duplicate_errors_and_overflow_keep_complete_statistics(space, monkeypatch):
    path = space.root / 'model_calls.jsonl'
    target = d.diagnostic_path(path)
    monkeypatch.setattr(d, '_selected_minute', lambda *args: 10)
    for minute in range(6):
        monkeypatch.setattr(d, 'time', lambda: 60 * minute)
        for seq in range(2):
            assert d.append_diagnostic(path, {'status': 'error', 'error_type': 'timeout', 'n': seq})
    assert d.append_diagnostic(path, {'status': 'error', 'error_type': 'invalid'})
    assert d.append_diagnostic(path, {'body': 'x' * (d._ROW_BYTES + 1)})
    d.flush_diagnostics(space.root)
    errors = rows(target.parent / 'errors.jsonl')
    assert len(errors) == 6
    assert len(list(d.iter_diagnostics(path, include_samples=True))) == 13
    totals = [r['counts'] for r in rows(target.parent / 'summary.jsonl')]
    assert sum(c['received'] for c in totals) == 14
    assert sum(c.get('error_suppressed', 0) for c in totals) == 7
    assert sum(c.get('oversized_or_unsupported', 0) for c in totals) == 1


def test_queue_pressure_and_write_failure_do_not_hide_observations(space, monkeypatch):
    path = space.root / 'voice_latency.jsonl'
    started, release = threading.Event(), threading.Event()
    original = d._append

    def stall(current, target, *args, **kwargs):
        if target.name == path.name:
            started.set()
            assert release.wait(5)
            raise OSError('disk full')
        return original(current, target, *args, **kwargs)

    monkeypatch.setattr(d, '_QUEUE_SIZE', 1)
    monkeypatch.setattr(d, '_append', stall)
    try:
        assert d.append_diagnostic(path, {'total_ms': 10})
        assert started.wait(2)
        assert d.append_diagnostic(path, {'total_ms': 20})
        assert not d.append_diagnostic(path, {'total_ms': 30})
    finally:
        release.set()
    d.flush_diagnostics(space.root)
    summary, = rows(d.diagnostic_path(path).parent / 'summary.jsonl')
    assert summary['counts']['received'] == 3
    assert summary['counts']['queue_dropped'] == 1
    assert summary['counts']['write_failed'] == 2
    assert sum(summary['durations_ms']['total_ms']) == 3


def test_hot_rotation_and_prior_quota_protect_business_files(space, monkeypatch):
    monkeypatch.setattr(d, '_FILE_BYTES', 1400)
    monkeypatch.setattr(d, '_PRIOR_RUNS', 0)
    monkeypatch.setattr(d, '_selected_minute', lambda *args: 1)
    monkeypatch.setattr(d, 'time', lambda: 60)
    path = space.root / 'activity_timings.jsonl'
    prior = space.root / 'diagnostics' / ('f' * 32)
    prior.mkdir(parents=True)
    run_manifest = space.root / 'runs' / prior.name / 'run_manifest.json'
    run_manifest.parent.mkdir()
    run_manifest.write_text(json.dumps({'space_id': space.space_id, 'run_id': prior.name,
                                        'run_purpose': 'test'}))
    (prior / path.name).write_text('{}\n')
    business = prior / 'tool_work.jsonl'
    business.write_text('must stay')
    for index in range(8):
        assert d.append_diagnostic(path, {'index': index, 'value': 'a' * 400})
    d.flush_diagnostics(path)
    assert not (prior / path.name).exists()
    assert business.read_text() == 'must stay'
    target = d.diagnostic_path(path)
    assert target.with_suffix('.previous.jsonl').exists()
    assert all(p.stat().st_size <= 1400 for p in target.parent.glob('*.jsonl'))
    selected = [r['index'] for r in d.iter_diagnostics(path, include_samples=True)]
    assert selected[0] == 0 and selected[-1] == 7 and selected == sorted(set(selected))
    summary, = rows(target.parent / 'summary.jsonl')
    assert summary['counts']['window_overflow'] > 0


def test_late_writes_and_symlink_redirection_are_rejected(space, tmp_path):
    path = space.root / 'model_calls.jsonl'
    log = diagnostic_log(path)
    old = d.diagnostic_path(path)
    assert log.write({'status': 'ok'})
    log.flush()
    outside = tmp_path / 'outside'
    outside.write_text('{"secret":true}\n')
    old.unlink()
    old.symlink_to(outside)
    log.write({'status': 'error'})
    log.flush()
    assert outside.read_text() == '{"secret":true}\n'
    assert list(d.iter_diagnostics(path)) == []
    old.unlink()
    space.close()
    assert not log.write({'status': 'ok'})
    assert not d.append_diagnostic(path, {})
    with prepare_space(space.root, run_purpose='test'):
        assert not log.write({'status': 'ok'})


def test_old_prompt_rows_and_malformed_lines(tmp_path):
    path = tmp_path / 'step_inputs.jsonl'
    path.write_text('{"kind":"prompt"}\nBAD\n{"subject_id":"s"}\n{"subject_id":"other"}\n')
    assert list(d.iter_diagnostics(path, subject_id='s')) == [{'kind':'prompt'}, {'subject_id':'s'}]


def test_evaluation_window_is_bounded():
    events = InProcessEvaluationSystem(capacity=2)
    for i in range(3):
        events.emit(EvaluationEvent(str(i), 's', 'a', 'reply_ready'))
    assert events.dropped == 1
    assert [e.event_id for e in events.collect('s')] == ['1', '2']


def test_tool_summary_never_copies_command_or_changes_business_count(space):
    from jshi.tool.contract import ToolResult
    from jshi.tool.metrics import ToolMetricsStore
    store = ToolMetricsStore(space.root / 'tool_metrics.json')
    store.record('private-command', ToolResult(time_ms=500))
    assert store.stats('private-command').runs == 1
    d.flush_diagnostics(space.root)
    directory = space.root / 'diagnostics' / space.run_id
    assert not (directory / 'tool_timings.jsonl').exists()
    summary, = rows(directory / 'summary.jsonl')
    assert 'private-command' not in str(summary)
    assert summary['stream'] == 'tool_timings' and summary['counts']['received'] == 1


def test_debug_inspector_limits_discovery_to_declared_test_spaces(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools/debug_inspector'))
    from build import collect_calls, collect_timings, test_roots
    root = tmp_path / 'experiment'
    with prepare_space(root, run_purpose='test') as active:
        assert d.append_diagnostic(root / 'model_calls.jsonl', {'total_ms': 8})
        folder = root / 'diagnostics' / active.run_id
        d.flush_diagnostics(root)
        (folder / 'step_inputs.jsonl').write_text('{"kind":"prompt","hash":"1","text":"system"}\n'
                                                  '{"kind":"call","system_hash":"1","purpose":"voice_jev"}\n')
        (root / 'model_calls.jsonl').write_text('{"total_ms":999}\n')  # unknown old data
    with prepare_space(tmp_path / 'trial', run_purpose='trial'):
        pass
    assert test_roots([tmp_path], 10) == [root]
    warnings = []
    assert [r['duration'] for r in collect_timings(root, 8, warnings)
            if r['group'] == '模型响应'] == [8]
    assert collect_calls(root, 8, warnings)[0]['system'] == 'system'
    assert not warnings
    manifest = json.loads(active.run_path.read_text())
    active.run_path.write_text(json.dumps({**manifest, 'run_purpose': 'trial'}))
    assert collect_timings(root, 8, warnings) == []
    assert warnings


def test_offline_tools_merge_legacy_rows_and_new_samples_without_receipts(space, monkeypatch, tmp_path):
    from contextlib import closing
    from pathlib import Path
    from types import SimpleNamespace
    import sqlite3
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    from review_vision_data import review
    from replay_jev_context import _report, _saved_material

    monkeypatch.setattr(d, 'time', lambda: 600)
    monkeypatch.setattr(d, '_selected_minute', lambda *_: 10)
    root = space.root
    database = root / 'subject.sqlite3'
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('CREATE TABLE histories(sequence INTEGER PRIMARY KEY, event_type, content, created_at)')
        for kind, payload in [
            ('voice_turn_diagnostics', {'activity_id': 'old', 'timing': {'voice': {'asr_lag_ms': 12}}}),
            ('voice_turn_diagnostics', {'activity_id': 'receipt', 'receipt_version': 1}),
            ('voice_jev_diagnostics', {'prompt_activity_id': 'receipt', 'receipt_version': 1}),
            ('voice_jev_diagnostics', {'prompt_activity_id': 'old', 'action': 'reply'}),
        ]:
            db.execute('INSERT INTO histories(event_type,content) VALUES(?,?)',
                       (kind, json.dumps(payload)))
    assert d.append_diagnostic(root / 'activity_timings.jsonl', {'total_ms': 15, 'status': 'failed'})
    assert d.append_diagnostic(root / 'diagnostics/voice_turn_diagnostics.jsonl',
                               {'activity_id': 'new', 'timing': {'voice': {'asr_lag_ms': 45}}})
    assert d.append_diagnostic(root / 'diagnostics/voice_jev_diagnostics.jsonl',
                               {'prompt_activity_id': 'new', 'action': 'reply'})
    d.flush_diagnostics(root)
    path = d.diagnostic_path(root / 'step_inputs.jsonl')
    path.write_text(json.dumps({'kind': 'call', 'purpose': 'voice_jev', 'activity_id': 'new',
        'at': '2026-10-24T04:30:00', 'user_text': json.dumps({'input': {'lines': [
            {'i': 1, 'p': 'unknown', 'text': '哈喽。', 'at': 1}]}})}) + '\n')
    result = review(root)
    assert [r['activity_id'] for r in result['voice_timings']] == ['new', 'old']
    assert result['latest_20_turns']['count'] == 1
    assert 'memory_phase_timings' in result['missing_material']
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        calls, diagnostics = _saved_material(root, db)
        assert len(calls) == 1 and set(diagnostics) == {'old', 'new'}
        output = tmp_path / 'result.json'
        _report(SimpleNamespace(source=root, output=output, live=False), db)
        result = json.loads(output.read_text())
        assert result['cases'][0]['historical']['action'] == 'reply'
        assert result['missing_material'] and result['offline_material'] is None


def test_replay_empty_fixture_explains_missing_records(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    from replay_jev_context import _report
    output = tmp_path / 'results.json'
    _report(SimpleNamespace(source=tmp_path, output=output, live=False), None)
    report = json.loads(output.read_text())
    assert not report['cases'] and not report['scene_cases']
    assert any('step_inputs' in warning for warning in report['missing_material'])


def test_audit_adds_only_retained_summary_fragments_and_never_reads_detail(space, monkeypatch):
    from pathlib import Path
    root = space.root
    path = root / 'model_calls.jsonl'
    assert d.append_diagnostic(path, {'total_ms': 500, 'text': 'private'})
    d.flush_diagnostics(path)
    folder = d.diagnostic_path(path).parent
    summary = folder / 'summary.jsonl'
    summary.rename(folder / 'summary.previous.jsonl')
    assert d.append_diagnostic(path, {'total_ms': 80, 'status': 'failed'})
    d.flush_diagnostics(path)
    row, = rows(summary)
    with summary.open('a') as out:
        out.write(json.dumps({**row, 'run_id': 'wrong'}) + '\n')
        out.write(json.dumps({**row, 'counts': {'received': 1, 'private': 2}}) + '\n')
        out.write('{"partial":')
    space.close()
    with prepare_space(root, run_purpose='test'):
        assert d.append_diagnostic(path, {'status': 'ok'})
    original = Path.open

    def guarded(path, mode='r', *args, **kwargs):
        assert path.name in {'summary.jsonl', 'summary.previous.jsonl', 'space_manifest.json', 'run_manifest.json'}
        assert mode in ('r', 'rb')
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded)
    result = d.summarize_runs(root)
    assert result['scope'] == 'retained_summary_only' and not result['lifetime']
    assert 'private' not in json.dumps(result)
    group, = result['groups']
    assert group['runs'] == 2 and group['fragments'] == 3
    assert group['space_id'] == space.space_id and group['run_purpose'] == 'test'
    metrics = group['streams']['model_calls']
    assert metrics['counts']['received'] == 3
    assert metrics['counts']['exceptions'] == 1
    assert sum(metrics['durations_ms']['total_ms']) == 2
    assert result['excluded']['mismatched_rows'] == 1
    assert result['unknown']['invalid_statistics_rows'] == 1
    assert result['unknown']['truncated_or_oversized_rows'] == 1


def test_audit_excludes_trial_inheritance_and_unknown_spaces(tmp_path):
    root = tmp_path / 'trial'
    assert d.summarize_runs(root)['unknown']['unverified_space'] == 1
    assert not root.exists()
    with prepare_space(root, run_purpose='trial') as trial:
        trial.manifest['source_space_id'] = 'parent'
        trial.save()
        assert d.append_diagnostic(root / 'activity_timings.jsonl', {'total_ms': 100})
        d.flush_diagnostics(root)
        foreign_id = 'f' * 32
        folder = root / 'diagnostics' / foreign_id
        folder.mkdir()
        manifest = root / 'runs' / foreign_id / 'run_manifest.json'
        manifest.parent.mkdir()
        manifest.write_text(json.dumps(dict(space_id='parent', run_id=foreign_id, run_purpose='live')))
        (folder / 'summary.jsonl').write_text('not part of the trial')
        (root / 'diagnostics' / ('e' * 32)).mkdir()
        result = d.summarize_runs(root)
        assert result['unknown'] == {'unverified_runs': 1}
        assert result['excluded'] == {'inherited_runs': 1}
        group, = result['groups']
        assert group['runs'] == 1 and group['run_purpose'] == 'trial'
