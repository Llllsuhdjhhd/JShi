"""Question references must match the answer itself and its attributed evidence."""
import json

import pytest

from jshi.sayhello.visual import question_link
from jshi.situation import field_journal as journal
from jshi.voice.situation import Evidence
from tests.test_field_speaker_attribution import inputs
from tests.test_place_grounding import live
from tests.test_sayhello_field_loop import filed


CUP = 'lux手部未入镜，此前提到的白色纸杯是否仍在手中？'


def question(live, *, text=CUP, owner='lux与纸杯'):
    with live.store._transaction(write=True) as db:
        db.execute("""insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,sources,active)
                      values(7,'stone','s',1,'疑问',?,?,'',10,'[]',1)""", (owner, text))


def feedback(live, refs, content, *, remaining='', source='快思考', section='近期经过'):
    with live.store._transaction() as db:
        state = journal.snapshot(db, 'stone', 's')
    frozen = journal.questions(state, {}, 3000)
    code, = frozen['context']
    row = {'类型': '回答', '问题': code, '内容': content, '记入': section,
           '场版本': state['version'], '新证据': list(refs),
           **({'进度':'部分解决', '仍待解':remaining} if remaining else {'进度':'已解决'})}
    live.feedback('stone', 's', source, 'evt', {'field_state': state}, frozen, refs, [row])
    return [json.loads(r['meta']) for r in inputs(live)]


def voice(text, person='OBJ-lux', at=13):
    return Evidence('u1', at, people=(person,), text=text)


@pytest.mark.parametrize('source', ['快思考', '慢思考'])
def test_room_confirmation_does_not_answer_an_unrelated_object_question(live, source):
    question(live)
    # Replay the actual ASR and JEV decision. The only mention of the cup is in the missing detail.
    words = '呃，对，就是这件，而且我刚刚也跟你说过。'
    refs = {'I1': voice(words), 'V1': Evidence('view', 12, visual=True, text='室内，一人看向镜头'),
            'D8': Evidence('old', 11, visual=True, text='手部未入镜，白色纸杯是否仍在手中待核')}
    data = feedback(live, refs, 'lux确认所指就是这间堆杂物的小房间',
                    remaining='白色纸杯当前是否在手仍未确认', source=source)
    assert len(data) == 1 and 'feedback' not in data[0]
    assert data[0]['speaker_words'] == words
    assert data[0]['speaker_object'] == 'OBJ-lux' and data[0]['evidence'] == ['u1']
    # If a second reader returns the same words, keep the single original.
    again = feedback(live, refs, '这间房放电脑', source=source)
    assert again == data


@pytest.mark.parametrize('words,summary', [
    ('这是我的卧室。', '纸杯还拿在手上。'),
    ('我在卧室。', 'lux在卧室。'),
    ('白色纸杯是否仍在我手中？', '纸杯还在手中。'),
    ('白色纸杯还在手里吗。', '纸杯还在手中。'),
    ('纸杯还在不在', '纸杯还在手中。'),
    ('我在卧室。你为什么对纸杯感兴趣？', '纸杯还在手中。'),
    ('看不清纸杯还在不在。', '纸杯在手中。'),
    ('我没有拿着纸杯。', 'lux拿着纸杯。'),
    ('对。', '纸杯还在手里。'),
    ('不是。', '纸杯不在手里。'),
])
def test_unrelated_or_unbound_speech_cannot_close_a_question(live, words, summary):
    question(live)
    data = feedback(live, {'I1':voice(words)}, summary)
    assert not any('feedback' in r for r in data)
    if '卧室' not in words and words.endswith(('？', '吗。','在不在')):
        assert not data


@pytest.mark.parametrize('words,summary,remaining', [
    ('白色纸杯在我手里。', '纸杯还在手上。', ''),
    ('纸杯还在我手里。你怎么问这个？', '纸杯还在手上。', ''),
    ('我没拿着纸杯。', '纸杯不在手里。', ''),
    ('纸杯是我的。', '纸杯属于lux。', '是否还拿在手里？'),
])
def test_named_object_answer_or_partial_clue_survives(live, words, summary, remaining):
    question(live)
    row, = feedback(live, {'I1': voice(words)}, summary, remaining=remaining)
    assert row['feedback']['target'] == 7
    assert row['feedback']['kind'] == ('部分解决' if remaining else '已解决')
    assert row['feedback']['新证据原话'] == [words]


def test_current_visual_evidence_can_answer_without_speech(live):
    question(live)
    row, = feedback(live, {'V1': Evidence('view', 13, visual=True, text='右手拿着白色纸杯。')},
                    '纸杯在右手。')
    assert row['feedback']['新观察'] == ['右手拿着白色纸杯。']


@pytest.mark.parametrize('words,answer,person,at,valid', [
    ('对。','纸杯在手里。','OBJ-lux',13,True),
    ('不是。','纸杯不在手里。','OBJ-lux',13,True),
    ('不是。','纸杯在手里。','OBJ-lux',13,False),
    ('对。','纸杯在手里。','OBJ-other',13,False),
    ('对。','纸杯在手里。','OBJ-lux',44,False),
    ('对。','房间就是杂物间。','OBJ-lux',13,False),
    ('这是卧室。','这是卧室。','OBJ-lux',13,False),
    ('没错。','纸杯还在手里。','OBJ-lux',13,True),
    ('纸杯吗？','纸杯在手里。','OBJ-lux',13,False),
])
def test_short_answers_need_the_matching_completed_playback(live, tmp_path, words, answer, person, at, valid):
    coordinator, _, _, opp = filed(live, tmp_path)
    with live.store._transaction(write=True) as db:
        db.execute('update field_facts set owner=?,text=? where id=7', ('lux与纸杯', CUP))
    live.record_dialogue_turn('stone', 's', 'delivery', 12, playback_confirmed=True,
                              reply_text=CUP, field_question=question_link(opp))
    data = feedback(live, {'I1': voice(words, person=person, at=at)}, answer)
    assert any('feedback' in r for r in data) == valid
    assert bool(coordinator.registry.get(opp.opportunity_id).meta.get('field_reply_ref')) == valid
