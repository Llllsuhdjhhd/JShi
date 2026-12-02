from io import BytesIO
from threading import Event
from time import time

import pytest
from PIL import Image, ImageDraw

from jshi.vision import VisionConfig, VisionService, VisionStore


def picture(value, *, mark=False):
    image = Image.new('RGB', (128, 128), (value,) * 3)
    if mark:
        ImageDraw.Draw(image).rectangle((48, 48, 79, 79), fill='white')
    out = BytesIO()
    image.save(out, 'PNG')
    return out.getvalue()


class SharedBrief:
    shares_field_endpoint = True
    available = False


@pytest.mark.parametrize('semantic', [False, True])
def test_busy_input_and_detail_workers_preserve_cut_and_return(tmp_path, monkeypatch, semantic):
    class Detector:
        raw_classes = ()

        def detect(self, data):
            with Image.open(BytesIO(data)) as image:
                marked = image.getpixel((60, 60))[0] > 200
            # The untracked person exists in one sample only.
            self.raw_classes = (0, 0) if marked else (0,)
            return [], False

    config = VisionConfig()
    store = VisionStore(tmp_path / 'vision', config)
    service = VisionService(store, config, model=object(), detector=Detector() if semantic else None,
                            brief_model=SharedBrief())
    store.set_capture('s', 'capture')
    monkeypatch.setattr(service.brief_worker, 'before_deep_observation', lambda shared: None)
    local_release, deep_release, finished = Event(), Event(), Event()
    visited = []

    def observe(subject, frame, *args, **kwargs):
        visited.append(frame)
        if len(visited) == 4:
            finished.set()

    monkeypatch.setattr(service, '_observe_and_publish', observe)
    base = time() - 15
    try:
        service.executor.submit(local_release.wait, 5)
        service.model_executor.submit(deep_release.wait, 5)
        excursion = picture(0, mark=True) if semantic else picture(255)
        frames = []
        for index, pixels in enumerate([picture(0), excursion, picture(0), picture(3), picture(6), picture(8)]):
            assert service.submit('s', pixels, base + index, 'camera', clock={'capture_id': 'capture'})
            frames.append(store.latest_sample('s')['frame'])
        expected = [*frames[:3], frames[-1]]
        # The away-and-back views get separate visits, the three minor refreshes collapse.
        assert [item[-1] for item in service.pending.values()] == expected
        local_release.set()
        service.executor.submit(lambda: None).result(3)
        assert [item[1] for item in service.online_pending.values()] == expected
        deep_release.set()
        assert finished.wait(3)
        assert visited == expected
    finally:
        local_release.set()
        deep_release.set()
        service.close()
    with store.db() as db:
        assert not db.execute('select 1 from inflight').fetchone()
