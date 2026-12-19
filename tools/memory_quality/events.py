"""Aggregate event quality, source consistency, result age and retained evidence."""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from statistics import median

from .offline import local, weeks
from .recall import _index, _source


def rank(values, p):
    return round(sorted(values)[math.ceil(len(values) * p) - 1], 2) if values else None


def attributes(meta, times):
    dates = {local(t) for t in meta.get("source_dates", [])}
    links = meta.get("interlocutor_attributions", [])
    supported_or_unknown, outside = set(), set()
    unsupported = unknown = 0
    for link in links:
        time = times.get(link["segment_id"])
        if not time or not dates:
            unknown += 1
            supported_or_unknown.add(link["object_id"])  # Inconclusive links preclude an outside-only verdict.
        elif time in dates:
            supported_or_unknown.add(link["object_id"])
        else:
            unsupported += 1
            outside.add(link["object_id"])
    return len(links), unsupported, unknown, outside - supported_or_unknown


def event_metrics(events, times, start):
    counts = Counter()
    fragments = Counter()
    delay, link_counts, examples = [], [], []
    for e, meta in events:
        created = local(e["create_time"])
        ids = meta.get("refinement", {}).get("source_fragment_ids", [])
        fragments.update(set(ids))
        sources = [local(v) for v in meta.get("source_dates", [])]
        links, outside, unknown, risks = attributes(meta, times)
        link_counts.append(links)
        if sources:
            lag = (created - max(sources)).total_seconds() / 3600
            delay.append(lag)
            counts.update(prior=max(sources) < start, mixed=min(sources) < start <= max(sources),
                          over_day=lag >= 24, negative=lag < 0,
                          spans_day=(max(sources) - min(sources)).total_seconds() >= 86400)
        l1 = (json.loads(e["summaries"]) or {}).get("L1") or ""
        counts.update(events=1, split=e["seal_reason"] == "split", l1=bool(l1.strip()),
                      raw_chars=len(e["content_raw"]), l1_chars=len(l1),
                      missing_dates=not sources, links=links, outside=outside, unknown=unknown,
                      affected=outside > 0, more_than_fragments=links > len(ids),
                      only_outside=len(risks), any_only_outside=bool(risks),
                      visual="【环境观察 " in e["content_raw"], no_action="（动作：无动作）" in e["content_raw"])
        examples.append({"created": created.strftime("%m-%d %H:%M:%S"), "links": links,
                         "outside": outside, "dates": len(sources), "risk_objects": len(risks)})
    return {
        **counts, "distinct_fragments": len(fragments),
        "repeated_fragments": sum(n > 1 for n in fragments.values()),
        "delay_p50": rank(delay, .50), "delay_p95": rank(delay, .95),
        "median_links": median(link_counts) if link_counts else None,
        "largest": max(examples, key=lambda x: x["links"], default=None),
        "samples": [examples[i]["created"] for i in sorted({0, (len(events)-1)//2, len(events)-1})]
                   if examples else [],
    }


def cross_check(events, times, no_actions):
    counts = Counter()
    previous = None
    for e, meta in events:
        dates = {local(v) for v in meta.get("source_dates", [])}
        links = {a["segment_id"] for a in meta.get("interlocutor_attributions", [])}
        noise = sum(times[k] not in dates for k in links & no_actions if dates)
        counts.update(no_action_outside=noise,
                      same_action=noise if "匠石：（动作：无动作）" in e["content_raw"] else 0)
        sources = set(json.loads(e["source_ids"]))
        fragments = set(meta.get("refinement", {}).get("source_fragment_ids", []))
        if previous:
            a, b, c = previous
            if fragments and b and sources.isdisjoint(a) and fragments.isdisjoint(b) and links & c:
                counts["adjacent"] += 1
        previous = sources, fragments, links
    return dict(counts)


def unsupported_objects(events, times):
    # Further exclude any object explicitly named in roles or the event object mapping.
    risks = {}
    for ev, meta in events:
        explicit = {r["role_id"] for r in json.loads(ev["role_list"])}
        explicit.update(meta.get("refinement", {}).get("refinement_objects", {}).values())
        risks[ev["event_id"]] = attributes(meta, times)[3] - explicit
    return risks


def backend(d, start, end, subject, risks):
    counts, levels = Counter(), Counter()
    ages = {"mem0": [], "event": []}
    for row in d.execute("SELECT created_at,items FROM recall_traces WHERE subject_id=?", (subject,)):
        at = local(row["created_at"])
        if not start <= at < end:
            continue
        lanes = set()
        for item in json.loads(row["items"]):
            source = _source(item["event_id"])
            if source not in ages:
                counts["other"] += 1
                continue
            lanes.add(source)
            counts[source] += 1
            if source == "event":
                level = item.get("summary_level") or ""
                levels[level if re.fullmatch("raw|L[0-9]+", level) else "other"] += 1
                counts["object_fact"] += item.get("type") == "object_event_fact"
                if item["event_id"] in risks:
                    counts.update(new_hits=1, flagged=item.get("object_id") in risks[item["event_id"]])
            if item.get("occurred_at"):
                age = (at - local(item["occurred_at"])).total_seconds() / 86400
                ages[source].append(age)
        counts.update(calls=1, dual=len(lanes) == 2)
    return {**counts, "flagged_pairs": sum(map(len, risks.values())), "levels": dict(levels),
            "ages": {k: {"n": len(v), "p50": rank(v, .5), "p95": rank(v, .95),
                         "under7": sum(0 <= x < 7 for x in v), "future": sum(x < 0 for x in v)}
                     for k, v in ages.items()}}


def exposure(db, logs, start, end, subject, event_ids):
    traces = _index(logs, "recall_traces", start, end, Counter())
    complete = {t["run_id"]: t for (owner, _), (_, t) in traces.items()
                if owner == subject and t.get("status") == "completed" and t.get("run_id")}
    loaded = [set(t["recalled_event_ids"]) & event_ids for t in complete.values()]
    cnt = Counter(new_loads=sum(map(len, loaded)), new_turns=sum(map(bool, loaded)),
                  new_distinct=len(set().union(*loaded)))
    for row in db["reflection"].execute(
        "SELECT run_id,activity_id,outcome,stage FROM observations WHERE subject=? AND status='completed'",
        (subject,),
    ):
        tr = complete.get(row["run_id"])
        if not tr or tr["activity_id"] != row["activity_id"]:
            continue
        outcome = json.loads(row["outcome"])
        visible = set(outcome.get("model_visible_ids", []))
        assembly = set(tr["recalled_event_ids"])
        cnt.update(matched=1, pending=row["stage"] == "evaluate", loaded=len(assembly),
                   visible=len(visible), overlap=len(visible & assembly),
                   identical="model_visible_ids" in outcome and visible == assembly,
                   played=outcome.get("delivery_status") == "played")
    by_input = defaultdict(set)
    for (owner, _), (_, trace) in traces.items():
        if owner == subject and trace.get("input_segment_id"):
            by_input[trace["input_segment_id"]].add(trace.get("status"))
    for sid, payload in db["subject"].execute(
        "SELECT segment_id,payload FROM experience_segments WHERE subject_id=?", (subject,)
    ):
        item = json.loads(payload)
        if item["output_kind"] != "external_input" or not start <= local(item["occurred_at"]) < end:
            continue
        states = by_input[sid]
        cue = re.search("记得|记住|忘了|上次|上回|认识我|认得我|我是谁", item.get("text_raw") or "")
        cnt.update(inputs=1, disabled=states == {"disabled"}, completed="completed" in states,
                   mixed=len(states) > 1,
                   cue=bool(cue), cue_completed=bool(cue) and "completed" in states)
    return dict(cnt)


def derived(db, start, end, subject):
    d, s, r = db["events"], db["subject"], db["reflection"]

    def count_created(table):
        rows = d.execute(f"SELECT created_at FROM {table} WHERE subject_id=?", (subject,))
        return sum(start <= local(v) < end for v, in rows if v)

    white = [(e, role) for e, role, t in d.execute(
        "SELECT event_id,role_id,create_time FROM white_painting_entries WHERE subject_id=?", (subject,))
        if start <= local(t) < end]
    tasks = Counter(t for t, at in s.execute(
        "SELECT trigger,created_at FROM activities WHERE subject_id=? AND trigger LIKE 'reflection:%'",
        (subject,)) if start <= local(at) < end)
    insights = r.execute("SELECT COUNT(*) FROM insights WHERE subject=? AND created>=? AND created<?",
                         (subject, start.timestamp(), end.timestamp())).fetchone()[0]
    return {
        "white": len(white), "roles": len({role for _, role in white}),
        "events": len({e for e, _ in white}),
        "portraits": count_created("portrait_summaries"),
        "evidence": count_created("person_experience_evidence"),
        "revisions": count_created("person_experience_revisions"),
        "insights": insights, "evaluated": tasks["reflection:recall_evaluation"],
        "failed": tasks["reflection:failed"], "reprocess": tasks["reflection:recall_reprocessing"],
        "pressure": tasks["reflection:pressure_comparison"], "yielded": tasks["reflection:yield"],
    }


def analyze(db, logs, start, end, events, times, no_actions, subject="stone"):
    return {
        "total": event_metrics(events, times, start),
        "cross": cross_check(events, times, no_actions),
        "weeks": {label: event_metrics([(e, m) for e, m in events if a <= local(e["create_time"]) < b],
                                       times, start) for a, b, label in weeks(start, end)},
        "backend": backend(db["events"], start, end, subject, unsupported_objects(events, times)),
        "exposure": exposure(db, logs, start, end, subject, {e["event_id"] for e, _ in events}),
        "derived": derived(db, start, end, subject),
    }


def render(stats):
    t = Counter(stats["total"])
    lines = [
        "## 长期事件能追溯到什么",
        "",
        "按事件创建时间归周，剔除已删除事件。封存间隔从最后一条来源算到创建，单位为小时，采用最近秩。"
        "其中包含等待材料积累、停机和重试。来源时间取事件的 source_dates。",
        "",
        "| 封存时段 | 事件 | 有 L1 | 含环境观察 | 含无动作 | 间隔 P50 / P95 | ≥24 小时 | 有归属时间不符 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, metrics in [*stats["weeks"].items(), ("**合计**", t)]:
        v = Counter(metrics)
        delay = f"{v['delay_p50']} / {v['delay_p95']}" if v["delay_p50"] is not None else "—"
        lines.append(f"| {label} | {v['events']} | {v['l1']} | {v['visual']} | {v['no_action']} | "
                     f"{delay} | {v['over_day']} | {v['affected']} |")
    lines.extend([
        "",
        f"本期封存事件中 {t['prior']} 条来源全部早于窗口，{t['mixed']} 条跨过起点，"
        f"{t['missing_dates']} 条缺来源时间。事件自身跨度至少一天的有 {t['spans_day']} 条。"
        f"原文共 {t['raw_chars']:,} 字符，L1 共 {t['l1_chars']:,} 字符，"
        f"{t['distinct_fragments']:,} 个不同句标识中有 {t['repeated_fragments']} 个跨事件重复。",
        "",
        "### 对话对象的关联范围",
        "",
        f"逐条把事件的 interlocutor_attributions 段号回连台账，按同一时区精确比较发生时间和来源时间集合。"
        f"共 {t['links']:,} 条关联，{t['outside']:,} 条时间不在集合中，{t['unknown']} 条无法校验。"
        f"{t['more_than_fragments']} 个事件的关联数甚至超过句标识数。"
        f"按事件和对象去重后，{t['any_only_outside']} 个事件含有仅由时间不符的段支持的对象，共 {t['only_outside']:,} 对。"
        "同一对象也可能另有角色或画面证据，不能据此断言认错了人。",
    ])
    if largest := t["largest"]:
        lines.extend(["", f"关联最多的事件创建于 {largest['created']}，有 {largest['dates']} 个来源时刻、"
                      f"{largest['links']} 条对象关联，其中 {largest['outside']} 条发生时间不符。"])
    cross = Counter(stats["cross"])
    lines.extend(["", f"按创建时间排序，{max(0,t['events'] - 1)} 对相邻事件中，有 {cross['adjacent']} 对既不共享"
                  "来源 ID，也不共享句标识，却关联了相同的对话段。"
                  f"时间不符的关联中，{cross['no_action_outside']:,} 个不同的事件与段组合涉及仅含“无动作”的基础正文，"
                  f"其中 {cross['same_action']:,} 个在事件原文中也能找到完全相同的动作句。"])
    b = Counter(stats["backend"])
    lines.extend(["", f"从上述仅有时间不符关联的对象中，再排除角色表或对象映射已有的对象，仍有 {b['flagged_pairs']:,} 对。"
                  f"后端返回本期新建事件 {b['new_hits']} 片次，其中 {b['flagged']} 片次标注的对象落在这个集合内。"
                  "这表明可疑关联已出现在检索结果中，尚无法据此认定该对象最终出现在答复里。"])
    der = stats["derived"]
    lines.extend([
        "", "### 人物与自省的派生记忆", "",
        f"本期新增白描 {der['white']} 条，涉及 {der['events']} 个事件、{der['roles']} 个角色编号。"
        f"新增肖像摘要 {der['portraits']} 条、人物经验依据 {der['evidence']} 条、修订 {der['revisions']} 条。"
        "角色编号可能是同一人的多个身份，白描也不等于已更新的人物经验。",
        "",
        f"自省活动按触发记录分为召回评价 {der['evaluated']}、重新加工 {der['reprocess']}、对照 {der['pressure']}、"
        f"让出 {der['yielded']}、失败 {der['failed']}。自省库仍保留本期创建的经验 {der['insights']} 条。"
        "这些触发不一定属于同一任务，不能合并为评价失败率。",
        "", "## 双路返回的材料有多旧", "",
    ])
    v = Counter(stats["exposure"])
    lines.extend([
        f"REMS 后端有 {b['calls']} 次融合后轨迹，{b['dual']} 次同时返回两路。"
        f"长期路含 {b['object_fact']} 片次对象事实，按展示层级统计为 "
        + ("、".join(f"{k} {n} 片次" for k, n in sorted(b["levels"].items())) or "无记录") + "。"
        "索引层级与展示层级可以不同。按后端返回的 occurred_at 计算距检索的天数，长期事件通常取最早来源，缺失时可回退到创建时间。",
        "",
        "| 来源 | 返回片次 | 可计算 | 7 天内 | P50 天 | P95 天 | 发生在检索之后 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for k, label in [("event", "长期事件"), ("mem0", "Mem0")]:
        a = b["ages"][k]
        lines.append(f"| {label} | {b[k]} | {a['n']} | {a['under7']} | "
                     f"{a['p50'] if a['n'] else '—'} | {a['p95'] if a['n'] else '—'} | {a['future']} |")
    lines.extend([
        "",
        f"按输入段号连接主流程，{v['inputs']} 段外部输入中 {v['disabled']} 段未启用召回、"
        f"{v['completed']} 段有完成记录，出现多种状态的有 {v['mixed']} 段。含“记得、记住、忘了、上次、上回、认识我、认得我、我是谁”"
        f"任一字样的 {v['cue']} 段中，{v['cue_completed']} 段完成召回。字面筛查只用于定位，无法确定是否应召回。",
        "",
        f"主流程在 {v['new_turns']} 轮装入了本期创建的长期事件，共 {v['new_loads']} 片次、{v['new_distinct']} 个不同事件。"
        "后端调用还可能来自补查或自省，不能与主流程轮数相除。",
        "",
        f"用运行编号与活动编号同时对照自省库仍保留的完成轮，共 {v['matched']} 轮，其中 {v['pending']} 轮处于待评价阶段。"
        f"装入 {v['loaded']} 片次，模型可见 {v['visible']} 片次，交集 {v['overlap']} 片次，"
        f"{v['identical']} 轮两集合完全一致。{v['played']} 轮有已播标记。"
        "这个子样本能核对请求材料，无法证明回复引用了哪些记忆。",
    ])
    return "\n".join(lines)
