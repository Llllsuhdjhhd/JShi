"""Trace ledger material to the two stores. No writes, model calls or object deserialization."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from types import SimpleNamespace

from jshi.experienceledger import OutputKind
from jshi.memorycontrol.inprocess import _experience_text

from .offline import local, weeks


def category(item):
    delivery = (item.get("state_delta") or {}).get("delivery")
    if item["output_kind"] == "subject_reply":
        return {"planned_audio": "计划播音", "played": "确认播出"}.get(delivery, "其他回复")
    return {"subject_state": "主体状态", "external_input": "外部输入"}.get(item["output_kind"], "其他经历")


def base_text(item):
    """Use the project's actual planned-speech and action filtering before media enrichment."""
    segment = SimpleNamespace(**item)
    segment.output_kind = OutputKind(segment.output_kind)
    return _experience_text(segment, "匠石")


def fragments(item, text):
    # JShi_memory_old_days/src/rems/services/metabolism_service.py::_new_buffer_items
    # Only the unmodified base text is knowable here. Added visual lines do not shift the prefix.
    cursor = 0
    for part in re.split(r"(?<=[。！？；!?\n])", text):
        sentence = part.strip()
        if sentence:
            offset = text.index(sentence, cursor)
            cursor = offset + len(sentence)
            payload = [item["subject_id"], item.get("source_ids") or [item["segment_id"]], offset, sentence]
            yield hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def point_map(points):
    """Scan fixed literal UUID fields of the local format, never unpickle point blobs."""
    result = {}
    key = re.compile(rb"\x8c\x0crems_segment\x94\x8c\x24([a-f0-9-]{36})\x94")
    mid = re.compile(rb"\x8c\x02id\x94\x8c\x24([a-f0-9-]{36})\x94")
    for (blob,) in points.execute("SELECT point FROM points"):
        keys, ids = key.findall(blob), mid.findall(blob)
        if len(keys) != 1 or len(ids) != 1 or keys[0].decode() in result:
            raise ValueError("Mem0 点记录格式不兼容或存在重复段，不能据此判定覆盖")
        result[keys[0].decode()] = ids[0].decode()
    return result


def replay_evidence(db, pending, points):
    """Count prior visual attachments that today's delivery gate would skip on retry."""
    v = db["vision"]
    messages = {i: body for i, body in db["history"].execute(
        "SELECT memory_id,new_memory FROM history WHERE event='ADD'")}
    matches = []
    for item in pending:
        mid = points.get(item["segment_id"])
        if mid is None or "【环境观察 " not in (messages.get(mid) or ""):
            continue
        # VisionStore.description_delivered tests the subject and description across snapshots.
        rows = v.execute("""
            SELECT DISTINCT s.description, s.reason,
              EXISTS(SELECT 1 FROM snapshots other JOIN delivered d ON d.snapshot=other.id
                     WHERE d.subject=s.subject AND other.description=s.description) AS delivered
            FROM snapshots s JOIN bindings b ON b.snapshot=s.id AND b.subject=s.subject
            WHERE s.subject=? AND b.source_id IN (SELECT value FROM json_each(?))
        """, (item["subject_id"], json.dumps(item["source_ids"]))).fetchall()
        if rows and all(done and reason != "local_detection" and desc and desc in messages[mid]
                        for desc, reason, done in rows):
            matches.append(item["sequence"])
    return {"visual_conflicts": len(matches), "first_possible": min(matches, default=None)}


def audit_ingests(db, subject, namespace=None):
    reasons = Counter()
    for (payload,) in db.execute("SELECT payload FROM experience_ingest WHERE subject_id=?", (subject,)):
        rec = json.loads(payload)
        if namespace is not None and rec.get("namespace") != namespace:
            continue
        if rec["status"] == "failed":
            msg = rec["reason"]
            conflict = "Existing segment has different raw text" in msg
            timeout = "超时" in msg
            reasons["both" if conflict and timeout else "conflict" if conflict else
                    "timeout" if timeout else "other"] += 1
    return {k: reasons[k] for k in ("conflict", "timeout", "both", "other")}


def coverage(rows):
    return {
        "n": len(rows),
        "base": sum(x["state"] != "blank" for x in rows),
        **{k: sum(x["state"] == k for x in rows)
           for k in ("sealed", "buffered", "partial", "unmatched", "blank")},
        "marked": sum(x["mark"] for x in rows),
        "recent": sum(x["recent"] for x in rows),
    }


def analyze(db, start, end, key, subject="stone", *, managed=False):
    s, d = db["subject"], db["events"]
    ledger = s.execute("SELECT payload FROM experience_ledger WHERE subject_id=?", (subject,)).fetchone()
    if ledger is None:
        raise ValueError("没有找到 stone 主体的经历台账")
    cursors = json.loads(ledger[0])["memory_cursors"]
    if key not in cursors:
        raise ValueError("dual 对应的消费游标缺失，不能改用共享游标")
    cursor = cursors[key]
    if type(cursor) is not int or cursor < 0:
        raise ValueError("dual 消费游标无效")
    if managed and any(k.startswith("dual:") for k in cursors):
        raise ValueError("新旧 dual 游标并存，需核实迁移状态")
    items = {k: json.loads(p) for k, p in s.execute(
        "SELECT segment_id,payload FROM experience_segments WHERE subject_id=? ORDER BY sequence", (subject,))}
    times = {k: local(x["occurred_at"]) for k, x in items.items()}
    if any((item.get("state_delta") or {}).get("withdrawn") for item in items.values()):
        raise ValueError("台账含撤回或待复核记录，拒绝计算覆盖率")
    pending = [x for x in items.values() if x["sequence"] > cursor]
    points = point_map(db["points"])
    history = [local(t) for (t,) in db["history"].execute("SELECT created_at FROM history WHERE event='ADD'")]
    # These persisted receipts do not establish sentence ownership.
    marks = {k: json.loads(v) for k, v in d.execute(
        "SELECT input_id,event_ids FROM stored_marks WHERE subject_id=?", (subject,))}
    sealed, event_dates = set(), {}
    events = []
    for ev in d.execute("SELECT * FROM events WHERE subject_id=? ORDER BY create_time,event_id", (subject,)):
        meta = json.loads(ev["recall_metadata"] or "{}") or {}
        event_dates[ev["event_id"]] = {local(v) for v in meta.get("source_dates", [])}
        created = local(ev["create_time"])
        if created < end and not ev["is_tombstoned"]:
            if start <= created:
                events.append((ev, meta))
            sealed.update(meta.get("refinement", {}).get("source_fragment_ids", []))
    buffer = {x["fragment_id"] for (raw,) in d.execute(
        "SELECT buffer_items FROM unclosed_events WHERE subject_id=?", (subject,))
        for x in (json.loads(raw or "[]") or []) if x.get("fragment_id")}
    no_actions = {k for k, item in items.items() if base_text(item) == "匠石：（动作：无动作）"}
    rows, noisy, mark_outside = [], 0, 0
    missing = []
    ownership = defaultdict(set)
    for k, item in items.items():
        if not start <= times[k] < end:
            continue
        text = base_text(item)
        ids = set(fragments(item, text))
        for fid in ids:
            ownership[fid].add(k)
        if not ids:
            state = "blank"
        elif ids <= sealed:
            state = "sealed"
        elif ids <= sealed | buffer:
            state = "buffered"
        else:
            state = "partial" if ids & (sealed | buffer) else "unmatched"
        if state == "unmatched":
            missing.append(item["sequence"])
        if k in no_actions:
            noisy += 1
        if marks.get(k) and all(event_dates.get(e) and times[k] not in event_dates[e] for e in marks[k]):
            mark_outside += 1
        rows.append({"kind": category(item), "state": state, "at": times[k],
                     "mark": bool(marks.get(k)), "recent": k in points})
    names = list(dict.fromkeys(row["kind"] for row in rows))
    report = {
        "all": coverage(rows), "active_days": len({x["at"].date() for x in rows}),
        "unmatched_sequences": missing,
        "by_kind": {kind: coverage([x for x in rows if x["kind"] == kind]) for kind in names},
        "weeks": {label: coverage([x for x in rows if a <= x["at"] < b])
                  for a, b, label in weeks(start, end)},
        "no_action": noisy, "mark_outside": mark_outside, "overlap_buffer": len(sealed & buffer),
        "shared_fragments": sum(len(group) > 1 for group in ownership.values()),
        "cursor": cursor, "last_sequence": max((x["sequence"] for x in items.values()), default=None),
        "pending": len(pending), "pending_points": sum(x["segment_id"] in points for x in pending),
        "point_count": len(points), "points_matched": len(points.keys() & items.keys()),
        "last_point_sequence": max((items[k]["sequence"] for k in points.keys() & items.keys()), default=None),
        "last_add": max(history).isoformat(timespec="seconds") if history else None,
        "adds": sum(start <= stamp < end for stamp in history),
        "failures": audit_ingests(s, subject, key if managed else None),
        **replay_evidence(db, pending, points),
    }
    return report, events, times, no_actions


def render(x):
    f = x["failures"]
    lines = [
        "## 台账按内容分类，逐段对照两库",
        "",
        f"按经历发生时间选段，本期覆盖 {x['active_days']} 个有记录的日期。沿用 JShi 的说话人前缀和动作规则，计划播音剔除拟说的话，保留动作。"
        "用主体、来源（缺省用段号）、句子在段内的起始偏移和原句复算 REMS 句标识。空段仍可能另附现场或画面。",
        "",
        "| 类别或时段 | 总段 | 空正文 | 全句已封存 | 需缓冲才齐 | 部分匹配 | 没有匹配 | 有长期回执 | Mem0 匹配 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, row in [*x["by_kind"].items(), ("**合计**", x["all"]), *x["weeks"].items()]:
        lines.append(f"| {label} | {row['n']} | {row['blank']} | {row['sealed']} | {row['buffered']} | "
                     f"{row['partial']} | {row['unmatched']} | {row['marked']} | {row['recent']} |")
    lines.extend([
        "",
        f"- 本期 {x['all']['base']} 段有基础正文，其中 {x['no_action']} 段基础正文仅记了“无动作”。"
        f"多段共用的句标识有 {x['shared_fragments']} 个。封存和未闭合缓冲相交 {x['overlap_buffer']} 句，shadow 镜像不重复计。",
        f"- 从“空正文”到“没有匹配”的五列互斥。封存以截止前存在的未删除事件为准，缓冲取快照现状。"
        f"视听附加材料、简繁转换和超长句切片未重建，未匹配不能直接判丢失。"
        f"另有 {x['mark_outside']} 段虽有回执，但其发生时间未出现在对应任一事件的来源时间中。",
        "",
        "### 消费进度与原文重投",
        "",
        f"- 快照的 dual 游标为 {x['cursor']}，台账最新序号为 {x['last_sequence']}。"
        f"游标之后还留有 {x['pending']} 段，其中 {x['pending_points']} 段已能在 Mem0 找到。",
        f"- 近期库快照共 {x['point_count']} 个可辨段号的点，{x['points_matched']} 个可对上主体台账，"
        f"最大对应序号 {x['last_point_sequence']}。原文历史本期 ADD 共 {x['adds']} 条，"
        f"快照最晚 ADD 为 {x['last_add'] or '无记录'}。",
        f"- 留存的失败记录按仅原文冲突、仅超时、两者并存、其他分类，分别为 "
        f"{f['conflict']}、{f['timeout']}、{f['both']}、{f['other']} 条，互斥计数。"
        "失败记录没有时间，不能逐条归入本期计时。",
        f"- 游标后的历史原文中，{x['visual_conflicts']} 段含环境观察，关联描述已标为送达，"
        f"按当前去重规则重投会跳过该描述。最早候选序号为 {x['first_possible'] or '无'}。"
        "这是对快照的差异核验，异常记录没有直接指出冲突段号。",
    ])
    if missing := x["unmatched_sequences"]:
        lines.insert(lines.index("### 消费进度与原文重投") - 1,
                     f"- 无匹配段的台账序号范围为 {min(missing)} 至 {max(missing)}，共 {len(missing)} 段。")
    return "\n".join(lines)
