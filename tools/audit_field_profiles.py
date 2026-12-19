"""只读核对环境场档案。不会初始化、迁移、停用或合并任何档案。"""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from jshi.situation.field_experience import profile_warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--dry-run', action='store_true', required=True, help='只列出待核记录')
    args = parser.parse_args()
    uri = args.database.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('pragma query_only=on')
        print(json.dumps(list(profile_warnings(db)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
