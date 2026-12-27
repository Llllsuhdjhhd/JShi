"""只读盘点离线 SQLite 副本中的地点参考图，输出匿名清单，不改档、不自动解除隔离。"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from jshi.situation.place_view_audit import audit
from jshi.situation.place_evidence import followups


def report(snapshot, subject):
    path = snapshot.resolve(strict=True)
    if '.jshi' in path.parts or not path.is_file():
        raise ValueError('请使用隔离目录中的离线 SQLite 副本')
    if any(Path(str(path) + suffix).exists() for suffix in ('-journal', '-wal')):
        raise ValueError('需要不依赖外部日志的完整离线副本')
    uri = path.as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('pragma query_only=on')
        return {**audit(db, subject), 'followups': followups(db, subject)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path, help='已另行备好的独立 SQLite 文件')
    parser.add_argument('--subject', required=True)
    args = parser.parse_args()
    try:
        result = report(args.snapshot, args.subject)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
