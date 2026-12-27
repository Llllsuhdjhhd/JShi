import asyncio
import json
from dataclasses import replace
from io import BytesIO
from time import time

import pytest
pytest.importorskip('PIL')
from PIL import Image

from jshi.app.capture import CaptureSources, DESKTOP
from jshi.vision import VisionConfig, VisionStore, VisionService
from jshi.vision.model import VisionModel
from jshi.vision.memory import VisualMemory
from jshi.memory.contracts import MemoryBatch, MemoryExperience, BackendIngestResult
from jshi.memory.port import RecalledFragment
from jshi.voice.jev import VoiceJEV
from tests.test_voice import process


def image(color='red'):
    out = BytesIO()
    Image.new('RGB', (160, 120), color).save(out, 'PNG')
    return out.getvalue()


@pytest.fixture
def store(tmp_path):
    return VisionStore(tmp_path/'vision', VisionConfig(model='deepseek-flash', endpoint='https://example.test/v1'))


@pytest.fixture
def desktop_capture(store):
    captures = CaptureSources()
    session = captures.acquire(DESKTOP, 'test-desktop')
    store.set_capture('stone', session.capture_id)
    session.accepting = True
    return captures


def snapshot(store, color='red', at=None, description='客厅里有一个人。'):
    frame = store.add_frame('stone', image(color), at or time())
    return store.publish('stone', frame, description, change_degree='high')


def test_media_roundtrip_and_subject_isolation(store):
    s = snapshot(store)
    assert store.image(s['frame'], 'stone').startswith(b'\xff\xd8')
    assert store.latest('other') is None
    with pytest.raises(KeyError):
        store.image(s['frame'], 'other')
    with pytest.raises(ValueError):
        store.add_frame('stone', b'bad', float('nan'))
    with pytest.raises(Exception):
        store.add_frame('stone', b'bad', time())


def test_late_result_cannot_replace_new_scene(store):
    older = store.add_frame('stone', image(), time()-10)
    latest = snapshot(store)
    assert store.publish('stone', older, '旧现场') is None
    assert store.latest('stone')['id'] == latest['id']


def test_local_update_keeps_description_observation_time(store):
    first = snapshot(store, at=time()-10)
    newer = store.add_frame('stone', image('blue'), time())
    s = store.publish('stone', newer, first['description'], [{'class':'person','box':[.1,.1,.5,.5]}],
                      'local_detection', 'local', described_at=first['described_at'])
    assert s['captured'] > s['described_at']
    assert '描述依据' in store.render(s)


def test_memory_photo_survives_rolling_cleanup(store):
    kept = snapshot(store, at=time()-20)
    assert store.bind('stone', 'input-1', kept['id'])
    discarded = store.add_frame('stone', image('green'), time()-30)
    latest = snapshot(store, 'blue')
    store.config = replace(store.config, retention_seconds=1, rolling_bytes=1)
    store.cleanup()
    assert store.image(kept['frame'], 'stone')
    assert store.image(latest['frame'], 'stone')
    with pytest.raises(KeyError):
        store.image(discarded, 'stone')


def test_identical_media_and_bindings_are_deduplicated(store):
    s = snapshot(store)
    another = store.add_frame('stone', image(), time())
    store.bind('stone', 'input-1', s['id'])
    store.bind('stone', 'input-1', s['id'])
    with store.db() as c:
        assert c.execute('select count(*) from assets').fetchone()[0] == 1
        assert c.execute('select count(*) from bindings').fetchone()[0] == 1
    assert store.frame(another, 'stone')['asset'] == store.frame(s['frame'], 'stone')['asset']


def test_memory_budget_rejects_new_photo_but_keeps_old(store):
    first = snapshot(store)
    store.bind('stone', 'first', first['id'])
    store.config = replace(store.config, memory_bytes=1)
    assert store.bind('stone', 'repeat', first['id'])
    second = snapshot(store, 'blue')
    assert not store.bind('stone', 'new', second['id'])
    assert store.associated('stone', ['first'])


class Model:
    def __init__(self): self.calls = 0
    def describe(self, data, **kwargs):
        self.calls += 1
        return '这是客厅，一个人在画面左侧。'


class Detector:
    def __init__(self): self.rows = []; self.changed = False
    def detect(self, data): return self.rows, self.changed


def test_initial_cloud_then_local_movement_and_special_change(store):
    model, detector = Model(), Detector()
    service = VisionService(store, store.config, model, detector)
    detector.rows = [{'class':'person','track':1,'confidence':.9,'box':[.1,.1,.4,.7]}]
    try:
        first = service.process('stone', image(), time())
        assert model.calls == 1
        detector.changed = True
        detector.rows = [{'class':'person','track':1,'confidence':.9,'box':[.3,.1,.6,.7]}]
        second = service.process('stone', image('blue'), time())
        assert model.calls == 1 and second['reason'] == 'local_detection'
        assert second['described_at'] == first['described_at']
        detector.rows.append({'class':'person','track':2,'confidence':.9,'box':[.7,.1,.9,.7]})
        service.last_online[('stone','visual')] = 0
        assert service.process('stone', image(), time())['reason'] == 'change_or_refresh'
        assert model.calls == 2
    finally: service.close()


def test_unchanged_scene_does_not_save_periodic_photos(store):
    model = Model()
    service = VisionService(store, store.config, model, Detector())
    try:
        service.process('stone', image(), time())
        service.last_archive.clear()
        service.last_online.clear()
        service.process('stone', image('blue'), time())
        assert model.calls == 1
        with store.db() as c:
            assert c.execute('select count(*) from frames').fetchone()[0] == 1
            assert c.execute('select count(*) from snapshots').fetchone()[0] == 1
            assert c.execute('select count(*) from assets').fetchone()[0] == 1
    finally: service.close()


def test_recall_images_are_explicit_available_and_scene_deduplicated(store, monkeypatch):
    from contextlib import contextmanager
    first = snapshot(store, at=time()-20)
    frame = store.add_frame('stone', image('blue'), time()-10)
    second = store.publish('stone', frame, first['description'], reason='local_detection',
                           model='local', described_at=first['described_at'], change_degree='high')
    store.bind('stone', 's1', first['id'])
    store.bind('stone', 's2', second['id'])
    store.record_delivery('stone', {'segment':[first, second]}, {'segment':['with-image']})
    class Backend:
        def recall(self, *args, **kwargs):
            return (RecalledFragment('with-image', 'event', '有图的事件'),
                    RecalledFragment('no-image', 'event', '无图的事件'))
    calls = []
    original = store.db
    @contextmanager
    def counted():
        calls.append(1)
        with original() as c:
            yield c
    monkeypatch.setattr(store, 'db', counted)
    rows = store.associated_many('stone', [((), 'with-image'), ((), 'no-image')], images_only=True)
    assert len(calls) == 1
    assert len(rows[0]) == 1
    assert rows[0][0]['id'] == second['id']
    assert rows[0][0]['frame'] == first['frame']
    assert rows[1] == []
    with original() as c:
        c.execute('delete from frames where id in (?,?)', (first['frame'], second['frame']))
    assert store.associated_many('stone', [((), 'with-image')], images_only=True) == [[]]


def test_bad_model_result_does_not_replace_state(store):
    initial = snapshot(store)
    class Broken:
        def describe(self, *a, **kw): raise RuntimeError('offline')
    d = Detector(); d.changed = True
    service = VisionService(store, store.config, Broken(), d)
    try:
        with pytest.raises(RuntimeError): service.process('stone', image('blue'), time())
        assert store.latest('stone')['id'] == initial['id']
    finally: service.close()


def test_recall_action_uses_photo_without_replacing_current(store):
    old = snapshot(store, at=time()-10)
    store.bind('stone','input',old['id'])
    current = snapshot(store,'blue')
    service = VisionService(store, store.config, Model(), Detector())
    results = []; service.on_update = results.append
    try:
        assert not service.request_action('stone', '转头看向窗外')
        assert service.request_action('stone', f"回看照片 {old['frame']}：那个人在哪里？")
        result = service.action_future.result(timeout=3)
        assert '历史照片' in result['description']
        assert results and store.latest('stone')['id'] == current['id']
        assert not service.request_action('other', f"回看照片 {old['frame']}：查看")
    finally: service.close()


def test_failed_observation_can_retry_same_photo_and_question(store):
    snapshot(store)
    class Recovering(Model):
        def describe(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError('temporary network failure')
            return '恢复后的观察结果'
    service = VisionService(store, store.config, Recovering(), Detector())
    try:
        assert service.request_action('stone', '仔细看画面里的人')
        assert service.action_future.result(timeout=3) is None
        assert service.request_action('stone', '仔细看画面里的人')
        assert service.action_future.result(timeout=3)['description'] == '恢复后的观察结果'
        assert not service.request_action('stone', '仔细看画面里的人')
    finally:
        service.close()


@pytest.mark.parametrize('route', ['interpret', 'frame'])
def test_visual_operations_wait_without_blocking_http_loop(store, desktop_capture, monkeypatch, route):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from threading import Event
    from types import SimpleNamespace
    from jshi.vision.web import install_vision
    entered, release = Event(), Event()
    service = VisionService(store, store.config, Model(), Detector())
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return True
    monkeypatch.setattr(service, 'request_action' if route == 'interpret' else 'submit', delayed)
    async def deliver(*args): pass
    async def ping(request): return web.Response(text='ready')
    async def run():
        app = web.Application()
        install_vision(app, SimpleNamespace(vision=service), 'stone', deliver, captures=desktop_capture)
        app.router.add_get('/ping', ping)
        async with TestClient(TestServer(app)) as client:
            headers = {'Origin':str(client.make_url('')).rstrip('/'), 'X-Device-Stream':desktop_capture.active.token}
            kwargs = {'json':{'frame':'test'}} if route == 'interpret' else {'data':image()}
            pending = asyncio.create_task(client.post('/api/vision/'+route, headers=headers, **kwargs))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                response = await asyncio.wait_for(client.get('/ping'), .5)
                assert await response.text() == 'ready'
            finally:
                release.set()
                assert (await pending).status == 202
    try:
        asyncio.run(run())
    finally:
        release.set()
        service.close()


def test_image_adapter_sends_real_image_parts():
    payloads = []
    def send(p):
        payloads.append(p)
        return {'choices':[{'message':{'content':'两个人在桌旁。'}}]}
    model = VisionModel(VisionConfig(), send)
    assert model.describe(b'jpeg') == '两个人在桌旁。'
    block = payloads[0]['messages'][0]['content'][1]
    assert block['type']=='image_url' and block['image_url']['url'].startswith('data:image/jpeg;base64,')
    assert payloads[0]['enable_thinking'] is False


def test_image_adapter_rejects_empty_or_truncated_descriptions():
    import pytest
    for content, reason in [('', 'length'), ('只描述了一半', 'length')]:
        model = VisionModel(VisionConfig(), lambda p: {
            'choices': [{'message': {'content': content}, 'finish_reason': reason}]})
        with pytest.raises(ValueError):
            model.describe(b'jpeg')


def test_memory_batch_associations_and_recall(store):
    s = snapshot(store)
    store.bind('stone','fact-1',s['id']); store.bind('stone','fact-2',s['id'])
    class Backend:
        def ingest_batch(self, b):
            self.batch = b
            return BackendIngestResult('stone', stored_marks={e.segment_id:['event-'+e.segment_id] for e in b.experiences})
        def recall(self, *a, **kw): return (RecalledFragment('event-s1','event','说了你好'),)
    b = Backend(); memory = VisualMemory(b, store)
    batch = MemoryBatch('batch','stone',tuple(MemoryExperience('stone','你好',source_ids=(f'fact-{i}',),segment_id=f's{i}') for i in [1,2]),1,2)
    memory.ingest_batch(batch)
    assert sum(e.text.count('客厅里') for e in b.batch.experiences)==1
    assert all(e.ledger_text_chars == len('你好') for e in b.batch.experiences)
    recalled = memory.recall('stone','客厅')[0]
    assert recalled.visual_observations == ()
    assert '回看照片' not in recalled.content
    assert store.associated_many('stone', [((), recalled.event_id)], images_only=True)[0][0]['frame'] == s['frame']
    memory.ingest_batch(batch)
    assert all('客厅里' not in e.text for e in b.batch.experiences)
    rows = [json.loads(line) for line in (store.root.parent / 'memory_phase_timings.jsonl').read_text(encoding='utf-8').splitlines()]
    recall = next(row for row in rows if row['operation'] == 'recall')
    assert recall['returned_count'] == 1
    assert recall['backend_ms'] >= 0 and recall['visual_associations_ms'] >= 0
    assert recall['status'] == 'succeeded'
    assert '客厅' not in json.dumps(rows, ensure_ascii=False)
    ingest = next(row for row in rows if row['operation'] == 'ingest')
    assert all(ingest[name] >= 0 for name in ('lock_wait_ms', 'backend_ms', 'visual_prepare_ms', 'visual_delivery_ms'))


def test_change_grade_controls_photo_retention_and_selected_recall_numbering(store, process):
    from jshi.assembly.port import AssemblyFragment
    from types import SimpleNamespace
    first = snapshot(store)
    for degree, retained in [('none', False), ('low', False), ('medium', True), ('high', True)]:
        s = store.publish('stone', first['frame'], '环境描述 '+degree, change_degree=degree)
        assert store.bind('stone', 'source-'+degree, s['id']) == retained
    process.vision = SimpleNamespace(store=store, config=replace(store.config, cognition_images=True))
    state = process.assemble_current_state('stone', '测试')
    fragments = tuple(AssemblyFragment(source='memory', id='memory:'+degree, kind='fact', content='文字 '+degree,
                        source_ids=('source-'+degree,)) for degree in ['low', 'medium', 'high'])
    result = process._recall_media(replace(state, fragments=fragments, main_image='include'))
    assert len(result.input_parts) == 1
    assert result.input_parts[0]['label'] == '图片1'
    assert result.input_parts[0]['role'] == 'memory_overview'
    assert '图片' not in result.fragments[0].content
    assert all('图片1' in f.content for f in result.fragments[1:])
    from jshi.models.base import ModelRequest, _chat_payload
    from jshi.vision.main_media import MainImageGate
    gate = MainImageGate()
    args = dict(subject='stone',context='test',allowed=False,recalled_allowed=True,store=store)
    recalled = process._recall_media(replace(state, fragments=fragments, main_image='omit'))
    parts,tokens,refs = gate.prepare(recalled.input_parts, **args)
    assert not refs
    gate.commit('stone','test',tokens)
    assert gate.prepare(recalled.input_parts, **args)[0] == parts
    assert '回忆画面' in parts[0]['label']
    request = ModelRequest('subject_activity', '文字回忆中引用图片1', state.subject_state,
                           input_parts=parts)
    content = json.loads(_chat_payload('test', request))['messages'][1]['content']
    assert '图片1' in content[-2]['text']
    assert content[-1]['type'] == 'image_url'
    process.vision.config = replace(store.config, cognition_images=False)
    result = process._recall_media(replace(state, fragments=fragments))
    assert result.input_parts == ()
    assert '本轮未提供原图' in result.fragments[1].content


def test_environment_model_returns_validated_change_grade(store):
    payloads = []
    def transport(payload):
        payloads.append(payload)
        return {'choices':[{'message':{'content':json.dumps({'description':'有人走到门旁',
            'scene_relation':'same', 'change_degree':'medium', 'change_reason':'桌和门的布局相同，人的位置改变。'})}, 'finish_reason':'stop'}]}
    model = VisionModel(store.config, transport)
    result = model.observe(image(), previous='人在桌旁')
    assert result['change_degree'] == 'medium'
    assert payloads[0]['response_format'] == {'type':'json_object'}


def test_visual_diagnostic_write_failure_does_not_break_recall(store, monkeypatch):
    from pathlib import Path
    original = Path.open
    def fail_diagnostics(path, *args, **kwargs):
        if path.name == 'memory_phase_timings.jsonl':
            raise OSError('diagnostic file unavailable')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', fail_diagnostics)
    class Backend:
        def recall(self, *args, **kwargs):
            return (RecalledFragment('event-test', 'event', '有效记忆'),)
    memory = VisualMemory(Backend(), store)
    assert memory.recall('stone', '测试')[0].text == '有效记忆'


def test_visual_packet_uses_existing_jev_schema():
    import json
    from jshi.models import ModelResponse
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    class Judge:
        def generate(self, r):
            self.request=r
            return ModelResponse(text=json.dumps({'items':[{'i':1,'person':'unknown','certainty':'unknown','why':'observation'}],'level':2,'recall_memory':False}), model='fake')
    model=Judge()
    envelope=InputEnvelope('test','visual_environment',(InputPart('text','有人进入'),),SpeakerEvidence('visual',method='visual_scene'))
    result=VoiceJEV(model, mode='legacy').decide_envelope('stone',envelope,{'state':'completed','jev_scene':'recent scene'})
    assert model.request.purpose=='voice_jev'
    data=json.loads(model.request.input_text)
    assert data['input']['envelope']['source']=='visual_environment'
    assert data['scene']=='recent scene'
    assert result.main_prompt_hint['level']==2
    assert not hasattr(VoiceJEV,'decide_environment')


@pytest.mark.parametrize('explicit_photo', [False, True])
def test_main_uses_environment_and_keeps_raw_speech_separate(store, tmp_path, explicit_photo):
    from jshi.identity import IdentityRepository, IdentityProfile
    from jshi.subject.repository import SubjectRepository
    from jshi.subject.process import SubjectProcess
    from jshi.models import ModelResponse
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.models.prompt import build_user
    class Cognition:
        def generate(self,r): self.request=r; return ModelResponse(text='你好',model='fake')
    identities=IdentityRepository(tmp_path/'identity.json')
    identities.create(IdentityProfile('stone','匠石','测试','我是匠石'))
    model=Cognition(); vision=VisionService(store,store.config,Model(),Detector())
    p=SubjectProcess(SubjectRepository(tmp_path/'subject.sqlite3'),identities,model,vision=vision)
    if explicit_photo:
        frame=store.add_frame('stone', image(), time(), 'photo')
        s=store.publish('stone', frame, '客厅里有一个人。', change_degree='high')
    else:
        s=snapshot(store)
    e=InputEnvelope('test','text',(InputPart('text','你好'),),SpeakerEvidence('text','p1','来客','unknown'))
    try:
        result=p.experience('stone','你好',envelope=e)
        assert s['description'] in build_user(model.request)
        assert result.current_state.visual_snapshot['id']==s['id']
        from jshi.subject.domain import HistoryKind
        facts=p.repository.list_history('stone',kind=HistoryKind.FACT)
        raw=next(r for r in facts if r.event_type=='external_input')
        assert raw.content['text']=='你好'
        # Only explicitly supplied photos are attached to the utterance.
        if explicit_photo:
            assert store.associated('stone',[raw.id])[0]['id']==s['id']
        else:
            assert not store.associated('stone',[raw.id])
    finally: vision.close()


def test_visual_web_input_security_and_asynchronous_delivery(store, tmp_path, desktop_capture):
    from aiohttp.test_utils import TestClient, TestServer
    from aiohttp import web
    from types import SimpleNamespace
    from jshi.vision.web import install_vision
    vision=VisionService(store,store.config,Model(),Detector())
    class Repository:
        def add_history(self,r): pass
    p=SimpleNamespace(vision=vision,repository=Repository(),person_review_scene=lambda s:'现场')
    seen=[]
    async def deliver(s,d): seen.append(s)
    async def run():
        app=web.Application(client_max_size=10*1024*1024)
        install_vision(app,p,'stone',deliver,captures=desktop_capture)
        async with TestClient(TestServer(app)) as client:
            r=await client.post('/api/vision/frame',data=image())
            assert r.status==403
            origin=str(client.make_url('')).rstrip('/')
            r=await client.post('/api/vision/frame',data=image(),headers={'Origin':origin,'X-Captured-At':str(time()),'X-Device-Stream':desktop_capture.active.token})
            assert r.status==202
            for _ in range(100):
                if seen: break
                await asyncio.sleep(.01)
            assert seen
            state=await (await client.get('/api/vision')).json()
            photo=await client.get('/api/vision/photo/'+state['environment']['frame'])
            assert photo.status==200 and await photo.read()
    asyncio.run(run())


def test_camera_card_reads_the_full_field_at_its_sample_without_writing(store, desktop_capture, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from types import SimpleNamespace
    from jshi.vision.web import install_vision

    session = desktop_capture.active
    stamp = time() - 10
    def add(color, offset):
        return store.add_frame('stone', image(color), stamp+offset, 'browser', capture_id=session.capture_id)
    store.publish('stone', add('red', 0), '长桌上放着一本书。', model='test')
    store.publish('stone', add('blue', 3), '书翻开到第二页。', model='test')
    pending = add('green', 6)
    field = store.recent_field('stone', anchor_frame=pending)
    assert '长桌上放着一本书' in field['description'] and '书翻开到第二页' in field['description']
    with store.db() as db:
        before = db.execute('select count(*) from snapshots').fetchone()[0]

    service = VisionService(store, store.config, Model(), Detector())
    async def run():
        app = web.Application()
        install_vision(app, SimpleNamespace(vision=service), 'stone', None, captures=desktop_capture)
        async with TestClient(TestServer(app)) as client:
            url = '/api/vision?include_field=1'
            for _ in range(2):
                result = await (await client.get(url)).json()
                assert result['environment']['frame'] == pending
                assert result['environment_field'] == {
                    'description':field['description'], 'formed_at':stamp+3, 'as_of':stamp+6}
            with store.db() as db:
                assert db.execute('select count(*) from snapshots').fetchone()[0] == before
            default = await (await client.get('/api/vision')).json()
            assert 'environment_field' not in default
            assert store.snapshot(default['environment']['id'], 'stone')['frame'] == pending
            monkeypatch.setattr('jshi.vision.web.time', lambda:stamp+120)
            assert (await (await client.get(url)).json())['environment_field'] is None
    asyncio.run(run())


def test_camera_card_excludes_other_captures_devices_and_uploaded_photos(store, desktop_capture):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from types import SimpleNamespace
    from jshi.app.capture import CaptureSource
    from jshi.vision.web import install_vision

    capture = desktop_capture.active
    stamp = time() - 10
    def add(source, offset, capture_id):
        return store.add_frame('stone', image(), stamp+offset, source, capture_id=capture_id)
    store.publish('stone', add('browser', 0, capture.capture_id), '上一次的桌面观察。', model='test')
    service = VisionService(store, store.config, Model(), Detector())
    async def run():
        app = web.Application()
        install_vision(app, SimpleNamespace(vision=service), 'stone', None, captures=desktop_capture)
        async with TestClient(TestServer(app)) as client:
            async def field():
                return (await (await client.get('/api/vision?include_field=1')).json())['environment_field']
            desktop_capture.release(capture)
            assert await field() is None
            next_session = desktop_capture.acquire(DESKTOP, 'next-capture')
            next_session.accepting = True
            # The host changed capture before the sampler switched its live view.
            assert await field() is None
            desktop_capture.release(next_session)
            phone = desktop_capture.acquire(CaptureSource('phone','local-test-phone'), 'phone-run')
            phone.accepting = True
            store.set_capture('stone', phone.capture_id)
            assert await field() is None
            for index, source in enumerate(('photo', 'browser', 'phone-another-user')):
                store.publish('stone', add(source, index+1, phone.capture_id), '其他来源。', model='test')
                assert await field() is None
            pending = add('phone-local-test-phone-user', 4, phone.capture_id)
            assert await field() == {'description':'', 'formed_at':None, 'as_of':stamp+4}
            store.publish('stone', pending, '手机正面观察。', model='test')
            assert '手机正面观察' in (await field())['description']
            rear = add('phone-local-test-phone-environment', 5, phone.capture_id)
            store.publish('stone', rear, '手机背面观察。', model='test')
            description = (await field())['description']
            assert '手机背面观察' in description and '手机正面观察' not in description
    asyncio.run(run())


def test_visual_database_wait_does_not_block_http_loop(store, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from threading import Event
    from types import SimpleNamespace
    from jshi.vision.web import install_vision
    entered, release = Event(), Event()
    def delayed(subject, *, read_only=False):
        entered.set()
        assert release.wait(3)
        return None
    monkeypatch.setattr(store, 'latest_sample', delayed)
    vision = VisionService(store, store.config, Model(), Detector())
    async def deliver(*args): pass
    async def ping(request): return web.Response(text='ready')
    async def run():
        app = web.Application()
        install_vision(app, SimpleNamespace(vision=vision), 'stone', deliver, captures=CaptureSources())
        app.router.add_get('/ping', ping)
        async with TestClient(TestServer(app)) as client:
            pending = asyncio.create_task(client.get('/api/vision'))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                response = await asyncio.wait_for(client.get('/ping'), .5)
                assert await response.text() == 'ready'
            finally:
                release.set()
                await pending
    try:
        asyncio.run(run())
    finally:
        release.set()
        vision.close()


def test_slow_cloud_does_not_block_local_sampling_or_photo_archive(store):
    from threading import Event
    entered, release = Event(), Event()
    class Slow:
        def describe(self, *a, **kw):
            entered.set()
            assert release.wait(3)
            return '初始现场'
    service = VisionService(store, store.config, Slow(), Detector())
    try:
        service.submit('stone', image(), time())
        assert entered.wait(2)
        service.last_archive.clear()
        service.submit('stone', image('blue'), time())
        for _ in range(100):
            import time as clock
            with store.db() as c:
                count=c.execute('select count(*) from frames').fetchone()[0]
            if count>=2: break
            clock.sleep(.01)
        assert count>=2 and store.latest('stone') is None
        release.set()
    finally:
        release.set(); service.close()


@pytest.mark.parametrize('arrival_seconds', [.005, .01, .02])
def test_background_speech_and_slow_vision_do_not_starve_direct_question(store, process, arrival_seconds):
    from threading import Event
    from tests.test_voice import FakeCloud, Model as Cognition
    from jshi.app.voice import VoiceConversation
    from jshi.voice.volc import Transcript
    entered, release, main_entered = Event(), Event(), Event()
    class SlowVision:
        def describe(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)
            return '测试现场'
    class Main(Cognition):
        def generate(self, request):
            if '匠石，你听得到吗' in request.input_text:
                main_entered.set()
            return super().generate(request)
    class Judge:
        name = 'test-entry'
        def generate(self, request):
            from jshi.models import ModelResponse
            lines = json.loads(request.input_text)['input']['lines']
            direct = any('匠石，你听得到吗' in row['text'] for row in lines)
            return ModelResponse(text=json.dumps({'items':[
                {'i':row['i'],'person':'unknown','certainty':'unknown','why':'测试声音，无身份依据'}
                for row in lines], 'level':3, 'recall_memory':False,
                'control':'redirect' if direct else 'keep', 'route':'main' if direct else 'background',
                'decision_reason':'明确提问' if direct else '背景台词',
                'decision_refs':[f"I{lines[0]['i']}"]}),model=self.name)
    service = VisionService(store, store.config, SlowVision(), Detector())
    process.vision, process.cognition = service, Main()
    noise = ['我已经', 'J', 'T THE WEST', '作业做好了吗', '嗯']
    async def run():
        messages = []
        async def send(message): messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
            jev=VoiceJEV(Judge(), mode='legacy'), input_pause_s=.02, input_max_batch_s=.05)
        stop = asyncio.Event()
        async def produce():
            i = 0
            while not stop.is_set():
                text = '匠石，你听得到吗' if i == 6 else noise[i % len(noise)]
                await c.accept(Transcript(text, 'A', i*1000, i*1000+900, True))
                service.submit('stone', image('blue'), time())
                i += 1
                await asyncio.sleep(arrival_seconds)
        task = asyncio.create_task(produce())
        try:
            assert await asyncio.to_thread(main_entered.wait, 3), {
                'notices':[m for m in messages if m.get('type') == 'notice'],
                'requests':[r.input_text for r in process.cognition.requests]}
            assert not release.is_set() and not task.done()
            assert not any('photo unavailable' in str(m) for m in messages)
        finally:
            stop.set()
            await task
            release.set()
            # The assertion above measures direct-question latency while noise
            # continues. Close cancels remaining noise; draining every queued
            # background fragment is not a separate latency requirement.
            await c.close()
    try:
        service.submit('stone', image(), time())
        assert entered.wait(2)
        asyncio.run(run())
    finally:
        release.set()
        service.close()


def test_cloud_description_merges_with_newer_local_positions(store):
    first=snapshot(store,at=time()-20)
    cloud_frame=store.add_frame('stone',image('green'),time()-10)
    local_frame=store.add_frame('stone',image('blue'),time())
    local=store.publish('stone',local_frame,first['description'],[{'class':'person','box':[.4,.1,.7,.8]}],
                        'local_detection','local',described_at=first['described_at'])
    cloud=store.publish('stone',cloud_frame,'有人走到桌旁。',model='cloud')
    assert cloud['frame']==local_frame and cloud['description_frame']==cloud_frame
    assert cloud['detections']==local['detections']
    assert cloud['described_at']<cloud['captured']
    completed = store.latest_completed('stone')
    assert completed['frame'] == completed['description_frame'] == cloud_frame
    assert completed['description'] == cloud['description'] and not completed['detections']
    assert store.latest_sample('stone')['description_model'] == 'cloud'
    store.add_frame('stone', image('yellow'), time())
    carried = store.latest_sample('stone')
    assert carried['model'] == 'local' and carried['description_model'] == 'cloud'
    # Reopen an old database with only the composite display record.
    with store.db() as c:
        c.execute('delete from completed_current')
        c.execute('delete from snapshots where id=?', (completed['id'],))
    recovered = VisionStore(store.root, store.config).latest_completed('stone')
    assert recovered['frame'] == cloud_frame and recovered['description'] == cloud['description']


def test_full_photo_budget_preserves_text_association(store):
    first=snapshot(store)
    store.bind('stone','first',first['id'])
    store.config=replace(store.config,memory_bytes=1,rolling_bytes=1,retention_seconds=1)
    second=snapshot(store,'blue')
    assert not store.bind('stone','second',second['id'])
    snapshot(store,'green')
    store.cleanup()
    s=store.associated('stone',['second'])[0]
    assert s['description']==second['description'] and not s['image_available']


def test_shared_clock_keeps_source_time_and_offset(store):
    from jshi.core.media import map_source_time
    source=time()-120
    captured=map_source_time(source,120)
    frame=store.add_frame('stone',image(),captured,source_time=source,clock_offset=120,clock_uncertainty=.01)
    s=store.publish('stone',frame,'现场')
    assert s['envelope']['source_time']==source
    assert s['envelope']['captured_at']==captured
    assert s['envelope']['clock_uncertainty']==.01


def test_environment_enters_existing_voice_turn_worker(store, tmp_path):
    from tests.test_voice import FakeCloud, Model
    from jshi.app.voice import VoiceConversation
    from jshi.subject.process import SubjectProcess
    from jshi.subject.repository import SubjectRepository
    from jshi.identity import IdentityRepository, IdentityProfile
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    identities=IdentityRepository(tmp_path/'identity.json')
    identities.create(IdentityProfile('stone','匠石','测试','我是匠石'))
    vision=VisionService(store,store.config,Model(),Detector())
    p=SubjectProcess(SubjectRepository(tmp_path/'subject.db'),identities,Model(),vision=vision)
    s=snapshot(store)
    async def run():
        async def send(m): pass
        c=VoiceConversation(p,'stone',FakeCloud(),send)
        e=InputEnvelope('environment','visual_environment',(InputPart('text','环境中有人进入。'),),
            SpeakerEvidence('environment',label='环境观察',method='visual_scene'),visual_snapshot_id=s['id'])
        try:
            c.turn_queue.put_nowait((e,c.epoch))
            await asyncio.wait_for(c.turn_queue.join(),3)
            assert len(p.cognition.requests)==1
            assert p.cognition.requests[0].input_text=='环境中有人进入。'
            assert c.debug_history[0]['input']['source']=='visual_environment'
        finally: await c.close()
    try: asyncio.run(run())
    finally: vision.close()


def test_visual_call_budget_is_shared_and_persistent(store):
    store.config=replace(store.config,max_calls_per_hour=1)
    assert store.claim_call('stone')
    reopened=VisionStore(store.root,store.config)
    assert not reopened.claim_call('stone')
    assert reopened.claim_call('other')


def test_older_cloud_completion_keeps_newer_change_pending(store):
    from threading import Event
    entered, release = Event(), Event()
    class Slow:
        def describe(self, *a, **kw):
            entered.set()
            assert release.wait(3)
            return '较早的环境描述'
    service = VisionService(store, store.config, Slow(), Detector())
    try:
        captured = time()
        service.submit('stone', image(), captured)
        assert entered.wait(2)
        with service.lock:
            service.dirty[('stone', 'visual')] = captured + .01
        release.set()
        service.online_future.result(timeout=2)
        assert ('stone', 'visual') in service.dirty
    finally:
        release.set()
        service.close()


def test_switching_visual_source_refreshes_scene(store):
    service = VisionService(store, store.config, Model(), Detector())
    try:
        first = service.process('stone', image(), time(), 'first-camera')
        second = service.process('stone', image(), time(), 'second-camera')
        assert first and second and second['model'] == store.config.model
        assert second['envelope']['source'] == 'second-camera'
    finally:
        service.close()


def test_blank_visual_key_falls_back_to_provider_key(monkeypatch):
    monkeypatch.setenv('JSHI_VISION_API_KEY', '')
    monkeypatch.setenv('JSHI_API_DEEPSEEK_API_KEY', 'test-only-key')
    assert VisionConfig.from_env().api_key == 'test-only-key'


def test_quick_look_defaults_to_the_4b_and_a_blank_pair_shares(monkeypatch):
    from jshi.vision.config import BRIEF_MLX_ENDPOINT, BRIEF_MLX_MODEL, brief_deployment
    monkeypatch.delenv('JSHI_VISION_BRIEF_MODEL', raising=False)
    monkeypatch.delenv('JSHI_VISION_BRIEF_ENDPOINT', raising=False)
    assert brief_deployment() == (BRIEF_MLX_MODEL, BRIEF_MLX_ENDPOINT)
    config = VisionConfig.from_env()
    assert (config.brief_model, config.brief_endpoint) == (BRIEF_MLX_MODEL, BRIEF_MLX_ENDPOINT)
    monkeypatch.setenv('JSHI_VISION_BRIEF_MODEL', '')
    monkeypatch.setenv('JSHI_VISION_BRIEF_ENDPOINT', '')
    assert brief_deployment() is None
    shared = VisionConfig.from_env()
    assert (shared.brief_model, shared.brief_endpoint) == ('', '')


def test_visual_loopback_proxy_preserves_provider_auth_and_json_format(monkeypatch):
    from jshi.vision.config import MLX_MODEL
    from jshi.vision.model import observation_format

    endpoint = 'http://localhost:18770/v1'
    proxy = 'http://127.0.0.1:3210/v1'
    monkeypatch.setenv('JSHI_MLX_MODEL', 'local/another-vlm')
    monkeypatch.setenv('JSHI_MLX_ENDPOINT', endpoint)
    monkeypatch.setenv('JSHI_VISION_API_KEY', 'test-proxy-key')
    monkeypatch.setenv('JSHI_API_DEEPSEEK_ENDPOINT', proxy)
    monkeypatch.delenv('JSHI_VISION_ENDPOINT', raising=False)
    monkeypatch.setenv('JSHI_VISION_MODEL', 'cloud-proxied-model')
    requests = []
    def capture(request, timeout):
        requests.append(request)
        return BytesIO(b'{}')
    monkeypatch.setattr('jshi.vision.model.urlopen', capture)
    def send(config):
        model = VisionModel(config)
        model.transport({'model': config.model, 'messages': [], 'response_format': {'type': 'json_object'}})
        return requests[-1], json.loads(requests[-1].data)['response_format']

    config = VisionConfig.from_env()
    assert (config.model, config.endpoint, config.local_mlx) == ('cloud-proxied-model', proxy, False)
    assert VisionModel(config).local_vision_route() is None
    request, fmt = send(config)
    assert request.full_url == proxy + '/chat/completions'
    assert request.get_header('Authorization') == 'Bearer test-proxy-key' and fmt == {'type':'json_object'}

    for name in (MLX_MODEL, 'local/another-vlm'):
        monkeypatch.setenv('JSHI_VISION_MODEL', name)
        config = VisionConfig.from_env()
        assert (config.model, config.endpoint, config.local_mlx) == (name, endpoint, True)
        request, fmt = send(config)
        assert not request.has_header('Authorization') and fmt == observation_format()

    monkeypatch.delenv('JSHI_VISION_MODEL')
    monkeypatch.setenv('JSHI_VISION_ENDPOINT', 'https://cloud.example.test/v1')
    assert VisionConfig.from_env().model == 'deepseek-flash'
    monkeypatch.setenv('JSHI_VISION_ENDPOINT', endpoint)
    assert VisionConfig.from_env().model == 'local/another-vlm'


def test_pack_freezes_latest_completed_photo_and_matching_description(store):
    from jshi.core.inputpack import pack_input, packet
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    first=snapshot(store,at=time()-20)
    store.add_frame('stone',image('blue'),time())
    service=VisionService(store,store.config,Model(),Detector())
    try:
        for source in ['web_text','voice','video','photo']:
            raw=InputEnvelope('test',source,(InputPart('text','当前文字'),),SpeakerEvidence('person'))
            packed=pack_input(raw,service,'stone')
            data=packet(packed,service,'stone')
            assert packed.text==raw.text
            assert data['environment']['frame']==data['environment']['description_frame']==first['frame']
            assert data['environment']['described_at']==data['environment']['captured']
            assert any(p.reference==first['frame'] for p in packed.parts)
            store.add_frame('stone',image('green'),time())
            assert pack_input(packed,service,'stone')==packed
    finally: service.close()


def test_local_refresh_paces_stable_frames_and_coalesces_changes_while_voice_reads(store, monkeypatch):
    from threading import Event
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.core.inputpack import pack_input, packet
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    now = [100.]
    monkeypatch.setattr('jshi.vision.service.monotonic', lambda: now[0])
    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL, max_calls_per_hour=1)
    detector = Detector()
    calls, updates = [], []
    entered, release, changed_done = Event(), Event(), Event()

    class SlowModel:
        def describe(self, data):
            with Image.open(BytesIO(data)) as photo:
                calls.append(photo.getpixel((10, 10)))
            if len(calls) == 1:
                now[0] += 3.
            elif len(calls) == 2:
                entered.set()
                assert release.wait(5)
            return f'观察 {len(calls)}'

    service = VisionService(store, cfg, SlowModel(), detector)
    def updated(result):
        updates.append(result)
        changed_done.set()
    service.on_update = updated
    raw = InputEnvelope('test','voice',(InputPart('text','我说完了'),),SpeakerEvidence('p'))
    base = time() - 20
    def sample(color, offset, changed=False):
        detector.changed = changed
        service.submit('stone', image(color), base + offset)
        service.executor.submit(lambda: None).result(timeout=3)
    try:
        empty = pack_input(raw, service, 'stone')
        first = service.process('stone', image('white'), base)
        assert first['reason'] == 'initial' and pack_input(empty, service, 'stone') == empty
        now[0] = 104.4
        sample('white', 1)
        assert len(calls) == 1
        now[0] = 104.5
        sample('white', 2)
        assert entered.wait(2)
        sample('red', 3, True)
        sample('blue', 4, True)
        sample('lime', 5)
        frozen = pack_input(raw, service, 'stone')
        assert packet(frozen, service, 'stone')['environment']['id'] == first['id']
        assert service.online_pending is not None and len(calls) == 2
        release.set()
        # Only scene changes are dispatched as new conversational events.
        assert changed_done.wait(3)
        current = store.latest_completed('stone')
        assert len(calls) == 3 and calls[-1][1] > 240
        assert [r['reason'] for r in updates] == ['scene_change']
        assert current['captured'] == base + 5 and current['description'] == '观察 3'
        assert current['frame'] == current['description_frame']
        assert pack_input(frozen, service, 'stone') == frozen
        with store.db() as c:
            assert c.execute('select count(*) from calls').fetchone()[0] == 0
    finally:
        release.set()
        service.close()


def test_newest_capture_survives_late_upload_and_busy_model_worker(store):
    from threading import Event
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    detecting, resume_detection = Event(), Event()
    worker_busy, resume_model, published = Event(), Event(), Event()
    detected, interpreted = [], []

    def color(data):
        with Image.open(BytesIO(data)) as frame:
            channels = frame.getpixel((10, 10))
            return ('red', 'green', 'blue')[channels.index(max(channels))]

    class HeldDetector:
        def detect(self, data):
            detected.append(color(data))
            detecting.set()
            assert resume_detection.wait(4)
            return [], True

    class RecordingModel:
        def describe(self, data):
            interpreted.append(color(data))
            return '已完成'

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    service = VisionService(store, cfg, RecordingModel(), HeldDetector())
    service.on_update = lambda result: published.set()

    def occupy_model_worker():
        worker_busy.set()
        assert resume_model.wait(4)

    base = time() - 10
    try:
        service.model_executor.submit(occupy_model_worker)
        assert worker_busy.wait(2)
        service.submit('stone', image('red'), base)
        assert detecting.wait(2)
        service.submit('stone', image('lime'), base + 3)
        service.submit('stone', image('blue'), base + 2)  # An older upload arrives last.
        resume_detection.set()
        service.executor.submit(lambda: None).result(timeout=2)
        resume_model.set()
        assert published.wait(2)
        service.model_executor.submit(lambda: None).result(timeout=2)
        assert detected == ['red', 'green']
        assert interpreted == ['green']
        assert store.latest_completed('stone')['captured'] == base + 3
    finally:
        resume_detection.set()
        resume_model.set()
        service.close()


def test_legacy_image_setting_reaches_shared_jev_as_text(store):
    import json
    from jshi.core.inputpack import pack_input
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence
    from jshi.models import ModelResponse
    from jshi.models.base import _chat_payload
    store.config=replace(store.config,jev_images=True)
    s=snapshot(store)
    service=VisionService(store,store.config,Model(),Detector())
    class Judge:
        def generate(self,r):
            self.request=r
            return ModelResponse(text=json.dumps({'items':[{'i':1,'person':'unknown','certainty':'unknown','why':'图像材料'}],'level':2,'recall_memory':False}),model='test')
    model=Judge()
    try:
        e=pack_input(InputEnvelope('test','photo',(InputPart('text','观察'),),SpeakerEvidence('photo',method='visual_scene')),service,'stone')
        VoiceJEV(model, mode='legacy').decide_envelope('stone',e,{'state':'completed'},vision=service)
        assert 'base64' not in model.request.input_text
        body=json.loads(_chat_payload('test',model.request))
        content=body['messages'][1]['content']
        assert isinstance(content, str) and s['description'] in content
        assert all(part['kind'] != 'image' and 'image_url' not in part for part in model.request.input_parts)
        assert model.request.purpose=='voice_jev'
    finally: service.close()


def test_sampling_without_description_and_late_frame(store):
    latest=store.add_frame('stone',image(),time())
    store.add_frame('stone',image('blue'),time()-10)
    sample=store.latest_sample('stone')
    assert sample['frame']==latest and sample['described_at']==0
    assert sample['description_model']==''
    store.config=replace(store.config,rolling_bytes=1,retention_seconds=.001)
    store.cleanup()
    assert store.image(latest,'stone')


def test_visual_capture_requires_active_voice(store):
    from aiohttp.test_utils import TestClient, TestServer
    from aiohttp import web
    from types import SimpleNamespace
    from jshi.vision.web import install_vision
    service=VisionService(store,store.config,Model(),Detector())
    async def deliver(*a): pass
    async def run():
        app=web.Application()
        install_vision(app,SimpleNamespace(vision=service),'stone',deliver,captures=CaptureSources())
        async with TestClient(TestServer(app)) as c:
            origin=str(c.make_url('')).rstrip('/')
            r=await c.post('/api/vision/frame',data=image(),headers={'Origin':origin})
            assert r.status==409
    asyncio.run(run())


def test_description_request_excludes_scene_and_previous(store):
    seen=[]
    def transport(payload):
        seen.append(payload)
        return {'choices':[{'message':{'content':'观察结果'}}]}
    model=VisionModel(store.config,transport)
    model.describe(image(),scene='有人刚提到门口的桌子',previous='先前环境',question='桌子在哪里？')
    text=seen[0]['messages'][0]['content'][0]['text']
    assert '有人刚提到门口的桌子' not in text
    assert '先前环境' not in text
    assert '桌子在哪里？' in text
    assert '不作为画面证据' in text
    assert seen[0]['messages'][0]['content'][1]['type'] == 'image_url'


def test_change_comparison_keeps_previous_separate_from_description(store):
    seen = []
    def transport(payload):
        seen.append(payload)
        return {'choices':[{'message':{'content':json.dumps({
            'description':'桌旁无人', 'scene_relation':'same', 'change_degree':'medium', 'change_reason':'前后都可见同一张桌子，桌旁的人已不在。'})}}]}
    model = VisionModel(store.config, transport)
    result = model.observe(image(), previous='有人在桌旁', scene='刚才在讨论门口')
    assert result['description'] == '桌旁无人'
    assert len(seen) == 1
    text = seen[0]['messages'][0]['content'][0]['text']
    assert '有人在桌旁' in text
    assert '用于scene_relation、change_degree、change_reason和scene_account，不得写入description' in text
    assert '刚才在讨论门口' not in text
    assert result['change_degree'] == 'medium'
    assert '区分镜头移动、取景和遮挡变化与现场状态变化' in text
    assert '首次观察为high' not in text


@pytest.mark.parametrize('previous', ['', '   '])
def test_single_image_never_claims_change_even_if_model_does(store, previous):
    seen = []
    def transport(payload):
        seen.append(payload)
        return {'choices':[{'message':{'content':json.dumps({
            'description':'桌旁有人', 'change_degree':'high', 'change_reason':'首次观察'})}}]}
    result = VisionModel(store.config, transport).observe(image(), previous=previous)
    text = seen[0]['messages'][0]['content'][0]['text']
    assert '只描述当前图片，不判断前后变化' in text
    assert '比较历史图或此前环境描述' not in text
    assert '变化比较材料' not in text
    assert result == {'description':'桌旁有人', 'scene_relation':'uncertain', 'change_degree':'unknown',
                      'place_relation':'unknown', 'arrival_kind':'无', 'arrival_detail':'',
                      'change_reason':'未提供历史比较材料，仅完成当前观察。'}


@pytest.mark.parametrize('has_current', [False, True])
def test_service_current_only_does_not_trust_provider_change_grade(store, has_current):
    class Provider:
        def observe(self, data):
            return {'description':'当前有人', 'change_degree':'high', 'change_reason':'猜测变化'}
    service = VisionService(store, store.config, Provider(), Detector())
    current = snapshot(store)
    try:
        assert service._observe('stone', current['frame'], current if has_current else None) == (
            '当前有人', 'unknown', '未提供历史比较材料，仅完成当前观察。')
    finally:
        service.close()


def test_visual_service_does_not_forward_scene_or_previous_to_text_provider(store):
    class Provider:
        def __init__(self): self.calls = []
        def describe(self, data, **kwargs):
            self.calls.append(kwargs)
            return '当前图像描述'
    model = Provider()
    service = VisionService(store, store.config, model, Detector())
    service.scene_context = lambda: pytest.fail('视觉描述不应读取片场')
    current = snapshot(store)
    try:
        assert service._observe('stone', current['frame'], current) == ('当前图像描述', 'unknown', '')
        assert service.recall_image('stone', current['frame'], '看桌旁') == '当前图像描述'
        assert model.calls == [{}, {'question':'看桌旁'}]
    finally:
        service.close()


def test_stable_sampling_reuses_saved_scene_without_new_frames(store):
    class Stable:
        def detect(self,data): return [], False
    service=VisionService(store,store.config,Model(),Stable())
    try:
        initial=service.process('stone',image(),time())
        service.process('stone',image('blue'),time())
        service.process('stone',image('green'),time())
        last=store.latest_sample('stone')
        assert last['frame'] == initial['frame']
        with store.db() as c:
            assert c.execute('select count(*) from frames').fetchone()[0] == 1
    finally: service.close()


def test_gradual_pixel_change_is_compared_with_last_saved_scene():
    from jshi.vision.local import ChangeDetector
    detector = ChangeDetector()
    assert detector.detect(image((0, 0, 0)))[1]
    assert not detector.detect(image((10, 10, 10)))[1]
    assert not detector.detect(image((20, 20, 20)))[1]
    assert detector.detect(image((40, 40, 40)))[1]


def test_changed_scene_is_described_after_cooldown_even_when_now_stable(store, monkeypatch):
    class Frames:
        def __init__(self): self.changes=iter((True, True, False))
        def detect(self, data): return [], next(self.changes)
    now=[time()]
    monkeypatch.setattr('jshi.vision.service.time', lambda:now[0])
    model=Model()
    service=VisionService(store, store.config, model, Frames())
    try:
        service.process('stone', image(), now[0])
        now[0]+=1
        service.process('stone', image('blue'), now[0])
        assert model.calls==1
        now[0]+=store.config.cooldown_seconds
        result=service.process('stone', image('blue'), now[0])
        assert model.calls==2
        assert result['described_at']==now[0]
        assert ('stone','visual') not in service.dirty
    finally: service.close()


def test_mixed_inputs_preserve_text_and_media(process):
    from tests.test_voice import FakeCloud
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import InputEnvelope, InputPart, SceneUtterance, SpeakerEvidence
    async def run():
        async def send(m): pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            voice=SpeakerEvidence('person','lux-id','lux','recognized','voiceprint_match')
            visual=SpeakerEvidence('visual',method='visual_scene')
            u=SceneUtterance('语音内容',voice,1,2,input_id='speech',received_at_ms=10)
            v=SceneUtterance('视觉观察',visual,0,0,input_id='visual',received_at_ms=20)
            a=InputEnvelope('test','microphone',(InputPart('text','语音内容'),InputPart('audio',reference='audio')),voice,current_utterances=(u,))
            b=InputEnvelope('test','visual_environment',(InputPart('text','视觉观察'),InputPart('image',reference='photo')),visual,current_utterances=(v,),deferred_interrupt=True)
            merged=c.merge_envelopes([a,b])
            assert '语音内容' in merged.text and '视觉观察' in merged.text
            assert {p.kind for p in merged.parts}=={'text','audio','image'}
            assert merged.source=='mixed'
            assert c._jev_batch((v,))[0]['who']=='unknown'
            assert c._jev_batch((v,))[0]['voice_evidence']['strength']=='unavailable'
        finally: await c.close()
    asyncio.run(run())


def test_actual_visual_request_keeps_expression_evidence_separate_from_emotion(store):
    seen=[]
    def transport(payload):
        seen.append(payload)
        return {'choices':[{'message':{'content':'{"description":"画面左侧人物皱眉，面部细节部分遮挡。","change_degree":"unknown"}'}}]}
    from jshi.vision.model import VisionModel
    value=VisionModel(store.config,transport).observe(image())
    content=seen[0]['messages'][0]['content']
    assert '只有正面清晰且幅度明显的表情' in content[0]['text']
    assert '不推断心理状态' in content[0]['text']
    assert '脸部偏小、侧脸、遮挡或模糊时留作未知' in content[0]['text']
    assert '不要照抄上一帧的表情描述' in content[0]['text']
    assert [p['type'] for p in content]==['text','image_url']
    assert value['change_degree']=='unknown'


def test_capture_handoff_discards_delayed_processing_and_keeps_history(store):
    from jshi.core.inputpack import pack_input
    from jshi.core.envelope import InputEnvelope, InputPart, SpeakerEvidence

    envelope = InputEnvelope('talk', 'voice', (InputPart('text', '看看这里'),), SpeakerEvidence('person'))
    service = VisionService(store, store.config, Model(), Detector())
    try:
        store.set_capture('stone', 'old')
        stamp = time()
        photo = store.add_frame('stone', image(), stamp, 'desk', capture_id='old')
        saved = store.publish('stone', photo, '电脑的画面')
        store.set_capture('stone', 'new')
        assert not pack_input(envelope, service, 'stone').visual_snapshot_id
        assert service.process('stone', image(), stamp, 'desk', {'capture_id':'old'}) is None
        assert store.publish('stone', photo, '迟到的电脑描述', model='cloud') is None
        front = store.add_frame('stone', image('blue'), stamp, 'front', capture_id='new')
        assert not store.latest_sample('stone')['described_at']
        store.publish('stone', front, '前置镜头的画面')
        back = store.add_frame('stone', image('green'), stamp+0.01, 'back', capture_id='new')
        assert not store.frame_is_live('stone', front, 'new')
        assert store.publish('stone', front, '迟到的前置描述', model='cloud') is None
        live = store.latest_sample('stone')
        assert (live['frame'], live['description_frame'], live['described_at']) == (back, back, 0)
        assert store.frame_is_live('stone', back, 'new')
        # The historical snapshot still names and describes the original photo.
        assert store.snapshot(saved['id'], 'stone')['description'] == '电脑的画面'
        store.set_capture('stone', '')
        assert store.publish('stone', back, '断开后的结果') is None
    finally:
        service.close()


@pytest.mark.parametrize('local_model', [True, False], ids=['local-mlx', 'cloud'])
def test_late_inference_never_enters_next_capture(store, local_model):
    from threading import Event
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    entered, release = Event(), Event()
    class SlowFirst:
        def __init__(self):
            self.calls = 0

        def describe(self, data):
            self.calls += 1
            if self.calls == 1:
                entered.set()
                assert release.wait(4)
                return '旧设备'
            return '新设备'

    config = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL) if local_model else store.config
    service = VisionService(store, config, SlowFirst(), Detector())
    updates = []
    service.on_update = updates.append
    stamp = time()
    try:
        store.set_capture('stone', 'one')
        service.submit('stone', image(), stamp, 'camera', clock={'capture_id':'one'})
        assert entered.wait(2)
        store.set_capture('stone', 'two')
        # The same source reconnects with an earlier source timestamp.
        service.submit('stone', image('blue'), stamp-1, 'camera', clock={'capture_id':'two'})
        service.executor.submit(lambda: None).result(timeout=2)
        assert store.latest_completed('stone') is None
        release.set()
        service.model_executor.submit(lambda: None).result(timeout=2)
        # The first task can enqueue the second while the executor sentinel is waiting.
        service.model_executor.submit(lambda: None).result(timeout=2)
        assert store.latest_completed('stone')['description'] == '新设备'
        assert [item['description'] for item in updates] == ['新设备']
    finally:
        release.set()
        service.close()

def test_visual_focus_survives_original_expiry_and_recall(store, process):
    from jshi.assembly.port import AssemblyFragment
    from jshi.vision.main_media import MainImageGate
    from types import SimpleNamespace
    from PIL import Image
    original = BytesIO()
    Image.new('RGB',(1200,800),'red').save(original,format='JPEG')
    frame = store.add_frame('stone',original.getvalue(),time()-30)
    first = store.publish('stone',frame,'书在桌边',change_degree='high')
    assert store.bind('stone','yesterday',first['id'])
    assert store.save_focus('stone',first['id'],'编号',[0,0,.5,.5],'yesterday')
    live = snapshot(store,'blue')
    store.config=replace(store.config,retention_seconds=1)
    store.cleanup()
    process.vision=SimpleNamespace(config=replace(store.config,cognition_images=True),store=store)
    state = process.assemble_current_state('stone','昨天书的编号是什么')
    frag = AssemblyFragment(source='memory',id='memory:book',kind='fact',content='以前的书',source_ids=('yesterday',))
    recalled=process._recall_media(replace(state,fragments=(frag,),input_parts=({'kind':'image','reference':live['frame']},)))
    parts,_,refs=MainImageGate().prepare(recalled.input_parts,subject='stone',context='now',allowed=True,
                                        recalled_allowed=True,store=store)
    assert [p['role'] for p in parts]==['current','memory_overview','memory_crop']
    assert refs==(live['frame'],)
    assert Image.open(BytesIO(store.image(frame,'stone'))).width==512
    assert Image.open(BytesIO(store.memory_view('stone',frame,'编号',[0,0,.5,.5]))).size==(600,400)
    with pytest.raises(KeyError):
        store.memory_view('other',frame,'编号',[0,0,.5,.5])


def test_scene_evidence_and_focus_actions_are_bound_to_the_observed_frame(store):
    from jshi.vision.scene import scene_history
    start = time()-10
    store.set_capture('stone','camera-a')
    first = store.add_frame('stone',image(),start,'browser',capture_id='camera-a')
    seen = store.publish('stone',first,'桌旁有背影',model='test')
    service=VisionService(store,store.config,Model(),Detector())
    try:
        assert not service.remember_scene_action('stone',seen,'保留视觉焦点 0 0 .5 .5 书名',['turn-1'],'看书名')
        store.record_main_images('stone',['turn-1'],[first])
        assert service.remember_scene_action('stone',seen,'保留视觉焦点 0 0 .5 .5 书名',['turn-1'],'看书名')
        assert not service.remember_scene_action('stone',seen,'保留视觉焦点 -1 0 .5 .5 书名',['turn-1'],'看书名')
        action='记录地点 工作室｜书架｜工作室的书架在窗边'
        assert not service.remember_scene_action('stone',seen,action,['turn-2'],'可能在客厅')
        assert service.remember_scene_action('stone',seen,action,['turn-2'],'工作室的书架在窗边')
        next_frame=store.add_frame('stone',image('blue'),start+2,'browser',capture_id='camera-a')
        newer=store.publish('stone',next_frame,'画面转向书页',model='test')
        assert newer['environment_experience']['references'][0]['observation']=='工作室的书架在窗边'
        assert [x['frame'] for x in scene_history(store,'stone',next_frame)]==[first]
        prior = store.prior_observation('stone', first)
        assert prior['frame'] == first
        assert store.prior_observation('other', first) is None
        prior_action = '保留前帧焦点 0 0 .5 .5 封面'
        assert not service.remember_scene_action('stone', prior, prior_action, ['turn-3'], '刚才的封面')
        assert service.remember_scene_action('stone', prior, prior_action, ['turn-3'], '刚才的封面', presented_prior=True)
        assert '封面' in dict(store.focus_targets('stone', first))
        assert store.focus_targets('stone', next_frame) == []
        store.set_capture('stone','camera-b')
        other=store.add_frame('stone',image('green'),start+5,'browser',capture_id='camera-b')
        fresh=store.publish('stone',other,'另一画面',model='test')
        assert not fresh['environment_experience']['references']
        assert scene_history(store,'stone',other)==[]
    finally:
        service.close()


def test_place_layout_is_only_a_candidate_across_named_visits(store):
    layout = [{'class':'door','box':[0,0,.2,.8]}, {'class':'desk','box':[.7,.4,1,1]}]
    now = time()
    for i in range(3):
        cap = f'visit-{i}'
        store.set_capture('stone',cap)
        frame = store.add_frame('stone',image(),now-(2-i)*86400,'browser',capture_id=cap)
        shot = store.publish('stone',frame,'左门右桌',detections=layout)
        if i<2:
            assert shot['environment_experience']['status']=='unknown'
            store.record_place('stone',frame,'工作室','桌','工作室的桌在右边',cap,layout)
    guess = shot['environment_experience']
    assert (guess['status'],guess['place'],guess['visits'])==('candidate','工作室',2)
    assert guess['references']==[]


def test_wire_budget_and_followup_recall(store,process):
    from types import SimpleNamespace
    from jshi.vision.main_media import MainImageGate
    from jshi.models.base import model_user_content
    shot=snapshot(store)
    assert store.bind('stone','book',shot['id'])
    overview={'kind':'image','role':'memory_overview','reference':shot['frame'],
              'time_label':'昨天','label':'图片1'}
    store.config=replace(store.config,main_image_bytes=1,cognition_images=True)
    args=dict(subject='stone',context='camera',allowed=False,recalled_allowed=True,store=store)
    sent=[]
    parts,_,_=MainImageGate().prepare([overview],delivered_overviews=sent,**args)
    content=model_user_content(SimpleNamespace(input_parts=parts),'现在的提问')
    assert not sent and all(b['type']=='text' for b in content)
    assert '图片预算已满' in content[-1]['text']
    assert store.save_focus('stone',shot['id'],'编号',[0,0,.5,1],'book')
    process.vision=SimpleNamespace(store=store,config=store.config)
    current=replace(process.assemble_current_state('stone','那个编号呢'),media_context='camera',fragments=())
    key=('stone','camera',getattr(current.speaker,'object_id',''))
    process._main_images.remember_recall(key,overview)
    assert [p['role'] for p in process._recall_media(current).input_parts]==['memory_overview','memory_crop']
    process._main_images.reset('stone','camera')
    assert not process._recall_media(current).input_parts


def test_pending_field_refreshes_preserve_other_subjects_and_independent_events(store, monkeypatch):
    from threading import Event
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    service = VisionService(store, cfg, model=object(), detector=Detector())
    entered, release, done = Event(), Event(), Event()
    visited = []
    def observe(subject, frame, detections, key, reason, **options):
        visited.append((subject, frame, reason))
        if len(visited) == 1:
            entered.set()
            assert release.wait(4)
        if len(visited) == 4:
            done.set()
    monkeypatch.setattr(service, '_observe_and_publish', observe)

    def schedule(subject, reason, *, independent=False):
        frame = store.add_frame(subject, image(), time(), 'camera')
        service._schedule_online(subject, frame, [], (subject, 'camera'), reason, independent=independent)
        return frame
    try:
        first = schedule('stone', 'initial')
        assert entered.wait(2)
        schedule('another', 'periodic_refresh')
        change = schedule('stone', 'scene_change', independent=True)
        schedule('stone', 'scene_change')
        another = schedule('another', 'periodic_refresh')
        newest = schedule('stone', 'periodic_refresh')
        release.set()
        assert done.wait(3)
        assert visited == [('stone', first, 'initial'), ('another', another, 'periodic_refresh'),
                           ('stone', change, 'scene_change'), ('stone', newest, 'scene_change')]
    finally:
        release.set()
        service.close()
    with store.db() as db:
        assert not db.execute('select 1 from inflight').fetchone()


@pytest.mark.parametrize('shared', [True, False])
def test_only_shared_background_field_uses_segments(store, monkeypatch, shared):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    model = VisionModel(cfg, transport=Mock())
    reply = {'description':'红灯在门左边。', 'scene_relation':'uncertain',
             'change_degree':'unknown', 'change_reason':'当前为首次观察。'}
    group = Mock(return_value=reply)
    monkeypatch.setattr(model, 'observe_group', group)
    service = VisionService(store, cfg, model=model, detector=Detector())
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=shared),
                                           before_deep_observation=lambda shared: None, close=lambda: None)
    try:
        frame = store.add_frame('stone', image(), time(), 'camera')
        service._schedule_online('stone', frame, [], ('stone', 'camera'), 'initial')
        service.model_executor.submit(lambda: None).result(timeout=3)
        assert store.latest_completed('stone')['frame'] == frame
        assert group.call_count == 1
        assert group.call_args.kwargs['shared'] == shared
        service._observe_and_publish('stone', frame, [], ('stone', 'camera'), 'initial')
        assert group.call_count == 1
    finally:
        service.close()


def test_segment_that_finishes_after_capture_switch_cannot_wake_new_field(store, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    model = VisionModel(cfg, transport=Mock())
    entered, finish = Event(), Event()
    def held_group(*args, **kwargs):
        entered.set()
        assert finish.wait(4)
        return {'description':'旧取景中的人正在挥手', 'scene_relation':'uncertain', 'change_degree':'unknown',
                'change_reason':'首次观察', 'contact':'朝镜头挥手', 'contact_cue':'朝镜头挥手'}
    monkeypatch.setattr(model, 'observe_group', held_group)
    service = VisionService(store, cfg, model=model)
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=lambda shared: None, close=lambda: None)
    delivered = []
    service.on_update = delivered.append
    try:
        store.set_capture('stone', 'previous')
        frame = store.add_frame('stone', image(), time(), 'camera', capture_id='previous')
        service._schedule_online('stone', frame, [], ('stone', 'camera'), 'scene_change', capture_id='previous')
        assert entered.wait(2)
        store.set_capture('stone', 'now')
        fresh = store.add_frame('stone', image('green'), time(), 'camera', capture_id='now')
        latest = store.publish('stone', fresh, '新取景中的柜门', model='test')
        finish.set()
        service.model_executor.submit(lambda: None).result(timeout=3)
        assert store.latest_completed('stone')['id'] == latest['id']
        assert service.contacts.scope is None
        assert not delivered
    finally:
        finish.set()
        service.close()


@pytest.mark.parametrize('budget,keep_previous', [(160, True), (35, False)])
def test_segmented_account_dates_only_the_displayed_samples(store, monkeypatch, budget, keep_previous):
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL, field_text_chars=budget)
    store.set_capture('stone', 'camera-run')
    start = time() - 9
    def sample(offset, color):
        return store.add_frame('stone', image(color), start + offset, 'front', capture_id='camera-run')
    oldest = sample(0, 'blue')
    earlier = sample(4, 'red')
    now = sample(8, 'green')
    model = VisionModel(cfg, transport=lambda p: pytest.fail('unexpected model request'))
    def observed(views, current, **kwargs):
        assert all(v['image'] for v in views)
        assert views[-1]['frame'] == current['frame']
        return {'description':'当前窗边有灯', 'scene_relation':'same', 'change_degree':'low',
                'change_reason':'门框接得上', 'reference_image':1,
                'changes':[{'images':[i+1], 'observation':note} for i,note in
                           enumerate(['门旁有桌子','当前窗边有灯'], start=1)] if len(views)==3 else []}
    monkeypatch.setattr(model, 'observe_group', observed)
    service = VisionService(store, cfg, model=model)
    try:
        for frame in [oldest, earlier, now]:
            snapshot = service._observe_and_publish('stone', frame, [], ('stone','front'), 'scene_change', segmented=True)
        field = snapshot['field']
        assert field['scene_account'].endswith('当前窗边有灯') and len(field['scene_account']) <= budget
        assert ('门旁有桌子' in field['scene_account']) == keep_previous
        assert field['scene_since'] == start + (4 if keep_previous else 8)
        assert [row['frame'] for row in field['scene_account_sources']] == ([earlier, now] if keep_previous else [now])
    finally:
        service.close()


def test_shared_primary_with_cloud_fallback_preserves_event_across_busy_windows(store, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.models.mlx_scheduler import LocalQueueBusy
    from jshi.vision.brief_model import BriefModel
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL
    current_reply = {'眼前环境': '桌上的灯。', '眼前人物': '', '对匠石示意': '', '末图人物可见': '未见'}

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    local = SimpleNamespace(service={'protocol':'mlx', 'endpoint':MLX_ENDPOINT}, name=MLX_MODEL)
    attempts, sent, busy, release, done = [], [], Event(), Event(), Event()
    def chat(messages, limit, *, response_format, purpose):
        attempts.append(purpose)
        if len(attempts) <= 4:
            if len(attempts) == 2:
                busy.set()
                assert release.wait(4)
            raise LocalQueueBusy(2000)
        sent.append(purpose)
        return SimpleNamespace(text=json.dumps(current_reply, ensure_ascii=False), model=MLX_MODEL, metadata={})
    local.chat = chat
    cloud = SimpleNamespace(service={'protocol':'chat'}, chat=Mock(side_effect=AssertionError('cloud fallback')))
    model = VisionModel(cfg, transport=Mock(side_effect=AssertionError('unsegmented request')))
    model.route = SimpleNamespace(chain=[local, cloud], name=MLX_MODEL)
    service = VisionService(store, cfg, model=model)
    waits = Mock()
    service.brief_worker = SimpleNamespace(model=BriefModel(cfg, model), before_deep_observation=waits, close=lambda:None)
    claims = Mock(wraps=store.claim_call)
    monkeypatch.setattr(store, 'claim_call', claims)
    service.on_update = lambda result: done.set()
    try:
        assert not service.local_model and service._shared_vision()
        frame = store.add_frame('stone', image(), time(), 'camera')
        service._schedule_online('stone', frame, [], ('stone','camera'), 'scene_change', independent=True)
        assert busy.wait(2)
        release.set()
        assert done.wait(3)
        assert store.latest_completed('stone')['frame'] == frame
        assert attempts == ['visual_current']*5 and sent == ['visual_current']
        assert claims.call_count == 1 and waits.call_count == 1
        cloud.chat.assert_not_called()
    finally:
        release.set()
        service.close()


def test_switch_during_mlx_admission_skips_old_segments_and_queued_events(store):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.models.mlx_scheduler import background_slot, quick_look
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL
    from tests.test_segmented_vision import reply
    current_reply = {'眼前环境': '桌上的灯。', '眼前人物': '', '对匠石示意': '', '末图人物可见': '未见'}

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    admission, done = Event(), Event()
    sent = []
    def transport(payload):
        admission.set()
        with background_slot(MLX_ENDPOINT):
            sent.append(payload['response_format']['json_schema']['name'])
            return reply(current_reply)
    model = VisionModel(cfg, transport=transport)
    service = VisionService(store, cfg, model=model)
    waits = Mock()
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=waits, close=lambda:None)
    service.on_update = lambda result: done.set()
    def event(capture, color):
        frame = store.add_frame('stone', image(color), time(), 'camera', capture_id=capture)
        service._schedule_online('stone', frame, [], ('stone','camera'), 'scene_change',
                                 capture_id=capture, independent=True)
        return frame
    try:
        with quick_look(MLX_ENDPOINT):
            store.set_capture('stone', 'old')
            event('old', 'red')
            assert admission.wait(2)
            event('old', 'blue')
            store.set_capture('stone', 'new')
            fresh = event('new', 'green')
        assert done.wait(3)
        assert sent == ['visual_current'] and waits.call_count == 2
        assert store.latest_completed('stone')['frame'] == fresh
    finally:
        service.close()
    assert not store.observation_states() and not store.errors('stone')


def test_switch_after_current_segment_does_not_send_historical_comparison(store):
    from types import SimpleNamespace
    from tests.test_segmented_vision import reply
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL
    current_reply = {'眼前环境': '桌上的灯。', '眼前人物': '', '对匠石示意': '', '末图人物可见': '未见'}

    calls = []
    def transport(payload):
        calls.append(payload['response_format']['json_schema']['name'])
        store.set_capture('stone', 'another')
        return reply(current_reply)
    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    service = VisionService(store, cfg, model=VisionModel(cfg, transport=transport))
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=lambda shared:None, close=lambda:None)
    try:
        store.set_capture('stone', 'camera')
        earlier = store.add_frame('stone', image(), time()-2, 'front', capture_id='camera')
        store.publish('stone', earlier, '桌上的灯', model='test')
        frame = store.add_frame('stone', image('blue'), time(), 'front', capture_id='camera')
        service._schedule_online('stone', frame, [], ('stone','front'), 'scene_change', capture_id='camera')
        service.model_executor.submit(lambda:None).result(timeout=2)
        assert calls == ['visual_current']
        assert not store.latest_completed('stone') and not store.errors('stone')
    finally:
        service.close()


@pytest.mark.parametrize('independent', [False, True], ids=['replace-refresh', 'preserve-independent-event'])
def test_busy_field_requeue_keeps_order_and_accepts_replacements(store, monkeypatch, independent):
    from threading import Event
    from types import SimpleNamespace
    from jshi.models.mlx_scheduler import LocalQueueBusy
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    service = VisionService(store, cfg, model=Model())
    service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                           before_deep_observation=lambda shared:None, close=lambda:None)
    entered, finish, done = Event(), Event(), Event()
    attempts, sent = [], []
    def observe(subject, frame, *args, **kwargs):
        attempts.append(frame)
        if len(attempts) == 1:
            entered.set()
            assert finish.wait(4)
            raise LocalQueueBusy(2000)
        sent.append(frame)
        if frame == newest:
            done.set()
    monkeypatch.setattr(service, '_observe_and_publish', observe)
    def enqueue(independent):
        frame = store.add_frame('stone', image(), time(), 'camera')
        service._schedule_online('stone', frame, [], ('stone','camera'), 'scene_change', independent=independent)
        return frame
    try:
        first = enqueue(independent)
        assert entered.wait(2)
        important = enqueue(True)
        enqueue(False)
        newest = enqueue(False)
        finish.set()
        assert done.wait(3)
        assert sent == ([first] if independent else []) + [important, newest]
    finally:
        finish.set()
        service.close()
    with store.db() as db:
        assert not db.execute('select 1 from inflight').fetchone()


def test_manual_attachments_survive_live_source_switch_without_waking_camera(store):
    from threading import Event
    from tests.test_segmented_vision import reply
    from jshi.vision.config import MLX_ENDPOINT, MLX_MODEL
    current_reply = {'眼前环境': '桌上的灯。', '眼前人物': '', '对匠石示意': '', '末图人物可见': '未见'}

    cfg = replace(store.config, endpoint=MLX_ENDPOINT, model=MLX_MODEL)
    model = VisionModel(cfg, transport=lambda payload: reply(current_reply))
    service = VisionService(store, cfg, model=model)
    release, done, updates = Event(), Event(), []
    service.on_update = lambda result: (updates.append(result['frame']), done.set())
    service.executor.submit(release.wait, 4)
    try:
        store.set_capture('stone', 'run')
        base = time() - 3
        photos = []
        for i in (0, 1):
            assert service.submit('stone', image(), base+i, 'photo', clock={'capture_id':'run'})
            photos.append(store.latest_sample('stone')['frame'])
        assert service.submit('stone', image('blue'), base+2, 'camera', clock={'capture_id':'run'})
        current = store.latest_sample('stone')['frame']
        from types import SimpleNamespace
        service.brief_worker = SimpleNamespace(model=SimpleNamespace(shares_field_endpoint=True),
                                               before_deep_observation=lambda shared:None, close=lambda:None)
        release.set()
        assert done.wait(3)
        assert updates == [current]
        assert all(store.prior_observation('stone', frame, independent=True)['description'] == current_reply['眼前环境']
                   for frame in photos)
    finally:
        release.set()
        service.close()
