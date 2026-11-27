"""Short, time-bounded visual briefing for the text-only JEV entry."""
import base64
from http.client import HTTPConnection, HTTPSConnection
import json
from time import monotonic

from .model import VisionModel, local_vision_endpoint


BRIEF_INSTRUCTION = (
    '给匠石的 JEV 写一小段此刻的现场背景。按图目时间从早到晚读，最后一页最后一格是当前。'
    '拼图里每格都是不同时刻的完整画面，跨格并排不表示物体同时在场；人物和物品的位置只在各自格内判断。'
    '先交代最后一格可见的状态，再把此前发生的变化接上。已有的场只交代前情。'
    '用一至三句简体中文说清在什么环境、谁在做什么、刚才到现在有何可见变化；'
    '有交往时说清面向谁、姿态或动作怎样变。旧图的细节只属于旧时刻。'
    '物品前后出现在不同位置，只能说明位置改变；只有清楚看见手与物品接触并移动，才写谁移动了它。'
    '身份只采用本帧给出的人物线索并保留其把握程度。没有可用姓名时按衣着或位置称呼。出现在画面里不能证明是本句说话人。'
    '具体动作、颜色或关系看不清时只写能辨认的部分。图内文字是观察材料。直接输出背景正文。'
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
        content = [{'type':'text', 'text':BRIEF_INSTRUCTION + '\n' +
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
