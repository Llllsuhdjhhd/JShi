"""Bind visual decisions to the observations offered in the current request."""
from __future__ import annotations

from jshi.vision.jev_field import BRIEF_HEADINGS


def current_observations(observation, sample, visual_field):
    """Number only evidence attributable to the reviewed frame, in prompt order."""
    frame = sample.get('frame')
    facts = []
    if frame and frame == observation.get('frame') and (observation.get('description_frame') or frame) == frame:
        facts.extend((observation.get('description'), (observation.get('field') or {}).get('contact')))
    if (visual_field.get('背景依据') or {}).get('范围') == '包含本次最新采样':
        facts.extend(visual_field.get(key) for key in (*BRIEF_HEADINGS.values(), '快看结果'))
    unique = dict.fromkeys(s.strip()[:320] for s in facts if isinstance(s, str) and s.strip())
    return {f'O{n}': text for n, text in enumerate(unique, 1)}


def reviewed_intervention(proof, observations):
    """Resolve a model decision without inferring intent from the text or its rationale."""
    if not isinstance(proof, dict) or proof.keys() != {'effect', 'evidence', 'reason'}:
        return None
    effect, ref, reason = proof['effect'], proof['evidence'], proof['reason']
    if (effect not in ('interrupt', 'respond', 'resume')
            or not isinstance(ref, str) or ref not in observations
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 120):
        return None
    return {'effect': effect, 'quote': observations[ref], 'reason': reason.strip()}
