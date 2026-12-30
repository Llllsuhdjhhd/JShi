"""A residential address is testimony. It does not establish a camera visit."""
import json

import pytest

from jshi.situation import field_journal, place_segments
from tests.test_place_grounding import finding, live, submit  # noqa: F401
from tests.test_place_segments import see, tell, played


def _decision(live, frame, at, words):
    with live.store._transaction() as db:
        row = db.execute('select * from field_inputs where captured=?', (at,)).fetchone()
        assert field_journal.speaker_words(row) == words
        assert not place_segments.owner(db, 'stone', frame)['room']
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()
        assert not db.execute("select 1 from field_facts where kind='疑问' and active=1").fetchone()
        meta = json.loads(row['meta'])
        assert not meta.get('home_confirmed')
        # A valid event in this same batch must still be able to cite the
        # spoken words, without treating the address as a confirmed visit.
        item = dict(类别='经过', 操作='新增', 原话作用='说明或确认', 对方原话=words)
        event = field_journal._ground_dialogue_change(item, [row], row)
        assert event['选中原句'][0]['原句'] == words
        return meta['place_decision']


@pytest.mark.parametrize('words,quote,place,scope', [
    ('呃，我是告诉你在我家在哪里？我家在杭州。', '我家在杭州', '杭州', '待核'),
    ('我们家在南京。', '南京', '南京', '眼前'),
    ('我的住址是南宁市青秀区。', '我的住址是南宁市青秀区', '青秀区', '眼前'),
    ('我住在青岛。', '我住在青岛', '青岛', '待核'),
])
def test_address_does_not_ground_room_or_create_visual_question(live, words, quote, place, scope):
    frame = see(live, 1)
    tell(live, 2, words)
    submit(live, finding(quote, scope=scope, name=place, noun=place, home='本人家'))
    decision = _decision(live, frame, 2, words)
    assert decision['scope'] == '仅提及' and decision['quote'] == quote
    assert not {'pending', 'question', 'target'}.intersection(decision)


def test_address_short_reply_needs_recent_played_address_question(live):
    frame = see(live, 1)
    played(live, 2, text='那具体是哪个区，还是哪一片？')
    words = '嗯，龙华区，你知道吗？'
    tell(live, 3, words)
    submit(live, finding('龙华区', scope='待核', noun='龙华区', name='龙华区'))
    decision = _decision(live, frame, 3, words)
    assert decision['scope'] == '仅提及' and 'question' not in decision


@pytest.mark.parametrize('words,quote,name', [
    ('我家在南京，这间是书房。', '这间是书房', '书房'),
    ('这个房间叫杭州。', '这个房间叫杭州', '杭州'),
    ('这里是休息区。', '这里是休息区', '休息区'),
    ('我住在这里，这就是我的卧室。', '我住在这里，这就是我的卧室', '卧室'),
])
def test_specific_current_place_is_not_an_address(live, words, quote, name):
    frame = see(live, 1)
    tell(live, 2, words)
    submit(live, finding(quote, scope='眼前', noun='房间' if '房间' in quote else name, name=name))
    with live.store._transaction() as db:
        assert place_segments.owner(db, 'stone', frame)['room_name'] == name


@pytest.mark.parametrize('condition', ['no_receipt', 'different_question', 'room_area', 'stale', 'interrupted'])
def test_suffix_alone_does_not_cancel_a_room_question(live, condition):
    see(live, 1)
    question = {'different_question': '你说的是什么地方？', 'room_area': '屋内这里是哪个区域？'}
    played(live, 2, actual=condition != 'no_receipt', text=question.get(condition, '你家在哪个区？'))
    if condition == 'interrupted':
        tell(live, 3, '等一下。')
    at = 40 if condition == 'stale' else 4
    tell(live, at, '休息区。')
    submit(live, finding('休息区', scope='待核', noun='休息区',
                         key='E2' if condition in ('no_receipt', 'interrupted') else 'E1'))
    with live.store._transaction() as db:
        decision = json.loads(db.execute(
            'select meta from field_inputs where captured=?', (at,)).fetchone()[0])['place_decision']
        assert decision['pending'] == '所指待核' and '休息区' in decision['question']


@pytest.mark.parametrize('words', ['我家就在这里。', '这里是我家，我家在南京。'])
def test_current_home_is_not_just_a_residence_mention(live, words):
    frame = see(live, 1)
    tell(live, 2, words)
    submit(live, finding(words, noun='家', relation='仅住宅', home='本人家'))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', frame)
        assert owner['home'] and not owner['room']
