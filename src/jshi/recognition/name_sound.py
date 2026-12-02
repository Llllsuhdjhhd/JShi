"""Compare spoken spellings already attributed to the same person."""
from functools import lru_cache
import re
from unicodedata import name as unicode_name, normalize


def spoken_letters(name: str) -> str:
    """ASR can insert spaces between Latin letters within a spoken name."""
    return ''.join(name.split()) if re.fullmatch(r'[A-Za-z][A-Za-z\s]*', name) else name


@lru_cache(maxsize=512)
def _syllables(name: str) -> tuple[str, ...]:
    from pypinyin import lazy_pinyin

    return tuple(lazy_pinyin(name, errors=list))


def _near_syllables(left: str, right: str) -> bool:
    short, long = sorted((left, right), key=len)
    if long.endswith(("ang", "eng", "ing")) and short == long[:-1]:
        return True
    return long.startswith(("zh", "ch", "sh")) and short == long[0] + long[2:]


def similar_spoken_name(existing: str, incoming: str) -> bool:
    """Flag a possible variant for review. The caller must establish who spoke."""
    left, right = (normalize("NFKC", value).strip().casefold() for value in (existing, incoming))
    if left == right:
        return any(char.isalnum() for char in left)
    if not left or len(left) != len(right):
        return False
    if not all(unicode_name(char, "").startswith("CJK UNIFIED IDEOGRAPH") for char in left + right):
        return False

    differences = [(a, b) for a, b in zip(_syllables(left), _syllables(right)) if a != b]
    if not differences:
        return True
    return len(left) > 1 and len(differences) == 1 and _near_syllables(*differences[0])
