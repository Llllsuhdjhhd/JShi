"""05 回复与活跃区解耦：写场调用（write_zone）与回复调用独立。

- 注入 write_zone 时走两次调用：回复(cognition) 出 response_plan，写场(write_zone) 出
  rewritten_context / edit。
- 写场失败重试一次；仍失败 → 空写场结果（沿用上一份），不吞回复。
- 木头整份重写；人格走 edit + 程序追加（隐藏木头写场）。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from jshi.identity import IdentityProfile, IdentityRepository
from jshi.models import (
    ModelPort,
    ModelRequest,
    ModelResponse,
    ResponseItem,
    ResponsePlan,
)
from jshi.recognition import ObjectProfile
from jshi.subject import SubjectProcess, SubjectRepository


class ReplyModel(ModelPort):
    name = "reply-model"

    def generate(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            model=self.name,
            response_plan=ResponsePlan(
                mode="respond",
                reason="接住对方",
                items=(ResponseItem(channel="verbal", text="你好，我接着说。"),),
            ),
        )


class WriteModel(ModelPort):
    name = "write-model"

    def __init__(self) -> None:
        self.calls = 0
        self.reply_in_context = False
        self.last_request = None

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        self.last_request = request
        if any(item.get("kind") == "subject_reply" for item in request.context):
            self.reply_in_context = True
        # 木头整份重写：由写场调用产出。
        return ModelResponse(rewritten_context=f"现场：{request.input_text}", model=self.name)


class FailingWriteModel(ModelPort):
    name = "failing-write"

    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("write_zone down")
        return ModelResponse(rewritten_context="现场：恢复", model=self.name)


def runtime(tmp_path, cognition: ModelPort, write_zone: ModelPort | None):
    identities = IdentityRepository(tmp_path / "identities.json")
    identities.create(
        IdentityProfile("stone", "匠石", "测试基础型", "我是匠石。")
    )
    repository = SubjectRepository(tmp_path / "subject.sqlite3")
    process = SubjectProcess(repository, identities, cognition, write_zone=write_zone)
    process.profiles.create(
        ObjectProfile(object_id="OBJ-USER", label="user", source="test", status="confirmed")
    )
    return process, repository


@pytest.mark.parametrize("selected_pack", ["wood", "smith"])
def test_write_zone_split_uses_two_calls_and_saves_zone(tmp_path, selected_pack):
    write = WriteModel()
    process, _repository = runtime(tmp_path, ReplyModel(), write)
    process.style_packs.set("stone", selected_pack)

    result = process.experience("stone", "你好", object_ref="user")

    # 回复只由 cognition 交出口头；写场独立产整份现场。
    assert result.response_plan.verbal_text() == "你好，我接着说。"
    assert write.calls == 1
    assert write.reply_in_context  # 木头整份重写能拿到本轮回复
    assert write.last_request.persona_schema is None
    assert "【本轮原话】" in write.last_request.persona_user_text
    applied = process.activity_ledger.current_context_view("stone")
    assert applied.style_pack_id == "wood"
    assert "现场：你好" in applied.context_text


def test_write_zone_failure_retries_once_and_keeps_reply(tmp_path):
    # 写场前两次失败 → 首次 + 重试一次都失败，返回空写场；回复不受影响。
    write = FailingWriteModel(fail_times=2)
    process, _repository = runtime(tmp_path, ReplyModel(), write)

    result = process.experience("stone", "你好", object_ref="user")

    assert write.calls == 2  # 首次 + 重试一次
    assert result.response_plan.verbal_text() == "你好，我接着说。"
    # 空写场：木头沿用上一份；无上一份时为空现场，不报错。
    applied = process.activity_ledger.current_context_view("stone")
    assert "现场" not in applied.context_text


def test_write_zone_success_after_one_failure(tmp_path):
    # 首次失败，重试成功 → 采用重试结果。
    write = FailingWriteModel(fail_times=1)
    process, _repository = runtime(tmp_path, ReplyModel(), write)

    process.experience("stone", "你好", object_ref="user")

    assert write.calls == 2
    applied = process.activity_ledger.current_context_view("stone")
    assert "现场：恢复" in applied.context_text


@pytest.mark.parametrize("invalid", [
    {"rewieved_context": "字段拼错的片场正文"},
    {"rewritten_context": ["正文被拆成列表"]},
    {"rewritten_context": "  "},
])
def test_wood_retries_when_json_lacks_a_usable_rewrite(tmp_path, invalid):
    from jshi.skill import SkillModelPort, WriteZoneSkill

    class Writer(WriteModel):
        def generate(self, request):
            self.calls += 1
            assert request.output_schema["required"] == ["rewritten_context"]
            payload = invalid if self.calls == 1 else {"rewritten_context": "重试写入的正文"}
            return ModelResponse(model=self.name, text=json.dumps(payload, ensure_ascii=False))

    writer = Writer()
    port = SkillModelPort(WriteZoneSkill(writer), apply_to=("write_zone",))
    process, _ = runtime(tmp_path, ReplyModel(), port)
    result = process.experience("stone", "你好", object_ref="user")

    with (tmp_path / "write_timings.jsonl").open(encoding="utf-8") as handle:
        timings = [json.loads(line) for line in handle]
    assert [(r["phase"], r["status"]) for r in timings if r["status"] != "started"] == [
        ("model", "error"), ("model", "succeeded"), ("write", "succeeded"),
    ]
    assert writer.calls == 2
    assert result.response_plan.verbal_text() == "你好，我接着说。"
    assert "重试写入的正文" in process.activity_ledger.current_context_view("stone").context_text


def test_write_timing_records_retry_and_failure_separately(tmp_path):
    process, _ = runtime(tmp_path, ReplyModel(), FailingWriteModel(fail_times=2))
    result = process.experience("stone", "你好", object_ref="user")
    rows = [json.loads(line) for line in (tmp_path / "write_timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all(row["activity_id"] == result.activity.id for row in rows)
    models = [row for row in rows if row["phase"] == "model" and row["status"] != "started"]
    assert [(row["attempt"], row["status"]) for row in models] == [(1, "error"), (2, "error")]
    total = next(row for row in rows if row["phase"] == "write" and row["status"] != "started")
    assert total["status"] == "failed"
    assert total["total_ms"] >= sum(row["total_ms"] for row in models)
    assert total["started_at"] <= total["finished_at"]


def test_deferred_write_timing_starts_only_when_write_runs(tmp_path):
    entered, release = Event(), Event()

    class BlockingWrite(WriteModel):
        def generate(self, request):
            entered.set()
            assert release.wait(5)
            return super().generate(request)

    process, _ = runtime(tmp_path, ReplyModel(), BlockingWrite())
    result = process.experience("stone", "你好", object_ref="user", defer_write=True)
    path = tmp_path / "write_timings.jsonl"
    assert not path.exists()
    job = process.take_deferred_write()
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(job)
        try:
            assert entered.wait(5)
            started = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            assert [(row["phase"], row["status"]) for row in started] == [("write", "started"), ("model", "started")]
        finally:
            release.set()
        assert future.result(timeout=5)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert all(row["activity_id"] == result.activity.id for row in rows)
    assert rows[-1]["phase"] == "write"
    assert rows[-1]["status"] == "succeeded"
    assert rows[-1]["total_ms"] >= rows[-2]["total_ms"]


def test_persona_write_receives_current_response_in_actual_prompt(tmp_path):
    from jshi.models.prompt import build_user
    from jshi.skill import SkillModelPort, WriteZoneSkill
    from jshi.style import SMITH

    class DetailedReply(ReplyModel):
        def generate(self, request):
            return ModelResponse(model=self.name, response_plan=ResponsePlan(
                mode="respond",
                items=(ResponseItem("verbal", "这次先告诉你天气。", ("OBJ-USER",)),
                       ResponseItem("embodied", "点头")),
                unsaid="user 的路线结果暂缓告知。",
            ))

    write = WriteModel()
    process, _ = runtime(tmp_path, DetailedReply(), SkillModelPort(
        WriteZoneSkill(write), apply_to=("write_zone",)))
    process.style_packs.set("stone", SMITH)
    process.zone_store.boot("stone", value="我是匠石。", scene=["user 刚问过天气。"])
    process.experience("stone", "现在天气怎么样", object_ref="user")

    prompt = build_user(write.last_request)
    assert "【此时的输入】" not in prompt
    assert "【此时的片场】" in prompt
    assert "【你的回应】" not in prompt
    assert "【程序将追加的新块】" not in prompt
    assert prompt.count("【本次合批整理的输入输出】") == 1
    assert "合批次数：1" in prompt
    assert prompt.count("这次先告诉你天气。") == 1
    assert "点头" in prompt
    assert "user 的路线结果暂缓告知。" in prompt
    assert "OBJ-USER" not in prompt
    assert "A1[记录于" in prompt and "事件时间以正文为准）" not in prompt


def test_smith_writer_merges_two_turns_without_repeating_events(tmp_path):
    from jshi.models.prompt import build_user
    from jshi.skill import SkillModelPort, WriteZoneSkill
    from jshi.style import SMITH
    class Writer(WriteModel):
        def generate(self, request):
            self.last_request = request
            return ModelResponse(model=self.name, text='{"edit":[]}')
    write = Writer()
    process, _ = runtime(tmp_path, ReplyModel(), SkillModelPort(WriteZoneSkill(write), apply_to=("write_zone",)))
    process.style_packs.set('stone', SMITH)
    process.zone_store.boot('stone', value='我是匠石。', scene=['user正在聊天。'])
    process.experience('stone','第一轮独有内容',object_ref='user',defer_write=True)
    process.experience('stone','第二轮独有内容',object_ref='user',defer_write=True)
    assert process.take_deferred_write()()
    prompt = build_user(write.last_request)
    assert '合批次数：2' in prompt
    events = prompt.split('【本次合批整理的输入输出】',1)[1]
    assert events.count('第一轮独有内容') == events.count('第二轮独有内容') == 1
    assert '【此时的输入】' not in prompt and '【你的回应】' not in prompt
    assert '【程序将追加的新块】' not in prompt
    assert 'A4[记录于' in prompt
    blocks = process.zone_store.get('stone')
    saved = '\n'.join(blocks)
    assert saved.count('第一轮独有内容') == saved.count('第二轮独有内容') == 1


@pytest.mark.parametrize("invalid", [
    '{"edit":[{"op":"tier",{"id":"A1"}]}',   # 损坏的 JSON。
    '{"edits":[]}', '{"edit":{}}', '{"edit":[null]}', '{"edit":[{}]}',
    '{"edit":[{"op":"drop","id":"B2"}]}',
    '{"edit":[{"op":"tier","id":"A1","tier":2,"unknown":1}]}',
])
def test_smith_retries_invalid_output_but_accepts_explicit_empty_edits(tmp_path, invalid):
    from jshi.skill import SkillModelPort, WriteZoneSkill
    from jshi.style import SMITH

    class Writer(WriteModel):
        def generate(self, request):
            self.calls += 1
            raw = invalid if self.calls == 1 else '{"edit":[]}'
            return ModelResponse(model=self.name, text=raw)

    writer = Writer()
    process, _ = runtime(tmp_path, ReplyModel(), SkillModelPort(
        WriteZoneSkill(writer), apply_to=("write_zone",),
    ))
    process.style_packs.set("stone", SMITH)
    process.zone_store.boot("stone", scene=["访客来到门口。"])
    process.experience("stone", "你好", object_ref="user")

    assert writer.calls == 2
    assert process.last_write_response.raw_text == '{"edit":[]}'
    assert "你好，我接着说。" in "\n".join(process.zone_store.get("stone"))


def test_next_cognition_sees_played_question_before_and_after_scene_commit(tmp_path):
    from jshi.models.prompt import build_user
    from jshi.style import SMITH

    class Reader(ReplyModel):
        def generate(self, request):
            prompts.append(build_user(request))
            return super().generate(request)

    prompts = []
    process, _ = runtime(tmp_path, Reader(), WriteModel())
    process.style_packs.set('stone', SMITH)
    process.zone_store.boot('stone', scene=['访客来到门口。'])
    played = '已播｜匠石：怎么称呼你？'
    process.note_scene_delivery('stone', 'played:reply:0', played)

    process.experience('stone', '小林', object_ref='user', defer_write=True)
    scene, turn = prompts[-1].split('【此时的输入】', 1)
    assert played in scene.split('【尚未整理的输入输出·不占片场正文额度】', 1)[1]
    assert played not in turn and '小林' in turn

    assert process.take_deferred_write()()
    process.experience('stone', '接着说', object_ref='user', defer_write=True)
    scene, turn = prompts[-1].split('【此时的输入】', 1)
    assert scene.count(played) == 1 and '小林' in scene
    assert '【尚未整理的输入输出' not in scene
    assert played not in turn and '接着说' in turn


@pytest.mark.parametrize("repair", [True, False])
def test_smith_validates_result_before_committing_pending_events(tmp_path, repair):
    from jshi.style import SMITH
    from jshi.models.prompt import build_user

    class Writer(WriteModel):
        prompts = None

        def generate(self, request):
            if self.prompts is None:
                self.prompts = []
            self.prompts.append(build_user(request))
            edits = ({"op":"del", "id":"B2"},) if repair and len(self.prompts) == 2 else ()
            return ModelResponse(model=self.name, zone_edit=edits)

    writer = Writer()
    process, _ = runtime(tmp_path, ReplyModel(), writer)
    process.style_packs.set("stone", SMITH)
    # An oversized zone persisted by an older version.
    original = "先" * 5001
    process.zone_store.boot("stone", value="我", scene=[original])
    process.experience("stone", "天气怎样", object_ref="user")
    assert len(writer.prompts) == 2
    assert "当前 5002 字" in writer.prompts[0] and "[5001字]" in writer.prompts[0]
    assert "【片场字数复核】" in writer.prompts[1]
    assert "上限5000字，还需减少" in writer.prompts[1]
    if repair:
        assert process.zone_store.body_chars("stone") <= 5000
        assert "天气怎样" in "".join(process.zone_store.get("stone"))
        assert not process.pending_scene.snapshot("stone")
    else:
        assert process.zone_store.get("stone") == (original,)
        assert process.pending_scene.snapshot("stone")


def test_zone_budget_includes_fixed_intro_and_preserves_state_on_failed_boot():
    from jshi.style.zone import ZoneBudgetExceeded, ZoneStore

    store = ZoneStore()
    with pytest.raises(ZoneBudgetExceeded):
        store.boot("stone", value="我", scene=["甲"*5000], max_chars=5000)
    assert store.empty("stone")
    store.boot("stone", value="我", scene=["甲"*4999], max_chars=5000)
    assert store.body_chars("stone") == 5000


def test_grouped_deletions_validate_all_original_ids_before_saving():
    from jshi.style.zone import InvalidZoneEdit, ZoneStore
    store = ZoneStore()
    store.boot('s', value='自述', scene=['甲','乙','丙','丁'])
    for invalid in ('B1-B3','B2,B4-B6','B4-B3','B2-A4','B2,xx'):
        with pytest.raises(InvalidZoneEdit):
            store.apply_edit('s',[{'op':'del','id':invalid}])
        assert store.get('s') == ('甲','乙','丙','丁')
    store.apply_edit('s',[{'op':'del','id':'B2,B4-B5'}])
    assert store.get('s') == ('乙',)
