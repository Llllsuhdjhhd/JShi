"""Read-only aggregate review; never prints saved pictures or conversation text."""
import argparse
from collections import Counter, deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from jshi.core.diagnostics import iter_diagnostics, iter_event_details


@contextmanager
def _database(root, name, missing):
    path = root / name
    if (not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1
            or any(Path(str(path) + suffix).is_symlink() for suffix in ('-shm', '-wal'))):
        missing.append(name)
        yield None
        return
    # Without a WAL, immutable avoids creating sidecars in an offline snapshot.
    query = '?mode=ro&immutable=1'
    if Path(str(path) + '-wal').exists():
        if not Path(str(path) + '-shm').is_file():
            missing.append(name + '（WAL 副本不完整）')
            yield None
            return
        query = '?mode=ro'
    with closing(sqlite3.connect(path.as_uri() + query, uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def review(root):
    root = Path(root).resolve()
    missing = []
    snapshots, errors, calls = [], [], []
    with _database(root, 'vision/vision.sqlite3', missing) as db:
        if db is not None:
            snapshots = list(db.execute('select captured,completed,reason,model,described_at from snapshots order by completed desc limit 500'))
            errors = list(db.execute('select at,message from errors order by at desc limit 100'))
            calls = [r[0] for r in db.execute('select at from calls order by at desc limit 500')]
    with _database(root, 'subject.sqlite3', missing) as db:
        turns = deque(iter_event_details(root, 'voice_turn_diagnostics', db), maxlen=40)
    if not turns:
        missing.append('voice_turn_diagnostics')
    voice_timings = []
    for turn in reversed(turns):
        timing = turn.get('timing',{}).get('voice',{})
        voice_timings.append({'activity_id':turn.get('activity_id'),
            **{k:timing.get(k) for k in ('asr_lag_ms','queue_wait_ms','speech_collection_ms','input_worker_wait_ms',
                'ready_queue_wait_ms','current_jev_ms','model_to_reply_ms','speech_to_reaction_ms','received_to_reaction_ms')},
            'input_count':len(turn.get('input',{}).get('current_utterances',[]))})
    cloud = [r for r in snapshots if r['model'] and r['model'] != 'local']
    lag = [(r['completed']-r['described_at'])*1000 for r in cloud if r['described_at']]
    def error_category(text):
        for token in ['402','401','429','timeout','timed out','超时','调用上限','截断','未返回有效描述','配置']:
            if token in text: return token
        return 'other'
    activities = list(deque((row for row in iter_diagnostics(root / 'activity_timings.jsonl', include_samples=True)
                             if type(row.get('total_ms')) in (int, float)), maxlen=100))
    phases = deque(iter_diagnostics(root / 'memory_phase_timings.jsonl', include_samples=True), maxlen=100)
    if not activities:
        missing.append('activity_timings')
    if not phases:
        missing.append('memory_phase_timings')
    recent = activities[-20:]
    return {'read_only':True, 'snapshot_sample_count':len(snapshots),
        'snapshot_reasons':dict(Counter(r['reason'] for r in snapshots)),
        'cloud_observation_age_at_completion_ms':{'count':len(lag),'median':round(median(lag),1) if lag else None,'max':round(max(lag),1) if lag else None},
        'recent_error_categories':dict(Counter(error_category(r['message']) for r in errors)),
        'last_error_at':datetime.fromtimestamp(errors[0]['at'],timezone.utc).isoformat() if errors else None,
        'recent_calls_count':len(calls),
        'last_call_at':datetime.fromtimestamp(calls[0],timezone.utc).isoformat() if calls else None,
        'latest_20_turns':{'count':len(recent),'median_ms':median(r['total_ms'] for r in recent) if recent else None,
            'slow_over_12s':[{k:r.get(k) for k in ('started_at','total_ms','steps')} for r in recent if r['total_ms']>12000]},
        'memory_phases':[{k:r.get(k) for k in ('started_at','operation','status','total_ms','backend_ms','visual_associations_ms','visual_prepare_ms')} for r in phases],
        'voice_timings':voice_timings,
        'missing_material':missing,
        'scope':'至多500个视觉快照、100个错误、100个阶段记录。语音和耗时仅含留存明细，可能缺窗或偏向异常。快照完成滞后包含排队，不等于 API 耗时。'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir',required=True,type=Path)
    parser.add_argument('--output',required=True)
    args = parser.parse_args()
    output = Path(args.output)
    if not args.data_dir.is_dir() or output.resolve().is_relative_to(args.data_dir.resolve()):
        parser.error('请指定已有数据目录及该目录之外的报告位置')
    report = review(args.data_dir)
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in {'memory_phases','voice_timings','scope'}},ensure_ascii=False))
