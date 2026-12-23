"""A postponed review must leave provider history and paid-route notices untouched."""
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace

import pytest

from jshi.models import call_log
from jshi.models.review_budget import ReviewDeferred, admission, reviewing
from jshi.models.routing import ProviderFailure, ProviderModel, RoutedModel


def call(route, kind):
    request = SimpleNamespace(purpose='introspection', json_output=False)
    if kind == 'chat':
        return route.chat([]).text
    if kind == 'stream':
        return ''.join(route.generate_stream(request))
    return route.generate(request).text


@pytest.mark.parametrize('kind', ['generate', 'chat', 'stream'])
@pytest.mark.parametrize('retry', [False, True])
def test_review_deferred_on_selected_endpoint(monkeypatch, kind, retry):
    events, notices, sent, logged = [], [], [], []
    monkeypatch.setattr(call_log, 'record', logged.append)
    monkeypatch.setattr(ProviderModel, '_messages', lambda self, request: [])

    def provider(name):
        return ProviderModel(dict(endpoint='https://' + name + '.test', label=name,
                                  protocol='chat', api_key='', paid=True), name, route='introspection')

    def open_mock(self, payload):
        assert notices[-1] == self.name
        sent.append(self.name)
        if self.name == 'limited':
            raise ProviderFailure(429, True)
        if kind == 'stream':
            return BytesIO(b'data: {"choices":[{"delta":{"content":"ok"}}]}\ndata: [DONE]\n')
        return BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr(ProviderModel, '_open', open_mock)
    selected = provider('selected')
    route = RoutedModel(selected, on_status=events.append, on_paid=notices.append)
    route.replace(([provider('limited')] if retry else []) + [selected, provider('unused')])
    previous = route.last = {'model': 'previous'}
    with admission(selected.service, nullcontext(), 1):
        with reviewing(lambda: False) as budget:
            with pytest.raises(ReviewDeferred, match='endpoint_busy'):
                call(route, kind)
    assert route.last is previous and previous == {'model': 'previous'}
    assert notices == sent == (['limited'] if retry else [])
    assert [row['status'] for row in logged] == (['error'] if retry else [])
    assert [event['state'] for event in events] == (
        (['calling', 'failed'] if retry else []) + ['calling', 'deferred'])
    assert [attempt['status'] for attempt in budget.attempts] == (
        (['remote_rate_limited'] if retry else []) + ['endpoint_busy'])
    with reviewing(lambda: False):
        assert call(route, kind) == 'ok'
    assert notices == sent and sent[-1] == 'selected'
    assert route.last['model'] == 'selected' and route.last['degraded'] == retry
    assert logged[-1]['status'] == 'ok'
    assert [e['state'] for e in events[-2:]] == ['calling', 'completed']


def test_conversation_priority_keeps_foreground_behavior(monkeypatch):
    provider = ProviderModel(dict(endpoint='https://paid.test', label='paid', protocol='chat', api_key='', paid=True), 'paid')
    calls = []
    route = RoutedModel(provider, on_paid=calls.append)
    monkeypatch.setattr(call_log, 'record', lambda row: None)
    monkeypatch.setattr(provider, '_open', lambda payload: BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}'))
    with reviewing(lambda: True):
        with pytest.raises(ReviewDeferred, match='conversation_priority'):
            route.chat([])
    assert not calls and not route.last
    assert route.chat([]).text == 'ok'
    assert calls == ['paid'] and not route.last['degraded']
