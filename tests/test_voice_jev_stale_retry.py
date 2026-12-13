import asyncio

from jshi.app.voice import VoiceConversation


class Host:
    def __init__(self, records):
        self.records, self.calls, self.logged = list(records), 0, []
        self.epoch, self.closed = 3, False

    async def _judge_once(self, *args):
        self.calls += 1
        return 'decision', dict(self.records.pop(0)), ()

    def record(self, kind, payload):
        self.logged.append(kind)


def judge(host):
    return asyncio.run(VoiceConversation._judge(host, (), None, False))


def test_scene_bookkeeping_and_own_stop_are_judged_again():
    host = Host([{'stale_causes': ['epoch', 'generation'], 'control_applied': True, 'applied_epoch': 3},
                 {'route': 'main', 'judged': True}])
    _, record, _ = judge(host)
    assert host.calls == 2 and host.logged == ['voice_jev_stale_retry']
    assert record['route'] == 'main' and record['stale_retry_of'] == ['epoch', 'generation']
    assert record['control_applied'] and record['applied_epoch'] == 3


def test_revised_source_or_foreign_stop_is_not_retried():
    for causes in (['source', 'generation'], ['epoch'], ['entry_job']):
        host = Host([{'stale_causes': causes}, {}])
        judge(host)
        assert host.calls == 1


def test_retry_happens_at_most_once():
    host = Host([{'stale_causes': ['generation']}, {'stale_causes': ['generation']}, {}])
    _, record, _ = judge(host)
    assert host.calls == 2 and record['stale_causes'] == ['generation']


def test_foreign_stop_during_retry_does_not_inherit_new_epoch():
    class Stopped(Host):
        async def _judge_once(self, *args):
            result = await super()._judge_once(*args)
            if self.calls == 2:
                self.epoch = 4
            return result
    host = Stopped([{'stale_causes': ['generation'], 'control_applied': True, 'applied_epoch': 3},
                    {'route': 'background'}])
    _, record, _ = judge(host)
    assert record['applied_epoch'] == 3 and record['applied_epoch'] != host.epoch


def test_judge_envelope_prepare_step_timeout_degrades_cleanly(monkeypatch):
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock
    import jshi.app.voice_judge as vj
    from jshi.app.voice_judge import JudgeMaterial

    monkeypatch.setattr(vj, 'PREPARE_STEP_TIMEOUT_S', 0.05)

    def slow_pack(*args, **kwargs):
        time.sleep(0.25)
        raise AssertionError('should have timed out')

    monkeypatch.setattr(vj, 'pack_input', slow_pack)
    monkeypatch.setattr(vj, 'packet', lambda env, *a, **kw: {'input_id': env.input_id})

    class FakeEnvScene:
        def freeze(self, env, visual_field, **kw):
            return env

    utt = SimpleNamespace(
        input_id='in1', text='你好匠石', start_ms=0, end_ms=500,
        recorded_start_at_ms=1000, recorded_end_at_ms=1500, received_at_ms=1600,
        speaker=SimpleNamespace(track_id='lux', object_id='lux', status='recognized', method='voiceprint_match', label='lux'),
    )
    host = SimpleNamespace(
        session_id='s1', subject_id='stone', code_owner={}, process=SimpleNamespace(profiles=SimpleNamespace(list=lambda: ()), vision=Mock()),
        wakeups=SimpleNamespace(pending_contact=lambda: None),
        environment_scene=FakeEnvScene(),
        interaction_feedback=SimpleNamespace(snapshot=lambda **kw: {'questions': []}),
        voice_timings={}, reply_epochs={},
        sound_code=lambda u: '', assign_code=lambda oid, lbl: 'P1', code_labels={},
        batch_text=lambda utts: '你好匠石',
        logged=[],
        record=lambda kind, payload: host.logged.append((kind, payload)),
    )
    host._run_prepare_step = VoiceConversation._run_prepare_step.__get__(host)
    host.process.vision.store = SimpleNamespace(
        annotation_revision=lambda s: 1,
        speech_face_samples=lambda *a, **kw: (),
    )
    judgment = JudgeMaterial((utt,), utt.speaker, False, None, 0.0, 0.0)
    judgment.delivery = {}
    judgment.snapshot = {}
    asyncio.run(VoiceConversation._judge_envelope(host, judgment))
    assert any(kind == 'jev_envelope_timeout' and payload['step'] == 'pack_input' for kind, payload in host.logged)
    assert 'envelope' in judgment.delivery


def test_slow_work_expire_stale_holds_closes_old_held_work():
    from time import monotonic
    from types import SimpleNamespace
    from jshi.voice.slow_work import SlowWork

    ledger = SlowWork()
    now = monotonic()
    env1 = SimpleNamespace(
        input_id='in-old', current_utterances=(), text='你在干嘛？', wake_context='',
        source='voice', jev_calls=(), speaker=SimpleNamespace(label='lux', object_id='lux'),
    )
    env2 = SimpleNamespace(
        input_id='in-fresh', current_utterances=(), text='另外一人进来打招呼', wake_context='',
        source='voice', jev_calls=(), speaker=SimpleNamespace(label='lux', object_id='lux'),
    )
    w_old = ledger.open((0, 1), env1)
    w_fresh = ledger.open((0, 2), env2)
    w_old.disposition = 'hold'
    w_old.held_since = now - 30.0
    w_fresh.disposition = 'hold'
    w_fresh.held_since = now - 5.0

    expired = ledger.expire_stale_holds(max_hold_s=25.0, now=now)
    assert expired == [w_old]
    assert w_old.closed is True
    assert w_fresh.closed is False
