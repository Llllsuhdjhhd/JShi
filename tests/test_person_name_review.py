from dataclasses import replace
from types import SimpleNamespace

from jshi.core.envelope import SpeakerEvidence
from jshi.longtermexperience.port import PersonExperience
from jshi.memory.port import RecalledFragment
from jshi.recognition import ObjectProfile
from jshi.recognition.name_review import claim_review_material, previous_asr_spellings
from jshi.voice.identity import VoiceIdentities
from tests.test_voice import process


def test_unavailable_review_store_keeps_a_confirmed_profile_under_its_current_name(process):
    ids = VoiceIdentities(process.profiles, 'stone', 'visit')
    known = process.profiles.get('lux-id')
    assert ids.review_name(known, '小何', 'spoken')
    assert not ids.review_name(known, 'lux', 'same-name')


def test_self_report_cannot_rename_familiar_person_or_be_promoted_by_repeating_the_attribution(process, monkeypatch):
    ids = VoiceIdentities.for_process(process, 'stone', 'together')
    state = ids.acquaintance
    state.record_name_claim('stone', 'old', 'signed', '陆信', '我的名字是陆信', 'operator_written_confirmation',
                            person='lux-id', certainty='confirmed')
    process.profiles.create(ObjectProfile('other', '陆广', status='confirmed'))
    read = []
    def experience(subject, query, *, object_ids, budget_chars):
        read.append(object_ids)
        return [PersonExperience('lux-id', '曾与我一同布置房间。', 'brief', ('visit',))]
    process.long_term_experience = SimpleNamespace(recall_experience=experience)
    monkeypatch.setattr(process.memory, 'portrait', lambda s, p: {'subject_id': s, 'object_id': p,
                                                                  'visible_summary': '已登记的描述肖像。'})
    def memories(subject, query, *, object_id, limit):
        assert object_id == 'lux-id'
        return [RecalledFragment('visit', 'conversation', '以前一起谈过布置。', object_id=object_id),
                RecalledFragment('other-event', 'conversation', '别人的记忆。', object_id='other'),
                RecalledFragment('current', 'conversation', '我是陆广', object_id=object_id, source_utterance_ids=('u',))]
    monkeypatch.setattr(process.memory, 'recall', memories)
    speaker = SpeakerEvidence('s', 'lux-id', 'lux', 'recognized', 'voiceprint_match')
    old = process.profiles.get('lux-id')
    repeated, note = ids.introduce('s', '陆广', input_id='u', original_text='我就是陆广。', speaker=speaker)
    assert repeated == speaker and '冲突' in note
    ids.attribute_name_claim('u', replace(speaker, method='score_confirmation'))
    assert state.name_claim('stone', 'together', 'u')['certainty'] == 'possible'
    assert process.profiles.get('lux-id') == old
    report, = claim_review_material(ids, 'u', ['lux-id'])
    assert report['相处经验'] == '曾与我一同布置房间。' and report['旧事'] == '以前一起谈过布置。'
    assert report['原档称呼'] == '陆信' and report['已有肖像'] == '已登记的描述肖像。'
    current = process.situation.current('stone', 'together')
    questions = process.situation_questions.read('stone', current['process_id'])['context']
    assert len(questions) == 1 and '陆广' in questions['Q1']['疑问']
    assert report['面孔登记'] == '原档尚无已关联面孔'
    assert read == [('lux-id',)]  # Same-utterance retries reuse the scoped receipt.
    # An independent correction naming the real speaker can still move this one claim.
    ids.attribute_name_claim('u', replace(speaker, object_id='other', label='陆广', method='manual_annotation'))
    assert state.name_claim('stone', 'together', 'u')['person'] == 'other'
    assert state.context('stone','lux-id')['reported_name'] == '陆信'


def test_named_guest_with_person_experience_is_not_renamed_by_asr(process, monkeypatch):
    ids = VoiceIdentities.for_process(process, 'stone', 'today')
    oid = 'guest'
    process.profiles.create(ObjectProfile(oid, '小宁', source='voice_anonymous'))
    monkeypatch.setattr(process.memory, 'recall', lambda *args, **kw: [
        RecalledFragment('old-source', 'memory', '上次小宁和我聊起海边。', object_id=oid)])
    voice = SpeakerEvidence('s', oid, '小宁', 'recognized', 'personal_classifier')
    who, detail = ids.introduce('s', '小秦', input_id='m', original_text='我叫小秦。', speaker=voice)
    assert who.label == '小宁' and process.profiles.get(oid).label == '小宁'
    assert '冲突' in detail
    # An explicit correction remains possible and preserves the stable person key.
    assert ids.rename(oid, '小秦', '小宁', basis='typed_correction').object_id == oid
    assert process.profiles.get(oid).label == '小秦'
    audit = [e['payload'] for e in ids.acquaintance.events('stone', oid) if e['kind'] == 'name_change_review']
    assert any(r['explicit'] and r['history']['memories'][0]['event']=='old-source' for r in audit)


def test_previous_asr_forms_are_person_scoped_and_never_bind_anonymous_face_or_create_name(process):
    ids = VoiceIdentities.for_process(process, 'stone', 'today')
    state = ids.acquaintance
    state.record_name_claim('stone', 'old', 'name', '陆信', '信任的信', 'operator_written_confirmation',
                            person='lux-id', certainty='confirmed')
    state.record_name_claim('stone', 'old', 'heard', '录信', '我是录信。', 'explicit_self_introduction',
                            person='lux-id', certainty='confirmed')
    ids.introduce('s', '录信', input_id='u', original_text='我是录信。', speaker=ids.unassigned)
    assert not previous_asr_spellings(ids, 'u', ids.unassigned, [])
    assert not previous_asr_spellings(ids, 'u', ids.unassigned, ['other'])
    # A legacy 'confirmed' claim may have been derived from the ASR name alone.
    assert not previous_asr_spellings(ids, 'u', ids.unassigned, ['lux-id'])
    old = VoiceIdentities.for_process(process, 'stone', 'old')
    old.attribute_name_claim('heard', SpeakerEvidence('s','lux-id','lux','recognized','voiceprint_match',.87,'local:lux-id'))
    prior, = previous_asr_spellings(ids, 'u', ids.unassigned, ['lux-id'])
    assert prior['已核实的写法'] == '陆信' and prior['这次听写'] == '录信'
    assert not state.name_claim('stone','today','u')['person']
    assert not process.profiles.find_by_names('录信')
    assert state.heard_spelling('stone','lux-id','录信',session='old',input_id='heard') == ''


def test_unidentified_voice_cluster_cannot_open_a_second_familiar_name(process):
    ids = VoiceIdentities.for_process(process, 'stone', 'today')
    store = ids.acquaintance
    store.record_name_claim('stone', 'prior', 'written', '陆信', '信任的信', 'operator_written_confirmation',
                            person='lux-id', certainty='confirmed')
    cluster = ids.resolve('t', cluster_id='new')
    before = process.profiles.list()
    speaker, _ = ids.introduce('t', '陆兴', original_text='我叫陆兴。', input_id='name', speaker=cluster)
    assert speaker == cluster and process.profiles.list() == before
    assert not store.name_claim('stone','today','name')['person']
    # Binding just this utterance to an independently matched known speaker resolves the hearing.
    ids.attribute_name_claim('name', SpeakerEvidence('t','lux-id','lux','recognized','voiceprint_match',.9,'local:lux-id'))
    assert store.heard_spelling('stone','lux-id','陆兴',session='future',input_id='next') == '陆信'
    assert not process.profiles.find_by_names('陆兴')
    # A second, independently registered voice can still genuinely have this name.
    from jshi.recognition import CarrierEntry
    second = ids.resolve('v', cluster_id='another')
    process.profiles.add_carrier(second.object_id, CarrierEntry('voiceprint', 'local:other'))
    matched = ids.resolve('v', voiceprint_id='local:other', confidence=.9)
    named, _ = ids.introduce('v', '陆信', original_text='我也叫陆信。', input_id='other', speaker=matched)
    assert named.object_id == second.object_id
    assert {p.object_id for p in process.profiles.find_by_names('陆信')} == {second.object_id, 'lux-id'}


def test_actual_native_identity_request_sees_background_but_reply_preparation_does_not():
    from jshi.decision.service import defaults
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_decision_mode import native_answer
    from tests.test_jev_split_modes import Model

    sent = []
    def bridge(state, **opts):
        sent.append(state['material'])
        return native_answer(opts['questions']), defaults()
    bridge.protocol = 'native-v3'
    bridge.report = lambda *args: None
    row = {'n': 1, 'who': 'P1', 'text': '匠石，我是陆广。', 'candidates': [{'who':'P1'}],
           '人物档案核对': [{'旧事': '旧日布置房间'}], '此前听写': [{'已核实的写法': '陆信'}]}
    result = VoiceJEV(Model([]), mode='decision', fallback_models=[]).decide_batch(
        'stone', [row], [], {'_decision_entry': bridge})
    assert result.judged and len(sent) == 2
    assert '旧日布置房间' in sent[0] and '此前听写' in sent[0]
    assert '旧日布置房间' not in sent[1] and '此前听写' not in sent[1]


def test_person_asr_history_requires_per_utterance_evidence_and_survives_retries(process):
    ids = VoiceIdentities.for_process(process, 'stone', 'before')
    store = ids.acquaintance
    scope = ('stone', 'before')
    store.record_name_claim(*scope, 'signed', '陆信', '信任的信', 'operator_written_confirmation',
                            person='lux-id', certainty='confirmed')
    speaker = SpeakerEvidence('a','lux-id','lux','recognized','jev_attribution')
    ids.introduce('a','录信',input_id='speech',original_text='我叫录信',speaker=speaker)
    def spelling():
        return store.heard_spelling('stone','lux-id','录信',session='new',input_id='later')
    assert not spelling()
    ids.attribute_name_claim('speech', speaker)
    assert not spelling()
    ids.attribute_name_claim('speech', replace(speaker, method='score_confirmation'))
    ids.attribute_name_claim('speech', replace(speaker, method='voiceprint_match'))
    assert not spelling()  # A method label alone does not identify the source evidence.
    ids.attribute_name_claim('speech', speaker, independent_basis='本句采样，已知面孔回应刚问他的问题。')
    assert spelling() == '陆信'
    with store.connect() as db:
        assert db.execute('select method,detail from spoken_name_witnesses where input_id=?',
                          ('speech',)).fetchall() == [('jev_attribution', '本句采样，已知面孔回应刚问他的问题。')]
    store.attribute_name_claim(*scope, 'speech', 'other', 'possible')
    assert not spelling()
    # Replaying capture of the first claim cannot reverse its later correction.
    ids.introduce('a','录信',input_id='speech',original_text='我叫录信',
                  speaker=replace(speaker, method='voiceprint_match', voiceprint_id='local:L'))
    store.attribute_name_claim(*scope, 'speech', 'lux-id', 'confirmed')
    assert not spelling()
    ids.attribute_name_claim('speech', replace(speaker, method='score_confirmation'), independent_basis='voice_gt_030')
    assert spelling() == '陆信'
    store.attribute_name_claim(*scope, 'speech', '', '')
    assert not spelling()


def test_manual_voice_label_and_revoke_control_only_supported_asr_claim(process):
    ids = VoiceIdentities.for_process(process, 'stone', 'visit')
    store = ids.acquaintance
    scope = ('stone', 'visit')
    store.record_name_claim(*scope, 'name', '陆信', '信任的信', 'operator_written_confirmation',
                            person='lux-id', certainty='confirmed')
    store.record_name_claim(*scope, 'said','录信','我叫录信','explicit_self_introduction',
                            person='guest', certainty='possible')
    def spelling():
        return store.heard_spelling('stone','lux-id','录信',session='next',input_id='u')
    link = store.link('stone', 'guest', 'lux-id', ['said'], basis='manual_annotation',
                      facts={'session':'visit'})
    store.link_name_claims(link, *scope, ['said'], 'lux-id', active=True)
    assert spelling() == '陆信'
    store.revoke(link)
    assert not spelling()
    store.link_name_claims(link, *scope, ['said'], 'lux-id', active=False)
    assert not spelling() and store.name_claim(*scope,'said')['person'] == 'guest'
    store.attribute_name_claim(*scope, 'said','lux-id','confirmed')
    assert not spelling()
    store.attribute_name_claim(*scope, 'said','lux-id','possible')
    store.selected_name_witness(*scope, 'said', 'lux-id')
    assert not spelling()
    store.attribute_name_claim(*scope, 'said','lux-id','confirmed')
    assert spelling() == '陆信'
    store.selected_name_witness(*scope, 'said')
    assert not spelling()


def test_retry_and_undo_of_earlier_link_preserve_a_later_speaker_correction(process):
    store = process.acquaintance
    scope = ('stone', 'visit')
    store.record_name_claim(*scope, 'said', '录信', '我是录信', 'name_answer',
                            person='guest', certainty='possible')
    link = store.link('stone', 'guest', 'lux-id', ['said'], basis='manual_annotation', facts={'session':'visit'})
    store.link_name_claims(link, *scope, ['said'], 'lux-id', active=True)
    store.attribute_name_claim(*scope, 'said', 'third', 'confirmed')
    store.selected_name_witness(*scope,'said','third')
    store.link_name_claims(link, *scope, ['said'], 'lux-id', active=True)
    store.revoke(link)
    store.link_name_claims(link, *scope, ['said'], 'lux-id', active=False)
    assert store.name_claim(*scope,'said')['person'] == 'third'
    with store.connect() as db:
        assert db.execute('select person,receipt from spoken_name_witnesses where input_id=?',
                          ('said',)).fetchall() == [('third','selection')]

def test_confirmed_speaker_can_answer_a_played_name_question_without_being_renamed(process):
    ids = VoiceIdentities.for_process(process, 'stone', 'visit')
    who = SpeakerEvidence('mic','lux-id','lux','recognized','voiceprint_match',.9,'known')
    ids.name_question_played('lux-id', '你知道怎么称呼他吗？')
    assert not ids.name_answer(who,'小陈。')
    ids.name_question_played('lux-id', '你是哪位？')
    name = ids.name_answer(who,'小陈。')
    assert name == '小陈'
    ids.introduce('mic',name,basis='name_answer',speaker=who,input_id='answer',original_text='小陈。')
    assert ids.acquaintance.name_claim('stone','visit','answer')['certainty'] == 'possible'
    assert not ids.name_answer(who,'后续话') and process.profiles.get('lux-id').label == 'lux'
