"""Playback facts for a single session, independent of the requested next action."""
from __future__ import annotations

import re

from jshi.vision.jev_field import BRIEF_HEADINGS


def current_observations(observation, sample, visual_field):
    """Only text attributable to the actual reviewed frame can authorize interruption."""
    frame = sample.get('frame')
    facts = []
    if frame and frame == observation.get('frame'):
        if (observation.get('description_frame') or frame) == frame:
            facts.extend((observation.get('description'), (observation.get('field') or {}).get('contact')))
    if (visual_field.get('背景依据') or {}).get('范围') == '包含本次最新采样':
        facts.extend(visual_field.get(key) for key in (*BRIEF_HEADINGS.values(), '快看结果'))
    return list(dict.fromkeys(s.strip()[:320] for s in facts if isinstance(s, str) and s.strip()))


# Require a concrete event in the quoted observation. A category or an invented
# rationale alone cannot give an old observation authority over a live player.
_SIGNALS = {
    'gesture': re.compile(r'示停|示意.{0,8}(?:停(?!留|车)|别说|等一下|等一等|他先说|她先说|让话)|打住|噤声|制止说话|(?:暂停|停止|安静|让话)的?手势|举手.{0,5}(?:发言|插话)'),
    'departure': re.compile(r'离开|离场|走出|走远|退出画面|出门|走掉'),
    'urgent': re.compile(r'起火|着火|火焰|冒烟|浓烟|摔倒|跌倒|倒地|求救|呼救|撞倒|坠落|爆炸'),
}
_UNCERTAIN = re.compile(r'未|没|无|不曾|不是|不能|不确定|不会|不再|并非|疑似|可能|似乎|好像|如果|假如|尚待|之前|此前|先前|曾经|已经结束|已解除')
_BYSTANDER = re.compile(r'旁人|其他人|路人|另一[位个人]|背景中|身后的人')


def confirmed_event(kind, quote, facts):
    """Check the full clause so quoting the verb cannot strip a negation."""
    quote = quote.strip(' \t，,。！？；')
    if not _SIGNALS[kind].search(quote):
        return False
    for fact in facts:
        for clause in re.split(r'[，,。！？；\n]', fact):
            if quote not in clause or _UNCERTAIN.search(clause):
                continue
            if kind != 'urgent' and _BYSTANDER.search(clause):
                continue
            return True
    return False


def verified_interrupt(proof, facts):
    if not isinstance(proof, dict) or proof.keys() != {'kind', 'quote', 'reason'}:
        return False
    kind, quote, reason = (proof.get(k) for k in ('kind', 'quote', 'reason'))
    if not (isinstance(kind, str) and kind in _SIGNALS and isinstance(quote, str)
            and 2 <= len(quote.strip()) <= 120 and isinstance(reason, str) and 0 < len(reason.strip()) <= 120):
        return False
    return confirmed_event(kind, quote, facts)
