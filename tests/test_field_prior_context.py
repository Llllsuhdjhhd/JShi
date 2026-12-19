"""Historical context is evidence scoped to its original time and place."""
from time import time

import pytest

from jshi.situation import field_journal as journal, field_watches as watches
from jshi.situation.environment import EnvironmentField
from jshi.situation.field import EVENTS, PLACE
from jshi.situation.field_experience import place_corrections
from jshi.situation.field_protocol import KINDS
from jshi.situation.store import SituationStore
from tests.test_environment_field_versions import update


def inbox(tmp_path, ask):
    worker = EnvironmentField(SituationStore(tmp_path / 'field.db'), ask, None)
    worker.close()
    return worker


def pending(worker):
    with worker.store._transaction() as db:
        return [dict(r) for r in db.execute('select * from field_inputs where done=0 order by id')]


def test_first_batch_gets_closure_alongside_old_question_without_claiming_playback(tmp_path):
    def ask(prompt, *, material, response_schema):
        old = material['旧场参考（按原时段理解）']
        assert '要再招呼吗' in str(old['上次会话末次记录'])
        assert old['上次会话已结束的约定'] == [
            {'事项': '先招呼', '结束状态': '已兑现', '当时条件': '离开再回来', '对象': '甲'}]
        assert '本场已播完的约定回应' not in material
        assert '勿从旧疑问重建' in prompt
        return {'E1': [{'操作': '不写', '依据': ['E1']}]}

    worker = inbox(tmp_path, ask)
    now = time()
    worker.submit('stone', 'old', '交谈陈述', 'first', now-10, {EVENTS: '离开再回来'})
    row, = pending(worker)
    with worker.store._transaction(write=True) as db:
        journal.commit_field(db, 'stone', 'old', {'E1': row}, {},
                             {'E1': [update('E1', '疑问', text='要再招呼吗？')]}, 0)
        for i, goal in enumerate(('先招呼', '以后才取消')):
            watches.apply_actions(db, 'stone', 'old', [
                {'操作': '新增', '对象': '甲', '要做的事': goal, '触发条件': '离开再回来'}], now=now-5)
            wid = db.execute('select id from field_watches where goal=?', (goal,)).fetchone()[0]
            assert watches.resolve_watch(db, 'stone', 'old', wid, now=now-3+i*20,
                                         status=watches.CANCELLED if i else watches.DONE)
    worker.submit('stone', 'new', '交谈陈述', 'next', now+1, {EVENTS: '新的对话'})
    worker._settle('stone', pending(worker))
    with worker.store._transaction() as db:
        assert not db.execute("select 1 from field_watches where session='new'").fetchone()


def seed_correction(worker):
    for at, unit in ((61, 'desk'), (95, None), (103, None), (113, 'desk')):
        worker.submit('stone', 'old', '慢看', str(at), at,
                      {PLACE: '桌面有个杯子。', 'capture_id': 'phone', 'recognized_unit': unit})
    worker.record_dialogue_turn('stone', 'old', 'u', 100, user_text='那不是杯子。', reply_text='我看成了杯子。')
    first = pending(worker)[0]
    with worker.store._transaction(write=True) as db:
        journal.commit_field(db, 'stone', 'old', {'E1': first}, {},
                             {'E1': [update('E1', '所在与所见', text='桌旁有杯子。')]}, 0)
        fid = journal.facts(db, 'stone', 'old')[0]['id']
        receipt = journal.pack([{'操作': '修正', '目标': fid, '处置': '补记当时'}])
        db.execute("update field_inputs set done=1,receipt=? where source='交谈陈述'", (receipt,))
        db.execute("update field_inputs set done=1 where source='慢看'")


def test_organizer_sees_only_user_correction_once_at_same_place(tmp_path, monkeypatch):
    def ask(prompt, *, material, response_schema):
        if response_schema['name'] == 'environment_first_view':
            return {'所见依据': '未知'}
        assert '同处旧观察被修正时的原话' in prompt
        assert material['新材料']['E1']['地点复核']['同处旧观察被修正时的原话'] == ['那不是杯子。']
        assert str(material).count('那不是杯子。') == 1
        assert '我看成了杯子' not in str(material)
        return {key: [] for key in KINDS}

    worker = inbox(tmp_path, ask)
    seed_correction(worker)
    monkeypatch.setattr('jshi.situation.place_recall.recognize',
                        lambda *args: {'recognized_unit': 'desk', 'unit_name': '书房', 'unit_basis': '桌面布局'})
    for t in (150, 160):
        worker.submit('stone', 'new', '慢看', str(t), t, {PLACE: '桌面有东西。', 'observed_since': t-2})
    worker._settle('stone', pending(worker))
    assert not pending(worker)


@pytest.mark.parametrize('change', ['camera', 'unit', 'reply', 'bad_receipt', 'other_subject'])
def test_no_transfer_between_places_cameras_or_speakers(tmp_path, change):
    worker = inbox(tmp_path, None)
    seed_correction(worker)
    with worker.store._transaction(write=True) as db:
        assert not place_corrections(db, 'stone', 'desk', 110)
        assert not place_corrections(db, 'stone', 'other', 200)
        if change == 'camera':
            db.execute("update field_inputs set meta=json_set(meta,'$.capture_id','other') where captured=95")
        elif change == 'unit':
            db.execute("update field_inputs set meta=json_set(meta,'$.recognized_unit','other') where captured=103")
        elif change == 'reply':
            db.execute("update field_inputs set text='匠石回复：没有杯子。' where captured=100")
        elif change == 'bad_receipt':
            db.execute("update field_inputs set receipt='[\"修正\"]' where captured=100")
        else:
            db.execute("update field_facts set subject='other'")
        assert not place_corrections(db, 'stone', 'desk', 200)
