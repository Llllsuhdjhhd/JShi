"""Current-turn commitments and the playback evidence needed by both entries."""
from types import SimpleNamespace
from time import time

import pytest

from jshi.app.voice_scene_response import VoiceSceneResponseMixin, _ordinary_contact
from jshi.sayhello.newcomer import newcomer_greeting
from jshi.voice.conditional_greeting import arrival_request, newcomer_watch
from jshi.voice.jev import VoiceJEV
from tests.test_jev_place_recall import Stream
from tests.test_jev_split_modes import entry


REQUEST = '等一下，有另外一个，另外一个人进来，你跟他打个招呼怎么样？'


def decide(words=REQUEST, *, field=True, context=(), answer=None, **extra):
    draft = answer or entry(control='keep', preparation={'route': 'self_reply', 'reply': '好，你好，新来的朋友。'})
    gate = VoiceJEV(Stream([draft]), mode='combined', fallback_models=[])
    batch = [dict(n=1, who='P1', text=words, source='voice', _has_speech_observation=True,
                  joint_evidence={'confirmation': {'p': 'P1'}},
                  candidates=[dict(who='P1', source='personal_classifier', score=1.)])]
    delivery = {'state': 'completed', 'short_chat': {'allowed': True, 'scope': 'person', 'person_code': 'P1'},
                'conversation': list(context), **extra}
    if field:
        delivery['_situation_material'] = {'环境场版本': 7, '本轮可引用材料': ['I1'],
                                         '当前环境场': {'未解疑问': {}, '当前留心事项': {}}}
    early = []
    result = gate.decide_batch('stone', batch, [], delivery, on_spoken=early.append)
    assert not result.model_error and not result.routing_error, result.stage_records
    return result, early, gate.model.requests[0]


def test_scheduled_greeting_does_not_say_hello_or_record_the_forecast_as_an_observation():
    answer = entry(control='keep', preparation={'route': 'self_reply', 'reply': '好，你好，新来的朋友。'},
                   反馈=[{'类型': '现场陈述', '摘录': '有人进来，请匠石跟对方打招呼。', '场版本': 7, '新证据': ['I1']}])
    result, early, _ = decide(answer=answer)
    assert not early and not result.field_feedback
    assert result.route == 'self_reply' and '等' in result.direct_reply and '你好' not in result.direct_reply
    action, = result.watch_updates
    assert action['操作'] == '新增' and '编号' not in action
    assert newcomer_greeting(dict(owner=action['对象'], goal=action['要做的事'],
                                  condition=action['触发条件'], trigger_kinds=action['关注信号']))


def test_schedule_with_an_unrelated_held_answer():
    answer = entry(control='keep', work_updates={'W4': 'hold'}, work_target='',
                   work_coverage={'W4': {'scope': 'none'}},
                   preparation={'route': 'self_reply', 'reply': '好，你好，新来的朋友。'})
    result, early, _ = decide(answer=answer, state='thinking', slow_work={'W4': {}})
    assert result.route == 'self_reply' and not early and result.work_updates == {'W4': 'hold'}
    assert len(result.watch_updates) == 1 and not result.work_coverage


@pytest.mark.parametrize('words', ['等他进来给他打个招呼。', '等小张进来你再跟他打招呼。',
                                   '等一下有人进来，你别跟他打招呼。', '等有人进来，先问名字，再跟他打招呼。'])
def test_ambiguous_or_negative_requests_cannot_turn_into_generic_watches(words):
    result, early, _ = decide(words)
    assert not early and not result.direct_reply and not result.watch_updates
    assert result.route == 'main'


def test_no_watch_capability_or_permission_no_promise():
    for opts in ({'field': False}, {'short_chat': {'allowed': False}}):
        result, early, _ = decide(**opts)
        assert not early and not result.watch_updates and not result.direct_reply
        assert result.route == 'main'


def test_declining_a_future_greeting_cannot_leave_a_model_generated_promise():
    draft = entry(control='keep', preparation={'route': 'self_reply', 'reply': '好，我会打招呼的。'},
                  留心=[newcomer_watch()])
    result, early, _ = decide('等下有人进来，别跟他打招呼。', answer=draft)
    assert result.route == 'main' and not result.watch_updates
    assert not result.direct_reply and not result.waiting_reply and not early


def test_polar_request_is_not_a_negation():
    assert arrival_request('等有人进来，你跟他打招呼好不好？') == 'newcomer'
    assert arrival_request('一会儿有人进来，你能不能跟他打个招呼？') == 'newcomer'
    assert arrival_request('等有人进来，你不能跟他打招呼。') == 'review'


def test_greeting_now_is_not_held_for_another_arrival():
    assert not arrival_request('人已经进来了，跟他打个招呼。')
    result, early, _ = decide('你打个招呼。')
    assert result.direct_reply and early == [result.direct_reply] and not result.watch_updates


def test_recent_played_question_survives_crowded_context_without_making_up_unplayed_speech():
    now = time() * 1000
    words = '你手上那个白色纸杯还在吗？'
    question = {'who': '匠石', 'text': words, 'at': now-26000, 'basis': '已播'}
    recent = {'who': '匠石', 'text': '有什么可以帮你的？', 'at': now-3000, 'basis': '已播'}
    crowded = [{'who': 'P1', 'text': '现场交谈' * 18, 'at': now-i*1000, 'basis': '收到的原话'} for i in range(1,21)]
    for basis, count in [('已播', 1), ('已生成但未确认播出', 0)]:
        _, _, request = decide('啊？你怎么对我白色纸杯感兴趣了？',
                               context=[dict(question, basis=basis), *crowded, recent])
        assert request.input_text.count(words) == count and recent['text'] in request.input_text


def test_old_passive_snapshot_cannot_answer_an_already_answered_followup():
    c = SimpleNamespace(played_history=[dict(at=41336, reply_id='played')],
                        reply_epochs={'played':'turn'}, answer_status={'turn':'completed'},
                        reply_input_ids={'turn':['input']}, _is_waiting_ack=lambda key: False)
    check = VoiceSceneResponseMixin._answered_since_sample
    assert check(c, 41.122)
    assert not check(c, 43.155)
    c.answer_status['turn'] = 'playing'
    assert not check(c, 41.122)
    c.answer_status['turn'] = 'completed'
    c._is_waiting_ack = lambda key: True
    assert not check(c, 41.122)
    ordinary = dict(source='visual_contact', urgent=False, presence_change=False, return_key='',
                    place_target='', review_anchor='', opportunities=())
    assert _ordinary_contact([SimpleNamespace(**ordinary)])
    for changes in (dict(presence_change=True), dict(urgent=True), dict(review_anchor='frame'),
                    dict(opportunities=[SimpleNamespace(source_kind='watch')]),
                    dict(opportunities=[SimpleNamespace(source_kind='field')])):
        assert not _ordinary_contact([SimpleNamespace(**(ordinary | changes))])
