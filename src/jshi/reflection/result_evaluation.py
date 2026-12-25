"""自省结果的去留判断。评价方返回建议，持久层独立检查来源、容量和写入范围。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from jshi.core.params import reflection_param as param
from jshi.skill.base import SkillError
from .memory_store import dump
from .port import IntrospectionAnswer
from .thoughts import PressureComparisonThought

EXPERIENCE_OUTLETS = ('personal_experience', 'person_experience', 'place_experience')
RETAINED_OUTLETS = ('memory', *EXPERIENCE_OUTLETS)


@dataclass(frozen=True)
class RetentionDecision:
    ordered: tuple[str, ...]
    admit: tuple[str, ...]
    discard: tuple[str, ...]
    outlets: dict[str, tuple[str, ...]]
    reasons: dict[str, str]
    standard: str
    choices: dict[str, dict] = field(default_factory=dict)

    def validate(self, visible, *, update_standard):
        expected = set(visible)
        for group in (self.ordered, self.admit, self.discard):
            if len(set(group)) != len(group) or not set(group) <= expected:
                raise SkillError('invalid or duplicate retention reference')
        if (set(self.ordered) != expected or set(self.reasons) != expected
                or set(self.admit) & set(self.discard) or set(self.outlets) != set(self.admit)
                or any(not kinds or len(set(kinds)) != len(kinds) or not set(kinds) <= set(RETAINED_OUTLETS)
                       for kinds in self.outlets.values())
                or not all(isinstance(reason, str) and reason.strip() for reason in self.reasons.values())
                or not isinstance(self.standard, str)
                or (update_standard and not self.standard.strip())
                or len(self.standard) > int(param('REFLECTION_STANDARD_CHARS'))):
            raise SkillError('incomplete or conflicting retention decision')


class ReflectionResultEvaluator:
    """替换此策略可改变候选出口、试验去留和正式记忆接纳。"""

    comparison_skill = PressureComparisonThought

    def behavior_outlets(self, answer: IntrospectionAnswer):
        if answer.degraded or answer.mode != 'model':
            return []
        outlets = []
        if answer.worth_learning and any(isinstance(item.get('content'), str)
                                         and item['content'].strip() for item in answer.candidates):
            outlets.append('learn')
        if answer.tool_need:
            outlets.append('tool')
        if answer.interaction_need:
            outlets.append('commitment')
        return outlets

    def recall_proposals(self, candidates, events):
        originals = {text.strip() for event in events for text in (event.get('content'), event.get('text'))
                     if isinstance(text, str) and text.strip()}
        return [item for item in candidates if isinstance(item, dict)
                and isinstance(item.get('content'), str) and item['content'].strip()
                and item['content'].strip() not in originals
                and isinstance(item.get('relation'), str) and item['relation'].strip()]

    def compare(self, sample, previous_standard, update_standard, ask):
        actors, sources, places = {}, {}, {}
        samples = []
        codes = {}
        for row in sample:
            item = row['item']
            code = f'S{len(samples) + 1}'
            codes[code] = row['id']
            entry = {'id': code, 'content': item['content'], 'relation': item.get('relation', '')}
            allowed_outlets = ['memory', 'personal_experience']
            actor = item.get('person_scope')
            if actor:
                entry['person'] = actors.setdefault(actor, f'P{len(actors) + 1}')
                allowed_outlets.append('person_experience')
            if item.get('place_id'):
                entry['place'] = places.setdefault(item['place_id'], f'L{len(places) + 1}')
                allowed_outlets.append('place_experience')
            entry['allowed_outlets'] = allowed_outlets
            entry['sources'] = [sources.setdefault(ref, f'E{len(sources) + 1}') for ref in item['source_ids']]
            if item.get('evidence_excerpts'):
                entry['excerpts'] = {sources[ref]: excerpt for ref, excerpt in item['evidence_excerpts'].items()}
            samples.append(entry)
        payload = {'samples': samples, 'previous_standard': previous_standard, 'update_standard': update_standard}
        budget = int(param('REFLECTION_CONTEXT_CHARS'))
        while len(dump(payload)) > budget and len(samples) > 1:
            codes.pop(samples.pop()['id'])
        incomplete = False
        if len(dump(payload)) > budget:
            entry = samples[0]
            entry.pop('excerpts', None)
            payload['previous_standard'] = previous_standard[:budget // 4]
            if len(dump(payload)) > budget:
                incomplete = True
                entry['sources'] = entry['sources'][:4]
                entry['content'] = entry['content'][:budget // 6]
                entry['relation'] = entry['relation'][:budget // 6]
                entry['partial'] = True
        prior = {}
        if not incomplete and sample and 'budget' in sample[0]:
            refs = []
            extended = dict(payload, budget=sample[0]['budget'], existing=refs)
            if len(dump(extended)) <= budget:
                payload = extended
                for old in sample[0]['existing']:
                    code = f'R{len(refs) + 1}'
                    actor = old.get('object_id')
                    entry = dict(id=code, content=old['content'], bytes=old['bytes'],
                                 sources=[sources.setdefault(ref, f'E{len(sources) + 1}') for ref in old['source_ids']])
                    if actor:
                        entry['person'] = actors.setdefault(actor, f'P{len(actors) + 1}')
                    if old.get('place_id'):
                        entry['place'] = places.setdefault(old['place_id'], f'L{len(places) + 1}')
                    if old.get('valid_until'):
                        entry['valid_until'] = datetime.fromtimestamp(old['valid_until']).astimezone().isoformat(timespec='minutes')
                    refs.append(entry)
                    if len(dump(payload)) > budget:
                        refs.pop()
                        break
                    prior[code] = (old['id'], old['created'])
        answer = ask(payload)

        def resolve(values):
            if not isinstance(values, list) or any(not isinstance(v, str) or v not in codes for v in values):
                raise SkillError('retention decision refers to an unseen sample')
            return tuple(codes[v] for v in values)

        ordered = resolve(answer['ordered_ids'])
        admit = resolve(answer['admit_ids'])
        discard = resolve(answer['discard_ids'])
        admit_set, discard_set = set(admit), set(discard)

        reasons = answer['reasons']
        if not isinstance(reasons, list):
            raise SkillError('invalid retention reasons')
        reason_map = {}
        for r in reasons:
            if (not isinstance(r, dict) or not isinstance(r.get('id'), str) or r['id'] not in codes
                    or not isinstance(r.get('reason'), str) or not r['reason'].strip()):
                raise SkillError('invalid retention reasons')
            ident = codes[r['id']]
            if ident in reason_map:
                raise SkillError('invalid retention reasons')
            reason_map[ident] = r['reason']
        allowed_missing = 2 if len(codes) >= 8 else 0
        if len(codes) - len(reason_map) > allowed_missing:
            raise SkillError('invalid retention reasons')
        for ident in codes.values():
            reason_map.setdefault(ident, '模型已给出排序与去留决定，本批未单列该项理由。')

        outlets, choices, claimed, seen_outlets = {}, {}, set(), set()
        locations = {row['id']: row['item'].get('place_id') for row in sample}
        people = {row['id']: row['item'].get('person_scope') for row in sample}
        for item in answer['outlets']:
            if not isinstance(item, dict):
                raise SkillError('invalid reflection outlet')
            ident, = resolve([item.get('id')])
            if ident in seen_outlets:
                raise SkillError('invalid or unscoped reflection outlet')
            seen_outlets.add(ident)
            kinds = item.get('kinds')
            if not isinstance(kinds, list) or any(not isinstance(kind, str) for kind in kinds):
                raise SkillError('invalid or unscoped reflection outlet')
            if ident in discard_set:
                raise SkillError('incomplete or conflicting retention decision')
            if ident not in admit_set:
                # Trial-held items may carry tentative outlets; ignore them without claiming replace targets.
                continue
            if (('person_experience' in kinds and not people[ident])
                    or ('place_experience' in kinds and not locations[ident])):
                raise SkillError('invalid or unscoped reflection outlet')
            targets = item.get('replace', [])
            if (not isinstance(targets, list)
                    or any(type(item.get(flag, False)) is not bool for flag in ('important','correction'))
                    or not isinstance(item.get('valid_until',''), str)
                    or any(not isinstance(k, str) or k not in prior or k in claimed for k in targets)
                    or len(set(targets)) != len(targets) or (targets and 'memory' not in kinds)
                    or (item.get('correction') and not targets)):
                raise SkillError('invalid replacement targets')
            claimed.update(targets)
            choice = {'important': item.get('important') is True, 'correction': item.get('correction') is True,
                      'replace': [prior[k] for k in targets]}
            if item.get('valid_until'):
                try:
                    expiry = datetime.fromisoformat(item['valid_until'])
                    if expiry.tzinfo is None:
                        raise ValueError
                    choice['valid_until'] = expiry.timestamp()
                except (TypeError, ValueError, OverflowError) as exc:
                    raise SkillError('invalid memory expiry') from exc
            choices[ident] = choice
            outlets[ident] = tuple(kinds)
        missing_outlets = admit_set - set(outlets)
        if len(codes) >= 8 and 0 < len(missing_outlets) <= 2:
            # Safely hold 1-2 un-routed admits in the pressure pool instead of fabricating outlets.
            admit = tuple(ident for ident in admit if ident in outlets)
        decision = RetentionDecision(
            ordered=ordered, admit=admit, discard=discard,
            outlets=outlets, choices=choices,
            reasons=reason_map, standard=answer['standard'])
        decision.validate(codes.values(), update_standard=update_standard)
        if incomplete and (decision.admit or decision.discard):
            # 单条都放不全时只能待观察，不能依据截断的文字作最终取舍。
            key, = decision.ordered
            return RetentionDecision((key,), (), (), {}, {key: '材料因预算截短，留待完整比较。'}, decision.standard)
        return decision
