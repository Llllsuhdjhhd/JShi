"""Regression tests grounded in the 2026-12-27 20:13–20:25 multi-room live test."""

from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace

from PIL import Image
import pytest

from jshi.app import voice_receipts
from jshi.recognition.acquaintance import AcquaintanceStore
from jshi.recognition.profile import ObjectProfile, ObjectProfileRepository
from jshi.situation import (
    field_archive,
    field_batch,
    field_experience,
    field_journal as journal,
    field_places as places,
    field_protocol as protocol,
    field_watches as watches,
    identity_commit,
    place_admission,
    place_evidence,
    place_grounding,
    place_segments as segments,
)
from jshi.subject import situation as subject_situation
from jshi.subject.wakeups import WakeQueue
from jshi.voice.jev import explicit_name
from jshi.voice.jev_work import read_work


def _make_jpeg(color=(80, 120, 160), size=(64, 48)):
    img = Image.new('RGB', size, color)
    buf = BytesIO()
    img.save(buf, format='JPEG', quality=85)
    return buf.getvalue()


def _make_rich_jpeg(seed=0, size=(160, 120)):
    """Create a textured JPEG that passes place_gallery.inspectable."""
    img = Image.new('RGB', size, (220, 220, 220))
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            r = (x * 7 + y * 3 + seed * 37) % 256
            g = (x * 5 - y * 11 + seed * 19) % 256
            b = (x * 13 + y * 17 + seed * 53) % 256
            if (x // 16 + y // 16 + seed) % 2 == 0:
                px[x, y] = (r, g, b)
            else:
                px[x, y] = (255 - r, 255 - g, b)
    buf = BytesIO()
    img.save(buf, format='JPEG', quality=90)
    return buf.getvalue()


def _init_db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    journal.initialize(db)
    places.initialize(db)
    place_evidence.initialize(db)
    watches.initialize(db)
    return db


def test_save_pixels_reclaims_unreferenced_history_and_protects_refs(monkeypatch):
    db = _init_db()
    img_old = _make_jpeg((10, 20, 30))
    img_ref = _make_jpeg((40, 50, 60))
    img_new = _make_jpeg((70, 80, 90))
    img_extra = _make_jpeg((100, 110, 120))
    # Cap slightly above two small images so the third forces eviction.
    cap = len(img_old) + len(img_ref) + 64
    monkeypatch.setenv('JSHI_FIELD_PIXEL_BYTES', str(cap))

    # Old finished session input whose image is not referenced by any place view/evidence.
    db.execute(
        """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values('stone','s_old','慢看','e1','所处环境',1000.0,1000.0,'old',?,'field',0,1)""",
        (json.dumps({'sample_frame': 'f_old', 'evidence': ['f_old']}),),
    )
    # Old reference view that MUST be protected.
    db.execute(
        """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values('stone','s_old','慢看','e2','所处环境',1001.0,1001.0,'ref',?,'field',0,1)""",
        (json.dumps({'sample_frame': 'f_ref', 'evidence': ['f_ref']}),),
    )
    db.execute("insert into field_place_views values(1,'stone','f_ref','[]','门框')")

    journal.save_pixels(db, 'stone', {'f_old': img_old, 'f_ref': img_ref})
    assert db.execute('select count(*) from field_pixels').fetchone()[0] == 2

    # Saving a new frame in a new session reclaims f_old and preserves f_ref.
    db.execute(
        """insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values('stone','s_new','慢看','e3','所处环境',20000.0,20000.0,'new',?,'field',0,1)""",
        (json.dumps({'sample_frame': 'f_new', 'evidence': ['f_new']}),),
    )
    journal.save_pixels(db, 'stone', {'f_new': img_new})

    frames = {r[0] for r in db.execute('select frame from field_frames')}
    assert 'f_ref' in frames
    assert 'f_new' in frames
    assert 'f_old' not in frames

    # When only protected images remain and cap is exceeded, save_pixels refuses and increments rejected.
    journal.save_pixels(db, 'stone', {'f_extra': img_extra})
    assert db.execute('select rejected from field_pixel_usage').fetchone()[0] == 1


def test_backfill_pixels_recovers_missing_and_skips_withdrawn(monkeypatch):
    db = _init_db()
    monkeypatch.setenv('JSHI_FIELD_PIXEL_BYTES', str(1024 * 1024))
    db.execute('create table withdrawn_frames(subject text, frame text, primary key(subject,frame))')
    db.execute("insert into withdrawn_frames values('stone','f_bad')")
    originals = {'f_ok': _make_jpeg((12, 34, 56)), 'f_bad': _make_jpeg((78, 90, 12))}
    calls = []

    def reader(subject, frame):
        calls.append((subject, frame))
        return originals.get(frame)

    missing = journal.backfill_pixels(db, 'stone', ['f_ok', 'f_bad'], reader)
    assert missing == ['f_bad']
    assert calls == [('stone', 'f_ok')]
    assert db.execute("select 1 from field_frames where subject='stone' and frame='f_ok'").fetchone()


def test_place_admission_blocks_missing_pixels_and_doorway_sightline():
    db = _init_db()
    rich = _make_rich_jpeg(1)
    # 1. Missing pixels -> refused even with rich boundary description.
    row_no_px = {
        'id': 1, 'session': 's1', 'captured': 100.0, 'source': '慢看',
        'text': '室内左侧有浅色木门，右侧有推拉门衣柜和床，两者相邻。',
        'meta': json.dumps({'sample_frame': 'f_missing', 'evidence': ['f_missing']}),
    }
    action_bedroom = {'场所概念词': '卧室', '单列理由': '独立围合空间'}
    with pytest.raises(ValueError, match='缺少可核验的原图'):
        place_admission.admit(db, 'stone', action_bedroom, [row_no_px], {1: {}}, set())

    # 2. Doorway sightline ("门后可见浴室镜面与洗手台") -> cannot become standalone 卫浴区.
    journal.save_pixels(db, 'stone', {'f_door': rich})
    row_door = {
        'id': 2, 'session': 's1', 'captured': 101.0, 'source': '慢看',
        'text': '室内，左侧白门带铜色门把手，右侧墙壁有开关面板，门后可见浴室镜面与洗手台。',
        'meta': json.dumps({'sample_frame': 'f_door', 'evidence': ['f_door']}),
    }
    action_bath = {'场所概念词': '卫浴区', '单列理由': '独立围合空间'}
    with pytest.raises(ValueError, match='透过门框或镜面望见的相邻区域'):
        place_admission.admit(db, 'stone', action_bath, [row_door], {2: {}}, set())

    # 3. Genuine bedroom with inspectable original -> accepted.
    row_bed = {
        'id': 3, 'session': 's1', 'captured': 102.0, 'source': '慢看',
        'text': '室内，左侧木门，右侧白色推拉衣柜与书架并排靠墙，天花板有吸顶灯。',
        'meta': json.dumps({'sample_frame': 'f_bed', 'evidence': ['f_bed']}),
    }
    journal.save_pixels(db, 'stone', {'f_bed': _make_rich_jpeg(2)})
    concept, home = place_admission.admit(db, 'stone', action_bedroom, [row_bed], {3: {}}, set())
    assert concept == '卧室'
    assert home is None


def test_place_grounding_schema_coercion_and_deny_room():
    db = _init_db()
    # Create an unnamed bad 卫浴区 profile from the current session.
    bad_id = places.new_unit(db, 'stone', category='卫浴区')
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(10,'stone','s1','慢看','e10','所处环境',100.0,100.0,'白门后见浴室镜面与洗手台',?,'field',0,1)""",
        (json.dumps({'sample_frame': 'f10', 'evidence': ['f10']}),),
    )
    db.execute(
        "insert into field_experiences(profile,category,content,basis) values(?,'布局与出入口','白门后见浴室镜面与洗手台','[10]')",
        (bad_id,),
    )
    # Prepare pointing context with no current image; schema must still allow '眼前' and '非独立房间'.
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(11,'stone','s1','交谈陈述','e11','近期经过',120.0,120.0,'lux说：洗手台在过道边上，这不算一个房间。',?,'field',0,0)""",
        (json.dumps({'speaker_object': 'p_lux', 'speaker_words': '洗手台在过道边上，这不算一个房间。',
                     'owners': {'p_lux': 'lux'}, 'speaker_status': 'recognized', 'evidence': ['u11']}),),
    )
    batch = {'E1': dict(db.execute('select * from field_inputs where id=11').fetchone())}
    ctx = place_grounding.prepare(db, 'stone', 's1', batch)
    schema = protocol.field_schema(batch, {}, pointing=ctx)['schema']
    raw = {
        '地点指认': {
            'E1': {'指向': '眼前', '原话': '洗手台在过道边上，这不算一个房间。', '回指图': '无',
                   '参照词': [], '住宅': '沿用', '关系': '非独立房间', '场所名词': '洗手台',
                   '称呼': '', '称呼作用': '无', '多余字段': 'drop'},
            'E99': {'指向': '无指认'},
        },
        'E1': [{'操作': '不写', '依据': ['E1']}],
    }
    coerced = protocol.coerce_to_schema(raw, schema, schema_name='environment_field')
    assert set(coerced['地点指认']) == {'E1'}
    assert '多余字段' not in coerced['地点指认']['E1']
    # Negative branch with stray empty fields normalizes cleanly.
    neg = protocol.coerce_to_schema(
        {'地点指认': {'E1': {'指向': '无指认', '原话': '', '称呼': ''}}, 'E1': [{'操作': '不写', '依据': ['E1']}]},
        schema,
        schema_name='environment_field',
    )
    assert neg['地点指认']['E1'] == {'指向': '无指认'}

    # Commit the denial and confirm bad 卫浴区 profile is deactivated.
    place_grounding.commit(db, 'stone', 's1', batch, ctx, coerced['地点指认'])
    assert db.execute('select active from field_profiles where id=?', (bad_id,)).fetchone()[0] == 0

    # Human speech uses DIALOGUE_WINDOW (2.5s) regardless of keywords; visual stays at 10s.
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(12,'stone','s1','交谈陈述','e12','近期经过',200.0,200.0,'lux说：朋友平时都喊我老陆。',?,'field',0,0)""",
        (json.dumps({'speaker_object': 'p_lux', 'speaker_words': '朋友平时都喊我老陆。',
                     'owners': {'p_lux': 'lux'}, 'speaker_status': 'confirmed', 'evidence': ['u12']}),),
    )
    db.execute('update field_inputs set done=1 where id=11')
    job, delay = field_batch.choose(db, now=200.5)
    assert job is None and delay is not None and delay <= field_batch.DIALOGUE_WINDOW
    job, _ = field_batch.choose(db, now=202.6)
    assert job is not None and '2.5秒' in job[2][0]['batch_reason']

    # Visual-only observation batch keeps the 10s window.
    db.execute('update field_inputs set done=1 where id=12')
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(13,'stone','s1','慢看','e13','所处环境',210.0,210.0,'室内有木桌与椅子',?,'field',0,0)""",
        (json.dumps({'sample_frame': 'f13', 'evidence': ['f13'], 'observed_since': 209.0}),),
    )
    job, delay = field_batch.choose(db, now=215.0)
    assert job is None and delay is not None and abs(delay - 5.0) < 0.01


def test_explicit_name_and_homophone_spelling_protection(tmp_path):
    assert explicit_name('嗯，Lex 跟陆兴是同一个人，我又叫陆兴啊，我的中文名字叫陆兴呀。') == '陆兴'
    assert explicit_name('我觉得这个方案挺好。') == ''
    assert explicit_name('他叫张三，是我同事。') == ''

    db_path = tmp_path / 'subject.sqlite3'
    repo = ObjectProfileRepository(db_path)
    acq = AcquaintanceStore(db_path)
    lux = repo.create(ObjectProfile(object_id='p_lux', label='lux', status='confirmed', source='manual'))
    acq.record_name_claim('stone', 's_old', 'u_old', '陆信', '我叫陆信', 'spelling_confirmation',
                          person=lux.object_id, certainty='confirmed')

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    journal.initialize(db)
    db.execute(
        """insert into field_identity_claims(id,subject,session,kind,fact,name,name_kind,source,introducer,evidence,created,updated,place_units)
           values(1,'stone','s_new','person',1,'陆兴','正式名字','自述','',?,100,100,'[]')""",
        (json.dumps({'input': 10912, 'speaker_status': 'recognized', 'speaker_object': 'p_lux'}),),
    )
    decision = {'C1': {'决定': '对应已有', '档案': 'P1', '写法': '陆兴', '绑定面孔': [], '上级': '无', '并入': [], '理由': '自述中文名'}}
    claim = dict(db.execute('select * from field_identity_claims where id=1').fetchone())
    claim['code'] = 'C1'
    codes = {'profiles': {'P1': 'p_lux'}, 'faces': {}, 'places': {}, 'scope': {'C1': {'P1'}}}
    deferred = []
    identity_commit.apply(db, repo, decision, [claim], codes, acquaintance=acq, subject='stone', deferred_writes=deferred)
    db.commit()
    for write_op in deferred:
        write_op()
    # Homophone must NOT be solidified directly into object_profiles.aliases.
    assert '陆兴' not in repo.get('p_lux').aliases
    # Spelling review keeps verified 陆信 and holds homophone 陆兴 out of
    # object_profiles.aliases and usable_spoken_names (no repeat prompt since
    # 陆信 already has written/spelled confirmation).
    ctx = acq.context('stone', 'p_lux')
    assert ctx.get('confirmed_name_spelling') == '陆信'
    assert '陆兴' not in (ctx.get('possible_reported_names') or [])
    hold = db.execute(
        "select established, needs_check from spoken_spelling_holds where subject='stone' and input_id='field-identity-1'"
    ).fetchone()
    assert hold is not None and hold[0] == '陆信' and hold[1] == 0

    # Confirmed speaker self-report includes own profile in _claim_codes and
    # adds a genuinely distinct alias (e.g. "Lex") directly.
    claim_lex = {
        'id': 2, 'subject': 'stone', 'session': 's_new', 'kind': 'person', 'fact': 1,
        'name': 'Lex', 'name_kind': '外号', 'source': '自述', 'introducer': '',
        'evidence': json.dumps({'input': 10912, 'speaker_status': 'confirmed', 'speaker_object': 'p_lux'}),
        'faces': '[]', 'place_units': '[]',
    }
    packed, codes_lex = field_experience._claim_codes([claim_lex], repo)
    assert 'R1' in packed[0][1]['candidates'] and codes_lex['profiles']['R1'] == 'p_lux'
    db.execute(
        """insert into field_identity_claims(id,subject,session,kind,fact,name,name_kind,source,introducer,evidence,created,updated,place_units)
           values(2,'stone','s_new','person',1,'Lex','外号','自述','',?,101,101,'[]')""",
        (claim_lex['evidence'],),
    )
    deferred_lex = []
    identity_commit.apply(
        db, repo,
        {'C1': {'决定': '对应已有', '档案': 'R1', '写法': 'Lex', '绑定面孔': [], '上级': '无', '并入': [], '理由': '本人确认新别名'}},
        [{**claim_lex, 'code': 'C1'}], codes_lex, acquaintance=acq, subject='stone', deferred_writes=deferred_lex,
    )
    db.commit()
    for write_op in deferred_lex:
        write_op()
    assert 'Lex' in repo.get('p_lux').aliases

    # Reject creating a second person profile for a confirmed speaker self-report.
    with pytest.raises(ValueError):
        identity_commit.guard(
            {**claim_lex, 'code': 'C1'},
            {'决定': '新建', '档案': '新', '写法': 'Lex', '绑定面孔': [], '上级': '无', '并入': [], '理由': '新建'},
            codes_lex,
        )


def test_archive_keeps_late_person_statement_and_skips_late_visual_pose():
    db = _init_db()
    field_archive.initialize(db)
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(100,'stone','s1','交谈陈述','e100','近期经过',10.0,10.0,'lux说：朋友平时都喊我老陆。',?,'field',0,1)""",
        (json.dumps({'speaker_object': 'p_lux', 'speaker_words': '朋友平时都喊我老陆。',
                     'owners': {'p_lux': 'lux'}, 'speaker_status': 'confirmed', 'evidence': ['u100']}),),
    )
    db.execute(
        """insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done)
           values(101,'stone','s1','慢看','e101','现场人物',10.0,10.0,'lux低头坐着',?,'field',0,1)""",
        (json.dumps({'sample_frame': 'f101', 'owners': {'p_lux': 'lux'}, 'evidence': ['f101']}),),
    )
    changes = [
        {'处置': '补记当时', '类别': '人物现况', '对象': 'lux', '事实': 1, '内容': 'lux自述朋友喊他老陆', '依据': [100]},
        {'处置': '补记当时', '类别': '人物现况', '对象': 'lux', '事实': 1, '内容': 'lux低头坐着', '依据': [101]},
    ]
    db.execute("insert into field_versions values('stone',1,'s1',12.0,?,?)",
               (json.dumps(changes, ensure_ascii=False), json.dumps([100, 101])))
    field_archive.enroll(db, 'stone')
    statuses = {
        r[0]: r[1]
        for r in db.execute(
            "select change_idx, status from field_review_items where subject='stone' and lane='person' and version=1"
        )
    }
    assert statuses == {0: '待处理', 1: '已跳过'}


def test_watch_reopen_precreation_filter_wakeup_cooldown_and_receipt_guard():
    db = _init_db()
    # 1. A reviewer (e.g. 主认知) updating a READY watch with a note (no keyword
    #    dependency) returns it to OPEN; an unattributed update keeps READY.
    db.execute(
        """insert into field_watches(id,subject,session,status,origin,owner,goal,condition,trigger_kinds,progress,created_at,updated_at,expires_at)
           values(37,'stone','s1',?,'快思考','lux','回来打招呼','对方离开后重新出现在画面中','["视觉"]','[]',100.0,100.0,200.0)""",
        (watches.READY,),
    )
    changed, became_ready = watches.apply_actions(
        db, 'stone', 's1', [{'操作': '更新', '编号': 'W37', '进展': '现场还在动，先观察'}], origin='主认知', now=105.0
    )
    assert changed and not became_ready
    assert db.execute('select status from field_watches where id=37').fetchone()[0] == watches.OPEN
    db.execute('update field_watches set status=? where id=37', (watches.READY,))
    watches.apply_actions(
        db, 'stone', 's1', [{'操作': '更新', '编号': 'W37', '进展': '上一条件满足'}], origin='', now=106.0
    )
    assert db.execute('select status from field_watches where id=37').fetchone()[0] == watches.READY

    # 2. evaluate_watches ignores observations captured before watch creation.
    asked = []
    store = SimpleNamespace(_transaction=lambda write=False: db)
    updated, matured = watches.evaluate_watches(
        store, 'stone', 's1', lambda *a, **k: asked.append(a),
        batch={'E1': {'captured': 99.0, 'source': '慢看', 'text': 'lux正对镜头'}},
        metas={'E1': {}}, field_summary={}, now=106.0,
    )
    assert not updated and not matured and not asked

    # 3. Cancelled visual contact keeps cooldown on the same failed frame
    #    (prevents tight loops) but lets a newer snapshot evaluate immediately.
    t = [10.0]
    queue = WakeQueue(clock=lambda: t[0], seconds=180)
    queue.offer('visual_contact', 'k1', 'lux returned', snapshot='snap-1', ttl=30)
    claimed = queue.claim()
    assert len(claimed) == 1
    assert queue.next_contact_allowed == 22.0
    queue.finish(claimed, success=False)
    assert not queue.claim(only_contact=True)
    queue.offer('visual_contact', 'k2', 'lux returned newer', snapshot='snap-2', ttl=30)
    claimed_newer = queue.claim(only_contact=True)
    assert len(claimed_newer) == 1 and claimed_newer[0].snapshot == 'snap-2'

    # 4. A pure welcome-back greeting cannot settle W36 (verify moved computer).
    calls = []
    organizer = SimpleNamespace(
        reserve_watch_speech=lambda *a: True,
        watch_speech_rows=lambda *a: {
            36: {'id': 36, 'owner': 'p_lux', 'goal': '核对搬来的电脑', 'condition': '镜头转向电脑',
                 'revision': 1, 'status': watches.OPEN, 'trigger_kinds': ['视觉'], 'progress': []},
        },
        settle_watch_speech=lambda s, sess, rid, confirmed, note='': calls.append(confirmed),
    )
    coord = SimpleNamespace(
        sync_watch_row=lambda *a: SimpleNamespace(opportunity_id='opp-36', source_version=1, session_id='s1', source_ref='W36'),
        bind_turn_delivery=lambda *a, **k: True,
        settle_delivery=lambda *a, **k: SimpleNamespace(items=()),
    )
    proc = SimpleNamespace(profiles=SimpleNamespace(get=lambda oid: SimpleNamespace(object_id=oid, status='confirmed')))
    refs = voice_receipts.WatchRefs({36: 1}, [{'操作': '兑现', '编号': 'W36'}], port=organizer,
                                    expected='陆信，你回来啦，我马上跟你打招呼——哈喽！')
    snap = {'reply_id': 'r1', 'object_id': 'p_lux', 'segment_texts': ['陆信，你回来啦，我马上跟你打招呼——哈喽！'],
            'played_text': '陆信，你回来啦，我马上跟你打招呼——哈喽！'}
    voice_receipts.settle_speech(proc, coord, 'stone', 's1', snap, refs)
    assert calls == [[]]


def test_inspect_unattached_sample_reuses_recent_and_omitted_coverage():
    calls = []
    fake_store = SimpleNamespace(
        db=lambda: SimpleNamespace(__enter__=lambda s: None, __exit__=lambda s, *e: None),
        frame=lambda *a: {'captured': 1e12, 'capture_id': 'c1'},
        capture_matches=lambda *a: True,
        frame_is_live=lambda *a: True,
        snapshot=lambda *a: None,
    )
    proc = SimpleNamespace(vision=SimpleNamespace(inspect_sample=lambda *a: calls.append(a) or 'desk', store=fake_store))
    current = SimpleNamespace(
        subject_state=SimpleNamespace(subject_id='stone'),
        input_text='看到吗？',
        visual_snapshot={'frame': 'f2', 'captured': 102.0, 'change_degree': 'minor'},
        situation_snapshot={
            'visual_anchor': 'f2',
            'field_state': {
                'current_view': [{'frame': 'f1', 'independent': True, 'text': '书架与窗户', 'captured': 100.5}],
                'earlier_views': [],
            },
        },
    )
    result = subject_situation.inspect_unattached_sample(proc, current, {'captured': 102.0})
    assert result is current and not calls

    # Older than 3s triggers a fresh inspection.
    stale_cur = SimpleNamespace(**{
        **current.__dict__,
        'situation_snapshot': {
            'visual_anchor': 'f2',
            'field_state': {
                'current_view': [{'frame': 'f1', 'independent': True, 'text': '书架与窗户', 'captured': 95.0}],
                'earlier_views': [],
            },
        },
    })
    subject_situation.inspect_unattached_sample(proc, stale_cur, {'captured': 102.0})
    assert len(calls) == 1

    # Omitted work_coverage still enforces the strict read_work contract.
    with pytest.raises(ValueError, match='work_coverage|覆盖|none、partial还是full'):
        read_work(
            {'work_updates': {'W1': 'keep'}, 'work_target': '', 'work_playback': '', 'work_links': {}},
            {'在途慢思考': {'W1': {'摘要': '旧任务'}}},
            can_target=True,
            input_refs=('I1',),
            speaking=True,
        )
