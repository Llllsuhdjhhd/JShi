"""A visible person, a speaker and a person being introduced can all be different."""

import json
from dataclasses import replace

import pytest

from jshi.core.envelope import SceneUtterance, SpeakerEvidence
from jshi.recognition.profile import ObjectProfile, ObjectProfileRepository
from jshi.situation import field_journal as journal
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import PEOPLE
from jshi.situation.field_protocol import KINDS
from jshi.situation.identity_commit import guard
from jshi.situation.store import SituationStore
from jshi.voice.situation import utterance_refs


def engine(tmp_path, ask):
    store = SituationStore(tmp_path / 'test.db')
    repo = ObjectProfileRepository(store.path)
    for name in ('lux', 'luguang'):
        repo.create(ObjectProfile('OBJ-' + name, name, status='confirmed'))
    # Old synchronous journal fixtures explicitly opt into the pre-model reader.
    worker = EnvironmentField(store, ask, None, profile_repo=repo, legacy_places=ask is None)
    worker.close()
    return worker


def inputs(worker):
    with worker.store._transaction() as db:
        return [dict(r) for r in db.execute('select * from field_inputs where done=0 order by id')]


def spoken(i, name, text, status='recognized'):
    speaker = SpeakerEvidence('mic', 'OBJ-' + name, name, status, 'score_confirmation')
    return SceneUtterance(text, speaker, 0, 100, input_id='input-'+str(i), recorded_end_at_ms=i * 1000)


def feedback(worker, *voices):
    refs = utterance_refs(voices)
    worker.feedback('stone', 's', '快思考', 'act', {'field_state': {'version': 1}},
                    {'context': {}}, refs, [
                        {'类型': '现场陈述', '场版本': 1, '新证据': [k], '摘录': r.text}
                        for k, r in refs.items()
                    ])


def test_feedback_keeps_confirmed_speaker_and_shares_request_local_codes(tmp_path):
    received = []

    def ask(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_field'
        assert '逐句核对发言归属' in prompt
        received.append(material)
        return {key: [{'操作': '不写', '依据': [key]}] for key in material['新材料']}

    worker = engine(tmp_path, ask)
    feedback(worker, spoken(1, 'luguang', '2人也不好玩。'), spoken(2, 'lux', '我在看着。'),
             spoken(3, 'luguang', '该你了。'), spoken(4, 'lux', '不确定。', 'provisional'))
    rows = inputs(worker)
    assert rows[0]['text'] == 'luguang说：2人也不好玩。'
    assert json.loads(rows[0]['meta'])['owners'] == {'OBJ-luguang': 'luguang'}
    worker._settle('stone', rows)
    material, = received
    assert 'OBJ-' not in str(material) and 'input-' not in str(material)
    items = material['新材料']
    assert items['E1']['发言归属'] == items['E3']['发言归属'] == {'代号': 'A1', '称呼': 'luguang'}
    assert items['E2']['发言归属'] == {'代号': 'A2', '称呼': 'lux'}
    assert items['E4']['发言归属'] == '待核' and 'lux' not in items['E4']['原描述']


def test_turn_preserves_individual_speakers_and_original_times_only_one_answer(tmp_path):
    worker = engine(tmp_path, None)
    worker.record_dialogue_turn('stone', 's', 'act', 20, speaker_id='OBJ-lux', speaker_label='lux',
                                speaker_status='recognized', user_text='整批转述',
                                utterances=(spoken(1, 'luguang', '2人也不好玩。'),
                                            spoken(2, 'lux', '我没说话。', 'provisional')),
                                reply_text='知道了。')
    first, last = inputs(worker)
    assert [r['captured'] for r in (first, last)] == [1, 2]
    assert json.loads(first['meta'])['evidence'] == ['input-1']
    assert json.loads(last['meta'])['evidence'] == ['input-2']
    assert json.loads(first['meta'])['speaker_object'] == 'OBJ-luguang'
    assert not json.loads(last['meta'])['owners']
    assert first['text'] == 'luguang说：2人也不好玩。'
    assert last['text'] == '对方说：我没说话。；匠石回复：知道了。'


def test_mixed_or_visual_material_cannot_speak_for_a_known_person(tmp_path):
    worker = engine(tmp_path, None)
    mixed = replace(spoken(1, 'lux', '我在这里。'), overlap=True)
    visual = replace(spoken(2, 'lux', '画面里的人抬起手。'),
                     speaker=SpeakerEvidence('environment', method='visual_scene'))
    worker.record_dialogue_turn('stone', 's', 'both', 3, utterances=(mixed, visual))
    worker.record_dialogue_turn('stone', 's', 'scene', 4, user_text=visual.text,
                                utterances=(visual,), reply_text='你好。')
    one, two = inputs(worker)
    assert one['text'] == '对方说：我在这里。' and not json.loads(one['meta'])['owners']
    assert two['text'] == '匠石回复：你好。' and not json.loads(two['meta'])['owners']


def person(owner, **overrides):
    item = {'类别': '人物现况', '目标': '新', '操作': '新增', '对象': owner, '内容': owner,
            '称呼': '', '称呼来源': '无', '介绍人': '', '称呼性质': '无', '关联经过': [],
            '缺口': '', '依据性质': '自述', '实见人体': False, '依据': ['E1'],
            '细项': {'身份': owner, '在场': '可见', '首次所见或入场': '', '位置': '', '活动': '', '去向及依据': ''}}
    return {**item, **overrides}


def seed_visual(worker):
    worker.submit('stone', 's', '慢看', 'image', 10,
                  {PEOPLE: 'lux在镜头前', 'owners': {'OBJ-lux': 'lux'}})
    old, = inputs(worker)
    binding = {'state': '本段对应', 'reason': '已确认', 'visual_owner': 'OBJ-lux',
               'segment': {'start': 10, 'run': 'front', 'track': 1, 'from': 10, 'to': 10}}
    with worker.store._transaction(write=True) as db:
        journal.commit_field(db, 'stone', 's', {'E1': old}, {},
                             {'E1': [person('lux', 实见人体=True, 依据性质='目击', 轨迹对应=binding)]}, 0)


@pytest.mark.parametrize('kind', ['人物现况', '经过'])
def test_confirmed_utterance_cannot_be_attributed_to_someone_else(tmp_path, kind):
    def ask(prompt, *, material, response_schema):
        assert material['新材料']['E1']['发言归属']['称呼'] == 'luguang'
        item = person('lux', 内容='lux说“2人也不好玩”。', 接续前段='无')
        if kind == '人物现况':
            item.update(操作='修正', 目标='F1')
        else:
            item.update(类别=kind, 细项={}, 原话作用='说明或确认', 对方原话='2人也不好玩。')
        return {'E1': [item]}

    worker = engine(tmp_path, ask)
    seed_visual(worker)
    feedback(worker, spoken(11, 'luguang', '2人也不好玩。'))
    rows = inputs(worker)
    with pytest.raises(ValueError, match='发言人'):
        worker._settle('stone', rows)
    assert len(inputs(worker)) == 1
    with worker.store._transaction() as db:
        original, = journal.facts(db, 'stone', 's')
        assert original['text'] == 'lux'


def test_mention_and_introduction_do_not_transfer_another_persons_speech(tmp_path):
    def ask(prompt, *, material, response_schema):
        return {
            'E1': [person('luguang', 目标='新', 内容='lux介绍这位叫陆广', 称呼='陆广',
                          称呼来源='他人介绍', 介绍人='lux')],
            'E2': [person('lux', 类别='经过', 细项={}, 内容='lux说陆广也爱下棋。',
                          原话作用='说明或确认', 对方原话='陆广也爱下棋。')],
        }
    worker = engine(tmp_path, ask)
    feedback(worker, spoken(1, 'lux', '这位就是陆广。'), spoken(2, 'lux', '陆广也爱下棋。'))
    worker._settle('stone', inputs(worker))
    with worker.store._transaction() as db:
        assert {r['owner'] for r in journal.facts(db, 'stone', 's')} == {'lux', 'luguang'}
        claim = dict(db.execute('select * from field_identity_claims').fetchone())
        assert claim['introducer'] == 'lux'
        assert json.loads(claim['evidence'])['speaker_status'] == 'confirmed'
        with pytest.raises(ValueError, match='介绍者'):
            guard(claim, {'决定': '对应已有', '档案': 'R1'}, {'profiles': {'R1': 'OBJ-lux'}})
        assert guard(claim, {'决定': '对应已有', '档案': 'R2'}, {'profiles': {'R2': 'OBJ-luguang'}})


def test_pending_old_marker_recovers_profile_but_generic_owner_is_not_a_speaker(tmp_path):
    def ask(prompt, *, material, response_schema):
        evidence = material['新材料']
        assert evidence['E1']['发言归属'] == {'代号': 'A1', '称呼': 'luguang'}
        assert evidence['E2']['发言归属'] == '待核'
        assert '发言归属' not in evidence['E3']
        assert 'OBJ-' not in str(material)
        return {key: [{'操作': '不写', '依据': [key]}] for key in evidence}

    from jshi.situation.field import EVENTS
    worker = engine(tmp_path, ask)
    for i, label in enumerate(('本句已确认发言人', 'luguang'), 1):
        worker.submit('stone', 's', '交谈陈述', f'old{i}', i,
                      {EVENTS: '自述：2人也不好玩。', 'owners': {'OBJ-luguang': label}})
    worker.record_dialogue_turn('stone', 's', 'alone', 3, speaker_id='OBJ-lux',
                                speaker_status='recognized', speaker_label='lux', reply_text='我在。')
    worker._settle('stone', inputs(worker))
    with worker.store._transaction() as db:
        old, _, reply = [json.loads(r['meta']) for r in db.execute('select meta from field_inputs order by id')]
        assert old['owners'] == {'OBJ-luguang': 'luguang'}
        assert not reply['owners']


def seed_later_guest(worker):
    worker.submit('stone', 's', '慢看', 'recent', 10, {PEOPLE: '灰衣男子在镜头前。'})
    old, = inputs(worker)
    binding = {'state': '待核', 'reason': '人物待核',
               'segment': {'run': 'front', 'track': 29, 'start': 10, 'from': 10, 'to': 10}}
    with worker.store._transaction(write=True) as db:
        journal.commit_field(db, 'stone', 's', {'E1': old}, {},
                             {'E1': [person('灰衣男子', 实见人体=True, 依据性质='目击', 轨迹对应=binding)]}, 0)
        return journal.facts(db, 'stone', 's')[0]


def introduction(**overrides):
    return person('灰衣男子', 操作='刷新', 目标='F1', 称呼='陆广', 称呼来源='他人介绍',
                  介绍人='lux', 内容='lux说灰衣男子叫陆广。', 接续前段='无', **overrides)


@pytest.mark.parametrize('legacy', [True, False])
def test_late_introduction_preserves_only_the_original_statement(tmp_path, legacy):
    def ask(prompt, *, material, response_schema):
        return {'E1': [introduction(依据=['E1', 'E2'])], 'E2': [{'操作': '不写', '依据': ['E2']}]}

    worker = engine(tmp_path, ask)
    old = seed_later_guest(worker)
    if legacy:
        from jshi.situation.field import EVENTS
        worker.submit('stone', 's', '交谈陈述', 'intro', 5,
                      {EVENTS: 'lux说：lux：他就是陆广。；匠石回复：好，那就是陆广。', 'owners': {}})
    else:
        worker.record_dialogue_turn('stone', 's', 'intro', 5, speaker_id='OBJ-lux', speaker_label='lux',
                                    speaker_status='recognized', user_text='他就是陆广。')
    worker.record_dialogue_turn('stone', 's', 'again', 6, speaker_id='OBJ-lux', speaker_label='lux',
                                speaker_status='recognized', user_text='你要记住他。', reply_text='好，陆广。')
    rows = inputs(worker)
    worker._settle('stone', rows)
    with worker.store._transaction() as db:
        assert journal.facts(db, 'stone', 's')[0] == old
        claim, = db.execute('select * from field_identity_claims').fetchall()
        assert (claim['name'], claim['introducer'], claim['status']) == ('陆广', 'lux', 'pending')
        assert json.loads(claim['faces']) == []
        evidence = {'input': rows[0]['id']}
        if not legacy:
            evidence.update(speaker_object='OBJ-lux', speaker_status='recognized')
        assert json.loads(claim['evidence']) == evidence
        assert json.loads(db.execute('select receipt from field_inputs where id=?',
                                     (rows[0]['id'],)).fetchone()[0])[0]['处置'] == '补记当时'


@pytest.mark.parametrize('reason', ['agent', 'withdrawn', 'corrected', 'late_correction', 'declined'])
def test_late_introduction_never_resurrects_unsupported_or_obsolete_claim(tmp_path, reason):
    worker = engine(tmp_path, None)
    old = seed_later_guest(worker)
    text = '记住他。' if reason == 'agent' else '他就是陆广。'
    worker.record_dialogue_turn('stone', 's', 'intro', 5, speaker_id='OBJ-lux', speaker_label='lux',
                                speaker_status='recognized', user_text=text, reply_text='好。；陆广是吧。')
    actions = {'E1': [introduction()]}
    if reason in ('withdrawn', 'corrected', 'late_correction'):
        feedback(worker, spoken(7 if reason == 'late_correction' else 11, 'lux', '我刚刚认错了。'))
        actions['E2'] = [person('灰衣男子', 目标='F1', 操作='撤回' if reason == 'withdrawn' else '修正',
                                依据=['E2'], 依据性质='转述')]
    batch = {f'E{i}': r for i, r in enumerate(inputs(worker), 1)}
    with worker.store._transaction(write=True) as db:
        if reason == 'declined':
            journal._remember_identity_claim(db, 'stone', 's', old['id'], introduction(), [batch['E1']])
            db.execute("update field_identity_claims set status='declined'")
        journal.commit_field(db, 'stone', 's', batch, {'F1': old}, actions, 1)
        assert not db.execute("select 1 from field_identity_claims where status='pending'").fetchone()


def test_unconfirmed_new_track_does_not_get_fused_back_into_only_visible_person(tmp_path):
    def ask(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_visual_facts'
        result = {k: [] for k in KINDS}
        result['人物现况'] = [{
            '处置': '补充 F1', '引文': 'E1.1', '对象': '戴眼镜男孩', '指人原词': '戴眼镜男孩',
            '内容': '戴眼镜男孩位于深灰羽绒马甲男子右侧。', '性质': '目击', '缺口': '',
            '关联经过': [], '补充引文': [], '在场': '可见', '身份': '待核', '位置': '右侧',
            '活动': '侧对镜头', '首次所见或入场': '', '去向及依据': '', '接续前段': '无',
            '对应轨迹段': 'S1', '对应状态': '待核', '对应依据': '另一条未确认轨迹。',
        }]
        return result

    worker = engine(tmp_path, ask)
    seed_visual(worker)
    worker.trajectory_reader = lambda *args: {
        'text': 'T29 右侧', 'evidence': ['frame'], 'segments': [
            {'run': 'front', 'track': 29, 'start': 20, 'from': 20, 'to': 20, 'points': [[65, 52]],
             'conflict': False, 'confirmed_owner': None},
        ]
    }
    worker.submit('stone', 's', '慢看', 'frame', 20,
                  {PEOPLE: '戴眼镜男孩位于深灰羽绒马甲男子右侧。', 'observed_since': 20})
    worker._settle('stone', inputs(worker))
    with worker.store._transaction() as db:
        cards = {r['owner']: r for r in journal.facts(db, 'stone', 's')}
        assert len(cards) == 2
        assert cards['lux']['text'] == 'lux'
        assert json.loads(cards['戴眼镜男孩']['track_binding'])['state'] == '待核'
