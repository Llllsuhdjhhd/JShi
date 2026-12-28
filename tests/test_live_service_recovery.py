"""Regression cases from a continuous camera tour, using temporary stores only."""
import asyncio
from io import BytesIO
from threading import Event
from time import time
from urllib.error import HTTPError

import pytest

from jshi.app.voice import VoiceConversation
from jshi.models import mlx_scheduler as mlx, routing
from jshi.models.routing import BillingPause, ProviderFailure, ProviderModel, ProviderTimeout, RoutedModel
from jshi.situation.field import PEOPLE
from jshi.voice.speech_stream import main_speech
from tests.test_model_timeouts import delayed_server, records, service
from tests.test_visual_queue_pressure import engine
from tests.test_voice import FakeCloud, process


def test_billing_is_shared_by_account_not_route_and_recovers(monkeypatch, records):
    now, attempts = [100.0], []
    bad = service('https://test.invalid/v1')
    good = dict(bad, api_key='another-token')
    monkeypatch.setattr(routing, 'monotonic', lambda: now[0])
    monkeypatch.setattr(routing, '_account_pauses', routing._AccountPauses())

    def send(packet, timeout):
        attempts.append(packet.full_url)
        if len(attempts) == 1:
            body = BytesIO(b'{"error":{"type":"insufficient_balance_error"}}')
            raise HTTPError(packet.full_url, 402, 'payment', {}, body)
        return BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr(routing, 'urlopen', send)
    field = ProviderModel(bad, 'field', route='field_organizer')
    voice = ProviderModel(bad, 'other', route='voice_jev')
    with pytest.raises(ProviderFailure, match='余额不足') as failure:
        field.chat([])
    assert failure.value.status == 402 and failure.value.retry_after == 60
    now[0] += 20
    for _ in range(5):
        with pytest.raises(BillingPause) as pause:
            voice.chat([])
        assert pause.value.retry_after == 40
    assert records[-1]['send_attempts'] == 0 and records[0]['http_status'] == 402
    assert len(attempts) == 1 and bad['api_key'] not in str(records)
    route = RoutedModel(voice)
    route.replace((voice, ProviderModel(good, 'backup')))
    assert route.chat([]).text == 'ok' and len(attempts) == 2
    now[0] += 40
    assert field.chat([]).text == 'ok' and len(attempts) == 3


def test_billing_failure_keeps_field_input_and_blocks_repeated_dispatch(engine, monkeypatch):
    now = time()
    monkeypatch.setattr('jshi.situation.environment.time', lambda: now)
    engine.submit('stone', 'visit', '交谈陈述', 'speech:old', now - 4,
                  {PEOPLE: '我希望你记住', 'speaker_words': '我希望你记住'})
    def settle(subject, rows):
        raise routing.BillingPause('service', 37)
    engine._settle = settle
    engine._worker('field')
    assert len(engine.errors) == 1
    with engine.store._transaction() as db:
        old = db.execute("select * from field_inputs where event='speech:old'").fetchone()
        assert old['done'] == old['attempts'] == 0 and old['retry'] == now + 37
    engine.submit('stone', 'visit', '人物', 'track', now, {PEOPLE: '一人'})
    assert engine._next('field') == (None, 37)
    now += 38
    assert engine._next('field')[0] is not None


def test_camera_first_and_room_comparison_not_blocked_by_peer_writer():
    camera_url, writer_url = 'http://localhost:12761', 'http://localhost:12762'
    model = ProviderModel(dict(service(camera_url), protocol='mlx'), 'camera', route='vision')
    with mlx.background_slot(writer_url, priority=10, purpose='write_zone'), mlx.background_scope(None, queue_wait=0):
        with model._ordinary_slot('place_unit_recognition'):
            assert mlx.preempted(writer_url, my_priority=10)
        with model._ordinary_slot('visual_current'), pytest.raises(mlx.LocalQueueBusy) as busy:
            with model._ordinary_slot('place_unit_recognition'):
                pytest.fail('a room comparison must not jump ahead of the current view')
        assert busy.value.blockers == ('visual_current',)
        with mlx.quick_look(camera_url), pytest.raises(mlx.LocalQueueBusy) as busy:
            with model._ordinary_slot('place_unit_recognition'):
                pytest.fail('a room comparison must yield to the next quick look')
        assert busy.value.blockers == ('quick_look',)


def test_nonstreaming_live_main_stops_on_slow_body_after_fast_headers(monkeypatch, delayed_server, records):
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    delayed_server.delay = 2
    model = ProviderModel(service(delayed_server.endpoint), 'main', timeout=45, route='cognition')
    model.LIVE_RESPONSE_S = 0.8
    with main_speech(object()), pytest.raises(ProviderTimeout) as error:
        model.chat([], purpose='subject_activity')
    assert error.value.phase == 'live_response' and not error.value.retryable
    assert delayed_server.requests == 1
    row, = records
    assert 'headers_ready_ms' in row and row['worker_close_ms'] >= 0 and row['total_ms'] < 1900


def test_websocket_ack_does_not_wait_for_sqlite_and_drains_in_order(process, monkeypatch):
    async def run():
        async def send(message):
            pass
        entered, release = Event(), Event()
        written = []
        def write(subject, **kwargs):
            entered.set()
            if not release.wait(4):
                raise RuntimeError('callback ran synchronously')
            written.append((kwargs['text_raw'], kwargs['state_delta']['voice_reply_id']))
        monkeypatch.setattr(process.activity_ledger, 'append_subject_reply', write)
        voice = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            old = voice.delivery.begin('第一句。第二句。', 'recipient')
            voice.delivery.generated(old.reply_id)
            for index in range(2):
                await asyncio.wait_for(voice.acknowledge(dict(reply_id=old.reply_id, phase='completed', segment=index),
                                                         wait_for_ledger=False), 1)
            assert await asyncio.to_thread(entered.wait, 1)
            assert not written and old.state == 'completed'
            assert [r['text'] for r in voice.played_history] == list(old.texts)
        finally:
            release.set()
            await voice.close()
        assert written == [(line, old.reply_id) for line in old.texts]
    asyncio.run(run())


def test_operator_note_disagrees_with_later_attributed_self_report(tmp_path):
    import json
    import sqlite3
    from contextlib import closing
    from jshi.recognition.acquaintance import AcquaintanceStore
    from jshi.situation import field_journal as journal
    from jshi.voice.name_spelling import acquaintance_material, finish_spelling_question
    store = AcquaintanceStore(tmp_path / 'subject.db')
    store.record_name_claim('s', 'old', 'note', '林欣', '据记录叫林欣', 'operator_written_confirmation',
                            person='a', certainty='confirmed')
    with closing(sqlite3.connect(store.path)) as db, db:
        journal.initialize(db)
        at = time()
        meta = dict(speaker_words='我叫林新，我的中文名字叫林新。', speaker_status='provisional',
                    speaker_object='a', owners={'a': 'Lin'})
        db.execute("""insert into field_inputs(subject, session, source, event, part, captured, received,
                      text, meta, lane, urgent, done) values('s','tour','交谈陈述','speech:1','',?,?,
                      '',?,'field',0,1)""", (at, at, json.dumps(meta)))
        db.execute("""insert into field_changes(subject, session, version, fact, at, kind, op, owner, content,
                      gap, previous) values('s','tour',1,1,?,'人物现况','补记当时','Lin','本人自述林新','',null)""",
                   (at,))
        db.commit()
        assert store.spelling_options('s', 'a') == ()
        meta['speaker_status'] = 'confirmed'
        db.execute('update field_inputs set meta=?', (json.dumps(meta),))
    options = store.spelling_options('s', 'a')
    assert options == ('林欣', '林新') and not store.spelling_options('s', 'b')
    public = acquaintance_material(store, 's', 'a')
    assert public['name_spelling_question'] and 'confirmed_name_spelling' not in public
    assert '不用有争议的写法' in public['name_spelling_question']
    assert finish_spelling_question(['林欣，你的名字是哪个欣？'], options)[0].startswith('你名字')
    assert finish_spelling_question(['你提到林欣，你们认识吗？'], options) == ['你提到林欣，你们认识吗？']
    store.record_name_claim('s', 'new', 'clarified', '林新', '新年的新', 'spelling_confirmation',
                            person='a', certainty='confirmed')
    assert not store.spelling_options('s', 'a')
    assert acquaintance_material(store, 's', 'a')['confirmed_name_spelling'] == '林新'


@pytest.mark.parametrize('rejected', [False, True])
def test_identity_review_reuses_writer_and_rolls_back_rejected_binding(tmp_path, rejected):
    from jshi.recognition.profile import ObjectProfileRepository
    from jshi.situation import field_experience, field_journal
    from jshi.situation.store import SituationStore

    path = tmp_path / 'shared.sqlite3'
    store = SituationStore(path)
    repo = ObjectProfileRepository(path)
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
        db.execute("""insert into field_identity_claims
            (subject,session,kind,fact,name,source,evidence,faces,created,updated)
            values ('s','visit','person',1,'小周','他人介绍','{}',?,1,1)""",
            ('[{"face":"f","frame":"frame"}]',))

    def ask(prompt, *, material, response_schema, **kwargs):
        return {'身份认定': {'C1': {'决定': '新建', '档案': '新', '写法': '小周',
                 '绑定面孔': ['M1'], '上级': '无', '并入': [], '理由': '介绍了新客人'}}}

    def bind(subject, frame, face, owner):
        if rejected:
            raise ValueError('刚刚有了另一项关联')

    field_experience.review(store, 's', ask, profile_repo=repo, bind_face=bind)
    with store._transaction() as db:
        row = db.execute("select status,last_error from field_identity_claims").fetchone()
        assert row['status'] == ('pending' if rejected else 'decided')
        assert db.execute('select count(*) from spoken_name_claims').fetchone()[0] == int(not rejected)
    assert [p.label for p in repo.list()] == ([] if rejected else ['小周'])
