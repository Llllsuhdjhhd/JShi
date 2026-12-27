"""Real inbox and journal, isolated sessions. No production store or model."""
import json
from types import SimpleNamespace

import pytest

from jshi.reflection import place_review
from jshi.situation import field_places as places, field_journal as journal, place_segments as segments
from jshi.situation import place_evidence
from jshi.situation.field import PLACE
from tests.test_field_speaker_attribution import engine, spoken
from tests.test_place_recall_independence import picture


@pytest.fixture
def worker(tmp_path):
    return engine(tmp_path, None)


def see(w, n, text='红灯右边有地图', *, session='s', marker=1, capture='a', **meta):
    w.submit('stone', session, '慢看', f'f{n}', n, {PLACE: text, 'capture_id': capture,
                                             'look': {'place_start': marker}, **meta})
    with w.store._transaction() as db:
        return db.execute("select input_id from field_place_observations where frame=?", (f'f{n}',)).fetchone()[0]


def tell(w, n, words, *, session='s', status='recognized'):
    w.record_dialogue_turn('stone', session, str(n), n, utterances=[spoken(n, 'lux', words, status)])


def played(w, n=2, *, actual=True, text='这里是哪里？'):
    w.record_dialogue_turn('stone', 's', str(n), n, reply_text=text, playback_confirmed=actual)


def test_home_first_room_first_and_late_naming(worker):
    lamp = see(worker, 1)
    tell(worker, 2, '这是我家。')
    tell(worker, 3, '这是客厅。')
    door = see(worker, 4, '浅木色门板', marker=2)
    tell(worker, 5, '这还是我家。')
    tell(worker, 6, '这是我家的另外一个房间。')
    tell(worker, 7, '这是我家的另外一个房间。')
    with worker.store._transaction() as db:
        first = places.current_visit(db, 'stone', 's', 3)
        assert first['room_name'] == '客厅'
        assert segments.owner(db, 'stone', lamp)['room'] == first['room']
        assert not places.current_visit(db, 'stone', 's', 5)['room']
        now = places.current_visit(db, 'stone', 's', 7)
        assert now['home'] == first['home'] and now['room'] != first['room']
        assert db.execute("select count(*) from field_profiles where kind='place'").fetchone()[0] == 3
        assert segments.owner(db, 'stone', door)['room'] == now['room']
        assert not segments.views(db, 'stone', 's', 7)['earlier_views']
    study = see(worker, 8, session='next')
    tell(worker, 9, '这是书房。', session='next')
    tell(worker, 10, '这也是我家。', session='next')
    with worker.store._transaction() as db:
        before = places.current_visit(db, 'stone', 'next', 9)
        after = places.current_visit(db, 'stone', 'next', 10)
        assert before['room'] == after['room'] and not before['home']
        assert after['home'] == first['home'] and after['room_name'] == '书房'
        assert segments.owner(db, 'stone', study)['home'] == first['home']


def test_only_named_observation_is_refined_not_whole_visit(worker):
    door = see(worker, 1, '木门')
    tell(worker, 2, '这是我家。')
    lamp = see(worker, 3)
    tell(worker, 4, '这是书房。')
    with worker.store._transaction() as db:
        a = segments.owner(db, 'stone', door)
        b = segments.owner(db, 'stone', lamp)
        assert a['segment'] == b['segment'] and not a['room'] and a['home'] == b['home']
        assert b['room'] and b['room_name'] == '书房'
        assert segments.views(db, 'stone', 's', 4)['earlier_views'][0]['text'] == '木门'


def test_real_question_pins_asked_view_not_response_view(worker):
    first = see(worker, 1)
    played(worker)
    second = see(worker, 3, '门板')
    tell(worker, 4, '客厅。')
    with worker.store._transaction() as db:
        assert segments.owner(db, 'stone', first)['room_name'] == '客厅'
        assert not segments.owner(db, 'stone', second)['room']
        assert db.execute('select target from field_place_answers where reply is not null').fetchone()[0] == first


@pytest.mark.parametrize('case', ['draft','other','cut','timeout','unknown','unfinished','intervening'])
def test_short_answer_has_to_be_grounded(worker, case):
    see(worker, 1)
    played(worker, actual=case != 'draft', text={'other':'这里有什么？', 'unfinished':'这里是哪里'}.get(case, '这里是哪里？'))
    if case == 'cut':
        see(worker, 3, marker=3)
    if case == 'intervening':
        tell(worker, 3, '别着急。')
    tell(worker, 50 if case == 'timeout' else 4, '书房。', status='unknown' if case == 'unknown' else 'recognized')
    with worker.store._transaction() as db:
        assert not places.current_visit(db, 'stone', 's', 55)
        assert not db.execute('select * from field_place_answers where reply is not null').fetchall()


def test_change_and_rollback_do_not_rewrite_original_or_later_work(worker):
    first = see(worker, 1)
    tell(worker, 2, '这是我家。')
    later = see(worker, 3, '白墙')
    with worker.store._transaction(write=True) as db:
        home = segments.owner(db, 'stone', first)
        room = places.new_unit(db, 'stone', category='房间', parent=home['home'])
        expected = {first: home['revision']}
        changed = segments.revise(db, 'stone', expected, room, [first], '固定布局已核准')
        assert segments.eligible(db, 'stone', first, room)
        assert not segments.frame_eligible(db, 'stone', 'f1', home['home'])
        segments.attach(db, 'stone', [later], room)
        assert not segments.attach(db, 'stone', [later], room)
        with pytest.raises(ValueError):
            segments.revise(db, 'stone', {later: 0, **expected}, room, [first], '旧版本')
        with pytest.raises(ValueError):
            segments.undo(db, 'else', changed, '跨主体')
        segments.undo(db, 'stone', changed, '推翻本次调整')
        assert not segments.owner(db, 'stone', first)['room']
        assert segments.owner(db, 'stone', later)['room'] == room
        with pytest.raises(ValueError):
            segments.undo(db, 'stone', changed, '重复撤销')
        db.execute("update field_inputs set text='重写的卡片' where id=?", (first,))
        assert segments.views(db, 'stone', 's', 3)['earlier_views'][0]['text'] == '红灯右边有地图'


def test_new_capture_and_mixed_old_evidence(worker):
    see(worker, 1)
    tell(worker, 2, '这是我家，这是书房。')
    see(worker, 4, '门框', capture='b')
    see(worker, 3, '迟到的旧图')
    with worker.store._transaction() as db:
        assert not places.current_visit(db,'stone','s',5)
        assert not segments.views(db,'stone','s',5)['earlier_views']
        assert journal._place_guard(db, 'stone', 's', {'类别':'所在与所见'}, None,
                                    [dict(source='慢看',captured=n) for n in (1,4)], 4)


def test_missing_quote_still_cannot_reinstate_old_furniture():
    item = {'依据性质':'目击', '内容':'浅色木门。旧房间的红灯和葫芦福字。'}
    raw = '浅色木门。'
    assert journal._ground_scene_text(item, [dict(id=1, source='慢看', text=raw)]) == raw
    assert journal._ground_scene_text(item, [dict(id=2, source='固定场景', text=item['内容'],
                                                 meta=journal.pack({'原描述':raw}))]) == raw


def test_suspended_or_withdrawn_image_cannot_be_reactivated_by_late_result(worker):
    first = see(worker, 1)
    with worker.store._transaction(write=True) as db:
        room = places.new_unit(db, 'stone', anchor='known')
        rev = segments.attach(db,'stone',[first],room)
        segments.undo(db,'stone',rev,'缺依据')
        segments.recognize(db, 'stone', first, 'known')
        assert segments.owner(db, 'stone', first)['held']
        assert not segments.frame_eligible(db,'stone','f1',room)
        db.execute('create table if not exists withdrawn_frames(subject text, frame text)')
        db.execute("insert into withdrawn_frames values('stone','f1')")
        assert not segments.views(db,'stone','s',2)['current_view']


def test_pixels_first_text_review_later_and_withdrawal_invalidates_both(worker):
    ident = see(worker, 1)
    played(worker)
    tell(worker, 3, '这是我家。')
    with worker.store._transaction(write=True) as db:
        journal.save_pixels(db, 'stone', {'f1': picture()})
        job = place_evidence.queue(db, 'stone', [ident])
    assert not place_review.pending(worker.store, 'stone', 5)
    def vision(prompt, *, material, images, response_schema):
        assert material == {'图序':['图1']} and len(images) == 1
        return {'图1':{'可辨程度':'局部可见','固定参照':['门框'],'位置关系':[]},'空间关系':'无法确定','依据':[]}
    place_evidence.review(worker.store, 'stone', vision)
    task = place_review.pending(worker.store, 'stone', 5)
    result = {'判断':'仍待核','依据':'只有门框','待补证':'需要门和窗的相对位置'}
    def ask(mode, subject, payload):
        assert mode == 'place_review'
        assert '红灯' not in str(payload) and 'OBJ-' not in str(payload)
        assert payload['观察']['图1']['对应交谈'] == [{'已播问题':'这里是哪里？', '原话':'这是我家。'}]
        return result
    executor = SimpleNamespace(ask=ask, checkpoint=lambda:None)
    assert place_review.review(executor, worker.store, 'stone', task, 5)
    assert not place_review.pending(worker.store, 'stone', 6)
    with worker.store._transaction(write=True) as db:
        assert place_review.read(db, 'stone', job) == result
        assert not segments.owner(db,'stone',ident)['room']
        place_evidence.revoke(db,'stone',job)
        assert not place_review.read(db, 'stone', job)


def test_idle_executor_sends_only_verified_text_and_never_overrides_room(worker, tmp_path):
    from jshi.models import ModelResponse
    from jshi.reflection.executor import ReflectionExecutor
    from jshi.reflection.memory_store import ReflectionMemoryStore
    from jshi.subject import SubjectRepository

    ref = see(worker, 1)
    tell(worker, 2, '这是我家，这是客厅。')
    with worker.store._transaction(write=True) as db:
        journal.save_pixels(db, 'stone', {'f1': picture()})
        ident = place_evidence.queue(db, 'stone', [ref])
    place_evidence.review(worker.store, 'stone', lambda *a, **kw: {
        '图1':{'可辨程度':'局部可见','固定参照':['门框'],'位置关系':[]},'空间关系':'无法确定','依据':[]})
    before = worker.store.current('stone','s')['field_state']
    result = {'判断':'仍待核','依据':'仅见门框','待补证':'需复见布局'}
    received = []
    def generate(request):
        received.append(request)
        return ModelResponse(text=json.dumps(result), model='offline')
    memory = ReflectionMemoryStore(tmp_path / 'test_reflection.db')
    process = SimpleNamespace(situation=worker.store, repository=SubjectRepository(worker.store.path),
                              vision=SimpleNamespace(field_organizer=worker))
    executor = ReflectionExecutor(process, SimpleNamespace(), memory,
                                  SimpleNamespace(name='offline', generate=generate))
    try:
        assert not executor.tick('stone', busy=lambda: True, force=True)
        assert not received
        assert executor.tick('stone', force=True)
        req, = received
        assert req.output_schema == place_review.PlaceReviewThought.schema
        assert req.max_output_tokens == 320 and not req.input_parts
        assert '红灯' not in req.input_text and '门框' in req.input_text
        assert req.system_extra == place_review.PlaceReviewThought(None).system_extra()
        with worker.store._transaction() as db:
            assert place_review.read(db,'stone',ident) == result
        assert worker.store.current('stone','s')['field_state']['experience'] == before['experience']
    finally:
        executor.close()


def test_alias_only_from_actual_question_about_both_names(worker):
    frame = see(worker, 1)
    tell(worker, 2, '这是我家，这是书房。')
    tell(worker, 3, '这是杂物间。')
    with worker.store._transaction() as db:
        claim = places.current_visit(db, 'stone','s',3)
        assert claim['conflict']
    played(worker, 4, text=claim['conflict'])
    tell(worker, 5, '是同一间。')
    with worker.store._transaction() as db:
        current = places.current_visit(db,'stone','s',5)
        assert not current['conflict']
        assert current['room'] == claim['room'] == segments.owner(db,'stone',frame)['room']
        assert json.loads(places.unit(db,'stone',current['room'])['aliases']) == ['杂物间']


def test_new_stream_with_same_camera_breaks_room_and_question(worker):
    first = see(worker, 1, field_stream='one')
    tell(worker, 2, '这是我家，这是书房。')
    played(worker, 3)
    second = see(worker, 4, field_stream='two')
    tell(worker, 5, '客厅。')
    with worker.store._transaction() as db:
        assert not places.current_visit(db,'stone','s',6)
        assert segments.owner(db,'stone',first)['segment'] != segments.owner(db,'stone',second)['segment']


@pytest.mark.parametrize('words', ['这是书房的灯。','这可能是书房。','这是卧室吗？','上一间是书房。'])
def test_mentions_are_not_place_claims(worker, words):
    see(worker, 1)
    tell(worker, 2, words)
    with worker.store._transaction() as db:
        assert not places.current_visit(db, 'stone', 's', 2)


def test_delayed_owner_only_reopens_its_deferred_archive_item(worker):
    from jshi.situation import field_archive
    target = see(worker, 1)
    other = see(worker, 2, '本次的书桌')
    with worker.store._transaction(write=True) as db:
        changes = [{'类别':'所在与所见','处置':'新增','依据':[ref]} for ref in (target, other)]
        db.execute("insert into field_versions values('stone',1,'s',1,?,'[]')", (journal.pack(changes),))
        field_archive.enroll(db, 'stone')
        db.execute("update field_review_items set status='待补证'")
    tell(worker, 3, '这是书房。')
    with worker.store._transaction() as db:
        assert [r[0] for r in db.execute('select status from field_review_items order by change_idx')] == ['待补证','待处理']
