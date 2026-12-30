"""Retain recent, auditable room history across unfinished camera observations."""
import pytest

from jshi.situation import field_journal as journal, field_live, field_places, place_segments as segments
from jshi.situation.field import PLACE
from jshi.situation.place_read import field_for_question
from tests.test_place_archive_evidence import SUBJECT, observe, version
from tests.test_place_grounding import live
from tests.test_place_recall_independence import picture, reference
from tests.test_place_reference_growth import confirm, room, store


def matched(db):
    target = room(db)
    observe(db, 1, text='旧房间有红灯')
    confirm(db, 1, target)
    observe(db, 3, text='只有木门', color='red')
    receipt = {}
    segments.recognize(db, SUBJECT, 3, 'study', receipt=receipt)
    version(db, [3])
    db.execute("insert into field_experiences(profile,category,content,basis) values(?,'概况',?,'[1]')",
               (target, '旧房间有红灯'))
    return receipt['live_assignment']


def test_unprocessed_view_keeps_room_history_but_is_not_a_positive_match(store):
    with store._transaction(write=True) as db:
        matched(db)
        observe(db, 4, source='快看', text='只见开关')
    state = store.current(SUBJECT, 's')['field_state']
    assert state['live_space']['location_status'] == '视觉暂认'
    assert state['live_space']['seen_now'] == '只见开关'
    assert '旧房间有红灯' in str(state['experience'])
    view, reading = field_for_question(state, 'current', 'private-frame-4')
    assert not view['experience'] and '红灯' not in str(reading)
    with store._transaction() as db:
        assert not segments.owner(db, SUBJECT, 4)['room']
        assert segments.owner(db, SUBJECT, 3)['tentative']


@pytest.mark.parametrize('change', ('cut', 'suspended', 'revoked', 'lost_reference', 'expired', 'other',
                                    'unknown', 'refresh'))
def test_no_history_across_cut_correction_or_lost_evidence(store, change):
    with store._transaction(write=True) as db:
        assignment = matched(db)
        meta = {'cut': {'place_relation': 'changed'}, 'unknown': {'place_recall': 'unknown'},
                'refresh': {'trigger': '紧急切换'}}.get(change)
        observe(db, 4, source='快看', extra=meta)
        if change == 'revoked':
            segments.retract_recall(db, SUBJECT, 's', assignment)
        elif change == 'lost_reference':
            db.execute("delete from field_frames where frame='private-frame-1'")
        elif change == 'suspended':
            segments.revise(db, SUBJECT, {4: 0}, None, [4], '归属待核')
        elif change == 'other':
            segments.attach(db, SUBJECT, [4], room(db, 'living'))
        observe(db, 100 if change == 'expired' else 5, source='快看')
    state = store.current(SUBJECT, 's')['field_state']
    assert '旧房间有红灯' not in str(state['experience'])
    assert '视觉暂认（书房）' not in journal.clarity_header(state)


@pytest.mark.parametrize('category,show', [('杂物间', True), ('厨房', True), ('小房间', False),
                                          ('室内空间', False), ('未知房间', False), ('开关', False)])
def test_only_specific_audited_room_kinds_are_offered_as_hints(store, category, show):
    with store._transaction(write=True) as db:
        home = field_places.new_unit(db, SUBJECT, category='住宅')
        field_places.bind(db, SUBJECT, home, '甲家', [1])
        target = field_places.new_unit(db, SUBJECT, anchor='unit', category=category, parent=home)
        observe(db, 1)
        observe(db, 2, text='这是我家的一间屋子。', source='交谈陈述')
        segments.attach(db, SUBJECT, [1], target, reason='现场自述', basis=[1, 2])
        observe(db, 3, text='只见木门', color='red')
        segments.recognize(db, SUBJECT, 3, 'unit')
        observe(db, 4, source='快看', text='只见开关')
        version(db, [3])
    state = store.current(SUBJECT, 's')['field_state']
    card = journal.view(state, 2000)
    hint = f'视觉暂认（甲家·类别可能是{category}，房名未定）'
    assert (hint in card['现场清晰度']) == show
    if not show:
        assert '视觉暂认（甲家·未命名房间）' in card['现场清晰度']
    assert '房间' not in card['实时现场']['空间']
    assert state['live_space']['room_name'] == ''
    assert state['live_space']['confidence'] == '暂认'
    projected, _ = field_for_question(state, 'current', 'private-frame-4')
    assert hint not in journal.clarity_header(projected)
    with store._transaction(write=True) as db:
        db.execute("delete from field_frames where frame='private-frame-1'")
    withdrawn = journal.view(store.current(SUBJECT, 's')['field_state'], 2000)
    assert '甲家' not in withdrawn['现场清晰度'] and hint not in str(withdrawn)


def projected_room(name='', **overrides):
    state = dict(live_space=dict(location_status='视觉暂认', room_name=name, home_name='甲家',
                                 seen_now='较早的门框', observed_at=4),
                 facts={'F1': dict(id=1, kind='所在与所见', owner='门边', captured=5, gap='', text='新图是开关')})
    return journal.view({**state, **overrides}, 2000)


@pytest.mark.parametrize('room', ['', '书房'])
def test_newer_caption_keeps_identity_but_does_not_repeat_stale_pixels(room):
    card = projected_room(room)
    assert f'视觉暂认（甲家·{room or "未命名房间"}）' in card['现场清晰度']
    space = card['实时现场']['空间']
    assert space['状态'] == '视觉暂认' and space['住宅'] == '甲家'
    assert space.get('房间', '') == room
    assert '较早的门框' not in str(card) and '新图是开关' in str(card)


def test_authoritative_place_outranks_a_guess_but_pending_identity_does_not():
    fact = dict(id=1, kind='地点识别', owner='乙家', basis_type='自述', captured=5, gap='', text='这是乙家')
    card = projected_room('书房', facts={'F1': fact})
    assert '已确认（乙家）' in card['现场清晰度'] and '甲家' not in str(card)
    assert '甲家' not in str(projected_room('书房', stated_place='乙家'))
    for key in ('待核', '推测', '历史经验'):
        card = projected_room(facts={'F1': {**fact, 'basis_type': key}})
        assert '视觉暂认（甲家·未命名房间）' in card['现场清晰度']
    card = projected_room(stated_place='甲家')
    assert '自述确认（甲家，具体房间未命名）' in card['现场清晰度']
    assert '视觉暂认' not in card['现场清晰度']


def test_confirmed_home_still_allows_one_recall_of_its_room(live):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 's', category='住宅')
        room_id = reference(db, parent=home, label='书房')
    live.submit('s', 'visit', '慢看', 'current', 4, {PLACE: '木门', 'capture_id': 'cam'})
    with live.store._transaction(write=True) as db:
        sid = segments.active(db, 's', 'visit', 4)['id']
        field_live.note_space_recognition(db, 's', 'visit', segment_id=sid, at=3, home_id=home,
                                          home_name='甲家', confidence='已确认', source='现场自述')
        job = field_live.next_space_recall(db, 4)
        assert job and job[2][0]['event'] == 'current'
        assert not field_live.note_space_recognition(db, 's', 'visit', segment_id=sid, at=4,
                                                     room_id=42, home_id=home + 100)
        assert field_live.note_space_recognition(db, 's', 'visit', segment_id=sid, at=4,
                                                 room_id=room_id, home_id=home, room_name='书房')
    live.submit('s', 'visit', '慢看', 'next', 9, {PLACE: '书柜', 'capture_id': 'cam'})
    with live.store._transaction() as db:
        assert not field_live.next_space_recall(db, 9)
    live.submit('s', 'visit', '慢看', 'refresh', 10, {PLACE: '隔壁', 'capture_id': 'cam', 'urgent': True})
    with live.store._transaction() as db:
        assert field_live.next_space_recall(db, 10)[2][0]['event'] == 'refresh'


@pytest.mark.parametrize('mode,delay,expected', [
    ('repeat', 4, False), ('occluded', 4, False), ('repeat', 6, True),
    ('new_pixels', 4, True), ('changed_mask', 4, True), ('cleared', 1, True),
    ('confirmed_home', 1, True), ('urgent', 1, True), ('cut', 1, True),
    ('different_stream', 4, True), ('no_pixels', 4, True), ('ordinary', 1, False),
])
def test_back_off_only_on_repeated_weak_evidence(live, mode, delay, expected):
    with live.store._transaction(write=True) as db:
        reference(db, label='书房')
    near = [{'box': [0, 0, 1, .94]}]
    base = {PLACE: '局部画面', 'capture_id': 'cam', 'field_stream': 'a', 'place_relation': 'same'}
    live.original = lambda _, frame: (None if mode == 'no_pixels' else
                                    picture(top=frame == 'later' and mode in ('new_pixels', 'occluded')))
    live.submit('s', 'visit', '慢看', 'earlier', 100, {
        **base, 'tracks': near if mode in ('occluded', 'cleared') else []})
    with live.store._transaction(write=True) as db:
        assert field_live.next_space_recall(db, 100)
        db.execute("""update field_inputs set meta=json_set(meta,'$.live_recalled',1,'$.place_recall','unknown'),
                      done=1 where event='earlier'""")
        if mode == 'confirmed_home':
            sid = segments.active(db, 's', 'visit', 100)['id']
            field_live.note_space_recognition(db, 's', 'visit', segment_id=sid, at=100.5, home_id=789,
                                              home_name='甲家', source='现场自述', confidence='已确认')
    changes = {
        'urgent': {'urgent': True}, 'cut': {'place_relation': 'changed'},
        'different_stream': {'field_stream': 'b'}, 'occluded': {'tracks': near},
        'changed_mask': {'tracks': [{'box': [.3, .3, .5, .5]}]},
    }
    live.submit('s', 'visit', '慢看', 'later', 100 + delay, {**base, **changes.get(mode, {})})
    with live.store._transaction() as db:
        assert bool(field_live.next_space_recall(db, 100 + delay)) == expected
        row = db.execute("select done,meta from field_inputs where event='later'").fetchone()
        assert not row['done'] and 'place_recall' not in row['meta']
