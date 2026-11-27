import asyncio
from time import time

import pytest

from jshi.app.voice import VoiceConversation
from jshi.core.envelope import InputEnvelope, SceneUtterance, SpeakerEvidence
from jshi.models import ModelResponse
from jshi.recognition.photos import PersonPhotos
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.faces import LocalFaces
from jshi.voice.jev import BatchDecision, BatchItem, VoiceJEV
from tests.test_vision import image
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize('case', ['confirmed','two_faces','other_voice','weak_voice','not_played','overlap','denial'])
def test_spoken_face_confirmation_and_next_encounter(process,tmp_path,case):
    cfg = VisionConfig(face_enabled=True)
    store = VisionStore(tmp_path/'vision', cfg)
    store.set_capture('stone','visit')
    vis = process.vision = VisionService(store,cfg)
    picture = image('blue')
    count = 1

    def extract(data):
        return [{'box':[.1+i*.5,.1,.3+i*.5,.6], 'feature':([1.,0.] if i==0 else [0.,1.]), 'image':picture}
                for i in range(count)]

    vis.faces.extractor = extract

    def capture(at):
        f = store.add_frame('stone',picture,at,'camera',capture_id='visit')
        result = vis.faces.analyze(picture, subject='stone', frame=f, observed_at=at)
        store.add_evidence('stone',f,[dict(module='face',status='completed',observed_at=at,frame=f,result=result)])
        return f

    class Gate(VoiceJEV):
        def decide_batch(self,*args,**kwargs):
            return BatchDecision('ignore','记录确认',(BatchItem(1,'yes',speaker_pick='unknown'),),'',True)

    class Model:
        def generate(self,request):
            return ModelResponse(text='{"route":"speak","expression":"听声音很像你，是lux吗？","pending":""}',model='test')

    async def scenario():
        nonlocal count
        async def send(event): pass
        c = VoiceConversation(process,'stone',FakeCloud(),send,jev=Gate(Model(),fallback_models=[]))
        try:
            at = time()-.1
            original = capture(at)
            snap = store.publish('stone',original,'一个人面向镜头说话。',model='test')
            scope = store._brief_scope('stone',original)
            c.recent_scene_voice = ((scope['field_stream'],scope['start_seq']),at,
                {'原话':'认得我吗？','声音候选':[{'人物':'lux','来源':'voiceprint'}],'重叠声音':False})
            env = InputEnvelope(c.session_id,'initiative',(),SpeakerEvidence('environment'),visual_snapshot_id=snap['id'])
            await c._respond(env,c.epoch)
            assert c.face_question.frame == original
            if case != 'not_played':
                reply = c.delivery.current
                for phase in ('started','completed'):
                    await c.acknowledge(dict(reply_id=reply.reply_id,segment=0,phase=phase))
                assert c.face_question.played
            count = 2 if case=='two_faces' else 1
            start = time()
            capture(start)
            speaker = SpeakerEvidence('visitor')
            utterance = SceneUtterance('不是我' if case=='denial' else '是我，Lux',speaker,0,500,input_id='answer',
                recorded_start_at_ms=start*1000, recorded_end_at_ms=time()*1000,received_at_ms=time()*1000,
                overlap=case=='overlap')
            c.candidate_cache['answer']=[dict(object_id='other-id' if case=='other_voice' else 'lux-id',
                                               label='visitor' if case=='other_voice' else 'lux',source='voiceprint',
                                               score=.1 if case=='weak_voice' else .8)]
            _,record,items=await c._judge((utterance,),speaker,case=='overlap')
            updated=c._apply_attribution((utterance,),items)
            await c._publish_attribution(updated,items,record)
            with vis.faces.references.lock, store.db() as db:
                db.execute('attach database ? as refs',(str(vis.faces.references.path),))
                rows = db.execute('select frame,basis from refs.face_labels').fetchall()
                assert [tuple(r) for r in rows] == ([(original,'spoken_identity_confirmation')] if case=='confirmed' else [])
        finally:
            await c.close()

    try:
        asyncio.run(scenario())
    finally:
        vis.close()
    count=1
    next_visit=LocalFaces(tmp_path,cfg,extractor=extract)
    recognized=next_visit.analyze(picture,subject='stone')['faces'][0]
    assert recognized['object_id']==('lux-id' if case=='confirmed' else '')
    assert bool(PersonPhotos(tmp_path).get('stone','lux-id')) == (case=='confirmed')
