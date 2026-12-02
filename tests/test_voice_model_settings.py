import asyncio
from aiohttp.test_utils import TestClient, TestServer
from jshi.app.voice import create_app
from jshi.voice.config import VoiceConfig
from tests.test_voice import process, FakeCloud


def test_situation_sidebar_without_camera_reads_full_current_process(process):
    from time import time
    store = process.situation
    now = time()
    store.apply(store.propose('stone', session_id='web-text', source='main', source_id='earlier',
        occurred_at=now - 2*86400, changes={'早先听见':'远处有人说话'}, live_fields=['早先听见']))
    full_text = '门边有一张折叠桌。' * 50
    proposal = store.propose('stone', session_id='web-text', source='main', source_id='turn-one',
        occurred_at=now-1, changes={'布局': full_text, **{f'观察{i}': str(i) for i in range(13)}})
    applied = store.apply(proposal)
    ledger = process.situation_questions
    question = {'ref':'new', 'question':'门边的人怎么称呼？', 'basis':'对方正在和我交谈', 'action':'retain'}
    frozen = ledger.read('stone', applied['process_id'])
    assert ledger.accept('stone', applied['process_id'], frozen, question, evidence_id='heard', occurred_at=now)

    async def run():
        app = create_app(process, 'stone', VoiceConfig(''))
        async with TestClient(TestServer(app)) as client:
            response = await client.get('/api/situation')
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            result = await response.json()
            assert result['revision'] == applied['revision'] and len(result['fields']) == 14
            assert {'name':'布局', 'value':full_text, 'group':'过程认识'} in result['fields']
            assert [row['name'] for row in result['detail_fields']] == ['早先听见']
            assert result['questions'] == [{'state':'待弄清', 'text':question['question']}]
            assert store.current('stone')['revision'] == applied['revision']
    asyncio.run(run())


def test_voice_model_status_and_unavailable_tts_choice(process):
    async def run():
        app = create_app(process, 'stone', VoiceConfig('', asr_backend='local', tts_backend='local'), local_tts=FakeCloud())
        async with TestClient(TestServer(app)) as client:
            result = await (await client.get('/status')).json()
            assert result['tts_backends']['local'] and not result['tts_backends']['online']
            assert isinstance(result['tts_backends']['mlx'], bool)
            assert result['tts_backend'] == 'local'
            assert 'bailian' in result['asr_backends']
            origin = str(client.make_url('/')).rstrip('/')
            response = await client.get('/voice?tts=online', headers={'Origin':origin})
            assert response.status == 400 and '火山播报缺少' in await response.text()
            response = await client.get('/voice?tts=invalid', headers={'Origin':origin})
            assert response.status == 400 and '未知语音播报' in await response.text()
    asyncio.run(run())
