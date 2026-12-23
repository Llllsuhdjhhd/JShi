from __future__ import annotations

import asyncio
import json
from threading import Event

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse, ResponseItem, ResponsePlan
from jshi.subject import HistoryKind
from jshi.voice.jev import VoiceJEV
from jshi.voice.volc import Transcript
from tests.test_voice import FakeCloud, Model, process


def test_related_background_kept_unrelated_dropped_and_memory_clean(process):
    class Judge:
        def generate(self, request):
            return ModelResponse(model='test', text=json.dumps({'items': [
                {'n': 1, 'to_jiangshi': 'no', 'relevance': 'related', 'score': .1},
                {'n': 2, 'to_jiangshi': 'yes', 'relevance': 'related', 'score': .9},
                {'n': 3, 'to_jiangshi': 'no', 'relevance': 'unrelated', 'score': .1},
            ]}))

    async def run():
        messages = []
        async def send(message): messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Judge(), mode='legacy'), input_pause_s=.02)
        try:
            await c.accept(Transcript('下午博物馆关门', 'A', 0, 1800, True))
            await c.accept(Transcript('匠石，那我们该去哪', 'B', 1900, 3800, True))
            await c.accept(Transcript('你的快递在楼下', 'C', 3900, 5500, True))
            await asyncio.wait_for(c.queue.join(), 2)
            await asyncio.wait_for(c.turn_queue.join(), 3)
            assert process.cognition.requests, messages
            text = process.cognition.requests[0].input_text
            assert '下午博物馆关门' in text and '匠石，那我们该去哪' in text
            assert '你的快递在楼下' not in text
            assert len(c.scene) == 3
            facts = process.repository.list_history('stone', HistoryKind.FACT)
            stored = next(row.content['text'] for row in facts if row.event_type == 'external_input')
            assert 'JEV 初判' not in stored and 'P1' not in stored and 'P2' not in stored
        finally:
            await c.close()
    asyncio.run(run())


def test_only_background_does_not_start_main_and_unknown_relevance_is_kept():
    jev = VoiceJEV(mode='legacy')
    decision = jev._from_items([{'n': 1, 'to_jiangshi': 'no', 'relevance': 'related'}], [{'n': 1}], '')
    assert decision.action == 'ignore' and decision.items[0].keep
    decision = jev._from_items([{'n': 1, 'to_jiangshi': 'no'}, {'n': 2, 'to_jiangshi': 'maybe', 'score': float('nan')}],
                              [{'n': 1}, {'n': 2}], '')
    assert decision.action == 'respond' and decision.items[0].keep and decision.items[1].score == .5


def test_short_alias_target_is_resolved_before_playback(process):
    class Reply(Model):
        def generate(self, request):
            self.requests.append(request)
            return ModelResponse(model='test', response_plan=ResponsePlan('respond', items=(ResponseItem('verbal', '你好 lux', ('P1',)),)))
    process.cognition = Reply()
    async def run():
        messages = []
        async def send(message): messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.02)
        try:
            await c.accept(Transcript('我是 lux', 'A', 0, 1800, True))
            await asyncio.wait_for(c.queue.join(), 2)
            await asyncio.wait_for(c.turn_queue.join(), 3)
            await asyncio.sleep(.02)
            reply = next(message for message in messages if message['type'] == 'reply')
            assert reply['items'][0]['target_ids'] == (c.scene[0].speaker.object_id,)
            assert reply['items'][0]['target_labels'] == ['lux']
            assert c.scene[0].speaker.object_id != 'lux-id'
        finally:
            await c.close()
    asyncio.run(run())


def test_context_does_not_treat_later_playback_as_heard_before_input(process):
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            who = SpeakerEvidence('A', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
            prior = SceneUtterance('明天去哪', who, 0, 1000, input_id='prior', received_at_ms=10)
            current = SceneUtterance('那下午呢', who, 2000, 3000, input_id='current', received_at_ms=20)
            later = SceneUtterance('后面才说的', who, 4000, 5000, input_id='later', received_at_ms=40)
            c.scene.extend((prior, current, later))
            c._capture_jev_inputs((prior, current, later))
            c.played_history.extend((
                {'who': '匠石', 'basis': '已播出', 'text': '先去古镇', 'targets': ['lux-id'], 'at': 15},
                {'who': '匠石', 'basis': '已播出', 'text': '再去博物馆', 'targets': ['lux-id'], 'at': 30},
            ))
            context, spoken = c._jev_context((current,))
            text = json.dumps(context, ensure_ascii=False)
            assert '明天去哪' in text and '秒前已播：先去古镇' in spoken
            assert '再去博物馆' not in text and '后面才说的' not in text
            assert context[0]['at'] == 10
        finally:
            await c.close()
    asyncio.run(run())


def test_failed_write_keeps_batch_and_next_turn_rewrites_without_wait(process):
    from tests.test_write_zone_split import WriteModel
    process.write_zone = WriteModel()
    attempts = []
    original = process._commit_zone
    def fail_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            return False
        return original(*args, **kwargs)
    process._commit_zone = fail_once
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.02)
        try:
            await c.accept(Transcript('我是 lux', 'A', 0, 1800, True))
            await asyncio.wait_for(c.queue.join(), 2)
            await asyncio.wait_for(c.turn_queue.join(), 3)
            await asyncio.wait_for(c.write_queue.join(), 3)
            assert c.failed_write_jobs and process.pending_scene.snapshot('stone')
            await c.stop('测试停播放')
            await c.accept(Transcript('第二轮问题', 'A', 2000, 3800, True))
            await asyncio.wait_for(c.queue.join(), 2)
            await asyncio.wait_for(c.turn_queue.join(), 3)
            assert len(process.cognition.requests) == 2
            await asyncio.wait_for(c.turn_queue.join(), 3)
            await asyncio.wait_for(c.write_queue.join(), 3)
            assert len(process.cognition.requests) == 2 and not process.pending_scene.snapshot('stone')
        finally:
            await c.close()
    asyncio.run(run())


def test_emergency_interface_suppresses_stale_reply_while_main_busy(process):
    entered, release = Event(), Event()
    class Slow(Model):
        def generate(self, request):
            entered.set()
            assert release.wait(5)
            return super().generate(request)
    process.cognition = Slow()
    dispatched = []
    original_dispatch = process.action_router.dispatch
    def dispatch(**kwargs):
        dispatched.append(kwargs)
        return original_dispatch(**kwargs)
    process.action_router.dispatch = dispatch
    async def run():
        messages = []
        async def send(message): messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send, input_pause_s=.02)
        try:
            await c.accept(Transcript('我是 lux', 'A', 0, 1800, True))
            assert await asyncio.to_thread(entered.wait, 2)
            epoch = c.epoch
            assert await c.request_emergency_interrupt('外部紧急事件', expected_epoch=epoch)
            assert not await c.request_emergency_interrupt('旧事件', expected_epoch=epoch)
            release.set()
            await asyncio.wait_for(c.turn_queue.join(), 3)
            await asyncio.sleep(.03)
            assert not any(message['type'] == 'reply' for message in messages)
            assert not dispatched
            assert any(message['type'] == 'stop' for message in messages)
        finally:
            release.set()
            await c.close()
    asyncio.run(run())


def test_contextual_attribution_survives_into_next_jev_without_overwriting_known_identity(process):
    from jshi.voice.jev import BatchItem
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            code = c.assign_code('lux-id', 'lux')
            unknown = SpeakerEvidence('A', 'pending', '声音归属待定', 'unknown', 'unassigned_audio')
            first = SceneUtterance('那下午呢', unknown, 0, 500, input_id='first', received_at_ms=10)
            c.scene.append(first)
            c.candidate_cache['first'] = [{'object_id': 'lux-id', 'score': .28}]
            items = (BatchItem(1, speaker_pick=code, speaker_level='确定', speaker_score=.75),)
            result = c._apply_attribution([first], items)
            assert result[0].speaker.method == 'jev_attribution'
            c._capture_jev_inputs(result, items)
            assert c.annotations['first'].object_id == 'lux-id'
            next_input = SceneUtterance('再问一句', unknown, 1000, 1500, input_id='next', received_at_ms=20)
            context, _ = c._jev_context((next_input,))
            assert context[0]['p'] == code
            assert context[0]['judgment']['certainty'] == '确定'
            assert process.profiles.get('lux-id').status == 'confirmed'
            known = SpeakerEvidence('B', 'other-id', '已确认的人', 'recognized', 'manual_annotation')
            utterance = SceneUtterance('你好', known, 2000, 2500, input_id='known')
            c.candidate_cache['known'] = c.candidate_cache['first']
            assert c._apply_attribution([utterance], items)[0].speaker == known
        finally:
            await c.close()
    asyncio.run(run())


def test_unparseable_writer_is_not_treated_as_successful_empty_edit(process):
    from jshi.skill import SkillModelPort, WriteZoneSkill
    from tests.test_voice import envelope
    class Writer(Model):
        def generate(self, request):
            self.requests.append(request)
            text = 'bad writer output' if len(self.requests) <= 2 else '{"rewritten_context":"完整写好的现场"}'
            return ModelResponse(model='writer', text=text)
    writer = Writer()
    process.write_zone = SkillModelPort(WriteZoneSkill(writer), apply_to=('write_zone',))
    incoming, identities = envelope(process)
    process.experience('stone', incoming.text, envelope=incoming, resolved_speaker=identities.candidate(incoming.speaker), defer_write=True)
    job = process.take_deferred_write()
    assert job() is False and len(writer.requests) == 2
    assert process.pending_scene.snapshot('stone')
    assert job() is True and len(writer.requests) == 3
    assert not process.pending_scene.snapshot('stone')


def test_partial_voice_can_keep_recent_speaker_without_confirming_partial_scores(process):
    from types import SimpleNamespace
    from jshi.voice.jev import VoiceJEV

    async def run():
        messages = []
        async def send(message): messages.append(message)
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            code = c.assign_code('lux-id', 'lux')
            known = SpeakerEvidence('previous', 'lux-id', 'lux', 'recognized', 'score_confirmation')
            c.scene.append(SceneUtterance('我的老天。', known, 0, 500, input_id='old',
                                          recorded_start_at_ms=1000, recorded_end_at_ms=1500))
            now = SceneUtterance('你再看一下我在的呀。', known, 0, 900, input_id='now',
                                 recorded_start_at_ms=2000, recorded_end_at_ms=2900)
            source = SimpleNamespace(text=now.text, overlap=False, identity_note=json.dumps({
                'person_scope':'unaligned_cloud_span','grouping_basis':'provider_single_local_uncertain_prefix',
                'local_overlap_ranges':[]}))
            c.input_records['now'] = {'transcript':source}
            c.candidate_cache['now'] = [{'object_id':'lux-id','source':'voiceprint','score':.8}]
            batch = c._jev_batch([now])
            assert [r['source'] for r in batch[0]['candidates']] == ['recent_speaker']
            c.input_records['now']['personal_classifier'] = {'ranking':[{'object_id':'lux-id','label':'lux','score':1.0}]}
            batch = c._jev_batch([now])
            assert {r['source'] for r in batch[0]['candidates']} == {'partial_audio', 'recent_speaker'}
            assert not c.identity_comparison('now').get('confirmation')
            item, = VoiceJEV()._from_current([dict(i=1, person=code, certainty='confirmed',
                why='延续同一个人对镜头的追问')], batch, '').items
            assert item.speaker_level == '可能'
            c.candidate_cache.clear()
            result, = c._apply_attribution([now], [item])
            assert (result.speaker.object_id, result.speaker.status) == ('lux-id', 'provisional')
            c._capture_jev_inputs((result,), (item,))
            recorded = c.jev_scene_store.state['events'][-1]['payload']
            assert (recorded['p'], recorded['judgment']['certainty']) == (code, '可能')
            await c._publish_attribution((result,), (item,), {'judged':True})
            final = next(m for m in messages if m['type'] == 'identity_final')
            assert (final['identity_display']['label'], final['certainty']) == ('lux', '可能')
            source.overlap = True
            assert not c._jev_batch([now])[0]['candidates']
            result, = c._apply_attribution([now], [item])
            assert result.speaker.status == 'unknown'
        finally:
            await c.close()
    asyncio.run(run())


def test_partial_disagreement_and_anonymous_face_reach_both_judgments(process):
    from types import SimpleNamespace
    from jshi.recognition.profile import ObjectProfile
    from jshi.voice.jev_material import build_snapshot, support_for_main

    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            for oid, name in [('a-id','甲'), ('b-id','乙')]:
                process.profiles.create(ObjectProfile(oid, name, status='confirmed'))
            a = SpeakerEvidence('prior', 'a-id', '甲', 'recognized', 'score_confirmation')
            prior = SceneUtterance('刚才那句呢？', a, 0, 500, input_id='old',
                                   recorded_start_at_ms=1000, recorded_end_at_ms=1500)
            c.scene.append(prior)
            u = SceneUtterance('我都查。', a, 0, 800, input_id='new',
                               recorded_start_at_ms=3000, recorded_end_at_ms=3800)
            tr = SimpleNamespace(text=u.text, overlap=False, identity_note=json.dumps({
                'person_scope':'unaligned_cloud_span','grouping_basis':'single_partial_segment'}))
            c.input_records['old'] = {'scene_face_sample':(('camera', 1, 26, 'F4'), 1.3)}
            c.input_records['new'] = {'transcript': tr, 'personal_classifier': {
                'ranking':[{'object_id':'b-id','label':'乙','score':1.0}]}}
            c.candidate_cache['new'] = [{'object_id':'a-id','score':.17,'source':'repeated_short_audio'}]
            row, = c._jev_batch([u])
            row['source'] = 'voice'
            c._attach_speech_faces(row,u,[(3.5,[],('camera',1,26,'F1'),'')],False)
            assert {p['names'][0] for p in row['candidates'] if p['source']=='partial_audio_conflict'} == {'甲','乙'}
            assert 'F1' in row['voice_evidence']['frame_observation']
            recent = next(p for p in row['candidates'] if p['source']=='recent_speaker')
            assert recent['visible_continuity']
            # Same numeric track in another capture cannot link these two utterances.
            fresh, = c._jev_batch([u])
            fresh['source'] = 'voice'
            c._attach_speech_faces(fresh,u,[(3.5,[],('other-camera',1,26,'F1'),'')],False)
            assert all('visible_continuity' not in p for p in fresh['candidates'])
            c._attach_speech_faces(fresh,u,[],True)
            assert 'scene_face_sample' not in c.input_records['new']
            snapshot = build_snapshot({'input':{'lines':[{'i':1,'evidence_ref':'I1','text':u.text,'voice':row['voice_evidence']}]},
                                       'conversation':[]}, [row], {})
            evidence = str(snapshot['evidence'])
            assert 'F1' in evidence and '两项比较分歧' in evidence and 'visible_continuity' in evidence
            notes = str(support_for_main(snapshot))
            assert all(token in notes for token in ('F1','个人声音分类','人体轨迹'))
        finally:
            await c.close()
    asyncio.run(run())


def test_grounded_wait_redirect_during_thinking_with_empty_work_updates_normalizes_to_keep():
    class Model:
        def generate(self, request):
            return ModelResponse(model='fixture', text=json.dumps({
                'front': None,
                'participation': {'basis': '对方正在接续提问', 'verdict': 'continue'},
                'interaction': 'direct',
                'items': [{'i': 1, 'person': 'P1', 'certainty': 'confirmed', 'why': '声纹匹配'}],
                'utterance_complete': 'incomplete',
                'control': 'redirect',
                'route': 'wait',
                'process_refs': [],
                'pending_refs': ['I1'],
                'decision_reason': '等对方把话说完再合并回应',
                'decision_refs': ['I1'],
            }, ensure_ascii=False))

    gate = VoiceJEV(Model(), mode='split', fallback_models=[])
    result = gate.decide_batch('stone', [{'n': 1, 'who': 'P1', 'text': '那你刚才不是'}], [], {'state': 'thinking'})
    assert result.judged and not result.model_error and not result.routing_error
    assert result.route == 'wait' and result.control == 'keep'
    assert any(s.get('stage') == 'playback_control' and s.get('status') == 'normalized'
               for s in result.stage_records)


def test_autonomous_review_yields_when_human_turn_is_queued(tmp_path):
    from types import SimpleNamespace
    from jshi.app.voice import VoiceConversation
    from jshi.subject.cognition_runtime import runtime_for

    session = object.__new__(VoiceConversation)
    session.subject_id = 'stone'
    session.process = SimpleNamespace(repository=SimpleNamespace(path=tmp_path / 'subject.sqlite3'))
    session.epoch = 3
    session.retired_turns = {}
    recorded = []
    session.record = lambda kind, payload: recorded.append((kind, payload))
    session.delivery = SimpleNamespace(snapshot=lambda: {'state': 'idle'})
    runtime = runtime_for(session.process, 'stone')
    runtime.state = 'running'
    runtime.cancelled.clear()
    session.active_turn = {
        'state': 'thinking',
        'autonomous_review': True,
        'turn_key': (3, 7),
        'visual_review': {'aborted': False},
    }

    assert session._yield_autonomous_review('user_turn_queued') is True
    assert session.epoch == 3
    assert session.active_turn['yielded_to_user'] is True
    assert session.active_turn['visual_review']['yielded'] is True
    assert session.active_turn['visual_review']['aborted'] is True
    assert session.retired_turns[(3, 7)] == 'user_turn_queued'
    assert runtime.cancelled.is_set()
    assert recorded and recorded[0][0] == 'autonomous_review_yielded'

    # Must not preempt when audio playback is already active.
    runtime.cancelled.clear()
    session.active_turn = {'state': 'thinking', 'autonomous_review': True, 'turn_key': (3, 8)}
    session.delivery = SimpleNamespace(snapshot=lambda: {'state': 'playing'})
    assert session._yield_autonomous_review('user_turn_queued') is False
    assert (3, 8) not in session.retired_turns
    assert not runtime.cancelled.is_set()
