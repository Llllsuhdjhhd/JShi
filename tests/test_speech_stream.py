"""A spoken sentence is ready when its JSON string closes, not when the whole object ends."""
from jshi.voice.speech_stream import consume_spoken, spoken_in


def test_direct_reply_is_ready_before_the_rest_of_the_object():
    opened = '{"front":{"route":"self_reply","reply":"早上好。'
    assert spoken_in(opened) is None
    closed = opened + '","reason":"眼前问候"'
    assert spoken_in(closed) == '早上好。'
    assert spoken_in(closed + ',"level":3}}') == '早上好。'


def test_null_front_and_main_route_stay_silent():
    assert spoken_in('{"front":null') == ''
    assert spoken_in('{"front":{"route":"main","reply":""') == ''
    assert spoken_in('{"front":{"route":"main","reply":"先别说"') == ''


def test_compact_string_and_reply_only_call():
    assert spoken_in('{"front":"早上好。"') == '早上好。'
    assert spoken_in('{"reply":"我在。"') == '我在。'
    assert spoken_in('{"reply":"还没写完') is None


def test_reply_before_route_waits():
    assert spoken_in('{"front":{"reply":"早上好。"') is None


def test_long_sentence_without_punctuation_waits_for_the_closing_quote():
    sentence = '这句话没有句号但已经说完'
    assert spoken_in('{"reply":"' + sentence) is None
    assert spoken_in('{"reply":"' + sentence + '"') == sentence


def test_callback_runs_once_when_the_sentence_closes():
    order = []

    def chunks():
        yield '{"front":{"route":"self_reply","reply":"早上好。",'
        order.append('rest')
        yield '"reason":"问候"}}'

    text = consume_spoken(chunks(), order.append)
    assert order == ['早上好。', 'rest']
    assert text.endswith('}}')

    silent = []
    assert consume_spoken(['{"front":null}'], silent.append) == '{"front":null}'
    assert silent == []
