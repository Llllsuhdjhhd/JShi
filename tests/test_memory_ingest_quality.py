"""Regression tests for memory ingestion quality and recall deduplication."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from jshi.experienceledger import ConsumerKind, InProcessExperienceLedger
from jshi.memory import BackendIngestResult
from jshi.memory.contracts import MemoryBatch, MemoryExperience
from jshi.memory.port import RecalledFragment
from jshi.memory.selection import select_candidates
from jshi.memorycontrol import InProcessMemoryControl
from jshi.vision.memory import VisualMemory


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


class _RecordingMemory:
    def __init__(self) -> None:
        self.batches = []

    def ingest_batch(self, batch):
        self.batches.append(batch)
        return BackendIngestResult(
            subject_id=batch.subject_id,
            stored_marks={
                exp.segment_id: [f"evt-{batch.to_sequence}"]
                for exp in batch.experiences
                if exp.segment_id
            },
            sealed_event_ids=(f"evt-{batch.to_sequence}",),
        )


def test_coalesces_consecutive_played_voice_sentences_with_same_reply_id():
    ledger = InProcessExperienceLedger()
    t0 = _at(23, 14, 52)
    ledger.append_subject_reply(
        "stone",
        text_raw="陆信，回来了？嗨，我在这儿。你离开画面一小会儿，我照约定打了招呼。",
        state_delta={"delivery": "planned_audio"},
        occurred_at=t0,
    )
    s1 = ledger.append_subject_reply(
        "stone",
        text_raw="陆信，回来了？",
        state_delta={"voice_reply_id": "reply-1", "delivery": "played"},
        objects={"lux": "OBJ-LUX"},
        source_ids=("src-1",),
        occurred_at=t0,
    )
    s2 = ledger.append_subject_reply(
        "stone",
        text_raw="嗨，我在这儿。",
        state_delta={"voice_reply_id": "reply-1", "delivery": "played"},
        objects={"lux": "OBJ-LUX"},
        source_ids=("src-2",),
        occurred_at=_at(23, 14, 53),
    )
    s3 = ledger.append_subject_reply(
        "stone",
        text_raw="你离开画面一小会儿，我照约定打了招呼。",
        state_delta={"voice_reply_id": "reply-1", "delivery": "played"},
        objects={"lux": "OBJ-LUX"},
        source_ids=("src-3",),
        occurred_at=_at(23, 14, 54),
    )
    memory = _RecordingMemory()
    control = InProcessMemoryControl(ledger, memory, flush_max_segments=4, now=lambda: _at(23, 14, 55))

    result = control.run_once("stone")

    assert result.status == "ingested"
    assert ledger.consumer_cursor("stone", ConsumerKind.MEMORY) == 4
    batch = memory.batches[0]
    assert [e.text for e in batch.experiences] == [
        "",
        "匠石：陆信，回来了？嗨，我在这儿。你离开画面一小会儿，我照约定打了招呼。",
    ]
    merged = batch.experiences[1]
    assert merged.segment_id == s3.segment_id
    assert merged.occurred_at == t0
    assert merged.interlocutor == "OBJ-LUX"
    assert set(("src-1", "src-2", "src-3", s1.segment_id, s2.segment_id)).issubset(set(merged.source_ids))


def test_strips_no_action_from_subject_rows_without_plan_and_preserves_user_literal():
    ledger = InProcessExperienceLedger()
    ledger.append_subject_reply("stone", text_raw="（动作：无动作）")
    ledger.append_subject_reply("stone", text_raw="匠石：（动作：无动作）")
    ledger.append_subject_reply("stone", text_raw="好的，我知道了。（动作：无动作）")
    ledger.append_subject_state("stone", state_delta={"embodied": "（动作：无动作）"})
    ledger.append_subject_reply("stone", text_raw="我在。（动作：挥手）")
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"甲": "OBJ-A"}, text_raw="我想说的是（动作：无动作）")

    batch = InProcessMemoryControl(ledger, None).build_batch("stone")
    assert [e.text for e in batch.experiences] == [
        "",
        "",
        "匠石：好的，我知道了。",
        "",
        "匠石：我在。（动作：挥手）",
        "甲：我想说的是（动作：无动作）",
    ]


def test_splits_batches_on_session_gap_instead_of_stitching_across_days():
    ledger = InProcessExperienceLedger()
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"lux": "OBJ-A"}, text_raw="最近有厄尔尼诺。", occurred_at=_at(20, 10, 21))
    ledger.append_subject_reply("stone", text_raw="是啊，今年天气反常。", occurred_at=_at(20, 10, 22))
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"lux": "OBJ-A"}, text_raw="这屋里没暖气，冬天靠硬扛。", occurred_at=_at(21, 21, 10))

    memory = _RecordingMemory()
    control = InProcessMemoryControl(
        ledger,
        memory,
        flush_max_segments=20,
        flush_session_gap_seconds=1800,
        now=lambda: _at(21, 21, 11),
    )

    decision = control.evaluate("stone")
    assert decision.should_trigger is True
    assert decision.reason == "flush_session_gap"
    assert decision.from_sequence == 1
    assert decision.to_sequence == 2

    first = control.run_once("stone")
    assert first.status == "ingested"
    assert ledger.consumer_cursor("stone", ConsumerKind.MEMORY) == 2
    assert len(memory.batches[0].experiences) == 2
    assert "暖气" not in "\n".join(e.text for e in memory.batches[0].experiences)

    # Second session stays buffered until its own trigger fires.
    assert control.evaluate("stone").should_trigger is False


def test_visual_memory_skips_unchanged_room_boilerplate_but_keeps_media_link():
    static_snap = {
        "description": "室内，左侧为浅色门框配金属门把手，背景可见饮水机。",
        "id": "snap-none",
        "image_available": True,
        "description_frame": "f1",
        "frame": "f1",
        "described_at": 100,
        "captured": 100,
        "change_degree": "none",
    }
    changed_snap = {
        "description": "室内有人端着水杯走过。",
        "id": "snap-low",
        "image_available": True,
        "description_frame": "f2",
        "frame": "f2",
        "described_at": 105,
        "captured": 105,
        "change_degree": "low",
    }
    store = SimpleNamespace(
        associated=lambda subject, refs: (static_snap, changed_snap),
        description_delivered=lambda *args: False,
    )
    item = MemoryExperience("stone", "lux：回来了。", source_ids=("src-1",), segment_id="seg-1")
    batch = MemoryBatch("b1", "stone", (item,), 1, 1)

    out, _ = VisualMemory(None, store).prepare_batch(batch)
    row = out.experiences[0]
    assert "浅色门框" not in row.text
    assert "端着水杯走过" in row.text
    assert len(row.media) == 2


def test_external_input_strips_embedded_host_telemetry_and_unchanged_visual_block():
    ledger = InProcessExperienceLedger()
    raw = (
        "lux：你可以笑一下吗？\n"
        "【环境观察 2026-12-20T15:06:05+00:00；描述依据 2026-12-20T15:06:05+00:00；环境变化 none】\n"
        "室内，天花板有红边圆形吸顶灯，背景墙挂有海报。\n"
        "【本地检测】[{\"class\": \"person\", \"box\": [0.1, 0.2, 0.3, 0.4]}]\n"
        "【视觉模块证据】[{\"module\": \"face\", \"status\": \"completed\"}]"
    )
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"lux": "OBJ-A"}, text_raw=raw)
    batch = InProcessMemoryControl(ledger, None).build_batch("stone")
    assert batch.experiences[0].text == "lux：你可以笑一下吗？"


def test_select_candidates_deduplicates_identical_recalled_text():
    rows = (
        RecalledFragment("e1", "memory_external", "匠石：记得你叫陆信。", "匠石：记得你叫陆信。"),
        RecalledFragment("e2", "memory_external", "匠石：记得你叫陆信。", "匠石：记得你叫陆信。"),
        RecalledFragment("e3", "memory_external", "这屋里没暖气。", "这屋里没暖气。"),
    )
    kept, skipped = select_candidates(rows, max_items=5, max_chars=500)
    assert [item.event_id for item in kept] == ["e1", "e3"]
    assert skipped == (("e2", "duplicate_text"),)


def test_fast_memory_queue_handoff_and_idempotent_ingest(tmp_path):
    from jshi.memorycontrol.fast_queue import FastMemoryQueue

    queue = FastMemoryQueue(tmp_path / "fast_queue.sqlite3")
    queue.record_fast_reply(
        subject_id="stone",
        session_id="sess-1",
        input_id="in-1",
        reply_id="rep-1",
        speaker_object_id="OBJ-LUX",
        speaker_label="陆信",
        user_text="我明天九点要出门开会。",
        reply_text="好的，明天九点出门开会，我记下了。",
        occurred_at=1000.0,
    )
    queue.record_fast_reply(
        subject_id="stone",
        session_id="sess-1",
        input_id="in-2",
        reply_id="rep-2",
        speaker_object_id="OBJ-LUX",
        speaker_label="陆信",
        user_text="喂喂",
        reply_text="在呢",
        occurred_at=1005.0,
    )
    queue.confirm_played("stone", "rep-1", "好的，明天九点出门开会，我记下了！")

    pending = queue.pending("stone", session_id="sess-1")
    assert len(pending) == 2
    rendered = queue.render_for_slow_thinking(pending)
    assert "陆信：我明天九点要出门开会。" in rendered
    assert "匠石：好的，明天九点出门开会，我记下了！" in rendered

    ledger = InProcessExperienceLedger()
    outcome = queue.ingest_pending_to_ledger("stone", ledger, filter_trivial=True)
    assert outcome["ingested"] == ["in-1"]
    assert outcome["skipped"] == ["in-2"]
    assert queue.pending("stone") == []

    second = queue.ingest_pending_to_ledger("stone", ledger, filter_trivial=True)
    assert second == {"ingested": [], "skipped": []}
    rows = ledger.list_experiences("stone")
    assert len(rows) == 2
    assert "明天九点" in rows[0].text_raw
    assert "我记下了！" in rows[1].text_raw


def test_ambient_tracker_emits_anchor_once_then_meaningful_deltas_only():
    from jshi.memory.ambient import AmbientTracker, extract_ambient_snapshot, is_sensor_boilerplate

    boilerplate_row = {
        "changes": {
            "所处空间": "前后取景的环境参照能对上。此前视角所见：天花板有红边吸顶灯；末图朝向：白墙门框。",
            "最近看见的交往": "匠石从绑定镜头看到，此前连续3次采样（跨度4秒）未检出人，随后镜头内检测到人。",
            "天气": "晴",
            "温度": "18°C",
        },
        "field_details": {
            "所处空间": {"support": {"space": {"label": "书房"}}},
        },
    }
    assert is_sensor_boilerplate(boilerplate_row["changes"]["所处空间"])
    assert is_sensor_boilerplate(boilerplate_row["changes"]["最近看见的交往"])

    tracker = AmbientTracker(session_gap_seconds=1800, temp_delta_c=2.0, people_debounce_seconds=30.0)
    snap1 = extract_ambient_snapshot(
        [boilerplate_row],
        occurred_at=_at(23, 14, 0),
        participants=["陆信", "声音归属待定", "未命名访客1"],
    )
    assert snap1.place == "书房"
    assert snap1.weather == "晴"
    assert snap1.temperature_c == 18.0
    assert snap1.present_people == ("陆信",)

    line1 = tracker.render("stone", snap1, occurred_at=1000.0)
    assert line1.startswith("【当时环境】")
    assert "在书房" in line1
    assert "晴 18°C" in line1
    assert "在场：陆信" in line1
    assert "吸顶灯" not in line1
    assert "声音归属待定" not in line1

    assert tracker.render("stone", snap1, occurred_at=1060.0) == ""

    snap_jitter = extract_ambient_snapshot(
        [{"changes": {"天气": "晴", "温度": "19°C"}, "field_details": boilerplate_row["field_details"]}],
        occurred_at=_at(23, 14, 2),
        participants=["陆信", "小明"],
    )
    assert tracker.render("stone", snap_jitter, occurred_at=1120.0) == ""

    snap_change = extract_ambient_snapshot(
        [{"changes": {"天气": "小雨", "温度": "15°C"}, "field_details": boilerplate_row["field_details"]}],
        occurred_at=_at(23, 14, 3),
        participants=["陆信", "小明"],
    )
    line_delta = tracker.render("stone", snap_change, occurred_at=1160.0)
    assert line_delta.startswith("【环境变化】")
    assert "天气变为小雨" in line_delta
    assert "温度变为15°C" in line_delta
    assert "在场新增：小明" in line_delta

    line_new_session = tracker.render("stone", snap_change, occurred_at=1160.0 + 1801.0)
    assert line_new_session.startswith("【当时环境】")


def test_session_filter_withholds_tier_c_noise_but_keeps_protected_and_substantive():
    from jshi.memorycontrol.filter import SessionFilter, SessionGrade, is_empty_subject_shell

    assert is_empty_subject_shell("匠石：保持安静，不插话。")

    ledger = InProcessExperienceLedger()
    t0 = _at(23, 15, 0)
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"陆信": "OBJ-A"}, text_raw="喂喂，能听见吗？", occurred_at=t0)
    ledger.append_subject_reply("stone", text_raw="在呢。", occurred_at=_at(23, 15, 1))
    ledger.append_subject_reply("stone", text_raw="保持安静，不插话。", occurred_at=_at(23, 15, 2))

    memory = _RecordingMemory()
    control = InProcessMemoryControl(
        ledger,
        memory,
        flush_max_segments=3,
        now=lambda: _at(23, 15, 3),
        session_filter=SessionFilter(filter_debug=True),
    )
    res = control.run_once("stone")
    assert res.status == "ingested"
    assert ledger.consumer_cursor("stone", ConsumerKind.MEMORY) == 3
    assert len(memory.batches) == 0

    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"陆信": "OBJ-A"}, text_raw="明天8点提醒我吃药。", occurred_at=_at(23, 15, 4))
    ledger.append_subject_reply("stone", text_raw="好的。", occurred_at=_at(23, 15, 5))
    ledger.append_external("stone", actor_object_id="OBJ-A", objects={"陆信": "OBJ-A"}, text_raw="谢谢。", occurred_at=_at(23, 15, 6))

    res2 = control.run_once("stone")
    assert res2.status == "ingested"
    assert ledger.consumer_cursor("stone", ConsumerKind.MEMORY) == 6
    assert len(memory.batches) == 1
    assert any("明天8点提醒我吃药" in e.text for e in memory.batches[0].experiences)

    custom_filter = SessionFilter(scorer=lambda exps: SessionGrade("C", "custom_skip", False))
    grade = custom_filter.grade(memory.batches[0].experiences)
    assert grade.tier == "C"
    assert grade.keep_for_long_term is False


def test_visual_memory_strips_sensor_boilerplate_even_when_change_degree_not_none():
    boilerplate_snap = {
        "description": "前后取景的环境参照能对上。此前视角所见：白墙与门框。",
        "id": "snap-bp",
        "image_available": True,
        "description_frame": "f1",
        "frame": "f1",
        "described_at": 100,
        "captured": 100,
        "change_degree": "low",
    }
    store = SimpleNamespace(
        associated=lambda subject, refs: (boilerplate_snap,),
        description_delivered=lambda *args: False,
    )
    item = MemoryExperience("stone", "lux：你看这边。", source_ids=("src-1",), segment_id="seg-1")
    batch = MemoryBatch("b1", "stone", (item,), 1, 1)

    out, _ = VisualMemory(None, store).prepare_batch(batch)
    assert "前后取景" not in out.experiences[0].text
    assert out.experiences[0].text == "lux：你看这边。"


def test_ambient_snapshot_filters_xianchang_placeholder():
    from jshi.memory.ambient import extract_ambient_snapshot

    snap = extract_ambient_snapshot([], occurred_at=_at(24, 12, 0), participants=["现场", "陆信"])
    assert snap.present_people == ("陆信",)


def test_requires_visual_grounding_catches_place_and_sight_questions():
    from jshi.voice.interaction import requires_visual_grounding

    for q in (
        "周围有这些东西吗？",
        "那你现在看到了吗？",
        "这里是哪里？",
        "你看看我什么表情？",
        "这张照片里是什么？",
        "匠石，我手里拿的是什么？",
    ):
        assert requires_visual_grounding(q, ("匠石",)) is True, q

    for q in (
        "你今天开心吗？",
        "看情况吧。",
        "明天九点提醒我开会。",
        "你好，匠石。",
    ):
        assert requires_visual_grounding(q, ("匠石",)) is False, q


def test_vision_static_scene_throttling_preserves_person_expression_cadence():
    from time import monotonic
    from jshi.vision.config import VisionConfig
    from jshi.vision.service import VisionService

    svc = VisionService.__new__(VisionService)
    import threading
    svc.lock = threading.Lock()
    svc.config = VisionConfig(
        local_refresh_seconds=2.0,
        static_person_refresh_seconds=15.0,
        static_empty_refresh_seconds=45.0,
    )
    svc.local_timing = {("stone", "visual"): (monotonic() - 10.0, 2.0)}
    svc.online_pending = {}
    svc.online_active = None
    svc.online_future = None
    svc._yolo_state = {}

    # 10s elapsed, static scene: throttled for both person (15s) and empty (45s)
    assert svc._local_reason(("stone", "visual"), False, "cap1", has_person=True) is None
    assert svc._local_reason(("stone", "visual"), False, "cap1", has_person=False) is None

    # 20s elapsed, static scene: person in frame refreshes (to catch quiet expressions), empty room still waits
    svc.local_timing[("stone", "visual")] = (monotonic() - 20.0, 2.0)
    assert svc._local_reason(("stone", "visual"), False, "cap1", has_person=True) == "periodic_refresh"
    assert svc._local_reason(("stone", "visual"), False, "cap1", has_person=False) is None

    # 50s elapsed, empty room finally refreshes
    svc.local_timing[("stone", "visual")] = (monotonic() - 50.0, 2.0)
    assert svc._local_reason(("stone", "visual"), False, "cap1", has_person=False) == "periodic_refresh"

    # Any real change (motion / YOLO / person local expression change) triggers immediately
    svc.local_timing[("stone", "visual")] = (monotonic() - 1.0, 2.0)
    assert svc._local_reason(("stone", "visual"), True, "cap1", has_person=True) == "scene_change"
