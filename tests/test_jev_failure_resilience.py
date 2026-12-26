"""Regression tests for JEV validation resilience, early-speech degradation, and visual dedup."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from jshi.app.voice import VoiceConversation
from jshi.app.voice_judge import JudgeMaterial
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
import pytest
from jshi.models import ResponseItem
from jshi.voice.contracts import Transcript
from jshi.voice.jev import VoiceJEV
from tests.test_jev_split_modes import Model, entry
from tests.test_voice import FakeCloud, process


def test_watch_is_fulfilled_only_after_browser_completion(process, tmp_path):
    from jshi.situation.environment import FieldInbox
    from jshi.situation import field_journal, field_watches
    from jshi.situation.store import SituationStore
    async def run():
        store = SituationStore(tmp_path / 'delivery.db')
        with store._transaction(write=True) as db:
            field_journal.initialize(db)
        port = FieldInbox(store)
        port.apply_watches('stone', 's', [{'操作': '新增', '要做的事': '问好', '触发条件': '复见'}])
        async def send(event):
            pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, session_id='s')
        original = getattr(process, 'vision', None)
        process.vision = SimpleNamespace(field_organizer=port)
        try:
            key = 'jev-hello'
            from jshi.app.voice_receipts import WatchRefs
            c._watch_turns[key] = WatchRefs({1: 1}, [{'操作': '兑现', '编号': 'W1'}])
            await c._start_plan((ResponseItem('verbal', '欢迎回来。', ('guest',)),), 'guest', c.epoch, key)
            await c.tts_task
            rid = c.delivery.current.reply_id
            await c.acknowledge(dict(reply_id=rid, segment=0, phase='started'))
            with store._transaction() as db:
                assert tuple(db.execute('select status,delivery_id from field_watches').fetchone()) == (field_watches.OPEN, rid)
            await c.acknowledge(dict(reply_id=rid, segment=0, phase='completed'))
            with store._transaction() as db:
                assert db.execute('select status from field_watches').fetchone()[0] == field_watches.DONE
                at = db.execute('select updated_at from field_watches').fetchone()[0]
                assert not field_watches.recent_speech(db, 'stone', 's', at - 1)
                assert field_watches.recent_speech(db, 'stone', 's', at)[0]['已兑现'] == '问好'
                assert not field_watches.recent_speech(db, 'stone', 'other', at)
            # A racing visual cue can still be queued before the first receipt.
            c._watch_turns['jev-replay'] = {1: 1}
            await c._start_plan((ResponseItem('verbal', '欢迎回来。', ('guest',)),), 'guest', c.epoch, 'jev-replay')
            await c.tts_task
            assert c.delivery.current.state == 'stopped' and c.delivery.current.reason == 'watch_changed'
        finally:
            process.vision = original
            await c.close()
    asyncio.run(run())


def test_participation_verdict_keep_normalizes_by_playback_state():
    idle_resp = entry(route='background', control='keep', interaction='none', process_refs=[], pending_refs=[])
    idle_resp['participation'] = {'basis': '已播回复仍面向交流对象，没有被撤回。', 'verdict': 'keep'}
    res_idle = VoiceJEV(Model([idle_resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '你说的什么话？', 'who': 'P1'}], [], {'state': 'completed'})
    assert not res_idle.model_error
    assert res_idle.stage_records[0]['normalization'] == 'participation_verdict_keep'

    active_resp = entry(route='background', control='keep', interaction='none', process_refs=[], pending_refs=[])
    active_resp['participation'] = {'basis': '原回复仍面向当前对象。', 'verdict': 'keep'}
    res_active = VoiceJEV(Model([active_resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '嗯', 'who': 'P1'}], [], {'state': 'playing'})
    assert not res_active.model_error
    assert res_active.stage_records[0]['normalization'] == 'participation_verdict_keep'

    bogus_resp = entry(route='background', control='keep', interaction='none', process_refs=[], pending_refs=[])
    bogus_resp['participation'] = {'basis': '未知', 'verdict': 'bogus'}
    res_bogus = VoiceJEV(Model([bogus_resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '嗯', 'who': 'P1'}], [], {'state': 'completed'})
    assert res_bogus.model_error and 'participation.verdict' in res_bogus.model_error


def test_echoed_field_handoff_short_key_is_discarded():
    resp = entry(route='background', control='keep', interaction='none', process_refs=[], pending_refs=[])
    resp['写场交接'] = {'实际写场进度': '仍在处理中'}
    res = VoiceJEV(Model([resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '饮水机好像没有吧', 'who': 'P1'}], [], {'state': 'completed'})
    assert not res.model_error
    assert '写场交接' in res.stage_records[0].get('discarded_annotations', ())


def test_wait_redirect_while_thinking_with_kept_slow_work_normalizes_to_keep():
    resp = entry(
        route='wait', control='redirect', interaction='direct', utterance_complete='uncertain',
        decision_reason='旧回应需让位',  # The explicit keep on W1 takes precedence while only thinking.
        process_refs=[], pending_refs=['I1'],
        work_updates={'W1': 'keep'}, work_target='', work_links={}, work_coverage={'W1': {'scope': 'none'}},
    )
    delivery = {
        'state': 'thinking',
        'slow_work': {'W1': {'版本': 1, '状态': '正在慢思考', '原话': '你认不认得我', '人物': 'P1'}},
    }
    res = VoiceJEV(Model([resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '匠石，一个三角形', 'who': 'P1', 'source': 'voice'}], [], delivery)
    assert not res.model_error
    assert res.route == 'wait' and res.control == 'keep'
    assert any(s.get('stage') == 'playback_control' and s.get('status') == 'normalized' for s in res.stage_records)


def test_invalid_person_error_reports_diagnostic_details():
    import pytest
    gate = VoiceJEV(Model([]), mode='split', fallback_models=[])
    with pytest.raises(ValueError, match=r"JEV输出非法人物或确定程度：i=1 pick='P2' certainty='confirmed' allowed=\['P1'\]"):
        gate._from_current(
            [{'i': 1, 'person': 'P2', 'certainty': 'confirmed', 'why': '错误人物'}],
            [{'n': 1, 'text': '你好', 'who': 'P1', 'candidates': [{'who': 'P1', 'score': 0.8}]}],
            '',
        )


def test_unknown_annotations_are_discarded_without_weakening_decision_validation():
    response = entry(route='background', control='keep', interaction='none', 新注解={'进度': '待整理'})
    result = VoiceJEV(Model([response]), mode='split').decide_batch(
        'stone', [{'n': 1, 'text': '嗯', 'who': 'P1'}], [], {})
    assert not result.model_error and result.stage_records[0]['discarded_annotations'] == ['新注解']


def test_identity_failure_is_distinct_from_routing():
    response = entry()
    response['items'][0]['certainty'] = 'unknown'
    result = VoiceJEV(Model([response]), mode='split').decide_batch(
        'stone', [{'n': 1, 'text': '嗯', 'who': 'P1'}], [], {})
    assert result.stage_records[-1]['error_kind'] == 'identity'


@pytest.mark.parametrize('recover', [True, False])
def test_voice_schema_retry_is_bounded_and_never_opens_main_on_failure(recover):
    bad = entry(route='invalid', control='keep')
    good = entry(route='background', control='keep', interaction='none')
    model = Model([bad, good if recover else bad])
    result = VoiceJEV(model, mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '你好', 'who': 'P1', 'source': 'voice'}], [], {'state': 'completed'})
    assert len(model.requests) == 2 and result.route == 'background'
    assert '上次输出未通过校验' in model.requests[1].system_extra
    assert model.requests[0].input_text == model.requests[1].input_text
    assert bool(result.model_error) != recover
    assert result.action == 'ignore'


def test_queued_reply_yields_to_direct_pending_speech(process):
    async def run():
        response = entry(route='wait', control='redirect', utterance_complete='incomplete',
                         items=[dict(i=1, person='unknown', certainty='unknown', why='无实名依据')])
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0),
                              jev=VoiceJEV(Model([response]), mode='split'), input_pause_s=.01)
        try:
            key = (c.epoch, 1)
            c.reply_input_ids[key] = ['old']
            await c._start_plan((ResponseItem('verbal', '旧回复。', ('lux-id',)),), 'lux-id', c.epoch, key)
            previous = c.delivery.current
            assert previous.state == 'queued'
            await c.accept(Transcript('匠石，我还想补充', 'A', 3, 5, True, input_id='new'))
            await asyncio.wait_for(c.queue.join(), 4)
            assert previous.state == 'stopped' and 'new' in c.jev_pending_inputs
        finally:
            await c.close()
    asyncio.run(run())


def test_early_permission_checks_owner_and_scope(process):
    async def run():
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0))
        try:
            speaker = SpeakerEvidence('recognized', 'OBJ-1', 'lux', 'recognized', 'voiceprint')
            u = SceneUtterance('你好', speaker, 0, 10, input_id='inp')
            j = JudgeMaterial((u,), speaker, False, None, 0, 0)
            j.delivery = {'state': 'completed', 'short_chat': {'allowed': False}}
            assert not c._early_permission(j)
            j.delivery['short_chat'] = dict(allowed=True, scope='general')
            assert c._early_permission(j)
            j.delivery['short_chat'] = dict(allowed=True, scope='person', person_code='P2')
            c.direct_replies.people[('stone', 'OBJ-1')] = {}
            c.code_owner['P2'] = 'OBJ-2'
            assert not c._early_permission(j)
            c.code_owner['P2'] = 'OBJ-1'
            assert c._early_permission(j)
            j.overlap = True
            assert not c._early_permission(j)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('outcome', ['normal', 'playing', 'completed', 'invalid', 'failed', 'redirect', 'queued_invalid'])
def test_streaming_answer_lifecycle_through_voice_queue(process, outcome):
    from threading import Event
    release = Event()
    messages, turns, traces = [], [], []

    class Stream(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 2:
                yield json.dumps(entry(route='background', control='keep', interaction='none',
                                       items=[dict(i=1, person='unknown', certainty='unknown', why='无实名依据')]))
                return
            yield '{"front":"你好。",'
            assert release.wait(4)
            rest = entry(control='redirect' if outcome == 'redirect' else 'keep',
                         decision_reason='正常' if outcome == 'normal' else '解释' * 70,
                         items=[dict(i=1, person='unknown', certainty='unknown', why='无实名依据')])
            if outcome in ('invalid', 'failed', 'queued_invalid'):
                rest['interaction'] = 'invalid'
            yield json.dumps(rest, ensure_ascii=False)[1:]

    async def run():
        async def send(message):
            messages.append(message)
        model = Stream([])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.01,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        c.enqueue_turn = turns.append
        c.trace_voice_stage = lambda stage, **kw: traces.append((stage, kw))
        try:
            await c.accept(Transcript('匠石，你好', 'A', 0, 1200, True, input_id='inp'))
            for _ in range(200):
                if c.delivery.current or any(m['type'] == 'notice' for m in messages):
                    break
                await asyncio.sleep(.01)
            d = c.delivery.current
            assert d, [m.get('text') for m in messages if m['type'] == 'notice']
            assert not c.input_records['inp'].get('answered')
            if outcome != 'queued_invalid':
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='started'))
                if outcome == 'failed':
                    c.delivery.fail(d.reply_id, 'test')
                if outcome == 'completed':
                    await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='completed'))
                    assert c.input_records['inp']['answered']
            release.set()
            await asyncio.wait_for(c.queue.join(), 5)
            assert not turns and len([m for m in messages if m['type'] == 'reply']) == 1
            comp = next(m for m in messages if m['type'] == 'jev_completeness')
            if outcome == 'queued_invalid':
                assert d.state == 'stopped' and not comp['failed'] and not comp['degraded']
                assert len([r for r in model.requests if r.purpose == 'voice_jev_entry']) == 2
                assert not c.input_records['inp'].get('answered')
                return
            success = outcome not in ('invalid', 'failed')
            degraded = success and outcome != 'normal'
            assert comp['degraded'] == degraded and comp['failed'] != success, comp
            assert next(row['degraded'] for stage, row in traces if stage == 'jev_attempt_finished') == degraded
            assert c._early_claim is None
            if success:
                assert d.state in {'playing', 'completed'}
            else:
                assert not c.input_records['inp'].get('answered') and d.state in {'failed', 'stopped'}
            assert len([r for r in model.requests if r.purpose == 'voice_jev_entry']) == 1
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('transition', ['quiet', 'still_talking', 'revised', 'resumed_during_face_lookup'])
def test_streamed_sentence_can_use_a_pause_before_the_verdict(process, transition):
    """Simulate a detector still active when the first JSON string closes."""
    from threading import Event
    release = Event()
    traces, messages = [], []

    class Stream(Model):
        def generate_stream(self, request):
            self.requests.append(request)
            yield '{"front":"你好。",'
            assert release.wait(5)
            rest = entry(control='keep',
                         items=[dict(i=1, person='unknown', certainty='unknown', why='无实名依据')])
            yield json.dumps(rest, ensure_ascii=False)[1:]

    async def run():
        active = True
        checked, started = asyncio.Event(), asyncio.Event()

        def speech():
            if getattr(c, '_early_claim', None):
                checked.set()
            return active and bool(model.requests)

        async def send(message):
            messages.append(message)
            if message['type'] == 'audio':
                started.set()

        model = Stream([])
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.01,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        c.speech_active = speech
        resumed = asyncio.Event()
        if transition == 'resumed_during_face_lookup':
            async def face_lookup(*args, **kwargs):
                nonlocal active
                await asyncio.sleep(0)
                active = True
                resumed.set()
            c._prepare_spoken_face_question = face_lookup
        c.trace_voice_stage = lambda stage, **kw: traces.append((stage, kw))
        try:
            await c.accept(Transcript('匠石，给你打个招呼。', 'A', 0, 1200, True, input_id='first'))
            await asyncio.wait_for(checked.wait(), 2)
            assert c.delivery.current is None and not started.is_set()
            if transition == 'quiet':
                active = False
                await asyncio.wait_for(started.wait(), 2)
                assert not release.is_set()
            elif transition == 'resumed_during_face_lookup':
                active = False
                await asyncio.wait_for(resumed.wait(), 2)
                assert c.delivery.current is None and not started.is_set()
            elif transition == 'revised':
                c.input_records['first']['superseded_by'] = 'new'
                active = False
                await asyncio.sleep(.09)
                assert not started.is_set()
            release.set()
            await asyncio.wait_for(c.queue.join(), 3)
            early = next(kw['early_speech'] for stage, kw in traces if stage == 'jev_attempt_finished')
            assert early['waited_for_quiet'] and early['sentence_ms'] >= 0
            if transition == 'quiet':
                assert early['status'] == 'accepted'
                assert len([m for m in messages if m['type'] == 'reply']) == 1
            elif transition == 'revised':
                assert early['status'] == 'stale' and not started.is_set()
            elif transition == 'resumed_during_face_lookup':
                assert early['status'] == 'new_input'
            else:
                assert early['status'] == 'speech_active' and 'start_ms' not in early
            assert c._early_claim is None
        finally:
            release.set()
            await c.close()

    asyncio.run(run())


def test_recent_scene_voice_marks_already_answered_utterance(process, tmp_path):
    from time import time
    from jshi.core.envelope import InputEnvelope
    from jshi.vision.config import VisionConfig
    from jshi.vision.store import VisionStore
    from tests.test_vision import image

    async def run():
        cfg = VisionConfig()
        store = VisionStore(tmp_path / 'vision', cfg)
        process.vision = SimpleNamespace(store=store, config=cfg)
        store.set_capture('stone', 'phone')
        at = time()
        frame = store.add_frame('stone', image(), at, 'phone', capture_id='phone')
        snap = store.publish('stone', frame, '一人朝着镜头。', model='test')
        scope = store._brief_scope('stone', frame)
        env = InputEnvelope('s', 'initiative', (), SpeakerEvidence('environment'), visual_snapshot_id=snap['id'])
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0))
        async def nearby():
            material, *_ = await c._scene_material(env, process.vision, snap)
            assert 'inp-ans' not in str(material['同场邻近发言'])
            return material['同场邻近发言']
        try:
            c.input_records['inp-ans'] = {}
            c.recent_scene_voice = ((scope['field_stream'], scope['start_seq']), at, {'原话': '你好'}, 'inp-ans')
            for key in ('ack-test', (c.epoch, -1), 'real'):
                c.reply_input_ids[key] = ['inp-ans']
                if isinstance(key, tuple):
                    c.slow_ack_owners[key] = (c.epoch, 1)
                await c._start_plan((ResponseItem('verbal', '你好。', ('lux-id',)),), 'lux-id', c.epoch, key)
                d = c.delivery.current
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='started'))
                row = await nearby()
                assert '已应答' not in row and ('暂不抢答' in row['与画面的关联']) == (key == 'real')
                await c.acknowledge(dict(reply_id=d.reply_id, segment=0, phase='completed'))
                assert (await nearby()).get('已应答', False) == (key == 'real')
        finally:
            await c.close()
    asyncio.run(run())


def test_per_row_unlisted_person_downgrades_without_dropping_direct_reply():
    batch = [
        {'n': 1, 'text': '嗯，匠石，我今天把你搬到另外一', 'who': 'unknown', 'source': 'voice',
         'person_scope': 'unaligned_cloud_span', 'candidates': []},
        {'n': 2, 'text': '个房间了。', 'who': 'unknown', 'source': 'voice',
         'candidates': [{'who': 'P1', 'score': 0.8}]},
    ]
    resp = entry(
        route='prepare', control='keep', interaction='direct', utterance_complete='complete',
        process_refs=['I1', 'I2'], pending_refs=[], decision_refs=['I1', 'I2'],
        items=[
            {'i': 1, 'person': 'P1', 'certainty': 'tentative', 'why': '紧接上文暂定'},
            {'i': 2, 'person': 'P1', 'certainty': 'tentative', 'why': '候选指向P1'},
        ],
    )
    res = VoiceJEV(Model([resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', batch, [], {'state': 'completed', 'names': ['匠石']})
    assert not res.model_error
    assert res.route == 'main' and res.action == 'respond'
    assert res.items[0].speaker_pick == 'unknown' and res.items[0].speaker_level == '不确定'
    assert res.items[1].speaker_pick == 'P1' and res.items[1].speaker_level == '可能'
    assert 'unlisted_person_unknown' in (res.stage_records[0].get('normalization') or '')


def test_nested_empty_extra_field_is_stripped_while_nonempty_still_fails():
    ok_resp = entry(route='background', control='keep', interaction='none')
    ok_resp['participation'] = {**ok_resp['participation'], 'verdict_note': ''}
    res_ok = VoiceJEV(Model([ok_resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '还行吧？', 'who': 'P1'}], [], {'state': 'completed'})
    assert not res_ok.model_error
    assert 'empty_unknown_fields' in (res_ok.stage_records[0].get('normalization') or '')

    bad_resp = entry(route='background', control='keep', interaction='none')
    bad_resp['participation'] = {**bad_resp['participation'], 'verdict_note': 'extra'}
    res_bad = VoiceJEV(Model([bad_resp]), mode='split', fallback_models=[]).decide_batch(
        'stone', [{'n': 1, 'text': '还行吧？', 'who': 'P1'}], [], {'state': 'completed'})
    assert res_bad.model_error and 'verdict_note' in res_bad.model_error


def test_parse_json_object_repairs_dangling_and_smart_closing_quotes():
    from jshi.skill.base import parse_json_object

    dangling = (
        '{"front":{"route":"self_reply","reply":"原来是另一个房间。"},'
        '"participation":{"verdict":"idle","basis":"旧表达已播完。","},'
        '"interaction":"direct"}'
    )
    parsed_dangling = parse_json_object(dangling)
    assert parsed_dangling['front']['reply'] == '原来是另一个房间。'
    assert parsed_dangling['participation']['basis'] == '旧表达已播完。'
    assert parsed_dangling['interaction'] == 'direct'

    smart_quote = (
        '{"front":{"route":"self_reply","reply":"哈哈，逗我玩呢。"},'
        '"items":[{"i":1,"why":"声纹与联合确认均指向lux，可确认。”\n  }],'
        '"interaction":"direct"}'
    )
    parsed_smart = parse_json_object(smart_quote)
    assert parsed_smart['items'][0]['why'] == '声纹与联合确认均指向lux，可确认。'
    assert parsed_smart['interaction'] == 'direct'

    valid_chinese = '{"text":"他说“你好”，然后走了","comma":",","empty":""}'
    assert parse_json_object(valid_chinese) == {
        'text': '他说“你好”，然后走了',
        'comma': ',',
        'empty': '',
    }


def test_judge_record_offloads_acquaintances_record_off_event_loop():
    import asyncio
    import threading
    from types import SimpleNamespace
    from jshi.app.voice_judge import VoiceJudgmentMixin
    from jshi.core.envelope import SpeakerEvidence
    from jshi.voice.jev import BatchDecision, BatchItem

    threads = []
    loop_thread = {}

    class Host(VoiceJudgmentMixin):
        subject_id = 'stone'
        session_id = 's1'
        jev_interaction_origin = None
        _early_claim = None
        reply_records = {}
        input_records = {}
        async def emit(self, *a, **kw): pass
        async def publish_pipeline(self, *a, **kw): pass
        def trace_voice_stage(self, *a, **kw): pass
        def _remember_reply_origin(self, *a, **kw): pass
        def _early_permission(self, *a, **kw): return False
        def _early_delivery_valid(self, *a, **kw): return False
        def record(self, *a, **kw): pass

    host = Host()
    host.entry_scheduler = SimpleNamespace(schedule=SimpleNamespace(current=lambda: None))
    host.decisions = SimpleNamespace(config={'mode': 'off'})
    host.jev_scene_store = SimpleNamespace(state={'generation': 0})
    host.slow_work = SimpleNamespace(by_key={})
    host.process = SimpleNamespace(
        vision=None,
        situation=None,
        pending_scene=SimpleNamespace(input_ids=lambda *a: set()),
    )
    host.dialogue = SimpleNamespace(note=lambda *a, **kw: '')
    host.delivery = SimpleNamespace(snapshot=lambda: {'state': 'idle'})
    host.acquaintances = SimpleNamespace(record=lambda *a, **kw: threads.append(threading.get_ident()))
    host.jev = SimpleNamespace(mode='split')

    u = SimpleNamespace(
        input_id='u1',
        text='哈喽',
        speaker=SpeakerEvidence('recognized', 'OBJ-lux', 'lux', 'recognized', 'score_confirmation'),
        received_at_ms=1000.0,
    )
    item = BatchItem(1, 'yes', 0.9, 'ok', 'P1', '确定', 'ok', 'relevant')
    result = BatchDecision(items=(item,), action='ignore', reason='ok', judged=True, interaction='direct')
    judgment = SimpleNamespace(
        utterances=(u,), names={}, batch=[{'n': 1, 'text': '哈喽'}], cutoff=1000.0, started=0.0,
        input_prepare_ms=1, situation=None, overlap=False, visual_contact=None,
        shared_revision=(0, 0), source_versions={}, revision=None,
        acquaintances=host.acquaintances,
        delivery={'short_chat': {'allowed': False}, 'environment': {}},
        early_speech={}, snapshot={'state': 'idle'}, state='idle',
        preparation_wall=0.0,
        envelope=SimpleNamespace(
            visual_snapshot_id='', visual_field_anchor='', environment_scene='',
            visual_frames=(), parts=(),
        ),
    )
    attempt = SimpleNamespace(
        result=result, decision=result, items=(item,),
        delivery={'envelope': {}, 'environment': {}},
        prompt_activity_id='a1', stale_causes=[], timed_out=False,
        text_fallback=False, path='split', sent_requests=1,
    )

    async def run():
        loop_thread['id'] = threading.get_ident()
        await host._judge_record(judgment, attempt, None)

    asyncio.run(run())
    assert threads and all(tid != loop_thread['id'] for tid in threads)
