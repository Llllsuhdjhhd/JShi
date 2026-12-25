"""对象级五档经验视图（L0/L1/L2/L3/L4）与分账长期字节预算自主取舍（P80-65.0）。"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import time

from jshi.core.params import reflection_param as param
from jshi.skill.base import SkillError
from . import experience_updates as updates

SCOPES = ('person', 'place', 'self')
TIERS = ('l0', 'l1', 'l2', 'l3', 'l4')
SCOPE_LABELS = {'person': '人物经验', 'place': '地点经验', 'self': '匠石自身经验'}
_CODE_PATTERN = re.compile(r'(?<![A-Za-z0-9_])[EO]\d+(?![A-Za-z0-9_])')
MAX_FAILURES = 3


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _utf8_bytes(text: str) -> int:
    return len((text or '').encode('utf-8'))


def _raw_text(entries: list[dict]) -> str:
    return '\n'.join(
        str(item.get('content') or '').strip()
        for item in entries
        if str(item.get('content') or '').strip()
    )


def _format_ts(ts: float | None) -> str:
    if not ts:
        return '未知'
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    except (TypeError, ValueError, OSError, OverflowError):
        return '未知'


def active_entries(store, db, subject: str, scope: str, scope_key: str) -> list[dict]:
    """读取单个对象的有效活跃经验，排除撤回/失效及临时观察行。"""
    rows = db.execute(
        """SELECT e.*, v.entry_id, v.version, v.valid_from,
            json_extract(v.record, '$.brief') AS brief,
            json_extract(v.record, '$.essence') AS essence,
            json_extract(v.record, '$.cues') AS cues
           FROM situation_experiences e
           LEFT JOIN experience_versions v
             ON (v.subject, v.scope, v.scope_key, v.content)
              = (e.subject, e.scope, e.scope_key, e.content)
            AND v.disposition = 'active'
           WHERE e.subject = ? AND e.scope = ? AND e.scope_key = ?
           ORDER BY e.revision DESC, e.rowid DESC""",
        (subject, scope, scope_key),
    ).fetchall()
    result: list[dict] = []
    for raw in rows:
        item = dict(raw)
        item['cues'] = json.loads(item.get('cues') or '[]')
        for name in ('source_refs', 'person_ids', 'place_ids'):
            item[name] = json.loads(item[name])
        if item['source_refs'] and all(
            isinstance(ref, dict) and ref.get('kind') == 'archived_observation'
            for ref in item['source_refs']
        ):
            continue
        if store.invalid_experience(subject, item):
            continue
        result.append(item)
    return result


def active_fingerprint(entries: list[dict]) -> str:
    """对活跃条目集合生成稳定 SHA-256 指纹，任一条目增删改都会失效旧视图。"""
    canonical = sorted(
        [
            (str(item.get('entry_id') or ''), int(item.get('version') or 0), str(item.get('content') or '').strip())
            for item in entries
        ]
    )
    return sha256(_encode(canonical).encode('utf-8')).hexdigest()


def union_source_ids(entries: list[dict]) -> list[str]:
    refs: list[dict | str] = []
    for item in entries:
        refs.extend(item.get('source_refs') or ())
    return sorted(updates.sources(refs))


def _load_view_row(db, subject: str, scope: str, scope_key: str) -> dict | None:
    row = db.execute(
        'SELECT * FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
        (subject, scope, scope_key),
    ).fetchone()
    return dict(row) if row is not None else None


def _scope_limits(scope: str) -> tuple[int, int]:
    """返回 (长期字节预算, 对象上限)；对象上限为 0 表示不按数量硬卡。"""
    if scope == 'person':
        return int(param('EXPERIENCE_PERSON_BUDGET_BYTES')), int(param('EXPERIENCE_PERSON_MAX_OBJECTS'))
    if scope == 'place':
        return int(param('EXPERIENCE_PLACE_BUDGET_BYTES')), int(param('EXPERIENCE_PLACE_MAX_OBJECTS'))
    if scope == 'self':
        return int(param('EXPERIENCE_SELF_BUDGET_BYTES')), 0
    raise ValueError(f'未知经验范围: {scope}')


def _tier_limits(max_chars: int = 0) -> dict[str, int]:
    base = {
        'l0': int(param('EXPERIENCE_VIEW_L0_CHARS')),
        'l1': int(param('EXPERIENCE_VIEW_L1_CHARS')),
        'l2': int(param('EXPERIENCE_VIEW_L2_CHARS')),
        'l3': int(param('EXPERIENCE_VIEW_L3_CHARS')),
        'l4': int(param('EXPERIENCE_VIEW_L4_CHARS')),
    }
    if max_chars and max_chars > 0:
        cap = int(max_chars)
        return {tier: min(limit, cap) for tier, limit in base.items()}
    return base


def _target_tiers(raw_chars: int, max_chars: int = 0) -> dict[str, int]:
    """只压缩确实比原文短的档位；更高的档位直接沿用原文，绝不硬凑扩写。"""
    return {
        tier: limit
        for tier, limit in _tier_limits(max_chars).items()
        if raw_chars > limit
    }


def _needs_view(entries: list[dict], view: dict | None, fp: str) -> bool:
    if not entries:
        return False
    if view is not None and view.get('source_fingerprint') == fp and (view.get('l0') or '').strip():
        return False
    raw_chars = len(_raw_text(entries))
    max_chars = int(view.get('max_chars') or 0) if view else 0
    if not _target_tiers(raw_chars, max_chars):
        return False
    trigger = int(param('EXPERIENCE_VIEW_TRIGGER_CHARS'))
    return (
        len(entries) >= 2
        or raw_chars > trigger
        or (max_chars > 0 and raw_chars > max_chars)
    )


def _owner_keys(db, subject: str, scope: str) -> list[str]:
    rows = db.execute(
        'SELECT DISTINCT scope_key FROM situation_experiences WHERE subject=? AND scope=? ORDER BY scope_key',
        (subject, scope),
    ).fetchall()
    return [row[0] for row in rows if row[0]]


def scope_usage(store, subject: str, scope: str) -> dict:
    """汇总某一类经验（人物 / 地点 / 匠石自身）的长期 UTF-8 字节占用与预算情况。"""
    budget_bytes, max_objects = _scope_limits(scope)
    tighten_at = budget_bytes * int(param('EXPERIENCE_TIGHTEN_PERCENT')) // 100
    objects: list[dict] = []
    used_bytes = 0
    used_chars = 0
    with store.connect() as db:
        for key in _owner_keys(db, subject, scope):
            entries = active_entries(store, db, subject, scope, key)
            if not entries:
                continue
            fp = active_fingerprint(entries)
            view = _load_view_row(db, subject, scope, key)
            fresh = bool(view and view.get('source_fingerprint') == fp and (view.get('l0') or '').strip())
            raw = _raw_text(entries)
            effective_text = view['l0'].strip() if fresh else raw
            effective_bytes = _utf8_bytes(effective_text)
            effective_chars = len(effective_text)
            updated_at = max(
                [float(item.get('valid_from') or 0) for item in entries]
                + ([float(view.get('updated_at') or 0)] if view else [0.0])
            )
            last_used_at = float(view.get('last_used_at') or 0) if view else 0.0
            summary = (
                view['l4'].strip()
                if fresh and (view.get('l4') or '').strip()
                else str(entries[0].get('essence') or entries[0].get('brief') or raw).strip()[:100]
            )
            used_bytes += effective_bytes
            used_chars += effective_chars
            objects.append({
                'key': key,
                'bytes': effective_bytes,
                'chars': effective_chars,
                'raw_chars': len(raw),
                'raw_bytes': _utf8_bytes(raw),
                'entry_count': len(entries),
                'fresh_view': fresh,
                'max_chars': int(view.get('max_chars') or 0) if view else 0,
                'updated_at': updated_at,
                'last_used_at': last_used_at,
                'summary': summary,
                'entries': entries,
                'fingerprint': fp,
            })
    active_objects = len(objects)
    over_bytes = used_bytes > budget_bytes
    over_objects = scope in ('person', 'place') and max_objects > 0 and active_objects > max_objects
    return {
        'scope': scope,
        'used_bytes': used_bytes,
        'budget_bytes': budget_bytes,
        'used_chars': used_chars,
        'tighten_at': tighten_at,
        'tightened': used_bytes >= tighten_at,
        'active_objects': active_objects,
        'max_objects': max_objects,
        'over_bytes': over_bytes,
        'over_objects': over_objects,
        'over_budget': over_bytes or over_objects,
        'excess_bytes': max(0, used_bytes - budget_bytes),
        'excess_objects': max(0, active_objects - max_objects) if (scope in ('person', 'place') and max_objects > 0) else 0,
        'objects': objects,
    }


def _in_backoff(failures: dict | None, key: tuple, now: float) -> bool:
    if not failures:
        return False
    count, until = failures.get(key, (0, 0.0))
    return count >= MAX_FAILURES or now < until


def pending_budget(store, subject: str, *, failures: dict | None = None, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    for scope in SCOPES:
        if _in_backoff(failures, (subject, 'budget', scope, scope), now):
            continue
        usage = scope_usage(store, subject, scope)
        if usage['over_budget']:
            return {'kind': 'budget', 'scope': scope, 'key': scope}
    return None


def pending_view(store, subject: str, *, failures: dict | None = None, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    with store.connect() as db:
        for scope in SCOPES:
            for key in _owner_keys(db, subject, scope):
                if _in_backoff(failures, (subject, 'tier', scope, key), now):
                    continue
                entries = active_entries(store, db, subject, scope, key)
                if not entries:
                    continue
                fp = active_fingerprint(entries)
                view = _load_view_row(db, subject, scope, key)
                if _needs_view(entries, view, fp):
                    return {'kind': 'tier', 'scope': scope, 'key': key}
    return None


def pending(store, subject: str, *, failures: dict | None = None, now: float | None = None) -> dict | None:
    return pending_budget(store, subject, failures=failures, now=now) or pending_view(
        store, subject, failures=failures, now=now
    )


def _display_name(profiles, scope: str, key: str) -> str:
    if scope == 'self':
        return '匠石自身'
    if scope == 'place':
        from jshi.vision.scene import place_name
        return place_name(key) or '未命名地点'
    profile = profiles.get(key) if profiles is not None else None
    return (profile.label if profile and getattr(profile, 'label', '') else key)


def _check_no_internal_codes(text: str) -> None:
    if _CODE_PATTERN.search(text):
        raise SkillError('经验视图正文中不能包含内部代号')


def _check_self_privacy(text: str, profiles) -> None:
    if profiles is None:
        return
    all_profiles = getattr(profiles, 'all', None)
    items = all_profiles() if callable(all_profiles) else ()
    for profile in items:
        for name in filter(None, (getattr(profile, 'label', ''), *getattr(profile, 'aliases', ()))):
            if len(name) < 2:
                continue
            pattern = re.escape(name)
            if name.isascii():
                pattern = r'(?<![a-z0-9_])' + pattern + r'(?![a-z0-9_])'
            if re.search(pattern, text, re.IGNORECASE):
                raise SkillError('匠石自身经验视图不能包含具体人物姓名')


def _select_candidates(objects: list[dict], limit: int) -> list[dict]:
    """选取至多 limit 个对照对象：兼顾最近更新、占用最大、以及最久未用/最早更新。"""
    if len(objects) <= limit:
        return list(objects)
    selected: dict[str, dict] = {}
    orders = (
        sorted(objects, key=lambda x: x['updated_at'], reverse=True),
        sorted(objects, key=lambda x: x['bytes'], reverse=True),
        sorted(objects, key=lambda x: (x['last_used_at'], x['updated_at'])),
    )
    for bucket in orders:
        for item in bucket:
            if item['key'] not in selected:
                selected[item['key']] = item
                if len(selected) >= limit:
                    return list(selected.values())
    return list(selected.values())


def _save_view(db, subject, scope, key, values, keep_max, fp, src_ids, entry_count, now, last_used):
    db.execute(
        """INSERT INTO experience_views(
            subject, scope, scope_key, l0, l1, l2, l3, l4, max_chars,
            source_fingerprint, source_ids, entry_count, updated_at, last_used_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(subject, scope, scope_key) DO UPDATE SET
            l0=excluded.l0, l1=excluded.l1, l2=excluded.l2,
            l3=excluded.l3, l4=excluded.l4,
            max_chars=excluded.max_chars, source_fingerprint=excluded.source_fingerprint,
            source_ids=excluded.source_ids, entry_count=excluded.entry_count,
            updated_at=excluded.updated_at, last_used_at=excluded.last_used_at""",
        (
            subject, scope, key,
            values['l0'], values['l1'], values['l2'], values['l3'], values['l4'],
            keep_max, fp, json.dumps(src_ids, ensure_ascii=False),
            entry_count, now, last_used,
        ),
    )


def _run_tier(executor, subject: str, task: dict) -> dict:
    store = executor.store
    scope, key = task['scope'], task['key']
    profiles = getattr(executor.process, 'profiles', None)
    with store.connect() as db:
        entries = active_entries(store, db, subject, scope, key)
        if not entries:
            db.execute(
                'DELETE FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
                (subject, scope, key),
            )
            return {'status': 'empty'}
        fp = active_fingerprint(entries)
        view = _load_view_row(db, subject, scope, key)
    max_chars = int(view.get('max_chars') or 0) if view else 0
    raw = _raw_text(entries)
    targets = _target_tiers(len(raw), max_chars)
    now = time.time()
    src_ids = union_source_ids(entries)

    if not targets:
        # 所有档位都不短于原文，零模型调用直接保存原文。
        values = {tier: raw for tier in TIERS}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = _load_view_row(db, subject, scope, key)
            keep_max = int(existing.get('max_chars') or 0) if existing else 0
            last_used = float(existing.get('last_used_at') or 0) if existing else 0.0
            _save_view(db, subject, scope, key, values, keep_max, fp, src_ids, len(entries), now, last_used)
        return {'status': 'unchanged_short', 'scope': scope, 'key': key, 'requested_tiers': []}

    usage = scope_usage(store, subject, scope)
    materials = []
    for index, item in enumerate(entries, 1):
        entry = {'id': f'E{index}', 'content': str(item.get('content') or '').strip()}
        if item.get('valid_from'):
            entry['updated'] = _format_ts(item['valid_from'])
        materials.append(entry)
    payload = {
        'stage': 'tier',
        '回顾范围': SCOPE_LABELS[scope],
        '对象': _display_name(profiles, scope, key),
        'limits': targets,
        '活跃经验': materials,
    }
    if usage['tightened'] or max_chars > 0:
        payload['预算提示'] = (
            f"当前{SCOPE_LABELS[scope]}总占用 {usage['used_bytes']}/{usage['budget_bytes']} 字节"
            + (f"，该对象当前上限 {max_chars} 字" if max_chars > 0 else '，已进入收紧区，请尽量凝练')
        )
    previous = getattr(executor, '_record_activity_id', '')
    executor._record_activity_id = f'experience-tier-{scope}-{key}'
    try:
        answer = None
        accepted: dict[str, str] = {}
        over: list[tuple[str, int, int]] = []
        for attempt in range(3):
            if attempt == 0:
                pending_limits = dict(targets)
                request_payload = dict(payload, limits=pending_limits)
            else:
                pending_limits = {t: cap for t, _, cap in over}
                if attempt == 1:
                    ratio_num, ratio_den = (2, 3)
                    cut_notes = [
                        (
                            f'{t} 实际 {actual} 字，超出硬上限 {cap} 字，'
                            f'至少删减 {max(1, actual - cap + max(15, cap // 5))} 字，'
                            f'请精简到 {max(1, cap * ratio_num // ratio_den)} 字以内并保持完整句子，直接精简「上一稿」'
                        )
                        for t, actual, cap in over
                    ]
                    base_payload = payload
                else:
                    ratio_num, ratio_den = (1, 2)
                    cut_notes = [
                        (
                            f'{t} 实际 {actual} 字，超出硬上限 {cap} 字，'
                            f'至少删减 {max(1, actual - cap + max(25, cap // 4))} 字，'
                            f'请精简到 {max(1, cap * ratio_num // ratio_den)} 字以内并保持完整句子，只保留核心边界与例外，删去所有举例与重复解释'
                        )
                        for t, actual, cap in over
                    ]
                    # 二次复核不再附带冗长原始活跃经验，避免模型重新铺陈导致字数反弹。
                    base_payload = {k: v for k, v in payload.items() if k != '活跃经验'}
                request_payload = dict(
                    base_payload,
                    limits=pending_limits,
                    字数复核='上一稿有档位超限：' + '；'.join(cut_notes) + '。请保留关键边界与条件并重新输出完整 JSON。',
                    上一稿={t: (answer.get(t) or '').strip() for t in pending_limits},
                )
            answer = executor.ask('experience_budget', subject, request_payload)
            over = []
            for tier, cap in pending_limits.items():
                text = (answer.get(tier) or '').strip()
                if not text:
                    raise SkillError(f'经验视图 {tier} 不能为空')
                _check_no_internal_codes(text)
                if scope == 'self':
                    _check_self_privacy(text, profiles)
                if len(text) > cap:
                    over.append((tier, len(text), cap))
                else:
                    accepted[tier] = text
            if not over:
                break
        if over:
            tier, actual, cap = over[0]
            raise SkillError(f'经验视图 {tier} 超过上限 {cap} 字（实际 {actual} 字）')
    finally:
        executor._record_activity_id = previous

    values: dict[str, str] = {}
    for tier in TIERS:
        if tier in targets:
            values[tier] = accepted[tier]
        else:
            # 高档位上限不短于原文，直接沿用原文，绝不硬凑扩写。
            values[tier] = raw

    executor.checkpoint()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current_entries = active_entries(store, db, subject, scope, key)
        if active_fingerprint(current_entries) != fp:
            return {'status': 'stale'}
        existing = _load_view_row(db, subject, scope, key)
        keep_max = int(existing.get('max_chars') or 0) if existing else 0
        last_used = float(existing.get('last_used_at') or 0) if existing else 0.0
        _save_view(db, subject, scope, key, values, keep_max, fp, src_ids, len(entries), now, last_used)
    return {'status': 'updated', 'scope': scope, 'key': key, 'limits': targets, 'requested_tiers': list(targets)}


def _run_budget(executor, subject: str, task: dict) -> dict:
    store = executor.store
    scope = task['scope']
    profiles = getattr(executor.process, 'profiles', None)
    usage = scope_usage(store, subject, scope)
    if not usage['over_budget']:
        return {'status': 'within_budget'}
    limit = int(param('EXPERIENCE_BUDGET_CANDIDATES'))
    mapping: dict[str, dict] = {}
    candidates: list[dict] = []
    if scope == 'self':
        self_obj = usage['objects'][0] if usage['objects'] else None
        entries = self_obj['entries'] if self_obj else []
        for idx, item in enumerate(entries[:limit], 1):
            code = f'O{idx}'
            content = str(item.get('content') or '').strip()
            nbytes = _utf8_bytes(content)
            mapping[code] = {
                'type': 'self_entry', 'content': content, 'entry_id': item.get('entry_id'),
                'chars': len(content), 'bytes': nbytes, 'version': item.get('version'),
            }
            candidates.append({
                'id': code,
                '名称': '自身经验条目',
                '占用字节': nbytes,
                '占用字数': len(content),
                '条目数': 1,
                '最近更新': _format_ts(item.get('valid_from')),
                '要点': str(item.get('brief') or content)[:100],
            })
        budget_info = {
            '范围': SCOPE_LABELS[scope],
            '当前总字节': usage['used_bytes'],
            '字节上限': usage['budget_bytes'],
            '至少需腾出字节': usage['excess_bytes'],
            '当前条目数': len(entries),
            '需腾出对象名额': 0,
        }
    else:
        picked = _select_candidates(usage['objects'], limit)
        for idx, obj in enumerate(picked, 1):
            code = f'O{idx}'
            mapping[code] = {'type': 'object', 'obj': obj}
            candidates.append({
                'id': code,
                '名称': _display_name(profiles, scope, obj['key']),
                '占用字节': obj['bytes'],
                '占用字数': obj['chars'],
                '条目数': obj['entry_count'],
                '最近更新': _format_ts(obj['updated_at']),
                '最近使用': _format_ts(obj['last_used_at']),
                '要点': obj['summary'],
            })
        budget_info = {
            '范围': SCOPE_LABELS[scope],
            '当前总字节': usage['used_bytes'],
            '字节上限': usage['budget_bytes'],
            '至少需腾出字节': usage['excess_bytes'],
            '当前对象数': usage['active_objects'],
            '对象数上限': usage['max_objects'] if usage['max_objects'] > 0 else '不限',
            '至少需腾出对象名额': usage['excess_objects'],
        }
    payload = {'stage': 'budget', '预算情况': budget_info, '候选列表': candidates}
    previous = getattr(executor, '_record_activity_id', '')
    executor._record_activity_id = f'experience-budget-{scope}'
    try:
        answer = executor.ask('experience_budget', subject, payload)
    finally:
        executor._record_activity_id = previous
    decisions = answer['decisions']
    seen: set[str] = set()
    for item in decisions:
        code = item['id']
        if code not in mapping or code in seen:
            raise SkillError('预算取舍引用了未知或重复的候选代号')
        seen.add(code)

    retired_count = 0
    freed_bytes = 0
    compressed_count = 0
    target_caps = {
        'compress_l1': int(param('EXPERIENCE_VIEW_L1_CHARS')),
        'compress_l2': int(param('EXPERIENCE_VIEW_L2_CHARS')),
        'compress_l3': int(param('EXPERIENCE_VIEW_L3_CHARS')),
        'compress_l4': int(param('EXPERIENCE_VIEW_L4_CHARS')),
    }
    effective_decisions = []
    for item in decisions:
        action = item['action']
        ref = mapping[item['id']]
        if action == 'retire':
            retired_count += 1
            freed_bytes += ref['bytes'] if ref['type'] == 'self_entry' else ref['obj']['bytes']
            effective_decisions.append(item)
        elif action in target_caps and ref['type'] == 'object':
            cap = target_caps[action]
            obj = ref['obj']
            # 若对象当前字数本来就不超过目标档位上限，跳过无效压缩，避免清空视图指纹。
            if obj['chars'] <= cap:
                continue
            compressed_count += 1
            est_bytes = min(obj['bytes'], cap * 3)
            freed_bytes += max(0, obj['bytes'] - est_bytes)
            effective_decisions.append(item)

    if usage['over_objects'] and retired_count < 1:
        raise SkillError('超出对象数量上限，但未选择任何对象退场')
    if usage['over_bytes'] and freed_bytes <= 0 and retired_count < 1 and compressed_count < 1:
        raise SkillError('超出字节上限，但未产生任何有效释放或压缩')

    executor.checkpoint()
    now = time.time()
    applied = {'retired': [], 'compressed': []}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for item in effective_decisions:
            action = item['action']
            reason = item['reason']
            ref = mapping[item['id']]
            if ref['type'] == 'self_entry':
                content = ref['content']
                db.execute(
                    'DELETE FROM situation_experiences WHERE subject=? AND scope=? AND scope_key=? AND content=?',
                    (subject, 'self', subject, content),
                )
                if ref.get('entry_id'):
                    db.execute(
                        """UPDATE experience_versions SET disposition='pruned', valid_until=?
                           WHERE subject=? AND scope=? AND scope_key=? AND entry_id=? AND disposition='active'""",
                        (now, subject, 'self', subject, ref['entry_id']),
                    )
                else:
                    db.execute(
                        """UPDATE experience_versions SET disposition='pruned', valid_until=?
                           WHERE subject=? AND scope=? AND scope_key=? AND content=? AND disposition='active'""",
                        (now, subject, 'self', subject, content),
                    )
                db.execute(
                    "UPDATE experience_views SET source_fingerprint='' WHERE subject=? AND scope=? AND scope_key=?",
                    (subject, 'self', subject),
                )
                applied['retired'].append(ref.get('entry_id') or content[:20])
                continue
            obj = ref['obj']
            owner_key = obj['key']
            if action == 'retire':
                db.execute(
                    'DELETE FROM situation_experiences WHERE subject=? AND scope=? AND scope_key=?',
                    (subject, scope, owner_key),
                )
                db.execute(
                    """UPDATE experience_versions SET disposition='pruned', valid_until=?
                       WHERE subject=? AND scope=? AND scope_key=? AND disposition='active'""",
                    (now, subject, scope, owner_key),
                )
                db.execute(
                    'DELETE FROM experience_views WHERE subject=? AND scope=? AND scope_key=?',
                    (subject, scope, owner_key),
                )
                db.execute(
                    """INSERT INTO experience_retired(subject, scope, scope_key, reason, retired_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(subject, scope, scope_key) DO UPDATE SET
                       reason=excluded.reason, retired_at=excluded.retired_at""",
                    (subject, scope, owner_key, reason, now),
                )
                applied['retired'].append(owner_key)
            elif action in target_caps:
                cap = target_caps[action]
                view = _load_view_row(db, subject, scope, owner_key)
                short_tier = action.removeprefix('compress_')
                fresh = bool(view and view.get('source_fingerprint') == obj['fingerprint'])
                candidate_text = ''
                if fresh:
                    start = TIERS.index(short_tier)
                    for t in TIERS[start:]:
                        val = (view.get(t) or '').strip()
                        if val and len(val) <= cap:
                            candidate_text = val
                            break
                if candidate_text:
                    updated_tiers = {}
                    for t in TIERS:
                        existing_t = (view.get(t) or '').strip()
                        if existing_t and len(existing_t) <= cap:
                            updated_tiers[t] = existing_t
                        else:
                            updated_tiers[t] = candidate_text
                    db.execute(
                        """UPDATE experience_views
                           SET l0=?, l1=?, l2=?, l3=?, l4=?, max_chars=?, updated_at=?
                           WHERE subject=? AND scope=? AND scope_key=?""",
                        (
                            updated_tiers['l0'], updated_tiers['l1'], updated_tiers['l2'],
                            updated_tiers['l3'], updated_tiers['l4'],
                            cap, now, subject, scope, owner_key,
                        ),
                    )
                elif view is not None:
                    db.execute(
                        """UPDATE experience_views SET max_chars=?, source_fingerprint=''
                           WHERE subject=? AND scope=? AND scope_key=?""",
                        (cap, subject, scope, owner_key),
                    )
                else:
                    db.execute(
                        """INSERT INTO experience_views(
                            subject, scope, scope_key, l0, l1, l2, l3, l4, max_chars,
                            source_fingerprint, source_ids, entry_count, updated_at, last_used_at
                        ) VALUES(?,?,?,'','','','','',?,'','[]',?,?,0)""",
                        (subject, scope, owner_key, cap, obj['entry_count'], now),
                    )
                applied['compressed'].append({'key': owner_key, 'max_chars': cap})
    return {'status': 'applied', 'scope': scope, **applied}


def run(executor, subject: str, task: dict) -> dict:
    kind = task.get('kind')
    if kind == 'tier':
        return _run_tier(executor, subject, task)
    if kind == 'budget':
        return _run_budget(executor, subject, task)
    raise ValueError(f'未知经验预算任务类型: {kind}')
