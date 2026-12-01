"""05 的"写场 skill"：把本轮回复与材料整理成下一份现场/片场（独立于回复调用）。

- 木头：产出整份 ``rewritten_context``（整份重写，D-009）。
- 人格（苏西坡/斯密斯）：产出 ``edit``（块级增/删/改），由程序再追加本轮输入与回复。
- 与 ``CognitionSkill``（回复调用）分开：本 skill 只写场，不产出回复、不做对象确认、不召回。

用法：``WriteZoneSkill(base_model)``，作为主流程的 ``write_zone``（仍是 ModelPort）。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping

from jshi.models import ModelPort, ModelRequest, ModelResponse
from jshi.models.schema_check import validate

from .base import Skill, SkillError, parse_json_object
from jshi.core.scene_updates import SCENE_WRITE_READING

# 木头写场 schema：整份重写。
WOOD_WRITE_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "properties": {
        "rewritten_context": {"type": "string", "minLength": 1},
    },
    "required": ["rewritten_context"],
    "additionalProperties": False,
}

# 木头写场指令：整份重写当前现场。
WOOD_WRITE_INSTRUCTION = '''
【写场 · 主认知片场】
更新匠石自己的经历记录，让下一轮能接上当时发生了什么、自己做到了哪一步。

你在 user 里看到：
- 【上一份主认知片场】：此前已保存的经历；
- 【本次合批整理的输入输出】：若提供，这份时间线可能含多轮输入和回应；一起整理，和本轮原话、回应有重复时只记一次。准备说与已播出、未开口严格区分；
- 【本轮原话】：本轮收到的内容，结合人物归属和上下文判断说给谁；
- 【你的回应】：本轮生成的回应（若有）。标为“我准备说”的内容按准备记录；实际播到哪里，以播放记录为准；
- 【未说出口】：本轮须留下、未对对象说的明确事项（若有，应写成「（未开口）…」进现场）；
- 【本轮新回忆】：这一轮新想起来的旧片段；
- 对方是谁：见 user 的【说话人】。

重写目标：
1. 在上一份片场上补入新进展和相关回忆，保留仍有用的事实与未完事项。同一件事只记一次。
2. 「（未开口）…」保留时不要改成「我说」。用连贯叙述点明已知的说话人，身份未定就保留未定，勿另加人物标签。依据实际交付或后续进展，收起已经说开、办完或过时的事项。
3. 人物归属以本轮原话及归属说明为据，已有承诺保留原意。回忆归属不清时，保留疑点。
4. 片场不超过 {active_zone_chars} 字。沿用本轮文风。{style_instruction}

rewritten_context 填一个字符串，写入更新后的完整片场；段落在同一字符串内用 JSON 换行转义。
'''


def _to_write_response(data: Mapping[str, Any], model: str) -> ModelResponse:
    """把模型 JSON 映射为写场 ``ModelResponse``（木头整份 / 人格 edit）。"""
    rewritten = str(data.get("rewritten_context") or "").strip()
    edits = tuple(
        item
        for item in (data.get("edit") or ())
        if isinstance(item, Mapping)
    )
    return ModelResponse(
        model=model,
        rewritten_context=rewritten,
        zone_edit=edits,
    )


class WriteZoneSkill(Skill[ModelResponse]):
    """05 写场 skill：独立产出下一份现场/片场，失败降级为空写场结果。

    用法：``WriteZoneSkill(base_model)``，作为主流程的 ``write_zone``（仍是 ModelPort）。
    """

    name = "write_zone"
    instruction = WOOD_WRITE_INSTRUCTION + '\n' + SCENE_WRITE_READING
    schema: Mapping[str, Any] = WOOD_WRITE_SCHEMA

    def __init__(
        self,
        model: ModelPort,
        *,
        version: str = "v1",
    ) -> None:
        super().__init__(model, version=version)

    def parse(self, data: Mapping[str, Any]) -> ModelResponse:
        return _to_write_response(data, model=self.model_tag)

    def run(self, request: ModelRequest) -> ModelResponse:
        schema = self.output_schema(request)
        req = replace(
            request, system_extra=self.system_extra(request),
            output_schema=schema, json_output=True,
        )
        raw = self._model.generate(req)
        raw_text = raw.text or ""
        try:
            data = parse_json_object(raw_text)
        except SkillError:
            return self._fallback(raw_text)
        required = schema.get("required", ())
        if required:
            try:
                validate(data, schema)
            except ValueError as exc:
                return self._fallback(raw_text, f"write_zone_{exc}")
        if "rewritten_context" in required and not data["rewritten_context"].strip():
            return self._fallback(raw_text, "write_zone_blank_rewritten_context")
        return self.parse(data).with_raw(raw_text)

    def _fallback(self, raw_text: str, reason: str = "write_zone_non_json") -> ModelResponse:
        # 写场解析失败：交空写场结果（木头沿用上一份 / 人格片场不动），不挡回复。
        meta: dict[str, str] = {"skill_fallback": reason}
        preview = (raw_text or "")[:120]
        if preview:
            meta["raw_preview"] = preview
        return ModelResponse(
            model=self.model_tag,
            metadata=meta,
            rewritten_context="",
            zone_edit=(),
        ).with_raw(raw_text)
