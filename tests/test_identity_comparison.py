import asyncio
import json
import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import SceneUtterance,SpeakerEvidence
from jshi.models import ModelResponse
from jshi.recognition import ObjectProfile
from jshi.voice.identity_comparison import compare_identity
from jshi.voice.jev import VoiceJEV
from tests.test_voice import FakeCloud,process


@pytest.mark.parametrize(('text','previous_status','index','score','expected'), [
    ('我就是陆广。', None, None, .09, 'provisional'),
    ('我就是陆广。', None, None, .34, 'recognized'),
    ('我要走了。', 'introduced', 1, .09, 'provisional'),
    ('我就是陆广。', 'recognized', 1, .09, 'recognized'),
    ('我就是陆广。', 'manual', 1, .09, 'recognized'),
    ('我就是陆广。', 'recognized_then_introduced', 1, .09, 'recognized'),
])
def test_name_claim_requires_independent_speaker_evidence(process, text, previous_status, index, score, expected):
    from time import time
    audios = []
    class Judge(VoiceJEV):
        def decide_batch(self, subject, batch, *args, **kwargs):
            audios.extend(batch)
            code = next(c['who'] for c in batch[0]['candidates'] if c['source'] == 'voiceprint')
            model = {'i': 1, 'person': code, 'certainty': 'confirmed', 'why': '我按此前交往接这句话。'}
            if index:
                model['independent_basis'] = index
            return self._from_current([model], batch, '')

    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send, jev=Judge())
        try:
            at = time()*1000
            if previous_status:
                status = 'introduced' if previous_status in {'introduced','manual'} else 'recognized'
                method = {'introduced':'self_introduction','manual':'manual_annotation'}.get(previous_status, 'score_confirmation')
                who = SpeakerEvidence('old', 'lux-id', 'lux', status, method)
                c.scene.append(SceneUtterance('我就是陆广。' if status == 'introduced' else '我在镜头前。', who, 0, 500, input_id='old',
                                               recorded_start_at_ms=at-6500, recorded_end_at_ms=at-6000))
                if previous_status == 'recognized_then_introduced':
                    recent = SpeakerEvidence('latest','lux-id','lux','introduced','self_introduction')
                    c.scene.append(SceneUtterance('我就是陆广。', recent, 0, 500, input_id='later',
                                                   recorded_start_at_ms=at-4500, recorded_end_at_ms=at-4000))
            speaker = SpeakerEvidence('guest')
            now = SceneUtterance(text, speaker, 0, 500, input_id='new',
                                 recorded_start_at_ms=at-500, recorded_end_at_ms=at, received_at_ms=at)
            c.candidate_cache['new'] = [{'object_id':'lux-id', 'label':'lux', 'source':'voiceprint','score':score}]
            _, _, items = await c._judge((now,), speaker, False)
            actual = c._apply_attribution((now,), items)[0].speaker
            assert actual.status == expected
            assert bool(audios[0].get('speaker_evidence')) == (previous_status in {'recognized','manual','recognized_then_introduced'})
            if previous_status == 'introduced':
                assert any(p['source'] == 'recent_speaker' for p in audios[0]['candidates'])
        finally:
            await c.close()
    asyncio.run(run())


def test_current_speaking_face_can_override_the_weak_voice_on_a_name_claim(process):
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            process.profiles.create(ObjectProfile('other-id', '另一位', status='confirmed'))
            c.candidate_cache['line'] = [{'object_id':'other-id', 'label':'另一位', 'source':'voiceprint','score':.09}]
            line = SceneUtterance('我就是陆广。', SpeakerEvidence('guest'), 0, 500, input_id='line')
            row, = c._jev_batch([line])
            face = c.assign_code('lux-id','lux')
            row['candidates'].append({'who': face, 'source': 'visual_presence', 'names':['lux']})
            row['speaker_evidence'] = ['同期观察：刚被问到的人指向自己，面向匠石开口作答。']
            model = {'i':1,'person':face,'certainty':'confirmed','independent_basis':1,'why':'同期动作把回答连到这位已认出的面孔。'}
            items = c.jev._from_current([model], [row], '').items
            speaker = c._apply_attribution((line,), items)[0].speaker
            assert (speaker.object_id, speaker.status) == ('lux-id','recognized')
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('voice,mlp,expected', [
    (.436, 1., 'voice_gt_030'), (.301, 0., 'voice_gt_030'),
    (.3, 0., None), (.201, .951, 'voice_gt_020_mlp_gt_095'),
    (.201, .95, None), (.2, .96, None),
    (.20001, .95001, 'voice_gt_020_mlp_gt_095'),
    (.151, .991, 'voice_gt_015_mlp_gt_099'), (.15, 1., None),
    (.151, .99, None), (.1, 1., None), (float('nan'), 1., None),
])
@pytest.mark.parametrize('source', ['voiceprint', 'repeated_short_audio'])
def test_score_thresholds_only_confirm_independently_measured_original_audio(voice, mlp, expected, source):
    from jshi.voice.identity_comparison import score_confirmation
    result = score_confirmation([{'object_id':'lux','score':voice,'source':source}],
        {'ranking':[{'object_id':'lux','score':mlp,'verified':False,'repeated_short_audio':source == 'repeated_short_audio'}]})
    assert result.get('confirmation', {}).get('rule') == (None if source == 'repeated_short_audio' else expected)


def test_thresholds_do_not_mix_people_or_promote_ambiguous_mixed_audio():
    from jshi.voice.identity_comparison import score_confirmation
    voices = [{'object_id':'a','score':.22}, {'object_id':'b','score':.1}]
    models = {'ranking':[{'object_id':'b','score':1.}]}
    assert not score_confirmation(voices, models)
    voices[0]['score'] = .44
    assert score_confirmation(voices, {})['confirmation']['object_id'] == 'a'
    voices[1]['score'] = .4
    assert score_confirmation(voices, {}) == {'confirmation_conflict':True}
    assert not score_confirmation(voices, {'overlap':True})


def test_short_comparison_stays_visible_without_automatic_confirmation(process):
    from jshi.voice.jev_material import build_snapshot
    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.candidate_cache['clip'] = [{'object_id':'lux-id','label':'lux','score':.436,
                                          'source':'repeated_short_audio'}]
            c.input_records['clip'] = {'personal_classifier':{'ranking':[
                {'object_id':'lux-id','label':'lux','score':1.,'verified':False,'repeated_short_audio':True}]}}
            u = SceneUtterance('哈喽', SpeakerEvidence('A','input:clip','声音归属待定','unknown','unassigned_audio'),
                               0,800,input_id='clip')
            batch = c._jev_batch([u])
            joint = batch[0]['joint_evidence']
            assert 'confirmation' not in joint
            assert joint['voice']['p'] == joint['mlp']['p']
            payload = {'input':{'lines':[{'evidence_ref':'I1','joint_evidence':joint}]}}
            snapshot = build_snapshot(payload, batch, {})
            assert 'confirmation' not in snapshot['evidence'][0]['joint']
        finally: await c.close()
    asyncio.run(run())


def test_comparison_uses_all_models_without_preselecting_voice_top():
    voice=[{'object_id':'lux','label':'陆兴','score':.25,'source':'voiceprint'}]
    model={'ranking':[{'object_id':'lux','label':'陆兴','score':.02,'threshold':.8,'verified':False},
                      {'object_id':'lg','label':'陆广','score':.99,'threshold':.8,'verified':False}]}
    result=compare_identity(voice,model)
    assert result['state']=='conflict' and result['mlp']['object_id']=='lg' and result['mlp_high']
    model['ranking'][0]['score']=.999
    assert not compare_identity(voice,model)['mlp_high']  # both high is ambiguous
    model['ranking'][1]['score']=.01
    result=compare_identity(voice,model)
    assert result['state']=='agreement' and result['mlp_high']
    assert compare_identity([],model)['state']=='mlp_only'
    assert compare_identity([],model)['mlp_priority']
    assert compare_identity(voice,{})=={'state':'unavailable'}


def test_trial_scores_reach_jev_as_separate_evidence_and_allow_semantic_confirmation(process):
    process.profiles.create(ObjectProfile('another-person-long-id','陆广',status='confirmed'))
    class Model:
        def generate(self,request):
            self.request=request
            payload=json.loads(request.input_text);line=payload['input']['lines'][0]
            assert line['joint_evidence']['state']=='agreement' and line['joint_evidence']['mlp_high']
            assert line['voice_ranking']['similarity']==.223
            mlps=[c for c in line['candidates'] if c['source']=='personal_classifier']
            assert len(mlps)==2 and all(c['validation']=='limited' for c in mlps)
            assert all('classification_score' in c and 'similarity' not in c for c in mlps)
            pick=max(mlps,key=lambda r:r['classification_score'])['p']
            return ModelResponse(model='fixture',text=json.dumps({'items':[{'i':1,'person':pick,
                'certainty':'confirmed','why':'声纹与个人分类同向，当前片场和接话关系一致'}],
                'level':3,'recall_memory':False,'main_image':'omit','control':'redirect','route':'main','reply':''},ensure_ascii=False))
    async def run():
        async def send(m):pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            c.input_records['clip']={'personal_classifier':{'status':'uncertain','matched':'','ranking':[
                {'object_id':'lux-id','label':'lux','score':.999,'threshold':.8,'verified':False,'version':'secret-version'},
                {'object_id':'another-person-long-id','label':'陆广','score':.001,'threshold':.8,'verified':False}]}}
            c.candidate_cache['clip']=[{'object_id':'lux-id','label':'lux','score':.223,'source':'voiceprint'}]
            u=SceneUtterance('真的吗',SpeakerEvidence('A','input:clip','声音归属待定','unknown','unassigned_audio'),0,800,input_id='clip')
            model=Model();batch=c._jev_batch([u])
            decision=VoiceJEV(model, mode='legacy').decide_batch('stone',batch,[],{'state':'idle','jev_scene':'lux正在与匠石对话'})
            assert decision.judged and decision.items[0].speaker_level=='确定'
            final=c._apply_attribution([u],decision.items)
            assert final[0].speaker.object_id=='lux-id' and final[0].speaker.status=='recognized'
            assert not c.input_records['clip']['personal_classifier']['matched']
            assert 'another-person-long-id' not in model.request.input_text
            assert 'secret-version' not in model.request.input_text
        finally:await c.close()
    asyncio.run(run())


def test_high_single_mlp_is_display_candidate_but_cannot_override_confirmed_identity():
    from jshi.voice.identity_comparison import identity_display,IdentitySource,IdentityState
    unknown={'object_id':'input:1','label':'声音归属待定','method':'unassigned_audio','status':'unknown'}
    classifier={'ranking':[{'object_id':'qf','label':'qf','score':1.,'threshold':.8,'verified':False},
        {'object_id':'lg','label':'luguang','score':0.,'threshold':.8,'verified':False}]}
    voices=[{'object_id':'lg','label':'luguang','score':.265,'source':'voiceprint'}]
    comparison=compare_identity(voices,classifier)
    assert comparison['state']=='conflict' and comparison['mlp_priority']
    display=identity_display(unknown,comparison)
    assert (display['label'],display['source'],display['state'],display['score'])==('qf','MLP','可能',1.)
    voices[0]['score']=.65
    comparison2=compare_identity(voices,classifier)
    assert comparison2['voice_reliable'] and not comparison2['mlp_priority']
    assert identity_display(unknown,comparison2)['state']=='确定'
    manual={**unknown,'object_id':'lg','label':'luguang','method':'manual_annotation','status':'recognized'}
    assert identity_display(manual,comparison)['source']=='人工'
    jev={**unknown,'object_id':'qf','label':'qf','method':'jev_attribution','status':'recognized'}
    display=identity_display(jev,comparison,certainty='确定',original=unknown)
    assert display['source']=='综合' and display['score'] is None
    for speaker in [unknown,manual,jev]:
        d=identity_display(speaker,comparison)
        assert d['source'] in {s.value for s in IdentitySource}
        assert d['state'] in {s.value for s in IdentityState}


def test_mixed_high_mlp_displays_candidate_without_promoting_confirmation(process):
    async def run():
        async def send(m):pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            unknown=SpeakerEvidence('a','input:mix','声音归属待定','unknown','unassigned_audio')
            c.input_records['mix']={'personal_classifier':{'overlap':True,'matched':'','ranking':[
                {'object_id':'lux-id','label':'lux','score':1.,'threshold':.8,'verified':False},
                {'object_id':'other','label':'other','score':0.,'threshold':.8,'verified':False}]}}
            comparison=c.identity_comparison('mix')
            assert not comparison['mlp_high'] and not comparison['mlp_priority']
            display=c.identity_display('mix',unknown)
            assert (display['label'],display['source'],display['state'],display['score'])==('lux','MLP','可能',1.)
            assert '混合录音' in display['reason']
            assert not c.input_records['mix']['personal_classifier']['matched']
            manual=SpeakerEvidence('a','other','other','recognized','manual_annotation')
            assert c.identity_display('mix',manual)['source']=='人工'
            c.input_records['mix']['personal_classifier']['ranking'][1]['score']=.99
            assert c.identity_display('mix',unknown)['state']=='待定'
        finally:await c.close()
    asyncio.run(run())


def test_candidate_floor_is_092_and_keeps_model_threshold_and_gap():
    model={'ranking':[{'object_id':'a','label':'A','score':.9199,'threshold':.8},
        {'object_id':'b','label':'B','score':0.,'threshold':.8}]}
    assert not compare_identity([],model)['mlp_priority']

    model['ranking'][0]['score']=.92
    assert compare_identity([],model)['mlp_priority']
    model['ranking'][1]['score']=.91
    assert not compare_identity([],model)['mlp_priority']
    model['ranking'][1]['score']=0.
    model['ranking'][0]['threshold']=.95
    assert not compare_identity([],model)['mlp_priority']


def test_stale_model_outputs_are_reference_candidates_not_strong_jev_evidence(process):
    async def run():
        async def send(m):pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            c.input_records['old']={'personal_classifier':{'ranking':[
                {'object_id':'lux-id','label':'lux','score':.999,'threshold':.92,'stale_labels':True,'verified':False}]}}
            unknown=SpeakerEvidence('a','input:old','声音归属待定','unknown','unassigned_audio')
            comparison=c.identity_comparison('old')
            assert not comparison['mlp_high'] and not comparison['mlp_priority']
            display=c.identity_display('old',unknown)
            assert display['label']=='lux' and display['state']=='可能' and '旧版' in display['reason']
        finally:await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('voice,mlp', [(.436, 0.), (.290, 1.), (.16, .999)])
@pytest.mark.parametrize('mode', ['split', 'combined'])
@pytest.mark.parametrize('repeated',[False,True])
def test_original_audio_may_confirm_but_repeated_short_audio_only_identifies_a_candidate(process, voice, mlp, mode, repeated):
    class UnknownModel:
        def generate(self, request):
            answer = {'participation':{'basis':'当前无表达','verdict':'idle'},'interaction':'none', 'items':[{'i':1,'person':'unknown','certainty':'unknown','why':'短句证据不足'}],
                'utterance_complete':'complete','control':'keep','route':'background',
                'process_refs':[],'pending_refs':[],'decision_refs':['I1'],'decision_reason':'外部旁聊'}
            answer['preparation' if mode == 'combined' else 'front'] = None
            return ModelResponse(text=json.dumps(answer,ensure_ascii=False),model='test')
    async def run():
        async def send(message): pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            c.candidate_cache['clip']=[{'object_id':'lux-id','label':'lux','score':voice,'source':'repeated_short_audio' if repeated else 'voiceprint'}]
            c.input_records['clip']={'personal_classifier':{'ranking':[
                {'object_id':'lux-id','label':'lux','score':mlp,'verified':False,'repeated_short_audio':repeated}]}}
            u=SceneUtterance('匠石你好',SpeakerEvidence('A','input:clip','声音归属待定','unknown','unassigned_audio'),0,800,input_id='clip')
            batch=c._jev_batch([u])
            decision=VoiceJEV(UnknownModel(),mode=mode,fallback_models=[]).decide_batch('stone',batch,[],{'state':'idle'})
            assert decision.judged, decision.model_error
            if repeated:
                assert decision.items[0].speaker_level == '不确定'
                final = c._apply_attribution([u], decision.items)[0].speaker
                assert final.status == 'unknown' and final.object_id != 'lux-id'
                assert c.identity_display('clip', final)['state'] != '确定'
                assert c._apply_attribution([u], [])[0].speaker.status == 'unknown'
                return
            assert decision.items[0].speaker_level=='确定'
            assert decision.items[0].speaker_pick==batch[0]['joint_evidence']['confirmation']['p']
            assert decision.interaction=='none'  # Identity never grants participation.
            final=c._apply_attribution([u],decision.items)[0]
            assert final.speaker.object_id=='lux-id' and final.speaker.status=='recognized'
            display=c.identity_display('clip',final.speaker)
            assert display['label']=='lux' and display['state']=='确定'
            # Identity remains deterministic even if model judgment is unavailable.
            assert c._apply_attribution([u],[])[0].speaker.object_id=='lux-id'
        finally: await c.close()
    asyncio.run(run())


def test_explicit_context_counterevidence_can_override_score_confirmation(process):
    async def run():
        async def send(message): pass
        c=VoiceConversation(process,'stone',FakeCloud(),send)
        try:
            c.candidate_cache['clip']=[{'object_id':'lux-id','label':'lux','score':.29,'source':'voiceprint'}]
            c.input_records['clip']={'personal_classifier':{'ranking':[{'object_id':'lux-id','label':'lux','score':1.}]}}
            u=SceneUtterance('你好',SpeakerEvidence('A','input:clip','声音归属待定','unknown','unassigned_audio'),0,800,input_id='clip')
            batch=c._jev_batch([u])
            batch[0]['speaker_evidence'] = ['同期独立观察：电视上的人正在讲话，现场的人没有开口。']
            accepted=VoiceJEV()._from_current([{'i':1,'person':'unknown','certainty':'unknown',
                'why':'同期有效观察显示声音来自电视，不能归给现场lux','score_override':True,'independent_basis':1}],batch,'')
            assert accepted.items[0].evidence_relation=='score_override'
            final=c._apply_attribution([u],accepted.items)[0]
            assert final.speaker.status=='unknown'
            assert c.identity_display('clip',final.speaker)['state']=='待定'
            assert c._apply_attribution([u],[])[0].speaker.status=='unknown'
            later = VoiceJEV()._from_current([{'i':1,'person':'unknown','certainty':'unknown',
                'why':'没有新证据','score_override':True}],batch,'')
            assert later.items[0].evidence_relation != 'score_override'
            assert c._apply_attribution([u],later.items)[0].speaker.status == 'unknown'
        finally:await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('source,expected,certainty', [
    ('visual_presence', 'visitor', 'provisional'),
    ('scene', 'visitor', 'provisional'),
])
def test_grounded_visible_speaker_can_differ_from_short_voice_score(process, source, expected, certainty):
    async def run():
        process.profiles.create(ObjectProfile('visitor', '小禾', status='confirmed'))
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda _: asyncio.sleep(0))
        try:
            c.candidate_cache['clip'] = [
                {'object_id': 'lux-id', 'label': 'lux', 'score': .436, 'source': 'repeated_short_audio'}]
            utterance = SceneUtterance('哈喽', SpeakerEvidence('A', 'unknown', '声音归属待定'),
                                       0, 360, input_id='clip')
            batch = c._jev_batch([utterance])
            other = c.assign_code('visitor', '小禾')
            batch[0]['candidates'].append({'who': other, 'names': ['小禾'], 'source': source})
            decision = VoiceJEV()._from_current([{'i': 1, 'person': other, 'certainty': 'confirmed',
                'why': '小禾面向匠石，嘴形与发音同步，旁边的lux没有开口。'}], batch, '')
            result = c._apply_attribution([utterance], decision.items)[0].speaker
            assert (result.object_id, result.status) == (expected, certainty)
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('acoustic_score', [.15, .32])
@pytest.mark.parametrize('reference,expected', [(1,'确定'), (None,'可能'), (2,'可能'), (3,'可能')])
def test_competing_visible_speaker_requires_grounded_discriminating_evidence(acoustic_score, reference, expected):
    from pathlib import Path
    cases = Path(__file__).resolve().parents[1] / 'doc/提示词/实际例子/P10-27.0-现场理解及原话交接-保存配置复验.json'
    example = json.loads(cases.read_text())['短声纹与受话归属']['最终对照'][0]['模型往返'][0]
    item = json.loads(example['实际返回'])['items'][0]
    user = next(msg['content'] for msg in example['请求'] if msg['role'] == 'user')
    observation = json.loads(user.split('【视觉场与新图】\n')[1].split('\n\n')[0])['已整理的环境']
    others = 'P1'
    scored = {'confirmation': {'p': others, 'rule': 'voice_gt_030'}} if acoustic_score > .3 else {}
    row = {'n': 1, 'text': '哈喽。', 'who': 'unknown', 'voice_evidence': {'strength':'weak'},
           'speaker_evidence': [observation, '此前已归给lux的发言：我来看看。'], '_prior_speaker_refs': {2:others},
           'joint_evidence': scored, 'candidates': [{'who':others,'source':'voiceprint','score':acoustic_score},
                                                     {'who':item['person'],'source':'visual_presence'}]}
    decision = VoiceJEV()._from_current([{**item,'independent_basis':reference}], [row], '')
    result, = decision.items
    assert (result.speaker_pick,result.speaker_level) == (item['person'],expected)
    assert result.attribution_basis == (observation if reference == 1 else '')


def test_only_the_referenced_manual_audio_attribution_can_be_revised(process):
    async def run():
        process.profiles.create(ObjectProfile('visitor','小禾',status='confirmed'))
        c = VoiceConversation(process,'stone',FakeCloud(),lambda _:asyncio.sleep(0))
        try:
            manual = SpeakerEvidence('A','lux-id','lux','recognized','manual_annotation')
            u = SceneUtterance('到我了', manual,0,700,input_id='correct-this-one')
            c.annotations['keep-other'] = manual
            c.source_speakers[u.input_id] = manual
            row=c._jev_batch([u])[0]
            other=c.assign_code('visitor','小禾')
            row['candidates'].append({'who':other,'source':'visual_presence','names':['小禾']})
            row['speaker_evidence']=['同期观察：小禾正开口接话，另一人背向镜头。']
            model={'i':1,'person':other,'certainty':'confirmed','score_override':True,'why':'同期观察与本句话轮都指向小禾。'}
            for ref in (None,2,1):
                result=VoiceJEV()._from_current([{**model,'independent_basis':ref}],[row],'')
                person=c._apply_attribution([u],result.items)[0].speaker
                assert person.object_id == ('visitor' if ref==1 else 'lux-id')
            assert c.source_speakers[u.input_id] == manual == c.annotations['keep-other']
            event, = process.pending_scene.shared_events('stone')
            assert event['input_ids']==[u.input_id] and event['source']=='input_attribution'
        finally:
            await c.close()
    asyncio.run(run())


@pytest.mark.parametrize('mode', ['combined', 'split'])
@pytest.mark.parametrize('media', [True, False])
def test_explicit_media_source_does_not_name_a_local_speaker(process, mode, media):
    from tests.test_jev_split_modes import Model, entry

    async def run():
        async def send(message): pass
        c = VoiceConversation(process, 'stone', FakeCloud(), send)
        try:
            c.candidate_cache['clip'] = [
                {'object_id':'lux-id', 'label':'lux', 'score':.169, 'source':'voiceprint'}]
            c.input_records['clip'] = {'personal_classifier':{'ranking':[
                {'object_id':'lux-id', 'label':'lux', 'score':.99841, 'verified':False}]}}
            speaker = SpeakerEvidence('A', 'input:clip', '声音归属待定', 'unknown', 'unassigned_audio')
            u = SceneUtterance('跨年看电视就要锁定东方卫视', speaker, 0, 800, input_id='clip')
            batch = c._jev_batch([u])
            batch[0]['source'] = 'voice'
            item = dict(i=1, person='unknown', certainty='unknown', why='接续电视节目里的宣传语')
            if media:
                item['media_playback'] = True
            data = entry('background', 'keep', interaction='none', items=[item])
            data['preparation' if mode == 'combined' else 'front'] = None
            model = Model([data])
            gate = VoiceJEV(model, mode=mode, fallback_models=[])
            result = gate.decide_batch('stone', batch, [], {'state': 'idle'})
            assert result.judged and result.route == 'background', result.model_error
            assert '"media_playback"' in model.requests[0].system_extra
            assert len(model.requests) == 1
            final = c._apply_attribution([u], result.items)[0].speaker
            if media:
                assert result.items[0].evidence_relation == 'media_playback'
                assert final.status == 'unknown' and final.object_id != 'lux-id'
                assert c.identity_display('clip', final)['state'] == '待定'
                assert c._apply_attribution([u], [])[0].speaker.status == 'unknown'
            else:
                # A side conversation (or wording alone) cannot veto a score match.
                assert final.status == 'recognized' and final.object_id == 'lux-id'
        finally:
            await c.close()
    asyncio.run(run())


def test_background_media_and_addressed_voice_are_evaluated_separately():
    from tests.test_jev_split_modes import Model, entry
    # Even inconsistent output must not let a source marker swallow an addressed line.
    rows = [dict(n=i, source='voice', who='P1', text=text,
                 joint_evidence={'confirmation': {'p': 'P1', 'rule': 'voice_gt_030'}},
                 voice_evidence={'strength':'clear', 'pick':'P1'})
            for i, text in enumerate(('接下来请看节目。', '匠石，帮我看这里。'), 1)]
    items = [dict(i=i, media_playback=True, person='unknown', certainty='unknown', why='画面有电视')
             for i in (1, 2)]
    data = entry('prepare', 'keep', items=items, process_refs=['I2'], decision_refs=['I2'],
                 preparation={'route':'main', 'level':2})
    gate = VoiceJEV(Model([data]), mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', rows, [], {'state':'idle'})
    assert result.judged and result.process_refs == ('I2',), result.model_error
    assert result.items[0].evidence_relation == 'media_playback'
    assert (result.items[1].speaker_pick, result.items[1].speaker_level) == ('P1', '确定')


@pytest.mark.parametrize('basis', ['manual_annotation', 'self_introduction', 'context_score_override'])
@pytest.mark.parametrize('also_override', [True, False])
def test_media_marker_cannot_revoke_a_bound_speaker(basis, also_override):
    row = dict(n=1, source='voice', who='P1', basis=basis, text='这里是现场直播。',
               speaker_evidence=['电视正在播放节目'],
               joint_evidence={'confirmation': {'p':'P1', 'rule':'voice_gt_030'}})
    item = dict(i=1, person='unknown', certainty='unknown', media_playback=True, why='听起来像录音')
    if also_override:
        item.update(score_override=True, independent_basis=1)
    identity, = VoiceJEV()._from_current([item], [row], '').items
    assert identity.evidence_relation != 'media_playback'
    assert identity.speaker_pick == 'P1'
