"""Character budgets for the working view. Selection never changes stored evidence."""
import json


FIELD_CHARS = 1000
QUESTION_CHARS = 800
REVIEW_CHARS = 1350


def recency(now, occurred_at, half_life):
    return half_life / (half_life + max(0, now - occurred_at))


def cost(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')))
