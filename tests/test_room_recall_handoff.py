"""Exercise voice routing and prompt presentation against an isolated room gallery."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.situation import field_places, place_segments
from jshi.situation.place_read import room_recall_request, sight_scope
from jshi.subject import SubjectProcess
from jshi.subject.situation import situation_material
from jshi.voice.interaction import remember_previous
from jshi.voice.jev_combined import entry_field
from jshi.voice.jev import VoiceJEV
from tests.test_jev_place_recall import Stream, judge, preparation
from tests.test_jev_split_modes import entry
from tests.test_current_view_evidence import camera
from tests.test_main_situation import utterance
from tests.test_place_archive_evidence import SUBJECT, observe, version
from tests.test_place_read_boundaries import reading, state
from tests.test_place_reference_growth import confirm, room, store
from tests.test_write_zone_split import ReplyModel, runtime

ASK = '你现在认识这个房间吗？'
OTHER = '还有你知道这个房间还有别的东西吗？'
SPOKEN = '嗯，你知道我这个房间里面还有别的什么东西吗？'
REPHRASED = '啊，等一下，我的意思是你记得这个房间还有什么别的东西吗？'
REMEMBER = '记住，下次我问你，我，我希望你记得。'
BAD = preparation(route='self_reply', reply='我不认识。', level=3)


@pytest.mark.parametrize('words', [ASK, OTHER, SPOKEN, REPHRASED, '呃，我是问，您还记得我这间屋里有什么吗？',
                                  '这间屋子你还认得吗？', '除了这些，除了这些我之前带你看过别的了。'])
@pytest.mark.parametrize('mode', ['combined', 'split', 'decision'])
def test_recall_protected_even_when_room_has_a_name(words, mode):
    assert room_recall_request(words) and not sight_scope(words)
    result, early, requests = judge(words, BAD, mode=mode, place='已确认（书房）')
    assert result.route == 'main' and result.main_prompt_hint['recall_memory']
    assert not result.direct_reply and not early and len(requests) == 1


@pytest.mark.parametrize('mode', ['combined', 'split', 'decision'])
def test_missing_search_terms_follow_the_room_question(mode):
    for question, expected in [(SPOKEN, '陈设'), (REPHRASED, '布局'), (ASK, '地点')]:
        result, _, _ = judge(question, preparation(), mode=mode, place='已确认（书房）')
        assert expected in result.main_prompt_hint['recall_query']
    explicit = preparation(recall_memory=True, recall_query='上次指过的柜子')
    result, _, _ = judge(SPOKEN, explicit, mode=mode)
    assert result.main_prompt_hint['recall_query'] == '上次指过的柜子'


def test_furnishings_in_an_unselected_utterance_do_not_redirect_location_recall():
    items = [dict(i=n, person=f'P{n}', certainty='confirmed', why='已确认') for n in (1, 2)]
    model = Stream([entry(preparation=preparation(), items=items)])
    batch = [dict(n=n, who=f'P{n}', source='voice', text=words) for n, words in enumerate([ASK, SPOKEN], 1)]
    result = VoiceJEV(model, mode='combined', fallback_models=[]).decide_batch(
        SUBJECT, batch, [], {'state':'completed', 'interaction_origin': {'basis':'已有明确交谈'}})
    assert result.process_refs == ('I1',)
    assert '地点' in result.main_prompt_hint['recall_query']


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
                                  '不，我没问你记得这个房间吗？', '我不是问你记得这个房间还有哪些东西吗？',
                                  '“我的意思是你记得这个房间还有哪些东西吗？”这句怎么翻译？',
                                  '他说，我的意思是你记得这个房间还有哪些东西吗？',
                                  '嗯，你记得我家另一个房间有什么吗？', '我想问的是这个房间现在有哪些东西？',
                                  '你看一看我这个房间还有什么别的东西吗？', '你知道隔壁房间里还有别的什么东西吗？',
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


@pytest.mark.parametrize('words', [OTHER, SPOKEN, REPHRASED])
@pytest.mark.parametrize('named', [True, False])
def test_only_audited_room_reaches_both_requests_as_history(store, named, words):
    with store._transaction(write=True) as db:
        gallery(db, named=named)
        db.execute("update field_place_observations set original=original||' 当时有人穿黑色外套。' where input_id=1")
    snap = store.current(SUBJECT, 's', room_history=True)
    snap['view_limit'] = 2000
    fast = entry_field(reading(snap, words))
    current = replace(state(snap, '甲：' + words), input_items=({'source': 'audio', 'text': words},))
    slow = situation_material(SimpleNamespace(), current)
    model = Stream([entry(preparation=BAD)])
    batch = [dict(n=1, who='P1', text=words, source='voice', _has_speech_observation=True)]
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


@pytest.mark.parametrize('words, recall', [(SPOKEN, True), (REPHRASED, True), ('嗯，我这个房间里现在有什么？', False)])
def test_attributed_handoff_uses_the_selected_question_for_recall_and_media(tmp_path, camera, monkeypatch, words, recall):
    from jshi.core.envelope import InputPart
    from jshi.models.prompt import build_user

    requests = []
    class Thinking(ReplyModel):
        def generate(self, request):
            requests.append(build_user(request))
            return super().generate(request)

    stub, _ = camera
    model = Thinking()
    initial, repo = runtime(tmp_path, model, None)
    process = SubjectProcess(repo, initial.identities, model, vision=stub.vision)
    stub.vision.field_organizer.close()
    with process.situation._transaction(write=True) as db:
        gallery(db)
    selected = utterance('s', words)
    rendered = f'1. P1（甲）：{words}\nJEV 初判：人物归属见标注；主认知结合交往材料决定是否及如何回应。'
    envelope = replace(selected, source='microphone', parts=(InputPart('text', rendered),))
    asked = []
    recall_media = process._recall_media
    def observe_recall(current, photos):
        asked.append(current.recall_memory)
        return recall_media(current, photos)
    monkeypatch.setattr(process, '_recall_media', observe_recall)
    process.experience(SUBJECT, rendered, envelope=envelope, defer_write=True)
    assert asked == ([True] if recall else [])
    assert ('绿窗帘旁有金属架' in requests[-1]) is recall
    assert '客厅有电视' not in requests[-1]
