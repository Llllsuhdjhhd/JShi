from dataclasses import replace
from time import time
from types import SimpleNamespace

from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.core.envelope_sources import judging_envelope, typed_envelope
from jshi.core.environment_scene import EnvironmentScene, subject_quick_look_scope, subject_scene
from jshi.core.inputpack import pack_input, packet
from jshi.vision.config import VisionConfig
from jshi.vision.faces import FaceReferences
from jshi.vision.store import VisionStore
from tests.test_vision import image


def test_speech_scopes_freeze_new_input_and_identity_corrections():
    field = EnvironmentScene()
    speaker = SpeakerEvidence('unassigned', method='unassigned_audio')
    a = SceneUtterance('这个', speaker, 0, 100, input_id='one')
    b = replace(a, input_id='two')  # Same text and track do not prove the same person.
    env = judging_envelope('session', [a, b], speaker, '这个')
    visual = {'场的描述':'我面前的桌上有杯子。'}
    first = field.freeze(env, visual)
    assert [r['条目'] for r in first.environment_scene['本批输入及新到的材料']] == ['言1','言2']
    assert all('匿名声纹' not in r for r in first.environment_scene['本批输入及新到的材料'])
    field.feedback('one', '小林', '已确认', '用户指认此句', '人工标注', 'P2')
    field.feedback('one', '小李', '可能', '声纹较弱', '入口判断', 'P3')
    field.feedback('two', '小夏', '可能', '独立复核建议', '人物复核', 'P4')
    c = replace(a, text='再看这里', input_id='three')
    following = field.freeze(judging_envelope('session', [c], speaker, c.text), visual)
    rows = following.environment_scene['本批输入及新到的材料']
    assert [r['条目'] for r in rows] == ['言1','言2','言3']
    assert rows[0]['归属更新']['人物代号'] == 'P2'
    assert rows[0]['归属更新']['依据'] == '用户指认此句'
    assert rows[1]['复核建议']['人物'] == '小夏'
    main = subject_scene(following.environment_scene)
    assert '复核建议' not in main['本批输入及新到的材料'][1]
    assert main['视觉观察文字'] == following.environment_scene['视觉观察与新采样'] == visual
    assert '视觉观察与新采样' not in main
    assert field.freeze(first, {}).environment_scene == first.environment_scene
    assert '归属更新' not in first.environment_scene['本批输入及新到的材料'][0]


def test_typed_input_freezes_pending_latest_picture_without_voice_evidence(tmp_path):
    config = VisionConfig(enabled=True)
    store = VisionStore(tmp_path/'vision', config)
    vision = SimpleNamespace(store=store, config=config)
    store.set_capture('stone', 'run')
    stamp = time()-2
    old = store.add_frame('stone', image(), stamp, 'browser', capture_id='run')
    store.publish('stone', old, '杯子在桌面。', model='fixture')
    newest = store.add_frame('stone', image('red'), stamp+1, 'browser', capture_id='run')
    who = SpeakerEvidence('typed', 'selected', '小林', 'recognized', 'user_selected')
    packed = pack_input(typed_envelope('web-text', '看这个', who), vision, 'stone')
    assert packed.visual_frames == ((newest, stamp+1),)
    assert [p.kind for p in packed.parts] == ['text', 'image']
    scene = EnvironmentScene().freeze(packed, packet(packed, vision, 'stone')['visual_field'])
    visual = scene.environment_scene['视觉观察与新采样']
    assert '杯子在桌面' in visual['慢看结果']
    assert visual['尚未入场的新图'][-1]['本帧背景'] == '尚无本帧独立描述'
    row, = scene.environment_scene['本批输入及新到的材料']
    assert row['来源'] == '键入' and row['归属依据'] == 'user_selected' and '匿名声纹' not in row


def test_frozen_quick_look_keeps_its_own_scope_when_newer_cues_arrive():
    older = {'较早采样的快看结果': '桌上有杯子。', '背景依据': {'范围': '截至较早采样'}}
    pending = {'本帧背景': '尚无本帧独立描述', '距本次最新采样秒数': 0}
    field = {**older, '尚未入场的新图': [pending]}
    prior_scope = subject_quick_look_scope(field)
    assert prior_scope == '信封中的快看止于较早采样'
    detected = {**pending, '本地检测线索': '检出一张脸'}
    mixed = {**older, '尚未入场的新图': [detected]}
    shown = subject_scene({'视觉观察与新采样': mixed})['视觉观察文字']
    assert subject_quick_look_scope(shown) == prior_scope
    assert shown['较早采样的快看结果'] == {'采样时所见': '桌上有杯子。', '此后的画面': '本条没有后续观察，无法判断是否变化或变成什么样。'}
    assert mixed['较早采样的快看结果'] == '桌上有杯子。'
    assert shown['尚未入场的新图'] == [detected]
    assert not subject_quick_look_scope({'尚未入场的新图': [detected]})
    current = {'相同采样图核对': '最新采样与此前相同。'}
    assert subject_scene({'视觉观察与新采样': current})['视觉观察文字'] == current
    assert subject_quick_look_scope(current) == '信封中的快看涵盖本次最新采样'


def test_face_reference_persists_and_only_the_selected_face_gets_a_name(tmp_path):
    config = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', config)
    refs = FaceReferences(store.root.parent, config)
    store.set_capture('stone', 'run')
    stamp = time()-1
    frame = store.add_frame('stone', image(), stamp, 'browser', capture_id='run')
    refs.match_or_enroll('stone', [1,0], image(), observed_at=stamp, frame=frame)
    faces = [{'face':'F1', 'box':[0,0,.2,.5]}, {'face':'', 'box':[.7,0,1,.5], 'ambiguous':True}]
    store.add_evidence('stone',frame,[{'module':'face','frame':frame,'observed_at':stamp,
        'status':'completed','result':{'faces':faces}}])
    def people():
        return store.recent_field('stone', label={'person':'小林'}.get)['pending'][0]['people']
    before = people()
    assert before[0]['label'] == 'F1' and before[1]['face_ref'] != 'F1'
    refs.bind('stone', 'F1', 'person', basis='main_visual_association', frame=frame, reason='当事人报了姓名')
    assert '当事人报了姓名' in people()[0]['basis']
    refs.bind('stone', 'F1', 'person', basis='manual', frame=frame)
    refs.bind('stone', 'F1', 'person', basis='main_visual_association', frame=frame, reason='又一次猜测')
    after = people()
    assert after[0]['label'] == '小林' and after[0]['face_ref'] == 'F1'
    assert '人工关联' in after[0]['basis'] and after[1] == before[1]


def test_main_remaps_filtered_and_merged_speech_and_ignores_unrelated_snapshot():
    from jshi.core.environment_scene import main_scene

    field = EnvironmentScene()
    speaker = SpeakerEvidence('unassigned', method='unassigned_audio')
    a, b, c, d = [SceneUtterance(key, speaker, 0, 100, input_id=key) for key in 'abcd']
    def gate(*lines):
        env = judging_envelope('session', lines, speaker, lines[0].text)
        snapshot = field.freeze(env, {'场的描述': lines[0].text}).environment_scene
        return {'input_ids': [line.input_id for line in lines], 'environment_scene': snapshot}

    first, second, unrelated = gate(a, b), gate(c), gate(d)
    view, call = main_scene([first, second, unrelated], [c, b])
    assert call is second
    assert view['视觉观察与新采样']['场的描述'] == 'c'
    assert [(row['条目'], row['本批序号']) for row in view['本批输入及新到的材料']] == [('言3', 1), ('言2', 2)]
    assert view['此前现场发言'][0]['原话摘录'] == 'a'
    assert len(first['environment_scene']['本批输入及新到的材料']) == 2


def test_late_correction_keeps_its_original_occurrence_and_survives_asr_revision(monkeypatch):
    import jshi.core.environment_scene as module

    field = EnvironmentScene()
    clock = [1_800_000_000]
    monkeypatch.setattr(module, 'time', lambda: clock[0])
    speaker = SpeakerEvidence('track', method='anonymous_voice_cluster')
    line = SceneUtterance('第一稿', speaker, 0, 100, input_id='u', recorded_start_at_ms=clock[0]*1000)
    field.observe(line, 'S1')
    original_time = field.rows['u']['event']['发生时间']
    clock[0] += 150
    field.feedback('u', '小林', '已确认', '用户指认', '人工标注')
    field.observe(replace(line, text='修订原话'), 'S1')
    newcomer = replace(line, text='下一句', input_id='v', overlap=True)
    packet = field.freeze(judging_envelope('s', [newcomer], speaker, newcomer.text), {}, sound_code=lambda u: 'S1')
    old, new = packet.environment_scene['本批输入及新到的材料']
    assert old['发生时间'] == original_time and old['归属更新']['获知时间'] != original_time
    assert old['原话摘录'] == '修订原话' and old['条目'] == '言1'
    assert old['匿名声纹'] == 'S1' and '匿名声纹' not in new


def test_merged_transcript_replaces_old_lines_without_reassigning_cross_talk():
    field = EnvironmentScene()
    who = SpeakerEvidence('unassigned')
    a, b, c = [SceneUtterance(key, who, 0, 100, input_id=key) for key in 'abc']
    first = field.freeze(judging_envelope('s', [a, b], who, 'ab'), {})
    field.revise_transcript(['a', 'b'], '合并转写', unaligned=True)
    pending = field.freeze(judging_envelope('s', [c], who, 'c'), {})
    rows = pending.environment_scene['本批输入及新到的材料']
    assert all(row['转写待重新对齐'] for row in rows[:2])
    assert [row['原话摘录'] for row in rows[:2]] == ['a', 'b']
    field.revise_transcript(['a', 'b'], '合并转写')
    final = field.freeze(judging_envelope('s', [c], who, 'c'), {})
    assert final.environment_scene['本批输入及新到的材料'][0]['原话摘录'] == '合并转写'
    assert '言2' not in str(final.environment_scene)
    assert '转写待重新对齐' not in str(first.environment_scene)

def test_pre_rename_envelope_preserves_observations_and_source_record():
    visual = {'已整理的环境': '窗边有两人', '最新采样时间': '2026-12-01 09:00'}
    original = {'版本': 4, '视觉场与新图': visual}
    who = SpeakerEvidence('typed', 'selected', '小林', 'recognized', 'user_selected')
    envelope = replace(typed_envelope('session', '你好', who), environment_scene=original)
    assert envelope.environment_inputs() == {'版本': 4}
    expected = {'慢看结果': '窗边有两人', '最新采样时间': '2026-12-01 09:00'}
    assert envelope.environment_scene['视觉观察与新采样'] == expected
    assert subject_scene(original)['视觉观察文字'] == expected
    assert original == {'版本': 4, '视觉场与新图': {'已整理的环境': '窗边有两人', '最新采样时间': '2026-12-01 09:00'}}


def test_dedup_envelope_scene_drops_redundant_history_but_preserves_updates_and_additions():
    from jshi.core.environment_scene import dedup_envelope_scene
    from jshi.voice.jev_material import entry_text

    scene = {
        '版本': 3,
        '此前现场发言': [
            {'条目': '言1', '原话摘录': '你好呀', '归属更新': {'人物': 'lux', '来源': '分数确认'}},
            {'条目': '言2', '原话摘录': '我叫小林', '归属更新': {'人物': '小林', '来源': '人工标注'}},
        ],
        '本批输入及新到的材料': [{'条目': '言3', '本批序号': 1}],
    }
    deduped = dedup_envelope_scene(scene, has_environment_field=True)
    assert len(deduped['此前现场发言']) == 1
    assert deduped['此前现场发言'][0]['条目'] == '言2'
    assert deduped['本批输入及新到的材料'] == [{'条目': '言3', '本批序号': 1}]

    history_only = {'版本': 1, '此前现场发言': [{'条目': '言1', '原话摘录': '你好呀'}]}
    assert dedup_envelope_scene(history_only, has_environment_field=True) == {}
    assert dedup_envelope_scene(history_only, has_environment_field=False, scene_texts=('你：你好呀',)) == {}
    assert dedup_envelope_scene(history_only, has_environment_field=False, scene_texts=('无关对话',)) == history_only

    snapshot = {
        'lines': [{'i': 1, 'evidence_ref': 'I1', 'text': '喂'}],
        'scene': '你：你好呀',
        'state': {'state': 'idle', 'names': ['匠石']},
        'events': [],
        'environment': {},
        'environment_scene': history_only,
        'visual_field': {
            '最新采样时间': '2026-12-13 20:00:31 +08:00',
            '最新人物轨迹': [{'轨迹': 'T1', '在场': '现在在场'}],
            '较早采样的快看结果': '旧快看描述',
            '慢看结果': '148秒前长慢看全文不应该再重复贴入快思考',
            '场内代表图': [{'图': '场图1'}],
        },
        'acquaintance': {},
        'evidence': [],
        'media': [],
        'task_context': [],
        'scope': {},
    }
    rendered = entry_text(snapshot, has_environment_field=True)
    assert '本轮信封现场材料' not in rendered
    assert '最新采样时间' in rendered and '最新人物轨迹' in rendered
    assert '慢看结果' not in rendered and '较早采样的快看结果' not in rendered and '场内代表图' not in rendered
