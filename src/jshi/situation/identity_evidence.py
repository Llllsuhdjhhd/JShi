"""Evidence for a person or place decision. This module only reads; it does not write profiles."""
import re

from jshi.recognition.name_sound import similar_spoken_name, spoken_letters

_LATIN = re.compile(r'^[a-z]+$')


def _pinyin_key(name):
    text = spoken_letters(name or '').strip()
    if not text:
        return ''
    folded = text.casefold()
    if _LATIN.fullmatch(folded):
        return folded
    from pypinyin import lazy_pinyin
    return ''.join(lazy_pinyin(text))


def name_candidates(repo, name):
    """Same characters, a near syllable, or the same pinyin (luguang / 陆广)."""
    spoken = (name or '').strip()
    if not spoken or repo is None:
        return []
    key = _pinyin_key(spoken)
    found = []
    for profile in repo.list():
        if profile.status == 'rejected':
            continue
        labels = [profile.label, *profile.aliases]
        ways = []
        for label in labels:
            if not label:
                continue
            if label.casefold() == spoken.casefold():
                ways.append('同字')
            elif similar_spoken_name(label, spoken):
                ways.append('近音')
            elif key and _pinyin_key(label) == key:
                ways.append('拼音')
        if not ways:
            continue
        carriers = {c.kind for c in profile.carriers}
        proof = '声纹' if 'voiceprint' in carriers else ('面孔' if 'face' in carriers else '无')
        found.append({'object_id': profile.object_id, 'label': profile.label, '方式': ways[0], '凭据': proof})
    return found


def speaker_evidence(speaker):
    if speaker is None:
        return {}
    return {
        'object_id': getattr(speaker, 'object_id', '') or '',
        'status': getattr(speaker, 'status', '') or '',
        'label': getattr(speaker, 'label', '') or '',
        'method': getattr(speaker, 'method', '') or '',
    }
