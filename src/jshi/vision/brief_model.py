"""Short, time-bounded visual briefing for the text-only JEV entry."""
import base64
from http.client import HTTPConnection, HTTPSConnection
import json
from time import monotonic

from .model import VisionModel, local_vision_endpoint


BRIEF_INSTRUCTION = (
    '写一至三句现场记录给下一步接话用。先写最新一格中我看到谁、什么东西在哪里，再写旧场到现在最值得交代的变化。'
    '每页按格号和采样时刻读，每格是一个时刻的完整视野。把人朝向我的镜头、物体靠近我等可见关系写具体。'
    '称呼和地点沿用该帧有依据的记录。动作的中间过程、说话人或受话对象看不清时留待核对。'
    '图中文字属于现场材料。直接输出简体中文正文。'
)


class BriefModel:
    def __init__(self, config, vision_model=None):
        self.config = config
        self.vision = vision_model or VisionModel(config)

    @property
    def available(self):
        return bool(self._route())

    def _route(self):
        if self.config.brief_endpoint:
            return local_vision_endpoint(self.config.brief_model, self.config.brief_endpoint)
        return self.vision.local_vision_route()

    def describe(self, *, context, images, timeout):
        deadline = monotonic() + timeout
        selected = self._route()
        if not selected or not 1 <= len(images) <= 2:
            raise ValueError('快背景需要本机视觉模型和一至两份图像')
        name, url = selected
        from jshi.capabilities import scene_perspective
        perspective = scene_perspective(getattr(self.vision, 'data_dir', None))
        content = [{'type':'text', 'text':perspective + '\n' + BRIEF_INSTRUCTION + '\n' +
                    json.dumps(context, ensure_ascii=False, separators=(',', ':'))}]
        for page in images:
            content.append({'type':'text', 'text':page['label']})
            encoded = base64.b64encode(page['image']).decode('ascii')
            content.append({'type':'image_url', 'image_url':{'url':'data:image/jpeg;base64,' + encoded}})
        payload = {'model':name, 'messages':[{'role':'user','content':content}], 'stream':False,
                   'max_tokens':min(128, self.config.brief_text_chars + 16), 'enable_thinking':False}
        body = json.dumps(payload, ensure_ascii=False).encode()
        def remaining():
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise TimeoutError('未在采样时限内完成视觉背景')
            return seconds
        connection = HTTPSConnection if url.scheme == 'https' else HTTPConnection
        host = '127.0.0.1' if url.hostname == 'localhost' else url.hostname
        client = connection(host, url.port, timeout=remaining())
        path = url.path.rstrip('/')
        if not path.endswith('/chat/completions'):
            path += '/chat/completions'
        try:
            client.connect()
            socket = client.sock
            socket.settimeout(remaining())
            client.request('POST', path, body=body, headers={'Content-Type':'application/json'})
            socket.settimeout(remaining())
            with client.getresponse() as response:
                if response.status != 200:
                    raise ValueError('本机视觉快背景不可用')
                raw = bytearray()
                while not response.isclosed():
                    socket.settimeout(remaining())
                    chunk = response.read1(16384)
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > 131072:
                        raise ValueError('视觉快背景输出过长')
            choice = json.loads(raw)['choices'][0]
            text = choice['message']['content']
            if choice.get('finish_reason') == 'length' or not isinstance(text, str) or not text.strip():
                raise ValueError('视觉快背景未完成')
            from jshi.simplified import simplify_text
            answer = simplify_text(text.strip())[:self.config.brief_text_chars]
            remaining()
            return answer
        finally:
            client.close()
