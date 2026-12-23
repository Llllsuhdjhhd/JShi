from tests.jev_material_helpers import read_material
import asyncio
import json
from dataclasses import replace
from threading import Event

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse
from jshi.voice.jev import VoiceJEV, BatchItem
from jshi.voice.jev_scene import JEVSceneStore, JEVSceneWriter, recent_material, scene_refresh_reason
from jshi.voice.volc import Transcript
from tests.test_voice import process, FakeCloud


def test_commit_covers_only_snapshot_and_survives_restart(tmp_path):
    path = tmp_path / 'jev.json'
    store = JEVSceneStore(path)
    store.append('a', {'text': '先问去哪', 'at': 1}, codes={'P1': 'person-id'})
    snap = store.snapshot()
    store.append('b', {'text': '杭州', 'at': 2})
    assert store.commit(snap, 'P1在讨论去哪。')
    restored = JEVSceneStore(path).snapshot()
    assert restored['scene'] == 'P1在讨论去哪。'
    assert [r['id'] for r in restored['events']] == ['b']
    assert restored['codes'] == {'P1': 'person-id'}
    assert not store.commit(snap, '旧任务晚到')


def test_scene_idle_refresh_count_chars_age_and_recent_main_guard():
    snap = {'events': [{'id': str(n), 'payload': {'text': '一段输入'}} for n in range(6)]}
    assert scene_refresh_reason(snap, idle_seconds=14, pending_seconds=90) == ''
    assert scene_refresh_reason(snap, idle_seconds=16, pending_seconds=16) == 'idle_input_count'
    snap['events'] = [{'id': 'a', 'payload': {'text': '字' * 800}}]
    assert scene_refresh_reason(snap, idle_seconds=16, pending_seconds=16) == 'idle_input_chars'
    snap['events'][0]['payload']['text'] = '少量旁谈'
    assert scene_refresh_reason(snap, idle_seconds=16, pending_seconds=29) == ''
    assert scene_refresh_reason(snap, idle_seconds=30, pending_seconds=30) == 'idle_pending_age'
    assert scene_refresh_reason({'events': []}, idle_seconds=100, pending_seconds=100) == ''


def test_background_only_inputs_refresh_scene_without_starting_main(process, monkeypatch):
    # Isolate entry routing from independently scheduled autonomous reviews.
    monkeypatch.setenv("JSHI_IDLE_DISABLE", "1")
    class Gate:
        def generate(self, req):
            rows = json.loads(req.input_text)['input']['lines']
            return ModelResponse(model='fake', text=json.dumps({
                'items':[{'n':r['i'],'to_jiangshi':'no','relevance':'unrelated'} for r in rows]}))
    class Writer:
        def generate(self, req):
            return ModelResponse(model='fake', text=json.dumps({'scene':'电视在播放英文叙事，两句是背景声音，尚无向匠石的交往。'}))
    process.person_review_model = Writer()
    async def run():
        async def send(m): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=VoiceJEV(Gate(), mode='legacy'), input_pause_s=.01,
                              scene_idle_s=0, scene_batch_inputs=2, scene_batch_chars=10000)
        try:
            await c.accept(Transcript('媒体台词一', 'A', 0, 1000, True))
            await c.accept(Transcript('媒体台词二', 'A', 1000, 2000, True))
            await asyncio.wait_for(c.queue.join(), 2)
            async def wait_scene():
                while not (rows := [r for r in process.repository.list_history('stone')
                                     if r.event_type == 'voice_jev_scene']):
                    await asyncio.sleep(.02)
                return rows[-1]
            record = await asyncio.wait_for(wait_scene(), 3)
            assert not process.cognition.requests
            assert record.content['accepted'] and record.content['trigger'] == 'idle_input_count'
            assert not c.jev_scene_store.snapshot()['events']
        finally:
            await c.close()
    asyncio.run(run())


def test_recent_window_defers_unread_backlog_and_consumes_only_read_prefix(tmp_path):
    store = JEVSceneStore(tmp_path / 'scene.json')
    store.append('correction:1', {'text': '人工确认P2是luguang，不是lux', 'at': 1})
    for n in range(40):
        store.append(str(n), {'text': f'第{n}句' + '材料' * 100, 'at': n + 2})
    snap = store.snapshot()
    rows, reference = recent_material(snap, '\n'.join(f'B{n}  完整块' + '参考' * 100 for n in range(8)))
    assert snap['material_window']['chars'] <= 3000
    assert not rows[-1]['text'].startswith('第39句')
    assert snap['material_window']['deferred_input_ids']
    assert rows[0]['text'].startswith('人工确认')
    assert all('完整块' in block for block in reference.splitlines())
    store.append('new-after-snapshot', {'text': '下一轮新话', 'at': 100})
    assert store.commit(snap, '正在进行最新对话。')
    pending = [r['id'] for r in store.snapshot()['events']]
    assert pending == snap['material_window']['deferred_input_ids'] + ['new-after-snapshot']
    assert not store.path.with_suffix('.archive.jsonl').exists()
    processed = set(snap['material_window']['model_input_ids'])
    assert not processed.intersection(pending)



def test_scene_writer_marks_omissions_and_never_silently_truncates_large_event(tmp_path, monkeypatch):
    monkeypatch.setattr('jshi.voice.jev_scene.time', lambda: 10)
    class Model:
        def generate(self, request):
            self.data = read_material(request.input_text)
            return ModelResponse(model='fake', text='{"scene":"本轮长材料未载入，不推断已解决。"}')
    store = JEVSceneStore(tmp_path / 'scene.json')
    store.append('large', {'text': '不是' + '字' * 5000, 'at': 1})
    store.append('recent', {'text': '等一下，先别继续', 'at': 2})
    snap = store.snapshot()
    model = Model()
    scene, _ = JEVSceneWriter(model).run('stone', snap, 'B1[2分钟前]  旧参考' + '字' * 4000 + '\nB2[1分钟前]  最新完整参考')
    assert model.data['window']['omitted_events'] == 1
    assert model.data['now'] == 0
    assert model.data['input_output'] == [{'ref':'E2', 'text': '等一下，先别继续', 'at': -10.0}]
    assert model.data['main_scene'] == '[1分钟前]  最新完整参考'
    assert store.commit(snap, scene)
    archive = json.loads(store.path.with_suffix('.archive.jsonl').read_text(encoding='utf-8'))
    assert archive['events'][0]['payload']['text'] == '不是' + '字' * 5000


def test_failed_window_commit_keeps_unread_records_and_writes_no_archive(tmp_path):
    store = JEVSceneStore(tmp_path / 'scene.json')
    store.append('large', {'text': '字' * 5000})
    snap = store.snapshot()
    recent_material(snap, '')
    store.correct({'text': '人工纠正'})
    assert not store.commit(snap, '过时片场')
    assert not store.path.with_suffix('.archive.jsonl').exists()
    assert store.snapshot()['events'][0]['id'] == 'large'


def test_manual_correction_invalidates_inflight_scene(tmp_path):
    store = JEVSceneStore(tmp_path / 'jev.json')
    store.append('a', {'text': '姓名线索'})
    snap = store.snapshot()
    store.correct({'text': '人工确认是另一人'})
    assert not store.commit(snap, '错误姓名')
    assert len(store.snapshot()['events']) == 2


def test_oversized_scene_does_not_lose_pending_events(tmp_path):
    store = JEVSceneStore(tmp_path / 'jev.json')
    store.append('a', {'text': '未解决提问'})
    with pytest.raises(ValueError):
        store.commit(store.snapshot(), '字' * 1001)
    assert store.snapshot()['scene'] == ''
    assert store.snapshot()['events'][0]['id'] == 'a'


def test_first_stage_is_compact_and_only_selects_prompt():
    class Model:
        def generate(self, req):
            self.req = req
            payload = json.loads(req.input_text)
            assert set(payload) == {'input', 'scene', 'now', 'short_chat', 'waiting', 'conversation', 'playback'}
            assert payload['short_chat']['allowed'] is False
            assert payload['input']['unwritten'][0]['text'] == '要我帮你查天气吗？'
            assert 'long-internal-input-id' not in req.input_text
            assert payload['input']['lines'][0]['p'] == 'P1'
            assert payload['input']['lines'][0]['name'] == 'lux'
            schema = json.loads(req.system_extra.split('Schema：')[1])
            assert 'tool_needed' not in schema['properties']
            assert set(schema['properties']) == {'items', 'level', 'recall_memory', 'main_image', 'utterance_complete', 'control', 'route', 'reply', 'waiting_reply', 'decision_reason', 'decision_refs'}
            item_schema = schema['properties']['items']['items']
            assert set(item_schema['properties']) == {'i','person','certainty','why','score_override'}
            assert item_schema['properties']['score_override'] == {'type': 'boolean'}
            assert 'score_override' not in item_schema['required']
            return ModelResponse(model='gate', text=json.dumps({'level':1, 'recall_memory':False,
                'items':[{'i':1,'person':'P1','certainty':'confirmed','why':'本句声纹明确，无具体冲突'}]}))
    model = Model()
    result = VoiceJEV(model, mode='legacy').decide_batch('stone', [{'n':1,'input_id':'long-internal-input-id',
        'who':'P1（lux）','text':'要','voice_evidence':{'pick':'P1','strength':'clear'},
        'candidates':[{'who':'P1','score':.5,'source':'voiceprint'}]}],
        [{'p':'匠石','basis':'已播出','text':'要我帮你查天气吗？'}], {'jev_scene':'之前在闲聊','state':'completed'})
    assert result.main_prompt_hint['level'] == 1
    assert result.items[0].speaker_pick == 'P1'


def test_invalid_batch_output_falls_back_without_false_confirmation():
    class Model:
        def generate(self, req):
            return ModelResponse(model='gate', text='{"level":3,"items":[],"control":"pass"}')
    result = VoiceJEV(Model(), mode='legacy').decide_batch('stone', [{'n':1,'text':'匠石你好'}], [], {})
    assert not result.judged and result.model_error
    assert result.action == 'ignore' and result.items[0].to_jiangshi == 'no'
    assert not result.main_prompt_hint


def test_exact_supplied_display_labels_do_not_discard_whole_batch():
    batch = [dict(n=1, who='P1（lux）', text='你好', voice_evidence={'pick':'P1','strength':'clear'}),
             dict(n=2, who='待定声音', text='好不开心啊', voice_evidence={'pick':'','strength':'unavailable'})]
    result = VoiceJEV(mode='legacy')._from_current([
        dict(i=1,person='P1（lux）',certainty='confirmed',why='本句声纹明确'),
        dict(i=2,person='待定声音',certainty='unknown',to='maybe',keep='uncertain',why='暂不能确定')], batch, '')
    assert [i.speaker_pick for i in result.items] == ['P1','unknown']
    with pytest.raises(ValueError):
        VoiceJEV(mode='legacy')._from_current([dict(i=1,person='P1（另一人）',certainty='confirmed',to='yes',keep='related')],batch[:1],'')


def test_short_audio_context_confirmation_reaches_final_identity_and_ui(process):
    async def run():
        sent=[]
        async def send(m): sent.append(m)
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            code=c.assign_code('lux-id','lux')
            initial=SpeakerEvidence('1',label='声音归属待定',method='unassigned_audio')
            u=SceneUtterance('好不开心啊。',initial,0,1410,input_id='short')
            c.source_speakers['short']=initial
            c.candidate_cache['short']=[{'object_id':'lux-id','source':'repeated_short_audio'}]
            item=VoiceJEV(mode='legacy')._from_current([dict(i=1,person=code,certainty='confirmed',to='yes',keep='related',
                independent_basis=1, why='辅助比较lux明显领先，紧接lux的假期感受，无换人线索')],
                [dict(n=1,who='待定声音',speaker_evidence=['此前已归给lux的发言：这次假期我过得不好。'],voice_evidence={'pick':'','strength':'unavailable'},candidates=[{'who':code,'source':'repeated_short_audio'}])],'').items[0]
            final=c._apply_attribution([u],[item])
            assert final[0].speaker.object_id=='lux-id'
            assert final[0].speaker.status=='recognized'
            await c._publish_attribution(final,[item],{'judged':True})
            assert sent[-1]['type']=='identity_final'
            assert sent[-1]['speaker']['label']=='lux'
            assert sent[-1]['voice_initial']['label']=='声音归属待定'
            assert sent[-1]['jev_status']=='completed'
            await c._publish_attribution([u],[],{'judged':False,'model_error':'invalid identity'})
            assert sent[-1]['jev_status']=='failed'
            assert sent[-1]['certainty']==''
        finally:
            await c.close()
    asyncio.run(run())


def test_final_jev_can_rebut_voice_but_preserves_manual_annotation(process):
    async def run():
        async def send(m): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            p1 = c.assign_code('lux-id', 'lux')
            from jshi.recognition import ObjectProfile
            process.profiles.create(ObjectProfile('other-id', '另一人'))
            p2 = c.assign_code('other-id', '另一人')
            initial = SpeakerEvidence('A','lux-id','lux','recognized','voiceprint_match',.5)
            u = SceneUtterance('是我，另一人',initial,0,2000,input_id='a')
            c.source_speakers['a'] = initial
            c.candidate_cache['a'] = [{'object_id':'lux-id'}, {'object_id':'other-id'}]
            verdict = BatchItem(1,speaker_pick=p2,speaker_level='确定',speaker_reason='有区别于lux的明确语义依据')
            final = c._apply_attribution([u], [verdict])[0]
            assert final.speaker.object_id == 'other-id'
            assert final.speaker.status == 'recognized'
            assert c.source_speakers['a'] == initial
            manual = replace(u, speaker=replace(initial,method='manual_annotation'))
            assert c._apply_attribution([manual],[verdict])[0].speaker.object_id == 'lux-id'
        finally:
            await c.close()
    asyncio.run(run())


def test_unwritten_output_is_visible_until_scene_covers_it(process):
    async def run():
        async def send(m): pass
        c = VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            c.jev_scene_store.append('played',{'p':'匠石','text':'要查天气吗？','basis':'已播出','at':1})
            u=SceneUtterance('要',SpeakerEvidence('A'),0,1000,input_id='new',received_at_ms=2)
            context,_=c._jev_context([u])
            assert context[0]['text']=='要查天气吗？'
            snap=c.jev_scene_store.snapshot()
            assert c.jev_scene_store.commit(snap,'匠石已经问要不要查天气，正在等回答。')
            from time import time
            assert c._jev_context([replace(u,received_at_ms=time()*1000+1)])[0]==[]
        finally:
            await c.close()
    asyncio.run(run())


def test_same_session_restore_keeps_pending_and_short_code_mapping(process):
    async def run():
        async def send(m): pass
        c=VoiceConversation(process,'stone',FakeCloud(),send,session_id='resume123')
        code=c.assign_code('lux-id','lux')
        c.jev_scene_store.append('old',{'text':'还没有整理'},codes=c.code_owner,labels=c.code_labels)
        await c.close()
        restored=VoiceConversation(process,'stone',FakeCloud(),send,session_id='resume123')
        try:
            assert restored.assign_code('lux-id','lux')==code
            assert restored.jev_scene_store.snapshot()['events'][0]['id']=='old'
        finally:
            await restored.close()
    asyncio.run(run())


def test_scene_completed_after_input_cannot_add_future_context(tmp_path, monkeypatch):
    store = JEVSceneStore(tmp_path/'scene.json')
    store.append('early', {'text':'此前实际说过', 'at':10})
    snap = store.snapshot()
    monkeypatch.setattr('jshi.voice.jev_scene.time',lambda: .030)
    assert store.commit(snap,'后来才完成的场面')
    store.append('late',{'text':'之后才播出', 'at':40})
    scene, context = store.view(20)
    assert scene == ''
    assert [r['text'] for r in context] == ['此前实际说过']
    assert store.view(35)[0] == '后来才完成的场面'


def test_entry_context_keeps_uncovered_old_events_without_deleting_backlog(tmp_path, monkeypatch):
    monkeypatch.setenv('JSHI_JEV_CONTEXT_IDLE_SECONDS', '300')
    store = JEVSceneStore(tmp_path/'scene.json')
    now = 1_000_000
    store.append('old', {'text': '上次问过天气', 'at': now - 600_000})
    store.append('recent', {'text': '刚才打招呼', 'at': now - 1000})
    store.append('unknown-time', {'text': '不知何时的旧话'})
    scene, context = store.view(now)
    assert scene == ''
    assert [r['text'] for r in context] == ['上次问过天气', '刚才打招呼']
    assert len(store.snapshot()['events']) == 3


def test_entry_context_preserves_long_continuous_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv('JSHI_JEV_CONTEXT_IDLE_SECONDS', '300')
    store = JEVSceneStore(tmp_path/'scene.json')
    for index, timestamp in enumerate((1000, 200_000, 400_000, 600_000)):
        store.append(str(index), {'text': str(index), 'at': timestamp})
    assert len(store.view(601_000)[1]) == 4
    assert len(store.view(901_001)[1]) == 4  # idle time cannot mark unread events covered


def test_old_scene_is_preserved_but_old_dialogue_is_not_recent(tmp_path, monkeypatch):
    monkeypatch.setenv('JSHI_JEV_CONTEXT_IDLE_SECONDS', '300')
    store = JEVSceneStore(tmp_path/'scene.json')
    store.append('old', {'text': '已经离开的旧现场', 'at': 1000})
    monkeypatch.setattr('jshi.voice.jev_scene.time', lambda: 700)
    assert store.commit(store.snapshot(), '旧人物正在现场聊天')
    assert store.view(700_001) == ('旧人物正在现场聊天', [])


def test_background_notification_does_not_shift_filtered_batch_judgments(process):
    async def run():
        async def send(m): pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            who=SpeakerEvidence('A')
            first=SceneUtterance('无关旁话',who,0,1000,input_id='first')
            second=SceneUtterance('向匠石说话',who,1000,2000,input_id='second')
            items=(BatchItem(1,'no',relevance='unrelated'),BatchItem(2,'yes',relevance='related'))
            c._capture_jev_inputs((first,second),items)
            c.schedule_person_review((second,),items)
            rows={r['id']:r['payload'] for r in c.jev_scene_store.snapshot()['events']}
            assert rows['second']['judgment']['to']=='yes'
            assert rows['first']['judgment']['to']=='no'
        finally:
            await c.close()
    asyncio.run(run())
def test_atomic_scene_save_retries_transient_windows_sharing_denial(tmp_path, monkeypatch):
    from pathlib import Path
    import json
    from jshi.voice.jev_scene import JEVSceneStore
    path = tmp_path / 'scene.json'
    store = JEVSceneStore(path)
    original = Path.replace
    attempts = []
    def replace(source, target):
        attempts.append(target)
        if len(attempts) == 1:
            raise PermissionError('temporary sharing denial')
        return original(source, target)
    monkeypatch.setattr(Path, 'replace', replace)
    store.append('input', {'text':'前半句', 'at':1})
    assert len(attempts) == 2
    assert json.loads(path.read_text(encoding='utf-8'))['events'][0]['payload']['text'] == '前半句'



def test_scene_writer_widens_previous_context_without_covering_it_again(tmp_path):
    from jshi.voice.scene_material import encoded_size, recent_scene_blocks

    class Model:
        def generate(self, request):
            self.data = read_material(request.input_text)
            return ModelResponse(model='fake', text='{"scene":"仍在谈行程。"}')

    store = JEVSceneStore(tmp_path / 'scene.json')
    for n in range(7):
        store.append(str(n), {'text': f'问{n}' + '甲' * 155, 'at': 10 + n})
    assert store.commit(store.snapshot(), '先前在谈行程。')
    store.append('new', {'text': '那明天呢？', 'at': 20})
    snapshot = store.snapshot()
    model = Model()
    main = 'B1[2分钟前] 旧话' + '乙' * 310 + '\nB2[刚才] 讨论行程' + '甲' * 980
    JEVSceneWriter(model).run('stone', snapshot, main)
    previous = snapshot['recent_context']
    assert 800 < encoded_size(previous) <= 1500
    assert [row['text'][:2] for row in model.data['recent_context']] == [f'问{i}' for i in range(1, 7)]
    assert snapshot['material_window']['model_input_ids'] == ['new']
    assert model.data['window']['reference_limit'] == 1200
    assert model.data['main_scene'] == main.split('B2')[1]
    # A pair that would only fit without the newline must keep the newer whole block.
    assert recent_scene_blocks('B1[刚才]甲\nB2[刚才]乙', 10) == ('[刚才]乙', 1)
    snapshot['revisions'][-1]['events'][-2]['payload']['text'] = '长' * 1501
    recent_material(snapshot, main)
    assert all('长' not in r['text'] for r in snapshot['recent_context'])
    assert snapshot['recent_context'][-1] == previous[-1]
