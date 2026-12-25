"""回忆调查的模型阅读页。原件、索引与长度账本留在程序侧。"""
from datetime import datetime
import json
import re

from jshi.memory.prose import is_machine_line

_STAGE = {
    'need': '听到这句话，光靠当时的前文和现场够吗？如果缺一件能改变回答的旧事，说明具体缺什么。凡询问「认不认识/记不记得某人、某处、某称呼或既往约定」且当前前文未给出答案的，属于需要旧事，应选 lookup 查证，不能按当面闲聊判 irrelevant。',
    'select': '先想一想，只凭前文和眼前的情况能知道什么，还缺什么？对照打乱的候选，'
              '说明哪些旧事能补上缺口，再列出最小一组。能帮上忙就选 use_candidates，即使无法完全确认。'
              '无需额外查询和完全用不着旧事是两个不同的判断。',
    'verify': '结合当时的需要核对下方材料。哪些确实有帮助？核对对象、当时是否适用、例外、取消和冲突。'
              '不适用可选 irrelevant。现在查到不能证明当时能查到。',
    'situations': '只看下面这件旧事。在 scenarios 写出最多三种以后可能相关的具体说法，'
                  '包括失效或易误用的反例。不确定可以留空。',
}

_KINDS = {'recent': '原始经历', 'external': '过往经历', 'object_event_fact': '人物相关记录',
          'external_input': '对方原话', 'reflection_insight': '过去的理解，可修订',
          'recall_excerpt': '旧摘录，归属和版本待核实', 'fact': '事实记录', 'event': '经历'}
_VALIDITY = {'superseded': '已有修订', 'withdrawn': '已撤回', 'disputed': '有争议', 'expired': '已失效'}
_OBJECT = re.compile(r'OBJ-[A-Za-z0-9_-]+')
_TIME = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)')


def _time(match):
    try:
        return datetime.fromisoformat(match[0]).astimezone().strftime('%Y-%m-%d %H:%M %z')
    except (ValueError, OverflowError, OSError):
        return '时间未核实'


def clean_text(text, actor):
    """按本次人物表转写内嵌标记。录音内偏移不作绝对时间，同一人沿用同一短码。"""
    text = '\n'.join(line for line in text.splitlines() if not is_machine_line(line))
    text = re.sub(r'\[对象=(OBJ-[a-zA-Z0-9_-]+)(?:；轨迹=\d+)?(?:；\d+[–-]\d+ms)?\]',
                  lambda m: '〔' + actor(m[1]) + '〕', text)
    text = _OBJECT.sub(lambda m: actor(m[0]), text)
    text = _TIME.sub(_time, text)
    text = re.sub(r'〔近期原文 (\d{4}-\d\d-\d\d \d\d:\d\d(?:；(?:外部经历|梦境记录|内部记录))?)〕',
                  r'〔原始经历 \1〕', text)
    text = re.sub(r'；环境变化 (none|unknown)】', lambda m: '，未见变化】' if m[1] == 'none' else '，变化未知】', text)
    return text.strip()


def fit_dialogue(packet, field, renderer, limit):
    """Trim only projected, whole turns. Keep source evidence and the full candidate set intact."""
    while len(json.dumps(packet, ensure_ascii=False, default=str)) > limit or len(renderer(packet)) > limit:
        lines = packet.get(field)
        if not isinstance(lines, list) or not lines:
            return False
        packet[field] = lines[1:]
        packet['dialogue_cut'] = True
    return True


def _quote(text):
    return '\n'.join('│ ' + s for s in str(text).splitlines())


def participants(people, speaker, person):
    if len(people) <= 4:
        labels = [f'{p}（本次说话人）' if speaker and p == speaker else p for p in people]
        return '交谈对象 ' + '、'.join(labels)
    direct = [p for p in dict.fromkeys([speaker, person]) if p in people]
    note = '，涉及 ' + '、'.join(direct) if direct else ''
    return f'多人记录{note}，逐句归属需核实'


def _event(event, speaker):
    info = [event['ref'], _KINDS.get(event.get('kind'), '记录'), event.get('at') or '时间未核实']
    if 'chars' in event:
        info.append(f"原长 {event['chars']} 字符")
    if event.get('speakers'):
        info.append(participants(event['speakers'], speaker, event.get('object')))
    if event.get('object') and event['object'] not in event.get('speakers', []):
        info.append(('提及 ' if event.get('role') in ('involved','mentioned') else '关联人物 ') + event['object'])
    if event.get('mentioned'):
        info.append('提到 ' + '、'.join(event['mentioned']))
    if event.get('sources'):
        info.append('共同出处 ' + '、'.join(event['sources']))
    if event.get('revises'):
        info.append('修订 ' + '、'.join(event['revises']))
    if event.get('validity') not in ('active', None):
        info.append(_VALIDITY.get(event['validity'], '有效性待核实'))
    return ' · '.join(info) + '\n' + _quote(event['text'])


def render(packet):
    """与正式请求和离线回放共用。仅展示当前一步的材料，禁止回退到原始字典。"""
    stage = packet['task']
    blocks = ['【这一步要弄清什么】\n' + _STAGE[stage]]
    if stage != 'situations':
        speaker = packet.get('speaker') or '身份待定'
        at = packet.get('at') or '时间未核实'
        blocks.append(f'【当时】\n{at} · 这句话的说话人 {speaker}')
        lines = packet.get('context')
        if isinstance(lines, list) and lines:
            label = '只保留较近的完整发言' if packet.get('dialogue_cut') else '由早到晚'
            turns = [f"{line['ago']}　{line['speaker']}（{line['delivery']}）\n{_quote(line['text'])}" for line in lines]
            blocks.append(f'【前面的交谈 · {label}】\n' + '\n'.join(turns))
        elif isinstance(lines, str) and lines:
            blocks.append('【可核实的前文片段】\n' + _quote(lines))
        elif packet.get('dialogue_cut'):
            blocks.append('【前面的交谈】\n原记录中有前文，本次没有能完整列出的句子。')
        else:
            blocks.append('【前面的交谈】\n没有可核实的前文。不能假设对话从这里开始。')
        if packet.get('scene'):
            blocks.append('【输入时附带的现场线索 · 注意观察时间】\n' + _quote(packet['scene']))
        else:
            blocks.append('【当时的现场】\n没有可核实的画面描述，不能推断眼前的人或地点。')
        blocks.append('【这次原话】\n' + _quote(packet.get('input') or '原话缺失'))
    if stage == 'select':
        cap = packet.get('budget')
        if cap is None:
            room = '当时的剩余空间未知。只判断相关性，不能断言一定放得下。'
        else:
            limit = f"最多 {cap['items']} 条" if cap['items'] is not None else '不限条数'
            room = f"每组最多 {cap['chars']} 个字符，{limit}。主选与备选分别按原长合计，不可缩写。"
        if packet.get('truncated'):
            room += '留存候选可能不全，结论仅限下面这些材料。'
        blocks.append('【选材限制】\n' + room)
    if stage == 'verify':
        blocks.append('【先前判断的需要 · 可修正】\n' + _quote(packet.get('prior_need') or '待核实'))
        if packet.get('already_searched'):
            blocks.append('【已补查的方向】\n' + '\n'.join(map(_quote, packet['already_searched'])))
        if packet.get('search_limits'):
            blocks.append('【查证范围】\n' + '。'.join(packet['search_limits']) + '。')
    if stage != 'need':
        label = {'select': '供挑选的候选', 'verify': '待核对的材料', 'situations': '这件旧事'}[stage]
        events = packet['events']
        blocks.append(f'【{label} · {len(events)} 条】\n' + '\n\n'.join(
            _event(e, packet.get('speaker')) for e in events))
    return '\n\n'.join(blocks)
