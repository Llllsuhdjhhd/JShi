from __future__ import annotations

from jshi.voice.backends import ASR_BACKENDS

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from jshi.core.data_space import DataSpaceError, PURPOSES, context_for, default_root, validate_root
from jshi.memory.modules import open_runtime_space

from jshi.core.param_overlay import OverlayError, ensure_installed, load, rollback
from jshi.core.params import active_zone_chars
from jshi.effectiveness import InProcessEffectiveness, JsonlRatingStore
from jshi.effectiveness.suggestions import write_baseline_if_absent
from jshi.experienceledger import ConsumerKind, SqliteExperienceLedger
from jshi.identity import IdentityProfile, IdentityRepository
from jshi.memory import MemoryShell, RecallStrategyStore, build_memory_backend
from jshi.memory.factory import BACKEND_REMS3, memory_backend_name
from jshi.memory.traces import JsonlRecallTraceStore
from jshi.core.skillconfig import SkillConfigStore, SkillProfile, build_model_port
from jshi.models import ModelPort
from jshi.privilege import PromptRuleStore, SuperPermissionStore
from jshi.recognition import CarrierEntry, ObjectProfile, new_object_id
from jshi.skill import (
    CognitionSkill,
    SkillModelPort,
    SkillPlanner,
    ToolPlanSkill,
    ToolWrapSkill,
    WriteZoneSkill,
)
from jshi.tool import HangStore, StubEngine, ToolModule, ToolRunner, ToolService, load_catalog
from jshi.style import StylePackStore, ZoneStore
from jshi.subject import (
    EpistemicStatus,
    HistoryKind,
    PersonalKind,
    PersonalStatus,
    SubjectProcess,
    SubjectRepository,
)


def parse_env_text(text: str) -> dict[str, str]:
    """解析 KEY=VALUE（# 注释；已设置的环境变量不在这里覆盖）。"""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _load_local_env() -> None:
    """从仓库根或当前目录的 .env 填入尚未设置的环境变量。测试中不读文件。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    seen: set[Path] = set()
    explicit = os.getenv("JSHI_ENV_FILE")
    if explicit:
        candidates = (Path(explicit),)
    else:
        repo = Path(__file__).resolve().parents[3]
        candidates = [Path.cwd() / ".env"]
        if (repo / "pyproject.toml").exists():
            candidates.append(repo / ".env")
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        parsed = parse_env_text(path.read_text(encoding="utf-8"))
        for key, value in parsed.items():
            os.environ.setdefault(key, value)


def _skill_port(
    profile: SkillProfile,
    skill_cls,
    *,
    apply_to: tuple[str, ...],
) -> ModelPort:
    """按 skill profile 造 ``SkillModelPort``：模型(含 thinking) + 可覆盖版本 + 流式开关。"""
    port = build_model_port(profile)
    kwargs = {"version": profile.version} if profile.version else {}
    return SkillModelPort(
        skill_cls(port, **kwargs),
        apply_to=apply_to,
        streaming=profile.streaming,
    )


def _skills_config_path() -> Path | None:
    """返回 per-skill 配置 JSON 路径：优先 ``JSHI_SKILLS_FILE``，否则仓库根/当前目录的 ``skills.json``。"""
    explicit = os.getenv("JSHI_SKILLS_FILE")
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    else:
        candidates.append(Path.cwd() / "skills.json")
        repo = Path(__file__).resolve().parents[3]
        if (repo / "pyproject.toml").exists():
            candidates.append(repo / "skills.json")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _model_from_environment() -> tuple[ModelPort, ModelPort, SkillConfigStore]:
    # 每 skill 独立配置：默认用 env（JSHI_MODEL_*）；skills.json 存在则按它（缺省字段回退 env）。
    store = SkillConfigStore()
    skills_path = _skills_config_path()
    if skills_path is not None:
        store.load_file(skills_path)
    cognition = _skill_port(
        store.profile("cognition"),
        CognitionSkill,
        apply_to=("subject_activity",),
    )
    # 05 写场(调用②)独立 skill：回复调用不再产出写场。
    write_zone = _skill_port(
        store.profile("write_zone"),
        WriteZoneSkill,
        apply_to=("write_zone",),
    )
    return cognition, write_zone, store


def _tool_engine():
    """按 ``JSHI_TOOL_ENGINE`` 选引擎；接 Pi 时把 provider / 模型 / key 一起给它。

    默认 **Pi**：工具要真的能办事，占位引擎只回显需求，把它当生产引擎会凭空
    「办成」根本不存在的事（2026-09-13 实测：占位引擎造出 weather_query 并回显
    当结果，包装写成「已经查到具体数值」）。要给测试或离线演示用占位引擎，
    显式设 ``JSHI_TOOL_ENGINE=stub``。

    可执行名也在这里兜底：Windows 上 npm 只装 ``pi.cmd``（没有无扩展名的 pi），
    用 ``JSHI_PI_EXECUTABLE`` 覆盖，默认 ``pi.cmd``（非 Windows 用 ``pi``）。
    """
    name = (os.getenv("JSHI_TOOL_ENGINE") or "pi").strip().lower()
    if name != "stub":
        from jshi.tool import PiEngine

        default_exe = "pi.cmd" if os.name == "nt" else "pi"
        return PiEngine(
            executable=(os.getenv("JSHI_PI_EXECUTABLE") or default_exe).strip(),
            provider=(os.getenv("JSHI_PI_PROVIDER") or "deepseek").strip(),
            model=(os.getenv("JSHI_MODEL_NAME") or "").strip(),
            api_key=(os.getenv("JSHI_MODEL_API_KEY") or "").strip(),
            home_dir=(os.getenv("JSHI_PI_HOME") or "").strip() or None,
        )
    return StubEngine()


def _tool_service(data_dir: Path, store: SkillConfigStore) -> ToolService:
    hang = HangStore(data_dir / "hang.jsonl")
    space = context_for(data_dir)
    engine = StubEngine() if space and space.run_purpose != "live" else _tool_engine()
    runner = ToolRunner(ToolModule(engine), hang)
    plan_skill = ToolPlanSkill(build_model_port(store.profile("tool_plan")))
    wrap_skill = ToolWrapSkill(build_model_port(store.profile("tool_wrap")))
    try:
        wrap_concurrency = max(
            1, int(os.getenv("JSHI_TOOL_WRAP_CONCURRENCY", "2"))
        )
    except ValueError:
        wrap_concurrency = 2
    return ToolService(
        hang,
        runner,
        planner=SkillPlanner(
            plan_skill,
            catalog=load_catalog(),
            engine=engine,
            hang_store=hang,
        ),
        wrap_skill=wrap_skill,
        wrap_concurrency=wrap_concurrency,
        intake_path=data_dir / "tool.jsonl",
    )


def _runtime(
    data_dir: Path,
    *, enable_vision: bool = False,
) -> tuple[SubjectProcess, IdentityRepository, SubjectRepository]:
    existing = context_for(data_dir)
    if existing is not None:
        if existing.root != data_dir.resolve():
            raise DataSpaceError("不能在另一个运行空间中启动主体")
        return _build_runtime(existing.root, enable_vision)
    space = open_runtime_space(data_dir, purpose=os.getenv("JSHI_RUN_PURPOSE", "live"),
                               entrypoint="runtime")
    try:
        return _build_runtime(space.root, enable_vision)
    except BaseException:
        space.close(failed=True)
        raise


def _build_runtime(data_dir, enable_vision):
    from jshi.memory.modules import assert_memory_writable
    space = assert_memory_writable(data_dir)
    try:
        ensure_installed(data_dir / "param_overlay.json")
    except OverlayError as exc:
        raise SystemExit(str(exc)) from exc
    identities = IdentityRepository(data_dir / "identities.json")
    subjects = SubjectRepository(data_dir / "subject.sqlite3")
    backend = build_memory_backend(subjects, data_dir)
    prompt_rules = PromptRuleStore(data_dir / "prompt_rules.json")
    recall_strategy = RecallStrategyStore(data_dir / "recall_strategy.json")
    effectiveness = InProcessEffectiveness(
        ratings=JsonlRatingStore(data_dir / "memory_ratings.jsonl"),
        strategy=recall_strategy,
        reports_path=data_dir / "effectiveness_reports.jsonl",
        suggestions_path=data_dir / "tuning_suggestions.jsonl",
    )
    write_baseline_if_absent(
        data_dir / "tuning_suggestions.jsonl",
        recall_strategy,
        identities.subject_ids(),
    )
    if type(backend).__name__ != "InProcessMemoryBackend":
        print(f"[jshi] memory backend: {type(backend).__name__}", file=sys.stderr)
    cognition, write_zone, skill_store = _model_from_environment()
    # 300：自省走自己的 skill 档位（缺省回退 env），与 05 认知分开换模型
    introspection_model = build_model_port(skill_store.profile("introspection"))
    from jshi.vision import VisionConfig, VisionStore, VisionService
    from jshi.vision.memory import VisualMemory
    vision_config = VisionConfig.from_env()
    if enable_vision and not vision_config.enabled:
        from dataclasses import replace
        vision_config = replace(vision_config, enabled=True)
    vision = None
    if vision_config.enabled or enable_vision:
        vision = VisionService(VisionStore(data_dir / 'vision', vision_config), vision_config)
        space.on_close(lambda: None if vision.closed else vision.close())
        backend = VisualMemory(backend, vision.store, vision.archive_experience)
    activity_ledger=SqliteExperienceLedger(
        data_dir / 'subject.sqlite3',active_window_chars=active_zone_chars(),
        memory_namespace=os.getenv('JSHI_MEMORY_CURSOR_NAMESPACE'),
        memory_initial_cursors=json.loads(os.getenv('JSHI_MEMORY_CURSOR_SEEDS','{}')))
    if activity_ledger.memory_namespace:
        for subject_id in identities.subject_ids():
            activity_ledger.consumer_cursor(subject_id,ConsumerKind.MEMORY)
    process = SubjectProcess(
        subjects,
        identities,
        cognition,
        memory=MemoryShell(backend),
        long_term_experience=getattr(backend, "long_term_experience", None),
        activity_ledger=activity_ledger,
        prompt_rules=prompt_rules,
        recall_strategy=recall_strategy,
        effectiveness=effectiveness,
        style_packs=StylePackStore(data_dir / "style_pack.json"),
        recall_traces=JsonlRecallTraceStore(data_dir / "recall_traces.jsonl"),
        zone_store=ZoneStore(data_dir / "zone.json"),
        write_zone=write_zone,
        tool_service=_tool_service(data_dir, skill_store),
        introspection_model=introspection_model,
        person_review_model=build_model_port(skill_store.profile('person_review')),
        vision=vision,
    )
    if vision:
        vision.store.profiles = process.profiles
        if getattr(process, "sayhello", None) is not None:
            vision.sayhello = process.sayhello
            if getattr(vision, "field_organizer", None) is not None:
                vision.field_organizer.sayhello = process.sayhello
    space.on_close(lambda: _drain_runtime(process))
    for subject_id in identities.subject_ids():
        process.memory_control.recover(subject_id)
        if getattr(process, "sayhello", None) is not None:
            process.sayhello.reconcile_on_restart(subject_id)
    return process, identities, subjects


def _drain_runtime(process):
    """Stop with the profile lease still held. Only consume already-started work."""
    from contextlib import ExitStack
    with ExitStack() as cleanup:
        cleanup.callback(process.repository.flush_history)
        cleanup.callback(process.memory_control.close)
        cleanup.callback(process.tool_service.wait_until_idle)
        process.reflection_executor.close()
        writer = process._scene_thread
        if writer:
            writer.join()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="匠石主体过程实验框架")
    parser.add_argument("--run-purpose", choices=PURPOSES, default=os.getenv("JSHI_RUN_PURPOSE", "live"))
    parser.add_argument("--allow-external-memory", action="store_true",
                        help="允许正式档案使用已核对的独立外置记忆目录")
    parser.add_argument('--memory-module', help='选择 memory-modules.json 中的记忆模块')
    parser.add_argument('--memory-modules-file', type=Path, help='记忆模块配置文件；默认在 data-dir 下')
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ["JSHI_DATA_DIR"]) if os.getenv("JSHI_DATA_DIR") else None,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser('memory-modules', help='列出可选记忆模块，不打开数据库')

    visual = commands.add_parser('vision', help='独立环境观察与文字交谈入口')
    visual.add_argument('subject_id')
    visual.add_argument('--asr', choices=tuple(ASR_BACKENDS), default='local')
    visual.add_argument('--tts', choices=['local','online','mlx'], default='online')
    visual.add_argument('--port', type=int, default=8765)

    create = commands.add_parser("create", help="创建一个基础匠石")
    create.add_argument("subject_id")
    create.add_argument("--name", default="匠石")
    create.add_argument("--origin", default="基础型匠石")

    experience = commands.add_parser(
        "experience", help="进行一次外部活动（单句；日常对话请用 talk）"
    )
    experience.add_argument("subject_id")
    experience.add_argument("text")
    experience.add_argument(
        "--speaker",
        default=None,
        help="说话人名字或对象标识（渠道未提供对象时必填）",
    )
    experience.add_argument("--channel", default=None, help="渠道标识（可选）")
    experience.add_argument(
        "--carrier",
        action="append",
        default=[],
        help="识别载体，格式 kind:value，可重复（如 voiceprint:vp-1）",
    )
    experience.add_argument(
        "--object",
        action="append",
        default=[],
        help="对象映射表条目，格式 名字:object_id，可重复（如 宝玉:OBJ-BAO）",
    )

    refresh_experience = commands.add_parser(
        "person-experience-refresh",
        help="用 REMS 已存白描显式维护一个人物的长期相处经验",
    )
    refresh_experience.add_argument("subject_id")
    refresh_experience.add_argument("object_id")

    talk = commands.add_parser(
        "talk",
        aliases=["chat"],
        help="对话：启动后直接打字；/speaker 长期记住对象",
    )
    talk.add_argument(
        "subject_id",
        nargs="?",
        default=None,
        help="主体 id；省略则用上次会话",
    )
    talk.add_argument(
        "--speaker",
        default=None,
        help="说话人；省略则用上次 /speaker 记下的对象",
    )
    talk.add_argument("--channel", default=None, help="渠道标识（可选）")
    talk.add_argument(
        "--carrier",
        action="append",
        default=[],
        help="识别载体，格式 kind:value，可重复",
    )
    talk.add_argument(
        "--tui",
        action="store_true",
        help="套一层全屏界面（需 pip install textual）；默认仍是原来的一行输入",
    )
    talk.add_argument(
        "--plain",
        action="store_true",
        help="原来的一行输入（默认；与 --tui 同时出现时以本项为准）",
    )

    setup = commands.add_parser("voice-setup", help="下载本地中文流式识别和声纹模型（约 48 MB）")
    setup.add_argument("--tts", action="store_true", help="同时下载中文合成音色（另约 159 MB）")
    setup.add_argument("--refine", action="store_true", help="增加 SenseVoice 整句识别复核（另约 158 MB）")
    setup.add_argument("--diarize", action="store_true", help="增加说话人分段与时间线（包括整句识别）")
    setup.add_argument('--vad', action='store_true', help='下载Silero流式人声端点模型')
    setup.add_argument('--turn', action='store_true', help='下载Smart Turn CPU整句判断模型')
    setup.add_argument('--semantic-turn', action='store_true', help='下载Namo文本语义整句模型')
    setup.add_argument('--speaker-model', choices=['cam++', 'eres2netv2'], default='cam++', help='选择下载的声纹模型')
    voice = commands.add_parser("voice", help="浏览器语音对话：选择音频来源并查看播报设备")
    voice.add_argument("subject_id", nargs="?", default=None)
    voice.add_argument("--port", type=int, default=8765)
    for device_command in (voice, visual):
        device_command.add_argument('--phone', metavar='IP', help='启用手机入口。填写本机当前的局域网 IP')
        device_command.add_argument('--phone-port', type=int, default=8766)
        device_command.add_argument('--phone-cert', type=Path, help='手机信任的服务证书 PEM')
        device_command.add_argument('--phone-key', type=Path, help='服务证书私钥 PEM')
    voice.add_argument("--asr", choices=tuple(ASR_BACKENDS), default=None)
    voice.add_argument("--tts", choices=["online", "local", "mlx"], default=None)

    enroll = commands.add_parser("voice-enroll", help="将已注册对象与在线声纹关联")
    enroll.add_argument("object_id")
    enroll.add_argument("--audio-url", required=True, help="5～30 秒单人音频的 HTTPS 地址")

    reflect = commands.add_parser(
        "reflect", aliases=["inner"], help="进行一次内部反思"
    )
    reflect.add_argument("subject_id")
    reflect.add_argument("prompt")
    reflect.add_argument("--knowledge-gap", help="本题尚缺的关键知识。只登记待证，不联网或接纳为经验")
    reflect.add_argument("--object-id", help="限定待证题所涉及的人物。解除缺口须引用此人的原话")

    introspect_idle = commands.add_parser(
        "introspect-idle", help="300：闲时回顾（入队并立刻跑一次）"
    )
    introspect_idle.add_argument("subject_id")
    introspect_idle.add_argument("--object-id", default=None)

    situation = commands.add_parser("situation", help="查看当前环境场及最近的修订")
    situation.add_argument("subject_id")
    review = commands.add_parser("situation-review", help="查看范围经验，或将该范围交给下一次闲时反思")
    review.add_argument("subject_id")
    review.add_argument("scope", choices=("place", "person", "journey"))
    review.add_argument("key", help="situation 中的地点 place_id、人物 object_id 或过程 process_id")
    review.add_argument("--enqueue", action="store_true", help="提交该范围进行回顾")

    followup = commands.add_parser("introspect-followup", help="把新发生的一段经历交回原题")
    followup.add_argument("subject_id")
    followup.add_argument("question_id", help="原问题编号，也可用 reflect 返回的认知编号")
    followup.add_argument("segment_id", nargs="?", help="实际经历的原段编号，省略则查看建议及已关联记录")
    followup.add_argument("--stage", choices=("evidence", "adopted", "outcome"), default="evidence",
                          help="普通补证、实际采用或观察到的结果")
    followup.add_argument("--suggestion", choices=("next_time", "tool", "interaction"),
                          help="本次事实关联哪条原建议")
    followup.add_argument("--resolve-knowledge-gap", action="store_true",
                          help="确认已人工核实新原话足以补全本版缺口，仅提交新版复查")

    introspect_candidates = commands.add_parser(
        "introspect-candidates", help="300：列出自省候选（只读）"
    )
    introspect_candidates.add_argument("subject_id")
    introspect_candidates.add_argument("--limit", type=int, default=10)

    add = commands.add_parser("add-personal", help="添加个人内容")
    add.add_argument("subject_id")
    add.add_argument("kind", choices=[kind.value for kind in PersonalKind])
    add.add_argument("content")
    add.add_argument(
        "--importance",
        type=float,
        default=1.0,
        help="重要程度（装载时按此排序、预算内截断）",
    )

    import_values = commands.add_parser(
        "import-values", help="按 100 JSON 导入价值观/边界"
    )
    import_values.add_argument("subject_id")
    import_values.add_argument("path", type=Path)

    export_values = commands.add_parser(
        "export-values", help="导出 100 JSON 文档"
    )
    export_values.add_argument("subject_id")
    export_values.add_argument("--out", type=Path, default=None)

    propose_value = commands.add_parser(
        "propose-value", help="100：提出候选价值或边界"
    )
    propose_value.add_argument("subject_id")
    propose_value.add_argument("content")
    propose_value.add_argument(
        "--role", choices=["value", "boundary"], default="value"
    )
    propose_value.add_argument("--summary", default="")
    propose_value.add_argument("--stance", default="")
    propose_value.add_argument(
        "--source-type",
        default="human_intervention",
        help="classic_work / classic_novel / model_proposal / "
        "human_intervention / derived_experience / governance_review",
    )
    propose_value.add_argument("--source-id", default=None)
    propose_value.add_argument("--importance", type=float, default=1.0)
    propose_value.add_argument(
        "--binding",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="仅边界：是否强制（缺省为强制）",
    )

    review_value = commands.add_parser(
        "review-value", help="100：审核候选 accept / reject"
    )
    review_value.add_argument("item_id")
    review_value.add_argument("decision", choices=["accept", "reject"])
    review_value.add_argument("reason")
    review_value.add_argument("--reviewer", default="cli")

    lock_value = commands.add_parser("lock-value", help="100：加锁已接受条目")
    lock_value.add_argument("item_id")
    lock_value.add_argument("reason")
    lock_value.add_argument("--approver", default="cli")

    supersede_value = commands.add_parser(
        "supersede-value", help="100：用新条目废止旧条目"
    )
    supersede_value.add_argument("item_id")
    supersede_value.add_argument("replacement_id")
    supersede_value.add_argument("reason")

    list_values = commands.add_parser("values", help="列出 100 价值库")
    list_values.add_argument("subject_id")

    close = commands.add_parser(
        "close-personal", help="结束承诺等个人内容"
    )
    close.add_argument("item_id")
    close.add_argument(
        "status",
        choices=[
            PersonalStatus.COMPLETED.value,
            PersonalStatus.RELEASED.value,
            PersonalStatus.SUPERSEDED.value,
        ],
    )
    close.add_argument("reason")

    transition = commands.add_parser("transition", help="改变一项认知的认识状态")
    transition.add_argument("content_id")
    transition.add_argument(
        "status",
        choices=[
            EpistemicStatus.CONSIDERING.value,
            EpistemicStatus.PROVISIONAL.value,
            EpistemicStatus.ACCEPTED.value,
            EpistemicStatus.REJECTED.value,
            EpistemicStatus.SUSPENDED.value,
            EpistemicStatus.REVISED.value,
        ],
    )
    transition.add_argument("reason")

    personal = commands.add_parser("personal", help="查看个人世界")
    personal.add_argument("subject_id")
    personal.add_argument(
        "--kind", choices=[kind.value for kind in PersonalKind], default=None
    )
    personal.add_argument("--all", action="store_true")

    history = commands.add_parser("history", help="查看事实或主体历史")
    history.add_argument("subject_id")
    history.add_argument(
        "--kind", choices=[kind.value for kind in HistoryKind], default=None
    )
    history.add_argument("--limit", type=int, default=20)

    recall = commands.add_parser("recall", help="查询当前记忆端口的相关片段")
    recall.add_argument("subject_id")
    recall.add_argument("query")
    recall.add_argument("--limit", type=int, default=None)
    recall.add_argument("--object-id", default=None, help="按对话对象过滤记忆")
    recall.add_argument(
        "--level",
        type=int,
        default=1,
        help="回忆档位 1–9；未指定 --limit 时决定默认返回条数",
    )

    state = commands.add_parser("state", help="查看身份和活跃个人内容")
    state.add_argument("subject_id")

    preview = commands.add_parser(
        "preview-state", help="预览进模型前的当前状态组装（不调用模型）"
    )
    preview.add_argument("subject_id")
    preview.add_argument("text")
    preview.add_argument(
        "--speaker",
        default=None,
        help="说话人名字或对象标识（渠道未提供对象时必填）",
    )
    preview.add_argument("--channel", default=None, help="渠道标识（可选）")
    preview.add_argument(
        "--carrier",
        action="append",
        default=[],
        help="识别载体，格式 kind:value，可重复（如 voiceprint:vp-1）",
    )

    add_object = commands.add_parser("add-object", help="预注册对话对象档案")
    add_object.add_argument("label", help="显示名")
    add_object.add_argument("--aliases", default="", help="别名，逗号分隔")
    add_object.add_argument("--channel", default=None, help="渠道标识（可选）")
    add_object.add_argument("--source", default="cli-import", help="导入来源")
    add_object.add_argument(
        "--carrier",
        action="append",
        default=[],
        help="识别载体，格式 kind:value，可重复（如 voiceprint:vp-1）",
    )

    grant_super = commands.add_parser(
        "grant-super", help="授予某对象超级权限并设置登录密码"
    )
    grant_super.add_argument("object", help="对象名或 object_id")
    grant_super.add_argument("--password", required=True, help="登录密码")

    tool = commands.add_parser(
        "tool", help="在独立空间演示工具使用，只使用模拟引擎"
    )
    tool.add_argument("subject_id", help="主体 id")
    tool.add_argument("--need", default="", help="为什么用工具（人话）")
    tool.add_argument("--template", default="echo", help="选用的工具模板")
    tool.add_argument(
        "--engine",
        choices=["stub", "pi"],
        default="stub",
        help="演示使用 stub 模拟，真实 Pi 仅用于正式会话",
    )
    tool.add_argument("--params", default="", help="JSON 参数（可选）")
    tool.add_argument(
        "--hang",
        action="store_true",
        help="同步跑完后写入记挂账本（{data-dir}/hang.jsonl）",
    )
    tool.add_argument(
        "--object-id",
        default="",
        help="记挂所属对象（配合 --hang）",
    )

    tool_log = commands.add_parser(
        "tool-log",
        help="查看工具过程（05 指示、200 交接、引擎反馈、交付片场、05 回写）",
    )
    tool_log.add_argument(
        "subject_id",
        nargs="?",
        default=None,
        help="主体 id；省略则用上次会话",
    )
    tool_log.add_argument("--speaker", default=None, help="对象名；省略则用上次 /speaker")
    tool_log.add_argument("--object-id", default="", help="直接给 object_id")
    tool_log.add_argument("--id", default="", help="intake_id 或 task_id")
    tool_log.add_argument("--list", action="store_true", help="只列一览")
    tool_log.add_argument(
        "--now",
        action="store_true",
        help="看使用中与刚用完的工具（描述、包装、最近反馈）",
    )
    tool_log.add_argument("--raw", action="store_true", help="引擎反馈少截断")
    tool_log.add_argument(
        "--plan",
        action="store_true",
        help="看 205 策划材料（交接字段 + 现读现场 + 目录）",
    )
    tool_log.add_argument(
        "--turn",
        action="store_true",
        help="看「主流程这一拍给了 200 什么」：05 指示（落库）+ 200 当前可见/已交付/已回写",
    )
    overlay = commands.add_parser("overlay", help="查看或回滚参数覆盖层")
    overlay.add_argument(
        "--rollback",
        action="store_true",
        help="退回上一版整份覆盖，版本号加一",
    )
    for command_parser in dict.fromkeys(commands.choices.values()):
        command_parser.add_argument('--memory-module', default=argparse.SUPPRESS,
            help='本次启动使用的记忆模块；也可放在子命令前')
        command_parser.add_argument('--memory-modules-file', type=Path, default=argparse.SUPPRESS,
            help='记忆模块配置文件')
    return parser


def _run_overlay(args: argparse.Namespace) -> None:
    path = args.data_dir / "param_overlay.json"
    if not path.exists():
        raise SystemExit(f"{path}：参数 ：文件不存在")
    try:
        if args.rollback:
            snapshot = rollback(path)
            print(snapshot.version)
            return
        snapshot = load(path)
    except OverlayError as exc:
        raise SystemExit(str(exc)) from exc
    print(path)
    print(snapshot.version)
    print(json.dumps(snapshot.values, ensure_ascii=False))


def _interactive_subject_id(data_dir: Path, requested: str | None, identities=None) -> str:
    """Validate before constructing memory clients or loading device models."""
    from jshi.app.talk_session import load_session
    identities = identities if identities is not None else IdentityRepository(data_dir / 'identities.json')
    subject_id = (requested or load_session(data_dir).get('subject_id') or '').strip()
    available = identities.subject_ids()
    if subject_id in available:
        return subject_id
    choices = '、'.join(f'{sid}（{identities.get(sid).name}）' for sid in available)
    reason = f'找不到主体ID：{subject_id}。' if subject_id else '请指定主体ID。'
    raise SystemExit(reason + '主体是匠石实例，不是发言人物。' +
                     (f'可用主体：{choices}。' if choices else '当前目录没有主体，请先创建主体。'))


def main() -> None:
    from jshi.memory.factory import MemoryStorageInUseError
    try:
        _main()
    except (MemoryStorageInUseError, DataSpaceError) as exc:
        raise SystemExit(str(exc)) from None


def _situation_command(args):
    # Inspection and enqueueing only need the two SQLite stores, even when REMS owns an exclusive client.
    from jshi.situation import SituationStore
    from jshi.reflection.memory_store import ReflectionMemoryStore, dump
    from jshi.reflection.situation import FILTER
    scene = SituationStore(args.data_dir / "subject.sqlite3")
    if args.command == "situation":
        report = {"current": scene.current(args.subject_id), "history": scene.history(args.subject_id, limit=20)}
    else:
        store = ReflectionMemoryStore(args.data_dir / "reflection_memory.sqlite3")
        store.situation = scene
        if args.enqueue:
            if not scene.sample(args.subject_id, **{FILTER[args.scope]: args.key}, limit=1)["total"]:
                raise SystemExit("所选范围没有认识修订，可以先用 situation 查看历史中的范围编号。")
            payload = {"scope": args.scope, "key": args.key}
            job = store.enqueue_thought(args.subject_id, "situation", payload, dump(payload))
            if job is None:
                raise SystemExit("闲时反思队列已满，本次未入队。")
            print(f"已交给闲时反思，作业 {job}")
            return
        report = store.situation_experiences(args.subject_id, args.scope, args.key)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def _main() -> None:
    _load_local_env()
    args = _parser().parse_args()
    explicit = args.data_dir is not None
    if args.command == "tool" and args.run_purpose == "live":
        args.run_purpose = "trial"
    if args.data_dir is None:
        if args.run_purpose != "live":
            args.data_dir = default_root().parents[1] / "runs" / uuid4().hex
        elif any((Path(".jshi") / name).exists() for name in ("identities.json", "subject.sqlite3")):
            raise DataSpaceError("存在旧 .jshi 档案，请用 --data-dir 或 JSHI_DATA_DIR 明确选择数据目录")
        else:
            args.data_dir = default_root()
    from jshi.memory.modules import read_modules
    try:
        if args.command == 'memory-modules':
            registry=read_modules(args.data_dir,args.memory_modules_file)
            print(json.dumps({k:v for k,v in registry.items() if not k.startswith('_')},ensure_ascii=False,indent=2))
            return
        args.data_dir = validate_root(args.data_dir, args.run_purpose, allow_existing=True)
        if args.command in {"voice", "vision"}:
            args.subject_id = _interactive_subject_id(args.data_dir, args.subject_id)
        if args.run_purpose != "live":
            if args.command == "tool" and args.engine == "pi":
                raise DataSpaceError("工具演示只允许模拟引擎")
            if getattr(args, "out", None) and not args.out.resolve().is_relative_to(args.data_dir):
                raise DataSpaceError("导出路径超出当前运行空间")
        space = open_runtime_space(args.data_dir, purpose=args.run_purpose,
            entrypoint=f"cli.{args.command}", subject_id=getattr(args, "subject_id", "") or "",
            module=args.memory_module, registry_path=args.memory_modules_file, allow_legacy=explicit,
            allow_external=args.allow_external_memory)
    except (ValueError,KeyError) as exc:
        raise SystemExit(str(exc)) from None
    with space:
        if os.getenv("JSHI_MEMORY_MODULE"):
            print(f"[jshi] memory module: {os.environ['JSHI_MEMORY_MODULE']}", file=sys.stderr)
        _dispatch(args)


def _dispatch(args):
    if args.command in ("situation", "situation-review"):
        _situation_command(args)
        return
    if args.command == "voice-setup":
        from jshi.voice.model_assets import setup_models
        setup_models(args.data_dir, tts=args.tts, refine=args.refine, diarize=args.diarize, vad=args.vad, turn=args.turn, semantic_turn=args.semantic_turn, speaker_model=args.speaker_model)
        return
    # tool 是独立演示：不依赖主体运行时，避免为它构建记忆后端 / 模型端口。
    if args.command == "tool":
        _run_tool(args)
        return
    if args.command == "overlay":
        _run_overlay(args)
        return
    if args.command == "tool-log":
        _run_tool_log(args)
        return
    if args.command == "person-experience-refresh":
        if memory_backend_name() != BACKEND_REMS3:
            raise SystemExit("人物经验刷新需要 JSHI_MEMORY_BACKEND=rems3")
        backend = build_memory_backend(
            SubjectRepository(args.data_dir / "subject.sqlite3"), args.data_dir
        )
        port = getattr(backend, "long_term_experience", None)
        if port is None:
            raise SystemExit("当前 REMS 后端未提供人物经验模块")
        result = port.refresh_person_experience(args.subject_id, args.object_id)
        print(json.dumps(vars(result), ensure_ascii=False))
        return
    process, identities, subjects = _runtime(args.data_dir, enable_vision=args.command == 'vision' or bool(getattr(args, 'phone', None)))
    if args.command == 'vision':
        from jshi.app.voice import run_voice
        run_voice(process, identities, args)
        return
    super_permissions = SuperPermissionStore(args.data_dir / "super_permissions.json")

    if args.command == "create":
        identities.create(
            IdentityProfile(
                subject_id=args.subject_id,
                name=args.name,
                origin=args.origin,
                narrative=f"我是{args.name}，从人类文明的共同基础出发继续成长。",
            )
        )
        print(f"已创建：{args.subject_id}")
    elif args.command == "experience":
        try:
            carriers = tuple(_parse_carrier(item) for item in args.carrier)
            objects = _parse_objects(args.object)
            reply_shown = {"done": False}

            def _early_reply(text: str) -> None:
                # 回复一经生成即打印（早于写场 16 编排），符合「回复给、编排在后」。
                reply_shown["done"] = True
                print(text, flush=True)

            result = process.experience(
                args.subject_id,
                args.text,
                object_ref=args.speaker,
                channel=args.channel,
                carriers=carriers,
                objects=objects,
                on_reply=_early_reply,
            )
        except ValueError as exc:
            print(f"错误：{exc}")
            return
        if not reply_shown["done"]:
            print(result.action_text)
        print(f"[活动 {result.activity.id}；mode {result.response_plan.mode}]")
        # 300：两拍之间跑一次已入队的自省（不挡下一拍）
        _drain_introspection(process, args.subject_id)
    elif args.command in {"talk", "chat"}:
        _run_talk(process, identities, args, super_permissions)
    elif args.command == "voice":
        from jshi.app.voice import run_voice
        try:
            run_voice(process, identities, args)
        except (ValueError, ImportError) as exc:
            raise SystemExit(str(exc)) from exc
    elif args.command == "voice-enroll":
        from jshi.app.voice import enroll_voice
        try:
            enroll_voice(process, args)
        except (ValueError, ImportError) as exc:
            raise SystemExit(str(exc)) from exc
    elif args.command in {"reflect", "inner"}:
        try:
            result = process.reflect(args.subject_id, args.prompt, knowledge_gap=args.knowledge_gap or '',
                                     **({'object_id': args.object_id} if args.object_id is not None else {}))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(result.content)
        print(f"[认知 {result.id}；状态 {result.epistemic_status.value}]")
    elif args.command == "introspect-idle":
        _run_introspect_idle(process, args.subject_id, args.object_id)
    elif args.command == "introspect-followup":
        try:
            if args.segment_id is None:
                if args.stage != "evidence" or args.suggestion is not None or args.resolve_knowledge_gap:
                    raise ValueError("登记阶段或建议需要提供实际经历原段")
                report = process.reflection_executor.inner.questions.followups(args.subject_id, args.question_id)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return
            question = process.revisit_introspection(args.subject_id, args.question_id, args.segment_id,
                                                     stage=args.stage, suggestion=args.suggestion,
                                                     resolve_knowledge_gap=args.resolve_knowledge_gap)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        stage = {"evidence": "补充材料", "adopted": "实际采用", "outcome": "观察结果"}[args.stage]
        if args.resolve_knowledge_gap:
            stage = "人工确认的补证，待核对原件后复查"
        print(f"已关联原段。登记为{stage}，所指原题 {args.question_id}，复核问题编号 {question.request_id}。")
    elif args.command == "introspect-candidates":
        _run_introspect_candidates(process, args.subject_id, args.limit)
    elif args.command == "add-personal":
        try:
            item = process.add_personal_item(
                args.subject_id,
                PersonalKind(args.kind),
                args.content,
                importance=args.importance,
            )
        except ValueError as exc:
            print(f"错误：{exc}")
            return
        print(f"已添加：{item.id}")
    elif args.command == "import-values":
        _run_import_values(process, args.subject_id, args.path)
    elif args.command == "export-values":
        _run_export_values(process, args.subject_id, args.out)
    elif args.command == "propose-value":
        _run_propose_value(process, args)
    elif args.command == "review-value":
        _run_review_value(process, args)
    elif args.command == "lock-value":
        _run_lock_value(process, args)
    elif args.command == "supersede-value":
        _run_supersede_value(process, args)
    elif args.command == "values":
        _run_list_values(process, args.subject_id)
    elif args.command == "close-personal":
        item = process.close_personal_item(
            args.item_id, PersonalStatus(args.status), args.reason
        )
        print(f"已更新：{item.id} -> {item.status.value}")
    elif args.command == "transition":
        content = process.transition_cognition(
            args.content_id, EpistemicStatus(args.status), args.reason
        )
        print(f"已更新：{content.id} -> {content.epistemic_status.value}")
    elif args.command == "personal":
        kind = PersonalKind(args.kind) if args.kind else None
        for item in subjects.list_personal_items(
            args.subject_id, kind=kind, active_only=not args.all
        ):
            print(
                f"{item.id} {item.kind.value}/{item.status.value} "
                f"r{item.revision} {item.content}"
            )
    elif args.command == "history":
        kind = HistoryKind(args.kind) if args.kind else None
        for record in subjects.list_history(args.subject_id, kind, args.limit):
            print(
                f"{record.created_at.isoformat()} "
                f"{record.kind.value}/{record.event_type} {dict(record.content)}"
            )
    elif args.command == "recall":
        fragments = process.memory.recall(
            args.subject_id,
            args.query,
            limit=args.limit,
            object_id=args.object_id,
            level=args.level,
        )
        for fragment in fragments:
            print(
                f"{fragment.event_id} {fragment.kind}/{fragment.event_type} "
                f"{fragment.text}"
            )
    elif args.command == "state":
        profile = identities.get(args.subject_id)
        items = subjects.list_personal_items(args.subject_id)
        print(
            f"{profile.name} ({profile.subject_id})\n"
            f"来源：{profile.origin}\n"
            f"叙事：{profile.narrative}\n"
            f"活跃个人内容：{len(items)}"
        )
    elif args.command == "preview-state":
        try:
            carriers = tuple(_parse_carrier(item) for item in args.carrier)
            preview = process.preview_state(
                args.subject_id,
                args.text,
                object_ref=args.speaker,
                channel=args.channel,
                carriers=carriers,
            )
        except ValueError as exc:
            print(f"错误：{exc}")
            return
        assembled = preview.assembled
        print(f"输入：{assembled.input_text}")
        print(
            f"说话人：{preview.speaker.label}（对象 {preview.speaker.object_id}，"
            f"置信度 {preview.speaker.confidence}，状态 {preview.speaker.status}）"
        )
        print(f"上下文视图 v{preview.context_view.version}：")
        if preview.context_view.context_text:
            print(preview.context_view.context_text)
        else:
            print("  （空）")
        print(f"价值：{list(assembled.subject_state.salient_values)}")
        print(f"承诺：{list(assembled.subject_state.commitments)}")
        print(f"既往段引用：{list(assembled.context_view.segment_refs)}")
        print("装载报告：")
        for report in assembled.source_report:
            line = f"  - {report.source}: {len(report.loaded_ids)} 条（{report.status}）"
            if report.skipped_ids:
                line += f"，跳过 {len(report.skipped_ids)}"
            if report.error:
                line += f"，错误：{report.error}"
            print(line)
        if assembled.recalled:
            print("追加召回：")
            for item in assembled.recalled:
                print(f"  - {item.event_type}: {item.text}")
        else:
            print("追加召回：无")
    elif args.command == "add-object":
        aliases = tuple(
            alias.strip() for alias in args.aliases.split(",") if alias.strip()
        )
        carriers = tuple(_parse_carrier(item) for item in args.carrier)
        profile = process.profiles.create(
            ObjectProfile(
                object_id=new_object_id(),
                label=args.label,
                aliases=aliases,
                carriers=carriers,
                channel=args.channel,
                source=args.source,
                status="confirmed",
            )
        )
        print(f"已注册对象：{profile.object_id}（{profile.label}）")
    elif args.command == "grant-super":
        _run_grant_super(process, super_permissions, args)


def _drain_introspection(process, subject_id: str) -> None:
    """300：两拍之间把已入队的自省跑掉（不挡说话；失败不影响本轮）。"""
    runs = process.drain_introspection(subject_id, limit=1)
    for run in runs:
        print(
            f"[自省 {run.request.trigger.value}｜{run.answer.mode}"
            f"｜{run.duration_ms}ms]"
        )


def _run_introspect_idle(process, subject_id: str, object_id: str | None) -> None:
    request = process.introspect_idle(subject_id, object_id=object_id)
    if request is None:
        print("没有可回顾的条目（或命中冷却 / 已自省过）。")
        return
    print(f"已入队：{request.entry_ref}（{request.level.value}/{request.urgency.value}），问题编号 {request.request_id}")
    runs = process.drain_introspection(subject_id, limit=1)
    if not runs:
        print("队列里没有可执行的自省。")
        return
    for run in runs:
        print(run.answer.what or "（无）")
        print(
            f"[自省 {run.request.entry_ref}｜{run.answer.mode}"
            f"｜{run.duration_ms}ms｜{run.activity_id}]"
        )


def _run_introspect_candidates(process, subject_id: str, limit: int) -> None:
    """候选只读出口（设计 §5.16）：先把"记下来了"看得见，落点等 500 与审核。"""
    history = process.repository.list_history(subject_id, limit=500)
    rows = [
        item for item in history if item.event_type == "introspection_candidate"
    ]
    if not rows:
        print("暂无自省候选。")
        return
    for record in rows[-max(1, int(limit)):]:
        content = dict(record.content or {})
        kinds = "、".join(str(item) for item in content.get("suggested_kinds") or ())
        print(f"- {content.get('entry_ref')}｜{kinds}｜{record.created_at.isoformat()}")
        text = str(content.get("content") or "").replace("\n", " ")
        if text:
            print(f"  {text[:200]}")


def _require_values(process):
    values = getattr(process, "values", None)
    if values is None:
        raise ValueError("当前个人世界没有 100 接口")
    return values


def _run_import_values(process, subject_id: str, path: Path) -> None:
    try:
        values = _require_values(process)
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"错误：{exc}")
        return
    entries = document.get("entries")
    if not isinstance(entries, list):
        print("错误：JSON 须含 entries 数组，见 doc/examples/values-import.example.json")
        return
    report = values.import_entries(subject_id, entries)
    print(
        f"已导入 {len(report.imported_ids)} 条，跳过 {len(report.skipped_ids)} 条"
    )
    for item_id in report.imported_ids:
        print(f"  + {item_id}")
    for item_id in report.skipped_ids:
        print(f"  skip {item_id}")


def _run_export_values(process, subject_id: str, out: Path | None) -> None:
    try:
        values = _require_values(process)
        document = values.export_document(subject_id)
    except ValueError as exc:
        print(f"错误：{exc}")
        return
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    if out is None:
        print(text, end="")
        return
    out.write_text(text, encoding="utf-8")
    print(f"已写出 {out}（{len(document.get('entries', []))} 条）")


def _run_propose_value(process, args) -> None:
    from jshi.personalworld import ValueSource

    try:
        values = _require_values(process)
        item = values.propose_value(
            args.subject_id,
            args.content,
            role=args.role,
            summary=args.summary,
            stance=args.stance,
            source_type=ValueSource(args.source_type),
            source_id=args.source_id,
            importance=args.importance,
            binding=args.binding,
        )
    except ValueError as exc:
        print(f"错误：{exc}")
        return
    print(f"已提出候选：{item.id} ({item.status.value})")


def _run_review_value(process, args) -> None:
    try:
        values = _require_values(process)
        item = values.review_value(
            args.item_id, args.decision, args.reason, args.reviewer
        )
    except (KeyError, ValueError) as exc:
        print(f"错误：{exc}")
        return
    print(f"已审核：{item.id} -> {item.status.value}")


def _run_lock_value(process, args) -> None:
    try:
        values = _require_values(process)
        item = values.lock_value(args.item_id, args.reason, args.approver)
    except (KeyError, ValueError) as exc:
        print(f"错误：{exc}")
        return
    print(f"已加锁：{item.id} -> {item.status.value}")


def _run_supersede_value(process, args) -> None:
    try:
        values = _require_values(process)
        item = values.supersede_value(
            args.item_id, args.replacement_id, args.reason
        )
    except (KeyError, ValueError) as exc:
        print(f"错误：{exc}")
        return
    print(f"已废止：{item.id} -> {item.status.value}")


def _run_list_values(process, subject_id: str) -> None:
    try:
        values = _require_values(process)
        document = values.export_document(subject_id)
    except ValueError as exc:
        print(f"错误：{exc}")
        return
    entries = document.get("entries") or []
    if not entries:
        print("（空）")
        return
    for entry in entries:
        print(
            f"{entry.get('id')} {entry.get('role')}/{entry.get('status')} "
            f"{entry.get('summary') or entry.get('content')}"
        )


def _resolve_object(process, ref: str):
    profile = process.profiles.get(ref)
    if profile is not None:
        return profile
    matches = process.profiles.find_by_names(ref)
    if len(matches) == 1:
        return matches[0]
    return None


def _run_grant_super(process, store, args) -> None:
    profile = _resolve_object(process, args.object)
    if profile is None:
        print(f"错误：找不到对象 {args.object}（请先 add-object 注册）")
        return
    try:
        store.grant(profile.object_id, profile.label, args.password)
    except ValueError as exc:
        print(f"错误：{exc}")
        return
    print(f"已授予超级权限：{profile.label}（{profile.object_id}）")


def _run_tool_log(args) -> None:
    """只读交接与记挂，不调模型、不跑引擎。"""
    from jshi.app.talk_session import load_session
    from jshi.recognition import ObjectProfileRepository
    from jshi.tool import HangStore, StubEngine, ToolModule, ToolRunner, ToolService
    from jshi.tool.intake import IntakeStore
    from jshi.tool.view import format_tool_process

    stored = load_session(args.data_dir)
    subject_id = (args.subject_id or stored.get("subject_id") or "").strip()
    if not subject_id:
        print("错误：未指定主体。")
        return
    object_id = (getattr(args, "object_id", "") or "").strip()
    speaker = (args.speaker or stored.get("speaker") or "").strip()
    hang = HangStore(args.data_dir / "hang.jsonl")
    intake = IntakeStore(args.data_dir / "tool.jsonl")
    service = ToolService(
        hang,
        ToolRunner(ToolModule(StubEngine()), hang),
        intake_store=intake,
    )
    if not object_id and speaker:
        profiles = ObjectProfileRepository(args.data_dir / "subject.sqlite3")
        profile = profiles.get(speaker)
        if profile is None:
            matches = profiles.find_by_names(speaker)
            profile = matches[0] if len(matches) == 1 else None
        if profile is not None:
            object_id = profile.object_id
        elif not args.list:
            print(
                f"错误：对象 {speaker} 无法唯一对应档案。"
                "请加 --object-id，或先 /tool list。"
            )
            return
    if not object_id and not args.list:
        objects = {item.object_id for item in intake.list_for_subject(subject_id)}
        objects.update(item.object_id for item in hang.list_for_subject(subject_id))
        if len(objects) == 1:
            object_id = next(iter(objects))
        elif objects:
            print("多个对象有工具账本，请加 --speaker 或 --object-id：")
            for oid in sorted(objects):
                print(f"  {oid}")
            return
    if getattr(args, "now", False):
        from jshi.tool.view import format_tool_now

        print(
            format_tool_now(
                service,
                subject_id=subject_id,
                object_id=object_id,
                raw=bool(args.raw),
            )
        )
        return
    if getattr(args, "turn", False):
        from jshi.subject import SubjectRepository
        from jshi.tool.view import format_turn_view

        repository = SubjectRepository(args.data_dir / "subject.sqlite3")
        marked = [
            (record.event_type, dict(record.content or {}))
            for record in repository.list_history(subject_id, limit=200)
            if record.event_type == "activity_response_marked"
        ]
        print(
            format_turn_view(
                service,
                marked,
                subject_id=subject_id,
                object_id=object_id,
            )
        )
        return
    if getattr(args, "plan", False):
        from jshi.activezone import InProcessActiveZone
        from jshi.experienceledger import SqliteExperienceLedger
        from jshi.style import StylePackStore, ZoneStore, is_persona
        from jshi.tool.scene import bind_scene_loader
        from jshi.tool.view import format_tool_plan_view

        ledger = SqliteExperienceLedger(args.data_dir / "subject.sqlite3")
        packs = StylePackStore(args.data_dir / "style_pack.json")
        pack_id = packs.get(subject_id) or ""
        kind = "persona" if is_persona(pack_id, registry=packs.registry) else "wood"
        print(
            format_tool_plan_view(
                service,
                subject_id=subject_id,
                object_id=object_id,
                item_id=getattr(args, "id", "") or "",
                scene_loader=bind_scene_loader(
                    InProcessActiveZone(ledger),
                    ZoneStore(args.data_dir / "zone.json"),
                ),
                zone_kind=kind,
                raw=bool(args.raw),
            )
        )
        return
    text = format_tool_process(
        service,
        subject_id=subject_id,
        object_id=object_id,
        item_id=getattr(args, "id", "") or "",
        listing=bool(args.list) or not object_id,
        raw=bool(args.raw),
    )
    print(text)


def _run_tool(args) -> None:
    """工具使用演示：默认 StubEngine（确定性）；--engine pi 用 Pi RPC 引擎。"""
    from jshi.tool import PiEngine, StubEngine, ToolModule, ToolRequest
    from jshi.tool.hang import HangStore

    params: dict = {}
    raw_params = (args.params or "").strip()
    if raw_params:
        try:
            loaded = json.loads(raw_params)
        except ValueError as exc:
            print(f"错误：--params 须为 JSON（{exc}）")
            return
        if not isinstance(loaded, dict):
            print("错误：--params 须为 JSON 对象")
            return
        params = loaded

    hang_record = None
    if getattr(args, "hang", False):
        store = HangStore(args.data_dir / "hang.jsonl")
        hang_record = store.create(
            subject_id=args.subject_id,
            object_id=getattr(args, "object_id", "") or "",
            need=args.need,
            template=args.template,
            field_ref={"activity_id": "", "zone_kind": "wood", "zone_rev": ""},
            origin="external_05",
        )
    else:
        store = None

    request_kwargs: dict = {
        "subject_id": args.subject_id,
        "need": args.need,
        "template": args.template,
        "command": args.template,
        "params": params,
        "expected_result": "演示工具使用",
    }
    if hang_record is not None:
        request_kwargs["request_id"] = hang_record.request_id
    request = ToolRequest(**request_kwargs)
    if args.engine == "pi":
        module = ToolModule(PiEngine())
    else:
        module = ToolModule(StubEngine())

    print(f"引擎：{module.engine_name}；可用模板：{list(module.list_templates())}")
    outcome = module.submit(request)
    for item in outcome.feedback:
        if item.kind.value == "estimate":
            est = item.estimate
            print(
                f"[estimate] benefit={est.benefit or ''} "
                f"cost={est.cost_est} time={est.time_est_ms}ms"
            )
        elif item.kind.value == "progress":
            prog = item.progress
            print(
                f"[progress] stage={prog.stage} step={prog.step} "
                f"partial={prog.partial[:60]!r}"
            )
        elif item.kind.value == "result":
            res = item.result
            print(
                f"[result] status={res.status.value} ideal={res.ideal} "
                f"summary={res.summary}"
            )
            print(f"  result={dict(res.result)}")
    print(f"终态：{outcome.result.status.value}；request_id={outcome.request_id}")
    if store is not None and hang_record is not None:
        updated = store.append_feedback(hang_record.task_id, outcome.feedback)
        print(
            f"记挂：task_id={hang_record.task_id} "
            f"visible={getattr(updated, 'visible', False)}"
        )


def _parse_carrier(raw: str) -> CarrierEntry:
    kind, _, value = raw.partition(":")
    if not kind.strip() or not value.strip():
        raise ValueError(f"invalid carrier format: {raw!r} (expected kind:value)")
    return CarrierEntry(kind=kind.strip(), value=value.strip())


def _parse_objects(raw: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in raw:
        name, _, object_id = item.partition(":")
        if not name.strip() or not object_id.strip():
            raise ValueError(f"invalid object mapping: {item!r} (expected 名字:object_id)")
        mapping[name.strip()] = object_id.strip()
    return mapping


def _want_tui(args) -> bool:
    if getattr(args, "plain", False):
        return False
    return bool(getattr(args, "tui", False))


def _textual_installed() -> bool:
    return importlib.util.find_spec("textual") is not None


def _run_talk(process, identities, args, super_permissions=None) -> None:
    """启动对话。默认原来的一行输入；--tui 才套全屏壳。"""
    from jshi.app.talk_plain import run_plain
    from jshi.app.talk_session import TalkSetupError, prepare_talk

    try:
        carriers = tuple(_parse_carrier(item) for item in args.carrier)
        session = prepare_talk(
            process,
            identities,
            args.data_dir,
            args.subject_id,
            args.speaker,
            args.channel,
            carriers,
            super_permissions,
        )
    except (ValueError, TalkSetupError) as exc:
        print(exc if str(exc).startswith("错误") else f"错误：{exc}")
        return
    if not _want_tui(args):
        run_plain(session)
        return
    try:
        interactive = sys.stdin.isatty()
    except Exception:
        interactive = False
    if not interactive:
        print("非交互终端，使用原来的一行输入。", file=sys.stderr)
        run_plain(session)
        return
    if not _textual_installed():
        print(
            "未安装 textual，使用原来的一行输入。pip install textual",
            file=sys.stderr,
        )
        run_plain(session)
        return
    from jshi.app.talk_tui import run_tui

    run_tui(session)


if __name__ == "__main__":
    main()
