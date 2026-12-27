"""Cross-frame corrections retain the evidence, without inventing a change of clothes."""
import json
from dataclasses import replace
from time import time

import pytest

from jshi.situation import field_continuity, field_journal
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import PEOPLE, PLACE
from jshi.situation.field_protocol import KINDS
from jshi.situation.store import SituationStore
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.look_result import LookSummary
from jshi.vision.model import VisionModel
from tests.test_slow_views import model_reply
from tests.test_vision import image


def correction(**changes):
    return {'物1': {**dict(对照图=1, 判别='与人分离的固定背景', 现物词='吊灯'), **changes}}


@pytest.mark.parametrize('confirmed', [True, False])
def test_slow_correction_reaches_existing_card_and_stays_out_of_current_context(tmp_path, confirmed):
    db_store = SituationStore(tmp_path / 'test.db')
    config = replace(VisionConfig(), face_enabled=False)
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'run')
    start = time() - 10
    stamps = {}
    sent = []

    def path(subject, frame, since):
        return {'text': 'T1 画面中部', 'evidence': [frame], 'segments': [
            dict(run='run', track=1, start=start, **{'from': start}, to=stamps[frame],
                 points=[[50, 50]], frames=[frame], conflict=False, confirmed_owner=None)]}

    def decide(prompt, *, material, response_schema):
        assert response_schema['name'] == 'environment_visual_facts'
        result = {k: [] for k in KINDS}
        old = {v['类别']: k for k, v in material['旧场'].items()}
        if '随身物复核' in material:
            review, = material['随身物复核']
            assert review['旧项'] == old['人物现况']
            assert review['现物词'] == ('吊灯' if confirmed else '')
            assert material['新材料'][review[PEOPLE]]['共同出处'] == (['图1', '图2'] if confirmed else ['图1'])
        for ref, item in material['新材料'].items():
            quote = ref + '.1'
            text = material['引文'][quote]
            is_person = item['栏目'] == PEOPLE
            kind = '人物现况' if is_person else '所在与所见'
            label = ('戴红边帽的人' if '红边帽' in text else '中间的人') if is_person else '房间'
            op = ('刷新 ' if is_person else '修正 ') + old[kind] if kind in old else '新增'
            entry = dict(处置=op, 引文=quote, 对象=label, 内容=text, 性质='目击', 缺口='')
            if old:
                entry['接续前段'] = '无'
            if is_person:
                entry.update(指人原词=label, 关联经过=[], 对应轨迹段='S1', 对应状态='本段对应',
                             对应依据='持续在中间', 补充引文=[], 在场='可见', 身份='未知', 位置='中部',
                             活动='站立', 首次所见或入场='', 去向及依据='')
            result[kind].append(entry)
            if is_person and '随身物复核' in material:
                result['经过'].append(dict(处置='新增', 引文=quote, 对象='戴红边帽者', 内容='戴红边帽者站在桌前',
                                           性质='目击', 缺口='', 接续前段='无', 参与者的人物引文=[quote]))
        return result

    worker = EnvironmentField(db_store, decide, None, trajectory_reader=path, session_for_time=lambda _: 'visit')
    worker.close()  # Settle the persisted batches explicitly.
    def publish(subject, frame, at, source, material, **kwargs):
        sent.append(material)
        worker.submit(subject, 'visit', source, frame, at, material)

    def settle():
        with db_store._transaction() as db:
            rows = [dict(r) for r in db.execute('select * from field_inputs where done=0 order by id')]
        worker._settle('stone', rows)

    def transport(payload):
        schema = payload['response_format']['json_schema']['schema']['properties']
        if '现场衔接' not in schema:
            if len(stamps) > 1:
                # The second observation has its own independent latest-image
                # request before the comparison rechecks the old hat label.
                return model_reply(payload, 眼前环境='白墙，吊灯固定在天花板。', 眼前人物='中间的人站在桌前。', 末图人物可见='可见')
            return model_reply(payload, 眼前环境='白墙。', 眼前人物='戴红边帽的人站在中间。', 末图人物可见='可见')
        messages = payload['messages'][0]['content']
        assert messages[-1]['text'].startswith('待复核旧项 ')
        review = json.loads(messages[-1]['text'].split(' ', 1)[1])
        assert review == {'物1': {'原认为随身': '红边帽', '距末图秒': 4.0}}
        assert all('红边帽' not in row.get('text', '') for row in messages[:-1])
        assert not any(frame in str(messages) for frame in stamps)
        return model_reply(payload, 眼前环境='白墙，吊灯固定在天花板。', 眼前人物='中间的人站在桌前。',
                           现场衔接='同场无变化', 末图人物可见='可见', 过程变化=[],
                           随身物复核=correction() if confirmed else correction(对照图=0, 判别='无法判断', 现物词='红边帽'))

    service = VisionService(store, config, VisionModel(config, transport))
    if service.room_review:
        service.room_review.close()
        service.room_review = None
    service.on_field_material = publish
    service.field_organizer = worker
    try:
        for offset in (0, 4):
            frame = store.add_frame('stone', image((offset, 55, 60)), start + offset, 'camera', capture_id='run')
            stamps[frame] = start + offset
            snapshot = service._observe_and_publish('stone', frame, [], ('stone', 'camera'), 'periodic_refresh')
            assert len(sent) == len(stamps)
            settle()
        if confirmed:
            assert sent[-1]['urgent'] and sent[-1]['trigger'] == '归属纠正'
            assert sent[-1]['evidence_by_part'][PEOPLE] == list(stamps)
            assert '红边帽' not in store.recent_field('stone', anchor_frame=frame)['description']
        else:
            assert not sent[-1]['urgent'] and sent[-1]['visual_recheck']['reason'] == '无法判断'
            assert sent[-1]['evidence_by_part'][PEOPLE] == [frame]
        assert not snapshot['field'].get('scene_changes')
        # A later isolated quick reading should not restore the same mistaken label.
        stamps['quick'] = start + 6
        worker.submit('stone', 'visit', '快看', 'quick', start + 6,
                      {PEOPLE: '戴红边帽的人站在中间。', 'observed_since': start + 6, 'capture_id': 'run'})
        settle()
        with db_store._transaction() as db:
            rows = field_journal.facts(db, 'stone', 'visit')
            assert len(rows) == 2
            person, = (r for r in rows if r['kind'] == '人物现况')
            assert person['owner'] == '中间的人'
            assert ('无法核实' in person['gap']) == (not confirmed)
            assert person['text'] == '中间的人站在桌前'
            assert '红边帽' not in person['selected_quotes']
            assert '吊灯' in next(r['text'] for r in rows if r['kind'] == '所在与所见')
            assert '红边帽' not in str(field_continuity.recent(db, 'stone', 'visit', start + 6)[0])
            assert '红边帽' in str(field_continuity.recent(db, 'stone', 'visit', start + 2)[0])
            assert '红边帽' in db.execute("select text from field_inputs where event='quick'").fetchone()[0]
            assert '已纠正' in db.execute("select receipt from field_inputs where event='quick'").fetchone()[0]

        from jshi.situation import field_experience
        class Captured(Exception):
            pass
        def archive(prompt, *, material, response_schema):
            assert '红边帽' not in str(material['待回顾']) + str(material['原描述'])
            assert '吊灯' in str(material)
            raise Captured
        with pytest.raises(Captured):
            field_experience.review(db_store, 'stone', archive)
    finally:
        service.close()


@pytest.mark.parametrize('overrides', [
    {'现场衔接': '疑似换场'}, {'现场衔接': '看不清'}, {'末图人物可见': '看不清'},
    {'眼前人物': '此人仍戴红边帽。'}, {'眼前环境': '仅见白墙。'},
    {'随身物复核': correction(判别='无法判断')}, {'随身物复核': correction(判别='仍随人')},
    {'随身物复核': correction(对照图=0)}, {'随身物复核': correction(现物词='灯罩')},
])
def test_uncertain_or_coexisting_objects_do_not_authorize_retraction(overrides):
    summary = LookSummary({}, [{'event': '12345', 'section': '人物现况', 'text': '戴红边帽的人',
                                'captured': 12, 'basis': '目击'}])
    def transport(payload):
        answer = dict(眼前人物='人在左边。', 眼前环境='天花板有吊灯。', 现场衔接='同场无变化',
                      末图人物可见='可见', 过程变化=[], 随身物复核=correction())
        return model_reply(payload, **{**answer, **overrides})
    model = VisionModel(VisionConfig(), transport)
    views = [dict(frame=str(i), captured=i, image=image(), description='') for i in (12, 14)]
    result = model.observe_group(views, {'captured': 14, 'field_summary': summary})
    assert 'visual_correction' not in result


def test_review_terms_are_scoped_to_one_person_and_ignore_reports_and_motion():
    from jshi.vision.slow_views import _review_targets

    def fact(text, event='1', captured=10, basis='目击'):
        return dict(text=text, event=event, captured=captured, basis=basis, section='人物现况')

    person = fact('戴蓝围巾，手持绿色提包，手持绿色提包。穿过门框。')
    facts = [person, fact('戴蓝围巾。', '2'), fact('身穿黑衣。', '3', basis='自述'),
             fact('背着红书包。', '4', captured=9), fact('戴金色眼镜。', '5', captured=14)]
    assert _review_targets(LookSummary({}, facts), 10, 14) == {'物1': (person, '绿色提包')}


def test_recheck_retires_only_the_obsolete_visual_link_question():
    from jshi.situation.field_visual import _check_reviewed_labels, _UNRESOLVED_MENTION
    old = {'kind': '疑问', 'owner': '戴红边帽者（lux）', 'captured': 1, 'text': _UNRESOLVED_MENTION}
    targets = {'F1': {'kind': '人物现况', 'details': json.dumps({'视觉身份': {'状态': '已确认', '称呼': 'lux'}})},
               'Q1': old, 'Q2': {**old, 'text': '谁在说话？'}, 'Q3': {**old, 'owner': '戴红边帽的其他人'}}
    actions = {'E1': [{'操作': '修正', '目标': 'F1', '纠正旧词': '红边帽'}]}
    _check_reviewed_labels(actions, {'E1': {'captured': 2, 'event': 'new'}}, targets)
    assert [(a['操作'], a['目标']) for a in actions['E1']] == [('修正', 'F1'), ('撤回', 'Q1')]
