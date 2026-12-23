import json

from jshi.situation import field_continuity as timeline
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.field_protocol import KINDS
from jshi.situation.store import SituationStore


def test_window_uses_capture_time_and_has_separate_sessions(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    worker = EnvironmentField(store, None, None)
    worker.close()
    with store._transaction(write=True) as db:
        def change(stamp, key=1, op='补充'):
            return {'时刻':stamp,'事实':key,'处置':op,'类别':'布局与地标','对象':'架子','内容':str(stamp)}
        timeline.save(db,'stone','first',1,[change(99),change(100),change(1300),change(1400,op='刷新'),change(1900),change(1901)])
        timeline.save(db,'stone','other',2,[change(1100,2)])
        timeline.save(db,'guest','first',1,[change(1200,3)])
    with store._transaction() as db:
        period, refs = timeline.recent(db,'stone','first',1900)
        assert [r['at'] for r in refs.values()] == [100,1300,1900]
        assert period['变化']['H3']['前段'] == 'H2'
        assert period['变化']['H1']['前段'] == '更早记录'


def test_same_track_across_windows_and_reuse_after_crossing(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    readings = []
    def measure(subject, frame, since):
        now = float(frame)
        return {'text':'T7 画面中部', 'captured':now, 'evidence':[frame],
                'segments':[{'run':'camera','track':7,'start':0 if now < 245 else 243,'from':now,'to':now,
                             'points':[[50,50]],'frames':[frame],'conflict':now == 245,'confirmed_owner':None}]}

    def decide(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_visual_facts'
        readings.append(material['近半小时变化'])
        old_people = [k for k,v in material['旧场'].items() if v['类别']=='人物现况']
        quote = next(k for k,v in material['引文'].items() if '浅衣人' in v)
        event_quote = next(k for k,v in material['引文'].items() if '门旁' in v)
        place_quote = next(k for k,v in material['引文'].items() if '栏杆' in v)
        old = material['近半小时变化']['变化']
        def entry(quote, name, text, kind):
            obj = {'处置':'新增','引文':quote,'对象':name,'内容':text,'性质':'目击','缺口':''}
            if old:
                obj['接续前段'] = next((h for h,v in reversed(old.items()) if v['类别']==kind),'无')
            return obj
        result = {k:[] for k in KINDS}
        person = entry(quote,'浅衣人',material['引文'][quote],'人物现况')
        person.update(指人原词='浅衣人',关联经过=[],对应轨迹段='S1',对应状态='本段对应',对应依据='位于画面中部。',
                      补充引文=[],在场='可见',身份='未知',位置='中部',活动='移动',首次所见或入场='',去向及依据='')
        if old_people:
            person['处置'] = '补充 '+old_people[0]
        result['人物现况'] = [person]
        result['经过'] = [{**entry(event_quote,'浅衣人',material['引文'][event_quote],'经过'),'参与者的人物引文':[quote]}]
        result['布局与地标'] = [entry(place_quote,'栏杆',material['引文'][place_quote],'布局与地标')]
        return result

    worker = EnvironmentField(store,decide,None,trajectory_reader=measure)
    worker.close()
    for now in (1,125,245):
        worker.submit('stone','visit','快看',str(now),now,{PEOPLE:'浅衣人在画面中部移动。',
                      PLACE:'栏杆在走廊左侧。',EVENTS:'一人在门旁移动。','evidence':[str(now)],
                      'capture_id':'camera','observed_since':now,'sample_frame':str(now)})
        with store._transaction() as db:
            pending = [dict(r) for r in db.execute('select * from field_inputs where done=0')]
        worker._settle('stone',pending)
    assert [len(p['变化']) for p in readings] == [0,3,6]
    assert {s['类别'] for s in readings[-1]['变化'].values()} == {'人物现况','布局与地标','经过'}
    with store._transaction() as db:
        records = list(db.execute("select id,track_binding from field_facts where kind='人物现况' order by id"))
        assert len(records) == 2
        before, after = [json.loads(r['track_binding']) for r in records]
        assert before['state']=='本段对应' and before['segment']['to']==125
        from jshi.situation import field_journal
        snapshot = field_journal.view(field_journal.snapshot(db,'stone','visit'),20000)
        event = next(v for v in snapshot['近期经过'].values() if '待核' in v.get('参与人物',{}).values())
        assert event['归属缺口']==timeline.PERSON_GAP
        assert timeline.PERSON_GAP in next(r['gap'] for r in db.execute(
            "select gap from field_changes where at=245 and kind='经过'"))
        assert after['state']=='待核' and after['segment']['from']==245 and after['quotes']
        assert db.execute('select count(*) from field_event_links where fact=?',(records[0]['id'],)).fetchone()[0] == 2
        assert db.execute('select previous from field_changes where fact=?',(records[1]['id'],)).fetchone()[0] is None


def test_continuity_keeps_a_single_correction_in_a_busy_window(tmp_path):
    store = SituationStore(tmp_path / 'busy.db')
    with store._transaction(write=True) as db:
        from jshi.situation import field_journal
        field_journal.initialize(db)
        rows = [{'时刻': t, '事实': 2 if t == 12 else 1, '处置': '修正' if t == 12 else '补充',
                 '类别': '人物现况', '对象': '乙' if t == 12 else '甲', '内容': str(t)} for t in range(1, 82)]
        timeline.save(db, 'stone', 's', 1, rows)
        period, refs = timeline.recent(db, 'stone', 's', 81)
    stamps = [r['at'] for r in refs.values()]
    assert stamps == sorted(stamps) and {1, 12, 81}.issubset(stamps)
    assert len(stamps) == 8 and period['另存变化数'] == 73



def test_nested_names_from_one_observation_do_not_create_two_people():
    from jshi.situation import field_visual
    original = '护栏旁一名身穿浅衣的人（T1）向右行走'
    batch = {'E1':{'id':1,'source':'慢看','captured':9,'part':PEOPLE,'text':original},
             'E2':{'id':2,'source':'快看','captured':9,'part':EVENTS,'text':'该人经过店门'}}
    material = {'新材料':{k:{'同期可选轨迹段':['S1','S2']} for k in batch}}
    segments = {k:{'run':'r','track':i,'start':2,'from':5,'to':8,'conflict':False}
                for k,i in [('S1',1),('S2',5)]}
    def ask(prompt, *, material, response_schema):
        result = {k:[] for k in KINDS}
        def person(phrase,code):
            return {'处置':'新增','引文':'E1.1','对象':phrase,'指人原词':phrase,'内容':original,'性质':'目击',
                    '缺口':'','关联经过':[],'补充引文':[],'在场':'可见','身份':'未知','位置':'护栏旁',
                    '活动':'行走','首次所见或入场':'','去向及依据':'','对应轨迹段':code,'对应状态':'待核',
                    '对应依据':'向右行走'}
        result['人物现况']=[person('身穿浅衣的人','S1'),{**person('一名身穿浅衣的人','S2'),'处置':'待核'}]
        result['经过']=[{'处置':'新增','引文':'E2.1','对象':'T1','内容':'沿门口经过','性质':'目击',
                       '缺口':'','参与者的人物引文':['E1.1']}]
        return result
    actions = field_visual.settle(ask,material,batch,{},segments=segments)
    assert len(actions['E1'])==1 and actions['E1'][0]['轨迹对应']['state']=='待核'
    assert actions['E1'][0]['轨迹对应']['segment']['track']==1

    assert actions['E1'][0]['关联经过']==['经过1']


def test_visual_owner_kept_when_track_continuity_is_pending():
    from jshi.situation import field_visual

    original = '身穿灰衣的男性正对镜头'
    batch = {'E1': {'id': 1, 'source': '慢看', 'captured': 9, 'part': PEOPLE, 'text': original}}
    material = {'新材料': {'E1': {'同期可选轨迹段': ['S1']}}}
    segments = {'S1': {
        'run': 'r', 'track': 1, 'start': 2, 'from': 5, 'to': 8,
        'conflict': True, 'confirmed_owner': 'OBJ-lux',
    }}

    def ask(prompt, *, material, response_schema):
        result = {kind: [] for kind in KINDS}
        result['人物现况'] = [{
            '处置': '新增', '引文': 'E1.1', '对象': '身穿灰衣的男性',
            '指人原词': '身穿灰衣的男性', '内容': original, '性质': '目击',
            '缺口': '', '关联经过': [], '补充引文': [], '在场': '可见',
            '身份': '待核', '位置': '中部', '活动': '正对镜头',
            '首次所见或入场': '', '去向及依据': '',
            '对应轨迹段': 'S1', '对应状态': '本段对应', '对应依据': '位置与外观对应',
        }]
        return result

    actions = field_visual.settle(ask, material, batch, {}, segments=segments)
    binding = actions['E1'][0]['轨迹对应']
    assert binding['state'] == '待核'
    assert binding['visual_owner'] == 'OBJ-lux'


def test_refresh_with_changed_location_requires_semantic_decision():
    from jshi.situation.field_visual import review_refreshes

    args = {'处置':'刷新 F1','位置':'门边','活动':'提袋行走','在场':'可见','引文':'E1.1'}
    old = {'F1':{'text':'站在陈列台旁','details':json.dumps({'位置':'台旁','活动':'站立','在场':'可见'})}}
    quotes = {'E1.1':('E1','浅衣人提起袋子走到门边')}
    for answer, disposition in [('更新现况','修正 F1'),('原样复见','刷新 F1'),('另段待核','待核')]:
        def decide(prompt, *, material, response_schema):
            assert material['人1']['旧项']['位置']=='台旁' and material['人1']['此次填写']['位置']=='门边'
            return {'人1':answer}
        entry = args.copy()
        review_refreshes(decide,[entry],old,quotes)
        assert entry['处置']==disposition


def test_continuity_caps_verbose_period_within_char_limit(tmp_path):
    from jshi.situation import budget, field_journal

    store = SituationStore(tmp_path / 'verbose.db')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
        rows = [
            {
                '时刻': 100 + i * 20,
                '事实': i + 1,
                '处置': '补充',
                '类别': '人物现况',
                '对象': f'人物{i + 1}',
                '内容': f'第{i + 1}条非常详细的现场变化记录，' + '说明位置与衣着细节以及移动过程。' * 5,
                '缺口': '此处归属与连续性细节仍需进一步核对确认。' * 3,
            }
            for i in range(12)
        ]
        timeline.save(db, 'stone', 's', 1, rows)
        period, refs = timeline.recent(db, 'stone', 's', 100 + 11 * 20)
    assert budget.cost(period) <= timeline.CHAR_LIMIT
    assert period['另存变化数'] == 12 - len(period['变化'])
    assert list(refs.values())[-1]['at'] == 100 + 11 * 20
    for item in period['变化'].values():
        if '前段' in item:
            assert item['前段'] == '更早记录' or item['前段'] in period['变化']
