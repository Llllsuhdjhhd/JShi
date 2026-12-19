import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from jshi.core.data_space import prepare_space
from jshi.effectiveness import InProcessEffectiveness
from jshi.effectiveness.counters import CountWindow
from jshi.effectiveness.ratings import JsonlRatingStore, RatingRow
from jshi.models import MemoryRatings


def test_open_legacy_is_read_only_and_pending_rows_never_rotate(tmp_path):
    path = tmp_path / 'memory_ratings.jsonl'
    data = ''.join(json.dumps(RatingRow('s', str(i), analyzed=True).to_json()) + '\n'
                   for i in range(4))
    path.write_text(data)
    store = JsonlRatingStore(path, recent=1)
    assert path.read_text() == data
    assert not path.with_suffix('.archive.sqlite3').exists()
    store.append(RatingRow('s', 'gap', gap_query='needed', analyzed=True))
    store.append(RatingRow('s', 'new'))
    assert len(path.read_text().splitlines()) <= 3
    store = JsonlRatingStore(path, recent=1)
    assert len(store.list('s')) == 6
    assert [r.activity_id for r in store.unanalyzed('s')] == ['new']
    assert store.pending_gap('s').activity_id == 'gap'
    # A correction to an archived activity is still the same observation.
    old = store.list('s')[0]
    revised = store.append(RatingRow('s', old.activity_id, gap_query='correction'))
    assert revised.analyzed and revised.created_at == old.created_at
    assert len(store.list('s')) == 6
    window = CountWindow(old.created_at, old.created_at)
    assert store.list('s', window=window) == (revised,)
    store.consume_gap('s')
    store.consume_gap('s')
    assert store.pending_gap('s') is None
    restored = JsonlRatingStore(path, recent=1)
    assert len(restored.list('s')) == 6
    assert restored.list('s', window=window)[0].gap_consumed
    with closing(sqlite3.connect(path.with_suffix('.archive.sqlite3'))) as database:
        assert database.execute('SELECT COUNT(*) FROM ratings WHERE activity_id=?',
                                (old.activity_id,)).fetchone() == (1,)


def test_interrupted_replacement_preserves_pending_rows(tmp_path, monkeypatch):
    path = tmp_path / 'memory_ratings.jsonl'
    store = JsonlRatingStore(path)
    store.append(RatingRow('s', 'a', gap_query='pending'))
    old = path.read_bytes()
    def fail(*_):
        raise OSError('simulated disk full')
    monkeypatch.setattr(Path, 'replace', fail)
    with pytest.raises(OSError):
        store.consume_gap('s')
    assert store.pending_gap('s').gap_query == 'pending'
    assert path.read_bytes() == old
    assert JsonlRatingStore(path).pending_gap('s').gap_query == 'pending'
    assert list(tmp_path.iterdir()) == [path]


def test_interrupted_archive_compaction_is_idempotent(tmp_path, monkeypatch):
    from jshi.effectiveness import ratings
    path = tmp_path / 'memory_ratings.jsonl'
    store = JsonlRatingStore(path, recent=0)
    store.append(RatingRow('s', 'a'))
    write = ratings._atomic_rows

    def fail_compaction(path, rows):
        if not rows:
            raise OSError('crash after archive commit')
        write(path, rows)

    with monkeypatch.context() as patch:
        patch.setattr(ratings, '_atomic_rows', fail_compaction)
        with pytest.raises(OSError):
            store.mark_analyzed(store.unanalyzed('s'))
    restored = JsonlRatingStore(path, recent=0)
    assert len(restored.list('s')) == 1
    assert not restored.unanalyzed('s')
    restored.append(RatingRow('s', 'a', coverage='updated'))
    assert len(restored.list('s')) == 1
    assert restored.list('s')[0].coverage == 'updated'


def test_rating_outputs_retain_run_and_activity_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'off')
    with prepare_space(tmp_path / 'profile', run_purpose='test') as space:
        root = space.root
        eff = InProcessEffectiveness(
            ratings=JsonlRatingStore(root / 'memory_ratings.jsonl', recent=1),
            reports_path=root / 'effectiveness_reports.jsonl',
            candidate_path=root / 'candidates.jsonl',
            suggestions_path=root / 'tuning_suggestions.jsonl',
        )
        for index in range(8):
            eff.record_ratings('s', str(index), MemoryRatings(coverage='missing'))
        eff.run_due('s')
        report = json.loads((root / 'effectiveness_reports.jsonl').read_text())
        assert report['activity_ids'] == [str(i) for i in range(8)]
        candidate = json.loads((root / 'candidates.jsonl').read_text().splitlines()[-1])
        suggestion = json.loads((root / 'tuning_suggestions.jsonl').read_text())
        rating = eff.ratings.list('s')[0]
        for source in [report['source'], candidate['context']['source'], suggestion['source'], rating.source]:
            assert source['space_id'] == space.space_id
            assert source['run_id'] == space.run_id
            assert source['run_purpose'] == 'test'
