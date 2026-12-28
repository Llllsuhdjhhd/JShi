"""Conversation evidence must not let an answer certify its own premise."""
import json
from time import time

import pytest

from jshi.situation import field_experience as experience, field_journal as journal
from jshi.situation.field import EVENTS
from tests.test_environment_field_versions import update
from tests.test_field_speaker_attribution import engine, inputs
from tests.test_visual_queue_pressure import engine as review_engine


def assertion(ref, kind, quote, role, statement='地点已核实'):
    return dict(update(ref, kind, text=statement), 原话作用=role, 对方原话=quote)


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('quote,role', [
    ('', ''), ('你知道这是哪里吗？', '提问或其他'), ('在海边的家', '说明或确认'),
    ('海边的家', '说明或确认'), ('下雨了', '说明或确认')
])
def test_reject_answer_as_observation_even_in_a_late_event(tmp_path, legacy, quote, role):
    question = '你知道这是哪里吗？'
    reply = '在海边的家；下雨了。'
    def ask(prompt, *, material, response_schema):
        assert '提问' in prompt and '对方原话' in prompt
        first, second = material['新材料'].values()
        assert first['共同出处'] == second['共同出处'] == ['话1']
        assert second['原描述'] == question
        assert '海边' not in str(material) and '下雨' not in str(material)
        assert second['发言归属'] == {'代号': 'A1', '称呼': 'lux'}
        return {'E1': [{'操作': '不写', '依据': ['E1']}],
                'E2': [assertion('E2', kind, quote, role) for kind in ('地点识别', '所在与所见', '经过')]}
    worker = engine(tmp_path, ask)
    worker.submit('stone', 's', '交谈陈述', 'heard', 5,
                  {EVENTS: '对方说：' + question, 'evidence':['turn']})
    if legacy:
        worker.submit('stone', 's', '交谈陈述', 'old', 5, {
            EVENTS: 'lux说：' + question + '；匠石回复：' + reply, 'evidence':['turn'],
            'owners': {'OBJ-lux':'lux'}, 'speaker_object':'OBJ-lux', 'speaker_status':'confirmed'})
    else:
        worker.record_dialogue_turn('stone','s','turn',5,speaker_id='OBJ-lux',speaker_label='lux',
                                    speaker_status='recognized',user_text=question,reply_text=reply)
    batch = inputs(worker)
    assert reply in batch[1]['text']  # the original turn is retained for audit
    worker._settle('stone',batch)
    assert not inputs(worker)
    with worker.store._transaction() as db:
        assert not journal.facts(db,'stone','s')
        assert not db.execute('select 1 from field_changes').fetchone()
        rejected = json.loads(db.execute('select receipt from field_inputs where id=?',(batch[1]['id'],)).fetchone()[0])
        assert len(rejected) == 3 and all(a['操作']=='不写' and a.get('原因') for a in rejected)


@pytest.mark.parametrize('role,accepted', [('说明或确认',True), ('纠正或否认',True), ('提问或其他',False)])
def test_model_decides_speech_act_and_program_verifies_source(tmp_path,role,accepted):
    words = '先等一下；这里是书房。'
    def ask(prompt, *, material, response_schema):
        assert material['新材料']['E1']['原描述'] == words
        return {'E1': [assertion('E1','地点识别','这里是书房',role,'这是书房。'),
                       assertion('E1','经过','记住了','说明或确认')]}
    worker = engine(tmp_path, ask)
    worker.record_dialogue_turn('stone','s','talk',5,user_text=words,reply_text='记住了。')
    rows = inputs(worker)
    worker._settle('stone',rows)
    with worker.store._transaction() as db:
        facts = journal.facts(db,'stone','s')
        assert len(facts)==int(accepted)
        if accepted:
            assert facts[0]['text']=='这是书房。'
            assert json.loads(facts[0]['selected_quotes']) == [
                {'input': rows[0]['id'], '来源':'交谈陈述', '采集':5, '原句':'这里是书房'}]


def test_mixed_turn_cannot_quote_someone_else_or_close_an_open_question(tmp_path):
    def ask(prompt, *, material, response_schema):
        return {'E1': [dict(assertion('E1','疑问','这里是书房','说明或确认'), 依据=['E1','E2'],
                            目标='Q1', 操作='已解决', 接续前段='无')],
                'E2':[dict(assertion('E2','地点识别','这里是书房','说明或确认','书房。'), 接续前段='无')]}
    worker = engine(tmp_path, ask)
    worker.submit('stone','s','慢看','photo',1,{EVENTS:'墙边有书架。'})
    first, = inputs(worker)
    with worker.store._transaction(write=True) as db:
        journal.commit_field(db,'stone','s',{'E1':first},{},
                             {'E1':[update('E1','疑问',text='这里是哪里？')]},0)
    worker.record_dialogue_turn('stone','s','one',3,user_text='这里是哪里？',reply_text='这里是书房。')
    worker.record_dialogue_turn('stone','s','two',4,user_text='这里是书房。')
    worker._settle('stone',inputs(worker))
    with worker.store._transaction() as db:
        assert {r['kind'] for r in journal.facts(db,'stone','s')} == {'疑问','地点识别'}


def test_speaker_status_and_cognition_are_not_independent_observations():
    statement = dict(id=1, source='交谈陈述', text='对方说：在哪儿？；匠石回复：你家。', meta='{}')
    action = assertion('E1','地点识别','','')
    for source in ('交谈', '快思考', '慢思考', '慢思考复核'):
        assert journal._ground_dialogue_change(action, [statement, dict(source=source)], statement) is None
    assert journal._ground_dialogue_change(action, [statement, dict(source='慢看')], statement) == action
    reply = dict(statement, text='匠石回复：这里是你家。')
    for kind in ('人物现况','关系','经过'):
        assert journal._ground_dialogue_change(dict(action, 类别=kind), [reply], reply) is None


def test_duplicate_dialogue_quote_does_not_undo_the_first_valid_fact(tmp_path):
    def ask(prompt, *, material, response_schema):
        return {'E1': [assertion('E1', kind, '这里是书房', '说明或确认', '这里是书房。')
                       for kind in ('地点识别', '经过')]}
    worker = engine(tmp_path, ask)
    worker.record_dialogue_turn('stone','s','one',3,user_text='这里是书房。',reply_text='知道了。')
    worker._settle('stone',inputs(worker))
    with worker.store._transaction() as db:
        fact, = journal.facts(db,'stone','s')
        assert fact['kind']=='地点识别'
        receipt = json.loads(db.execute('select receipt from field_inputs').fetchone()[0])
        assert receipt[1]['操作']=='不写' and receipt[1]['已有事实']==fact['id']


def test_pending_legacy_summary_is_not_an_independent_confirmation():
    records = {
        1:dict(source='交谈陈述', text='对方说：这是哪里？；匠石回复：海边。',meta='{}'),
        2:dict(source='交谈陈述', text='匠石回复：海边。',meta='{}'),
        3:dict(source='慢看',text='一张桌子。',meta='{}')}
    revisions = {'V1':{'对象':'海边','内容':'对方确认在海边。','依据':[1]},
                 'V2':{'对象':'房间','内容':'对方确认在海边。','依据':[2]},
                 'V3':{'对象':'桌子','内容':'一张桌子。','依据':[3]}}
    changes, sources = experience._review_sources(revisions,records)
    assert '海边' not in str((changes,sources))
    assert sources[1]['text']=='这是哪里？' and '海边' in records[1]['text']
    assert changes['V2']==revisions['V3']
    assert len(changes)==2 and 2 not in sources


def test_wrong_version_or_place_does_not_poison_valid_sibling(tmp_path):
    worker = engine(tmp_path, None)
    with worker.store._transaction(write=True) as db:
        for n, room in enumerate(['书房','客厅'],1):
            db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,received,
                text,meta,lane,urgent,done) values(?,'stone','s','慢看',?,'所处环境',1,1,?,?,'field',0,1)""",
                (n,str(n),room,journal.pack({'place':str(n),'place_name':room})))
        items = [{'处置':'新增','类别':'所在与所见','对象':room,'内容':room,'依据':[i]}
                 for i,room in enumerate(['书房','客厅'],1)]
        db.execute("insert into field_versions values('stone',1,'s',1,?,'[1,2]')",(journal.pack(items),))
    def ask(prompt, *, material, response_schema):
        study = next(k for k,v in material['档案'].items() if v['称呼']=='书房')
        action = {'操作':'新增','档案':study,'称呼':'书房','地点类型':'房间','上级':'无',
                  '位置关系':'','替换地点':'无','肖像所见':[], '目标':'新','类别':'概况','内容':'书房有书架','依据':['V1']}
        return {'V1':[action], 'V2':[dict(action,内容='错引别项'),dict(action,内容='归属不符',依据=['V2'])]}
    experience.review(worker.store,'stone',ask)
    with worker.store._transaction() as db:
        assert [row[0] for row in db.execute('select content from field_experiences')]==['书房有书架']
        receipt = json.loads(db.execute('select result from field_review_receipts').fetchone()[0])
        assert [a['拒绝原因'] for a in receipt['V2']] == ['经验处置未对应当前修订','地点经验缺少本次回认或所在依据']
        assert db.execute('select version from field_review_cursor').fetchone()[0]==1


def test_repeated_failures_cannot_skip_unaudited_versions(review_engine, monkeypatch):
    with review_engine.store._transaction(write=True) as db:
        db.execute("insert into field_versions values('stone',1,'s',?,'[]','[]')",(time()-800,))
    def fail(*args,**kwargs):
        raise RuntimeError('simulated backend failure')
    monkeypatch.setattr(experience, 'review',fail)
    for i in range(3):
        review_engine.closed = False
        review_engine.review_retry = 0
        review_engine._worker('review')
    assert len(review_engine.errors)==3
    with review_engine.store._transaction() as db:
        assert not db.execute('select * from field_review_cursor').fetchone()
        assert not db.execute('select * from field_review_receipts').fetchone()


def test_pending_place_statement_does_not_become_personal_history():
    text = '你现在在一个新展厅，对吧？我今天刚开始在这里工作。'
    row = dict(id=2, captured=3, source='交谈陈述', text='lux说：' + text, meta=journal.pack({
        'speaker_words': text, 'place_decision': {'pending': '所指待核', 'quote': '你现在在一个新展厅，对吧？'}
    }))
    item = assertion('E1', '经过', '你现在在一个新展厅', '说明或确认')
    assert journal._ground_dialogue_change(item, [row], row) is None
    work = dict(item, 对方原话='我今天刚开始在这里工作。')
    assert journal._ground_dialogue_change(work, [row], row)['选中原句'][0]['原句'] == work['对方原话']
