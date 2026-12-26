"""Exercise actual field inbox writes and competing coordinators on isolated stores."""
from time import time

import pytest

from jshi.sayhello import AudienceContext, OpportunityState, RouteKind, SayHelloCoordinator, ScopeKind, SourceKind
from jshi.situation import environment, field_journal, field_watches
from jshi.situation.environment import EnvironmentField, FieldInbox
from jshi.situation.store import SituationStore


@pytest.fixture
def field(tmp_path):
    # Drive a single maintenance pass deterministically without spawning either worker.
    worker = EnvironmentField.__new__(EnvironmentField)
    FieldInbox.__init__(worker, SituationStore(tmp_path / 'scene.sqlite3'))
    with worker.store._transaction(write=True) as db:
        field_journal.initialize(db)
    worker.sayhello = SayHelloCoordinator(tmp_path / 'subject.sqlite3')
    worker.review_retry = 0
    worker.on_commit = None
    return worker


def _watch(field, wid=1):
    return field.sayhello.registry.get_by_source('s', SourceKind.WATCH, f'W{wid}')


def test_written_timer_and_expiry_sync_without_another_promotion(field, monkeypatch):
    now = time()
    monkeypatch.setattr(environment, 'time', lambda: now)
    assert field.apply_watches('s', 'sess', [{'操作': '新增', '要做的事': '带钥匙', '多少秒后': 1}])
    assert _watch(field).state == OpportunityState.WAITING_EVIDENCE
    now += 2
    field._next('review')
    assert _watch(field).state == OpportunityState.ELIGIBLE
    now += field_watches.DEFAULT_TTL_SECONDS
    field._next('review')
    assert _watch(field).state == OpportunityState.RESOLVED
    assert _watch(field).resolution_reason == 'watch_已过期'


@pytest.mark.parametrize('operation', ['取消', '兑现'])
def test_actions_close_current_revision_even_if_no_rows_remain_active(field, operation):
    assert field.apply_watches('s', 'sess', [{'操作': '新增', '要做的事': '带钥匙', '触发条件': '到门口'}])
    assert field.apply_watches('s', 'sess', [{'操作': '更新', '编号': 'W1', '要做的事': '带雨伞'}])
    assert field.apply_watches('s', 'sess', [{'操作': operation, '编号': 'W1'}])
    opp = _watch(field)
    assert opp.source_version == 2 and opp.goal == '带雨伞'
    assert opp.state == OpportunityState.RESOLVED
    assert not field.sayhello.observations.active_requests('s')


def test_visual_evaluation_and_individual_speech_receipts(field):
    assert field.apply_watches('s', 'sess', [
        {'操作': '新增', '触发条件': '出门', '关注信号': ['视觉'], '要做的事': goal}
        for goal in ('带钥匙', '带雨伞', '关灯')
    ])
    field.ask = lambda *args, **kw: {'评估': [
        {'编号': wid, '状态': verdict, '进展': '到门口了', '原因': ''}
        for wid, verdict in [('W1', '条件已成熟'), ('W2', '条件已成熟'), ('W3', '已无需再办')]
    ]}
    ts = time()
    batch = {'E': {'source': '快看', 'text': '走到门口', 'captured': ts}}
    assert field._evaluate_watches('s', 'sess', batch, {}, ts) == (True, True)
    assert _watch(field).state == _watch(field, 2).state == OpportunityState.ELIGIBLE
    assert _watch(field, 3).state == OpportunityState.RESOLVED
    assert not field.sayhello.observations.active_requests('s')
    refs = {1: 1, 2: 1}
    assert field.reserve_watch_speech('s', 'sess', refs, 'voice')
    assert not field.watch_speech_rows('s', 'sess', refs, 'other')
    assert set(field.watch_speech_rows('s', 'sess', refs, 'voice')) == {1, 2}
    assert field.settle_watch_speech('s', 'sess', 'voice', [1])
    assert _watch(field).state == OpportunityState.RESOLVED
    assert _watch(field, 2).state == OpportunityState.ELIGIBLE
    assert not field.watch_speech_rows('s', 'sess', refs, 'voice')
    assert set(field.watch_speech_rows('s', 'sess', refs)) == {2}
    assert field.reserve_watch_speech('s', 'sess', {2: 1}, 'next')
    assert not field.complete_watch_speech('s', 'sess', 'voice', '旧回执')
    assert field.complete_watch_speech('s', 'sess', 'next', '已提醒')
    assert _watch(field, 2).state == OpportunityState.RESOLVED


def test_later_evaluation_error_does_not_lose_ready_signal(field, monkeypatch):
    monkeypatch.setattr(field_watches, 'PROMPT_LIMIT', 1)
    assert field.apply_watches('s', 'sess', [
        {'操作': '新增', '触发条件': '出门', '关注信号': ['视觉'], '要做的事': goal}
        for goal in ('带钥匙', '带雨伞')
    ])
    seen = []

    def ask(prompt, *, material, response_schema):
        if seen:
            raise ValueError('No second page')
        seen.extend(material['当前留心事项'])
        return {'评估': [{'编号': seen[0], '状态': '条件已成熟', '进展': '已出门', '原因': ''}]}

    field.ask = ask
    ts = time()
    batch = {'E': {'source': '快看', 'text': '要出门了', 'captured': ts}}
    assert field._evaluate_watches('s', 'sess', batch, {}, ts) == (True, True)
    assert _watch(field, int(seen[0][1:])).state == OpportunityState.ELIGIBLE


def test_unsent_or_interrupted_attempt_does_not_mature_a_watch(field):
    assert field.apply_watches('s', 'sess', [{'操作': '新增', '要做的事': '带钥匙', '触发条件': '到门口'}])
    c = field.sayhello
    opp = _watch(field)
    assert c.bind_delivery('pending', [opp]) == 1
    c.settle_delivery('pending', {'reply_id': 'pending', 'state': 'stopped'})
    assert _watch(field).state == OpportunityState.WAITING_EVIDENCE
    assert c.bind_delivery('in-flight', [opp]) == 1
    assert c.reconcile_on_restart('s', active_session_id='sess')['released'] == 1
    assert _watch(field).state == OpportunityState.WAITING_EVIDENCE
    assert field.resolve_watch('s', 'sess', 'W1')
    assert _watch(field).state == OpportunityState.RESOLVED


def test_revision_guards_for_closure_promotion_and_delayed_bind(field):
    c = field.sayhello
    def sync(status, version):
        return c.sync_watch_row('s', 'sess', {'id': 1, 'revision': version, 'status': status, 'goal': '提醒'})

    # A terminal row can arrive first. Its delayed creation must not revive it.
    assert sync('已取消', 1).state == OpportunityState.RESOLVED
    assert sync('待兑现', 1).state == OpportunityState.RESOLVED
    active = sync('待兑现', 2)
    assert active.state == OpportunityState.ELIGIBLE and not active.resolution_reason
    assert sync('已过期', 1) == active
    assert sync('留心中', 2) == active
    assert sync('已兑现', 2).state == OpportunityState.RESOLVED
    assert c.bind_delivery('late', [active]) == 0
    assert _watch(field).state == OpportunityState.RESOLVED
    assert sync('待兑现', 3).state == OpportunityState.ELIGIBLE
    assert c.bind_delivery('outdated', [active]) == 0
    assert not _watch(field).delivery_id


@pytest.mark.parametrize('state', ['completed', 'stopped'])
def test_restarted_delivery_rejects_stale_receipts_and_rebind(tmp_path, state):
    db = tmp_path / 'restart.sqlite3'
    first = SayHelloCoordinator(db)
    opp = first.register_watch_opportunity('s', watch_id=1, goal='带钥匙', scope=ScopeKind.CROSS_SESSION)
    assert first.bind_delivery('old', [opp]) == 1
    current = SayHelloCoordinator(db)
    assert current.reconcile_on_restart('s')['released'] == 1
    assert current.bind_delivery('old', [opp]) == 0
    assert current.bind_delivery('new', [opp]) == 1
    assert first.bind_delivery('late', [opp]) == 0
    snapshot = {'reply_id': 'old', 'state': state, 'played_text': '带钥匙' if state == 'completed' else ''}
    assert first.settle_delivery('old', snapshot).items[0].status == 'duplicate_ignored'
    assert not current.settle_delivery('new', snapshot).items
    bound = current.registry.get(opp.opportunity_id)
    assert bound.state == OpportunityState.AWAITING_FEEDBACK and bound.delivery_id == 'new'
    result = current.settle_delivery('new', {'reply_id': 'new', 'state': 'completed', 'played_text': '带钥匙'})
    assert result.items[0].status == 'confirmed'
    assert current.bind_delivery('new', [opp]) == 0
    assert current.registry.get(opp.opportunity_id).state == OpportunityState.RESOLVED
    assert current.explain('s', opp.opportunity_id)['deliveries']
    assert not current.explain('another', opp.opportunity_id)['deliveries']


def test_cannot_bind_or_release_another_channels_claim(tmp_path):
    db = tmp_path / 'claims.sqlite3'
    web = SayHelloCoordinator(db)
    voice = SayHelloCoordinator(db)
    opp = web.register_watch_opportunity('s', watch_id=1, goal='带钥匙')
    assert web.arbitrate('s', AudienceContext(), claim_token='web-1').primary == opp
    for token in ('', 'voice-1'):
        assert not voice.bind_delivery('voice-reply', [opp], claim_token=token)
        assert not voice.registry.release_claim([opp.opportunity_id], claim_token=token)
    assert web.registry.get(opp.opportunity_id).claimed_by == 'web-1'
    assert web.bind_delivery('web-reply', [opp], claim_token='web-1') == 1
    assert web.registry.get(opp.opportunity_id).delivery_id == 'web-reply'


@pytest.mark.parametrize('conflict', ['primary', 'secondary', 'revision'])
def test_bundle_claim_is_all_or_none_after_selection(tmp_path, monkeypatch, conflict):
    db = tmp_path / 'claims.sqlite3'
    voice = SayHelloCoordinator(db, allow_multi_confirmable=True)
    web = SayHelloCoordinator(db)
    first = voice.register_watch_opportunity('s', watch_id=1, goal='带钥匙', priority=90)
    second = voice.register_watch_opportunity('s', watch_id=2, goal='带雨伞', priority=80)
    original = voice.registry.claim_opportunities

    def race(subject, ids, **kwargs):
        assert ids == [first.opportunity_id, second.opportunity_id]
        if conflict == 'revision':
            web.register_watch_opportunity('s', watch_id=2, revision=2, goal='关灯')
        else:
            contested = ids[0] if conflict == 'primary' else ids[1]
            assert web.registry.claim_opportunities('s', [contested], claim_token='web')
        return original(subject, ids, **kwargs)

    monkeypatch.setattr(voice.registry, 'claim_opportunities', race)
    result = voice.arbitrate('s', AudienceContext(), claim_token='voice')
    assert result.route == RouteKind.DEFER and not result.selected_opportunities
    assert result.reason == 'claim_conflict'
    for item in (first, second):
        current = voice.registry.get(item.opportunity_id)
        assert current.claimed_by != 'voice'
        if not current.claimed_by:
            assert current.state == OpportunityState.ELIGIBLE and current.attempt_count == 0
