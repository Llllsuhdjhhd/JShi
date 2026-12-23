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
        '眼前环境': '窗在门左边。',
        '眼前人物': '',
        '对匠石示意': '',
        '末图人物可见': '未见',
    }
    if '现场衔接' in fields:
        response.update(
            现场衔接='看不清',
            跨门抵达='',
            过程变化=[{'images': [1, 2], 'observation': '可见部分窗框。'}],
        )
    if '淘汰旧图' in fields:
        response['淘汰旧图'] = 2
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
        return model_reply(payload, **({'淘汰旧图': 5} if invalid else {}))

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
            all_text = '\n'.join(p['text'] for p in parts if p['type'] == 'text')
            for j in range(i + 1):
                tag = '图' + str(j + 1) + ('（最新）' if j == i else '') + ' '
                assert tag in all_text
            # 1 image for single frame; 2 images (1 history collage + 1 latest frame) for 2..12 frames.
            assert sum(p['type'] == 'image_url' for p in parts) == (1 if i == 0 else 2)
            fields = packets[-1]['response_format']['json_schema']['schema']['properties']
            assert ('淘汰旧图' in fields) == (i == 11)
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
            assert not any('已有单帧描述' in part.get('text','') for part in packets[-1]['messages'][0]['content'])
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
        return model_reply(payload, 眼前人物='门边站着一人。', 末图人物可见='可见', 现场衔接='同场有变化')

    model = VisionModel(VisionConfig(), transport)
    result = model.observe_group(
        samples,
        {'source': 'camera', 'captured': at, 'field_summary': {}},
        quick={'起': '10:02:00', '止': '10:02:02', '观察': '人举起手。'},
    )
    assert result['画面人物'] == '可见' and result['scene_relation'] == 'same'
    assert '门边站着一人。' in result['people_observation']
    parts = calls[0]['messages'][0]['content']
    words = [p['text'] for p in parts if p['type'] == 'text']
    assert sum('人举起手。' in s for s in words) == 1 and '10:02:00' in words[1] and '10:02:02' in words[1]
    assert not any('左侧玻璃门。' in word for word in words)
    pictures = [b64decode(p['image_url']['url'].split(',')[1]) for p in parts if p['type'] == 'image_url']
    assert len(pictures) == 2
    with Image.open(BytesIO(pictures[-1])) as latest_img:
        assert max(latest_img.size) == 640
    with Image.open(BytesIO(pictures[0])) as old:
        assert max(old.size) <= 320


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


def test_slow_views_receives_graded_person_anchors_with_confirmed_names_only():
    from jshi.vision.slow_views import _compact_tracks

    anchors = _compact_tracks([
        {'轨迹': 'T1', '框': [10, 10, 30, 80], '可见': True, '归属': '已确认:lux'},
        {'轨迹': 'T2', '框': [70, 10, 90, 80], '可见': True, '归属': '待复核'},
        {'轨迹': 'T3', '框': [40, 10, 60, 80], '可见': False, '归属': '已确认:隐藏人'},
    ])
    assert anchors == [
        {'方位': '左侧', '身份': '已确认:lux', '轨迹': 'T1'},
        {'方位': '右侧', '身份': '待复核', '轨迹': 'T2'},
    ]


def test_window_notes_collapses_consecutive_duplicates_and_caps_count_and_chars(tmp_path):
    from time import monotonic
    from jshi.vision.slow_views import _note_entries, window_notes

    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision_cap', config)
    store.set_capture('stone', 'run')
    base = time() - 80
    frames = [store.add_frame('stone', image(), base + i * 2, 'camera', capture_id='run') for i in range(36)]
    for i, frame in enumerate(frames):
        scope = store._brief_scope('stone', frame)
        if i < 6:
            text = '室内无人静止画面'
        else:
            text = f'第{i}段观察：人物在书桌前整理文件并移动椅子，画面光线稳定变化细节较长。'
        store.save_jev_background(
            'stone', frame, text, [frame], scope['captured'], scope['start_seq'],
            monotonic() + 5, revision=scope['revision'],
        )
    notes = window_notes(store, 'stone', frames[-1], '')
    assert len(notes) <= 10
    serialized = json.dumps(_note_entries(notes, base + 70), ensure_ascii=False, separators=(',', ':'))
    assert len(serialized) <= 900
    assert notes[-1]['text'].startswith('第35段观察')


def test_window_notes_collapses_consecutive_quick_and_keeps_prior_slow():
    from jshi.vision.slow_views import _cap_window_notes

    notes = [
        {'kind': '前轮慢看', 'since': 1.0, 'at': 2.0, 'text': '前轮慢看确认有人进入', 'sources': [{'frame': 's1'}]},
        {'kind': '快看', 'since': 3.0, 'at': 3.0, 'text': '画面稳定', 'sources': [{'frame': 'q1'}]},
        {'kind': '快看', 'since': 4.0, 'at': 4.0, 'text': '画面稳定', 'sources': [{'frame': 'q2'}]},
        {'kind': '快看', 'since': 5.0, 'at': 5.0, 'text': '画面稳定', 'sources': [{'frame': 'q3'}]},
    ]
    capped = _cap_window_notes(notes, 10.0, max_notes=10, max_chars=900)
    assert len(capped) == 2
    assert capped[0]['kind'] == '前轮慢看'
    assert capped[1]['since'] == 3.0 and capped[1]['at'] == 5.0
    assert [s['frame'] for s in capped[1]['sources']] == ['q1', 'q2', 'q3']


def test_observe_group_caps_direct_notes_list_and_keeps_indices_aligned():
    from jshi.vision.slow_views import change_record

    at = 1000.0
    jpeg = image()
    samples = [
        {'frame': 'first', 'captured': at - 5, 'description': '', 'image': jpeg},
        {'frame': 'last', 'captured': at, 'description': '', 'image': jpeg},
    ]
    quick = [
        {
            'kind': '快看',
            'since': at - 50 + i * 2,
            'at': at - 50 + i * 2,
            'text': f'观察{i}：画面里书房灯光明亮，人坐在椅子上翻看书本。',
            'sources': [{'frame': f'f{i}', 'captured': at - 50 + i * 2}],
        }
        for i in range(25)
    ]
    seen_notes = {}

    def transport(payload):
        for part in payload['messages'][0]['content']:
            if part['type'] == 'text' and part['text'].startswith('时段材料（相对末图秒） '):
                seen_notes.update(json.loads(part['text'].split(' ', 1)[1]))
        return model_reply(
            payload, 眼前人物='人坐着看书。', 末图人物可见='可见', 现场衔接='同场无变化',
            过程变化=[{'observation': '翻看书本', 'images': [], 'notes': [1]}],
        )

    model = VisionModel(VisionConfig(), transport)
    result = model.observe_group(samples, {'source': 'camera', 'captured': at, 'field_summary': {}}, quick=quick)
    assert 1 <= len(seen_notes) <= 10
    assert len(json.dumps(seen_notes, ensure_ascii=False, separators=(',', ':'))) <= 900
    assert result['changes'][0]['notes'] == [1]
    from jshi.vision.slow_views import _cap_window_notes
    capped = _cap_window_notes(quick, at)
    saved = change_record(result['changes'], samples, 100, capped)
    assert saved['scene_changes'][0]['sources'] == capped[0]['sources']
