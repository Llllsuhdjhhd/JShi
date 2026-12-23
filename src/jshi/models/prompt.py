"""HTTP 认知提示：稳定内容进 system，本轮材料进 user。"""

from __future__ import annotations

from jshi.capabilities import SCREEN_AVATAR_RULE
from datetime import datetime
from typing import Any, Mapping, Sequence

from jshi.models.base import ModelRequest, ModelSpeaker


def is_name_ambiguous(reason: str) -> bool:
    return (reason or "").startswith("ambiguous_names")


def _identity_opening(summary: str) -> str:
    """组装身份一行。来源用逗号，并接上「以谁的身份回应」。"""
    text = (summary or "").strip()
    if text.startswith("你是"):
        text = text[2:].lstrip()
    text = text.replace("；来源：", "，来源：")
    display = text if text.startswith("你是") else f"你是{text}"
    if display.endswith("。"):
        display = display[:-1]
    rest = display[2:] if display.startswith("你是") else display
    name = rest.split("，")[0].split("；")[0].strip() or "自己"
    return f"{display}。你以{name}的身份回应对方，不是在讨论、也不是评审。"


def _ambiguous_speaker_note(speaker: ModelSpeaker) -> str:
    aliases = tuple(item.strip() for item in speaker.aliases if item and item.strip())
    if aliases:
        who = f"当前这一位别名：{'、'.join(aliases)}。"
    else:
        who = "当前先按这一位。"
    return f"此名字有多份档案，未消歧。{who}不要当成世界上只有这一个人。"


def _is_cognition(request: ModelRequest) -> bool:
    return bool((request.system_extra or "").strip()) or request.purpose == "subject_activity"


_WEEKDAYS = "一二三四五六日"


def _now_label(now: datetime | None) -> str:
    """把“现在”渲染成本地时间锚点，供模型推算“今天 / 昨天”。"""
    if now is None:
        return ""
    local = now.astimezone() if now.tzinfo is not None else now
    return (
        f"【当前时间】{local:%Y-%m-%d %H:%M}"
        f"（周{_WEEKDAYS[local.weekday()]}）"
    )


# --------------------------------------------------------------------------- #
# 相对时间标签（只改提示词里怎么显示，不动存储的精确时间）
#
# 分档：<1 小时按分钟；<72 小时按小时；<30 天按天；<1 年按周/月；更早按年。
# 这些都是「只影响提示词显示」的魔法数，可整段替换而不动任何存储。
# --------------------------------------------------------------------------- #


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _as_aware(value: datetime) -> datetime:
    """无时区按本地墙钟；已有时区保持原样。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=_local_tz())
    return value


def relative_time_label(
    raw: object,
    *,
    now: datetime | None = None,
) -> str:
    """把发生时间渲染成相对标签（「5分钟前」「3小时前」「1周前」「2个月前」）。

    只用于提示词显示；精确时间仍存在存储里（回忆的 ``occurred_at``、块的 ``at``）。
    时间落在未来时退回绝对标签；无法解析则空串。
    不带时区的时间按**本地**算（记忆后端 REMS 存的是本地墙钟），不要当成 UTC。
    """
    if not raw:
        return ""
    if isinstance(raw, datetime):
        value = raw
    else:
        try:
            value = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return ""
    anchor = now or datetime.now().astimezone()
    value = _as_aware(value)
    anchor = _as_aware(anchor)
    minutes = (anchor - value).total_seconds() / 60.0
    if minutes < 0:
        return _time_label(value)
    if minutes < 60:
        # 1 小时内按分钟报；不足 1 分钟也算 1 分钟，不出「0分钟前」。
        return f"{max(1, int(minutes))}分钟前"
    if minutes < 120:
        return "1小时前"
    if minutes < 72 * 60:
        hours = minutes / 60.0
        if hours < 3:
            return "2小时前"
        if hours < 6:
            return "3小时前"
        if hours < 24:
            return "半天前"
        if hours < 48:
            return "1天前"
        return "2天前"
    days = minutes / (60 * 24)
    if days < 2:
        return "1天前"
    if days < 30:
        # 天档到 3 周：按「就近的档位」报，不编造精确天数
        if days < 4:
            return "3天前"
        if days < 6:
            return "5天前"
        if days < 12:
            return "1周前"
        if days < 19:
            return "2周前"
        return "3周前"
    if days < 60:
        return "1个月前"
    if days < 120:
        return "2个月前"
    if days < 240:
        return "半年前"
    if days < 400:
        return "1年前"
    years = days / 365.0
    return f"{max(2, int(round(years)))}年前"


def _time_label(raw: object) -> str:
    """把发生时间渲染成紧凑的本地时间标签（无则空）。

    接受 ``datetime`` 或 ISO 字符串。
    """
    if not raw:
        return ""
    if isinstance(raw, datetime):
        value = raw
    else:
        try:
            value = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return ""
    local = _as_aware(value).astimezone()
    return f"{local:%Y-%m-%d %H:%M}"


def format_memory_line(
    content: str,
    *,
    label: str = "",
    object_role: str | None = None,
    historical_interlocutors: tuple[str, ...] = (),
    occurred_at: object = None,
    now: datetime | None = None,
) -> str:
    """人格/组装侧回忆一行：可选 ``[时间]（名字）正文``；时间是相对标签。"""
    text = (content or "").strip()
    if not text:
        return ""
    when = relative_time_label(occurred_at, now=now)
    name = (label or "").strip()
    role_label = {
        "interlocutor": "本轮对话对象",
        "involved": "本轮涉及对象",
    }.get(object_role or "")
    tags: list[str] = []
    past = tuple(dict.fromkeys(item.strip() for item in historical_interlocutors if item and item.strip()))
    if past:
        tags.append(f"历史对话对象：{'、'.join(past)}")
    if name:
        tags.append(f"{role_label}：{name}" if role_label else name)
    if when and tags:
        return f"[{when}]（{'；'.join(tags)}）{text}"
    if when:
        return f"[{when}]{text}"
    if tags:
        return f"（{'；'.join(tags)}）{text}"
    return text


STIMULUS_SPEECH = "speech"
STIMULUS_IDLE = "idle"


def format_turn_input(label: str, text: str, *, stimulus: str = STIMULUS_SPEECH) -> str:
    """【本轮】/【此时的输入】正文。闲时直写时间流过，不写成「名字：原话」。"""
    name = (label or "").strip() or "对方"
    if stimulus == STIMULUS_IDLE:
        return "自主审视，没有对方新发言；实际来源与间隔以本轮唤起材料为准。可结合【当前环境场】顶部的“现场清晰度”与未解疑问，判断是否需要自然主动打招呼、了解眼前处境，或保持安静观察。"
    return f"{name}：{text}"


def build_system(request: ModelRequest, *, model_name: str = "") -> str:
    from jshi.simplified import LANGUAGE_RULE
    if request.purpose == 'introspection' and request.cognition_mode == 'recall_inquiry':
        # 独立调查只使用事发时的材料，当前日期、承诺与能力不参加判断。
        return request.system_extra.strip() + '\n\n【文字规范】\n' + LANGUAGE_RULE
    language = LANGUAGE_RULE
    if request.purpose in {'subject_activity', 'voice_jev', 'voice_jev_entry', 'voice_jev_prepare', 'voice_jev_handoff', 'voice_jev_reply'}:
        language += '\n' + REPLY_LANGUAGE_RULE
    capability = ''
    if request.purpose in {'subject_activity', 'introspection', 'reflection', 'write_zone', 'voice_preparation'} or request.purpose.startswith('voice_jev'):
        from jshi.capabilities import describe
        capability = '\n\n【当前部署的身份与能力】\n' + describe(request)
    if request.purpose == 'subject_activity':
        capability += '\n\n' + RESULT_EVIDENCE_RULE
    # The minute-level time changes every turn; keeping it last lets the fixed rules hit the prefix cache.
    now_label = _now_label(request.now) if _is_cognition(request) else ''
    system = _build_system(request)
    # Render for the selected provider so a fallback does not inherit another model's example.
    if request.purpose == 'voice_jev_entry' and model_name.lower().split('/')[-1].startswith('deepseek-'):
        from jshi.voice.jev_prompts import with_deepseek_front_example
        system = with_deepseek_front_example(system)
    return (system + capability + '\n\n【文字规范】\n' + language
            + ('\n\n' + now_label if now_label else ''))


REPLY_LANGUAGE_RULE = (
    '对外回答和过渡语沿用当前交谈对象明确约定的回应语言。对方换语言提问或更换话题，本身不撤回约定；'
    '按原话区分本次翻译和持续交谈，直到约定结束或对方另有要求。'
)


RESULT_EVIDENCE_RULE = (
    '【结果依据与当前交往】\n'
    '工具事件是内部事项变化，不是用户再次发言或再次授权。按对应事项交代结果、询问必要信息或暂缓；本轮工具事件回报仅交代、必要询问或暂缓，不通过use_tool发起执行或重试；已有计划由工具调度推进，不承诺本轮没有发起的后续操作。'
    '对应人物有应交代的新结果且程序提供当前交付机会时，主动交代有效结果，不以没有新的人物发言为由等待追问；语音仍结合现场避免打断，文字定向回报不要求对方再次开口。'
    '执行返回与目标达成分开：有结果核验时按核验说明已经做到的部分，未核验不能仅凭成功话术宣称已创建或已写入。'
    '交付文件须保留可定位的实际保存路径，不能用“产物目录”等概称替代；说明当前写入的范围，不把一次写入说成持续记录。'
    '任务成功或结果可用只说明状态，不能代替结果正文。具体数值、日期及结论须有本次提供的对应来源；'
    '自己的旧回答、承诺、未开口事项及片场摘要不是独立核实依据。没有结果正文时不凭常识补齐，不把旧结果当当前结果。'
    '本轮未追问的旧任务不挤占当前交往；先回答本轮问题。确需交付时使用已有正文并核对对象与时间，'
    '缺少依据则按本轮能力核查或如实保留缺口，不能虚构已查、已完成或承诺没有后续执行的操作。'
)


def _build_system(request: ModelRequest) -> str:
    if not _is_cognition(request):
        return _short_system(request)
    parts: list[str] = []
    extra = (request.system_extra or "").strip()
    if extra:
        parts.append(extra)
    state = request.subject_state
    commitments = [
        str(item).strip() for item in state.commitments if str(item).strip()
    ]
    if commitments:
        parts.append("【承诺】\n" + "\n".join(commitments))
    boundaries = _texts_of_kind(request.context, "boundary")
    if boundaries:
        parts.append("【边界】\n" + "\n".join(boundaries))
    governing = tuple(getattr(request, "governing_rules", ()) or ())
    if governing:
        parts.append("【附加规则】\n" + "\n".join(f"- {rule}" for rule in governing))
    return "\n\n".join(parts)


def build_user(request: ModelRequest) -> str:
    if request.purpose == 'introspection' and request.cognition_mode == 'recall_inquiry':
        import json
        from jshi.reflection.inquiry_prompt import render
        return render(json.loads(request.input_text))
    body = _build_user_body(request)
    if request.wake_context:
        body = "【本轮唤起·不是人物原话】\n" + request.wake_context + "\n\n" + body
    if request.purpose == 'subject_activity':
        if request.current_place_note:
            body += '\n\n【与本轮原话同期的地点依据】\n' + request.current_place_note
        body += '\n\n' + result_material_note(bool((request.tool_input or '').strip()))
    prepared = getattr(request, 'preparation_context', '')
    if prepared:
        body += '\n\n【提前准备·未交付·可推翻】\n' + prepared
    note = getattr(request, "transport_context", "")
    return f"{note}\n\n{body}" if note else body


def result_material_note(has_tool_material: bool) -> str:
    status = ('本次已载入【工具相关】，逐项区分状态记录与实际结果正文。' if has_tool_material else
              '本次没有载入【工具相关】正文；不表示工具没执行或没有结果。')
    return '【本轮结果材料范围】\n' + status + '不能从任务摘要或自己的旧承诺补造结果；已说出不等于结果已核实。'


def interaction_scene_text(scene: str, cognition_mode: str) -> str:
    note = ('这是此前的交往，结合本次现场与实际交付，判断有什么值得延续。'
            if cognition_mode == 'initiative' else '结合本批原话与当时的观察，核对先前理解。')
    return f'【交往片场】\n{scene}\n{note}'


def _build_user_body(request: ModelRequest) -> str:
    if request.purpose == 'introspection' and request.cognition_mode == 'situation_review':
        return '【我的认识过程】\n' + request.input_text
    persona = (getattr(request, "persona_user_text", "") or "").strip()
    if persona:
        return persona
    if not _is_cognition(request):
        return request.input_text
    internal_tool = any(item.get('source') == 'tool' for item in request.input_items)
    speaker = None if internal_tool else request.speaker
    label = speaker.label.strip() if speaker and speaker.label.strip() else "对方"
    parts: list[str] = ([] if request.cognition_mode == "initiative" or internal_tool else [f"【说话人】{label}"])
    if speaker is not None and speaker.reason == "voice_scene":
        parts.append("这是现场观察，没有唯一说话人；按语音现场各段证据理解，不要求先确定一个对象，不把现场拟人。")
    elif (speaker is not None and speaker.reason == "voice_unknown" and request.input_items
          and all(item.get("source") == "text" for item in request.input_items)):
        parts.append("文字输入，发言者身份未确认。")
    elif speaker is not None and speaker.reason == "voice_unknown":
        parts.append("声音姓名尚未明确，可按临时对象延续本会话交往；正常聊天不要求先报姓名，不重复追问。只使用有明确归属的经历。")
    elif speaker is not None and is_name_ambiguous(speaker.reason):
        parts.append(_ambiguous_speaker_note(speaker))
    elif speaker is not None and speaker.status != "confirmed":
        parts.append(f"档案暂定，无冲突按此人说话，不要问你是{label}吗。")
    segments = _segments(request.context, now=request.now)
    if segments:
        parts.append(
            "【活跃区】\n"
            + "\n".join(
                _render_ref(sid, slabel, text, time_label)
                for sid, slabel, text, time_label in segments
            )
        )
    parts.extend(_texts_of_kind(request.context, "pending_scene"))
    for scene in _texts_of_kind(request.context, 'jev_scene'):
        parts.append(interaction_scene_text(scene, request.cognition_mode))
    memories = _memories(
        request.context,
        {text for _sid, _slabel, text, _time in segments},
        now=request.now,
    )
    if memories:
        parts.append(
            "【回忆】\n"
            + "\n".join(
                _render_ref(mid, mlabel, text, time_label)
                for mid, mlabel, text, time_label in memories
            )
        )
    portraits = _person_portraits(request.context)
    if portraits:
        parts.append(
            "【人物肖像·可修订】\n这是过往白描形成的描述，需以本轮信息为准。\n"
            + "\n".join(portraits)
        )
    experiences = _person_experiences(request.context)
    if experiences:
        parts.append(
            "【人物相处经验·可修订】\n"
            "这是基于过往事件形成的相处认识，不是具体往事或此人的绝对事实。"
            "以本轮明确请求为先，只在相关情境使用，不要自动套用旧偏好。\n"
            + "\n".join(experiences)
        )
    extra = (getattr(request, "tool_input", "") or "").strip()
    if extra:
        parts.append(extra)
    # tool_hot_state 已并入【工具相关】（tool_input）；保留读取以免旧请求丢字段。
    hot = (getattr(request, "tool_hot_state", "") or "").strip()
    if hot and "【工具相关】" not in extra:
        parts.append(hot)
    if request.input_items:
        from jshi.core.main_input import render_inputs
        turn = render_inputs(request.input_items, evidence_refs=(request.situation_refs or {}).get('feedback_evidence', ()))
    else:
        turn = format_turn_input(label, request.input_text, stimulus=getattr(request, "stimulus", STIMULUS_SPEECH))
    parts.append("【本轮】\n" + turn)
    return "\n".join(parts)


def _short_system(request: ModelRequest) -> str:
    state = request.subject_state
    lines: list[str] = []
    if (state.identity_summary or "").strip():
        lines.append(state.identity_summary.strip())
    if (state.current_stance or "").strip():
        lines.append(f"当前立场：{state.current_stance.strip()}")
    return "\n".join(lines)


def _texts_of_kind(context: Sequence[Mapping[str, Any]], kind: str) -> list[str]:
    texts: list[str] = []
    seen: set[str] = set()
    for item in context:
        if str(item.get("kind") or "") != kind:
            continue
        content = str(item.get("content") or "").strip()
        if not content or content in seen:
            continue
        seen.add(content)
        texts.append(content)
    return texts


def _render_ref(ref_id: str, label: str, text: str, time_label: str = "") -> str:
    prefix = ref_id
    if time_label:
        prefix = f"{ref_id}[{time_label}]"
    if label:
        return f"{prefix}（{label}）：{text}"
    return f"{prefix}：{text}"


def _segments(
    context: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> list[tuple[str, str, str, str]]:
    for item in context:
        if item.get("kind") != "active_zone_refs":
            continue
        rows: list[tuple[str, str, str, str]] = []
        seen_ids: set[str] = set()
        for row in item.get("segments") or ():
            if not isinstance(row, dict):
                continue
            segment_id = str(row.get("id") or "").strip()
            text = str(row.get("text") or "").strip()
            segment_label = str(row.get("label") or "").strip()
            time_label = relative_time_label(row.get("occurred_at"), now=now)
            if (
                not segment_id
                or not text
                or segment_id.startswith("context-v")
                or segment_id in seen_ids
            ):
                continue
            seen_ids.add(segment_id)
            rows.append((segment_id, segment_label, text, time_label))
        return rows
    return []


def _memories(
    context: Sequence[Mapping[str, Any]],
    segment_texts: set[str],
    *,
    now: datetime | None = None,
) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    seen_ids: set[str] = set()
    for item in context:
        kind = str(item.get("kind") or "")
        source = str(item.get("source") or "")
        if kind != "recall_excerpt" and source != "memory":
            continue
        memory_id = str(item.get("id") or "").strip()
        text = str(item.get("content") or "").strip()
        memory_label = str(item.get("label") or "").strip()
        time_label = relative_time_label(item.get("occurred_at"), now=now)
        if not memory_id or not text or text in segment_texts or memory_id in seen_ids:
            continue
        seen_ids.add(memory_id)
        rows.append((memory_id, memory_label, text, time_label))
    return rows


def _person_experiences(context: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in context:
        if item.get("source") != "person_experience":
            continue
        content = str(item.get("content") or "").strip()
        if content:
            lines.append(f"{item.get('label') or item.get('object_id') or '对话对象'}：{content}")
    return lines


def _person_portraits(context: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in context:
        if item.get("source") != "person_portrait":
            continue
        content = str(item.get("content") or "").strip()
        if content:
            lines.append(f"{item.get('label') or item.get('object_id') or '对话对象'}：{content}")
    return lines


