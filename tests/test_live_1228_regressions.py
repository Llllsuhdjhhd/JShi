"""Regression tests grounded in the 2026-12-28 19:45–19:51 live test."""

import asyncio
import json
import sqlite3
from dataclasses import dataclass
from types import SimpleNamespace

from jshi.app import peripheral
from jshi.models import mlx_scheduler
from jshi.models.routing import ProviderModel
from jshi.situation import (
    field_experience,
    field_journal as journal,
    field_places as places,
    field_visual,
    place_evidence,
    place_segments as segments,
)
from jshi.voice.transcription_recovery import RecoveryIntake


@dataclass
class _FakePart:
    input_id: str
    text: str
    start_ms: int
    end_ms: int
    final: bool = True
    overlap: bool = False
    audio_kind: str = 'original'
    words: tuple = ()
    replaces: tuple = ()
    replaces_input_ids: tuple = ()
    speaker_cluster_id: str = ''
    track_id: str = ''
    identity_uncertain: bool = False
    voiceprint_id: str = ''
    confidence: float = 0.0
    identity_tentative: bool = False
    identity_note: str = ''


def _init_db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    journal.initialize(db)
    places.initialize(db)
    place_evidence.initialize(db)
    return db


def test_normalize_place_category_strips_demonstrative_prefix():
    db = _init_db()
    rid1 = places.new_unit(db, 'stone', category='这个房间')
    rid2 = places.new_unit(db, 'stone', category='那间卧室')
    rid3 = places.new_unit(db, 'stone', category='房间')
    assert places.unit(db, 'stone', rid1)['category'] == '房间'
    assert places.unit(db, 'stone', rid2)['category'] == '卧室'
    assert places.unit(db, 'stone', rid3)['category'] == '房间'


def test_archive_guard_blocks_duplicate_room_during_active_visit():
    db = _init_db()
    room = places.new_unit(db, 'stone', category='房间')
    db.execute(
        """insert into field_place_visits
           values('stone','s1','OBJ-lux',null,?,100,1000.0,0,'')""",
        (room,),
    )
    # Normal pan (视角中断) inside the same room does NOT clear the active room guard.
    segments.start(db, 'stone', 's1', 1005.0, 101, '视角中断')
    visual = [{'id': 102, 'session': 's1', 'captured': 1010.0}]
    assert field_experience._active_session_room(db, 'stone', visual) == room

    # Explicit room change (明确换房) clears the guard for later observations.
    segments.start(db, 'stone', 's1', 1015.0, 103, '明确换房')
    later_visual = [{'id': 104, 'session': 's1', 'captured': 1020.0}]
    assert field_experience._active_session_room(db, 'stone', later_visual) is None


def test_unverified_anonymous_face_does_not_overwrite_named_person_card():
    batch = {
        'E1': {
            'id': 12835,
            'source': '慢看',
            'part': '现场人物与关系',
            'captured': 1020.0,
            'text': 'F11位于画面左侧，戴透明框眼镜，穿黑色高领拉链外套，正视镜头。',
            'meta': json.dumps({'evidence': ['frame-f11']}),
        }
    }
    targets = {
        'F1': {
            'id': 997,
            'kind': '人物现况',
            'owner': 'lux',
            'text': 'lux位于画面中央，穿黑色连帽羽绒服。',
            'captured': 1000.0,
            'last_seen': 1000.0,
            'track_binding': json.dumps({
                'state': '本段对应',
                'segment': None,
                'visual_owner': 'OBJ-lux',
            }, ensure_ascii=False),
        }
    }

    def fake_ask(_task, *, material=None, response_schema=None):
        if response_schema['name'] == 'environment_visual_facts':
            return {
                '所在与所见': [],
                '地点识别': [],
                '布局与地标': [],
                '物品与状况': [],
                '人物现况': [{
                    '处置': '修正 F1',
                    '对象': '戴透明框眼镜的男孩',
                    '内容': '一名戴透明框眼镜的男孩位于画面左侧，穿黑色高领拉链外套。',
                    '引文': 'E1.1',
                    '补充引文': [],
                    '指人原词': 'F11',
                    '无人物原句': False,
                    '对应状态': '待核',
                    '对应轨迹段': '无',
                    '对应依据': '轨迹冲突，无法确认归属',
                    '接续前段': '无',
                    '关联经过': [],
                    '性质': '目击',
                    '缺口': '',
                    '身份': '未知',
                    '在场': '可见',
                    '首次所见或入场': '',
                    '位置': '左侧',
                    '活动': '正视镜头',
                    '去向及依据': '',
                }],
                '关系': [],
                '经过': [],
                '疑问': [],
            }
        return {'结果': []}

    material = {'新材料': {'E1': {'同期可选轨迹段': [], '共同出处': []}}}
    actions = field_visual.settle(fake_ask, material, batch, targets, segments={}, predecessors={})
    emitted = actions['E1']
    assert len(emitted) == 1
    assert emitted[0]['目标'] == '新'
    assert emitted[0]['操作'] == '待核'
    assert emitted[0]['对象'] != 'lux'


def test_late_rolling_recovery_superseded_by_later_final_becomes_revision_context():
    delivered = []
    reports = []

    async def deliver(rows, **_kw):
        delivered.extend(rows)

    async def run():
        intake = RecoveryIntake(
            audio=SimpleNamespace(),
            recognize=None,
            deliver=deliver,
            report=lambda ev, payload: reports.append((ev, payload)),
        )
        try:
            # Main-stream final for 19:46:36 arrives first.
            later_final = _FakePart(
                input_id='in-later',
                text='可以说话。',
                start_ms=36000,
                end_ms=36800,
                final=True,
            )
            await intake.publish((later_final,), preliminary=False, source=later_final)

            # Late rolling recovery for earlier 19:46:35 arrives afterward.
            earlier_recovery = _FakePart(
                input_id='in-earlier',
                text='呵，可以啊。',
                start_ms=35000,
                end_ms=35600,
                final=True,
            )
            await intake.publish(
                (earlier_recovery,),
                preliminary=True,
                source_span=(35000, 35600),
            )
        finally:
            await intake.close()

    asyncio.run(run())
    assert len(delivered) == 2
    assert delivered[0].audio_kind == 'original'
    assert delivered[1].audio_kind == 'revision_context'
    assert any(ev == 'recovery_superseded_by_later_final' for ev, _ in reports)


def test_peripheral_drain_and_live_timeouts_have_headroom():
    assert peripheral.DRAIN_TIMEOUT_SECONDS >= 2.0
    assert ProviderModel.LIVE_FIRST_TEXT_S >= 10.0
    assert ProviderModel.LIVE_RESPONSE_S >= 11.0
    assert mlx_scheduler.CROSS_PORT_YIELD_LIMIT_S >= 10.0


def test_greeting_and_unrelated_speech_never_create_person_identity_claim():
    db = _init_db()
    greeting = {
        'id': 13428,
        'source': '交谈陈述',
        'captured': 1000.0,
        'text': 'lux说：哈喽，匠石。',
        'meta': json.dumps({'speaker_words': '哈喽，匠石。', 'speaker_status': 'recognized', 'owners': {'OBJ-lux': 'lux'}}),
    }
    tour = {
        'id': 13392,
        'source': '交谈陈述',
        'captured': 1001.0,
        'text': 'lux说：我带你去看另外一个房间，怎么样？',
        'meta': json.dumps({'speaker_words': '我带你去看另外一个房间，怎么样？', 'speaker_status': 'recognized', 'owners': {'OBJ-lux': 'lux'}}),
    }
    real_intro = {
        'id': 13450,
        'source': '交谈陈述',
        'captured': 1002.0,
        'text': 'lux说：我的中文名字叫陆兴。',
        'meta': json.dumps({'speaker_words': '我的中文名字叫陆兴。', 'speaker_status': 'recognized', 'owners': {'OBJ-lux': 'lux'}}),
    }
    journal._remember_identity_claim(
        db, 'stone', 's1', 1015,
        {'类别': '人物现况', '称呼': 'lux', '称呼来源': '自述'},
        [greeting],
    )
    journal._remember_identity_claim(
        db, 'stone', 's1', 1015,
        {'类别': '人物现况', '称呼': 'lux', '称呼来源': '自述'},
        [tour],
    )
    assert db.execute('select count(*) from field_identity_claims').fetchone()[0] == 0

    journal._remember_identity_claim(
        db, 'stone', 's1', 1015,
        {'类别': '人物现况', '称呼': '陆兴', '称呼来源': '自述'},
        [real_intro],
    )
    rows = db.execute('select name, source from field_identity_claims').fetchall()
    assert len(rows) == 1
    assert rows[0]['name'] == '陆兴'


def test_adjacent_facility_mention_does_not_rename_current_room():
    assert places.is_adjacent_mention('然后这边上这里有一个卫生间还有一个就是洗漱的地方', '卫生间')
    assert places.is_adjacent_mention('走廊边上有个洗手台', '洗手台')
    assert not places.is_adjacent_mention('我现在走进卫生间了', '卫生间')
    assert not places.is_adjacent_mention('这是我家卧室', '卧室')


def test_identity_commit_records_literal_claim_name_not_guessed_spelling():
    from jshi.recognition.profile import ObjectProfile
    from jshi.situation import identity_commit

    db = _init_db()
    recorded = []

    class _FakeRepo:
        def __init__(self):
            self.profile = ObjectProfile(object_id='OBJ-lux', label='lux', aliases=(), source='manual', status='confirmed')

        def get(self, oid):
            return self.profile if oid == 'OBJ-lux' else None

        def add_alias(self, oid, sp):
            pass

        def update_status(self, oid, st):
            pass

    class _FakeAcq:
        def context(self, subject, oid):
            return {'confirmed_name_spelling': '陆信'}

        def record_name_claim(self, subject, session, cid, name, original_text, source, **kw):
            recorded.append((name, original_text))

    claim = {'id': 17, 'subject': 'stone', 'session': 's1', 'name': '陆兴', 'source': '自述'}
    decision = {'决定': '对应已有', '档案': 'P1', '写法': '陆信', '绑定面孔': []}
    identity_commit._apply_person(
        db, _FakeRepo(), claim, decision, {'profiles': {'P1': 'OBJ-lux'}, 'faces': {}},
        bind_face=None, acquaintance=_FakeAcq(), subject='stone',
    )
    assert recorded == [('lux', '陆兴')]


def test_memory_shell_ambient_prefix_matches_rems_ledger_boundary():
    from datetime import datetime, timezone
    from jshi.memory.contracts import MemoryBatch, MemoryExperience
    from jshi.memory.shell import MemoryShell

    class _FakeSituation:
        def for_sources(self, subject_id, sources, *, at, known_by, limit=4):
            return [{
                'known_at_cutoff': True,
                'changes': {'地点': '书房'},
                'field_details': {
                    '地点': {
                        'evidence': [sources[0]],
                        'support': {'space': {'label': '书房', 'pending': False}},
                    }
                },
            }]

    shell = MemoryShell(backend=SimpleNamespace())
    shell.situation = _FakeSituation()
    now = datetime(2026, 12, 28, 21, 0, 0, tzinfo=timezone.utc)
    item = MemoryExperience(
        subject_id='stone',
        text='lux：这是我家的卧室。',
        objects={'lux': 'OBJ-lux'},
        interlocutor='OBJ-lux',
        source_ids=('seg-1',),
        occurred_at=now,
        segment_id='seg-1',
        origin='external',
    )
    batch = MemoryBatch(
        batch_id='b1',
        subject_id='stone',
        experiences=(item,),
        from_sequence=1,
        to_sequence=1,
        sequences=(1,),
        source_ids=('seg-1',),
        created_at=now,
    )
    enriched = shell._with_situation(batch, item)
    assert enriched.ledger_text_chars == len(item.text)
    suffix = enriched.text[enriched.ledger_text_chars:]
    assert suffix.startswith('\n匠石当时认为，【当时环境】')
    assert '在书房' in suffix


def test_place_alignment_sharpness_prefers_clear_over_blurry_frame():
    from io import BytesIO
    from PIL import Image
    from jshi.situation import place_alignment

    sharp_img = Image.new('RGB', (128, 72))
    px = sharp_img.load()
    for y in range(72):
        for x in range(128):
            px[x, y] = (240, 240, 240) if ((x // 8 + y // 8) % 2 == 0) else (20, 20, 20)
    buf_sharp = BytesIO()
    sharp_img.save(buf_sharp, format='PNG')

    blurry_img = Image.new('RGB', (128, 72), color=(128, 128, 128))
    buf_blurry = BytesIO()
    blurry_img.save(buf_blurry, format='PNG')

    assert place_alignment.sharpness(buf_sharp.getvalue()) > place_alignment.sharpness(buf_blurry.getvalue())


def test_person_visual_appearance_guard_distinguishes_visual_from_spoken():
    from jshi.situation.field_experience import _VISUAL_APPEARANCE_RE

    assert _VISUAL_APPEARANCE_RE.search('lux在2026年12月取样画面中位于画面中央偏左，穿深色连帽外套，双眼闭合、嘴唇微张。')
    assert _VISUAL_APPEARANCE_RE.search('戴透明框眼镜，穿黑色高领羽绒马甲')
    assert not _VISUAL_APPEARANCE_RE.search('lux的中文名字叫陆兴。')
    assert not _VISUAL_APPEARANCE_RE.search('lux在2026年12月交谈中自称会不停地去做测试。')


def test_streaming_voice_jev_entry_uses_extended_live_open_timeout(monkeypatch):
    from jshi.core import SubjectState
    from jshi.models import ModelRequest
    from jshi.models.routing import ProviderModel

    seen_timeouts = []

    class _FakeResp:
        def __enter__(self):
            return iter([
                b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
                b'data: [DONE]\n',
            ])

        def __exit__(self, *args):
            return False

    model = ProviderModel(
        {'protocol': 'openai', 'endpoint': 'https://example.test/v1/chat/completions', 'api_key': 'k'},
        'm',
        timeout=7.0,
    )
    model.service['label'] = 'test'
    def fake_urlopen(request, *, timeout):
        seen_timeouts.append(timeout)
        return _FakeResp()
    monkeypatch.setattr('jshi.models.routing.urlopen', fake_urlopen)
    req = ModelRequest(
        purpose='voice_jev_entry',
        input_text='hi',
        subject_state=SubjectState('stone', '匠石', 'voice_jev_entry'),
    )
    list(model.generate_stream(req))
    assert seen_timeouts == [ProviderModel.LIVE_FIRST_TEXT_S]
    assert seen_timeouts[0] >= 10.0


