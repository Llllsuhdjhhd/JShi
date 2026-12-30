"""Isolated regressions for v3 decoupled real-time person/space state, watermarks, fast grounding & SayHello two-state sync."""
import json
from time import time

import pytest

from jshi.app.visual_arrival import FocusItem
from jshi.sayhello import AudienceContext, SayHelloCoordinator
from jshi.situation import (
    field_batch,
    field_journal as journal,
    field_live,
    field_places,
    place_learning,
    place_segments,
)
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.store import SituationStore
from tests.test_place_grounding import finding, live, submit  # noqa: F401
from tests.test_place_learning import geometry, photos, shot
from tests.test_place_segments import see, tell


def test_stale_organizer_cannot_overwrite_newer_room_or_person(tmp_path):
    store = SituationStore(tmp_path / 'watermark.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        # t=10: observe Bedroom in segment 1
        db.execute(
            "insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent) "
            "values(1,'stone','s1','慢看','f1','所处环境',10,10,'卧室书桌与白墙','{\"sample_frame\":\"f1\",\"evidence\":[\"f1\"]}', 'field',0)"
        )
        place_segments.observe(db, 'stone', 's1', 1, 10.0, '慢看', 'f1', '卧室书桌与白墙', {'sample_frame': 'f1'})
        # t=13: enter Living Room (hard segment cut) + person lux visible
        db.execute(
            "insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent) "
            "values(2,'stone','s1','慢看','f2','所处环境',13,13,'客厅沙发与茶几','{\"sample_frame\":\"f2\",\"evidence\":[\"f2\"],\"place_relation\":\"changed\"}', 'field',1)"
        )
        place_segments.observe(
            db, 'stone', 's1', 2, 13.0, '慢看', 'f2', '客厅沙发与茶几',
            {'sample_frame': 'f2', 'place_relation': 'changed'},
        )
        living_room = field_places.new_unit(db, 'stone', category='客厅')
        field_places.bind(db, 'stone', living_room, '客厅', [2])
        seg2 = place_segments.active(db, 'stone', 's1', 13.0)
        field_live.note_space_recognition(
            db, 'stone', 's1', segment_id=seg2['id'], at=13.0,
            room_id=living_room, room_anchor=f'unit:{living_room}', room_name='客厅', room_category='客厅',
            source='原图复认', confidence='暂认', frame='f2', input_id=2,
        )
        field_live.note_tracks(
            db, 'stone', 's1', 13.0,
            {
                'capture_id': 'c1',
                'owners': {'OBJ-lux': 'lux'},
                'tracks': [{'track': 1, 'presence': 'present', 'object_id': 'OBJ-lux', 'identity_status': 'confirmed'}],
            },
            input_id=2,
        )

        # t=18: delayed organizer batch from t=10 finishes with stale Bedroom and stale offscreen lux
        batch = {'E1': {'id': 1, 'source': '慢看', 'captured': 10.0, 'text': '卧室书桌与白墙，lux暂不在画面内。', 'meta': '{}', 'members': [1]}}
        actions = {'E1': [
            {
                '操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '卧室',
                '内容': '卧室书桌与白墙。', '缺口': '', '依据性质': '目击',
                '实见人体': False, '依据': ['E1'], '关联经过': [],
                '细项': {'所在': '卧室', '所见': '书桌与白墙'},
            },
            {
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': 'lux',
                '内容': 'lux暂不可见，正在手持手机。', '缺口': '', '依据性质': '目击',
                '实见人体': False, '依据': ['E1'], '关联经过': [],
                '轨迹对应': {'state': '本段对应', 'visual_owner': 'OBJ-lux', 'segment': {'confirmed_owner': 'OBJ-lux'}},
                '细项': {'身份': 'lux', '在场': '暂不可见', '持机': '手持手机', '同行': '同行'},
            },
        ]}
        assert journal.commit_field(db, 'stone', 's1', batch, {}, actions, journal.version(db, 'stone'))

        # Stale Bedroom must NOT appear as active current room card
        active_space_facts = [f for f in journal.facts(db, 'stone', 's1') if f['kind'] == '所在与所见']
        assert not active_space_facts

        # Live space remains Living Room (segment 2)
        snap = journal.snapshot(db, 'stone', 's1')
        assert snap['live_space']['room_name'] == '客厅'
        assert snap['live_space']['segment_id'] == seg2['id']
        assert '视觉暂认（客厅）' in journal.clarity_header(snap)

        # Live person keeps newer '可见' presence at t=13 while adopting missing narrative role '手持手机'
        lux_live = next(p for p in snap['live_people'] if p['person_key'] == 'OBJ-lux')
        assert lux_live['presence'] == '可见'
        assert lux_live['observed_at'] == 13.0
        assert lux_live['holding_phone'] == '手持手机'


def test_visible_supplement_does_not_resurrect_cleared_roles(tmp_path):
    store = SituationStore(tmp_path / 'roles.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': 10.0, 'text': 'lux手持手机与匠石交谈。', 'meta': '{}', 'members': [1]}}
        a1 = {'E1': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': 'lux',
            '内容': 'lux手持手机与匠石交谈。', '缺口': '', '依据性质': '目击',
            '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {'身份': 'lux', '在场': '可见', '持机': '手持手机', '同行': '同行', '交谈对象': '匠石'},
        }]}
        assert journal.commit_field(db, 'stone', 's1', b1, {}, a1, journal.version(db, 'stone'))
        fact = journal.facts(db, 'stone', 's1')[0]

        # Back on screen (可见), model explicitly leaves 持机/交谈对象 blank -> must NOT resurrect them
        b2 = {'E1': {'id': 2, 'source': '慢看', 'captured': 15.0, 'text': 'lux放下手机安静看电脑。', 'meta': '{}', 'members': [2]}}
        a2 = {'E1': [{
            '操作': '补充', '目标': 'F1', '类别': '人物现况', '对象': 'lux',
            '内容': 'lux放下手机安静看电脑。', '缺口': '', '依据性质': '目击',
            '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {'身份': 'lux', '在场': '可见', '持机': '', '同行': '', '交谈对象': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', b2, {'F1': fact}, a2, journal.version(db, 'stone'))
        updated = journal.describe_fact(journal.facts(db, 'stone', 's1')[0])['细项']
        assert '持机' not in updated and '交谈对象' not in updated and '同行' not in updated


def test_live_space_recall_runs_immediately_and_settle_reuses_result(tmp_path, monkeypatch):
    from jshi.situation import place_recall

    store = SituationStore(tmp_path / 'live_recall.db')
    ef = EnvironmentField.__new__(EnvironmentField)
    ef.store = store
    ef.ask = lambda *a, **k: {}
    ef.slow_ask = None
    ef.original = None
    ef.on_commit = None
    ef.on_error = None
    ef.legacy_places = False
    ef.review_retry = 0
    ef.field_retry = 0
    ef._anchor_check = {}
    ef.condition = __import__('threading').Condition()

    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        room = field_places.new_unit(db, 'stone', category='卧室')
        field_places.bind(db, 'stone', room, '卧室', [0])
        room_anchor = field_places.unit(db, 'stone', room)['anchor']
        db.execute("insert into field_place_views values(?,?,?,?,?)", (room, 'stone', 'ref-1', json.dumps([0.0] * 192), ''))
        # Seed an already-done input so bootstrap is false and field_batch waits 10s
        db.execute(
            "insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) "
            "values(1,'stone','s1','慢看','f0','所处环境',?,?, '旧画面', '{}', 'field',0,1)",
            (now - 30, now - 30),
        )
        db.execute("insert into field_versions values('stone',1,'s1',?,'[]','[1]')", (now - 30,))

    # Submit a brand-new slow-look frame (normally waits 10s in field_batch!)
    ef.submit(
        'stone', 's1', '慢看', 'f-live', now,
        {PLACE: '白色推拉衣柜与木门', 'evidence': ['f-live'], 'sample_frame': 'f-live', 'observed_since': now - 1},
    )

    # _next('field') must immediately dispatch 'space_recall' without waiting 10s
    job, delay = ef._next('field')
    assert delay is None and job is not None and job[0] == 'space_recall'

    recall_calls = []

    def fake_recognize(st, subj, row, meta, ask):
        recall_calls.append(row['id'])
        return {'recognized_unit': room_anchor, 'unit_name': '卧室', 'unit_basis': '门框与衣柜吻合', 'place_recall': 'matched'}

    monkeypatch.setattr(place_recall, 'recognize', fake_recognize)
    assert ef._run_space_recall('stone', job[2][0]) is True
    assert len(recall_calls) == 1

    # Snapshot immediately sees 视觉暂认（卧室） before organizer runs
    with store._transaction() as db:
        snap = journal.snapshot(db, 'stone', 's1')
        assert snap['live_space']['room_name'] == '卧室'
        assert snap['live_space']['location_status'] == '视觉暂认'
        assert '视觉暂认（卧室）' in journal.clarity_header(snap)
        rendered = journal.view(snap, 2000)
        assert '实时现场' in rendered and rendered['实时现场']['空间']['房间'] == '卧室'

        # Calling next_space_recall again must NOT re-trigger on the same frame
        assert field_live.next_space_recall(db, now + 0.5) is None


def test_inferred_home_respects_span_and_hard_cut_and_does_not_weld_new_room(live):
    # Two burst frames 1.0s apart (<1.5s) must NOT infer home
    f1 = see(live, 1)
    f2 = see(live, 2)
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', anchor='home:OBJ-lux', category='住宅')
        old_room = field_places.new_unit(db, 'stone', category='书房', parent=home)
        place_segments.attach(db, 'stone', [f1], old_room, reason='原图复认')
        place_segments.attach(db, 'stone', [f2], old_room, reason='原图复认')
        assert field_places.inferred_session_home(db, 'stone', 's', 'OBJ-lux', 5) is None

    # A third frame >= 1.5s later satisfies span
    f3 = see(live, 4)
    with live.store._transaction(write=True) as db:
        place_segments.attach(db, 'stone', [f3], old_room, reason='原图复认')
        assert field_places.inferred_session_home(db, 'stone', 's', 'OBJ-lux', 6) == home

    # A brand-new room stated without saying "我家" must NOT silently weld parent=home
    f_new = see(live, 8, marker=2)
    tell(live, 9, '这是会议室。')
    submit(live, finding('这是会议室。', noun='会议室', name='会议室', home='沿用'))
    with live.store._transaction() as db:
        new_owner = place_segments.owner(db, 'stone', f_new)
        assert new_owner['room'] and new_owner['room'] != old_room
        assert field_places.unit(db, 'stone', new_owner['room'])['parent'] is None

    # A hard segment cut ('采集重启' via new capture_id) invalidates inferred home
    live.submit(
        'stone', 's', '慢看', 'f10', 10,
        {PLACE: '新走廊', 'evidence': ['f10'], 'sample_frame': 'f10', 'capture_id': 'cam-restarted'},
    )
    with live.store._transaction() as db:
        assert field_places.inferred_session_home(db, 'stone', 's', 'OBJ-lux', 12) is None


def test_reusable_prior_room_clause_scoped_question_and_return_phrase(live):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, 'stone', category='住宅')
        room = field_places.new_unit(db, 'stone', category='卧室', parent=home)
        # Trailing conversational question must not block explicit back-reference in clause 1
        assert field_places._reusable_prior_room(
            db, 'stone', home, '卧室', None, False, '这就是昨天看过的那个卧室，你看到了吗？'
        ) == room
        # Natural return phrasing reuses the unique room
        assert field_places._reusable_prior_room(
            db, 'stone', home, '卧室', None, False, '我们回卧室了，你看清楚了吗？'
        ) == room
        # Question directly on the referring clause still raises ROOM_NAME_UNCLEAR
        with pytest.raises(ValueError, match=field_places.ROOM_NAME_UNCLEAR):
            field_places._reusable_prior_room(
                db, 'stone', home, '卧室', None, False, '这是昨天看过的那个卧室吗？'
            )


def test_one_way_pan_bridge_accepts_archive_confirmed_anchor_only(live, monkeypatch):
    photos(live)
    root = shot(live, 1)
    shot(live, 3)
    end = shot(live, 6)
    geometry(monkeypatch, (1, 3), (3, 6))
    with live.store._transaction(write=True) as db:
        room = field_places.new_unit(db, 'stone', category='卧室')
        # Confirmed archive anchor (non-tentative '原件确认', no spoken statement)
        place_segments.attach(db, 'stone', [root], room, basis=[root], reason='原件确认')
        place_segments.start(db, 'stone', 's', 6, end, '视角中断')
        place_learning.queue_view(db, 'stone', end)
        job = dict(db.execute('select * from field_place_learning where input_id=?', (end,)).fetchone())

    called = []
    def ask(prompt, *, images, material, response_schema):
        called.append(prompt)
        return {'画面依据': '门框与窗框连续衔接', '图1': '背景可辨', '跨界': '未见'}

    place_learning.process(live.store, 'stone', job, ask=ask)
    assert len(called) == 1
    with live.store._transaction() as db:
        assert place_segments.owner(db, 'stone', end)['room'] == room


def test_fast_grounding_window_and_sayhello_two_state_handshake(tmp_path):
    store = SituationStore(tmp_path / 'fast_and_sh.db')
    now = 1000.0
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            "insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) "
            "values(1,'stone','s1','交谈陈述','u0','近期经过',900,900,'lux说：你好','{\"speaker_words\":\"你好\"}','field',0,1)"
        )
        # Explicit completed place statement -> due after 0.4s (not 2.5s)
        db.execute(
            "insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) "
            "values(2,'stone','s1','交谈陈述','u1','近期经过',?,?, 'lux说：这里是书房。',?, 'field',0,0)",
            (now, now, json.dumps({'speaker_words': '这里是书房。', 'speaker_object': 'OBJ-lux', 'speaker_status': 'confirmed'})),
        )
        job_early, delay_early = field_batch.choose(db, now + 0.1)
        assert job_early is None and delay_early == pytest.approx(0.3, abs=0.05)
        job_ready, delay_ready = field_batch.choose(db, now + 0.45)
        assert job_ready is not None and delay_ready is None

    # SayHello two-state handshake: reply != resolved; spontaneous field closure cancels pending opportunity
    coord = SayHelloCoordinator(tmp_path / 'sayhello.db')
    scene = AudienceContext(session_id='s1', identity_confirmed=True, identified_object_ids=('OBJ-lux',))
    q_row = {
        'id': 7, 'version': 2, 'active': 1, 'question_state': '待弄清',
        'text': '这里是书房还是卧室？', 'details': json.dumps({'空间核对': 'OBJ-lux'}),
    }
    coord.sync_field_question('stone', 's1', q_row, now=now)
    item = FocusItem(kind='question', priority=50, text=q_row['text'], fingerprint='field_q:7:这里是书房还是卧室？', raw=q_row)
    chosen, _, _ = coord.arbitrate_visual_focus('stone', [item], audience=scene, now=now)
    assert chosen is not None and chosen.opportunities[0].opportunity_id == 'field_q:stone:Q7'
    assert coord.visual_current('stone', chosen.opportunities, scene, now=now + 1) is True

    # User replies "你猜猜看" -> SayHello logs reply trace but does NOT resolve the ambiguity
    assert coord.note_field_question_reply('stone', 7, reply_ref='u2', now=now + 2) is True
    assert coord.visual_current('stone', chosen.opportunities, scene, now=now + 3) is True

    # Environment Field resolves the question spontaneously -> SayHello immediately drops it
    assert coord.resolve_field_questions('stone', [7], reason='field_resolved', now=now + 4) == 1
    assert coord.visual_current('stone', chosen.opportunities, scene, now=now + 5) is False
    assert coord.arbitrate_visual_focus('stone', [item], audience=scene, now=now + 5) == (None, '', ())
