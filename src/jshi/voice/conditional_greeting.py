"""Keep an invitation to greet a future arrival separate from greeting them."""
from __future__ import annotations

import re


def arrival_request(text):
    """A guard for early speech. Only a complete, generic request can add a watch."""
    words = re.sub(r'[\s，。！？、,!?…～~]+', '', text or '')
    if not re.search(r'打(?:一?个|声)?招呼|问好|说声你好|问候', words):
        return ''
    if not re.search(r'(?:等|过一会|一会|待会|稍后|如果|等到|等下|接下来).{0,32}(?:进来|进门|出现|过来|回来|到了)'
                     r'|(?:进来|进门|出现|过来|回来)(?:了)?(?:以后|后|的时候|时|再)', words):
        return ''
    # A quoted request, a particular person, compound conditions, negation or
    # a correction require contextual review. Do not synthesize their terms.
    if re.search(r'说过|我说|他说|她说|问你|已经|刚才|现在|刚进|取消|[“”「」"]', words):
        return 'review'
    # Negative instructions cannot match this full sentence. Polar questions
    # ("好不好", "能不能") are requests rather than cancellations.
    simple = re.fullmatch(
        r'(?:嗯|呃|好|那个|那|匠石|你看)*'
        r'(?:等(?:到|一下|下|会儿?|一会儿?)?|过一会儿?|一会儿?|待会儿?|稍后|如果|接下来)'
        r'(?:会|有|再|又|另外一个|另一个|一个|第二个|位|新|的)*'
        r'(?:人|朋友|客人|小朋友)(?:要|会)?(?:进来|进门|出现|过来)(?:了)?(?:以后|后|的时候|时)?'
        r'(?:你|请|就|再|先|主动|记得|帮我|可以|能不能|跟他|跟她|向他|向她|和他|和她|给他|给她)*'
        r'(?:打(?:一?个|声)?招呼|问好|说声你好|问候一下)(?:啊|吧|哦|好吗|怎么样|好不好|可以吗|行吗|行不行)*',
        words)
    return 'newcomer' if simple else 'review'


def newcomer_watch():
    return {'操作': '新增', '对象': '即将进来的另一个人', '要做的事': '看清新进来的人后向他打招呼',
            '触发条件': '画面中新出现说话人之外的第二个人，且面孔或身影可辨', '关注信号': ['视觉']}
