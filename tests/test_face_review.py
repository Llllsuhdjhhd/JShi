import base64
from dataclasses import replace
import io
import json
from threading import Event
from time import time
from types import SimpleNamespace

import pytest

from jshi.vision import VisionConfig, VisionService
from jshi.vision.faces import FaceReferences
from jshi.vision.model import VisionModel
from tests.test_vision import image, store


class ReviewingModel:
    def __init__(self):
        self.entered = Event()
        self.release = Event()
        self.calls = []

    def local_face_route(self):
        return True

    def compare_face(self, live, reference):
        self.calls.append((live, reference))
        self.entered.set()
        assert self.release.wait(3)
        return '支持'


@pytest.mark.parametrize('finish', ['normal', 'other_capture', 'corrected'])
def test_async_face_review_only_enriches_its_original_frame(store, finish, confirm_people):
    confirm_people(store.root.parent, 'old-person','new-person')
    conf = replace(store.config, face_enabled=True, cloud_enabled=True, portrait_enabled=True)
    model = ReviewingModel()
    service = VisionService(store, conf, model)
    now = time()
    try:
        store.set_capture('stone', 'A')
        reference = image('green')
        library = FaceReferences(store.root.parent, conf)
        service.faces.references = library
        library.match_or_enroll('stone', [1, 0], reference)
        library.bind('stone', 'F1', 'old-person', basis='manual')
        live = image('red')
        # A feature near the threshold; the normal local face analyzer supplies the candidates.
        service.faces.extractor = lambda _: [{'box':[0,0,1,1], 'feature':[.47, .883], 'image':live}]
        frame = store.add_frame('stone', live, now, 'browser', capture_id='A')
        evidence = service.modules.analyze(live, frame, now, subject='stone', track_view=('browser','A'))
        assert evidence[0]['result']['faces'][0]['object_id'] == ''
        assert model.entered.wait(2)
        assert not service.face_review.submit('stone', frame, now, ('browser','A'), 1, (0,0,1,1),
                                              live,[('F1','old-person',reference)])
        if finish == 'other_capture':
            store.set_capture('stone', 'B')
        if finish == 'corrected':
            library.bind('stone','F1','new-person',basis='manual')
        current = store.add_frame('stone',image('blue'),now+.05,'browser',
                                  capture_id='B' if finish=='other_capture' else 'A')
        model.release.set()
        service.face_review.future.result(timeout=2)
        # Exercise the interleaving in which the worker finished before fast evidence was stored.
        store.add_evidence('stone', frame, evidence)
        review = [r for r in store.evidence(frame,'stone') if r['module']=='face_review']
        assert not store.evidence(current,'stone')
        if finish == 'normal':
            assert len(review)==1 and review[0]['observed_at']==now
            candidate, = review[0]['result']['faces']
            assert (candidate['object_id'],candidate['certainty']) == ('old-person','tentative')
            assert len(model.calls)==1
            service.face_review.last_start=float('-inf')
            assert not service.face_review.submit('stone',current,now+.05,('browser','A'),2,
                                                  (0,0,1,1),live,[('F1','old-person',reference)])
        else:
            assert not review
    finally:
        model.release.set()
        service.close()


def test_face_review_uses_only_selected_loopback_without_fallback(monkeypatch):
    sent=[]
    class Connection:
        def __init__(self, host, port, timeout):
            assert host == '127.0.0.1' and port == 18765 and timeout > 0
        def request(self, method, path, body, headers):
            assert method == 'POST' and path == '/v1/chat/completions'
            sent.append(json.loads(body))
        def getresponse(self):
            content = json.dumps({'verdict':'支持'})
            response = io.BytesIO(json.dumps({'choices':[{'message':{'content':content}}]}).encode())
            response.status = 200
            return response
        def close(self):
            pass
    monkeypatch.setattr('http.client.HTTPConnection', Connection)
    model=VisionModel(VisionConfig())
    remote=SimpleNamespace(service={'protocol':'mlx','endpoint':'https://remote.example/v1'},name='remote')
    host=SimpleNamespace(service={'protocol':'mlx','endpoint':'http://localhost:18765/v1'},name='local')
    model.route=SimpleNamespace(chain=(host,remote))
    assert model.compare_face(b'current',b'reference') == '支持'
    payload,=sent
    parts=payload['messages'][0]['content']
    assert [base64.b64decode(part['image_url']['url'].partition(',')[2]) for part in parts[1:]] == [b'current',b'reference']
    assert payload['response_format']['json_schema']['schema']['properties']['verdict']['enum']==['支持','不符','看不清']
    model.route.chain=(remote,host)
    with pytest.raises(ValueError,match='未选择本机'):
        model.compare_face(b'current',b'reference')
    assert len(sent)==1


def test_only_ambiguous_known_faces_use_their_closest_reference(tmp_path, confirm_people):
    confirm_people(tmp_path, 'a','b')
    from math import cos, radians, sin
    from jshi.vision.faces import LocalFaces

    def feature(angle):
        return [cos(radians(angle)), sin(radians(angle))]

    config = VisionConfig(face_enabled=True, portrait_enabled=True)
    library = FaceReferences(tmp_path, config)
    for face, who, angle, color in [('F1','a',0,'black'), ('F2','b',90,'white')]:
        assert library.match_or_enroll('stone', feature(angle), image(color))['face'] == face
        library.bind('stone', face, who, basis='manual')
    left, right = image('green'), image('blue')
    library.match_or_enroll('stone', feature(20), left)
    library.match_or_enroll('stone', feature(70), right)
    requests = []
    faces = LocalFaces(tmp_path, config)
    faces.references = library
    faces.review_candidates = lambda *args: requests.append(args)

    def observe(angle):
        faces.extractor = lambda _: [{'box':[0,0,1,1], 'feature':feature(angle), 'image':image('red')}]
        return faces.analyze(b'', subject='stone', frame='frame', observed_at=time())['faces'][0]

    uncertain = observe(45)
    assert uncertain['ambiguous'] and uncertain['object_id'] == ''
    assert library.bound_objects('stone', ('F1','F2','F3')) == {'F1':'a','F2':'b'}
    assert set(requests[0][-1]) == {('F1','a',left), ('F2','b',right)}
    assert observe(20)['object_id'] == 'a'
    different = observe(225)
    assert different['object_id'] == '' and different['face'] == 'F3'
    assert len(requests) == 1


def test_close_waits_for_active_comparison_and_skips_remaining_candidate(store, monkeypatch):
    from threading import Thread
    config = replace(store.config, face_enabled=True)
    model = ReviewingModel()
    service = VisionService(store, config, model)
    review = service.face_review
    shutting_down = Event()
    shutdown = review.executor.shutdown

    def record_shutdown(**kwargs):
        shutting_down.set()
        shutdown(**kwargs)

    monkeypatch.setattr(review.executor, 'shutdown', record_shutdown)
    closer = Thread(target=service.close, name='test-close-face-review')
    now = time()
    frame = store.add_frame('stone', image(), now)
    args = ('stone',frame,now,None,None,(0,0,1,1),b'live',[('F1','a',b'ref1'),('F2','b',b'ref2')])
    try:
        assert review.submit(*args)
        assert model.entered.wait(2)
        closer.start()
        assert shutting_down.wait(2) and closer.is_alive()
        assert not review.submit(*args)
    finally:
        model.release.set()
        if closer.ident is not None:
            closer.join(3)
        service.close()
    assert not closer.is_alive()
    assert len(model.calls) == 1 and not store.evidence(frame,'stone')
