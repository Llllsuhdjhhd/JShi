"""Independent visual, speech and role clocks in the live field projection."""
import json
import sqlite3
from contextlib import closing
from threading import RLock
from types import SimpleNamespace

import pytest

from jshi.situation import field_journal as journal, field_live as live
from jshi.vision.service import VisionService


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.row_factory = sqlite3.Row
        journal.initialize(conn)
        yield conn


def track(db, at, *, name='lux', oid='OBJ-lux', number=1, present=True, status='confirmed'):
    return live.note_tracks(db, 's', 'visit', at, {
        'capture_id': 'camera',
        'owners': {oid: name} if name else {},
        'tracks': [{'track': number, 'presence': 'present' if present else 'not_seen',
                    'object_id': oid, 'identity_status': status}],
    })


def people(db, at):
    return live.read(db, 's', 'visit', at)['people']


def test_voice_and_vision_have_separate_clocks(db):
    track(db, 5)
    assert live.note_speaker(db, 's', 'visit', 3, 'OBJ-lux', 'lux')
    assert not live.note_speaker(db, 's', 'visit', 2, 'OBJ-lux', '旧称')
    person, = people(db, 6)
    assert person['presence'] == '可见' and person['spoken_at'] == 3 and person['presence_at'] == 5
    assert person['speaking'] and person['talking_to'] == '匠石'
    live.note_speaker(db, 's', 'visit', 40, 'OBJ-lux', 'lux')
    assert track(db, 8, name='', present=False)
    person, = people(db, 42)
    assert person['presence'] == '暂不可见' and person['label'] == 'lux' and person['speaking']
    person, = people(db, 60)
    assert not person['speaking'] and not person['talking_to']
    assert not person['companion']


def test_provisional_track_cannot_resurrect_late_name_or_count_twice(db):
    track(db, 10)
    track(db, 12, status='candidate')
    assert not track(db, 11)
    view = journal.view(journal.snapshot(db, 's', 'visit'), 2000)
    assert '1人待核' in view['现场清晰度'] and 'lux' not in view['现场清晰度']
    assert len(view['实时现场']['人物']) == 1
    track(db, 13)
    person, = people(db, 13)
    assert person['object_id'] == 'OBJ-lux' and person['presence'] == '可见'
    track(db, 14, oid='OBJ-B', name='小白')
    view = journal.view(journal.snapshot(db, 's', 'visit'), 2000)
    assert '小白' in view['现场清晰度'] and 'lux' not in view['现场清晰度']
    assert len(view['实时现场']['人物']) == 1


def test_stopped_camera_expires_with_or_without_facts(db, monkeypatch):
    at = 1_800_000_000.
    track(db, at)
    action = {'操作': '新增', '目标': '新', '类别': '人物现况', '对象': 'lux',
              '内容': 'lux 正对镜头', '缺口': '', '依据性质': '目击', '实见人体': True,
              '依据': ['E1'], '关联经过': [], '细项': {'身份': 'lux', '在场': '可见'}}
    row = {'id': 1, 'source': '慢看', 'captured': at, 'text': 'lux 正对镜头', 'meta': '{}', 'members': [1]}
    assert journal.commit_field(db, 's', 'visit', {'E1': row}, {}, {'E1': [action]}, 0)
    monkeypatch.setattr(journal, 'time', lambda: at + 30)
    assert '人物：lux' in journal.clarity_header(journal.snapshot(db, 's', 'visit'))
    for age in (45, 600, 86400 * 31):
        monkeypatch.setattr(journal, 'time', lambda: at + age)
        assert not any(p['presence'] == '可见' for p in people(db, at + age))
        view = journal.view(journal.snapshot(db, 's', 'visit'), 2000)
        assert 'lux' not in view.get('现场清晰度', '')
        assert not view['现场人物']


def test_full_empty_observation_and_privacy(db):
    track(db, 10, name='')
    view = journal.view(journal.snapshot(db, 's', 'visit'), 2000)
    assert 'OBJ-' not in str(view) and 'track:' not in str(view)
    assert live.note_tracks(db, 's', 'visit', 11, {'trajectory': True, 'tracks': []})
    assert people(db, 12)[0]['presence'] == '暂不可见'


def test_people_and_space_can_coexist_with_another_settled_person(db):
    track(db, 11)
    track(db, 12, oid='OBJ-red', name='小红', number=2)
    state = journal.snapshot(db, 's', 'visit')
    state['facts'] = {'F1': {'id': 1, 'kind': '人物现况', 'owner': '小明', 'text': '小明在场',
                             'details': json.dumps({'在场': '可见'}), 'gap': '', 'captured': 15}}
    state.update(stated_place='lux家', live_space={'observed_at': 14, 'location_status': '视觉暂认',
                                                 'home_name': 'lux家', 'room_name': '卧室'})
    view = journal.view(state, 2000)
    assert all(name in view['现场清晰度'] for name in ('lux', '小红', '小明', '视觉暂认（卧室）'))
    assert view['实时现场']['空间']['房间'] == '卧室'
    assert len(view['实时现场']['人物']) == 2 and view['现场人物']['F1']['对象'] == '小明'


def test_unrelated_updates_never_restore_retired_roles(db):
    track(db, 10)
    person = {'kind': '人物现况', 'id': 1, 'owner': 'lux', 'details': '{"在场":"可见","持机":"拿着手机"}'}
    live.sync_person_from_organizer(db, 's', 'visit', person, 8)
    assert people(db, 10)[0]['holding_phone']
    live.sync_person_from_organizer(db, 's', 'visit', {**person, 'details': '{"在场":"可见"}'}, 11)
    track(db, 13)
    live.sync_person_from_organizer(db, 's', 'visit', person, 9)
    assert not people(db, 13)[0]['holding_phone']


def test_visibility_change_bypasses_motion_throttle(monkeypatch):
    runner = object.__new__(VisionService)
    runner.person_delivery_lock = runner.lock = RLock()
    runner.store = SimpleNamespace(known_visual_names=lambda: {'OBJ-lux': 'lux'})
    runner.closed, runner.field_organizer = False, True
    runner.person_state, runner.person_delivery = {}, {}
    marks = []
    runner.on_field_material = lambda *args, **kwargs: marks.append(args[4]['tracks'])
    monkeypatch.setattr('jshi.vision.trajectory.record', lambda *a: None)
    monkeypatch.setattr('jshi.vision.trajectory.read', lambda *a: {'text':'轨迹', 'segments':[], 'evidence':[]})
    def submit(at, present):
        item = SimpleNamespace(subject='s', frame=str(at), source='phone', captured=at, clock={})
        body = dict(track=1, presence=present, identity_status='confirmed', object_id='OBJ-lux',
                    box=[0, 0, 1, 1], last_seen=1.)
        runner._people_material(item, {'result': [body] if present else []}, 'track')
    submit(1., 'present')
    submit(1.1, 'present')
    submit(1.2, 'not_seen')
    submit(1.3, 'present')
    submit(1.4, '')
    assert [items[0]['presence'] if items else '' for items in marks] == ['present','not_seen','present','']


def test_old_schema_upgrades_without_refreshing_speech(db):
    db.execute('drop table field_live_people')
    db.execute("""create table field_live_people(subject text,session text,person_key text,object_id text,
                label text,presence text,holding_phone text,companion text,talking_to text,
                speaking int,source text,confidence text,observed_at real,updated_at real,
                state_version int,evidence text, primary key(subject, session, person_key))""")
    db.execute("""insert into field_live_people values(
        's','visit','OBJ-lux','OBJ-lux','lux','可见','','','',1,'人物轨迹','已确认',10,10,1,'[]')""")
    live.initialize(db)
    person, = people(db, 12)
    assert person['presence'] == '可见' and not person['speaking']
    live.note_speaker(db, 's', 'visit', 11, 'OBJ-lux', 'lux')
    live.initialize(db)
    assert people(db, 13)[0]['speaking']


def test_wake_audience_uses_live_state_and_camera_expiry(db):
    at = 1_800_000_000.
    track(db, at)
    assert journal.has_visible_person(db, 's', 'visit', [], at + 1)
    assert not journal.has_visible_person(db, 's', 'visit', [], at + 600)
    stale_person = {'id': 1, 'kind': '人物现况', 'owner': 'lux', 'captured': at,
                    'details': '{"在场":"可见"}',
                    'track_binding': '{"visual_owner":"OBJ-lux"}'}
    track(db, at + 2, name='', present=False)
    assert not journal.has_visible_person(db, 's', 'visit', [stale_person], at + 2)
    assert not journal.has_visible_person(db, 's', 'visit', [stale_person], at + 600)


def test_camera_downgrade_survives_late_organizer(tmp_path):
    from tests.test_field_speaker_attribution import engine
    from tests.test_field_tracker_measurements import _settle_pending
    from tests.test_person_reentry import observation
    worker = engine(tmp_path, lambda *a, **k: pytest.fail('local confirmation only'))
    worker.submit('stone', 'visit', '人物', 'frame1', 10, observation(10, 10, 1))
    with worker.store._transaction(write=True) as db:
        live.note_tracks(db, 'stone', 'visit', 11, observation(11, 10, 1, weak=True))
    _settle_pending(worker)
    with worker.store._transaction() as db:
        view = journal.view(journal.snapshot(db, 'stone', 'visit'), 2000)
    assert '1人待核' in view['现场清晰度'] and '小林' not in view['现场清晰度']
    assert not view['现场人物']


def test_rebinding_fact_retires_only_its_own_placeholder(db):
    # The organizer briefly loses the interval while retaining an old name.
    # Next pass identifies the same fact on track 25, in the same frame.
    fact = {'kind': '人物现况', 'id': 1132, 'owner': 'lux',
            'details': '{"在场":"可见","视觉身份":{"状态":"已确认","称呼":"lux"}}',
            'track_binding': '{"state":"待核","segment":null}'}
    live.sync_person_from_organizer(db, 's', 'visit', fact, 10)
    placeholder, = people(db, 10)
    assert not placeholder['object_id'] and placeholder['confidence'] == '待核'
    # A different person with an identical display name is not involved.
    track(db, 10, number=2, oid='OBJ-other')
    live.note_speaker(db, 's', 'visit', 10, 'OBJ-lux', 'lux')
    bound = dict(fact, track_binding=json.dumps({
        'state': '本段对应', 'segment': {'run': 'r', 'track': 25, 'start': 4, 'to': 10,
                                      'confirmed_owner': 'OBJ-lux'}}))
    live.sync_person_from_organizer(db, 's', 'visit', bound, 10)
    now = {p['person_key']: p for p in people(db, 10)}
    assert set(now) == {'OBJ-lux', 'OBJ-other'}
    assert now['OBJ-lux']['fact_id'] == 1132 and now['OBJ-lux']['speaking']
    assert not now['OBJ-other']['fact_id']
    track(db, 12, number=25, present=False)
    assert [p['person_key'] for p in people(db, 13) if p['presence'] == '可见'] == ['OBJ-other']


def test_downgraded_fact_does_not_make_a_speaker_visible_again(db):
    live.note_speaker(db, 's', 'visit', 8, 'OBJ-lux', 'lux')
    fact = {'kind': '人物现况', 'id': 12, 'owner': 'lux', 'details': '{"在场":"可见"}',
            'track_binding': '{"visual_owner":"OBJ-lux"}'}
    live.sync_person_from_organizer(db, 's', 'visit', fact, 9)
    track(db, 10, present=False)
    segment = {'run': 'r', 'track': 3, 'start': 11, 'to': 11,
               'candidate_owner': 'OBJ-lux', 'identity_pending': True}
    pending = dict(fact, track_binding=json.dumps({'state': '本段对应', 'segment': segment}))
    live.sync_person_from_organizer(db, 's', 'visit', pending, 11)
    current, known = people(db, 11)
    assert current['presence'] == '可见' and not current['object_id']
    assert current['confidence'] == '待核'
    assert known['speaking'] and known['presence'] == '暂不可见'
    assert known['presence_at'] == 10


def test_name_alone_cannot_reveal_an_offscreen_speaker_or_move_a_track(db):
    live.note_speaker(db, 's', 'visit', 7, 'OBJ-lux', 'lux')
    description = {'kind': '人物现况', 'owner': 'lux', 'id': 1, 'details': '{"在场":"可见"}'}
    live.sync_person_from_organizer(db, 's', 'visit', description, 8)
    participants = {p['person_key']: p for p in people(db, 8)}
    assert participants['OBJ-lux']['presence'] == '暂不可见'
    assert participants['fact:1']['object_id'] == ''
    track(db, 10)
    live.sync_person_from_organizer(db, 's', 'visit', dict(description, id=2), 12)
    known = next(p for p in people(db, 12) if p['object_id'])
    assert known['presence_at'] == 10 and not known['fact_id']
