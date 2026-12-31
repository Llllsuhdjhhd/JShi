import asyncio

import pytest

from jshi.app.voice import VoiceConversation
from jshi.voice.slow_work import SlowWork
from tests.test_slow_work_delivery import question
from tests.test_voice import FakeCloud, process


def start_work():
    registry = SlowWork()
    work = registry.open((0, 1), question('查查我们上回在哪儿见，再向他问好', 'initial'))
    return registry, work


def review(registry, iid, updates, **kwargs):
    registry.begin_review([iid])
    return registry.settle([iid], updates, ticket=registry.ticket([iid]), **kwargs)


def offer(registry, scope='full', remaining=''):
    review(registry, 'new', {'W1':'keep'}, claim_id='quick-1',
           coverage={'W1':{'scope':scope, 'remaining':remaining}})


def test_wait_registration_is_idempotent_and_matches_revision_ticket():
    registry, first = start_work()
    second = registry.open((0, 2), question('查另一个问题', 'another'))
    updates = {'W1':'keep', 'W2':'keep'}
    for iid in ('speaker-a', 'speaker-b'):
        review(registry, iid, updates, links={iid:'W1'}, inputs={iid:('A', '结果呢')})
    assert len(first.waiters) == 2
    assert not registry.begin_review(['speaker-a'])
    old_ticket = registry.ticket(['speaker-a'])
    registry.begin_review(['speaker-a'], force=True)
    relink = dict(links={'speaker-a':'W2'}, inputs={'speaker-a':('A', '我是问另一个结果')})
    assert registry.settle(['speaker-a'], updates, ticket=old_ticket, **relink) == ([], False)
    assert len(first.waiters) == 2 and not second.waiters
    registry.settle(['speaker-a'], updates, ticket=registry.ticket(['speaker-a']), **relink)
    assert first.waiters == {'speaker-b':('A', '结果呢')}
    assert second.waiters == relink['inputs']
    assert second.card()['等这份结果的追问'] == ['A：我是问另一个结果']


def test_waiters_follow_revised_work_until_new_version_is_really_delivered():
    registry, first = start_work()
    review(registry, 'follow', {'W1':'keep'}, links={'follow':'W1'}, inputs={'follow':('A', '在哪儿？')})
    review(registry, 'change', {'W1':'revise'}, reason='时间改为上个月')
    updated = registry.open((0, 2), question('上个月', 'change', 'W1'))
    assert updated.version == 2 and updated.waiters == first.waiters
    registry.finish(first.key, delivered=True)
    assert not updated.delivered
    registry.finish(updated.key, output=False)
    assert registry.finish(updated.key, calculation=False) is updated
    assert not updated.closed and updated.disposition == 'hold'
    assert set(updated.waiters) == {'follow'}
    review(registry, 'cancel', {'W1':'end'}, reason='提问者已经撤回')
    assert updated.closed and not updated.delivered and '撤回' in updated.reason


@pytest.mark.parametrize('result_first', [True, False])
def test_full_replacement_only_settles_on_its_own_receipt(result_first):
    registry, work = start_work()
    if result_first:
        registry.finish(work.key, output=False)
    offer(registry)
    if not result_first:
        registry.finish(work.key, output=False)
    assert registry.claim_works('quick-1') == (work,)
    assert registry.claim_state('quick-1') == 'ready' and not registry.permits(work.key)
    assert not work.closed and not work.delivered
    assert not registry.coverage_receipt('stale', delivered=True, played='别的回答')
    assert not work.closed
    assert not registry.coverage_receipt('quick-1', delivered=True, played='答案')
    assert work.closed and work.delivered and not registry.permits(work.key)
    assert registry.claim_state('quick-1') == 'stale'
    registry.coverage_receipt('quick-1', delivered=True, played='答案')
    assert work.played == '答案'


@pytest.mark.parametrize('scope', ['full','partial'])
def test_quick_failure_without_any_playback_releases_original(scope):
    registry, work = start_work()
    offer(registry, scope, '核对见面地点')
    assert not registry.coverage_receipt('quick-1')
    assert registry.permits(work.key) and not work.closed and not work.played
    registry.finish(work.key, delivered=True)
    assert work.closed and work.delivered


@pytest.mark.parametrize('scope,complete', [('partial', True), ('full', False), ('partial', False)])
def test_partial_replacement_transfers_remainder_without_authorizing_old_candidate(scope, complete):
    registry, work = start_work()
    review(registry, 'follow', {'W1':'keep'}, links={'follow':'W1'}, inputs={'follow':('A', '认识他吗')})
    offer(registry, scope, '核对见面地点')
    assert registry.coverage_receipt('quick-1', delivered=complete, played='你好。') == [work]
    assert work.revised_by == ('new',) and not work.closed and not registry.permits(work.key)
    revised = registry.open((0, 2), question('那你认识他吗', 'new', 'W1'))
    assert revised and revised.waiters == work.waiters and revised.version == 2
    assert revised.needs_coverage_review
    assert revised.card()['确认已播'] == '你好。'
    assert bool(revised.remaining) and (revised.remaining == '核对见面地点') == complete
    registry.coverage_receipt('quick-1', delivered=True, played='你好。')
    assert revised.played == '你好。' and not revised.closed
    registry.finish(revised.key, delivered=True)
    assert revised.closed


def test_multitarget_quick_expression_waits_for_new_review_and_revokes_as_a_unit():
    registry, first = start_work()
    second = registry.open((0, 2), question('再查一下', 'second'))
    both_keep = {'W1':'keep', 'W2':'keep'}
    review(registry, 'fast', both_keep, claim_id='paired',
           coverage={ref:{'scope':'full','remaining':''} for ref in both_keep})
    registry.begin_review(['change'])
    assert registry.claim_state('paired') == 'waiting'
    registry.settle(['change'], {'W1':'hold', 'W2':'keep'})
    assert registry.claim_state('paired') == 'waiting'
    review(registry, 'resumed', both_keep)
    assert registry.claim_state('paired') == 'ready'
    review(registry, 'cancel', {'W1':'end', 'W2':'keep'}, reason='撤回第一个请求')
    assert registry.claim_state('paired') == 'stale' and not registry.claim_works('paired')
    registry.coverage_receipt('paired', delivered=True, played='过期回执')
    assert first.closed and not first.delivered
    assert not second.closed and registry.permits(second.key)


def test_asr_correction_revokes_undelivered_fast_expression():
    registry, work = start_work()
    offer(registry)
    old = registry.ticket(['new'])
    registry.begin_review(['new'], force=True)
    registry.coverage_receipt('quick-1', delivered=True, played='过期')
    assert not work.closed and not work.played
    assert registry.settle(['new'], {'W1':'end'}, ticket=old) == ([], False)
    registry.settle(['new'], {'W1':'hold'}, ticket=registry.ticket(['new']))
    assert work.disposition == 'hold' and not work.closed


def test_failed_original_remains_owned_even_before_any_followup():
    registry, work = start_work()
    assert registry.finish(work.key, failed=True) is work
    assert work.disposition == 'hold' and not work.closed
    assert '上次计算失败' in work.phase
    material = registry.begin_review(['retry'])
    assert material['W1']['问题和条件'] == work.question
    registry.settle(['retry'], {'W1':'revise'})
    revised = registry.open((0, 2), question('再查查', 'retry', 'W1'))
    assert revised and registry.permits(revised.key)


def test_keeping_or_linking_a_failed_work_promotes_to_revise_instead_of_deadlocking():
    registry, work = start_work()
    assert registry.finish(work.key, failed=True) is work
    registry.begin_review(['stuck'])
    # Even if fast thinking mistakenly keeps/links a new utterance to the dead failed work,
    # slow_work must promote it to revise + resume_after_review instead of deadlocking forever.
    registry.settle(['stuck'], {'W1': 'keep'}, links={'stuck': 'W1'}, inputs={'stuck': ('lux', '你是不是卡住了？')})
    assert work.disposition == 'revise'
    assert work.resume_after_review is True


def test_held_candidate_reply_is_visible_on_work_card_until_delivered():
    registry, work = start_work()
    work.candidate_reply = '我记下了，你叫达克斯。'
    assert work.card()['待播候选答语'] == '我记下了，你叫达克斯。'
    registry.finish(work.key, delivered=True)
    assert '待播候选答语' not in work.card()


def test_started_segment_with_no_completed_prefix_preserves_uncertainty():
    registry, work = start_work()
    offer(registry)
    revisions = registry.coverage_receipt('quick-1', partial='我们是上周见过的。')
    assert revisions == [work] and not work.played and work.partial
    updated = registry.open((0, 2), question('结果呢', 'new', 'W1'))
    assert updated.card()['已开播但未确认播完'] == work.partial


@pytest.mark.parametrize('receipt_first', [True, False])
def test_existing_slow_playback_completion_retires_competing_quick_answer(receipt_first):
    registry, work = start_work()
    registry.begin_review(['ask'])
    if receipt_first:
        registry.finish(work.key, delivered=True)
    _, fresh = registry.settle(['ask'], {'W1':'keep'}, claim_id='replaced',
                               coverage={'W1':{'scope':'full'}})
    if not receipt_first:
        assert fresh and registry.claim_state('replaced') == 'ready'
        registry.finish(work.key, delivered=True)
    else:
        assert not fresh
    assert work.closed and registry.claim_state('replaced') == 'stale'


@pytest.mark.parametrize('by_quick', [False, True])
def test_receipt_names_the_listener_and_hands_unheard_waiters_to_next_version(by_quick):
    registry, work = start_work()
    for iid, label in [('a','鹿'), ('b','石')]:
        review(registry, iid, {'W1':'keep'}, links={iid:'W1'}, inputs={iid:(label,'结果呢？',iid)})
    if by_quick:
        offer(registry)
        assert registry.coverage_receipt('quick-1', delivered=True, played='结果', recipients={'a'}) == [work]
    else:
        assert registry.finish(work.key, delivered=True, recipients={'a'}) is work
    assert work.disposition == 'revise' and not work.closed
    assert set(work.waiters) == {'b'} and work.revised_by == ('b',)
    heard = registry.waiter_reviews['a']
    assert heard.work is work and heard.text == '结果呢？' and not work.answered_waiters
    updated = registry.open((0,2), question('轮到石', 'b', 'W1'))
    assert updated.owner == 'b' and updated.recipient == '石'
    assert '此前已答到的追问人' not in updated.card()
    registry.finish(updated.key, delivered=True, recipients={'b'})
    assert updated.closed and not updated.waiters and registry.waiter_reviews['b'].work is updated


def test_no_additional_delivery_to_requester_of_third_party_greeting():
    registry, work = start_work()
    offer(registry)
    assert not registry.coverage_receipt('quick-1', delivered=True, played='你好', recipients={'客人'})
    assert work.closed


@pytest.mark.parametrize('later', ['revise', 'end'])
def test_deferred_part_of_a_played_answer_stays_open_until_new_evidence(later):
    registry, work = start_work()
    review(registry, 'heard', {'W1':'keep'}, links={'heard':'W1'},
           inputs={'heard':('鹿','你能先告诉我目前的情况吗？','lux-id')})
    work.after_delivery_remaining = '等取得可核实的地点证据，再告诉鹿'
    phrase = '我先查一下，有线索后告诉你。'
    work.note_playback('played-1', phrase, audience=((phrase,('鹿',)),))
    registry.finish(work.key, receipt_key='played-1', delivered=True, recipients={'lux-id'})
    assert not work.closed and not work.delivered and not work.after_delivery_remaining
    assert work.disposition == 'hold' and '地点证据' in work.remaining
    assert registry.waiter_reviews['heard'].receipts == ((phrase,('鹿',)),)
    assert not registry.permits(work.key)
    registry.finish(work.key, receipt_key='played-1', delivered=True, recipients={'lux-id'})
    review(registry,'other',{'W1':'keep'})
    assert not work.closed and work.disposition == 'hold' and work.played == phrase
    review(registry, 'later', {'W1':later})
    if later == 'revise':
        new = registry.open((0,2), question('找到了记录', 'later', 'W1'))
        assert registry.permits(new.key) and '地点证据' in new.remaining and new.played == phrase
    else:
        assert work.closed


def test_repeatedly_missing_the_requested_listener_waits_for_new_judgment():
    registry, work = start_work()
    review(registry, 'waiting', {'W1':'keep'}, links={'waiting':'W1'}, inputs={'waiting':('石','我也想知道','b')})
    registry.finish(work.key, delivered=True, recipients={'a'})
    updated = registry.open((0,2), question('我也想知道', 'waiting', 'W1'))
    registry.finish(updated.key, delivered=True, recipients={'a'})
    assert not updated.closed and updated.disposition == 'hold' and not registry.permits(updated.key)
    offer(registry)
    assert not registry.coverage_receipt('quick-1', delivered=True, played='这个结果是…', recipients={'b'})
    assert updated.closed


def test_two_works_sharing_one_partial_receipt_both_survive_later_review(process):
    async def run():
        async def send(message):
            pass
        conversation = VoiceConversation(process, 'stone', FakeCloud(), send)
        conversation.turn_worker.cancel()
        await asyncio.gather(conversation.turn_worker, return_exceptions=True)
        try:
            registry = conversation.slow_work
            registry.open((0,1), question('查见面地点，并问候', 'one'))
            registry.open((0,2), question('查开门时间，并问候', 'two'))
            conversation.turn_sequence = 2
            updates = dict(W1='keep', W2='keep')
            coverage = {ref:{'scope':'partial', 'remaining':goal} for ref, goal in
                        [('W1','见面地点'), ('W2','开门时间')]}
            review(registry, 'shared', updates, claim_id='greeting', coverage=coverage)
            revised = registry.coverage_receipt('greeting', delivered=True, played='你好')
            assert len(revised) == 2
            for work in revised:
                conversation._queue_remaining_work(work)
            registry.begin_review(['ambient'])
            for _ in revised:
                envelope, epoch = conversation.turn_queue.get_nowait()
                conversation.turn_queue.task_done()
                assert await conversation._respond(envelope, epoch) is None
            assert len(conversation.waiting_revisions) == 2
            await conversation.settle_slow_work(['ambient'], updates)
            assert not conversation.waiting_revisions
            resumed = []
            while not conversation.turn_queue.empty():
                envelope, _ = conversation.turn_queue.get_nowait()
                conversation.turn_queue.task_done()
                owner = registry.revision_for(envelope)
                assert owner and owner.revised_by == ('shared',)
                resumed.append(owner.ref)
            assert resumed == ['W1','W2']
        finally:
            await conversation.close()
    asyncio.run(run())


@pytest.mark.parametrize('listener', ['lux-id', 'another'])
def test_review_of_an_already_received_question_uses_overlapping_slow_playback_receipt(listener):
    registry, work = start_work()
    registry.begin_review(['just-asked'])
    registry.finish(work.key, delivered=True, recipients={'lux-id'})
    assert not work.closed
    registry.settle(['just-asked'], {'W1':'keep'}, links={'just-asked':'W1'},
                    inputs={'just-asked':('等答者', '查出来了吗', listener)})
    if listener == 'lux-id':
        assert work.closed and not work.waiters and not work.resume_after_review
        assert registry.waiter_reviews['just-asked'].text == '查出来了吗'
    else:
        assert not work.closed and work.resume_after_review and work.disposition == 'revise'
        assert work.revised_by == ('just-asked',)


def test_late_link_keeps_receipt_even_when_newer_input_already_set_disposition():
    registry, work = start_work()
    registry.begin_review(['first-followup'])
    snapshot = registry.ticket(['first-followup'])
    registry.begin_review(['ordinary'])
    registry.finish(work.key, delivered=True, recipients={'lux-id'},
                    records=[{'text':'我不说了。','recipients':['鹿']}])
    registry.settle(['ordinary'], {'W1':'keep'})
    registry.settle(['first-followup'], {'W1':'keep'}, ticket=snapshot, links={'first-followup':'W1'},
                    inputs={'first-followup':('鹿','听得到吗？','lux-id')})
    assert work.closed and not work.waiters and not work.answered_waiters
    assert registry.waiter_reviews['first-followup'].receipts == (('我不说了。',('鹿',)),)


def test_long_ongoing_work_keeps_complete_sources_and_receipts_across_versions():
    registry = SlowWork()
    original = '原问题' * 140 + '最后一个重要条件'
    work = registry.open((0,1), question(original, 'initial'))
    archive = work.history
    confirmed = '已经讲完的第一部分' * 65
    work.note_playback('old-answer', confirmed[:250], '下一段')
    work.note_playback('old-answer', confirmed, '末段刚开始')
    work.note_playback('progress-ack', '我去核一下。', acknowledgment=True)
    for n in range(6):
        iid = f'source-{n}'
        words = f'补充条件{n}' * 50
        review(registry, iid, {'W1':'revise'}, inputs={iid:('A',words,'a')})
        work = registry.open((0,n+2), question(words, iid, 'W1'))
        assert work.history is archive
    assert len(archive.playback) == 2 and len(archive.additions) == 6
    registry.begin_review(['source-1'], force=True)
    registry.settle(['source-1'], {'W1':'keep'}, inputs={'source-1':('A','刚刚的转写已经修正','a')})
    preview, full = work.card(), work.card(full=True)
    assert '省略' in preview['问题和条件'] and full['问题和条件'] == original
    assert '省略' in preview['补充或更正'][0] and len(full['补充或更正']) == 6
    assert full['补充或更正'][1] == 'A：刚刚的转写已经修正'
    assert all('补充条件1' not in text for text in full['补充或更正'])
    assert '省略' in preview['确认已播'] and full['确认已播'] == confirmed
    assert full['已开播但未确认播完'] == '末段刚开始' and full['已播的接话'] == '我去核一下。'


@pytest.mark.parametrize('decision', ['keep','revise','end'])
def test_repeated_holds_preserve_initial_resume_condition_until_disposition_changes(decision):
    registry, work = start_work()
    review(registry, 'condition', {'W1':'hold'}, reason='等对方确定明天是否在场再答')
    review(registry, 'ambient', {'W1':'hold'}, reason='旁边说了晚安，继续暂放')
    reasons = work.card()['处置依据或接回条件']
    assert reasons.index('确定明天是否在场') < reasons.index('说了晚安')
    registry.begin_review(['condition'], force=True)
    registry.settle(['condition'], {'W1':'hold'}, reason='更正为等后天的确认')
    reasons = work.card()['处置依据或接回条件']
    assert '明天' not in reasons and reasons.index('等后天的确认') < reasons.index('说了晚安')
    review(registry, 'now', {'W1':decision}, reason='新决定')
    assert not work.hold_reasons and work.card()['处置依据或接回条件'] == '新决定'


def test_delivered_expression_references_keep_each_confirmed_segments_recipient():
    registry, work = start_work()
    work.note_playback('ack', '', '我查一下。', acknowledgment=True)
    assert work.delivered_expressions() == []
    work.note_playback('ack', '我查一下。', acknowledgment=True, audience=(('我查一下。',('LUX',)),))
    offer(registry, 'partial', '核对相识时间')
    key = ('quick','quick-1')
    work.note_playback(key, '你好。', '上次见过。', audience=(('你好。',('陆广',)),))
    receipt = work.delivered_expressions(full=True)[1]
    assert receipt == {'编号':'W1.D2','用途':'作答','已播片段':[{'原话':'你好。','受话人':['陆广']}]}
    assert '上次见过。' not in str(receipt)
    audience = (('你好。',('陆广',)), ('上次见过。',('LUX','陆广')))
    work.note_playback(key, '你好。上次见过。', audience=audience)
    registry.coverage_receipt('quick-1', delivered=True, played='你好。上次见过。')
    revised = registry.open((0,2), question('确认相识时间', 'new', 'W1'))
    confirmed = revised.card(full=True)['已交付表达']
    assert [item['编号'] for item in confirmed] == ['W1.D1','W1.D2']
    assert confirmed[1]['已播片段'] == [{'原话':text,'受话人':list(names)} for text, names in audience]
    assert '已开播但未确认播完' not in revised.card(full=True)


def test_unrelated_keeps_do_not_extend_completed_work_with_an_unresolved_listener(monkeypatch):
    now = [100.]
    monkeypatch.setattr('jshi.voice.slow_work.monotonic', lambda: now[0])
    registry, work = start_work()
    review(registry, 'anonymous', {'W1': 'keep'}, links={'anonymous': 'W1'},
           inputs={'anonymous': ('未归属', '对。', 'unknown')})
    registry.finish(work.key)
    assert work.disposition == 'hold' and work.held_since == 100.
    for t in (104., 112., 124.):
        now[0] = t
        review(registry, str(t), {'W1': 'keep'})
        assert work.disposition == 'hold' and work.held_since == 100.
    now[0] = 126.
    assert registry.begin_review(['unrelated']) == {}
    assert work.closed and not registry.permits(work.key) and not registry.active()


def test_fresh_linked_waiter_gets_its_own_review_window(monkeypatch):
    now = [100.]
    monkeypatch.setattr('jshi.voice.slow_work.monotonic', lambda: now[0])
    registry, work = start_work()
    for source, t in (('a', 100.), ('b', 123.)):
        now[0] = t
        review(registry, source, {'W1': 'keep'}, links={source: 'W1'}, inputs={source: (source, '查到了吗？')})
        registry.finish(work.key)
    now[0] = 126.
    assert registry.begin_review(['next'])
    assert work.held_since == 123. and set(work.waiters) == {'a', 'b'}
