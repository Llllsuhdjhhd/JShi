"""Read the existing person's evidence before applying an incompatible name."""
from __future__ import annotations

import logging
from datetime import datetime

from jshi.assembly.port import AssemblyContext, AssemblySpeaker
from jshi.assembly.sources import PersonExperienceSource, PersonPortraitSource


def read_name_background(process, subject, profile, name, input_id):
    owner = profile.object_id
    query = f"我以前怎样认识{profile.label}，过去怎样称呼这个人？这次听到的称呼是{name}。"
    # These sources are scoped to the historical owner. They do not identify today's speaker.
    ctx = AssemblyContext(subject, query, AssemblySpeaker(owner, profile.label, status='confirmed'),
                          portrait_budget_chars=200)
    evidence = {}
    errors = []
    for source in (PersonPortraitSource(process.memory, budget_chars=200),
                   PersonExperienceSource(process.long_term_experience, budget_chars=500,
                                          reflection_store=process.reflection_memory)):
        try:
            evidence[source.name] = [dict(text=f.content, sources=f.source_ids)
                                     for f in source.load(ctx).fragments if f.object_id == owner]
        except Exception:
            logging.getLogger(__name__).exception("人物称呼核对读取 %s 失败", source.name)
            errors.append(source.name)
    try:
        hits = process.memory.recall(subject, query, object_id=owner, limit=3)
        evidence['memories'] = [
            dict(text=(hit.content or hit.text)[:200], event=hit.event_id,
                 occurred_at=hit.occurred_at.isoformat() if hit.occurred_at else None)
            for hit in hits if owner in (hit.object_id, hit.interlocutor, *hit.interlocutor_object_ids)
            and (hit.content or hit.text).strip() and hit.validity == 'active'
            and not (input_id and input_id in (hit.event_id, *hit.source_utterance_ids, *hit.source_ids))
        ]
    except Exception:
        logging.getLogger(__name__).exception("人物称呼核对读取事件记忆失败")
        errors.append('memories')
    return evidence, errors


def claim_review_material(identities, input_id, candidates):
    """Candidate history is background, never a selectable proof of who spoke."""
    store = identities.acquaintance
    if not store:
        return []
    scope = (identities.subject_id, identities.session_id, input_id)
    claim = store.name_claim(*scope)
    if not claim:
        return []
    notes = []
    for owner in dict.fromkeys(filter(None, (claim['person'], *candidates))):
        profile = identities.profiles.get(owner)
        if not profile or not identities.review_name(profile, claim['name'], input_id):
            continue
        receipt = store.name_review(*scope, owner, profile.label, claim['name'])
        if not receipt:
            continue
        history = receipt['history']
        note = {'原档称呼': receipt['confirmed_spelling'] or profile.label,
                '本句自报': claim['name'], '状态': '称呼待核。这些旧记录与原档人物有关，本句说话人须另行核对。'}
        if first := receipt['first_recorded_encounter']:
            note['最早有记录的接触'] = datetime.fromtimestamp(first).astimezone().date().isoformat()
        for key, label in [('person_portrait', '已有肖像'), ('person_experience', '相处经验'), ('memories', '旧事')]:
            if rows := history.get(key):
                note[label] = rows[0]['text'][:120]
        notes.append(note)
    return notes


def previous_asr_spellings(identities, input_id, speaker, visible):
    candidates = list(visible)
    if speaker.status == 'recognized' and speaker.method in {
            'voiceprint_match', 'score_confirmation', 'manual_annotation', 'context_score_override'}:
        candidates.append(speaker.object_id)
    store = identities.acquaintance
    if not store or not candidates:
        return []
    claim = store.name_claim(identities.subject_id, identities.session_id, input_id)
    if not claim or claim['basis'] not in ('explicit_self_introduction', 'name_answer'):
        return []
    notes = []
    for owner in dict.fromkeys(filter(None, candidates)):
        known = store.heard_spelling(identities.subject_id, owner, claim['name'],
                                     session=identities.session_id, input_id=input_id)
        profile = identities.profiles.get(owner) if known else None
        if profile and profile.status != 'rejected':
            notes.append({'原档称呼': profile.label, '这次听写': claim['name'], '已核实的写法': known,
                          '适用范围': '该候选人过去的听写记录，仅供核对称呼。'})
    return notes


def name_evidence_for_utterance(identities, utterance, visible):
    notes = claim_review_material(identities, utterance.input_id, visible)
    spellings = previous_asr_spellings(identities, utterance.input_id, utterance.speaker, visible)
    return {key: entries for key, entries in [('人物档案核对', notes), ('此前听写', spellings)] if entries}
