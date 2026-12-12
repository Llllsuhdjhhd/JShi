import json

import pytest

from jshi.situation import field_batch, field_journal
from jshi.situation.environment import FieldInbox
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.store import SituationStore
from jshi.vision.look_result import look_decision


@pytest.fixture
def inbox(tmp_path):
    store = SituationStore(tmp_path / 'subject.db')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    return FieldInbox(store)


def submit(inbox, source, event, at, **extras):
    inbox.submit('stone','visit',source,event,at,{
        PLACE: '在左侧看清了货架' if event == 's1' else '看到门口',
        PEOPLE: '门旁可见一人', EVENTS:'人物走到门边', 'evidence':[event],
        'capture_id':'camera', 'observed_since':at-1, **extras})


def test_round_limits_and_unresolved_facts_across_restart(inbox):
    submit(inbox,'快看','first',100)
    with inbox.store._transaction(write=True) as db:
        job, _ = field_batch.choose(db, 1e11)
        assert job[2][0]['batch_reason'] == '首轮建立现场'
        db.execute('update field_inputs set done=1')
    for t in range(1,8):
        submit(inbox,'快看',f'q{t}',100+t)
    for t in (2,3,1):  # slow results arrive out of capture order
        submit(inbox,'慢看',f's{t}',100+t)
    with inbox.store._transaction(write=True) as db:
        db.execute('update field_inputs set received=200+id*0.01 where done=0')
        start = db.execute('select min(received) from field_inputs where done=0').fetchone()[0]
        assert field_batch.choose(db,start+19)[0] is None
        job, _ = field_batch.choose(db,start+20)
        rows = job[2]
        assert rows[0]['batch_reason'] == '普通材料等待20秒'
        assert {r['event'] for r in rows if not r.get('carry')} == {'s3','q4','q5','q6','q7'}
        assert len([r for r in rows if not r.get('carry')]) == 15
        assert any(r.get('carry') and '货架' in r['text'] and 's1' in json.loads(r['meta'])['evidence'] for r in rows)
        covered_ids = sum(len(r.get('members', [r['id']])) for r in rows)
        assert covered_ids == db.execute('select count(*) from field_inputs where done=0').fetchone()[0]
        db.execute("update field_inputs set done=1 where event!='s1'")
        # A restart or an isolated retry must not promote stale evidence to current slow look.
        assert all(r.get('carry') for r in field_batch.choose(db,start+21)[0][2])


@pytest.mark.parametrize('change', ['突然换场','人物更替'])
def test_model_transition_wakes_pending_and_same_frame_only_rings_once(inbox,change):
    ordinary = {'栏目':'环境','参照':0,'新发现':'门旁有衣架','画面人物':'可见'}
    reason = '当前图的固定参照或可区分人物与上一轮不同'
    decision = look_decision({**ordinary,'判断':change,'立即整理原因':reason}, None)
    assert decision['look']['urgent_reason'] == reason
    submit(inbox,'快看','first',100)
    with inbox.store._transaction(write=True) as db:
        db.execute('update field_inputs set done=1')
    submit(inbox,'快看','normal',101)
    submit(inbox,'快看','changed',102,**decision)
    submit(inbox,'慢看','changed',102,**decision)
    with inbox.store._transaction() as db:
        now = db.execute('select max(received) from field_inputs').fetchone()[0]
        rows = field_batch.choose(db,now)[0][2]
        assert rows[0]['batch_reason'] == change
        assert {r['event'] for r in rows} == {'changed'}
        assert any(len(r.get('members', [])) > 1 for r in rows if r['source'] == '慢看')
        assert {r['source'] for r in rows if r['urgent']} == {'快看'}
        regular = look_decision({**ordinary,'判断':'补看清','立即整理原因':reason}, None)
        assert not regular['urgent'] and 'urgent_reason' not in regular['look']


def test_measurement_cannot_create_a_second_person_from_a_visual_quote():
    from jshi.situation import field_visual
    from jshi.situation.field_protocol import KINDS

    old = {'id':2,'captured':5,'source':'快看','part':PEOPLE,'text':'一名浅衣人与深衣人交错。'}
    measured = {'source':'人物','part':PEOPLE,'text':'T1 由中间向右。'}
    batch = {'E1':measured,'E2':old}
    material = {'新材料':{'E1':{},'E2':{'旧轮待核':True}}}

    def model(prompt, *, material, response_schema):
        assert material['新材料']['E1']['轨迹测量'] == measured['text']
        assert material['引文'] == {'E2.1':'一名浅衣人与深衣人交错'}
        answer = {kind:[] for kind in KINDS}
        answer['人物现况'] = [{'指人原词':'','关联经过':[],'处置':'新增','引文':'E2.1','对象':'T1','内容':old['text'],
            '性质':'目击','缺口':'','补充引文':[],'在场':'可见','身份':'未知','位置':'门边',
            '活动':'交错','首次所见或入场':'','去向及依据':''}]
        return answer

    actions = field_visual.settle(model,material,batch,{})
    assert actions['E2'][0]['类别'] == '疑问'
    assert actions['E1'][0]['操作'] == '不写'


def test_eighty_character_observation_survives_the_handoff():
    from jshi.vision.look_result import parse_look, look_schema

    words = '沿玻璃护栏走到店门口。' * 7
    answer = {'观察': words, '依据': [1], '判断': '补看清', '栏目': '环境',
              '画面人物': '可见', '新发现': '门旁有衣架'}
    observation, material, _, _ = parse_look(json.dumps(answer), [], anchors=[('frame-1',)])
    assert 45 < len(words) <= look_schema(1)['json_schema']['schema']['properties']['观察']['maxLength']
    assert observation == material['所处环境'] == words


def test_carried_quick_looks_covered_by_slow_look_are_absorbed(inbox):
    submit(inbox, '快看', 'first', 100)
    with inbox.store._transaction(write=True) as db:
        db.execute('update field_inputs set done=1')
    for t in range(1, 15):
        submit(inbox, '快看', f'q{t}', 100 + t)
    submit(inbox, '慢看', 's15', 120)
    with inbox.store._transaction(write=True) as db:
        db.execute('update field_inputs set received=200+id*0.01 where done=0')
        start = db.execute('select min(received) from field_inputs where done=0').fetchone()[0]
        rows = field_batch.choose(db, start + 25)[0][2]
        # All 14 earlier quick looks (both selected and carried) must be absorbed into slow look s15.
        assert {r['event'] for r in rows} == {'s15'}
        assert sum(len(r.get('members', [r['id']])) for r in rows) == db.execute(
            'select count(*) from field_inputs where done=0').fetchone()[0]
