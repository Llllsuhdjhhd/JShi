import base64
from dataclasses import dataclass
from io import BytesIO
import json
from time import time

import pytest
from PIL import Image

from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.model import VisionModel
from jshi.vision.video_history import VideoWindow

CURRENT = {'description': '门旁有灯。', 'spatial_observation': '灯在门边。',
           'scene_relation': 'same', 'place_relation':'same', 'change_degree':'none',
           'change_reason':'门框与灯的位置相同。', 'scene_account':'图1至末图都有门框。'}


def reply(value):
    return {'choices':[{'finish_reason':'stop', 'message':{'content':json.dumps(value, ensure_ascii=False)}}]}


def picture(color):
    with BytesIO() as out:
        Image.new('RGB', (700, 460), color).save(out, 'JPEG')
        return out.getvalue()


@dataclass
class Clip:
    start: float
    end: float
    image: bytes

    def picture(self, at):
        return at, self.image


@pytest.mark.parametrize('next_offset,removed', [(12, 1), (91, 0)])
def test_window_rotates_after_publication_and_survives_reload(tmp_path, next_offset, removed):
    config = VisionConfig(face_enabled=False, retention_seconds=1, cloud_enabled=False)
    store = VisionStore(tmp_path/'vision', config)
    store.set_capture('s', 'run')
    at = time() - 100
    requests = []
    choice = 2
    def transport(payload):
        content = payload['messages'][0]['content']
        requests.append(content)
        full = sum(p['type']=='image_url' for p in content) == 12
        props = payload['response_format']['json_schema']['schema']['properties']
        assert ('next_drop' in props) == full
        return reply({**CURRENT, **({'next_drop':choice} if full else {})})
    service = VisionService(store, config, VisionModel(config, transport))
    def insert(offset):
        return store.add_frame('s', picture((offset,20,200)), at+offset, 'cam', capture_id='run')
    def observe(frame):
        return service._observe_and_publish('s', frame, [], ('s','cam'), 'initial')
    try:
        frames = []
        for i in range(12):
            frames.append(insert(i))
            if i == 11:
                choice = 5
                with pytest.raises(ValueError, match='指定一张'):
                    observe(frames[-1])
                with store.db() as conn:
                    assert conn.execute('select count(*) from slow_views').fetchone()[0] == 11
                choice = 2
            observe(frames[-1])
            texts = [p['text'] for p in requests[-1] if p['type']=='text'][1:]
            assert len(texts) == i + 1
            assert all('本帧已有描述' in text for text in texts[:-1])
            assert '本帧已有描述' not in texts[-1]
            for index, part in enumerate(requests[-1][2::2]):
                data = base64.b64decode(part['image_url']['url'].split(',')[1])
                with Image.open(BytesIO(data)) as im:
                    assert im.width == (700 if index == i else 448)
        store.cleanup()
        store = service.store = VisionStore(store.root, config)
        fresh = insert(next_offset)
        observe(fresh)
        with store.db() as conn:
            ids = [r[0] for r in conn.execute('select frame from slow_views order by captured')]
        assert ids == [f for i,f in enumerate(frames) if i != removed] + [fresh]
        # Previous members and their chosen number never cross a camera switch.
        store.set_capture('s','second')
        new = store.add_frame('s',picture('white'),at+100,'cam',capture_id='second')
        assert observe(new)['field']['scene_relation'] == 'uncertain'
        assert len(requests[-1]) == 3
    finally:
        service.close()


def test_bootstrap_reads_video_once_and_does_not_promote_quick_summary(tmp_path, monkeypatch):
    cfg = VisionConfig(processing_mode='five_frame', cloud_enabled=False, face_detector_model='yunet', face_recognizer_model='sface')
    # Exercise the normal service with a real rolling window and a deterministic decoder.
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('s','r')
    at = time()-4
    video = VideoWindow(at,at-110,(Clip(at-110,at,picture('blue')),))
    from unittest.mock import Mock
    freeze = Mock(return_value=video)
    monkeypatch.setattr(store, 'video_window', freeze)
    quick = {'frames':list(range(5)), 'since':at-2, 'captured':at, 'text':'五帧中有挥手。'}
    monkeypatch.setattr(store, 'jev_background', lambda *args:quick)
    requests = []
    def send(payload):
        requests.append(payload['messages'][0]['content'])
        return reply({**CURRENT, 'next_drop':3})
    service = VisionService(store, cfg, VisionModel(cfg, send))
    try:
        for offset in (0,1):
            frame = store.add_frame('s',picture('red'),at+offset,'camera',capture_id='r')
            service._observe_and_publish('s',frame,[],('s','camera'),'initial')
        assert freeze.call_count == 1
        labels = [p['text'] for p in requests[0] if p['type']=='text']
        assert sum(quick['text'] in t for t in labels) == 1 and '五帧快看摘要' in labels[1]
        facts = [json.loads(t.split('\n')[1]) for t in labels[2:]]
        assert [f['距末图秒数'] for f in facts] == [round(90-i*90/11, 2) for i in range(12)]
        assert all('本帧已有描述' not in f for f in facts)
        assert sum(p['type']=='image_url' for p in requests[1]) == 12
    finally:
        service.close()


def test_partial_video_honors_holes_and_actual_decode_times():
    class Sparse(Clip):
        def picture(self, at):
            return int(at), self.image
    video = VideoWindow(100,5,(Sparse(20,22,b'a'),Sparse(80,82,b'b')))
    rows = video.uniform_history(90,11)
    assert rows[0] == (20,b'a') and rows[-1] == (82,b'b')
    assert all(20 <= at <= 22 or 80 <= at <= 82 for at, _ in rows)
    assert len(rows) == len(dict(rows)) < 11


def test_window_keeps_crossing_in_account_and_current_caption_independent():
    value = {'description':'眼前是走廊，右边是窗。','scene_account':'最后两图中镜头越过门槛，末图右边是窗。',
             'scene_relation':'new','change_degree':'unknown','place_relation':'changed',
             'arrival_kind':'穿过空间边界','arrival_detail':'镜头越过门槛','observer_motion':'平移',
             'observer_basis':'最近两图中镜头越过门槛，门框从前方到了侧后方。'}
    result = VisionModel.validate_observation(value, has_history=True, window=True)
    assert result['place_relation'] == 'changed'
    assert result['change_reason'] == result['observer_basis']
    assert '越过' not in result['description']
    old_crossing = {**value,'observer_basis':'最近两图窗框位置保持不变。'}
    assert VisionModel.validate_observation(old_crossing, has_history=True, window=True)['place_relation'] == 'unknown'
