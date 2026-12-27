"""Exercise capture order and scene continuity in a private, model-free journal."""
from io import BytesIO
import json

from PIL import Image
import pytest

from jshi.situation import field_continuity, field_journal as journal, field_places, place_segments as segments
from jshi.situation.field import PLACE, EVENTS
from tests.test_field_speaker_attribution import engine
from tests.test_place_segments import played, tell


@pytest.fixture
def worker(tmp_path):
    return engine(tmp_path, None)


def picture(*, flipped=False, light=0, foreground=False):
    # One stationary side and a moving foreground need not mean a new view.
    values = []
    for y in range(12):
        for x in range(16):
            stripe = (x // 2 + y // 3) % 2
            if flipped or (foreground and x >= 5):
                stripe = 1 - stripe
            values.append(35 + stripe * 160 + light)
    with BytesIO() as output:
        Image.frombytes('L', (16, 12), bytes(values)).save(output, 'PNG')
        return output.getvalue()


def submit(w, at, source='慢看', *, pixels=None, part=PLACE, text='边缘有竖条', **meta):
    frame = f'image-{at}'
    w.original = lambda subject, ref: pixels if ref == frame else None
    w.submit('stone', 's', source, frame, at, {part: text, **meta})
    with w.store._transaction() as db:
        return dict(db.execute('select * from field_inputs where source=? and event=?', (source, frame)).fetchone())


def commit(w, row, op='新增', *, target=None):
    item = dict(操作=op, 目标='F1' if target else '新', 类别='所在与所见', 对象='眼前',
                内容=row['text'], 缺口='', 依据性质='目击', 实见人体=False, 依据=['E1'], 关联经过=[], 细项={})
    with w.store._transaction(write=True) as db:
        assert journal.commit_field(db, 'stone', 's', {'E1': row}, {'F1':target} if target else {},
                                    {'E1':[item]}, journal.version(db, 'stone'))
        return journal.facts(db, 'stone', 's')


def test_late_boundary_reindexes_same_frame_and_followups_only(worker):
    old = submit(worker, 1)
    quick = submit(worker, 3, '快看', part=EVENTS, look={'judgment':'现场变化'})
    played(worker, 4)
    after = submit(worker, 5)
    future = submit(worker, 6, place_relation='changed')
    slow = submit(worker, 3, place_relation='changed')
    submit(worker, 3, '固定场景', trigger='突然换场')
    with worker.store._transaction() as db:
        def segment(row):
            return segments.owner(db, 'stone', row['id'])['segment']
        assert segment(old) != segment(quick) == segment(slow) == segment(after) != segment(future)
        assert db.execute('select count(*) from field_place_segments').fetchone()[0] == 3
        question = db.execute('select * from field_place_answers').fetchone()
        assert question['target'] == quick['id'] and question['segment'] == segment(quick)
        assert {r['frame'] for r in segments.views(db, 'stone', 's', 5)['earlier_views']} == {'image-3'}
        assert not segments.views(db, 'stone', 's', 6)['earlier_views']


def test_same_frame_refresh_cannot_keep_the_previous_cards_contents(worker):
    old = submit(worker, 1, text='旧陈设')
    card, = commit(worker, old)
    quick = submit(worker, 2, '快看', text='新取景')
    refreshed, = commit(worker, quick, '刷新', target=card)
    assert refreshed['captured'] == 2 and refreshed['text'] == '旧陈设'
    submit(worker, 2, place_relation='changed')
    with worker.store._transaction() as db:
        assert not journal.facts(db, 'stone', 's')
        assert db.execute('select count(*) from field_fact_history').fetchone()[0] == 2
    late = submit(worker, 1.5, text='迟到旧陈设')
    assert not commit(worker, late)


def test_camera_pan_is_not_a_physical_room_claim_and_does_not_copy_the_old_card(worker):
    first = submit(worker, 1, pixels=picture())
    commit(worker, first)
    tell(worker, 2, '这是我家，这是书房。')
    submit(worker, 3, '快看', pixels=picture(flipped=True))
    submit(worker, 3, pixels=picture(flipped=True), scene_relation='uncertain', place_relation='unknown')
    with worker.store._transaction() as db:
        original = field_places.current_visit(db, 'stone', 's', 2)
        assert original['room_name'] == '书房'
        assert segments.active(db, 'stone', 's', 3)['reason'] == '视角中断'
        current = field_places.current_visit(db, 'stone', 's', 3)
        assert original['home'] == current['home'] and not current['room']
        assert not journal.facts(db, 'stone', 's')
        assert not db.execute('select 1 from field_place_relations').fetchone()
        assert not segments.views(db, 'stone', 's', 3)['earlier_views']
        assert db.execute("select count(*) from field_profiles where kind='place'").fetchone()[0] == 2


def test_stationary_background_vetoes_repeated_alerts_not_a_real_change(worker):
    submit(worker, 1, pixels=picture())
    tell(worker, 2, '这是我家，这是书房。')
    submit(worker, 3, '快看', pixels=picture(foreground=True), trigger='突然换场')
    submit(worker, 4, '快看', pixels=picture(foreground=True, light=20), trigger='突然换场')
    submit(worker, 5, pixels=picture(light=35), look={'judgment': '突然换场'})
    submit(worker, 6, pixels=picture(flipped=True), place_relation='same', scene_relation='uncertain')
    submit(worker, 7, pixels=picture(flipped=True), place_relation='changed')
    with worker.store._transaction() as db:
        assert segments.active(db, 'stone', 's', 1)['id'] == segments.active(db, 'stone', 's', 6)['id']
        assert field_places.current_visit(db, 'stone', 's', 6)['room_name'] == '书房'
        assert segments.active(db, 'stone', 's', 7)['reason'] == '换场'
        assert not field_places.current_visit(db, 'stone', 's', 7)['room']


def test_inconclusive_comparison_and_person_priority_do_not_imply_departure(worker):
    submit(worker, 1)
    submit(worker, 2, scene_relation='uncertain', place_relation='unknown')
    submit(worker, 3, '快看', trigger='紧急切换', look={'judgment':'突然换场'})
    with worker.store._transaction() as db:
        assert db.execute('select count(*) from field_place_segments').fetchone()[0] == 1
    submit(worker, 4, '快看', trigger='突然换场')
    submit(worker, 4, place_relation='changed')
    with worker.store._transaction() as db:
        assert db.execute('select count(*) from field_place_segments').fetchone()[0] == 2
        assert segments.active(db, 'stone', 's', 4)['reason'] == '换场'


def test_stream_change_survives_intervening_quick_pass(worker):
    submit(worker, 1, field_stream='one')
    submit(worker, 2, '快看')
    submit(worker, 3, '快看')
    submit(worker, 3, field_stream='two', place_relation='same')
    with worker.store._transaction() as db:
        assert segments.active(db, 'stone', 's', 3)['reason'] == '采集重启'


def test_receipted_members_and_visual_citations_cannot_sneak_across_the_boundary(worker):
    old = submit(worker, 1, '快看', text='前一段画面')
    new = submit(worker, 2, text='本段画面', place_relation='changed')
    mixed = submit(worker, 3, '快看', text='混合材料', evidence=['image-1','image-3'])
    missing = submit(worker, 4, '快看', text='漏引当前', evidence=['image-3'])
    with worker.store._transaction() as db:
        view = journal.snapshot(db, 'stone', 's')
        assert [r['线索'] for r in view['pending']] == ['本段画面']
        assert view['current_view'][0]['frame'] == 'image-4' and not view['current_view'][0]['text']
        assert db.execute('select count(*) from field_inputs where done=0').fetchone()[0] == 4
    card, = commit(worker, {**new, 'members':[new['id'], old['id']]})
    assert json.loads(card['sources']) == [new['id']]
    assert commit(worker, mixed) == [card]
    assert commit(worker, missing) == [card]
    with worker.store._transaction() as db:
        assert not db.execute('select 1 from field_inputs where done=0').fetchone()
        assert db.execute('select input from field_fact_evidence').fetchall()[0][0] == new['id']


def test_independent_observation_wins_for_one_frame(worker):
    quick = submit(worker, 1, '快看', independent_view=True)
    submit(worker, 1, '慢看', text='混合复述', independent_view=False)
    with worker.store._transaction() as db:
        current, = segments.views(db, 'stone', 's', 1)['current_view']
        assert current['independent'] and current['input_id'] == quick['id']


def test_shared_prefix_does_not_ground_previous_furniture():
    item = {'依据性质':'目击', '内容':'边缘有竖条和旧图装饰。'}
    assert journal._ground_scene_text(item, [dict(id=1, source='慢看', text='边缘有竖条。')]) == '边缘有竖条。'


def test_old_place_question_is_not_current_or_recent_but_unrelated_questions_survive(worker):
    row = submit(worker, 1, text='高窗下摆有两张椅子')
    def question(owner, text):
        return dict(操作='待核', 目标='新', 类别='疑问', 对象=owner, 内容=text, 缺口='待确认',
                    依据性质='待核', 实见人体=False, 依据=['E1'], 关联经过=[], 细项={})
    prompts = [question('', '眼前这间有落地窗的房间是谁的空间？'),
               question('', '这是什么地方？高窗下摆有两张椅子，无法确认具体是什么场所。'),
               question('来访者', '房间里的人是谁？'), question('钥匙', '钥匙放在哪里？')]
    with worker.store._transaction(write=True) as db:
        assert journal.commit_field(db, 'stone', 's', {'E1':row}, {}, {'E1':prompts}, 0)
        assert len(journal.facts(db, 'stone', 's')) == 4
        assert '高窗' in journal.pack(field_continuity.recent(db, 'stone', 's', 1)[0])
    submit(worker, 2, scene_relation='new')
    late = submit(worker, 1.5, text='高窗下摆有两张椅子')
    with worker.store._transaction(write=True) as db:
        assert journal.commit_field(db, 'stone', 's', {'E1':late}, {}, {'E1':prompts[:1]}, 1)
        facts = journal.facts(db, 'stone', 's')
        assert {r['owner'] for r in facts} == {'来访者','钥匙'}
        period, _ = field_continuity.recent(db, 'stone', 's', 3)
        assert '高窗' not in journal.pack(period) and '高窗' not in journal.pack(facts)
        assert {entry['对象'] for entry in period['变化'].values()} == {'来访者','钥匙'}
        assert '高窗' in journal.pack(field_continuity.recent(db, 'stone', 's', 1)[0])
        assert not journal.snapshot(db, 'stone', 's')['earlier_views']


def test_place_question_without_a_location_owner_expires_with_its_segment():
    assert segments.is_place_question('', '当前所在的具体地点是什么？')
    assert not segments.is_place_question('', '当前房间里的人是谁？')


def test_final_frame_citation_does_not_hide_the_actual_window(worker):
    submit(worker, 1, text='过去的房间')
    submit(worker, 3, place_relation='changed')
    old = submit(worker, 4, observed_since=1)
    mixed = submit(worker, 5, observation_frames=['image-1', 'image-5'])
    latest = submit(worker, 6, text='本段近处有门窗', observed_since=1, observation_since=6, observation_frames=['image-6'])
    with worker.store._transaction() as db:
        view = journal.snapshot(db, 'stone', 's')
        assert {r['event'] for r in view['pending_refs'].values()} == {'image-3', 'image-6'}
    assert commit(worker, old) == []
    assert commit(worker, mixed) == []
    assert len(commit(worker, latest)) == 1


def test_single_photo_with_an_earlier_note_is_not_a_new_scene_observation(worker):
    submit(worker, 1)
    submit(worker, 2, place_relation='changed')
    row = submit(worker, 3, observation_frames=['image-3'], observation_since=1)
    assert commit(worker, row) == []


def test_quotation_ids_do_not_let_old_scenery_survive_as_events(worker):
    row = submit(worker, 1, text='正对着墙上的柜子。')
    def event(owner, text):
        return dict(操作='新增', 目标='新', 类别='经过', 对象=owner, 内容=text, 缺口='',
                    依据性质='目击', 实见人体=False, 依据=['E1'], 关联经过=[], 细项={})
    with worker.store._transaction(write=True) as db:
        events = [event('E1.1', '镜头正对着墙上的柜子。'), event('来访者', '来访者正在回应。')]
        assert journal.commit_field(db, 'stone', 's', {'E1':row}, {}, {'E1':events}, 0)
        assert len(journal.facts(db, 'stone', 's')) == 2
    submit(worker, 2, place_relation='changed', text='回到门口。')
    with worker.store._transaction() as db:
        assert [r['owner'] for r in journal.facts(db, 'stone', 's')] == ['来访者']
        period, _ = field_continuity.recent(db, 'stone', 's', 3)
        assert '柜子' not in journal.pack(period)
        assert '来访者' in journal.pack(period)


def test_naming_an_actor_cannot_validate_an_event_from_a_mixed_place_caption(worker):
    submit(worker, 1, text='上一处有一扇门')
    submit(worker, 2, text='另一处房间', place_relation='changed')
    row = submit(worker, 3, text='前面的门通向入口', observation_since=1, observation_frames=['image-3'])
    claimed = dict(操作='新增', 目标='新', 类别='经过', 对象='深色上衣者', 内容='此人经门走进入口',
                   缺口='', 依据性质='待核', 实见人体=False, 依据=['E1'], 关联经过=[], 细项={})
    with worker.store._transaction(write=True) as db:
        assert journal.commit_field(db, 'stone', 's', {'E1':row}, {}, {'E1':[claimed]}, 0)
        assert not journal.facts(db, 'stone', 's')
        receipt = db.execute('select receipt from field_inputs where id=?', (row['id'],)).fetchone()[0]
        assert '跨段' in receipt
