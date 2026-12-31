"""Exercise the streaming and validated paths against the same turn."""
import json
from unittest.mock import Mock

import pytest

from jshi.core.prompt_profile import select_profile
from jshi.voice.interaction import InteractionFeedback, repeats_pending_place_request
from jshi.voice.jev import VoiceJEV
from jshi.voice.situation import apply_entry
from tests.test_jev_split_modes import Model, entry, main_preparation, preparation


QUESTION = '那你知道你现在在哪里吗？'
DENIAL = '我这边看不到定位，只知道你正站在我镜头前——至于具体在什么地方，得你来告诉我呀。'


class Stream(Model):
    def generate_stream(self, request):
        self.requests.append(request)
        yield json.dumps(self.answers.pop(0), ensure_ascii=False)


def judge(text, detail, *, mode='split', place='待确认', pending=False, background=False,
          addressed=True, **updates):
    field = 'preparation' if mode == 'combined' else 'front'
    first = entry(**{field: detail}, **updates)
    if background:
        first = entry(route='background', control='keep', interaction='none', **{field: None})
    model = Stream([first] + ([main_preparation()] if pending else []))
    delivery = {'state': 'completed', 'short_chat': {'allowed': True, 'person_code': 'P1'},
                '_situation_material': {'本轮可引用材料': ['I1'], '环境场版本': 1,
                    '当前环境场': {'现场清晰度': '地点：' + place + '；人物：待核', '未解疑问': {}}}}
    if addressed:
        delivery['interaction_origin'] = {'basis': '已有明确交谈'}
    spoken = []
    result = VoiceJEV(model, mode=mode, fallback_models=[]).decide_batch(
        'stone', [dict(n=1, who='P1', source='voice', text=text)], [], delivery, on_spoken=spoken.append)
    assert not result.model_error, result.stage_records
    return result, spoken, model.requests


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
def test_unconfirmed_place_never_streams_a_denial_and_reaches_main_with_recall(mode):
    result, spoken, requests = judge(QUESTION, preparation(route='self_reply', reply=DENIAL, level=3), mode=mode)
    assert not spoken and not result.direct_reply and not result.waiting_reply
    assert result.route == 'main' and result.needs_main_review
    profile = select_profile(['u'], [{'input_ids': ['u'], 'main_prompt_hint': result.main_prompt_hint}])
    assert profile.recall_memory and '地点' in profile.recall_query
    assert len(requests) == 1 and '地点经验或往事' in requests[0].system_extra


def test_compact_reply_and_deferred_handoff_do_not_bypass_place_recall():
    result, spoken, requests = judge('匠石，这是哪？', DENIAL)
    assert not spoken and result.main_prompt_hint['recall_memory'] and len(requests) == 1
    result, spoken, requests = judge(QUESTION, None, pending=True)
    assert not spoken and result.main_prompt_hint['recall_memory'] and len(requests) == 2
    assert '查以往的地点经验' in requests[-1].system_extra
    result, _, requests = judge(QUESTION, preparation(recall_memory=True, recall_query='曾经确认的房间'))
    assert result.main_prompt_hint['recall_query'] == '曾经确认的房间' and len(requests) == 1


@pytest.mark.parametrize('text,place', [
    (QUESTION, '已确认（工作室）'), ('你知道我的钥匙在哪里吗？', '待确认'),
    ('你还记得刚才说的数字吗？', '待确认'), ('“这是哪”怎么翻译？', '未知'),
    ('你知道在哪里吗？', '待确认')])
def test_grounded_and_other_questions_keep_the_fast_path(text, place):
    result, spoken, requests = judge(text, preparation(route='self_reply', reply='可以。', level=3), place=place)
    assert result.route == 'self_reply' and spoken == ['可以。'] and len(requests) == 1


@pytest.mark.parametrize('text', ['你能看清我的表情吗？', '你觉得我的眼睛有没有神啊？我是双眼皮还是单眼皮？',
                                  '看到不？', '看到我就打招呼。你现在看到我了吗？'])
def test_ungrounded_visual_reply_cannot_start_before_validation(text):
    result, spoken, _ = judge(text, preparation(route='self_reply', reply='看清了。', level=3), pending=True)
    assert result.route == 'main' and not spoken


def test_future_greeting_and_simple_salutation_need_no_second_call():
    result, spoken, requests = judge('我，我不说，你看到我你直接打招呼，你可以吗？',
        preparation(route='self_reply', reply='可以。', level=3), control='keep')
    assert spoken == ['可以。'] and result.route == 'self_reply' and len(requests) == 1
    result, _, requests = judge('Hello。', preparation(route='main', reply='Hello！', level=3), control='keep')
    assert result.direct_reply == 'Hello！' and len(requests) == 1


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
@pytest.mark.parametrize('question,answer', [
    ('你为什么叫匠石？', '具体是谁起的我这边没记录，不能乱说。'),
    ('那谁给你取名字呢？', '记录里没写是谁起的。'),
    ('你再想一想呢？', '我再想想。名字是谁取的，我确实没有可靠记录，只能猜。'),
    ('咱们那次怎么约的？', '我刚查过记录，约在周三。'),
    ('你确认过吗？', '我查了一下相关记录，确实是这样。'),
    ('那你知道吗？', '记录里没有。'),
    ('嗯，记下了。真的记下了吗？哈哈哈，我真有点怀疑哦。', '真的记下了。你刚说的方向我都对上了。'),
    ('这些信息呢？', '我已经保存了。'),
])
def test_entry_cannot_report_an_unperformed_search(mode, question, answer):
    result, spoken, requests = judge(question, preparation(route='self_reply', reply=answer, level=3),
                                     mode=mode, control='keep')
    assert not spoken and not result.direct_reply and not result.waiting_reply
    assert result.route == 'main' and result.main_prompt_hint['recall_memory']
    assert len(requests) == 1
    assert '典故不能证明取名动机' in requests[0].system_extra


def test_entry_respects_evidence_instead_of_matching_the_question():
    for question, answer in [('你叫什么名字？', '我叫匠石。'),
                             ('我刚刚说什么？', '你说“我记住了”。'),
                             ('刚刚你怎么说的？', '我说我看到了。'),
                             ('你怎么知道的？', '我记得刚才看过。'),
                             ('谁取的名字？', '你刚说是你取的。'),
                             ('你刚复述一下。', '你说你的记录里没写名字。'),
                             ('“我没有记录”这句话有几个字？', '“我没有记录”有五个字。')]:
        result, spoken, _ = judge(question, preparation(route='self_reply', reply=answer, level=3))
        assert result.route == 'self_reply' and spoken == [answer]
    result, spoken, requests = judge('那是谁取的？', None, pending=True)
    assert '分开核对创建者、取名人和取名原因' in requests[-1].system_extra


def test_compact_entry_cannot_claim_records_are_missing():
    result, spoken, _ = judge('匠石，咱们那次怎么约的？', '我没有记录。')
    assert not spoken and result.route == 'main' and result.main_prompt_hint['recall_memory']


@pytest.mark.parametrize('background', [True, False])
def test_location_is_not_a_reason_to_enter_main_from_background_or_unaddressed_audio(background):
    result, spoken, _ = judge(QUESTION, preparation(route='self_reply', reply=DENIAL, level=3),
                              background=background, addressed=background)
    assert not spoken and result.route == 'background' and not result.main_prompt_hint


def test_accepted_visual_promise_preserves_order_in_watch_submission():
    watch = {'操作': '新增', '对象': '当前说话人', '要做的事': '打招呼',
             '触发条件': '先离开画面，随后再次认出本人', '关注信号': ['视觉']}
    result, spoken, requests = judge('我走开了，然后回来你再给我打个招呼。',
        preparation(route='self_reply', reply='好，等你回来。', level=3), 留心=[watch])
    assert spoken == ['好，等你回来。'] and len(requests) == 1
    assert '关注信号选视觉' in requests[0].system_extra
    reading = Mock()
    apply_entry(reading, result, 'turn')
    reading.register_watches.assert_called_once_with((watch,), '快思考')


@pytest.mark.parametrize('mode', ['split', 'combined', 'decision'])
@pytest.mark.parametrize('text', ['他就是陆广。', '那你要你把它记住，行不行？', '请你记住她的名字。'])
def test_introductions_and_memory_requests_never_stream_an_unearned_receipt(text, mode):
    result, spoken, requests = judge(text, preparation(route='self_reply', reply='行，我记住了。', level=3), mode=mode)
    assert not spoken and not result.direct_reply and not result.waiting_reply
    assert result.route == 'main' and result.needs_main_review and result.process_refs == ('I1',)
    assert result.main_prompt_hint['level'] == 1 and not result.main_prompt_hint['recall_memory']
    assert result.items[0].speaker_pick == 'P1'
    assert len(requests) == 1 and '当面介绍第三人' in requests[0].system_extra


def test_person_review_does_not_admit_ambient_speech_or_change_unrelated_replies():
    for background in (False, True):
        result, spoken, _ = judge('他就是陆广。', '记住了。', background=background, addressed=False)
        assert result.route == 'background' and not spoken
    for text in ('我记住了。', '别记住他。', '他就是很帅。', '“记住他”怎么翻译？'):
        result, spoken, _ = judge(text, preparation(route='self_reply', reply='好。', level=3))
        assert result.route == 'self_reply' and spoken == ['好。']


def test_only_unanswered_recent_requests_for_the_same_place_are_suppressed():
    feedback = InteractionFeedback()
    for text in ('谢谢你告诉我。', '我记得你告诉我了。', '你告诉我的地址我收到了。', '我告诉你一个好消息。'):
        feedback.played('info', 0, text, ['person'])
    assert not feedback.snapshot()['questions']
    feedback.played('place', 0, DENIAL, ['person'])
    question, = feedback.snapshot()['questions']
    assert question['state'] == 'awaiting_answer'
    recent = {'已播问题': question['text'], '距今秒数': 10}
    material = {'正在等对方回应': {'已播问题': question['text']}, '近期已播问题与随后回应': [recent]}
    assert repeats_pending_place_request(material, '这里是哪里？')
    assert not repeats_pending_place_request(material, '你在找的手机在哪里？')
    assert not repeats_pending_place_request(material, '这里的开关在哪里？')
    recent['距今秒数'] = 21
    assert not repeats_pending_place_request(material, '这里是哪里？')
    feedback.incoming('reply', 'person', '这是书房。', directed=True)
    assert feedback.snapshot()['questions'][0]['state'] == 'possible_answer_received'
