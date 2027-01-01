"""The live organizer, speaker/receipt ledger and gallery, with controlled model outputs."""
import json
import pytest

from jshi.situation import field_journal, field_places, place_segments, place_view_audit
from tests.test_field_speaker_attribution import engine, inputs
from tests.test_place_segments import see, tell, played
from tests.test_place_recall_independence import picture


def finding(words, scope='眼前', noun='房间', name='', home='沿用', relation='本处',
            code='无', terms=(), key='E1', naming=None):
    return {'发言':key, '原话':words, '换处原话':'句1' if relation == '另一处' else '', '指向':scope, '场所名词':noun, '称呼':name, '住宅':home,
            '称呼作用': naming or ('名称' if name else '无'), '关系':relation, '回指图':code, '参照词':list(terms)}


@pytest.fixture
def live(tmp_path):
    calls = []
    def ask(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_field'
        assert 'OBJ-' not in str(material) and 'input-' not in str(material)
        calls.append((material, response_schema))
        answer = {k:[{'操作':'不写','依据':[k]}] for k in material['新材料']}
        if '地点指认' in response_schema['schema']['properties']:
            keys = response_schema['schema']['properties']['地点指认']['properties']
            answer['地点指认'] = {k:{'指向':'无指认'} for k in keys}
            for c in ask.claims:
                answer['地点指认'][c['发言']] = ({'指向':'仅提及'} if c['指向']=='仅提及'
                                             else {k:v for k,v in c.items() if k!='发言'})
        return answer
    ask.claims = []
    worker = engine(tmp_path, ask)
    worker.calls = calls
    worker.original = lambda _, k: picture(left=k=='f1', top=k=='f4')
    return worker


def submit(worker, *findings):
    worker.ask.claims = findings
    worker._settle('stone', [r for r in inputs(worker) if r['source']=='交谈陈述'])


def test_first_picture_and_containment_from_spoken_words(live):
    first = see(live, 1)
    played(live, 2, text='这里叫什么、又是哪一间，你知道的话告诉我？')
    other = see(live, 3, place_relation='same')
    words = '嗯，这是我家呀，这个是其中一个房间。'
    tell(live, 4, words)
    with live.store._transaction() as db:
        assert not field_places.current_visit(db,'stone','s',4)
    submit(live, finding(words, '回答已播问题', home='本人家'))
    assert len(live.calls)==1 and live.calls[0][0]['新材料']['E1']['已播地点问题']
    with live.store._transaction() as db:
        a = field_places.current_visit(db,'stone','s',4)
        assert a['home_name']=='lux家' and a['room'] and not a['room_name']
        assert place_segments.owner(db,'stone',first)['room']==a['room']
        assert not place_segments.owner(db,'stone',other)['room']
        assert [r['frame'] for r in place_view_audit.references(db,'stone') if not r['reasons']]==['f1']
        assert db.execute('select reply from field_place_answers').fetchone()[0]
    words = '但这个确实是一个小房间。'
    tell(live, 5, words)
    submit(live, finding(words, noun='小房间', name='小房间'))
    second = see(live, 6, marker=2)
    words = '这个是另外一个小房间。'
    tell(live, 7, words)
    submit(live, finding(words, relation='另一处'))
    material, schema = live.calls[-1]
    assert material['新材料']['E1']['原描述'] == words
    branches = schema['schema']['properties']['地点指认']['properties']['E1']['anyOf']
    assert branches[1]['properties']['换处原话']['enum'] == ['', '句1']
    with live.store._transaction() as db:
        b = field_places.current_visit(db,'stone','s',7)
        assert b['home']==a['home'] and b['room']!=a['room']
        assert field_places.different(db, 'stone',a['room'],b['room'])
        assert place_segments.owner(db,'stone',second)['room']==b['room']


@pytest.mark.parametrize('relation', ['本处', '仅住宅', '同一处'])
@pytest.mark.parametrize('noun,label', [('家', ''), ('家', '家'), ('我家', '家'), ('', '我家')])
def test_model_repeating_the_household_noun_does_not_create_a_child_home(live, relation, noun, label):
    target = see(live, 1)
    tell(live, 2, '这是我家呀。')
    submit(live, finding('这是我家呀。', noun=noun, name=label, relation=relation, home='本人家'))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        assert owner['home'] and not owner['room']
        assert db.execute("select count(*) from field_profiles where kind='place'").fetchone()[0] == 1
        meta = json.loads(db.execute('select meta from field_inputs where captured=2').fetchone()[0])
        assert meta['home_confirmed'] and meta['place_decision']['naming'] == '无'


def test_household_terms_must_still_come_from_the_quoted_statement(live):
    see(live, 1)
    tell(live, 2, '这是我家。')
    submit(live, finding('这是我家。', noun='家', name='住宅', home='本人家'))
    with live.store._transaction() as db:
        assert not db.execute("select 1 from field_place_visits").fetchone()
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()


def test_home_statement_keeps_confirmed_room_and_its_generic_category(live):
    target = see(live, 1)
    tell(live, 2, '这是我家的一个房间。')
    submit(live, finding('这是我家的一个房间。', name='家', home='本人家'))
    tell(live, 3, '这就是我家呀，我之前跟你说了。')
    submit(live, finding('这就是我家呀', noun='家', name='家', home='本人家'))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        room = field_places.unit(db, 'stone', owner['room'])
        assert owner['home_name'] == 'lux家' and not room['name'] and room['category'] == '房间'
        assert not db.execute("select 1 from field_place_bindings where place_unit=? and label<>''",
                              (room['id'],)).fetchone()


@pytest.mark.parametrize('scope,words', [
    ('指物', '壁橱的'), ('指物', '这个是一壁橱'), ('指物', '这是检票机。'),
    ('计划或邀请', '那我带你去看一下另一个房间，好不好？'),
    ('描述或提问', '壁橱看到了没有？'), ('描述或提问', '这间房间有点乱。')
])
def test_object_or_description_cannot_become_a_visit_even_with_stray_fields(live, scope, words):
    target = see(live, 1)
    tell(live, 2, words)
    submit(live, finding(words, scope=scope, noun=words, name=words))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', target)['room']
        assert not db.execute("select 1 from field_profiles where kind='place'").fetchone()
        decision = json.loads(db.execute("select meta from field_inputs where captured=2").fetchone()[0])['place_decision']
        assert decision['scope'] == '无指认' and decision['reason'] == scope


def test_change_reference_on_a_current_place_does_not_turn_an_invitation_into_a_visit(live):
    target = see(live, 1)
    tell(live, 2, '那我带你去看一下另一个房间，好不好？')
    submit(live, dict(finding('那我带你去看一下另一个房间'), 换处原话='句1'))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', target)['room']
        assert not db.execute('select 1 from field_place_visits').fetchone()


def test_ambiguous_request_cannot_replace_the_previous_clear_assertion(live):
    target = see(live, 1)
    tell(live, 2, '这是你现在所在的展厅。')
    tell(live, 3, '我加了一个展厅，请记住。')
    submit(live, finding('这是你现在所在的展厅。', noun='展厅'),
           finding('我加了一个展厅，请记住。', scope='待核', noun='展厅', key='E2'))
    with live.store._transaction() as db:
        assert place_segments.owner(db, 'stone', target)['room']
        assert db.execute('select count(*) from field_place_visits').fetchone()[0] == 1
        decision = json.loads(db.execute('select meta from field_inputs where captured=3').fetchone()[0])['place_decision']
        assert decision['pending'] == '所指待核' and '展厅' in decision['question']


@pytest.mark.parametrize('fault', ['none', 'other_noun', 'wrong_ref', 'terms', 'no_tour', 'not_literal',
                                   'negation', 'other_place', 'extra_words', 'wrong_label'])
def test_tour_can_complete_a_paused_quote_only_against_the_same_current_original(live, fault):
    see(live, 1, independent_view=True)
    target = see(live, 3, marker=2, independent_view=True)
    noun = '展厅' if fault == 'other_noun' else '小房间'
    head = '就这个不是一个，' if fault == 'negation' else '就这个是一个，'
    middle = {'other_place':'隔壁的', 'extra_words':'一个藏品丰富的'}.get(fault, '一个') + noun + '嘛？'
    end = '我带你在转到房间转一圈看一下。'
    tell(live, 4, head+middle+end)
    claim = finding(head, noun=noun, name='其他称呼' if fault == 'wrong_label' else noun,
                    code='景2' if fault == 'wrong_ref' else '景1', terms=['参照'] if fault == 'terms' else [])
    submit(live, dict(claim, 环看原话={'no_tour':'', 'not_literal':'带着你转了一圈'}.get(fault, end)))
    with live.store._transaction() as db:
        owner = place_segments.owner(db, 'stone', target)
        assert bool(owner['room']) == (fault in ('none', 'other_noun'))
        if owner['room']:
            unit = field_places.unit(db, 'stone', owner['room'])
            assert unit['category'] == noun and not unit['name']
            meta = json.loads(db.execute('select meta from field_inputs where captured=4').fetchone()[0])
            assert meta['place_decision']['quote'] == head+middle


@pytest.mark.parametrize('code,accepted', [
    ('句2', True), ('句1', False), ('句9', False), ('另外的', False), ('', False)
])
def test_change_reference_must_point_to_a_whole_clause_of_this_statement(live, code, accepted):
    see(live, 1)
    tell(live, 2, '这是一个展厅。')
    submit(live, finding('这是一个展厅', noun='展厅'))
    target = see(live, 3, marker=2)
    words = '刚才是路过，眼前是另外一个展厅。'
    tell(live, 4, words)
    submit(live, dict(finding('眼前是另外一个展厅', noun='展厅', relation='另一处'), 换处原话=code))
    material, schema = live.calls[-1]
    assert material['新材料']['E1']['原描述'] == {'句1':'刚才是路过，', '句2':'眼前是另外一个展厅。'}
    assert '展厅' not in json.dumps(schema, ensure_ascii=False)
    with live.store._transaction() as db:
        assert bool(place_segments.owner(db, 'stone', target)['room']) == accepted
        assert bool(db.execute("select 1 from field_place_statements where other=1").fetchone()) == accepted


@pytest.mark.parametrize('case',['no_model_finding','speaker','quote','mention','missing_receipt','wrong_label','person'])
def test_cannot_register_from_regex_or_from_unverified_output(live,case):
    see(live,1)
    words = '这是我家，这是书房。'
    tell(live, 2, words, status='provisional' if case=='speaker' else 'confirmed')
    claim = finding(words, noun='书房', home='本人家')
    if case=='quote': claim['原话']='不是我家'
    if case=='mention': claim['指向']='仅提及'
    if case=='missing_receipt': claim['指向']='回答已播问题'
    if case=='wrong_label': claim.update(称呼='客厅',称呼作用='名称')
    if case=='person': claim.update(称呼='lux',称呼作用='名称')
    if case == 'missing_receipt':
        with pytest.raises(ValueError, match='schema_union'):
            submit(live, claim)
    else:
        submit(live, *([] if case=='no_model_finding' else [claim]))
    with live.store._transaction() as db:
        assert not db.execute("select * from field_profiles where kind='place'").fetchall()


@pytest.mark.parametrize('quote', ['我现在在客厅里面', '没有说过的客厅', ''])
@pytest.mark.parametrize('source', ['我现在拿拿着手机', '手机'])
def test_unpunctuated_speech_allows_separate_facts_without_relaxing_place_proof(live, quote, source):
    target = see(live, 1)
    words = '我现在拿拿着手机我在我现在在客厅里面啊没有在放放电脑的房间里面'
    tell(live, 2, words)
    claim = finding(quote, noun='客厅', name='客厅', home='无关')
    key = claim.pop('发言')

    def ask(prompt, *, material, response_schema):
        assert material['新材料'][key]['原描述'] == words
        fact = dict(操作='新增', 目标='新', 类别='经过', 对象='lux', 依据性质='自述', 依据=[key],
                    原话作用='说明或确认')
        return {'地点指认': {key: claim}, key: [
            dict(fact, 内容='拿着手机', 对方原话=source),
            dict(fact, 内容='没有在电脑房', 对方原话='没有在放放电脑的房间里面', 原话作用='纠正或否认'),
            dict(fact, 内容='拿着手机的重复说明', 对方原话=source),
            dict(fact, 内容='没有原话的说明', 对方原话=''),
        ]}

    live.ask = ask
    submit(live)
    with live.store._transaction() as db:
        assert bool(place_segments.owner(db, 'stone', target)['room']) == bool(quote and quote in words)
        receipt = json.loads(db.execute("select receipt from field_inputs where captured=2").fetchone()[0])
        assert [r['操作'] for r in receipt] == ['新增', '新增', '不写', '不写']
        assert receipt[2]['原因'] == '对方原话已有对应事实'
        assert receipt[3]['原因'] == '缺少与本项对应的对方陈述原话'
        assert not field_journal._quote_already_used(db, 'stone', 's', [{'input': 99, '原句': '手机'}])


def test_late_clarification_uses_only_named_original_never_changes_live_view(live):
    first = see(live, 1, '书柜和门框')
    tell(live, 2, '我家的房间')
    submit(live, finding('我家的房间', home='本人家'))
    target = see(live, 4, '墙上有中国地图和黄色挂历', marker=2, independent_view=True)
    last = see(live, 18, '白门板', marker=3, independent_view=True)
    words='那些挂历和地图是在之前那个客厅里面的，对吧？'
    tell(live, 54, words)
    submit(live, finding(words, '回指', '客厅','客厅', code='景2', terms=['地图','挂历']))
    with live.store._transaction() as db:
        past=place_segments.owner(db,'stone',target)
        assert past['room_name']=='客厅' and past['home']==place_segments.owner(db,'stone',first)['home']
        assert not place_segments.owner(db,'stone',last)['room']
        assert not field_places.current_visit(db,'stone','s',54)['room']
        assert db.execute('select count(*) from field_place_visits').fetchone()[0]==1


def test_conflicting_past_rooms_trigger_question_without_mutating_gallery(live, monkeypatch):
    for i in (1,4):
        see(live, i, '地图和挂历', marker=i, independent_view=True)
    words='挂历、地图那边是客厅'
    tell(live, 10, words)
    submit(live, finding(words,'回指','客厅','客厅',code='景1',terms=['地图','挂历']))
    with live.store._transaction() as db:
        assert not db.execute('select * from field_place_views').fetchall()
        assert db.execute("select text from field_facts where kind='疑问'").fetchone()[0]=='刚才看到地图和挂历的地方是客厅吗？'
    from tests.test_place_dialogue import arrival, ready
    now = [11]
    service, _ = arrival(live, now, monkeypatch)
    ready(live, 11)
    question, text, _ = service._next_field_question('s')
    assert '先前地点' in text and '地图和挂历' in text
    assert 'place_offer' not in question and question['target_object_id'] == 'OBJ-lux'
    assert not service._field_question_cue('s')
    now[0] = 105
    later, _ = arrival(live, now, monkeypatch)
    assert not later._field_question_cue('s')


def test_continuous_pan_can_separate_two_nouns_without_carrying_furniture(live):
    first = see(live, 1)
    tell(live, 2, '我家的房间')
    submit(live, finding('我家的房间', home='本人家'))
    second = see(live, 3, '窗与红色吊灯', place_relation='same')
    tell(live, 4, '另一个房间')
    submit(live, finding('另一个房间', relation='另一处'))
    hall = see(live, 5, '白色书架', place_relation='same')
    tell(live, 6, '然后这个是一个走廊，一个书架。')
    submit(live, finding('然后这个是一个走廊', noun='走廊', name='走廊', relation='另一处'))
    with live.store._transaction() as db:
        a, b, c = [place_segments.owner(db, 'stone', k) for k in (first, second, hall)]
        assert a['home'] == b['home'] == c['home'] and a['home']
        assert len({a['room'], b['room'], c['room']}) == 3
        assert c['room_name'] == '走廊' and field_places.different(db,'stone',b['room'],c['room'])
        assert field_places.current_visit(db, 'stone','s',6)['room'] == c['room']


def test_same_room_can_be_explicitly_confirmed_after_a_cut(live):
    first = see(live, 1)
    tell(live, 2, '这是我家的书房')
    submit(live, finding('这是我家的书房', noun='书房', name='书房', home='本人家'))
    other = see(live, 4, marker=2)
    tell(live, 5, '这仍然是书房')
    submit(live, finding('这仍然是书房', relation='同一处', noun='书房'))
    tell(live, 6, '也叫有书的房间')
    submit(live, finding('也叫有书的房间', relation='同一处', name='有书的房间', naming='别名'))
    with live.store._transaction() as db:
        room = place_segments.owner(db, 'stone', first)['room']
        assert room == place_segments.owner(db, 'stone', other)['room']
        p = field_places.unit(db, 'stone', room)
        assert p['name'] == '书房' and '有书的房间' in json.loads(p['aliases'])


def test_mention_of_same_noun_after_cut_does_not_invent_another_room(live):
    see(live, 1)
    tell(live, 2, '这是我家的房间')
    submit(live, finding('这是我家的房间', home='本人家'))
    unbound = see(live, 4, marker=2)
    tell(live, 5, '这个房间比较乱')
    submit(live, finding('这个房间比较乱', home='本人家'))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', unbound)['room']
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == 2
        assert db.execute("select text from field_facts where active and kind='疑问'").fetchone()


@pytest.mark.parametrize('shared', [True, False])
def test_late_reference_requires_feature_on_selected_original_and_in_speech(live, shared):
    target = see(live, 1, '门框旁有中国地图和日历' if shared else '木门与日历', independent_view=True)
    last = see(live, 7, '浅色门板', marker=2, independent_view=True)
    words = '挂历和地图所在的那个地方就是客厅'
    tell(live, 43, words)
    submit(live, finding(words,'回指','客厅',code='景2',terms=['中国地图', '日历']))
    with live.store._transaction() as db:
        room = place_segments.owner(db, 'stone', target)['room']
        assert bool(room) == shared
        if shared:
            p = field_places.unit(db,'stone',room)
            assert p['category'] == '客厅' and not p['name']
        assert not place_segments.owner(db, 'stone', last)['room']
        assert not field_places.current_visit(db,'stone','s',43)


def test_withdrawal_during_model_call_invalidates_question_and_original(live):
    see(live, 1)
    played(live, 2)
    tell(live, 3, '是书房')
    model = live.ask
    model.claims = [finding('是书房', '回答已播问题', noun='书房', name='书房')]

    def revoke(*args, **kwargs):
        with live.store._transaction(write=True) as db:
            db.execute('delete from field_frames where frame=?', ('f1',))
        return model(*args, **kwargs)

    live.ask = revoke
    live._settle('stone', [r for r in inputs(live) if r['source']=='交谈陈述'])
    with live.store._transaction() as db:
        assert not db.execute('select 1 from field_profiles').fetchone()
        assert not db.execute('select reply from field_place_answers').fetchone()[0]


def test_narrow_margin_needs_different_pixels_and_independent_background(live):
    pytest.importorskip('cv2')
    from io import BytesIO
    from random import Random
    from PIL import Image
    from jshi.situation import place_gallery

    def textured(key):
        buf = BytesIO()
        picture = Image.frombytes('L', (256, 144), Random(7).randbytes(256 * 144))
        if key == 'f4':
            picture.paste(20, (128, 0, 256, 144))
        picture.save(buf, 'PNG')
        return buf.getvalue()

    live.original = lambda _, key: textured(key)
    boxes = [(0.16, 0, 1, 1)]
    see(live, 1, independent_view=True)
    see(live, 2, independent_view=True)
    with live.store._transaction() as db:
        assert not place_gallery.adds_background(db, 'stone', 'f1', boxes, [])
    see(live, 4, independent_view=True, place_relation='same')
    with live.store._transaction() as db:
        assert place_gallery.adds_background(db, 'stone', 'f1', boxes, [])
        assert not place_gallery.adds_background(db, 'stone', 'f1', boxes, ['f2'])
        assert not place_gallery.adds_background(db, 'stone', 'f1', [(.05, 0, 1, 1)], [])
        assert not db.execute('select 1 from field_place_assignments').fetchone()


def test_stopped_organizer_preserves_words_without_creating_place(live):
    from jshi.situation.environment import FieldInbox
    inbox = FieldInbox(live.store)
    tell(inbox, 1, '这是我家，这是书房。')
    with live.store._transaction() as db:
        assert not db.execute('select 1 from field_profiles').fetchone()
        assert db.execute("select count(*) from field_inputs where done=0 and source='交谈陈述'").fetchone()[0] == 1


def test_two_introductions_in_one_batch_keep_their_own_originals(live):
    first = see(live, 1)
    tell(live, 2, '我家的房间')
    submit(live, finding('我家的房间', home='本人家'))
    window = see(live, 3, '窗边', place_relation='same')
    tell(live, 4, '另一处房间')
    hall = see(live, 5, '书架', place_relation='same')
    tell(live, 6, '然后是走廊')
    submit(live, finding('另一处房间', relation='另一处'),
           finding('然后是走廊', key='E2', relation='另一处', noun='走廊', name='走廊'))
    with live.store._transaction() as db:
        owners = [place_segments.owner(db, 'stone', k) for k in (first, window, hall)]
        assert all(owner['room'] for owner in owners)
        assert len({owner['room'] for owner in owners}) == 3
        assert owners[-1]['room_name'] == '走廊'
    tell(live, 7, '另一处房间')
    submit(live, finding('另一处房间', relation='另一处'))
    with live.store._transaction() as db:
        assert db.execute('select count(*) from field_place_visits').fetchone()[0] == 3
        assert db.execute('select count(*) from field_profiles').fetchone()[0] == 4
