"""Trace admission, promotion and reversals in a temporary journal with synthetic pixels."""
import pytest

from jshi.situation import field_experience as experience, field_journal as journal, field_places
from jshi.situation import place_recall, place_segments as segments, place_view_audit
from tests.test_place_archive_evidence import observe, version, SUBJECT, SCENE
from tests.test_place_recall_independence import picture
from tests.test_place_segments import played, see, tell
from tests.test_field_speaker_attribution import engine
from jshi.situation.store import SituationStore


@pytest.fixture
def store(tmp_path):
    value = SituationStore(tmp_path / 'isolated.db')
    with value._transaction(write=True) as db:
        journal.initialize(db)
    return value


def active(db):
    return {(r['profile'], r['frame']) for r in place_view_audit.references(db, SUBJECT) if not r['reasons']}


def room(db, anchor='study'):
    target = field_places.new_unit(db, SUBJECT, category='房间', anchor=anchor)
    field_places.bind(db, SUBJECT, target, '书房' if anchor == 'study' else '客厅', [1])
    return target


def confirm(db, ident, target, statement=2):
    observe(db, statement, text='这里是书房。', source='交谈陈述')
    return segments.attach(db, SUBJECT, [ident], target, reason='现场自述', basis=[ident, statement])


@pytest.mark.parametrize('cached', [False, True])
def test_guess_cannot_add_picture_or_even_merge_an_identical_fact_until_confirmed(store, cached):
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1, extra=dict(recognized_unit='study', unit_name='书房', place_recall='matched', cached=cached))
        db.execute("insert into field_experiences(profile,category,content,basis) values(?,'概况',?,'[]')",
                   (target, SCENE))
        segments.recognize(db, SUBJECT, 1, 'study')
        version(db, [1])
    experience.review(store, SUBJECT, lambda *a, **kw: pytest.fail('unconfirmed guess reached archive'))
    with store._transaction(write=True) as db:
        assert db.execute('select status from field_review_items').fetchone()[0] == '待补证'
        assert db.execute('select basis from field_experiences').fetchone()[0] == '[]'
        assert not db.execute('select 1 from field_place_views').fetchone()
        assert segments.owner(db, SUBJECT, 1)['tentative']
        assert not segments.eligible(db, SUBJECT, 1, target)
        confirmed = confirm(db, 1, target)
        assert not segments.owner(db, SUBJECT, 1)['tentative']
        assert db.execute('select status from field_review_items').fetchone()[0] == '待处理'
        assert active(db) == {(target, 'private-frame-1')}
    experience.review(store, SUBJECT, lambda *a, **kw: {'V1':[dict(操作='沿用', 依据=['V1'])]})
    with store._transaction(write=True) as db:
        assert db.execute('select status from field_review_items').fetchone()[0] == '已沿用'
        assert db.execute('select basis from field_experiences').fetchone()[0] == '[]'
        assert active(db) == {(target, 'private-frame-1')}
        segments.undo(db, SUBJECT, confirmed, '撤回此次介绍')
        assert segments.owner(db, SUBJECT, 1)['tentative']
        assert not active(db)
        assert place_recall.image(db, SUBJECT, 'private-frame-1')


@pytest.mark.parametrize('during_review', [False, True])
def test_unassigned_view_reopens_once_on_confirmation_even_during_review(store, during_review):
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1)
        version(db, [1])

    def unassigned(prompt, *, material, response_schema):
        assert not material['档案']
        if during_review:
            with store._transaction(write=True) as db:
                confirm(db, 1, target)
        return {'V1':[dict(操作='沿用', 依据=['V1'])]}

    def update(prompt, *, material, response_schema):
        assert material['原描述']['E1']['已关联档案'] == ['L1']
        return {'V1':[dict(操作='新增', 档案='L1', 目标='新', 类别='概况', 内容=SCENE, 依据=['V1'])]}

    def unexpected(*args, **kwargs):
        pytest.fail('review repeated without new evidence')

    experience.review(store, SUBJECT, unassigned)
    if not during_review:
        experience.review(store, SUBJECT, unexpected)
        with store._transaction(write=True) as db:
            assert db.execute('select status from field_review_items').fetchone()[0] == '待补证'
            confirm(db, 1, target)
    with store._transaction() as db:
        assert db.execute('select status from field_review_items').fetchone()[0] == '待处理'
        assert not db.execute('select 1 from field_experiences').fetchone()
    experience.review(store, SUBJECT, update)
    experience.review(store, SUBJECT, unexpected)
    with store._transaction() as db:
        assert db.execute('select status from field_review_items').fetchone()[0] == '已新增'
        entry, = experience.profile_entries(db, target)
        assert entry['content'] == SCENE and entry['basis'] == '[1]'


def test_speech_may_correct_guess_and_review_can_move_and_restore_confirmed_reference(store):
    with store._transaction(write=True) as db:
        old, actual = room(db, 'living'), room(db)
        observe(db, 1)
        segments.recognize(db, SUBJECT, 1, 'living')
        confirmed = confirm(db, 1, actual)
        assert active(db) == {(actual, 'private-frame-1')}
        segments.recognize(db, SUBJECT, 1, 'living')  # Late, stale model response.
        assert segments.owner(db, SUBJECT, 1)['room'] == actual
        assert active(db) == {(actual, 'private-frame-1')}
        moved = segments.revise(db, SUBJECT, confirmed, old, [1, 2], '复核归属更正')
        assert active(db) == {(old, 'private-frame-1')}
        segments.undo(db, SUBJECT, moved, '撤销本次复核')
        assert active(db) == {(actual, 'private-frame-1')}
        db.execute('create table if not exists withdrawn_frames(subject text,frame text)')
        db.execute("insert into withdrawn_frames values('stone','private-frame-1')")
        assert not active(db)


def test_answer_adds_only_the_asked_view_and_no_duplicate_room_or_picture(tmp_path):
    worker = engine(tmp_path, None)
    worker.original = lambda subject, frame: picture(top=frame == 'f5')
    see(worker, 1)
    played(worker, 2)
    see(worker, 3)
    tell(worker, 4, '书房。')
    see(worker, 5, place_relation='same')
    tell(worker, 6, '这是书房。')
    see(worker, 7, place_relation='same')
    tell(worker, 8, '这是书房。')
    with worker.store._transaction() as db:
        target, = db.execute("select id from field_profiles where kind='place'").fetchall()
        assert active(db) == {(target[0], 'f1'), (target[0], 'f5')}
        assert not db.execute('select 1 from field_experiences').fetchone()


def test_late_pixels_can_be_learned_during_text_reuse(store):
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1, color=None)
        confirm(db, 1, target)
        assert not active(db)
        journal.save_pixels(db, SUBJECT, {'private-frame-1': picture()})
        version(db, [1])
    experience.review(store, SUBJECT, lambda *a, **kw: {'V1':[dict(操作='沿用', 依据=['V1'])]})
    with store._transaction() as db:
        assert active(db) == {(target, 'private-frame-1')}
        assert not db.execute('select 1 from field_experiences').fetchone()


def test_recovered_legacy_guess_and_conflicting_frames_do_not_pollute_clean_peer_views(store):
    with store._transaction(write=True) as db:
        target, other = room(db), room(db, 'living')
        observe(db, 1, extra={'recognized_unit':'study', 'unit_name':'书房'})
        observe(db, 2, color='blue')
        observe(db, 3, color='red')
        db.execute('delete from field_place_observations')
        rows = db.execute('select * from field_inputs order by id').fetchall()
        place_recall.remember(db, target, SUBJECT, rows)
        place_recall.remember(db, other, SUBJECT, rows[1:2])
        db.executemany("insert into field_experiences(profile,category,content,basis) values(?,'概况',?,?)",
                       [(target, '旧猜测', '[1]'), (target, '归属冲突', '[2]'), (target, '可靠', '[3]')])
        assert [r['content'] for r in experience.profile_entries(db, target)] == ['可靠']
        assert active(db) == {(target, 'private-frame-3')}
        assert db.execute('select count(*) from field_place_views').fetchone()[0] == 4


@pytest.mark.parametrize('same_profile', [True, False])
def test_unverified_copy_does_not_block_new_independently_confirmed_pixels(store, same_profile):
    with store._transaction(write=True) as db:
        actual = room(db)
        old = actual if same_profile else room(db, 'living')
        observe(db, 1, extra={'recognized_unit': 'study' if same_profile else 'living'})
        db.execute('delete from field_place_observations where input_id=1')
        place_recall.remember(db, old, SUBJECT, db.execute('select * from field_inputs where id=1'))
        assert not active(db)
        observe(db, 2)
        confirm(db, 2, actual, statement=3)
        assert active(db) == {(actual, 'private-frame-2')}
        assert place_recall.image(db, SUBJECT, 'private-frame-1')


def test_eligible_history_can_be_read_but_never_as_a_current_sighting(store):
    from jshi.situation.place_read import field_for_question
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1, text='旧房间有红灯')
        confirm(db, 1, target)
        observe(db, 3, text='只有木门', color='red')
        segments.recognize(db, SUBJECT, 3, 'study')
        version(db, [3])
        db.executemany("insert into field_experiences(profile,category,content,basis) values(?,'概况',?,?)",
                       [(target, '旧房间有红灯', '[1]'), (target, '暂认的木门', '[3]')])
    state = store.current(SUBJECT, 's')['field_state']
    assert '旧房间有红灯' in str(state['experience']) and '暂认的木门' not in str(state['experience'])
    projected, reading = field_for_question(state, 'current', 'private-frame-3')
    assert not projected['experience'] and '红灯' not in str(reading)
    with store._transaction(write=True) as db:
        db.execute("delete from field_frames where frame='private-frame-1'")
    assert not store.current(SUBJECT, 's')['field_state']['experience']


def test_late_pixels_supplement_the_exact_confirmed_original_without_a_text_job(store):
    from jshi.situation.place_admission import arrivals
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1, color=None)
        confirm(db, 1, target)
        observe(db, 3, color=None)
        segments.recognize(db, SUBJECT, 3, 'study')
        frames = {'private-frame-1': picture(), 'private-frame-3': picture(top=True)}
        journal.save_pixels(db, SUBJECT, frames)
        arrivals(db, SUBJECT, frames)
        assert active(db) == {(target, 'private-frame-1')}


def test_suspended_reference_is_available_only_for_investigation_and_does_not_promote_previous_view(store):
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1)
        observe(db, 2, color='red')
        confirmed = confirm(db, 2, target, statement=3)
        segments.revise(db, SUBJECT, confirmed, None, [2], '原图归属待核查')
        views = segments.views(db, SUBJECT, 's', 4)
        assert not views['current_view']
        assert views['earlier_views'][0]['input_id'] == 1
        assert not active(db)
        assert place_recall.image(db, SUBJECT, 'private-frame-2')
        assert db.execute("select json_extract(originals, '$[0].investigation') from field_place_evidence").fetchone()[0]


def test_pre_upgrade_snapshot_keeps_original_guess_provisional_before_and_after_migration(store):
    with store._transaction(write=True) as db:
        target = room(db)
        observe(db, 1)
        segments.recognize(db, SUBJECT, 1, 'study')
        records = db.execute('select * from field_inputs').fetchall()
        place_recall.remember(db, target, SUBJECT, records)
        db.execute('alter table field_place_assignments drop column tentative')
        assert not active(db)
        segments.initialize(db)
        assert segments.owner(db, SUBJECT, 1)['tentative']
        assert not active(db)
        confirm(db, 1, target)
        assert active(db) == {(target, 'private-frame-1')}
