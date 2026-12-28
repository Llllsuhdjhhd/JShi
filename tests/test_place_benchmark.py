"""Exercise the private photo replay harness with disposable, non-private inputs."""
from hashlib import sha256
import json

from PIL import Image, ImageDraw
import pytest

from tools.replay_place_benchmark import load_manifest, replay


def fixture_manifest(folder, *, duplicate=False):
    entries = []
    for i, level in enumerate((20, 30, 40)):
        img = Image.new('L', (256, 144), level)
        draw = ImageDraw.Draw(img)
        draw.rectangle((12, 13, 78, 52), fill=200)
        draw.line((220, 110, 170, 70), fill=245, width=6)
        photo = folder / f'{i}.png'
        img.save(photo)
        entries.append(dict(id=i, frame=str(i), image=photo.name,
                            sha256=sha256(photo.read_bytes()).hexdigest(), expected='A'))
    if duplicate:
        entries[1]['sha256'] = entries[0]['sha256']
    spec = dict(root='.', items=entries, trials={'trial': dict(refs={'A': [0]}, order=[1, 2], force=True)})
    path = folder / 'manifest.json'
    path.write_text(json.dumps(spec))
    path.with_suffix('.sha256').write_text(sha256(path.read_bytes()).hexdigest())
    return path


def test_manifest_checks_membership_metadata_and_photo_bytes(tmp_path):
    with pytest.raises(ValueError, match='重复'):
        load_manifest(fixture_manifest(tmp_path, duplicate=True))
    path = fixture_manifest(tmp_path)
    (tmp_path / '1.png').write_bytes(b'replaced')
    with pytest.raises(ValueError, match='图片校验失败'):
        load_manifest(path)
    path.write_bytes(b'{}')
    with pytest.raises(ValueError, match='清单校验失败'):
        load_manifest(path)


@pytest.mark.parametrize('mode', ['fast', 'independent', 'normal', 'series', 'without-overlap', 'uncached-series'])
@pytest.mark.parametrize('confirmed', [False, True])
def test_new_gallery_and_comparison_per_round_without_gallery_growth(tmp_path, mode, confirmed):
    data = load_manifest(fixture_manifest(tmp_path))
    calls = []

    def decide(prompt, *, images, material, response_schema):
        calls.append(images)
        assert len(images) == 2 and images[1][1] == data[2][0]
        assert material == {'候选地点': {'L1': {'原描述': []}}}
        return {'首图范围': '室内', '证据判断': '支持', '支持与反证': '两处外框位置相同', '所在': 'L1'}

    for _ in range(2):
        results = list(replay(data, decide, mode=mode, confirmed_gallery=confirmed))
        assert all(r['confirmed_gallery'] is confirmed for r in results)
        assert all(r['mode'] == mode and not r['paired'] for r in results)
        assert [(r['i'], r['pred']) for r in results] == [(1, 'A'), (2, 'A')]
    assert len(calls) == 4
