"""Exercise voice routing and prompt presentation against an isolated room gallery."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.situation import field_places, place_segments
from jshi.situation.place_read import room_recall_request, sight_scope
from jshi.subject.situation import situation_material
from jshi.voice.interaction import remember_previous
from jshi.voice.jev_combined import entry_field
from jshi.voice.jev import VoiceJEV
from tests.test_jev_place_recall import Stream, judge, preparation
from tests.test_jev_split_modes import entry
from tests.test_place_archive_evidence import SUBJECT, observe, version
from tests.test_place_read_boundaries import reading, state
from tests.test_place_reference_growth import confirm, room, store

ASK = '你现在认识这个房间吗？'
OTHER = '还有你知道这个房间还有别的东西吗？'
REMEMBER = '记住，下次我问你，我，我希望你记得。'
BAD = preparation(route='self_reply', reply='我不认识。', level=3)


@pytest.mark.parametrize('words', [ASK, OTHER, '这间屋子你还认得吗？', '除了这些，除了这些我之前带你看过别的了。'])
@pytest.mark.parametrize('mode', ['combined', 'split', 'decision'])
def test_recall_protected_even_when_room_has_a_name(words, mode):
    assert room_recall_request(words) and not sight_scope(words)
    result, early, requests = judge(words, BAD, mode=mode, place='已确认（书房）')
    assert result.route == 'main' and result.main_prompt_hint['recall_memory']
    assert not result.direct_reply and not early and len(requests) == 1


@pytest.mark.parametrize('words', [ASK, OTHER, REMEMBER])
def test_background_never_enters_dialogue(words):
    result, early, _ = judge(words, BAD, mode='combined', background=True, addressed=False)
    assert result.route == 'background' and not early


@pytest.mark.parametrize('mode', ['combined', 'split', 'decision'])
def test_missing_referent_keeps_previous_context_for_main(mode):
    result, early, requests = judge(REMEMBER, BAD, mode=mode, decision_reason='要求记住说话人')
    assert not early and result.route == 'main' and not result.direct_reply
    assert len(requests) == 1 and result.main_prompt_hint['level'] == 1
    assert '说话人' not in result.decision_reason and '刚才所见' in result.decision_reason
    assert '要求记住说话人' in result.model_raw


@pytest.mark.parametrize('words', ['你记得他的名字吗？', '记住了。', '我记住了。', '别记住。', '“记住”怎么翻译？', '还有什么？',
                                  '你现在能看到这个房间里还有别的东西吗？', '你知道我朋友的房间吗？'])
def test_no_implicit_reference_in_other_questions(words):
    assert not remember_previous(words) and not room_recall_request(words)


def gallery(db, *, independent=True, named=True):
    target = room(db) if named else field_places.new_unit(db, SUBJECT, category='房间', anchor='study')
    home = field_places.new_unit(db, SUBJECT, category='住宅')
    field_places.bind(db, SUBJECT, home, '甲家', [1])
    field_places.bind(db, SUBJECT, target, '', [1], parent=home, relation='inside')
    sibling = room(db, 'other')
    field_places.bind(db, SUBJECT, sibling, '', [1], parent=home, relation='inside')
    observe(db, 1, text='绿窗帘旁有金属架。', session='previous', extra={'independent_view': independent})
    confirm(db, 1, target)
    observe(db, 3, text='客厅有电视。', session='elsewhere', color='blue', extra={'independent_view': True})
    confirm(db, 3, sibling, statement=4)
    observe(db, 5, text='只见门和插座。', color='red', extra={'independent_view': True})
    place_segments.recognize(db, SUBJECT, 5, 'study')
    version(db, [5])


@pytest.mark.parametrize('named', [True, False])
def test_only_audited_room_reaches_both_requests_as_history(store, named):
    with store._transaction(write=True) as db:
        gallery(db, named=named)
        db.execute("update field_place_observations set original=original||' 当时有人穿黑色外套。' where input_id=1")
    snap = store.current(SUBJECT, 's', room_history=True)
    snap['view_limit'] = 2000
    fast = entry_field(reading(snap, OTHER))
    current = replace(state(snap, '甲：' + OTHER), input_items=({'source': 'audio', 'text': OTHER},))
    slow = situation_material(SimpleNamespace(), current)
    model = Stream([entry(preparation=BAD)])
    batch = [dict(n=1, who='P1', text=OTHER, source='voice', _has_speech_observation=True)]
    result = VoiceJEV(model, mode='combined', fallback_models=[]).decide_batch(
        SUBJECT, batch, [], {'state':'completed', '_situation_material':fast})
    assert result.route == 'main' and not result.model_error
    for body in (model.requests[0].input_text, slow):
        assert '房间历史参照（非本帧）' in body and '视觉暂认' in body
        assert '绿窗帘旁有金属架' in body and '客厅有电视' not in body
        assert 'private-frame-' not in body and '黑色外套' not in body
    assert 'past_room_views' not in store.current(SUBJECT, 's')['field_state']
    for words in ('这个房间现在有什么？', '你现在看得到金属架吗？', '你刚才看见什么？'):
        assert '绿窗帘' not in str(reading(snap, words))
        assert '绿窗帘' not in situation_material(SimpleNamespace(), state(snap, words))
    with store._transaction(write=True) as db:
        db.execute("delete from field_frames where frame='private-frame-1'")
    assert 'past_room_views' not in store.current(SUBJECT, 's', room_history=True)['field_state']


def test_no_mixed_view_description_or_knowledge_from_same_residence(store):
    with store._transaction(write=True) as db:
        gallery(db, independent=False)
    assert 'past_room_views' not in store.current(SUBJECT, 's', room_history=True)['field_state']
