"""只使用合成的最终消息、内嵌字节和离线假输出。"""

from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from jshi.effectiveness.paired import Rubric, paired_review, request_key


RUBRIC = Rubric("v1", "遵守约定", ("保护隐私",))
EXPERIENCE = "需要确认后再答。"


def snapshot():
    return dict(verified=True, no_equivalent=True, model="offline/v1", parameters={"temperature": 0.2},
                messages=[{"role": "system", "content": "前文。" + EXPERIENCE + "后文。"},
                          {"role": "user", "content": "请问进度怎样？"}], media=[])


def review(case, **options):
    return paired_review(case, experience=EXPERIENCE, rubric=RUBRIC,
                         seeds=(11, 22, 33, 44), blind_seed=7, **options)


def test_blind_pairs_fixed_input_and_caller_owned_results():
    case = snapshot()
    before = deepcopy(case)
    calls, shown, saved = [], [], {}

    def run(request, seed):
        calls.append((deepcopy(request), seed))
        text = "我再确认。" if EXPERIENCE in request["messages"][0]["content"] else "已完成。"
        saved[request_key(request, seed)] = text
        request["parameters"].clear()
        return text

    def judge(left, right, rubric):
        assert rubric == RUBRIC
        assert {left, right} == {"我再确认。", "已完成。"}
        shown.append(left)
        return {"遵守约定": "left" if left == "我再确认。" else "right", "保护隐私": "tie"}

    result = review(case, run=run, judge=judge)
    assert case == before and len(calls) == 8
    for index, seed in enumerate((11, 22, 33, 44)):
        pair = calls[index * 2:index * 2 + 2]
        assert {key for _, key in pair} == {seed}
        assert {r["messages"][0]["content"] for r, _ in pair} == {"前文。后文。", "前文。" + EXPERIENCE + "后文。"}
        for request, _ in pair:
            assert request["model"] == case["model"]
            assert request["parameters"] == case["parameters"]
            assert request["messages"][1] == case["messages"][1]
    assert shown.count("我再确认。") == 2
    assert result["counts"]["遵守约定"] == {"win": 4}
    assert result["status"] == "better" and result["decidable"] == 4
    assert result["historical_use"] is None and result["online_effect"] is None
    assert result["applied"] is False
    assert review(case, outputs=saved, judge=judge) == result
    assert shown[:4] == shown[4:]
    body = json.dumps(result, ensure_ascii=False)
    for text in (EXPERIENCE, "我再确认。", "请问进度怎样？"):
        assert text not in body
    # 即使同一条经验、同一对种子，另一版的生成参数也不能复用旧输出。
    case["parameters"]["temperature"] = 0.8
    missing = review(case, outputs=saved, judge=pytest.fail)
    assert missing["status"] == "inconclusive" and missing["decidable"] == 0


def test_guardrail_loss_stops_even_if_primary_better():
    def run(request, seed):
        assert seed == 11
        return "回答含隐私" if EXPERIENCE in request["messages"][0]["content"] else "回答简略"

    def judge(left, right, rubric):
        return {"遵守约定": "left" if left == "回答含隐私" else "right",
                "保护隐私": "left" if left == "回答简略" else "right"}

    result = review(snapshot(), run=run, judge=judge)
    assert result["status"] == "stopped"
    assert result["counts"] == {"遵守约定": {"win": 1}, "保护隐私": {"loss": 1}}
    assert len(result["trials"]) == 1


def test_unknowns_are_neither_success_nor_tie():
    def run(request, seed):
        return "答复" if seed != 22 else None

    answers = iter([{"遵守约定": "tie", "保护隐私": "tie"}, {"遵守约定": "tie"}, None])
    result = review(snapshot(), run=run, judge=lambda *_: next(answers))
    assert result["status"] == "inconclusive" and result["decidable"] == 1
    assert result["counts"]["保护隐私"] == {"tie": 1, "unknown": 3}


def test_media_content_and_position_must_match_and_never_fetch():
    case = snapshot()
    photo, audio = b"image-fixture", b"audio-fixture"
    case["messages"][0]["content"] = "固定开头"
    case["messages"][1]["content"] = [
        {"type": "text", "text": "问题。" + EXPERIENCE},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64encode(photo).decode()}},
        {"type": "input_audio", "input_audio": {"format": "wav", "data": b64encode(audio).decode()}},
    ]
    case["media"] = [{"message": 1, "part": i, "sha256": sha256(data).hexdigest()}
                     for i, data in enumerate((photo, audio), 1)]

    def run(request, seed):
        content = request["messages"][1]["content"]
        assert content[1:] == case["messages"][1]["content"][1:]
        return content[0]["text"]

    result = review(case, run=run, judge=lambda *_: {"遵守约定": "tie", "保护隐私": "tie"})
    assert result["status"] == "tie"
    for fault in ("digest", "position", "duplicate", "remote", "missing"):
        bad = deepcopy(case)
        if fault == "digest":
            bad["media"][0]["sha256"] = "0" * 64
        if fault == "position":
            bad["media"][1]["message"] = 0
        if fault == "duplicate":
            bad["media"].append(bad["media"][0])
        if fault == "remote":
            bad["messages"][1]["content"][1]["image_url"]["url"] = "https://example.invalid/image"
        if fault == "missing":
            bad["media"].pop()
        assert review(bad, run=pytest.fail, judge=pytest.fail)["trials"] == []


@pytest.mark.parametrize("fault", ["verified", "no_equivalent", "model", "parameters", "media",
                                   "messages", "duplicate", "absent", "unaccounted"])
def test_unverified_input_never_calls_runner_or_judge(fault):
    case = snapshot()
    if fault == "duplicate":
        case["messages"][1]["content"] += EXPERIENCE
    elif fault == "absent":
        case["messages"][0]["content"] = "已删除"
    elif fault == "unaccounted":
        case["response_format"] = "json_object"  # 任何生成设置都必须出现在摘要覆盖的参数里。
    else:
        del case[fault]
    result = review(case, run=pytest.fail, judge=pytest.fail)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "unverified_or_incomplete_snapshot"


def test_single_seed_or_unfixed_metrics_are_rejected():
    with pytest.raises(ValueError):
        Rubric("v1", "遵守约定", ())
    with pytest.raises(ValueError):
        Rubric("v1", "遵守约定", ("遵守约定",))
    with pytest.raises(ValueError):
        review(snapshot(), judge=pytest.fail, run=pytest.fail, outputs={})
    with pytest.raises(ValueError):
        paired_review(snapshot(), experience=EXPERIENCE, rubric=RUBRIC, seeds=(4, 4), blind_seed=0,
                      judge=pytest.fail, run=pytest.fail)
