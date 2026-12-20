"""Loss-tolerant engineering data. Never route business records through this module.

The producer counts every observation before queue admission. One writer per
active space owns all files. A full queue drops detail, never blocks a turn.
"""
from __future__ import annotations

import atexit
import heapq
import json
import logging
import math
import os
import random
import re
import sys
import threading
from bisect import bisect_left
from collections import Counter, deque
from datetime import date
from pathlib import Path
from time import time

from .data_space import context_for

_LOG = logging.getLogger(__name__)
_MIB = 1024 * 1024
_FILE_BYTES = 2 * _MIB
_ROW_BYTES = 128 * 1024
_WINDOW_COUNT = 24
_QUEUE_SIZE = 128
_PRIOR_BYTES = 128 * _MIB
_PRIOR_RUNS = 16
_POLICY = 'minute-v1'
_STREAMS = frozenset({
    'voice_jev_diagnostics', 'voice_turn_diagnostics', 'text_jev_diagnostics',
    'audio_clock', 'voice_latency', 'voice_diagnostics', 'model_calls', 'decision_calls',
    'activity_timings', 'write_timings', 'memory_phase_timings', 'recall_traces', 'tool_timings',
    'review_cycles',
})
# Only these files are owned by diagnostics. Never recursively remove a directory.
_OWNED = {f'{name}{suffix}.jsonl' for name in _STREAMS | {'summary', 'errors', 'step_inputs'}
          for suffix in ('', '.previous')}
_WINDOW = re.compile(r'window-[0-9]{1,12}\.jsonl')
_BOUNDS_MS = (10, 50, 100, 250, 500, 1000, 2000, 5000, 10000, 30000)
_TIMES = ('total_ms', 'elapsed_ms', 'server_ms', 'first_text_ms', 'body_ready_ms',
          'connect_ms', 'headers_ms', 'local_queue_ms', 'backend_ms', 'visual_delivery_ms',
          'max_ms', 'unresponsive_ms', 'audio_end_received_to_text_sent_ms',
          'detected_to_text_sent_ms', 'asr_return_to_text_sent_ms', 'entry_total_ms',
          'main_process_ms', 'main_cognition_ms', 'reply_ready_ms', 'complete_ms',
          'audio_end_received_to_display_ack_upper_ms', 'audio_end_received_to_result_ready_ms',
          'text_send_to_display_ack_upper_ms', 'browser_render_ms', 'received_to_reaction_ms',
          'synthesis_first_packet_ms', 'first_audio_ms', 'text_to_main_ms')
_TOKENS = ('prompt_tokens', 'cache_hit_tokens', 'cache_miss_tokens', 'completion_tokens',
           'reasoning_tokens')
_ERRORS = {'error', 'failed', 'failure', 'timeout', 'timed_out', 'invalid', 'running_slow',
           'unavailable', 'cancelled', 'rejected', 'malformed', 'aborted', 'budget_exceeded'}
_EVENTS = {'audio_timeline_gap', 'audio_timeline_error', 'event_loop_lag',
           'event_loop_blocked_stack', 'recovery_audio_missing', 'recovery_rate_limited'}


def _mode():
    value = os.environ.get('JSHI_DIAGNOSTICS', 'full').strip().lower()
    return 'off' if value in ('off', 'no', 'false', '0') else value


def _location(path, space):
    if space is None:
        return path
    if path.parent not in (space.root, space.root / 'diagnostics', space.root / 'diagnostics' / space.run_id):
        if path.parent.resolve() not in (space.root, space.root / 'diagnostics'):
            raise ValueError('Diagnostic path outside the current data space')
    return space.root / 'diagnostics' / space.run_id / path.name


def diagnostic_path(path):
    """Resolve the active run's detail file. Standalone components keep their own path."""
    path = Path(path)
    return _location(path, context_for(path))


def _checked(space, path):
    if space is not None:
        space.assert_writable(path)
        if path.resolve() != path:
            raise ValueError('Linked diagnostic path')
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError('Unsafe diagnostic file')
    return path


def _line(row):
    return (json.dumps(row, ensure_ascii=False, allow_nan=False, default=str,
                       separators=(',', ':')) + '\n').encode('utf-8')


def _append(space, path, line, *, limit=None, rotate=True):
    limit = _FILE_BYTES if limit is None else limit
    if len(line) > limit:
        return False
    _checked(space, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size + len(line) > limit:
        if not rotate:
            return False
        previous = _checked(space, path.with_suffix('.previous.jsonl'))
        path.replace(previous)
    with _checked(space, path).open('ab') as out:
        out.write(line)
    return True


def _read_manifest(root, path):
    try:
        if not path.is_file() or path.resolve() != root.resolve() / path.relative_to(root) or path.stat().st_nlink != 1:
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _runs(root):
    directory = root / 'diagnostics'
    if directory.is_symlink() or not directory.is_dir():
        return []
    marker = root / 'space_manifest.json'
    managed = marker.exists() or marker.is_symlink()
    space = _read_manifest(root, marker) if managed else {}
    result = []
    for folder in directory.iterdir():
        if not re.fullmatch('[0-9a-f]{32}', folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        # An explicitly selected offline replay fixture can omit the profile manifest.
        # In a managed profile only read and reclaim runs with verified ownership.
        if managed:
            run = _read_manifest(root, root / 'runs' / folder.name / 'run_manifest.json')
            if (not space.get('space_id') or run.get('space_id') != space['space_id']
                    or run.get('run_id') != folder.name or run.get('run_purpose') != space.get('run_purpose')):
                continue
            stamp = str(run.get('started_at') or '')
        else:
            stamp = folder.stat().st_mtime_ns
        result.append((stamp, folder))
    return [p for _, p in sorted(result)]


def _prune(space):
    """Reserve a separate budget for earlier runs. Never follow links or touch old root logs."""
    manifest = _read_manifest(space.root, space.root / 'space_manifest.json')
    if manifest.get('space_id') != space.space_id or manifest.get('run_purpose') != space.run_purpose:
        return
    remaining = _PRIOR_BYTES
    previous = [d for d in _runs(space.root) if d.name != space.run_id]
    for i, directory in enumerate(reversed(previous)):
        files = [p for p in directory.iterdir() if p.name in _OWNED or _WINDOW.fullmatch(p.name)]
        size = sum(_checked(space, p).stat().st_size for p in files)
        if i < _PRIOR_RUNS and size <= remaining:
            remaining -= size
            continue
        for p in files:
            _checked(space, p).unlink()
        if not any(directory.iterdir()):
            directory.rmdir()


def _selected_minute(space_id, hour):
    # One independent choice per UTC hour, shared across streams and restarts.
    return hour * 60 + random.Random(f'{_POLICY}:{space_id}:{hour}').randrange(60)


def _process_usage():
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
    except (ImportError, OSError):
        return {}
    result = {'user_cpu_s': usage.ru_utime, 'system_cpu_s': usage.ru_stime}
    if sys.platform in ('darwin', 'linux'):
        result['peak_rss_bytes'] = usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
    return result


def _snapshot(row):
    """Bound containers and text before serializing. Do not retain a large caller-owned object."""
    remaining = _ROW_BYTES
    items = 4096

    def copy(value, depth=0):
        nonlocal remaining, items
        items -= 1
        if depth > 16 or items < 0:
            raise OverflowError
        if isinstance(value, dict):
            return {copy(k, depth+1): copy(v, depth+1) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [copy(v, depth+1) for v in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, (date, Path)):
            value = str(value)
        if not isinstance(value, str):
            raise OverflowError
        remaining -= len(value)
        if remaining < 0:
            raise OverflowError
        return value

    try:
        return copy(row)
    except OverflowError:
        return None


def _observe(stats, row):
    """Keep group names closed. No queries, model labels, user strings or raw IDs in statistics."""
    counts = stats['counts']
    counts['received'] += 1
    status = row.get('status') if isinstance(row.get('status'), str) else None
    event = row.get('event_type') if isinstance(row.get('event_type'), str) else None
    error = status if status in _ERRORS else event if event in _EVENTS else None
    if row.get('timed_out'):
        error = 'timeout'
    if not error and (row.get('error_type') or row.get('error') or row.get('model_error')
                      or row.get('failure_kind') or row.get('ok') is False):
        error = 'error'
    if error:
        counts['exceptions'] += 1
        counts[error] += 1
    elif status in ('ok', 'success', 'succeeded'):
        counts['success'] += 1
    elif status == 'started' or row.get('kind') == 'request':
        counts['started'] += 1
    else:
        counts['other'] += 1
    for key in _TOKENS:
        n = row.get(key)
        if type(n) is int and n >= 0:
            counts[key] += n
    end = row.get('end_to_end')
    for name in _TIMES:
        ms = row.get(name)
        if ms is None and isinstance(end, dict):
            ms = end.get(name)
        if type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0:
            continue
        hist = stats['durations_ms'].setdefault(name, [0] * (len(_BOUNDS_MS) + 1))
        hist[bisect_left(_BOUNDS_MS, ms)] += 1
    return error


class _Writer:
    def __init__(self, space):
        self.space = space
        self.directory = space.root / 'diagnostics' / space.run_id
        self.condition = threading.Condition()
        self.pending = deque()
        self.stopping = False
        self.stats = {}
        self.error_limit = {}
        self.hour = None
        self.sequence = 0
        self.failed = 0
        self.thread = threading.Thread(target=self._run, name='jshi-diagnostics', daemon=True)
        self.thread.start()

    def _metadata(self):
        s = self.space
        return dict(space_id=s.space_id, run_id=s.run_id, run_purpose=s.run_purpose,
                    code_version=s.code_version, config_version=s.config_version, policy=_POLICY)

    def submit(self, stream, row, subject_id, mode):
        with self.condition:
            stamp = int(time() * 1000)
            minute = stamp // 60000
            if self.stopping:
                return False
            key = minute, stream
            stats = self.stats.setdefault(key, {'counts': Counter(), 'durations_ms': {}})
            error = _observe(stats, row)
            counts = stats['counts']
            if mode == 'summary' or stream == 'tool_timings':
                counts['summary_only'] += 1
                return True
            if len(self.pending) >= _QUEUE_SIZE:
                counts['queue_dropped'] += 1
                return False
            detail = _snapshot(row)
            if detail is not None and subject_id:
                detail['subject_id'] = subject_id
            self.sequence += 1
            self.pending.append((self.sequence, stamp, stream, detail, error, counts))
            self.condition.notify()
            return True

    def _save(self, seq, stamp, stream, detail, error, counts):
        minute = stamp // 60000
        hour = minute // 60
        if hour != self.hour:
            self.hour = hour
            self.error_limit.clear()
            self.selected = _selected_minute(self.space.space_id, hour)
        if detail is None:
            counts['oversized_or_unsupported'] += 1
            return
        meta = dict(self._metadata(), stream=stream, sequence=seq, recorded_at_ms=stamp)
        detail['_diagnostic'] = meta
        line = _line(detail)
        if len(line) > _ROW_BYTES:
            counts['oversized_or_unsupported'] += 1
            return
        if _append(self.space, self.directory / f'{stream}.jsonl', line):
            counts['recent'] += 1
            counts['recent_bytes'] += len(line)
        if minute == self.selected:
            window = self.directory / f'window-{minute}.jsonl'
            if not window.exists():
                windows = sorted((p for p in self.directory.iterdir() if _WINDOW.fullmatch(p.name)),
                                 key=lambda p: int(p.stem[7:]))
                for old in windows[:max(0, len(windows) + 1 - _WINDOW_COUNT)]:
                    _checked(self.space, old).unlink()
            if _append(self.space, window, line, rotate=False):
                counts['window_saved'] += 1
                counts['window_bytes'] += len(line)
            else:
                counts['window_overflow'] += 1
        if error:
            # Do not key on error messages (sensitive, unbounded cardinality).
            kind = detail.get('error_type')
            key = (stream, error, kind if isinstance(kind, str) and len(kind) < 80 else '')
            prior, n = self.error_limit.get(key, (None, 0))
            if prior == minute or n >= 5 or (not n and len(self.error_limit) >= 128):
                counts['error_suppressed'] += 1
            elif _append(self.space, self.directory / 'errors.jsonl', line):
                self.error_limit[key] = minute, n+1
                counts['error_saved'] += 1
                counts['error_bytes'] += len(line)

    def _failure(self):
        self.failed += 1
        if self.failed == 1:
            _LOG.warning('Diagnostic write failed. Further failures will be counted.')

    def _summarize(self, batches):
        if not batches:
            return
        usage = _process_usage()
        for (minute, stream), stats in batches.items():
            try:
                row = {**self._metadata(), 'stream': stream, 'minute_utc': minute,
                       'selected_minute_utc': _selected_minute(self.space.space_id, minute // 60),
                       'bounds_ms': _BOUNDS_MS, 'process': usage,
                       'run_write_failures': self.failed, **stats}
                _append(self.space, self.directory / 'summary.jsonl', _line(row))
            except Exception:
                self._failure()

    def _run(self):
        try:
            _prune(self.space)
        except Exception:
            self._failure()
        while True:
            with self.condition:
                if not self.pending and not self.stopping:
                    self.condition.wait(timeout=5)
                item = self.pending.popleft() if self.pending else None
                barrier = isinstance(item, list)
                done = self.stopping and item is None
                if barrier:
                    batches = item[1]
                elif done:
                    batches, self.stats = self.stats, {}
                else:
                    minute = int(time() // 60) if item is None else item[1] // 60000
                    batches = {k: self.stats.pop(k) for k in tuple(self.stats) if k[0] < minute}
            self._summarize(batches)
            if done:
                return
            if barrier:
                item[0].set()
            elif item is not None:
                try:
                    self._save(*item)
                except Exception:
                    item[-1]['write_failed'] += 1
                    self._failure()

    def flush(self, close):
        with self.condition:
            if close:
                self.stopping = True
            if not self.stopping:
                barrier = threading.Event()
                self.pending.append([barrier, self.stats])
                self.stats = {}
            else:
                barrier = None
            self.condition.notify()
        if barrier is not None:
            barrier.wait()
        else:
            self.thread.join()


_writers = {}
_guard = threading.Lock()
_legacy_lock = threading.Lock()


def append_diagnostic(path, row, *, subject_id='', stream=None):
    """Return whether accepted. Diagnostics must never interrupt application work."""
    try:
        mode = _mode()
        if mode == 'off':
            return False
        path = Path(path)
        stream = stream or path.stem
        if stream not in _STREAMS or path.name != stream + '.jsonl':
            raise ValueError('Unknown diagnostic stream')
        space = context_for(path)
        if space is None:
            root = path.parent.parent if path.parent.name == 'diagnostics' else path.parent
            if (mode == 'summary' or stream == 'tool_timings' or
                    (root / 'space_manifest.json').exists() or
                    (root.parent.name == 'diagnostics' and (root.parent.parent / 'space_manifest.json').exists())):
                return False
            # Components used without a run (including old tests) retain their old file layout.
            if subject_id:
                row = dict(row, subject_id=subject_id)
            limit = (10 if path.stem == 'voice_latency' else 20) * _MIB
            with _legacy_lock:
                return _append(None, path, _line(row), limit=limit)
        _location(path, space)
        with _guard:
            if getattr(space, '_diagnostics_closed', False):
                return False
            writer = _writers.get(space.run_id)
            if writer is None:
                writer = _writers[space.run_id] = _Writer(space)
        return writer.submit(stream, row, subject_id or row.get('subject_id') or space.subject_id, mode)
    except Exception:
        _LOG.warning('Diagnostic record rejected.')
        return False


def flush_diagnostics(path=None, *, close=False):
    """Wait for queued rows and write outstanding statistics before the lease ends."""
    target = context_for(path) if path is not None and close else None
    with _guard:
        if target is not None:
            target._diagnostics_closed = True
        writers = [w for w in _writers.values() if path is None or
                   Path(path).resolve().is_relative_to(w.space.root)]
    for writer in writers:
        writer.flush(close)
        if close:
            with _guard:
                _writers.pop(writer.space.run_id, None)


atexit.register(flush_diagnostics, close=True)


def _read(path, root, *, subject_id, stream=None, space=None):
    """Do not follow links into another space, even when browsing an old file."""
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
            return
        if path.resolve() != root.resolve() / path.relative_to(root):
            return
        with path.open('rb') as source:
            for line in source:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict):
                    continue
                if subject_id and row.get('subject_id', subject_id) != subject_id:
                    continue
                metadata = row.get('_diagnostic', {})
                if not isinstance(metadata, dict):
                    continue
                if space is not None and metadata.get('space_id', space.space_id) != space.space_id:
                    continue
                if stream is not None and metadata.get('stream') != stream:
                    continue
                yield row
    except (OSError, ValueError):
        return


def iter_diagnostics(path, *, subject_id='', include_samples=False):
    """Legacy and run-local detail, oldest first. A sample and its hot copy count once."""
    path = Path(path)
    root = path.parent.parent if path.parent.name == 'diagnostics' else path.parent
    space = context_for(root)
    if space is not None:
        flush_diagnostics(root)
    options = dict(root=root, subject_id=subject_id, space=space)
    marker = root / 'space_manifest.json'
    manifest = _read_manifest(root, marker)
    if not manifest.get('source_space_id'):
        for old in (path.with_suffix('.jsonl.1'), path.with_suffix('.previous.jsonl'), path):
            yield from _read(old, **options)
    for directory in _runs(root):
        hot = directory / path.name
        readers = [_read(hot.with_suffix('.previous.jsonl'), **options), _read(hot, **options)]
        if not include_samples or path.stem not in _STREAMS:
            for reader in readers:
                yield from reader
            continue
        for extra in directory.iterdir():
            if _WINDOW.fullmatch(extra.name) or extra.name in ('errors.jsonl', 'errors.previous.jsonl'):
                readers.append(_read(extra, stream=path.stem, **options))

        def number(row):
            value = row.get('_diagnostic', {}).get('sequence')
            return value if type(value) is int else 0

        previous = None
        for row in heapq.merge(*readers, key=number):
            seq = number(row)
            if not seq or seq != previous:
                yield row
            previous = seq


def iter_event_details(root, event_type, connection=None):
    """Legacy full history events followed by deduplicated, explicitly retained detail.

    The caller owns the read-only connection. A modern history receipt never
    substitutes for a missing payload. Keep the original observation time.
    """
    if event_type not in ('voice_jev_diagnostics', 'voice_turn_diagnostics', 'text_jev_diagnostics'):
        raise ValueError('Unsupported diagnostic event')
    if connection is not None:
        columns = {row[1] for row in connection.execute('PRAGMA table_info(histories)')}
        if {'content', 'event_type'} <= columns:
            at = 'created_at' if 'created_at' in columns else 'NULL'
            order = 'sequence' if 'sequence' in columns else 'rowid'
            for text, moment in connection.execute(
                    f'SELECT content, {at} FROM histories WHERE event_type=? ORDER BY {order}', (event_type,)):
                try:
                    row = json.loads(text)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict) or row.get('receipt_version'):
                    continue
                if moment:
                    row.setdefault('observed_at', moment)
                yield row
    path = Path(root) / 'diagnostics' / (event_type + '.jsonl')
    for row in iter_diagnostics(path, include_samples=True):
        if not row.get('receipt_version'):
            yield row


def _summary_rows(path, unknown):
    """Read only completed, bounded JSONL fragments. Never return arbitrary field names."""
    try:
        with _checked(None, path).open('rb') as handle:
            while line := handle.readline(_ROW_BYTES + 1):
                if len(line) > _ROW_BYTES or not line.endswith(b'\n'):
                    while line and not line.endswith(b'\n'):
                        line = handle.readline(_ROW_BYTES + 1)
                    unknown['truncated_or_oversized_rows'] += 1
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError
                    yield item
                except (ValueError, RecursionError):
                    unknown['malformed_rows'] += 1
    except (OSError, ValueError):
        unknown['unreadable_files'] += 1


_COUNT_NAMES = _EVENTS | _ERRORS | set(_TOKENS) | {
    'received', 'started', 'success', 'exceptions', 'other', 'summary_only', 'queue_dropped',
    'oversized_or_unsupported', 'recent', 'recent_bytes', 'window_saved', 'window_bytes',
    'window_overflow', 'error_suppressed', 'error_saved', 'error_bytes', 'write_failed',
}


def _add_summary(streams, row):
    stream = row.get('stream')
    counts = row.get('counts')
    durations = row.get('durations_ms')
    if (not isinstance(stream, str) or stream not in _STREAMS or not isinstance(counts, dict)
            or 'received' not in counts or not isinstance(durations, dict)
            or type(row.get('minute_utc')) is not int or row.get('bounds_ms') != list(_BOUNDS_MS)
            or any(k not in _COUNT_NAMES or type(n) is not int or n < 0 for k, n in counts.items())
            or any(k not in _TIMES or not isinstance(data, list) or len(data) != len(_BOUNDS_MS) + 1
                   or any(type(n) is not int or n < 0 for n in data) for k, data in durations.items())):
        return False
    result = streams.setdefault(stream, {'counts': Counter(), 'durations_ms': {}})
    result['counts'].update(counts)
    for metric, data in durations.items():
        merged = result['durations_ms'].setdefault(metric, [0] * len(data))
        for i, count in enumerate(data):
            merged[i] += count
    return True


def summarize_runs(root):
    """Read-only audit. Do not flush workers, read payload logs, or infer lost history."""
    from .data_space import PURPOSES

    root = Path(root).resolve()
    unknown, excluded = Counter(), Counter()
    result = {'scope': 'retained_summary_only', 'lifetime': False, 'groups': [],
              'coverage': '仅汇总已落盘且保留的分钟统计。轮换、未刷新、缺失和损坏区间均不补算。',
              'unknown': unknown, 'excluded': excluded}
    manifest = _read_manifest(root, root / 'space_manifest.json')
    space_id, purpose = manifest.get('space_id'), manifest.get('run_purpose')
    if not isinstance(space_id, str) or not space_id or purpose not in PURPOSES:
        unknown['unverified_space'] += 1
        return result
    directory = root / 'diagnostics'
    if directory.is_symlink():
        unknown['unsafe_directory'] += 1
        return result
    if not directory.is_dir():
        return result
    group = dict(space_id=space_id, run_purpose=purpose, runs=0, fragments=0,
                 bounds_ms=list(_BOUNDS_MS), streams={}, peak_rss_bytes=None)
    for folder in directory.iterdir():
        if folder.is_symlink() or not folder.is_dir() or not re.fullmatch('[0-9a-f]{32}', folder.name):
            unknown['unscoped_entries'] += 1
            continue
        run = _read_manifest(root, root / 'runs' / folder.name / 'run_manifest.json')
        if (run.get('run_id') != folder.name or not run.get('space_id')
                or run.get('run_purpose') not in PURPOSES):
            unknown['unverified_runs'] += 1
            continue
        if run['space_id'] != space_id or run['run_purpose'] != purpose:
            inherited = run['space_id'] == manifest.get('source_space_id')
            excluded['inherited_runs' if inherited else 'foreign_runs'] += 1
            continue
        before = group['fragments']
        for name in ('summary.previous.jsonl', 'summary.jsonl'):
            path = folder / name
            if not path.exists() and not path.is_symlink():
                continue
            for row in _summary_rows(path, unknown):
                if any(not row.get(k) for k in ('space_id', 'run_id', 'run_purpose')):
                    unknown['unverified_rows'] += 1
                    continue
                if any(row[k] != run[k] for k in ('space_id', 'run_id', 'run_purpose')):
                    excluded['mismatched_rows'] += 1
                    continue
                if row.get('policy') != _POLICY:
                    unknown['unsupported_policy_rows'] += 1
                    continue
                if not _add_summary(group['streams'], row):
                    unknown['invalid_statistics_rows'] += 1
                    continue
                group['fragments'] += 1
                minute = row['minute_utc']
                group['first_minute_utc'] = min(minute, group.get('first_minute_utc', minute))
                group['last_minute_utc'] = max(minute, group.get('last_minute_utc', minute))
                process = row.get('process')
                rss = process.get('peak_rss_bytes') if isinstance(process, dict) else None
                if type(rss) is int and rss >= 0:
                    group['peak_rss_bytes'] = max(group['peak_rss_bytes'] or 0, rss)
        if group['fragments'] > before:
            group['runs'] += 1
        else:
            unknown['runs_without_usable_summaries'] += 1
    if group['runs']:
        result['groups'].append(group)
    return result
