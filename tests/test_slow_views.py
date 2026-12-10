import json
from dataclasses import replace
from time import time

import pytest
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.model import VisionModel
from jshi.vision.video_history import VideoClip, VideoWindow
from tests.test_vision import image


def model_reply(payload, **changes):
    fields = payload['response_format']['json_schema']['schema']['properties']
    response = {
        'description': '窗在门左边。',
        'spatial_observation': '门窗相邻。',
        'contact': '',
        'next_check': '',
        'people_observation': '',
    }
    if 'reference_image' in fields:
        response.update(
            scene_assessment='uncertain',
            place_relation='unknown',
            change_reason='只能看到部分旧参照。',
            observer_motion='无法判断',
            observer_basis='门窗局部遮挡。',
            arrival_kind='无',
            arrival_detail='',
            reference_image=1,
            changes=[{'images': [1, 2], 'observation': '可见部分窗框。'}],
        )
    if 'retire_image' in fields:
        response['retire_image'] = 2
    response.update(changes)
    return {'choices': [{'message': {'content': json.dumps(response, ensure_ascii=False)}}]}


@pytest.mark.parametrize('advance,removed', [(1, 1), (80, 0), (91, None)])
def test_rolling_selection_defers_removal_and_keeps_source_times(tmp_path, advance, removed):
    config = replace(VisionConfig(), face_enabled=False)
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'run')
    packets = []
    invalid = False

    def transport(payload):
        packets.append(payload)
        return model_reply(payload, **({'retire_image': 5} if invalid else {}))

    service = VisionService(store, config, VisionModel(config, transport))
    if service.room_review:
        service.room_review.close()
        service.room_review = None
    start = time() - 110
    ids = []
    try:

        def add(offset):
            frame = store.add_frame(
                'stone', image((offset, 0, 0)), start + offset, 'camera', capture_id='run'
            )
            ids.append(frame)
            return frame

        def observe(frame):
            return service._observe_and_publish('stone', frame, [], ('stone', 'camera'), 'periodic_refresh')

        def members():
            with store.db() as db:
                return [
                    (r['frame'], r['retiring'])
                    for r in db.execute('select * from slow_views order by captured')
                ]

        for i in range(12):
            observe(add(i))
            parts = packets[-1]['messages'][0]['content']
            assert [p['text'].split(' ')[0] for p in [part for part in parts if part['type'] == 'text' and part['text'].startswith('图')]] == [
                '图' + str(j + 1) + ('（最新）' if j == i else '') for j in range(i + 1)
            ]
            assert sum(p['type'] == 'image_url' for p in parts) == i + 1
            fields = packets[-1]['response_format']['json_schema']['schema']['properties']
            assert ('retire_image' in fields) == (i == 11)
        saved = members()
        assert [f for f, r in saved if r] == [ids[1]]
        store = service.store = VisionStore(store.root, config)
        newest = add(11 + advance)
        if advance == 1:
            invalid = True
            with pytest.raises(ValueError):
                observe(newest)
            assert members() == saved
            invalid = False
        snap = observe(newest)
        expected = [v for i, v in enumerate(ids) if i != removed] if removed is not None else [newest]
        assert [f for f, _ in members()] == expected
        if removed is not None:
            assert any('已有单帧描述' in part.get('text','') for part in packets[-1]['messages'][0]['content'])
            assert snap['field']['scene_changes'][0]['sources'][0]['frame'] == expected[0]
            assert store.image(ids[removed], 'stone')
        assert observe(newest) is None
    finally:
        service.close()


def test_archive_samples_use_actual_coverage_and_reserve_latest(monkeypatch):
    from types import SimpleNamespace

    def clip(a, b):
        return SimpleNamespace(start=a, end=b, picture=lambda t: (t, b'pixels'))

    window = VideoWindow(100, 10, (clip(8, 40), clip(40, 82), clip(81, 102)))
    assert [at for at, _ in window.uniform_history(12)] == pytest.approx(
        [10 + n * 90 / 11 for n in range(11)]
    )
    partial = VideoWindow(100, 10, (clip(21, 26), clip(40, 45)))
    times = [at for at, _ in partial.uniform_history(12)]
    assert times[0] == 21 and times[-1] == 45 and len(times) == 11
    assert all(t <= 26 or t >= 40 for t in times)
    damaged = VideoWindow(100, 10, (VideoClip(('s', 'c', 'cam', 'r'), 50, 51, 'mp4', b'broken'),))
    assert list(damaged.uniform_history(12)) == []


def test_group_completion_cannot_replace_another_winner(tmp_path):
    from jshi.vision.slow_views import prepare_group

    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'capture')
    start = time() - 4

    def candidate(at):
        frame = store.add_frame('stone', image(), at, 'camera', capture_id='capture')
        return prepare_group(store, 'stone', store.frame(frame, 'stone'))

    early, late = candidate(start), candidate(start + 1)
    with store.db() as db:
        assert late.save(db, 'stone', '柜台在门边。')
        assert not early.save(db, 'stone', '柜台旧位置。')
    store.set_capture('stone', 'other-camera')
    with store.db() as db:
        assert db.execute('select count(*) from slow_views').fetchone()[0] == 0


def test_quick_note_is_given_once_and_the_latest_jpeg_keeps_its_size():
    from base64 import b64decode
    from io import BytesIO
    from PIL import Image

    at = time() - 2
    buf = BytesIO()
    Image.new('RGB', (740, 360), 'green').save(buf, 'JPEG')
    jpeg = buf.getvalue()
    samples = [
        {'frame': 'first', 'captured': at - 5, 'description': '左侧玻璃门。', 'image': jpeg},
        {'frame': 'last', 'captured': at, 'description': '', 'image': jpeg},
    ]
    calls = []

    def transport(payload):
        calls.append(payload)
        return model_reply(payload, **{'画面人物':'可见','所见位置':'门边','新发现':'， ','参照':0,'栏目':'环境','判断':'首次观察','立即整理原因':''})

    model = VisionModel(VisionConfig(), transport)
    result = model.observe_group(
        samples,
        {'source': 'camera', 'captured': at, 'field_summary': {}},
        quick={'起': '10:02:00', '止': '10:02:02', '观察': '人举起手。'},
    )
    assert result['新发现'] == ''
    parts = calls[0]['messages'][0]['content']
    words = [p['text'] for p in parts if p['type'] == 'text']
    assert sum('人举起手。' in s for s in words) == 1 and '10:02:00' in words[1] and '10:02:02' in words[1]
    assert '左侧玻璃门。' in words[2] and '左侧玻璃门。' not in words[-1]
    pictures = [b64decode(p['image_url']['url'].split(',')[1]) for p in parts if p['type'] == 'image_url']
    assert pictures[-1] == jpeg
    with Image.open(BytesIO(pictures[0])) as old:
        assert max(old.size) == 512


def test_collect_all_quick_observations_as_of_frame_after_restart(tmp_path):
    from time import monotonic
    from jshi.vision.slow_views import change_record, window_notes

    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'run')
    start = time() - 140
    frames = [store.add_frame('stone', image(), start+t, 'camera', capture_id='run')
              for t in (0, 50, 60, 70, 125)]
    for i in (0, 3, 1, 2, 4):  # Older completions still belong to the window.
        frame = frames[i]
        scope = store._brief_scope('stone', frame)
        store.save_jev_background('stone',frame,f'观察{i}',[frame],scope['captured'],scope['start_seq'],
                                  monotonic()+5,revision=scope['revision'])
    store = VisionStore(store.root, config)
    notes = window_notes(store,'stone',frames[3],'')
    assert [n['text'] for n in notes] == ['观察1','观察2','观察3']
    assert [n['text'] for n in window_notes(store,'stone',frames[4],'')] == ['观察1','观察2','观察3','观察4']
    saved = change_record([{'images':[], 'notes':[1,3], 'observation':'门边两次可见人影。'}], [], 1, notes)
    assert saved['scene_changes'][0]['since'] == start+50
    assert not saved['scene_account_sources']
    assert [s['frame'] for s in saved['scene_changes'][0]['sources']] == [frames[1],frames[3]]
    assert not saved['scene_account']
