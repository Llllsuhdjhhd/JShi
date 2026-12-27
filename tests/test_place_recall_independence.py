"""Actual request assembly and read-only checks against isolated place journals."""
from io import BytesIO
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from jshi.situation import field_journal as journal, field_places, place_recall, place_segments, place_view_audit
from jshi.situation.store import SituationStore
from jshi.vision.model import VisionModel
from tools.audit_place_views import report


def picture(left=False, top=False, *, dark=20):
    # The centre is 75% of the frame. Peripheral panels vary independently of that foreground.
    im = Image.new('L', (128, 128), dark)
    im.paste(225, (0, 0, 16, 128) if left else (112, 0, 128, 128))
    im.paste(225, (16, 0, 112, 64) if top else (16, 64, 112, 128))
    buf = BytesIO()
    im.save(buf, 'JPEG', quality=94)
    return buf.getvalue()


@pytest.fixture
def store(tmp_path):
    store = SituationStore(tmp_path / 'isolated.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        place_segments.initialize(db)
        journal.save_pixels(db, 's', {'now': picture()})
    return store


def reference(db, anchor='room1', *, label='有吊灯和地图画像的房间', pixels=None, parent=None,
              frame='ref1', desc='有吊灯和地图画像的房间', **meta):
    ident = field_places.new_unit(db, 's', anchor=anchor, category='房间', parent=parent)
    db.execute('update field_profiles set name=?,relation=? where id=?', (label, '张家南边那一间', ident))
    journal.save_pixels(db, 's', {frame: pixels or picture()})
    place_recall.remember(db, ident, 's', [
        {'source': '慢看', 'text': desc, 'meta': journal.pack({'sample_frame': frame, **meta})}
    ])
    return ident


def input_row(db, frame, source='慢看', **meta):
    return db.execute("""insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent)
        values('s','visit',?,?,'所处环境',1,1,'历史观察',?,'field',0)""",
        (source, frame, journal.pack({'sample_frame': frame, **meta}))).lastrowid


def recall(store, ask, *, at=10, text='有吊灯和地图画像的房间', **meta):
    return place_recall.recognize(store, 's', {'session': 'visit', 'captured': at, 'source': '慢看', 'text': text},
                                  {'capture_id': 'camera', 'evidence': ['now'], **meta}, ask)


def first(*args, **kwargs):
    return {'首图范围': '室内', '所在': 'L1', '证据判断': '支持', '支持与反证': '墙角、窗框相对位置吻合'}


def unexpected(*args, **kwargs):
    pytest.fail('unexpected request')


def test_renaming_parent_room_or_alias_does_not_change_transport_or_invalidate_cache(store):
    with store._transaction(write=True) as db:
        home = field_places.new_unit(db, 's', category='住宅')
        field_places.bind(db, 's', home, '张家', [1])
        room = reference(db, parent=home)
        reference(db, 'room2', label='红灯书房', frame='ref2', desc='旧称红灯书房，张家南边', pixels=picture(dark=45))
    payloads = []

    def transport(payload):
        payloads.append(payload)
        return {'choices': [{'message': {'content': json.dumps(first())}}]}

    ask = VisionModel(SimpleNamespace(model='stub', local_mlx=True), transport).background_json
    assert recall(store, ask, place_name='红灯书房')['recognized_unit'] == 'room1'
    with store._transaction(write=True) as db:
        field_places.bind(db, 's', home, '第二套住宅', [2])
        field_places.bind(db, 's', room, '靠阳台那间', [3])
        field_places.bind(db, 's', room, '工作室', [4], relation='alias')
    # Cache reuses the identity and resolves the display name afresh.
    assert recall(store, unexpected, at=11, text='靠阳台那间', place_name='第二套住宅')['unit_name'] == '靠阳台那间'
    assert recall(store, ask, at=12, urgent=True, 原描述='工作室', place_name='靠阳台那间')['recognized_unit'] == 'room1'
    assert len(payloads) == 2 and payloads[0] == payloads[1]
    body = payloads[0]['messages']
    assert len(body) == 1 and body[0]['role'] == 'user'
    texts = [p['text'] for p in body[0]['content'] if p['type'] == 'text']
    assert json.loads(texts[1]) == {'候选地点': {'L1': {'原描述': []}, 'L2': {'原描述': []}}}
    assert texts[2:] == ['当前原图', 'L1 参考图1', 'L2 参考图1']
    assert all(token not in ''.join(texts) for token in ('张家', '吊灯', '地图画像', '红灯', '靠阳台', '工作室', 'room1'))
    assert payloads[0]['response_format']['json_schema']['name'] == 'place_unit_recognition'


def test_confirmed_home_prioritizes_its_rooms_but_keeps_an_outside_candidate(store):
    with store._transaction(write=True) as db:
        home = field_places.new_unit(db, 's', category='住宅')
        reference(db, 'other', label='同名', frame='outside')
        for i in range(3):
            reference(db, f'inside{i}', label='同名', parent=home, pixels=picture(dark=45), frame=f'old{i}')
    assert recall(store, first)['recognized_unit'] == 'other'
    with store._transaction(write=True) as db:
        db.execute("""insert into field_place_visits(subject,session,speaker,home,last_input,confirmed_at)
                   values('s','visit','speaker',?,8,11)""", (home,))

    def compare(prompt, *, material, images, response_schema):
        assert list(material['候选地点']) == ['L1', 'L2', 'L3']
        assert images[1][1] == images[2][1] == picture(dark=45)
        assert images[3][1] == picture()
        return {'首图范围': '室内', '所在': 'L3', '证据判断': '支持', '支持与反证': '上级之外的布局与当前图吻合'}

    assert recall(store, compare, at=12)['recognized_unit'] == 'other'


@pytest.mark.parametrize('where', ['current', 'reference', 'track_row'])
def test_large_foreground_is_downweighted_without_dropping_or_changing_originals(store, where):
    tracks = [{'box': [.125, 0, .875, 1], 'presence': 'present'},
              {'box': [0, 0, 1, 1], 'presence': 'missing'}, {'box': [0, 0, 1, 2]}]
    with store._transaction(write=True) as db:
        kwargs = {'tracks': tracks} if where == 'reference' else {}
        reference(db, 'same-person', pixels=picture(True, False), **kwargs)
        reference(db, 'same-background', frame='ref2', pixels=picture(False, True), **kwargs)
        if where == 'track_row':
            input_row(db, 'now', '人物', tracks=tracks)

    def compare(prompt, *, material, images, response_schema):
        assert [data for _, data in images] == [picture(), picture(False, True)]
        return first()

    result = recall(store, compare, tracks=tracks if where == 'current' else [])
    assert result['recognized_unit'] == 'same-background'
    with store._transaction() as db:
        assert place_recall.image(db, 's', 'now') == picture()
        assert place_recall.image(db, 's', 'ref1') == picture(True, False)


@pytest.mark.parametrize('change', [{'place_relation': 'changed'}, {'scene_relation': 'new'},
                                   {'trigger': '突然换场'}, {'look': {'judgment': '突然换场'}}])
def test_change_invalidates_cache_even_if_comparison_does_not_finish(store, change):
    with store._transaction(write=True) as db:
        reference(db)
    assert recall(store, first)['place_recall'] == 'matched'

    def busy(*_, **__):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        recall(store, busy, at=11, **change)
    unknown = lambda *_, **__: {'首图范围': '室内', '所在': '未知', '证据判断': '不足', '支持与反证': '仅有相似的门板'}
    assert recall(store, unknown, at=12)['place_recall'] == 'unknown'


def test_archived_mistakes_remain_quarantined_after_rename_and_audit_is_anonymous(store):
    with store._transaction(write=True) as db:
        db.execute("insert into field_profiles(subject,kind,anchor,name) values('s','person','user','lux')")
        old = reference(db, 'private-unit', label='lux', frame='private-frame')
        db.execute("update field_profiles set name='改好的房名' where id=?", (old,))
        second = reference(db, 'old-link', label='已更正', frame='historical')
        input_row(db, 'older', recognized_unit='old-link', unit_name='Lux')
        third = reference(db, 'portrait', label='白柜旁', frame='wrong')
        db.execute("""insert into field_experiences(profile,category,content,basis)
                   values(?,'身份与肖像','肖像描述','[]')""", (third,))
        fourth = reference(db, 'legacy', label='看起来正常', frame='legacy')
        db.execute("""insert into field_place_bindings
            (subject,place_unit,label,relation_kind,status,source,basis,updated_at)
            values('s',?,'lux','name','invalidated','自述','[2]',1)""", (fourth,))
        assert second != third
    assert recall(store, unexpected) == {'place_recall': 'no_reference'}
    before = store.path.read_bytes()
    result = report(store.path, 's')
    assert store.path.read_bytes() == before
    assert result['profiles'] == result['excluded'] == 4
    assert result['pictures'] == 1 and result['repeated_pictures'] == ['I1']
    assert [i['reasons'] for i in result['items']] == [
        ['suspect_profile'], ['suspect_label_history'], ['person_entry'], ['suspect_label_history']]
    assert all(v not in json.dumps(result, ensure_ascii=False) for v in ('lux', 'private', '房名', '白柜', '肖像'))
    assert recall(store, unexpected) == {'place_recall': 'no_reference'}


def test_old_clean_reference_survives_and_malformed_or_missing_images_are_excluded(store):
    with store._transaction(write=True) as db:
        reference(db, 'clean', label='白柜间', desc='入口右侧有台阶')
        db.execute('update field_place_views set vector=?', (journal.pack(place_recall.vector(picture())),))
        reference(db, 'gone', label='待核', frame='lost')
        db.execute("delete from field_frames where frame='lost'")
        reference(db, 'bad', label='待核', frame='bad')
        db.execute("update field_place_views set vector='[NaN]' where frame='bad'")
        # A pre-upgrade snapshot lacks the auxiliary audit tables.
        db.execute('drop table field_place_quarantine')
        db.execute('drop table field_place_view_masks')
    assert report(store.path, 's')['excluded'] == 2
    assert recall(store, first)['recognized_unit'] == 'clean'


def test_reassignment_and_withdrawal_while_waiting_for_model_invalidate_result(store):
    with store._transaction(write=True) as db:
        profile = reference(db)
        ident = input_row(db, 'ref1')
        place_segments.observe(db, 's', 'visit', ident, 1, '慢看', 'ref1', '入口右侧有台阶', {})
        prior = place_segments.attach(db, 's', [ident], profile)
    assert recall(store, first)['recognized_unit'] == 'room1'

    def suspend(*_, **__):
        with store._transaction(write=True) as db:
            place_segments.revise(db, 's', prior, None, [ident], '归属有疑问')
        return first()

    assert recall(store, suspend, urgent=True) == {'place_recall': 'stale'}
    assert recall(store, unexpected) == {'place_recall': 'no_reference'}
    with store._transaction(write=True) as db:
        assert place_view_audit.audit(db, 's')['items'][0]['reasons'] == ['suspended_or_reassigned']
        reference(db, 'new', frame='new-reference')

    def withdraw(*_, **__):
        with store._transaction(write=True) as db:
            db.execute("delete from field_frames where frame='new-reference'")
        return first()

    assert recall(store, withdraw, urgent=True) == {'place_recall': 'stale'}
    assert recall(store, unexpected) == {'place_recall': 'no_reference'}


@pytest.mark.parametrize('scope', ['远景', '不清楚'])
def test_distant_or_unclear_view_cannot_identify_a_room_even_when_code_is_positive(store, scope):
    with store._transaction(write=True) as db:
        reference(db)

    def compare(*args, **kwargs):
        return {'首图范围': scope, '证据判断': '支持', '支持与反证': '同一处，远处建筑轮廓吻合', '所在': 'L1'}

    result = recall(store, compare)
    assert result['place_recall'] == 'unknown' and not result['recognized_unit']


def test_rejected_group_is_absent_even_when_home_priority_would_put_it_first(store):
    with store._transaction(write=True) as db:
        home = field_places.new_unit(db, 's', category='住宅')
        reference(db, 'inside', parent=home, pixels=picture(True), desc='门框旁边有窗户')
        reference(db, 'outside', frame='other', desc='入口旁边有楼梯')
        db.execute("""insert into field_place_visits(subject,session,speaker,home,last_input,confirmed_at)
                   values('s','visit','speaker',?,8,5)""", (home,))

    def compare(prompt, *, material, images, response_schema):
        assert material == {'候选地点': {'L1': {'原描述': ['入口旁边有楼梯']}}}
        assert [label for label, _ in images] == ['当前原图', 'L1 参考图1']
        assert 'L2' not in json.dumps(response_schema)
        return first()

    assert recall(store, compare)['recognized_unit'] == 'outside'


def test_stationary_fallback_rejects_blank_or_completely_masked_views(store, monkeypatch):
    monkeypatch.setattr(place_recall.place_alignment, 'gradients', lambda *args: None)
    with store._transaction(write=True) as db:
        reference(db)
        buf = BytesIO()
        Image.new('RGB', (40, 40), 'pink').save(buf, 'PNG')
        journal.save_pixels(db, 's', {'blank': buf.getvalue()})
    assert recall(store, unexpected, tracks=[{'box': [0, 0, 1, 1]}])['place_recall'] == 'unknown'
    assert recall(store, unexpected, evidence=['blank'])['place_recall'] == 'unknown'
    assert recall(store, first)['place_recall'] == 'matched'


def test_cached_candidate_revalidated_after_alignment(store, monkeypatch):
    with store._transaction(write=True) as db:
        reference(db)
    assert recall(store, first)['recognized_unit'] == 'room1'
    check = place_recall._corroborated

    def withdraw(*args):
        result = check(*args)
        with store._transaction(write=True) as db:
            db.execute("delete from field_frames where frame='ref1'")
        return result

    monkeypatch.setattr(place_recall, '_corroborated', withdraw)
    assert recall(store, unexpected, at=12) == {'place_recall': 'stale'}
    assert recall(store, unexpected, at=13) == {'place_recall': 'no_reference'}
