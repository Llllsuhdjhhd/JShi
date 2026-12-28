"""Uncertain crops stay out of reference photos and archive model input."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jshi.app.capture import CaptureSources
from jshi.recognition.photos import PersonPhotos
from jshi.vision.archive import archive_cards
from jshi.vision.face_views import ContextPhoto, FaceView, _context_index
from jshi.vision.service import VisionService
from jshi.vision.web import install_vision
from tests.test_archive_experience import Review
from tests.test_place_recall_independence import picture
from tests.test_vision import image, snapshot, store


def context(photos):
    view = FaceView('F1', 'alice', 'reference', [1., 0.], 'visit')
    sample = ContextPhoto('side', 102, picture(), (.1, .1, .7, .9), 'before', view.anchor)
    return photos.put('stone', 'alice', sample.image, captured=sample.captured, frame=sample.frame,
                      box=sample.box, evidence=['视觉面孔关联 F1'], basis='track_context', status='candidate',
                      index_view=lambda db, key: _context_index(db, 'stone', view, key, sample, 'after'))


def test_continuous_context_is_never_a_portrait_or_an_archive_model_input(store):
    model = Review()
    service = VisionService(store, store.config, model)
    try:
        store.set_archive_tier('stone', 'person', 'alice', 'important')
        photos = PersonPhotos(store.root.parent)
        context(photos)
        photos.note_frame('stone', 'side', '全景中的旧身份判断')
        assert not photos.get('stone', 'alice')
        assert not photos.list('stone', 'alice', confirmed_only=True)
        cards, findings = service.archive_experience.read('stone', 'person', 'alice', wait=True)
        assert len(cards) == 1 and not findings and not model.calls
        assert cards[0]['kind'] == '连续观察素材（身份待核）'
        assert '旧身份判断' not in cards[0]['description']
        photos.put('stone', 'alice', image('red'), captured=101)
        cards, findings = service.archive_experience.read('stone', 'person', 'alice', wait=True)
        assert len(cards) == 2 and not findings
        assert [r[0] for r in model.calls[0][1]] == ['参考照']
        assert 'archive_description' not in cards[-1]
    finally:
        service.close()


def archive_client(service):
    web = pytest.importorskip('aiohttp.web')
    from aiohttp.test_utils import make_mocked_request

    owners = [SimpleNamespace(object_id='alice', label='甲'), SimpleNamespace(object_id='bob', label='乙')]
    process = SimpleNamespace(vision=service, profiles=SimpleNamespace(list=lambda: owners))
    app = web.Application()
    install_vision(app, process, 'stone', None, captures=CaptureSources())

    async def request(path, tier=None):
        method = 'POST' if tier else 'GET'
        match = await app.router.resolve(make_mocked_request(method, path, app=app))
        body = json.dumps({'tier': tier}).encode()
        req = make_mocked_request(method, path, app=app, match_info=match,
                                  headers={'Host': 'localhost', 'Origin': 'http://localhost'},
                                  payload=Mock(readany=AsyncMock(side_effect=[body, b''])))
        return await match.handler(req)

    return request


def test_archive_hides_context_and_stale_image_links_after_downgrade_or_correction(store):
    web = pytest.importorskip('aiohttp.web')
    service = VisionService(store, store.config, Review())
    photos = PersonPhotos(store.root.parent)
    photo = context(photos)
    archive = '/api/vision/archives?kind=person&owner=alice'

    async def run():
        request = archive_client(service)
        assert not json.loads((await request(archive)).text)['pictures']
        pictures = json.loads((await request(archive, 'important')).text)['pictures']
        assert [r['label'] for r in pictures] == ['连续观察素材（身份待核）']
        link = pictures[0]['url']
        assert (await request(link)).body == photos.image('stone', 'alice', photo)
        assert not json.loads((await request(archive, 'ordinary')).text)['pictures']
        with pytest.raises(web.HTTPNotFound):
            await request(link)
        assert photos.image('stone', 'alice', photo)
        assert json.loads((await request(archive, 'important')).text)['pictures'] == pictures
        photos.withdraw_face_association('stone', 'alice', 'F1')
        assert not archive_cards(store, 'stone', 'person', 'alice')
        with pytest.raises(web.HTTPNotFound):
            await request(link)

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_portrait_usage_includes_hidden_material_and_refreshes_for_the_selected_person(store, monkeypatch):
    monkeypatch.delenv('JSHI_PERSON_PORTRAIT_BYTES', raising=False)
    monkeypatch.delenv('JSHI_IMPORTANT_PERSON_PORTRAIT_BYTES', raising=False)
    service = VisionService(store, store.config, Review())
    photos = PersonPhotos(store.root.parent)
    archive = '/api/vision/archives'
    person = archive + '?kind=person&owner='

    async def run():
        request = archive_client(service)

        async def data(path, tier=None):
            response = await request(path, tier)
            assert response.headers['Cache-Control'] == 'no-store'
            return json.loads(response.text)

        assert 'portrait_usage' not in await data(archive)
        assert 'portrait_usage' not in await data(person + 'missing')
        assert (await data(person + 'alice'))['portrait_usage']['used_bytes'] == 0
        sample = context(photos)
        size = len(photos.image('stone', 'alice', sample))
        photos.put('other', 'alice', image('green'))
        photos.set_budget('stone', 'bob', 4_250_123)
        ordinary = (await data(person + 'alice'))['portrait_usage']
        assert ordinary == {'used_bytes': size, 'limit_bytes': 10_000_000, 'custom': False}
        important = (await data(person + 'alice', 'important'))['portrait_usage']
        assert important == {'used_bytes': size, 'limit_bytes': 50_000_000, 'custom': False}
        assert (await data(person + 'alice', 'ordinary'))['portrait_usage'] == ordinary
        assert (await data(person + 'bob', 'important'))['portrait_usage'] == {
            'used_bytes': 0, 'limit_bytes': 4_250_123, 'custom': True,
        }
        frame = snapshot(store, 'blue', 1_700_000_000, '门口')
        store.record_place('stone', frame['frame'], 'room', '门', '门口', frame['id'])
        assert 'portrait_usage' not in await data(archive + '?kind=place&owner=room')

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_portrait_usage_display_is_decimal_and_hides_on_leave():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for the UI formatter test')
    page = (Path(__file__).parents[1] / 'src/jshi/vision/vision_ui.html').read_text()
    formatter = page[page.index('function renderPortraitUsage'):page.index('let archiveRequest')]
    test = """
    const assert = require('node:assert/strict');
    const panel = {}, amount = {}, bar = {};
    const $ = id => ({'portrait-usage':panel,'portrait-amount':amount,'portrait-progress':bar})[id];
    renderPortraitUsage({used_bytes:0,limit_bytes:10000000,custom:false});
    assert.equal(amount.textContent,'人物肖像库 · 已用 0 B / 预算 10 MB');
    renderPortraitUsage({used_bytes:12450,limit_bytes:50000000,custom:false});
    assert.equal(amount.textContent,'人物肖像库 · 已用 12.45 kB / 预算 50 MB');
    assert.equal(panel.title,'已用 12,450 字节，预算 50,000,000 字节');
    assert.equal(bar.max,50000000);
    assert.equal(bar.value,12450);
    renderPortraitUsage({used_bytes:1250000,limit_bytes:1000000,custom:true});
    assert.equal(amount.textContent,'人物肖像库 · 已用 1.25 MB / 自定义预算 1 MB · 超出 250 kB');
    assert.equal(bar.value,1000000);
    assert(!panel.hidden);
    renderPortraitUsage(null);
    assert(panel.hidden);
    """
    subprocess.run([node, '-e', formatter + test], check=True, timeout=8)
