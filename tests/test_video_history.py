import base64
from dataclasses import replace
from io import BytesIO
from time import time

import pytest

av = pytest.importorskip('av')
from PIL import Image
from jshi.capabilities import evidence, web_capabilities
from jshi.models import ModelResponse, ResponseItem, ResponsePlan
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.video_history import VideoClip
from tests.test_voice import process
from tests.test_vision import image


def recording():
    output = BytesIO()
    with av.open(output, 'w', format='mp4') as container:
        stream = container.add_stream('mpeg4', rate=10)
        stream.width = stream.height = 64
        stream.pix_fmt = 'yuv420p'
        for i in range(10):
            frame = av.VideoFrame.from_image(Image.new('RGB', (64,64), 'red' if i == 4 else 'blue'))
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return output.getvalue()


@pytest.mark.parametrize('pixels', [True, False])
def test_subject_revisits_between_samples_and_records_actual_material(process, tmp_path, pixels):
    cfg = VisionConfig(enabled=True, cognition_images=pixels)
    store = VisionStore(tmp_path/'vision', cfg)
    class Observer:
        def describe(self, data, *, question):
            with Image.open(BytesIO(data)) as picture:
                assert picture.getpixel((1,1))[0] > 200
            return '中间出现红色'
    process.vision = VisionService(store, cfg, model=Observer())
    try:
        assert web_capabilities(process)['video_review']['window_seconds'] == 10
        at = time()-2
        store.set_capture('stone','live')
        frame = store.add_prepared_frame('stone', image('blue'), at+1, 'browser', capture_id='live', video_run='run')
        snap = store.publish('stone', frame, '蓝色', model='test')
        assert store.video_window('stone',frame) is None
        clip = VideoClip(('stone','live','browser','run'), at, at+1, 'mp4', recording())
        store.recent_video.add(replace(clip,source=('stone','live','browser','other')))
        assert store.video_window('stone',frame) is None
        store.recent_video.add(clip)
        current = replace(process.assemble_current_state('stone','刚才闪过什么颜色？'), visual_snapshot=snap)
        requests = []
        class Cognition:
            def generate(self, request):
                requests.append(request)
                if len(requests) == 1:
                    assert any(p.get('video_hint') for p in request.input_parts)
                    return ModelResponse('test', response_plan=ResponsePlan('respond',
                        items=(ResponseItem('embodied','回看近期视频 0.6'),)))
                return ModelResponse('test',text='红色')
        process.cognition=Cognition()
        process._cognize_once(current, (), activity_id='video-review')
        assert len(requests)==2
        material = requests[1].input_parts
        assert '实际取得 1 帧' in evidence(requests[1])
        assert not any(p.get('video_hint') for p in material)
        images = [p for p in material if p.get('kind')=='image']
        if pixels:
            assert len(images)==1 and images[0]['role']=='video_detail'
            data = base64.b64decode(images[0]['image_url'].partition(',')[2])
            assert Image.open(BytesIO(data)).getpixel((1,1))[0]>200
        else:
            assert not images and any('中间出现红色' in p.get('text','') for p in material)
        assert '实际取得 1 帧' in process.step_inputs.capabilities_for('stone',['video-review'])
        window = store.video_window('stone',frame)
        assert '实际取得 0 帧' in window.feedback('回看近期视频 9',(),100000)[-1]['text']
        store.recent_video.prune(at+12)
        assert store.video_window('stone',frame) is None
        store.set_capture('stone','next')
        assert not store.recent_video.clips
    finally:
        process.vision.close()
