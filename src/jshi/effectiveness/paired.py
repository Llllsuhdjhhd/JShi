"""单条经验的离线配对盲评。仅处理调用方提供的最终请求和输出，无模型或存储入口。"""

from __future__ import annotations

from base64 import b64decode
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from random import Random


@dataclass(frozen=True)
class Rubric:
    """各项均按“哪一侧更好”评价，任一约束变差即停止。"""

    version: str
    target: str
    guardrails: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.guardrails, tuple) or not self.guardrails:
            raise ValueError("须预先指定至少一项不得恶化的指标")
        labels = (self.target, *self.guardrails)
        if (not all(isinstance(v, str) and v.strip() for v in (self.version, *labels))
                or len(set(labels)) != len(labels)):
            raise ValueError("须指定评价版本及互不重复的指标")


def request_key(request: dict, seed: int) -> str:
    """已有输出按最终消息、模型、完整生成参数和本次配对种子关联。"""
    raw = json.dumps([seed, request], ensure_ascii=False, sort_keys=True,
                     allow_nan=False, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


def _media_digest(part):
    if part["type"] == "image_url":
        header, _, data = part["image_url"]["url"].partition(",")
        if not (header.startswith("data:image/") and header.endswith(";base64")):
            raise ValueError("图片须为固定的内嵌快照")
    elif part["type"] == "input_audio" and part["input_audio"]["format"]:
        data = part["input_audio"]["data"]
    else:
        raise ValueError("不能复原该媒体")
    if not data:
        raise ValueError("缺少媒体内容")
    return sha256(b64decode(data, validate=True)).hexdigest()


def _requests(snapshot: dict, experience: str) -> tuple[dict, dict]:
    """只删除唯一的原文片段。其余消息、媒体位置、模型和参数原样保留。"""
    if set(snapshot) != {"verified", "no_equivalent", "messages", "model", "parameters", "media"}:
        raise ValueError("请求字段不完整或存在无法原样复现的附加设置")
    if snapshot["verified"] is not True or snapshot["no_equivalent"] is not True:
        raise ValueError("尚未核实最终请求或排除其他同义材料")
    original = deepcopy({k: snapshot[k] for k in ("messages", "model", "parameters")})
    if (not isinstance(experience, str) or not experience.strip()
            or not isinstance(original["model"], str) or not original["model"].strip()
            or not isinstance(original["parameters"], dict) or "seed" in original["parameters"]
            or not isinstance(original["messages"], list) or not isinstance(snapshot["media"], list)):
        raise ValueError("缺少可复现输入，配对种子须单独提供")
    request_key(original, 0)  # 确认参数和消息可完整序列化。
    without = deepcopy(original)
    found = False
    media = {}
    for i, message in enumerate(without["messages"]):
        if (set(message) - {"role", "content", "name"} or not isinstance(message["role"], str)
                or not message["role"].strip()):
            raise ValueError("无法复原消息角色或附加内容")
        content = message["content"]
        if isinstance(content, str):
            fields = [(message, "content")]
        elif isinstance(content, list):
            fields = []
            for j, part in enumerate(content):
                if part["type"] == "text":
                    fields.append((part, "text"))
                else:
                    media[i, j] = _media_digest(part)
        else:
            raise ValueError("无法复原最终消息")
        for obj, key in fields:
            text = obj[key]
            if not isinstance(text, str):
                raise ValueError("缺少文本块原文")
            if experience in text:
                if found or text.find(experience) != text.rfind(experience):
                    raise ValueError("相同经验重复出现")
                found = True
                obj[key] = text.replace(experience, "", 1)
    links = {(m["message"], m["part"]): m["sha256"] for m in snapshot["media"]}
    if (len(links) != len(snapshot["media"]) or links != media
            or any(type(i) is not int or type(j) is not int for i, j in links)):
        raise ValueError("媒体内容或消息关联不符")
    if not found:
        raise ValueError("没有找到经验原文")
    return original, without


def paired_review(
    snapshot: dict, *, experience: str, rubric: Rubric, seeds: Sequence[int], blind_seed: int,
    judge: Callable[[str, str, Rubric], Mapping[str, str | None] | None],
    run: Callable[[dict, int], str | None] | None = None,
    outputs: Mapping[str, str] | None = None,
) -> dict:
    """比较固定最终请求中有无一段经验的输出，绝不重新检索。

    snapshot 的 verified 和 no_equivalent 须由调用方核实。messages 是最终消息，
    model 指定固定模型版本，parameters 含除配对种子外的全部生成设置。media
    逐项给出从零起算的 message 和 part 以及内嵌图片或音频原始字节的 sha256。
    纯文本也须明确给空列表。

    传入可信的本地离线 run(request, seed)，或按 request_key 索引的已有文本。
    独立 judge(left, right, rubric) 对每项返回 left、right、tie 或 None。
    报告仅保留请求摘要和盲评结果。结果是本组试验的方向，不作显著性推断。
    """
    seeds = tuple(seeds)
    if ((run is None) == (outputs is None) or not isinstance(rubric, Rubric)
            or type(blind_seed) is not int or len(seeds) < 2
            or not all(type(s) is int for s in seeds) or len(set(seeds)) != len(seeds)):
        raise ValueError("须指定一种离线输出来源、盲排种子和至少两个不同的配对种子")
    labels = (rubric.target, *rubric.guardrails)
    report = dict(scope="offline_fixed_request", rubric=asdict(rubric), stop_on="any_guardrail_loss",
                  seeds=list(seeds), blind_seed=blind_seed, trials=[], status="inconclusive",
                  historical_use=None, online_effect=None, applied=False, decidable=0)
    try:
        pair = _requests(snapshot, experience)
    except (KeyError, TypeError, AttributeError, ValueError):
        return {**report, "reason": "unverified_or_incomplete_snapshot"}

    rng = Random(blind_seed)
    # 奇数轮时随机选择多出现的一侧。生成顺序独立于展示顺序。
    sides = [0, 1] * (len(seeds) // 2)
    if len(seeds) % 2:
        sides.append(rng.randrange(2))
    rng.shuffle(sides)
    totals = {label: Counter() for label in labels}
    for seed, side in zip(seeds, sides):
        keys = [request_key(request, seed) for request in pair]
        responses = [None, None]
        for index in rng.sample((0, 1), 2):
            responses[index] = (run(deepcopy(pair[index]), seed) if run is not None
                                else outputs.get(keys[index]))
        verdict = None
        if all(isinstance(text, str) and text.strip() for text in responses):
            verdict = judge(responses[side], responses[1 - side], rubric)
        scores = {}
        for label in labels:
            value = verdict.get(label) if isinstance(verdict, Mapping) else None
            if value in ("left", "right"):
                result = "win" if value == ("left", "right")[side] else "loss"
            else:
                result = "tie" if value == "tie" else "unknown"
            scores[label] = result
            totals[label][result] += 1
        report["trials"].append(dict(seed=seed, with_key=keys[0], without_key=keys[1],
                                     with_side=("left", "right")[side], scores=scores))
        report["decidable"] += "unknown" not in scores.values()
        if any(scores[key] == "loss" for key in rubric.guardrails):
            report["status"] = "stopped"
            break
    report["counts"] = {key: dict(counts) for key, counts in totals.items()}
    if report["status"] != "stopped" and report["decidable"] == len(seeds):
        target = totals[rubric.target]
        if target["win"] and target["loss"]:
            report["status"] = "mixed"
        else:
            report["status"] = "better" if target["win"] else "worse" if target["loss"] else "tie"
    return report
