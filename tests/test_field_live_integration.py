"""环境场与 SayHello 的跨模块回归测试，使用临时库、合成图片和模拟回复。"""

import asyncio
import json
from time import time

import pytest

from jshi.app.visual_arrival import FocusItem
from jshi.app.voice import VoiceConversation
from jshi.sayhello import SayHelloCoordinator
from jshi.situation import field_batch, field_live, field_places, place_segments
from jshi.situation import field_journal as journal
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.field_protocol import KINDS
from jshi.subject.wakeups import WakeQueue
from tests.test_place_grounding import live, finding, submit, tell, see
from tests.test_place_recall_independence import reference, first
from tests.test_sayhello_dispatch import audience


@pytest.mark.parametrize("multi,changed", [(False, False), (True, False), (True, True)],
                         ids=["place-only", "three-parts", "three-parts-change"])
def test_one_picture_one_request_and_immediate_match(live, multi, changed):
    """同样的参考图和回答，核对三种输入的请求数与整理前的可见性。"""
    requests = []

    def answer(prompt, *, response_schema, **kwargs):
        name = response_schema["name"]
        if name == "place_unit_recognition":
            requests.append(name)
            return first()
        if name == "environment_first_view":
            return {"所见依据": "未知"}
        assert name == "environment_visual_facts"
        return {k: [] for k in KINDS}

    live.ask = answer
    now = time()
    with live.store._transaction(write=True) as db:
        reference(db, label="卧室")
        db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,
                      received,text,meta,lane,urgent,done) values(
                      1,'s','s1','慢看','f0','所处环境',?,?,'旧画面','{}','field',0,1)""",
                   (now-30, now-30))
        db.execute("insert into field_versions values('s',1,'s1',?,'[]','[1]')", (now-30,))
    parts = {PLACE: "白色推拉衣柜与木门"}
    if multi:
        parts.update({PEOPLE: "有人在走动", EVENTS: "镜头对向白墙"})
    live.submit("s", "s1", "慢看", "f-live", now, {
        **parts, "capture_id": "cap", "place_relation": "changed" if changed else "same",
        "evidence": ["f-live"], "sample_frame": "f-live", "observed_since": now-1,
    })
    for _ in range(5):
        job, _delay = live._next("field")
        if not job or job[0] != "space_recall":
            break
        live._run_space_recall("s", job[2][0])
    with live.store._transaction() as db:
        before = journal.snapshot(db, "s", "s1")["live_space"]
        batch, _delay = field_batch.choose(db, now+11)
    live._settle("s", batch[2])
    with live.store._transaction() as db:
        after = journal.snapshot(db, "s", "s1")["live_space"]
    assert (before["room_name"], after["room_name"], len(requests)) == ("卧室", "卧室", 1)


def say_room(live, at, name, words=None, home="沿用"):
    words = words or f"这是{name}。"
    tell(live, at, words)
    submit(live, finding(words, noun=name, name=name, home=home))


def test_late_segment_cannot_overwrite_present(live):
    """第 20 秒的换场消息在第 31 秒之后才送到。"""
    see(live, 10, "木板床")
    say_room(live, 11, "卧室")
    see(live, 30, "白色沙发", place_relation="changed")
    say_room(live, 31, "客厅")
    with live.store._transaction() as db:
        assert field_live.space_watermark(db, "stone", "s")["room_name"] == "客厅"
    see(live, 20, "洗手台", place_relation="changed")
    with live.store._transaction() as db:
        actual = place_segments.active(db, "stone", "s", 31)
        shown = journal.snapshot(db, "stone", "s")["live_space"]
    assert (shown["segment_id"], shown["room_name"], shown["seen_now"]) == (
        actual["id"], "客厅", "白色沙发")


def test_one_track_cannot_be_two_visible_people(live):
    """同一条轨迹从确认转为冲突，仍然只有一个可见的人。"""
    for at, track in [(10, dict(identity_status="confirmed", object_id="OBJ-lux")),
                      (11, dict(identity_status="conflict", object_id="", conflicted_at=11,
                                withheld_object_id="OBJ-lux"))]:
        live.submit("stone", "s", "人物", f"f{at}", at, {
            PEOPLE: "T1 在场", "capture_id": "c",
            "owners": {"OBJ-lux": "lux"} if at == 10 else {},
            "tracks": [{"track": 1, "presence": "present", **track}],
        })
    with live.store._transaction() as db:
        view = journal.view(journal.snapshot(db, "stone", "s"), 2000)
    people = view["实时现场"]["人物"]
    assert len([p for p in people if p["在场"] == "可见"]) == 1, people


def test_visual_updates_do_not_renew_speech(live):
    """一次发言之后只有画面更新。"""
    with live.store._transaction(write=True) as db:
        field_live.note_speaker(db, "stone", "s", 1., "OBJ-lux", "lux")
        for at in range(3, 95, 2):
            field_live.note_tracks(db, "stone", "s", at, {
                "owners": {"OBJ-lux": "lux"}, "capture_id": "cam",
                "tracks": [{"track": 1, "presence": "present", "object_id": "OBJ-lux",
                            "identity_status": "confirmed"}],
            })
        people = field_live.read(db, "stone", "s", 93.)["people"]
    assert people[0]["presence"] == "可见"
    assert not people[0]["speaking"]


@pytest.mark.parametrize("words,can_reuse", [
    ("这是我家昨天看过的那个卧室，你看清了吗？", True),
    ("这是我家头一回带你看的卧室。", False),
], ids=["explicit-reference", "first-time"])
def test_room_reference_needs_evidence(live, words, can_reuse):
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, "stone", anchor="home:OBJ-lux", category="住宅")
        room = field_places.new_unit(db, "stone", category="卧室", parent=home)
    target = see(live, 1)
    say_room(live, 2, "卧室", words, "本人家")
    with live.store._transaction() as db:
        assigned = place_segments.owner(db, "stone", target)["room"]
    assert (assigned == room) is can_reuse, (words, assigned, room)


def test_inferred_home_does_not_become_confirmed_by_reuse(live):
    """先由两张图推断住宅，再复用旧房，换场时重新检查推断来源。"""
    views = [see(live, n) for n in (1, 4)]
    with live.store._transaction(write=True) as db:
        home = field_places.new_unit(db, "stone", anchor="home:OBJ-lux", category="住宅")
        study = field_places.new_unit(db, "stone", category="书房", parent=home)
        bedroom = field_places.new_unit(db, "stone", category="卧室", parent=home)
        for view in views:
            place_segments.attach(db, "stone", [view], study, reason="原图复认")
        assert field_places.inferred_session_home(db, "stone", "s", "OBJ-lux", 5) == home
    target = see(live, 6, marker=2)
    say_room(live, 7, "卧室", "这是昨天看过的那个卧室。")
    with live.store._transaction() as db:
        assert place_segments.owner(db, "stone", target)["room"] == bedroom
    new_view = see(live, 9, "健身器材", marker=3, place_relation="changed")
    with live.store._transaction() as db:
        assert field_places.inferred_session_home(db, "stone", "s", "OBJ-lux", 10) is None
    say_room(live, 11, "健身房")
    with live.store._transaction() as db:
        new_room = place_segments.owner(db, "stone", new_view)["room"]
        assert new_room and new_room != bedroom
        assert field_places.unit(db, "stone", new_room)["parent"] is None


def test_room_note_cannot_hide_an_unrelated_person(live):
    with live.store._transaction(write=True) as db:
        field_live.note_tracks(db, "stone", "s", 97., {
            "owners": {"OBJ-lux": "lux"}, "capture_id": "cam",
            "tracks": [{"track": 1, "presence": "present", "object_id": "OBJ-lux",
                        "identity_status": "confirmed"}],
        })
        before = journal.view(journal.snapshot(db, "stone", "s"), 2000)
        assert before["实时现场"]["人物"][0]["人物"] == "lux"
        batch = {"E1": {"id": 1, "source": "慢看", "captured": 98., "text": "书桌与白墙",
                        "meta": "{}", "members": [1]}}
        action = {"操作": "新增", "目标": "新", "类别": "所在与所见", "对象": "镜头所见",
                  "内容": "书桌与白墙", "缺口": "", "依据性质": "目击", "实见人体": False,
                  "依据": ["E1"], "关联经过": [], "细项": {"所见": "书桌与白墙"}}
        assert journal.commit_field(db, "stone", "s", batch, {}, {"E1": [action]},
                                    journal.version(db, "stone"))
        after = journal.view(journal.snapshot(db, "stone", "s"), 2000)
    assert "lux" in str(after.get("实时现场", {}).get("人物", [])) or "lux" in str(after.get("现场人物", {})), after


@pytest.mark.parametrize("mode", ["withdraw", "replace-recipient"])
def test_cancel_after_voice_queue_entry(tmp_path, mode):
    coord = SayHelloCoordinator(tmp_path / "sayhello.db")
    scene = audience("OBJ-lux")
    row = {"id": 7, "version": 2, "active": 1, "question_state": "待弄清",
           "text": "这里是书房还是卧室？", "details": json.dumps({"空间核对": "OBJ-lux"})}
    coord.sync_field_question("s", "visit", row)
    cue = FocusItem("question", 50, row["text"], "field_q:7", raw=row)
    chosen, _, _ = coord.arbitrate_visual_focus("s", [cue], audience=scene)
    host = object.__new__(VoiceConversation)
    host.subject_id, host.session_id, host.sayhello = "s", "visit", coord
    host.speech_active = lambda: False
    host.scene = []
    host.wakeups = WakeQueue()
    host.wakeups.audience, host.wakeups.audience_at = scene, time()
    host.wakeups.offer("visual_contact", "in", row["text"], ttl=10, opportunities=chosen.opportunities)
    assert asyncio.run(host._current_contact())
    if mode == "withdraw":
        assert coord.resolve_field_questions("s", [7]) == 1
    else:
        replacement = dict(row, version=3, details=json.dumps({"空间核对": "OBJ-other"}))
        updated = coord.sync_field_question("s", "visit", replacement)
        assert (updated.source_version, updated.target_object_id) == (3, "OBJ-other")
    assert not coord.visual_current("s", chosen.opportunities, scene)
    assert asyncio.run(host._current_contact()) is None
