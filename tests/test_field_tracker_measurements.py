import json

import pytest

from jshi.models.schema_check import mlx_schema, validate
from jshi.situation import field_journal, field_tracks
from jshi.situation.environment import FieldInbox
from jshi.situation.field import PEOPLE
from jshi.situation.field_protocol import TRACK_KIND
from jshi.situation.store import SituationStore
from jshi.vision.people import single_frame_tracks


def test_tracker_frames_keep_measured_boxes_and_late_receipts(tmp_path):
    store = SituationStore(tmp_path / 'subject.sqlite3')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    inbox = FieldInbox(store)

    def frame(at, action, *, capture='camera', left=0.2, hidden=False):
        track = {
            'track': 7,
            'identity_status': 'unknown',
            'presence': 'not_seen' if hidden else 'present',
            'box': [left, 0.3, 0.6, 0.8],
        }
        inbox.submit(
            's',
            'visit',
            '人物',
            str(at),
            at,
            {
                PEOPLE: field_tracks.observation([track]),
                'tracks': [track],
                'capture_id': capture,
            },
        )
        with store._transaction() as db:
            rows = [
                dict(r) for r in db.execute('select * from field_inputs where done=0')
            ]

        def choose(prompt, *, material, response_schema):
            if capture == 'new':
                assert (
                    '复见' not in response_schema['schema']['properties']['E1']['enum']
                )
            return {'E1': action}

        field_tracks.settle(store, 's', rows, choose)

    frame(10, '登记')
    frame(12, '复见', left=0.21)
    frame(11, '复见')
    with store._transaction() as db:
        fact = dict(db.execute('select * from field_facts').fetchone())
        assert fact['kind'] == TRACK_KIND and fact['captured'] == 12
        assert '[21,30,60,80]' in fact['text']
        row = db.execute(
            'select receipt from field_inputs where captured=11'
        ).fetchone()
        assert json.loads(row[0])[0]['处置'] == '补记当时'
    frame(13, '登记', capture='new', hidden=True)
    with store._transaction() as db:
        fact = db.execute('select * from field_facts').fetchone()
        assert fact['text'] == '本次取样未检出可见人体框。'
        assert db.execute('select count(*) from field_facts').fetchone()[0] == 1
        assert (
            db.execute('select count(*) from field_inputs where done=0').fetchone()[0]
            == 0
        )


def test_identity_evidence_keeps_semantic_route_and_single_frame_keeps_space():
    raw = {'identity_status': 'conflict'}
    assert field_tracks.anonymous({'tracks': [raw]})
    for extra in (
        {'before_crossing': {'track': 3}},
        {'withheld_object_id': 'actual-person'},
        {'identity_status': 'candidate'},
        {'identity_status': 'familiar'},
    ):
        assert not field_tracks.anonymous({'tracks': [{**raw, **extra}]})
    tracks = [{'轨迹': 'T7', '框': [1, 2, 3, 4], '可见': False, '距实见秒': 1.2}]
    assert single_frame_tracks(tracks) == [
        {'框': [1, 2, 3, 4], '可见': False, '距实见秒': 1.2}
    ]
    assert tracks[0]['轨迹'] == 'T7'


def test_nested_feedback_unique_items_checked_after_mlx_projection():
    array = {'type': 'array', 'uniqueItems': True, 'items': {}}
    schema = {'type': 'object', 'properties': {'反馈': {'anyOf': [array]}}}
    wire = mlx_schema(schema)
    assert 'uniqueItems' not in wire['properties']['反馈']['anyOf'][0]
    validate({'反馈': [True, 1]}, schema)
    with pytest.raises(ValueError):
        validate({'反馈': [{'目标': 'E1'}, {'目标': 'E1'}]}, schema)
    assert array['uniqueItems']


def test_new_visual_person_chooses_observed_phrase_and_needs_temporal_basis():
    from jshi.situation.field_protocol import field_schema

    row = {
        'source': '快看',
        'text': '栏杆前，一人向右走。',
        'meta': '{"evidence":["img"]}',
        'event': 'img',
    }
    schema = field_schema({'E1': row}, {})
    variants = schema['schema']['properties']['E1']['items']['anyOf']
    person = next(
        v['properties']
        for v in variants
        if v['properties'].get('类别', {}).get('enum') == ['人物现况']
    )
    assert person['对象']['enum'] == ['栏杆前', '一人向右走']
    assert '自述' not in person['依据性质']['enum']
    assert '确认离场' not in person['细项']['properties']['在场']['enum']


def test_first_view_preserves_selected_observation_and_allows_unknown():
    from types import SimpleNamespace
    from jshi.situation.environment import EnvironmentField
    from jshi.situation.field import PLACE

    row = {'id': 1, 'captured': 3, 'source': '慢看', 'part': PLACE, 'text': '前面是玻璃栏杆，远端有挂衣架。'}
    for choice in ['未知', '句2']:

        def choose(prompt, *, material, response_schema):
            assert material == {'句1': '前面是玻璃栏杆', '句2': '远端有挂衣架'}
            return {'所见依据': choice}

        answer = {'E1': [{'操作': '不写', '依据': ['E1']}]}
        EnvironmentField._first_view(SimpleNamespace(ask=choose), {'E1': row}, answer)
        if choice == '未知':
            assert answer['E1'][0]['操作'] == '不写'
        else:
            assert answer['E1'][0]['内容'] == '远端有挂衣架'
            assert answer['E1'][0]['依据'] == ['E1']


def test_tracker_path_crosses_delivery_ticks_and_stops_at_requested_frame(tmp_path):
    from types import SimpleNamespace
    from time import time
    from jshi.vision import VisionStore, VisionConfig
    from jshi.vision.trajectory import read, record
    from tests.test_vision import image

    store = VisionStore(tmp_path/'vision',VisionConfig())
    store.set_capture('stone','run')
    start = time()-8
    frames = []
    for i, (left, top) in enumerate(((.1,.2),(.1,.6),(.5,.6),(.9,.6))):
        frame = store.add_frame('stone',image(),start+i,'camera',capture_id='run')
        frames.append(frame)
        record(store, SimpleNamespace(subject='stone', frame=frame, captured=start+i), frames[0], [
            {'track':1,'segment_start':start,'first_frame':frames[0],'first_position':[15,25],
             'box':[left,top,left+.1,top+.1],'presence':'present','identity_status':'unknown'}])
    before = read(store,'stone',frames[2],start+1)
    assert '(15,25)→(15,65)→(55,65)' in before['text']
    assert frames[3] not in before['evidence'] and frames[0] in before['evidence']
    assert '(95,65)' in read(store,'stone',frames[3],start+2)['text']
    assert read(store,'stone',frames[2],start+1) == before
    store.set_capture('stone','next')
    assert read(store,'stone',frames[2],start) is None


def test_slow_settlement_pulls_the_window_and_keeps_visual_provenance(tmp_path):
    from jshi.situation.environment import EnvironmentField
    from jshi.situation.field import PLACE
    from jshi.situation.field_protocol import KINDS

    store = SituationStore(tmp_path/'subject.sqlite3')
    pulls, seen = [], []

    def trajectory(subject, frame, since):
        pulls.append((subject,frame,since))
        return {'text':'T1 中部到右侧，交叉后归属待核。','evidence':['first','last'],'captured':102}

    def model(prompt, *, material, response_schema):
        seen.append(material)
        assert response_schema['name'] == 'environment_visual_facts'
        assert material['新材料']['E1']['共同出处'] == ['图1']
        assert material['新材料']['E1']['同期人物轨迹']['取样'] == ['图2','图1']
        result = {kind:[] for kind in KINDS}
        result['人物现况'] = []
        result['布局与地标'] = [{'处置':'新增','引文':'E1.1','对象':'门与栏杆','内容':'门在栏杆后面。','性质':'目击','缺口':''}]
        return result

    worker = EnvironmentField(store,model,None,trajectory_reader=trajectory)
    worker.close()
    worker.submit('stone','visit','慢看','last',102,{
        PLACE:'门在栏杆后面。',PEOPLE:'身份待核。','evidence':['last','first'],
        'evidence_by_part':{PLACE:['last'],PEOPLE:['last']},'observed_since':100})
    with store._transaction() as db:
        rows = [dict(r) for r in db.execute('select * from field_inputs order by id')]
    worker._settle('stone',rows)
    assert len(seen) == 1 and pulls == [('stone','last',100)]
    with store._transaction() as db:
        assert db.execute("select text from field_facts where kind='布局与地标'").fetchone()[0] == '门在栏杆后面。'
        assert db.execute('select sum(done) from field_inputs').fetchone()[0] == 2


def test_same_person_named_twice_in_one_observation_keeps_both_activities():
    from jshi.situation.field_visual import settle
    from jshi.situation.field_protocol import KINDS

    batch = {'E1': {'id':1,'captured':5,'source':'快看','part':PEOPLE, 'text':'浅衣人走向门口。深衣人在店内。'}}
    def observed(prompt, *, material, response_schema):
        result = {k:[] for k in KINDS}
        walk = {'指人原词':'浅衣人','关联经过':[], '处置':'新增','引文':'E1.1','对象':'浅衣人','内容':'浅衣人沿走廊行走。',
                '性质':'目击','缺口':'','补充引文':[],'在场':'可见','身份':'未知',
                '位置':'走廊','活动':'行走','首次所见或入场':'','去向及依据':''}
        result['人物现况'] = [walk,{**walk,'内容':'浅衣人到了门旁。','活动':'到门旁'},
                              {**walk,'指人原词':'深衣人','引文':'E1.2','对象':'深衣人','内容':'深衣人在店内。'},
                              {**walk,'指人原词':'另一人','对象':'店内其他人','内容':'另一人在衣架后方。'}]
        return result
    rows = settle(observed,{'新材料':{'E1':{}}},batch,{})['E1']
    assert rows[1]['选中原句'] == [{'input':1,'来源':'快看','采集':5,'原句':'深衣人在店内'}]
    assert rows[-1]['类别'] == '疑问' and '另一人在衣架后方' in rows[-1]['缺口']
    assert [(r['对象'],r['内容']) for r in rows if r['类别']=='人物现况'] == [
        ('浅衣人','浅衣人沿走廊行走。浅衣人到了门旁。'),('深衣人','深衣人在店内。')]


def test_model_view_keeps_each_core_fact_before_repeating_source_excerpts():
    from jshi.situation.budget import cost
    first = {'kind':'布局与地标','owner':'门','text':'门在栏杆后方。','gap':'',
             'proof':{'来源':'慢看','材料摘录':'甲' * 70}}
    second = {**first,'kind':'物品与状况','owner':'货架','text':'门内右侧有货架。'}
    state = {'facts':{'F1':first,'F2':second}}
    full = field_journal.view(state,2000)
    limited = field_journal.view(state,cost(full)-60)
    assert set(limited['所处环境']) == {'F1','F2'}
    assert limited['所处环境']['F2']['内容'] == '门内右侧有货架。'
    assert cost(limited) <= cost(full)-60


def test_full_view_reserves_selected_motion_quote_among_competing_facts():
    from jshi.situation.budget import cost
    event = {'kind':'经过','owner':'浅衣人','text':'浅衣人走到门边','gap':'越界仍待核',
             'proof':[{'来源':'快看','采集':'12-10 12:02:01','原句':'浅衣人走到玻璃门旁'}]}
    room = {'kind':'布局与地标','owner':'楼梯','text':'扶梯在走廊左边','gap':''}
    state = {'facts':{'F1':event, **{f'F{i}':room for i in range(2,40)}}}
    result = field_journal.view(state, 720)
    assert result['近期经过']['F1']['最近依据'] == event['proof']
    assert result['所处环境'] and cost(result) <= 720
