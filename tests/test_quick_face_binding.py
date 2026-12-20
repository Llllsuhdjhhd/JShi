"""Live one-click binding must not fall back to the retained face gallery."""
from contextlib import closing
from dataclasses import asdict
import sqlite3

import pytest

from jshi.vision import VisionConfig, VisionStore
from jshi.vision.evidence import VisualEvidence
from jshi.vision.faces import FaceReferences


NOW = 1_800_000_000.0
F5 = {'face': 'F5', 'object_id': '', 'box': [.1, .2, .4, .6]}
F6 = {'face': 'F6', 'object_id': '', 'box': [.6, .2, .9, .6]}
F1 = dict(F6, face='F1', object_id='known')


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.vision.store.time', lambda: NOW)
    config = VisionConfig(face_enabled=True, cloud_enabled=False)
    gallery = FaceReferences(tmp_path, config)
    with closing(sqlite3.connect(gallery.path)) as db, db:
        db.executemany('insert into faces(subject,face,object_id) values(?,?,?)',
                       [('stone', f['face'], f['object_id']) for f in (F1, F5, F6)])
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'camera')
    return store


def measure(store, frame, *faces):
    captured = store.frame(frame, 'stone')['captured']
    result = VisualEvidence('face', frame, captured, 'completed', {'faces': faces}, NOW)
    assert store.add_evidence('stone', frame, [asdict(result)])


def sample(store, age, *faces, pending=False, source='browser', capture='camera'):
    frame = store.add_prepared_frame('stone', f'sample-{age}'.encode(), NOW - age,
                                     source, capture_id=capture)
    assert frame
    if not pending:
        measure(store, frame, *faces)
    return frame


@pytest.mark.parametrize('latest', [
    (F1,), (), (dict(F5, ambiguous=True),), (dict(F5, basis='人体轨迹延续'),),
    (F5, F6), (F5, F1), (F5, dict(F6, ambiguous=True)),
], ids=['known', 'empty', 'ambiguous', 'track-only', 'two-unknown', 'mixed', 'second-ambiguous'])
def test_latest_measurement_blocks_quick_binding_but_keeps_gallery(store, latest):
    original = sample(store, 3, F5)
    assert store.current_association('stone')['faces'][0]['frame'] == original
    sample(store, 1, *latest)
    assert not store.current_association('stone')['faces']
    assert not store.current_association('stone', frame=original, face='F5')['faces']
    assert any(row['face'] == 'F5' for row in store.association_frames('stone'))


def test_slow_measurement_uses_capture_time_and_cannot_overwrite_newer_result(store):
    older = sample(store, 5, pending=True)
    measured = sample(store, 3, F5)
    newest = sample(store, 1, pending=True)
    current = store.current_association('stone')
    assert current['faces'] == [dict(F5, frame=measured, captured=NOW - 3)]
    assert current['stream'] == store.frame(newest, 'stone')['field_stream']
    assert current['valid_for_ms'] == 3000
    assert store.current_association('stone', frame=measured, face='F5')['faces']
    measure(store, newest, F1)
    measure(store, older, F6)
    assert not store.current_association('stone')['faces']
    assert {row['face'] for row in store.association_frames('stone')} == {'F1', 'F5', 'F6'}


@pytest.mark.parametrize('age', [6.25, 26])
def test_recent_pending_frame_does_not_renew_expired_face(store, age):
    old = sample(store, age, F5)
    sample(store, 1, pending=True)
    assert not store.current_association('stone')['faces']
    assert store.association_frames('stone') == [dict(F5, frame=old, captured=NOW - age)]
    fresh = sample(store, 0, F5)
    assert store.current_association('stone')['faces'][0]['frame'] == fresh
    assert not store.current_association('stone', frame=old, face='F5')['faces']


@pytest.mark.parametrize('switch', ['capture', 'lens'])
def test_return_to_same_face_after_switch_cannot_authorize_old_frame(store, switch):
    original = sample(store, 4, F5)
    previous = store.current_association('stone')['stream']
    if switch == 'capture':
        store.set_capture('stone', 'second')
        assert not store.current_association('stone')['faces']
        sample(store, 3, pending=True, capture='second')
    else:
        sample(store, 3, pending=True, source='phone')
    assert not store.current_association('stone')['faces']
    sample(store, 1, F5, capture='second' if switch == 'capture' else 'camera')
    current = store.current_association('stone')
    assert current['stream'] != previous
    assert current['faces'][0]['face'] == 'F5'
    assert not store.current_association('stone', frame=original, face='F5')['faces']


def test_delayed_submission_must_match_every_completed_measurement(store):
    original = sample(store, 5, F5)
    middle = sample(store, 4, pending=True)
    latest = sample(store, 1, F5)
    assert store.current_association('stone', frame=original, face='F5')['faces']
    assert not store.current_association('stone', frame=original, face='F6')['faces']
    # An intervening visitor becomes known only after the original face returns.
    measure(store, middle, F6)
    assert store.current_association('stone')['faces'][0]['frame'] == latest
    assert not store.current_association('stone', frame=original, face='F5')['faces']
    assert store.current_association('stone', frame=latest, face='F5')['faces']


def test_registration_after_display_invalidates_quick_binding(store):
    frame = sample(store, 1, F5)
    assert store.current_association('stone')['faces']
    with closing(sqlite3.connect(store.root.parent / 'face_references.sqlite3')) as db, db:
        db.execute("update faces set object_id='known' where subject='stone' and face='F5'")
    assert not store.current_association('stone')['faces']
    assert not store.current_association('stone', frame=frame, face='F5')['faces']
    assert store.association_frames('stone')[0]['object_id'] == 'known'


def test_stale_quick_binding_cannot_overwrite_concurrent_registration(store):
    references = FaceReferences(store.root.parent, store.config)
    references.bind('stone', 'F5', 'first', basis='manual')
    with pytest.raises(ValueError, match='已有归属'):
        references.bind('stone', 'F5', 'other', basis='manual', require_unbound=True)
    with closing(sqlite3.connect(references.path)) as db:
        assert db.execute("select object_id from faces where face='F5'").fetchone()[0] == 'first'
    # An intentional correction in the archive still works.
    references.bind('stone', 'F5', 'other', basis='manual')


def test_live_binding_endpoints_validate_the_displayed_observation(store):
    import asyncio
    import json
    from types import SimpleNamespace
    from aiohttp import web
    from jshi.app.capture import CaptureSources
    from jshi.vision import VisionService
    from jshi.vision.web import install_vision

    service = VisionService(store, store.config)
    profile = SimpleNamespace(object_id='person', label='example')
    process = SimpleNamespace(vision=service, profiles=SimpleNamespace(get=lambda oid: profile))

    async def run():
        app = web.Application()
        async def deliver(*args):
            pass
        install_vision(app, process, 'stone', deliver, captures=CaptureSources())
        routes = {r.resource.canonical: r.handler for r in app.router.routes() if r.method != 'HEAD'}
        def request(**payload):
            async def read():
                return payload
            return SimpleNamespace(host='localhost', headers={'Origin': 'http://localhost'},
                                   query={'current': '1'}, json=read)
        get = routes['/api/vision/association-frames']
        post = routes['/api/vision/associate-face']
        original = sample(store, 4, F5)
        res = await get(request())
        assert res.headers['Cache-Control'] == 'no-store'
        assert json.loads(res.text)['faces'][0]['frame'] == original
        submit = dict(frame=original, face='F5', object_id='person', current=True)
        with pytest.raises(web.HTTPBadRequest):
            await post(request(**dict(submit, current='true')))
        sample(store, 3, F1)
        assert not json.loads((await get(request())).text)['faces']
        with pytest.raises(web.HTTPBadRequest):
            await post(request(**submit))
        submit['frame'] = sample(store, 2, F5)
        sample(store, 1, F5)
        assert (await post(request(**submit))).status == 200
        assert not json.loads((await get(request())).text)['faces']
        with pytest.raises(web.HTTPBadRequest):
            await post(request(**submit))

    try:
        asyncio.run(run())
    finally:
        service.close()
