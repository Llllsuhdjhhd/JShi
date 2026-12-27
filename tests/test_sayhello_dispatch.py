"""Exercise live source selection, including the field commit and host hand-off paths."""
import asyncio
from dataclasses import replace
from time import time
from types import SimpleNamespace

import pytest

from jshi.app.visual_arrival import FocusItem, VisualArrival
from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.sayhello import AudienceContext, PrivacyLevel, SayHelloCoordinator
from jshi.situation import field_journal
from jshi.situation.environment import FieldInbox
from jshi.situation.store import SituationStore
from jshi.subject.wakeups import WakeQueue
from jshi.tool.hang import HangRecord


@pytest.fixture
def coord(tmp_path):
    return SayHelloCoordinator(tmp_path / 'subject.db')


def audience(*owners):
    return AudienceContext(session_id='visit', identified_object_ids=owners, identity_confirmed=bool(owners),
                           visible_person_count=len(owners))


def wave():
    return FocusItem('instant', 100, '挥手', 'frame', urgent=True)


def reminder(wid, owner, revision=1):
    return FocusItem('watch', 80, '提醒带伞', f'watch-{wid}', urgent=True, summary=f'W{wid}：带伞',
                     raw=dict(id=wid, owner=owner, revision=revision))


@pytest.mark.parametrize('kind', ['instant', 'initial_greeting', 'question', 'space', 'watch'])
def test_non_shadow_visual_cue_is_delivered_once(coord, kind):
    cue = reminder(1, 'wang') if kind == 'watch' else FocusItem(kind, 50, '看这里', 'frame')
    chosen, context, merged = coord.arbitrate_visual_focus('s', [cue], audience=audience('wang'))
    assert chosen == cue and context == cue.text and not merged
    assert chosen.route == 'fast'
    assert coord.registry.recent_traces('s')[0]['selected_ids'] == [chosen.opportunities[0].opportunity_id]


def test_no_anonymous_copy_of_a_private_or_out_of_date_watch(coord):
    opp = coord.register_watch_opportunity('s', watch_id=1, goal='带伞', target_object_id='ming',
                                           privacy=PrivacyLevel.SENSITIVE, revision=2)
    item = reminder(1, 'ming', revision=2)
    for scene in (audience(), audience('wang'), audience('ming'), audience('ming', 'wang')):
        chosen, context, merged = coord.arbitrate_visual_focus('s', [wave(), item], audience=scene)
        assert chosen == wave() and context == '挥手' and not merged
        trace = coord.registry.recent_traces('s')[0]
        assert opp.opportunity_id in trace['deferred_reasons']
        assert trace['selected_ids'] == ['visual:instant:frame']
    private = replace(audience('ming'), private_channel_confirmed=True)
    assert coord.arbitrate_visual_focus('s', [item], audience=private)[0] == item
    assert coord.arbitrate_visual_focus('s', [reminder(1, 'ming')], audience=private)[0] is None


def test_only_ready_watch_for_same_recipient_can_join_greeting(coord):
    opp = coord.register_watch_opportunity('s', watch_id=2, goal='带伞', target_object_id='wang')
    watch = reminder(2, 'wang')
    hint = FocusItem('watch_hint', 75, '', summary='尚未核实', raw={'id': 3, 'owner': 'wang'})
    chosen, context, merged = coord.arbitrate_visual_focus('s', [wave(), watch, hint], audience=audience('wang'))
    assert merged == (watch,) and '带伞' in context and '尚未核实' not in context
    assert [o.opportunity_id for o in chosen.opportunities] == ['visual:instant:frame', opp.opportunity_id]
    assert coord.arbitrate_visual_focus('s', [hint], audience=audience('wang')) == (None, '', ())
    assert not coord.arbitrate_visual_focus('s', [wave(), watch], audience=audience('wang'), allow_merge=False)[2]
    assert coord.visual_current('s', chosen.opportunities, audience('wang'))
    assert not coord.visual_current('s', chosen.opportunities, audience('ming'))
    coord.sync_watch_row('s', 'visit', dict(id=2, status='已取消'))
    assert not coord.visual_current('s', chosen.opportunities, audience('wang'))
    assert coord.arbitrate_visual_focus('s', [watch], audience=audience('wang')) == (None, '', ())


def test_real_tool_task_and_visual_dispatch_share_one_choice(coord):
    record = HangRecord('task-A', 'request-1', 's', 'wang', result_positions={'1': 101, '3': 106})
    opp = coord.note_tool_result(record)
    assert opp.source_ref == 'task-A' and opp.source_version == 106
    assert coord.note_tool_result(replace(record, result_positions={'1': 101})).source_version == 106
    assert coord.registry.get('tool:s:request-1') is None
    scene = audience('wang')
    question = FocusItem('question', 50, '问路', 'place')
    chosen, context, _ = coord.arbitrate_visual_focus('s', [question], audience=scene)
    # Without a notice lease the registry entry cannot masquerade as a visual response.
    assert context == question.text and coord.registry.recent_traces('s')[0]['selected_ids'] == ['visual:question:place']
    assert coord.choose_notices('s', scene, 'wang', ['task-A'], contact=chosen.opportunities) == ('task-A',)
    greeting = coord.arbitrate_visual_focus('s', [wave()], audience=scene)[0]
    assert not coord.choose_notices('s', scene, 'wang', ['task-A'], contact=greeting.opportunities)
    assert not coord.choose_notices('s', audience('ming'), 'wang', ['task-A'])
    assert not coord.choose_notices('s', audience('ming'), 'ming', ['task-A'])
    assert not coord.choose_notices('s', replace(scene, user_speaking=True), 'wang', ['task-A'])


def test_main_route_is_not_merged_into_fast_reaction(coord):
    coord.register_watch_opportunity('s', watch_id=1, target_object_id='wang', goal='带伞', needs_main_cognition=True)
    item = reminder(1, 'wang')
    fast, context, merged = coord.arbitrate_visual_focus('s', [wave(), item], audience=audience('wang'))
    assert fast.route == 'fast' and not merged and context == '挥手'
    assert coord.arbitrate_visual_focus('s', [item], audience=audience('wang'))[0].route == 'main'


def snapshot(owner, *, unstable=False):
    stamp = time()
    return dict(id='snap', frame='f', captured=stamp, analysis=[
        dict(module='face', frame='f', observed_at=stamp, status='completed',
             result=dict(faces=[dict(face='F1', object_id=owner, identity_status='confirmed',
                                     track_disagreement=unstable)])),
    ])


def test_field_commit_filters_wrong_owner_without_starving_another_ready_watch(tmp_path, coord):
    inbox = FieldInbox(SituationStore(tmp_path / 'scene.db'))
    inbox.sayhello = coord
    with inbox.store._transaction(write=True) as db:
        field_journal.initialize(db)
    for owner, goal in [('小王', '带伞'), ('ming', '带钥匙')]:
        assert inbox.apply_watches('s', 'visit', [{'操作': '新增', '对象': owner, '要做的事': goal, '触发条件': '回来'}])
    with inbox.store._transaction(write=True) as db:
        db.execute("update field_watches set status='待兑现'")
        for row in db.execute("select * from field_watches"):
            coord.sync_watch_row('s', 'visit', row)
    profiles = SimpleNamespace(get=lambda owner: None, find_by_names=lambda name: (
        (SimpleNamespace(object_id='wang', status='confirmed'),) if name == '小王' else ()))
    process = SimpleNamespace(sayhello=coord, profiles=profiles)
    voice = SimpleNamespace(session_id='visit', wakeups=WakeQueue(), speech_active=lambda: False)
    arrival = VisualArrival(process, 's', SimpleNamespace(store=None, field_organizer=inbox),
                            SimpleNamespace(active=SimpleNamespace(accepting=True)),
                            conversation=lambda: voice, busy=lambda: False, text_wakes=None)
    async def offer():
        for frame in (snapshot('another'), snapshot('wang', unstable=True),
                      dict(snapshot('wang'), captured=time() - 30)):
            arrival._last_live = frame, None, 'in'
            await arrival._offer_field_question_from_latest('visit')
            assert not voice.wakeups.pending_contact()
        arrival._last_live = snapshot('wang'), None, 'in'
        await arrival._offer_field_question_from_latest('visit')
        result = voice.wakeups.pending_contact()
        assert '带伞' in result.description and '带钥匙' not in result.description
        assert result.opportunities[0].target_object_id == 'wang'
        assert set(arrival._woken_ready_watches[1]) == {1}
    asyncio.run(offer())


def test_voice_host_rechecks_epoch_of_person_and_cancellation(coord):
    host = object.__new__(VoiceConversation)
    host.subject_id, host.session_id, host.sayhello = 's', 'visit', coord
    host.wakeups = WakeQueue()
    host.speech_active = lambda: False
    speaker = SpeakerEvidence('known', 'wang', status='recognized')
    host.scene = [SceneUtterance('刚才那件事', speaker, 0, 0, received_at_ms=(time() - 90)*1000)]
    assert not host._current_audience().identity_confirmed
    host.scene[-1] = replace(host.scene[-1], received_at_ms=time()*1000)
    assert host._current_audience().identified_object_ids == ('wang',)
    host.wakeups.audience, host.wakeups.audience_at = audience('wang'), time()
    current = coord.register_watch_opportunity('s', watch_id=1, goal='带伞', target_object_id='wang')
    host.wakeups.offer('visual_contact', 'in', '带伞', ttl=10, opportunities=(current,))
    assert asyncio.run(host._current_contact())
    coord.sync_watch_row('s', 'visit', dict(id=1, status='已取消'))
    assert not asyncio.run(host._current_contact())
    assert not host.wakeups.claim()


def test_subsequent_result_and_visible_silent_recipient_are_not_skipped(coord):
    from jshi.app.voice import _due_notices
    from time import monotonic

    host = object.__new__(VoiceConversation)
    host.subject_id, host.session_id, host.sayhello = 's', 'visit', coord
    host.wakeups = WakeQueue()
    host.speech_active = lambda: False
    host.scene = []
    host.wakeups.audience_at = time()
    host.wakeups.audience = audience('wang')
    assert [p.object_id for p in host._notice_recipients()] == ['wang']

    host.wakeups.audience = audience()
    speaker = SpeakerEvidence('person', 'wang', status='recognized', method='user_selected')
    host.scene = [SceneUtterance('', speaker, 0, 0, received_at_ms=time()*1000)]
    assert not host._notice_recipients()
    host.scene[0] = replace(host.scene[0], speaker=replace(speaker, method='voiceprint_match'))
    assert [p.object_id for p in host._notice_recipients()] == ['wang']
    released = []
    retry = {'task-A': monotonic() + 30, 'task-B': monotonic() - 30}
    service = SimpleNamespace(release_notices=released.extend)
    assert _due_notices(service, ('task-A', 'task-B'), retry) == ('task-B',)
    assert released == ['task-A'] and 'task-B' not in retry


def test_merged_watch_versions_survive_review_during_work(coord):
    from jshi.app.voice_receipts import WatchRefs, watch_versions

    host = object.__new__(VoiceConversation)
    host.subject_id, host.session_id, host.sayhello = 's', 'visit', coord
    host.wakeups = WakeQueue()
    host.epoch, host.closed = 0, False
    host.wake_batches, host.visual_handoffs = {}, {}
    coord.register_watch_opportunity('s', watch_id=1, revision=7, target_object_id='wang', goal='带伞')
    selected, context, _ = coord.arbitrate_visual_focus(
        's', [wave(), reminder(1, 'wang', 7)], audience=audience('wang'))
    host.wakeups.offer('visual_contact', 'k', context, ttl=5, opportunities=selected.opportunities)
    env = SimpleNamespace(input_id='in', speaker=SimpleNamespace(object_id='scene:s'), jev_calls=({'reviewed_work': {}},))
    host._initiative_for_wakes = lambda batch: env
    seen = []
    async def inspect_bundle(envelope, epoch, *, during_work):
        batch = host.wake_batches[envelope.input_id][0]
        seen.append(WatchRefs(watch_versions(batch)))
        return True, None, envelope
    host._respond_to_scene = inspect_bundle
    asyncio.run(host._review_contact_during_work(host.wakeups.claim()))
    assert seen == [{1: 7}] and not seen[0].explicit
    assert not host.wake_batches


def test_arrival_only_deduplicates_greeting_not_late_face_confirmation(coord):
    from unittest.mock import Mock

    voice = SimpleNamespace(wakeups=WakeQueue(), session_id='visit', pending_visual_question=None)
    process = SimpleNamespace(sayhello=coord, note_entry_background=Mock())
    store = SimpleNamespace(frame_is_live=lambda *args: True, _brief_scope=lambda *args: None)
    arrival = VisualArrival(process, 's', SimpleNamespace(store=store),
        SimpleNamespace(active=SimpleNamespace(accepting=True, capture_id='cam')),
        conversation=lambda: voice, busy=lambda: False, text_wakes=None)
    env = dict(snapshot('wang'), description='小王回来了', reason='brief_contact', model='local',
               field={'presence_change': 'recognized_again', 'presence_since': time()-1, 'contact': '认出小王'})
    arrival._mark_return_dispatched(arrival._return_key(voice, env))
    asyncio.run(arrival.deliver(env, {'observation_recorded': True}))
    assert arrival._last_live[0] is env and voice.wakeups.audience.identified_object_ids == ('wang',)
    assert not voice.wakeups.pending_contact()
    historical = dict(snapshot('ming'), reason='recall_image')
    asyncio.run(arrival._choose_focus([], voice, historical, None, allow_merge=False))
    assert voice.wakeups.audience.identified_object_ids == ('wang',)


@pytest.mark.parametrize('heard', ['never', 'before_face', 'after_face'])
def test_late_face_replaces_unspoken_return_only(coord, heard):
    from unittest.mock import Mock

    async def run():
        voice = SimpleNamespace(wakeups=WakeQueue(), session_id='visit', pending_visual_question=None)
        process = SimpleNamespace(sayhello=coord, note_entry_background=Mock())
        store = SimpleNamespace(frame_is_live=lambda *args: True, _brief_scope=lambda *args: None)
        arrival = VisualArrival(process, 's', SimpleNamespace(store=store),
            SimpleNamespace(active=SimpleNamespace(accepting=True, capture_id='cam')),
            conversation=lambda: voice, busy=lambda: False, text_wakes=None)
        since = time()-2
        field = dict(presence_change='detected', presence_since=since, initiative='有人入镜', contact='有人')
        env = dict(id='first', frame='first', captured=since, reason='brief_contact', model='local',
                   description='有人', field=field)
        await arrival.deliver(env, {'observation_recorded':True, '_return_fallback':True})
        first, = voice.wakeups.claim()
        assert first.return_key == arrival._return_key(voice, env)
        if heard == 'before_face':
            voice.wakeups.return_started(first.return_key)
        face = dict(snapshot('wang'), reason='brief_contact', model='local', description='认出小王',
                    field=dict(field, presence_change='recognized_again', initiative='认出小王'))
        await arrival.deliver(face, {'observation_recorded':True, 'observation_only':True})
        if heard == 'after_face':
            voice.wakeups.return_started(first.return_key)
        if heard == 'never':
            second, = voice.wakeups.claim()
            assert second.snapshot == face['id'] and second.return_key == first.return_key
        else:
            assert not voice.wakeups.pending_contact()
        assert voice.wakeups.audience.identified_object_ids == ('wang',)

    asyncio.run(run())


def test_unrelated_ready_watch_does_not_hide_first_greeting(coord):
    from unittest.mock import Mock

    coord.register_watch_opportunity('s', watch_id=1, target_object_id='ming', goal='带伞')
    voice = SimpleNamespace(wakeups=WakeQueue(), session_id='visit', pending_visual_question=None)
    process = SimpleNamespace(sayhello=coord, note_entry_background=Mock())
    store = SimpleNamespace(frame_is_live=lambda *args: True, _brief_scope=lambda *args: None)
    arrival = VisualArrival(process, 's', SimpleNamespace(store=store),
        SimpleNamespace(active=SimpleNamespace(accepting=True, capture_id='cam')),
        conversation=lambda: voice, busy=lambda: False, text_wakes=None)
    arrival._ready_watch_items = lambda session: [reminder(1, 'ming')]
    arrival._first_person_seen = ('visit', time()-4)
    env = dict(snapshot('wang'), description='镜头前有一个人', model='local', reason='quick')
    asyncio.run(arrival.deliver(env, {'observation_recorded': True, 'observation_only': True}))
    contact = voice.wakeups.pending_contact()
    assert contact and '初次照面' in contact.description and '带伞' not in contact.description
