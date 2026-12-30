"""A public greeting for the next arrival is scoped to a single observed change."""
import asyncio
from dataclasses import asdict
from time import time
from types import SimpleNamespace

import pytest

from jshi.app.visual_arrival import VisualArrival
from jshi.app.voice_receipts import WatchRefs, settle_speech
from jshi.sayhello import OpportunityState, PrivacyLevel
from jshi.sayhello.newcomer import arrival_time, newcomer_greeting
from jshi.situation import field_watches
from jshi.vision import VisionConfig, VisionStore
from jshi.vision.evidence import VisualEvidence
from jshi.voice.delivery import DeliveryTracker
from tests.test_sayhello_receipts import status, watches
from tests.test_voice import process


OWNER = '即将进来的另一个人'
GOAL = '看清新进来的人后向他打招呼'
CONDITION = '画面中出现lux之外的第二个人，且面孔或身影可辨'
GREETING = '你好，新来的朋友。'


@pytest.fixture
def camera(tmp_path):
    store = VisionStore(tmp_path / 'camera', VisionConfig())
    store.set_capture('stone', 'camera')
    return store


def measure(store, at, count, *, source='phone'):
    frame = store.add_prepared_frame('stone', str(at).encode(), at, source, capture_id='camera')
    evidence = [asdict(VisualEvidence('local_detection', frame, at, 'completed', {'raw_person_count': count}))]
    assert store.add_evidence('stone', frame, evidence)
    return dict(captured=at, frame=frame, analysis=evidence)


def create_watch(port, *, owner=OWNER, goal=GOAL):
    assert port.apply_watches('stone', 's', [
        dict(操作='新增', 对象=owner, 要做的事=goal, 触发条件=CONDITION, 关注信号=['视觉'])])
    return port.watch_speech_rows('stone', 's', {1: 1})[1]


@pytest.mark.parametrize('counts,valid', [
    ([1, 2, 2], True), ([2, 2], False), ([1, 3, 2], False), ([1, None, 2], False), ([1, 2, 1], False)])
def test_arrival_needs_an_unbroken_observed_transition(camera, counts, valid):
    start = time() - 8
    for i, count in enumerate(counts):
        frame = measure(camera, start + 2*i, count)['frame']
    assert arrival_time(camera, 'stone', frame) == (start + 2 if valid else None)
    assert arrival_time(camera, 'another', frame) is None


def test_capture_break_or_stale_singleton_cannot_establish_arrival(camera):
    start = time() - 30
    measure(camera, start, 1)
    frame = measure(camera, start + 20, 2)['frame']
    assert arrival_time(camera, 'stone', frame) is None
    measure(camera, start + 22, 1)
    frame = measure(camera, start + 24, 2, source='browser')['frame']
    assert arrival_time(camera, 'stone', frame) is None


@pytest.mark.parametrize('arrival_after,private,allowed', [
    (True, False, True), (False, False, False), (True, True, False)])
def test_newcomer_arbitration_is_specific_to_this_session_and_revision(
        camera, process, watches, arrival_after, private, allowed):
    start = time() - 8
    measure(camera, start, 1)
    frame = measure(camera, start+2, 2)
    row = create_watch(watches)
    if arrival_after:
        row['created_at'] = start+1
    row['status'] = field_watches.READY
    coord = process.sayhello
    coord.sync_watch_row('stone', 's', row)
    if private:
        coord.register_watch_opportunity('stone', watch_id=1, goal=GOAL, target_object_id=OWNER,
                                         privacy=PrivacyLevel.SENSITIVE, session_id='s')
    voice = SimpleNamespace(session_id='s', wakeups=SimpleNamespace())
    arrival = VisualArrival(process, 'stone', SimpleNamespace(store=camera), None,
                            conversation=lambda: voice, busy=lambda: False, text_wakes=None)
    candidate = arrival._watch_focus(row, 0, 1)
    chosen, _, _ = asyncio.run(arrival._choose_focus([candidate], voice, frame, None, allow_merge=True))
    assert bool(chosen) == allowed
    assert not voice.wakeups.audience.identified_object_ids
    if chosen:
        assert coord.visual_current('stone', chosen.opportunities, voice.wakeups.audience)
        coord.sync_watch_row('stone', 's', dict(row, revision=2))
        assert not coord.visual_current('stone', chosen.opportunities, voice.wakeups.audience)


@pytest.mark.parametrize('case', [
    'ok', 'stale', 'no_arrival', 'wrong_person', 'name', 'id', 'private',
    'interrupted', 'no_claim', 'different_action', 'promise', 'duplicate'])
def test_only_a_played_scene_greeting_can_fulfill_this_watch(process, watches, case):
    owner = {'id': 'lux-id', 'name': 'lux'}.get(case, OWNER)
    row = create_watch(watches, owner=owner,
                       goal='向新来的人提醒带伞' if case == 'different_action' else GOAL)
    if case == 'private':
        process.sayhello.register_watch_opportunity('stone', watch_id=1, goal=GOAL, target_object_id=OWNER,
                                                    privacy=PrivacyLevel.SENSITIVE, session_id='s')
    actions = [] if case == 'no_claim' else [dict(操作='兑现', 编号='W1')]
    refs = WatchRefs({1: 1}, actions, port=watches)
    if case != 'no_arrival':
        refs.arrival_at = row['created_at'] + (-1 if case == 'stale' else 1)
    words = {'promise': '等他来我再打招呼。', 'duplicate': GREETING*2}.get(case, GREETING + '这回看清了。')
    tracker = DeliveryTracker()
    delivery = tracker.begin(words, 'lux-id' if case == 'wrong_person' else 'scene:stone')
    rid = delivery.reply_id
    assert watches.reserve_watch_speech('stone', 's', refs, rid)
    tracker.generated(rid)
    if case != 'interrupted':
        for i in range(len(delivery.texts)):
            tracker.acknowledge(rid, i, 'completed')
    else:
        tracker.acknowledge(rid, 0, 'started')
        tracker.stop()
    settle_speech(process, process.sayhello, 'stone', 's', delivery.receipt(), refs)
    assert status(watches) == ([(field_watches.DONE, rid)] if case == 'ok' else [(field_watches.OPEN, '')])
    if case == 'ok':
        assert process.sayhello.registry.get('watch:stone:W1').state == OpportunityState.RESOLVED


@pytest.mark.parametrize('owner,goal,expected', [
    ('新来的人', '向新来的人问好', True), ('另一位', '请主动打个招呼', True),
    ('另一位小王', GOAL, False), ('小王', GOAL, False), (OWNER, '通知开会', False),
    (OWNER, '向小王打招呼', False), ('新来的朋友', '看到新来的朋友后，跟他打个招呼', True),
    (OWNER, '提醒他来找我再打招呼', False)])
def test_only_generic_public_greetings_can_use_arrival(owner, goal, expected):
    assert newcomer_greeting(dict(owner=owner, goal=goal, trigger_kinds=['视觉'],
                                  condition='画面中新出现说话人之外的第二个人，且面孔或身影可辨')) is expected
