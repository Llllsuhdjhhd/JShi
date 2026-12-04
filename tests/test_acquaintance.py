from jshi.recognition.acquaintance import AcquaintanceStore
import pytest


def test_encounters_names_and_questions_survive_restart_without_inventing_facts(tmp_path):
    p=tmp_path/'people.db'
    a=AcquaintanceStore(p)
    a.record('s','visit1','a','encounter',{'session':'one','text':'你好'})
    a.record('s','visit1','a','encounter',{'session':'one','text':'重复'})
    a.record('s','q','a','name_question_played',{'text':'怎么称呼？'})
    a.record('s','n','a','reported_name',{'name':'小陈'})
    a.record('s','visit2','a','encounter',{'session':'two'})
    b=AcquaintanceStore(p)
    assert len(b.events('s','a'))==4
    assert b.context('s','a')['reported_name']=='小陈'
    assert b.context('s','a')['name_asked']
    assert b.context('s','a')['recorded_encounters']==2
    assert not b.context('s','b')['name_asked']
    assert not b.events('other','a')


def test_links_are_scoped_idempotent_retryable_and_revocable(tmp_path):
    a=AcquaintanceStore(tmp_path/'people.db')
    with pytest.raises(ValueError):
        a.link('s','anon','lux',['i1'],basis='self_report')
    k=a.link('s','anon','lux',['i1'],basis='manual_annotation',modules=['memory'],link_id='k')
    assert a.link('s','anon','lux',['i1'],basis='manual_annotation',modules=['memory'],link_id='k')==k
    assert a.resolve('s','anon','i1')=='lux'
    assert a.resolve('s','anon','i2')=='anon'
    assert a.resolve('other','anon','i1')=='anon'
    def fail(row): raise RuntimeError('retry')
    a.apply(k,{'memory':fail})
    calls=[]
    a.apply(k,{'memory':lambda row:calls.append(row['active'])})
    a.apply(k,{'memory':lambda row:calls.append(row['active'])})
    assert calls==[1]
    a.revoke(k)
    assert a.resolve('s','anon','i1')=='anon'
    a.apply(k,{'memory':lambda row:calls.append(row['active'])})
    assert calls==[1,0]


def test_dialogue_projection_preserves_source_and_can_be_revoked(tmp_path):
    from jshi.voice.dialogue import VoiceDialogue
    d=VoiceDialogue(tmp_path/'dialogue.json')
    d.input('s','i1','你好','临时人物A',actor_id='a')
    d.input('s','i2','旁人说的','临时人物A',actor_id='a')
    d.link_inputs('s',['i1'],'lux','lux',link_id='one')
    assert d.recent('s')[0]['who']=='lux'
    assert d.recent('s')[1]['who']=='临时人物A'
    assert d.state['inputs'][0]['who']=='临时人物A'
    d.link_inputs('s',['i1'],'lux','lux',link_id='one',active=False)
    assert d.recent('s')[0]['who']=='临时人物A'


def test_self_report_persists_without_merging_same_name(process):
    from jshi.voice.identity import VoiceIdentities
    from tests.test_voice import process as unused
    ids=VoiceIdentities(process.profiles,'stone','one',process.repository)
    old=ids.resolve('a',cluster_id='voice-a')
    named,_=ids.introduce('a','lux',cluster_id='voice-a')
    assert named.object_id==old.object_id and named.object_id!='lux-id'
    again=VoiceIdentities(process.profiles,'stone','two',process.repository)
    assert again.acquaintance.context('stone',old.object_id)['reported_name']=='lux'
    assert process.profiles.get(old.object_id).label == 'lux'


from tests.test_voice import process


def test_spoken_name_keeps_voice_and_memories_across_restart(process):
    from jshi.voice.identity import VoiceIdentities
    from jshi.recognition import CarrierEntry
    from jshi.core.person_names import known_names
    ids = VoiceIdentities(process.profiles, 'stone', 'first', process.repository)
    old = ids.resolve('a', cluster_id='a')
    process.profiles.add_carrier(old.object_id, CarrierEntry('voiceprint', 'local:test:ning'))
    ids.name_question_played(old.object_id, '我该怎么称呼你？')
    name = ids.name_answer(old, '小宁就好。')
    assert name == '小宁'
    named, _ = ids.introduce('a', name, basis='name_answer', cluster_id='a')
    restarted = VoiceIdentities(process.profiles, 'stone', 'second', process.repository)
    matched = restarted.resolve('b', voiceprint_id='local:test:ning', confidence=.91)
    assert matched.object_id == named.object_id == old.object_id
    assert matched.label == '小宁' and matched.method == 'voiceprint_match'
    assert matched.confidence == .91
    assert known_names({'P1': old.object_id}, process.profiles) == {'P1': '小宁'}
    event = restarted.acquaintance.events('stone', old.object_id)[-1]
    assert event['payload']['status'] == 'self_reported'
    corrected, _ = restarted.introduce('b', '小林', speaker=matched)
    assert corrected.object_id == old.object_id
    assert restarted.resolve('c', voiceprint_id='local:test:ning').label == '小林'


def test_same_named_voices_remain_separate_and_duplicates_are_recorded(process):
    from jshi.voice.identity import VoiceIdentities
    from jshi.recognition import CarrierEntry
    from jshi.core.person_names import known_names
    ids = VoiceIdentities(process.profiles, 'stone', 'names', process.repository)
    people = []
    for key in ('a', 'b', 'c'):
        old = ids.resolve(key, cluster_id=key)
        process.profiles.add_carrier(old.object_id, CarrierEntry('voiceprint', 'local:test:'+key))
        named, _ = ids.introduce(key, '小明', cluster_id=key)
        people.append(named.object_id)
    assert len(set(people)) == 3
    assert known_names(dict(zip(('P1','P2','P3'), people)), process.profiles) == {}
    for key, oid in zip(('a','b','c'), people):
        assert ids.resolve('new-'+key, voiceprint_id='local:test:'+key).object_id == oid
    record = ids.acquaintance.events('stone', people[-1])[-1]
    assert set(record['payload']['same_name_people']) == set(people[:2])


def test_name_declaration_in_natural_speech():
    from jshi.voice.jev import explicit_name
    assert explicit_name('哈喽哈喽，我是陆信，我们又见面了。') == '陆信'
    assert explicit_name('我就是陆兴啊。') == '陆兴'
    assert explicit_name('我是陆信啊。') == '陆信'
    for text in ('你之前说“我是陆信”。', '我是陆信吗？', '我就是你的老师', '我是第一次来。'):
        assert not explicit_name(text)


def test_independent_confirmation_supersedes_weak_name_only_while_supported(process):
    state = AcquaintanceStore(process.repository.path)
    state.record_name_claim('stone', 'speech', 'audio', '陆信', '我是陆信啊。', 'explicit_self_introduction',
                            person='lux-id', certainty='possible')
    state.record_name_claim('stone', 'typed', 'written', '陆信', '我叫陆信。', 'text_self_report',
                            person='lux-id', certainty='confirmed')
    assert state.context('stone', 'lux-id')['reported_name'] == '陆信'
    assert 'possible_reported_names' not in state.context('stone', 'lux-id')
    assert not state.possible_names_for('stone', ['lux-id'])
    assert state.name_claim('stone', 'speech', 'audio')['certainty'] == 'possible'
    state.attribute_name_claim('stone', 'typed', 'written', '', '')
    assert state.context('stone', 'lux-id')['reported_name'] == ''
    assert state.possible_names_for('stone', ['lux-id']) == {'lux-id': ['陆信']}


@pytest.mark.parametrize('profile_status,held', [('confirmed', True), ('provisional', False)])
def test_confirmed_self_report_from_weak_track_is_findable_and_revisable(process, profile_status, held):
    from dataclasses import replace
    from jshi.voice.identity import VoiceIdentities
    from jshi.recognition import CarrierEntry, ObjectProfileRepository
    process.profiles.update_status('lux-id', profile_status)
    ids = VoiceIdentities(process.profiles, 'stone', 'one', process.repository)
    weak = replace(ids.resolve('0', cluster_id='local'), method='voice_continuity')
    ids.introduce('0', '陆兴', speaker=weak, input_id='report', original_text='我就是陆兴啊。')
    assert process.profiles.get(weak.object_id).label.startswith('未命名访客')
    process.profiles.add_carrier('lux-id', CarrierEntry('voiceprint', 'local:lux'))
    strong = ids.resolve('another-track', voiceprint_id='local:lux', confidence=.9)
    ids.attribute_name_claim('report', replace(strong, method='score_confirmation'))
    reloaded = ObjectProfileRepository(process.repository.path)
    stored = reloaded.get('lux-id')
    assert stored.label == 'lux'
    assert reloaded.find_by_carrier('voiceprint', 'local:lux') == stored
    ids.introduce('0', '陆兴', speaker=weak, input_id='report', original_text='我就是陆兴啊。')
    if held:
        assert not stored.aliases and not reloaded.find_by_names('陆兴')
        assert ids.acquaintance.name_claim('stone', 'one', 'report')['certainty'] == 'possible'
    else:
        assert stored.aliases == ('陆兴',) and reloaded.find_by_names('陆兴') == (stored,)
        assert ids.acquaintance.context('stone', 'lux-id')['reported_name'] == '陆兴'
    ids.attribute_name_claim('report', ids.unassigned)
    assert not reloaded.find_by_names('陆兴')
    claim = ids.acquaintance.name_claim('stone', 'one', 'report')
    assert claim['name'] == '陆兴' and claim['original_text'] == '我就是陆兴啊。' and not claim['person']


def test_possible_self_report_reaches_next_fast_and_slow_request_without_binding(process):
    import asyncio
    from dataclasses import replace
    from jshi.app.voice import VoiceConversation
    from jshi.core.envelope import SceneUtterance, SpeakerEvidence, InputEnvelope, InputPart
    from jshi.models.prompt import build_user
    from jshi.voice.identity import VoiceIdentities
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import entry, Model
    from tests.test_voice import FakeCloud

    ids = VoiceIdentities(process.profiles, 'stone', 'prior', process.repository)
    unassigned = ids.resolve('0', uncertain=True)
    ids.introduce('0', '陆信啊', input_id='first', original_text='我是陆信啊。', speaker=unassigned)
    # An unrelated self-introduction on the same microphone must retain its own evidence.
    ids.introduce('0', '小宁', input_id='second', original_text='我叫小宁。', speaker=unassigned)
    possible = SpeakerEvidence('0', 'lux-id', 'lux', 'provisional', 'jev_attribution')
    ids.attribute_name_claim('first', possible)
    assert ids.acquaintance.name_claim('stone', 'prior', 'second')['person'] == ''
    assert not process.profiles.find_by_names('陆信') and not process.profiles.get('lux-id').carriers

    async def run():
        async def send(_):
            pass
        model = Model([entry('background','keep')])
        c = VoiceConversation(process, 'stone', FakeCloud(), send,
                              jev=VoiceJEV(model, mode='split', fallback_models=[]))
        try:
            text = '我们接着聊吧。'
            heard = SceneUtterance(text, c.identities.unassigned, 0, 1200, input_id='next')
            c.candidate_cache['next'] = [{'object_id':'lux-id', 'label':'lux', 'source':'voiceprint', 'score':.1}]
            await c._judge((heard,), heard.speaker, False)
            material = model.requests[0].input_text.split('【相识情况】')[1].split('【')[0]
            assert 'possible_reported_names' in material and '陆信' in material and '小宁' not in material
            current = replace(heard, speaker=possible)
            envelope = InputEnvelope(c.session_id, 'microphone', (InputPart('text', text),), possible,
                                     current_utterances=(current,))
            for style in ('wood','smith'):
                process.style_packs.set('stone', style)
                process.experience('stone', text, resolved_speaker=c.identities.candidate(possible),
                                   envelope=envelope, defer_write=True)
                user = build_user(process.cognition.requests[-1])
                assert '此前可能是此人自报的称呼：陆信' in user
        finally:
            await c.close()
    asyncio.run(run())


def test_spelled_name_survives_recurring_asr_variants_and_person_reassignment(process):
    from jshi.recognition import ObjectProfile, ObjectProfileRepository
    from jshi.voice.identity import VoiceIdentities
    from jshi.core.envelope import SpeakerEvidence

    state = AcquaintanceStore(process.repository.path)
    who = 'lux-id'
    process.profiles.update_status(who, 'provisional')
    voice = SpeakerEvidence('a', who, 'lux', 'recognized', 'voiceprint_match')
    ids = VoiceIdentities(process.profiles,'stone','visit',process.repository)
    for iid, name in [('first','陆信'),('second','陆兴')]:
        ids.introduce('a',name,input_id=iid,original_text=f'我叫{name}。',speaker=voice)
    assert state.spelling_options('stone',who)==('陆信','陆兴')
    assert process.profiles.get(who).aliases==('陆信',)
    state.record_name_claim('stone','visit','spelled','陆兴','高兴的兴','spelling_confirmation',person=who,certainty='confirmed')
    for iid, name in [('asr1','录信'),('asr2','陆欣'),('asr3','陆信')]:
        ids.introduce('a',name,input_id=iid,original_text=f'我是{name}。',speaker=voice)
    reopened = ObjectProfileRepository(process.repository.path)
    assert reopened.get(who).aliases==('陆兴',)
    assert not reopened.find_by_names('陆信') and not reopened.find_by_names('录信')
    assert state.context('stone',who)['reported_name']=='陆兴'
    assert 'name_spelling_question' not in state.context('stone',who)
    assert state.name_claim('stone','visit','asr1')['original_text']=='我是录信。'
    process.profiles.create(ObjectProfile('other-flattened-name','陆信',status='confirmed'))
    state.attribute_name_claim('stone','visit','asr1','other-flattened-name','confirmed')
    assert reopened.get(who).aliases==('陆兴',)
    assert tuple(p.object_id for p in reopened.find_by_names('陆信'))==('other-flattened-name',)
    assert not state.spelling_options('stone','other-flattened-name')
    state.attribute_name_claim('stone','visit','spelled','','')
    assert reopened.get(who).aliases==('陆信',)
    assert state.spelling_options('stone',who)[0]=='陆信'


def test_anonymous_voice_keeps_one_spelling_and_explicit_correction_after_reopen(process):
    from jshi.voice.identity import VoiceIdentities
    from jshi.core.envelope import SpeakerEvidence
    ids=VoiceIdentities(process.profiles,'stone','visit',process.repository)
    person=ids.resolve('speaker',cluster_id='group')
    first,_=ids.introduce('speaker','陆信',speaker=person,input_id='one',original_text='我叫陆信。')
    again,_=ids.introduce('speaker','陆兴',speaker=first,input_id='two',original_text='我是陆兴。')
    assert first.object_id==again.object_id and again.label=='陆信'
    state=ids.acquaintance
    assert state.spelling_options('stone',person.object_id)==('陆信','陆兴')
    state.record_name_claim('stone','visit','clarify','陆兴','高兴的兴','spelling_confirmation',
                            person=person.object_id,certainty='confirmed')
    assert not process.profiles.find_by_names('陆信')
    saved,=process.profiles.find_by_names('陆兴')
    assert saved.object_id==person.object_id and saved.label=='陆兴'
    state.attribute_name_claim('stone','visit','clarify','','')
    assert process.profiles.get(person.object_id).label=='陆信'
