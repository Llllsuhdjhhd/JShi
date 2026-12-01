import asyncio
from types import SimpleNamespace
import pytest

from jshi.app.voice import VoiceConversation
from jshi.recognition import CarrierEntry, ObjectProfile
from jshi.recognition.acquaintance import AcquaintanceStore, acquaintance_store
from jshi.voice.identity import VoiceIdentities
from jshi.voice.jev import BatchItem, VoiceJEV
from jshi.voice.personal_store import OTHER_VOICE, PersonalStore
from jshi.voice.volc import Transcript
from tests.test_voice import FakeCloud, process


@pytest.mark.parametrize(('cluster', 'track', 'tentative'), [
    ('household', 'different-track', False), ('', 'first-track', False), ('pending-1', 'other-track', True)])
def test_reused_track_proposes_the_known_person_without_replaying_the_old_measurement(process, cluster, track, tentative):
    ids = VoiceIdentities(process.profiles, 'stone', 'session', process.repository)
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:known'))
    first = ids.resolve('first-track', cluster_id=cluster, voiceprint_id='known', confidence=.91)
    assert first.status == 'recognized' and first.method == 'voiceprint_match'
    later = ids.resolve(track, cluster_id=cluster, tentative=tentative)
    assert later.object_id == 'lux-id' and later.label == first.label
    assert later.status == 'unknown' and later.method == 'voice_continuity'
    assert later.confidence is None and not later.voiceprint_id

    ids.introduce(track, '小周', input_id='later', original_text='我叫小周', speaker=later)
    uncertain = ids.acquaintance.name_claim('stone', 'session', 'later')
    assert uncertain['certainty'] == 'possible' and uncertain['person'] == 'lux-id'
    assert not ids.acquaintance.context('stone', 'lux-id')['reported_name']
    again = ids.resolve(track, cluster_id=cluster, voiceprint_id='known', confidence=.95)
    assert again.method == 'voiceprint_match' and again.confidence == .95


def test_fast_review_requires_current_evidence_to_confirm_continuity():
    row = {'n': 1, 'who': 'P1', 'text': '我接着说。', 'basis': 'voice_continuity',
           'voice_evidence': {'pick': 'P1', 'strength': 'weak', 'basis': '临时声音连续性'},
           'candidates': [{'who': 'P1', 'source': 'recent_speaker'}]}
    answer = {'i': 1, 'person': 'P1', 'certainty': 'confirmed', 'why': '延续方才的交往'}
    gate = VoiceJEV(None)
    assert gate._from_current([answer], [row], '').items[0].speaker_level == '可能'
    row['speaker_evidence'] = ['同期可见已认出的同一人开口接上了之前对他的提问']
    answer['independent_basis'] = 1
    assert gate._from_current([answer], [row], '').items[0].speaker_level == '确定'


def test_person_link_and_audit_are_committed_together(tmp_path):
    store = AcquaintanceStore(tmp_path / 'subject.db')
    with pytest.raises(ValueError, match='每条旧句'):
        store.link('stone', 'visitor', 'known', ['one'], basis='verified_voice')
    with pytest.raises(TypeError):
        store.link('stone', 'visitor', 'known', ['one'], basis='manual_selection',
                   link_id='link', modules=('memory',), facts={'invalid': object()})
    assert not store.links('stone', active_only=False)
    assert not store.jobs('link')


@pytest.mark.parametrize('classifier_loaded', [False, True])
def test_later_verified_voice_only_projects_independently_corroborated_lines(process, classifier_loaded):
    async def run():
        process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'volc:verified'))
        process.profiles.create(ObjectProfile('yuan', '小袁', status='confirmed'))
        c = VoiceConversation(process, 'stone', FakeCloud(), lambda m: asyncio.sleep(0))
        store = acquaintance_store(process)

        async def speak(iid, text, start, **kw):
            await c.accept(Transcript(text, 'A', start, start+1000, True, input_id=iid,
                                      speaker_cluster_id='one-cluster', **kw))
            await asyncio.wait_for(c.queue.join(), 5)
            await asyncio.wait_for(c.turn_queue.join(), 5)

        try:
            await speak('old', '书放在柜子里了。', 0)
            await speak('other', '钥匙是我放的。', 2000)
            await speak('supported', '我把杯子放在桌上了。', 4000)
            await speak('aligned', '我刚才拿的是闹钟。', 6000)
            await speak('labelled', '旁边还有一盏灯。', 8000)
            await speak('negative', '门外还有声音。', 10000)
            await speak('bound', '我把纸拿走了。', 12000)
            anonymous = c.source_speakers['old'].object_id
            assert c.source_speakers['other'].object_id == anonymous == c.source_speakers['supported'].object_id
            previous = {u.input_id: u for u in c.scene}
            candidates = [{'object_id': 'lux-id', 'score': .46, 'source': 'voiceprint'}]
            c.candidate_cache['other'] = candidates
            c.candidate_cache['supported'] = candidates
            # Even a high old acoustic score can have been overturned by contemporaneous observations.
            c._apply_attribution((previous['other'],), (BatchItem(1,
                speaker_pick=c.assign_code('yuan', '小袁'), speaker_level='确定', evidence_relation='score_override',
                speaker_reason='同时画面和问答表明这句话是小袁说的', attribution_basis='本句发声者的动作',
                identity_only=True),))
            c._apply_attribution((previous['supported'],), ())
            for iid in ('labelled', 'negative', 'bound'):
                c.candidate_cache[iid] = candidates
                c._apply_attribution((previous[iid],), ())
                assert c.annotations[iid].object_id == 'lux-id'
            c._apply_attribution((previous['aligned'],), (BatchItem(1,
                speaker_pick=c.assign_code('lux-id', 'lux'), speaker_level='确定', evidence_relation='scene_attribution',
                speaker_reason='接上了刚才对这位说话人的提问', attribution_basis='I1 同期视觉与发言',
                identity_only=True),))
            c.candidate_cache['aligned'] = candidates
            revised = c.annotations['other']
            supported = c.annotations['supported']
            assert revised.object_id == 'yuan' and revised.method == 'context_score_override'
            assert supported.object_id == 'lux-id' and supported.method == 'score_confirmation'
            sample_root = PersonalStore.subject_root(process.repository.path.parent, 'stone')
            bank = PersonalStore(sample_root.parent / 'custom' if classifier_loaded else sample_root)
            if classifier_loaded:
                c.personal_speakers = SimpleNamespace(store=bank)
            sample = bank.save(bytes(8000), 'yuan', c.session_id, 'labelled', source='manual')
            negative = bank.save(bytes(8000), OTHER_VOICE, c.session_id, 'negative', source='manual')
            bank.save(bytes(8000), 'lux-id', c.session_id, 'supported', source='manual')
            c.unknown_inputs.bind(('bound',), 'yuan')
            prior_revision = bank.revision()
            await speak('new', '我现在把书拿过来。', 14000, voiceprint_id='verified', confidence=.93)
            assert c.source_speakers['new'].object_id == 'lux-id'
            link, = store.links('stone')
            assert set(link['inputs']) == {'supported', 'aligned'} and link['basis'] == 'verified_voice'
            persisted = AcquaintanceStore(store.path).facts(link['id'])['verified_voice_evidence']
            assert persisted['version'] == 1
            assert persisted['trigger'] == {'input_id': 'new', 'target_person': 'lux-id',
                                            'method': 'voiceprint_match', 'confidence': .93}
            assert set(persisted['utterances']) == {'supported', 'aligned'}
            proof = persisted['utterances']['supported']
            assert proof['input_id'] == 'supported' and proof['original_text'] == '我把杯子放在桌上了。'
            assert proof['source_person'] == anonymous and proof['target_person'] == 'lux-id'
            assert proof['attribution_method'] == 'score_confirmation'
            assert proof['confirmation_rule'] == 'voice_gt_030'
            assert proof['voice_candidates'][0]['object_id'] == 'lux-id'
            assert proof['voice_candidates'][0]['score'] == .46 and not proof['classifier_candidates']
            aligned = persisted['utterances']['aligned']
            assert aligned['attribution_method'] == 'jev_attribution'
            assert aligned['judgment'] == {
                'person': 'lux-id', 'certainty': '确定', 'relation': 'scene_attribution',
                'reason': '接上了刚才对这位说话人的提问', 'independent_basis': 'I1 同期视觉与发言'}
            jobs = {j['module']: j['status'] for j in store.jobs(link['id'])}
            assert jobs['memory'] == jobs['experience'] == jobs['spoken_names'] == 'done'
            assert not {'scene', 'main_scene', 'samples', 'voiceprints'}.intersection(jobs)
            assert bank.sample(sample)['object_id'] == 'yuan' and bank.sample(sample)['source'] == 'manual'
            assert bank.sample(negative)['object_id'] == OTHER_VOICE
            assert c.unknown_inputs.read('bound')['manual_object_id'] == 'yuan'
            assert all(c.unknown_inputs.read(iid)['manual_object_id'] is None for iid in ('labelled', 'negative'))
            assert bank.revision() == prior_revision
            assert process.unknown_inputs.for_person('lux-id')[0]['binding_source'] == 'verified_voice'
            assert c.annotations['other'] == revised and c.annotations['supported'] == supported
            assert store.project('stone', anonymous, ['old', 'supported']) == anonymous
            assert store.project('stone', anonymous, ['supported']) == 'lux-id'
            c.revoke_person_link(link['id'])
            assert bank.revision() == prior_revision
            assert store.project('stone', anonymous, ['supported']) == anonymous
            assert c.annotations['supported'] == supported
            assert c.link_selected_inputs(['supported'], 'lux-id', basis='verified_voice') == []
            assert c.link_selected_inputs(['labelled'], 'lux-id', basis='manual_annotation')
            assert bank.sample(sample)['object_id'] == 'lux-id'
        finally:
            await c.close()

    asyncio.run(run())
