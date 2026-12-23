"""魔法书：窗口 100 万，活跃区 1/30，工作集非保护 1500 字，价值 活跃区×1/5。"""

from jshi.core.params import (
    DEFAULT_MODEL_CONTEXT_WINDOW,
    ENVIRONMENT_FIELD_BUDGET_CHARS,
    PERIOD_CHANGE_CHARS,
    REGISTRY,
    SLOW_WINDOW_NOTES_CHARS,
    SLOW_WINDOW_NOTES_LIMIT,
    WORKING_SET_LIMIT_CHARS,
    active_zone_chars,
    environment_field_budget_chars,
    period_change_chars,
    slow_window_notes_chars,
    slow_window_notes_limit,
    value_load_char_budget,
    working_set_limit,
)


def test_budget_stack_for_one_million_window():
    assert DEFAULT_MODEL_CONTEXT_WINDOW == 1_000_000
    assert active_zone_chars() == 33_333
    assert WORKING_SET_LIMIT_CHARS == 1500
    assert working_set_limit() == 1500
    assert value_load_char_budget() == 6_667


def test_environment_and_vision_caps_registered():
    assert ENVIRONMENT_FIELD_BUDGET_CHARS == 2000
    assert environment_field_budget_chars() == 2000
    assert PERIOD_CHANGE_CHARS == 900
    assert period_change_chars() == 900
    assert SLOW_WINDOW_NOTES_LIMIT == 10
    assert slow_window_notes_limit() == 10
    assert SLOW_WINDOW_NOTES_CHARS == 900
    assert slow_window_notes_chars() == 900
    for key in (
        'ENVIRONMENT_FIELD_BUDGET_CHARS',
        'PERIOD_CHANGE_CHARS',
        'SLOW_WINDOW_NOTES_LIMIT',
        'SLOW_WINDOW_NOTES_CHARS',
    ):
        assert key in REGISTRY
