"""Exercise the tracked camera, local crop comparison and visual JEV together."""
import base64
import asyncio
from contextlib import closing
from functools import partial
import io
import json
import sqlite3
from threading import Event
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jshi.models import ModelResponse
from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, SpeakerEvidence
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.faces import FaceReferences
from jshi.vision.model import VisionModel
from jshi.voice.jev import VoiceJEV
from tests.test_weak_face_candidates import FACE, PERSON, portrait, seed
from tests.test_voice import FakeCloud, process


@pytest.fixture
def scene(tmp_path, confirm_people):
    profiles = confirm_people(tmp_path, 'alice', 'bob')
    config = VisionConfig(detector='yolo', face_enabled=True, brief_enabled=False)
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'A')
    model = VisionModel(config, transport=lambda _: pytest.fail('unexpected general image request'))
    service = VisionService(store, config, model=model)
    service.people.on_update = service.people.on_face_evidence = None
    try:
        service.faces.references = FaceReferences(tmp_path, config)
        reference = seed(service.faces, 'F1', 'alice', .378, 'green')
        seed(service.faces, 'F5', '', .609, 'yellow')
        live = portrait('blue')
        service.faces.extractor = lambda _: [dict(FACE, image=live)]
        def sample(at, track=True, people=(PERSON,)):
            frame = store.add_prepared_frame('stone', live, at, 'camera', capture_id='A')
            if track:
                item = SimpleNamespace(subject='stone', source='camera', clock={'capture_id':'A'},
                                       image=live, frame=frame, captured=at)
                service.people.tracked(item, people, len(people))
                service.people.executor.submit(lambda: None).result(timeout=2)
            return frame
        now = time() - 1
        measured = sample(now)
        assert store.evidence(measured, 'stone')[0]['result']['faces'][0]['face'] == 'F5'
        anchor = sample(now + .8, track=False)
        review = partial(service.face_review.for_scene, 'stone', anchor, service.people, profiles)
        yield SimpleNamespace(service=service, store=store, model=model, sample=sample, now=now,
                              measured=measured, anchor=anchor, live=live, reference=reference,
                              review=review, profiles=profiles)
    finally:
        service.close()


@pytest.mark.parametrize('verdict', ['支持', '不符', '看不清'])
def test_weak_anonymous_match_gets_one_private_compare_and_only_text_to_gate(scene, monkeypatch, verdict):
    requests, gates = [], []
    class Connection:
        def __init__(self, host, port, timeout):
            requests.append((host, timeout))
        def request(self, method, path, body, headers):
            requests.append(json.loads(body))
        def getresponse(self):
            result = {'message': {'content': json.dumps({'verdict': verdict})}}
            response = io.BytesIO(json.dumps({'choices': [result]}).encode())
            response.status = 200
            return response
        def close(self):
            pass
    monkeypatch.setattr('http.client.HTTPConnection', Connection)
    class Gate:
        def generate(self, request):
            gates.append(request)
            return ModelResponse(model='fake', text='{"route":"quiet","expression":""}')
    plan = VoiceJEV(Gate(), fallback_models=[]).visual_response(
        'stone', {'受话对象依据': {}}, face_review=scene.review)
    assert plan.mode == 'wait'
    addr, payload = requests
    assert addr[0] == '127.0.0.1' and 0 < addr[1] <= 2
    content = payload['messages'][0]['content']
    assert [base64.b64decode(p['image_url']['url'].split(',')[1]) for p in content[1:]] == [
        scene.live, scene.reference]
    assert 'alice' not in content[0]['text']
    request, = gates
    assert not request.input_parts and 'base64' not in request.input_text
    assert json.loads(request.input_text)['本轮人脸复核'] == {
        '本机双图比对': verdict, '距本帧秒数': .8, **({'候选人物': 'alice'} if verdict == '支持' else {})}
    assert scene.review(timeout=.5) is None  # no immediate repeat
    assert len(requests) == 2
    with closing(sqlite3.connect(scene.service.faces.references.path)) as db:
        assert db.execute("select object_id from faces where face='F5'").fetchone() == ('',)
        assert db.execute("select count(*) from samples").fetchone() == (2,)
    assert [r['module'] for r in scene.store.evidence(scene.measured, 'stone')] == ['face']


@pytest.mark.parametrize('change', ['capture', 'owner', 'crossing', 'absent', 'new_segment', 'known'])
def test_late_local_review_cannot_name_a_changed_scene(scene, change):
    def compare(live, reference, *, timeout):
        if change == 'capture':
            scene.store.set_capture('stone', 'B')
        elif change == 'owner':
            scene.service.faces.bind('stone', 'F1', 'bob', basis='manual')
        elif change == 'crossing':
            scene.sample(scene.now + .9, people=(PERSON, dict(PERSON, track=8)))
        elif change == 'known':
            scene.service.faces.extractor = lambda _: [dict(FACE, feature=[.378, .926], image=live)]
            scene.sample(scene.now + .9)
        else:
            scene.sample(scene.now + .9, people=())
            if change == 'new_segment':
                scene.sample(scene.now + .95)
        return '支持'
    scene.model.compare_face = compare
    assert scene.review(timeout=1) is None
    assert scene.service.face_review.last_start > float('-inf')


@pytest.mark.parametrize('reason', ['expired', 'not_local', 'newer_empty', 'disabled'])
def test_no_private_comparison_when_ineligible(scene, reason, monkeypatch):
    if reason == 'expired':
        monkeypatch.setattr('jshi.vision.face_review.time', lambda: scene.now + 9)
    elif reason == 'not_local':
        scene.model.local_face_route = lambda: None
    elif reason == 'newer_empty':
        scene.store.add_evidence('stone', scene.anchor, [dict(module='face', frame=scene.anchor,
                                  status='completed', result={'faces': []})])
    else:
        scene.service.face_review.config = VisionConfig(face_enabled=False)
    scene.model.compare_face = lambda *args, **kw: pytest.fail('ineligible comparison')
    assert scene.review(timeout=1) is None
    assert scene.service.face_review.last_start == float('-inf')


def test_ambiguous_profile_label_does_not_become_an_address(scene, monkeypatch):
    records = scene.profiles.list()
    monkeypatch.setattr(scene.profiles, 'list', lambda: [*records, *records])
    scene.model.compare_face = lambda *args, **kw: '支持'
    assert scene.review(timeout=1) is None


def test_slow_scene_compare_drops_the_result_and_releases_slot(scene):
    entered, release = Event(), Event()
    def slow(*args, **kwargs):
        entered.set()
        release.wait(timeout=2)
        return '支持'
    scene.model.compare_face = slow
    try:
        assert scene.review(timeout=.15) is None
        assert entered.is_set()
        assert scene.review(timeout=.1) is None
    finally:
        release.set()
    assert scene.service.face_review.future.result(timeout=1) is None


def test_visual_initiative_opens_private_review_at_the_selected_sample(process, scene):
    process.vision = scene.service
    scene.model.compare_face = lambda *args, **kwargs: '支持'
    snapshot = scene.store.publish('stone', scene.anchor, '一人正对镜头。', model='test')
    packets = []

    class Gate:
        def generate(self, request):
            packets.append(json.loads(request.input_text))
            return ModelResponse(model='test', text='{"route":"quiet","expression":""}')

    async def run():
        conversation = VoiceConversation(process, 'stone', FakeCloud(), AsyncMock(),
                                         jev=VoiceJEV(Gate(), fallback_models=[]))
        try:
            env = InputEnvelope(conversation.session_id, 'initiative', (), SpeakerEvidence('environment'),
                                visual_snapshot_id=snapshot['id'])
            handled, plan, _ = await conversation._respond_to_scene(env, conversation.epoch)
            assert handled and plan.mode == 'wait'
        finally:
            await conversation.close()

    asyncio.run(run())
    packet, = packets
    assert packet['本轮人脸复核'] == {'本机双图比对': '支持', '距本帧秒数': .8, '候选人物': 'alice'}
    assert packet['受话对象依据'] == {'核对': 'alice'}


def test_empty_face_measurement_with_head_crop_weak_review_runs_local_compare(scene):
    from jshi.vision.faces import _WeakCandidate
    with closing(sqlite3.connect(scene.service.faces.references.path)) as db:
        sample_hash = db.execute("select hash from samples where subject='stone' and face='F1'").fetchone()[0]
    scene.service.faces.extractor = lambda _: []
    empty_frame = scene.sample(scene.now + .85, people=(PERSON,))
    with scene.service.faces.track_lock:
        scene.service.faces._weak_reviews[('stone', empty_frame)] = (
            PERSON['track'], _WeakCandidate('F1', 'alice', sample_hash, 0.0, scene.live))
    anchor = scene.sample(scene.now + .95, track=False)
    calls = []
    def compare(live, reference, *, timeout):
        calls.append((live, reference, timeout))
        return '支持'
    scene.model.compare_face = compare
    result = scene.service.face_review.for_scene('stone', anchor, scene.service.people, scene.profiles, timeout=1.0)
    assert result == {'本机双图比对': '支持', '距本帧秒数': 0.1, '候选人物': 'alice'}
    assert len(calls) == 1 and calls[0][0] == scene.live and calls[0][1] == scene.reference
    with closing(sqlite3.connect(scene.service.faces.references.path)) as db:
        assert db.execute("select object_id from faces where face='F5'").fetchone() == ('',)
        assert db.execute("select count(*) from samples").fetchone() == (2,)
