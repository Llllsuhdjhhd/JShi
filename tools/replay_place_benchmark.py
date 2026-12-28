"""Replay private, frozen photo trials against an already loaded loopback vision model.

Run with the project's vision dependencies. The manifest and every source
photo stay outside version control. No application data store is opened.
"""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic
from urllib import request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from jshi.situation import field_journal as journal, field_places, place_recall, place_segments
from jshi.vision.config import VisionConfig, mlx_deployment
from jshi.vision.model import VisionModel


def load_manifest(path):
    data = path.read_bytes()
    if sha256(data).hexdigest() != path.with_suffix('.sha256').read_text().split()[0]:
        raise ValueError('固定集清单校验失败')
    spec = json.loads(data)
    items = {item['id']: item for item in spec['items']}
    groups = spec['trials'].values()
    references = {key for trial in groups for refs in trial['refs'].values() for key in refs}
    queries = {key for trial in groups for key in trial['order']}
    if (not queries or not references or references & queries or references | queries != items.keys()
            or any(len(set(t['order'])) != len(t['order']) for t in groups)
            or len(items) != len(spec['items'])
            or any(len({r[k] for r in items.values()}) != len(items) for k in ('frame', 'sha256'))):
        raise ValueError('样本重复、缺失或查询图混入图库')
    root = (path.parent / spec['root']).resolve(strict=True)
    images = {}
    for key, item in items.items():
        photo = (root / item['image']).resolve(strict=True)
        if not photo.is_relative_to(root):
            raise ValueError('图片不在素材目录')
        images[key] = photo.read_bytes()
        if sha256(images[key]).hexdigest() != item['sha256']:
            raise ValueError(f'图片校验失败 {key}')
    return spec, items, images


class Journal:
    """One gallery and cache per trial. Queries are never added to the references."""
    def __init__(self, db):
        self.db = db
        db.row_factory = sqlite3.Row
        journal.initialize(db)
        place_segments.initialize(db)

    @contextmanager
    def _transaction(self, write=False):
        with self.db:
            yield self.db


def replay(dataset, ask, *, mode='normal', confirmed_gallery=False):
    series = mode in ('series', 'without-overlap', 'uncached-series')
    if not series and mode not in ('normal', 'fast', 'independent'):
        raise ValueError('未知回认模式')
    spec, items, photos = dataset
    for group, trial in spec['trials'].items():
        with closing(sqlite3.connect(':memory:')) as db:
            store = Journal(db)
            enrolled = 0
            for anchor, ids in trial['refs'].items():
                profile = field_places.new_unit(db, 'test', anchor=anchor, category='房间')
                for key in ids:
                    frame = items[key]['frame']
                    journal.save_pixels(db, 'test', {frame: photos[key]})
                    meta = journal.pack({'sample_frame': frame, 'evidence': [frame]})
                    if confirmed_gallery:
                        # Explicitly labelled references only. Negative IDs keep the
                        # enrollment journal separate from the positive query sequence.
                        enrolled += 1
                        db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,
                            received,text,meta,lane,urgent,done) values(?,'test','gallery','慢看',?,
                            '所处环境',?,?,'',?,'field',0,1)""", (-enrolled, frame, enrolled, enrolled, meta))
                        place_segments.observe(db, 'test', 'gallery', -enrolled, enrolled,
                                               '慢看', frame, '', json.loads(meta))
                        place_segments.revise(db, 'test', {-enrolled: 0}, profile, [-enrolled], '原件确认', learn=False)
                    place_recall.remember(db, profile, 'test', [{'source': '慢看', 'text': '', 'meta': meta}])
            for sequence, key in enumerate(trial['order'], 1):
                item = items[key]
                frame = item['frame']
                journal.save_pixels(db, 'test', {frame: photos[key]})
                meta = dict(item.get('meta', {'capture_id': str(key)}))
                if meta.get('sample_frame', frame) != frame:
                    raise ValueError('查询帧与原图不一致')
                meta.update(sample_frame=frame, evidence=[frame])
                if trial['force']:
                    meta['urgent'] = True
                row = {'source': '慢看', 'session': item.get('session', str(key)),
                       'captured': item.get('captured', 0), 'text': ''}
                if series and row['captured'] and meta.get('capture_id'):
                    # Use the same segmentation and frame ownership checks as live capture.
                    # No expected result, old narration or query image enters the gallery.
                    place_segments.prepare_view('慢看', meta, photos[key])
                    place_segments.observe(db, 'test', row['session'], sequence, row['captured'],
                                           '慢看', frame, '', meta)
                calls = []
                paired = False

                def measure(*args, **kwargs):
                    nonlocal paired
                    paired = any(label == '同段补图' for label, _ in kwargs.get('images', ()))
                    answer = ask(*args, **kwargs)
                    calls.append(answer)
                    return answer

                start = monotonic()
                result = place_recall.recognize(store, 'test', row, meta, measure,
                                               thorough=mode != 'fast', use_cache=mode not in ('independent','uncached-series'),
                                               allow_overlap=series and mode != 'without-overlap')
                if middle := result.get('overlap_input'):
                    if not 0 < middle < sequence:
                        raise RuntimeError('跨视角复核只能使用此前观察')
                    result['overlap_from'] = trial['order'][middle-1]
                elapsed = monotonic() - start
                if result['place_recall'] not in ('unknown', 'matched'):
                    raise RuntimeError(f"{group} {key} 未完成比较 {result['place_recall']}")
                expected = item['expected']
                if expected != 'review' and expected not in trial['refs']:
                    expected = 'unknown'
                yield dict(group=group, i=key, mode=mode, paired=paired, confirmed_gallery=confirmed_gallery,
                           expected=expected, pred=result['recognized_unit'] or 'unknown',
                           seconds=round(elapsed, 3), raw=calls, **result)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('禁止将本机图像请求重定向')


def local_model(name, directory):
    _, endpoint = mlx_deployment()
    client = request.build_opener(request.ProxyHandler({}), NoRedirect())

    def send(path, payload=None):
        body = json.dumps(payload, ensure_ascii=False).encode() if payload else None
        req = request.Request(endpoint + path, data=body, headers={'Content-Type': 'application/json'})
        with client.open(req, timeout=90) as response:
            return json.load(response)

    if not any(x['id'] == name and x.get('loaded') for x in send('/models')['data']):
        raise ValueError('固定集指定模型未在本机加载')
    return VisionModel(VisionConfig(model=name, endpoint=endpoint),
                       lambda payload: send('/chat/completions', payload), data_dir=directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('output', type=Path, help='新建私有目录，逐轮输出 JSONL')
    parser.add_argument('--rounds', type=int, default=2)
    parser.add_argument('--confirmed-gallery', action='store_true',
                        help='仅把清单中事先核验的参考图作为已确认原件。默认按缺少归属记录的旧图库回放。')
    parser.add_argument('--mode', choices=('normal', 'fast', 'independent', 'series', 'without-overlap',
                                           'uncached-series'), default='normal',
                        help='单图、轻量、独立逐图、连续回放、连续回放关闭跨视角关联或连续回放关闭判断缓存。')
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('至少一轮')
    os.umask(0o077)
    dataset = load_manifest(args.manifest)
    args.output.mkdir()
    model = local_model(dataset[0]['model'], args.output)
    for number in range(1, args.rounds+1):
        counts = Counter()
        with (args.output / f'{number}.jsonl').open('x') as dest:
            for row in replay(dataset, model.background_json, mode=args.mode, confirmed_gallery=args.confirmed_gallery):
                counts[(row['group'], row['expected'], row['pred'])] += 1
                print(json.dumps(row, ensure_ascii=False), file=dest, flush=True)
        print(number, counts, flush=True)


if __name__ == '__main__':
    main()
