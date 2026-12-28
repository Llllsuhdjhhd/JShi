"""An independent weak match after a tracking break is useful, but cannot join two people."""

import json

import pytest

from jshi.situation import field_archive, field_journal as journal, field_tracks
from jshi.vision.people import current_tracks
from tests.test_field_speaker_attribution import engine
from tests.test_field_tracker_measurements import _measurement, _settle_pending


def observation(at, start, track, *, weak=False):
    data = _measurement(at, at)
    body, seg = data['tracks'][0], data['segments'][0]
    body.update(track=track, segment_start=start)
    seg.update(track=track, start=start, frames=[str(at)])
    seg['from'] = start
    if weak:
        data['owners'] = {}
        body.update(identity_status='candidate', identity_evidence=[])
        seg.update(confirmed_owner=None, candidate_owner='OBJ-A', identity_pending=True)
    return data


@pytest.mark.parametrize(('track', 'withdrawn'), [(1, False), (1, True), (2, True)])
def test_new_weak_view_keeps_separate_history_until_direct_match(tmp_path, track, withdrawn):
    def unexpected(*a, **kw):
        pytest.fail('A single clean, measured presence is a local update')

    worker = engine(tmp_path, unexpected)

    def deliver(at, start, number, *, weak=False):
        data = observation(at, start, number, weak=weak)
        worker.submit('stone', 'visit', '人物', str(at), at, data)
        facts = _settle_pending(worker)
        visible, = [f for f in facts if journal.visible_person(f)]
        return visible, [f for f in facts if not journal.visible_person(f)]

    first, _ = deliver(10, 10, 1)
    if withdrawn:
        prior, _ = deliver(12, 10, 1, weak=True)
        assert not journal._saved_visual_identity(prior)
        assert '小林' not in prior['text']
    else:
        prior = first
    candidate, hidden = deliver(20, 18, track, weak=True)
    assert candidate['id'] != first['id'] and candidate['first_seen'] == 20
    assert len(hidden) == 1 and hidden[0]['id'] == first['id']
    assert hidden[0]['last_seen'] == prior['last_seen']
    assert json.loads(hidden[0]['details'])['在场'] == '暂不可见'
    assert not journal._saved_visual_identity(candidate)
    assert not journal._binding_owner(json.loads(candidate['track_binding']))
    assert json.loads(candidate['details'])['身份'] == '待核（候选小林）'
    header = journal.clarity_header({'facts': {'F1': hidden[0], 'F2': candidate}})
    assert '1人待核' in header and '小林' not in header
    repeated, _ = deliver(22, 18, track, weak=True)
    assert repeated['id'] == candidate['id'] and repeated['last_seen'] == 22
    with worker.store._transaction(write=True) as db:
        field_archive.enroll(db, 'stone')
        assert not db.execute('select 1 from field_review_items where fact=? and status=?',
                              (candidate['id'], '待处理')).fetchone()
        other = {'state': '待核', 'segment': observation(23, 23, track, weak=True)['segments'][0]}
        assert journal._find_matching_person(db, 'stone', 'visit', {
            '对象': candidate['owner'], '轨迹对应': other, '细项': {'在场': '可见'}}, []) is None
    restored, old = deliver(24, 24, 1)
    assert journal._saved_visual_identity(restored) == '小林' and restored['id'] == first['id']
    assert old[0]['id'] == candidate['id'] and not journal._saved_visual_identity(old[0])
    assert old[0]['last_seen'] == 22
    following, _ = deliver(25, 24, 1)
    assert following['id'] == first['id'] and following['last_seen'] == 25


@pytest.mark.parametrize('case', ['stale', 'different', 'overlap', 'camera', 'disputed', 'authority', 'multiple'])
def test_candidate_cannot_inherit_unrelated_identity_or_old_face(case):
    old = observation(10, 10, 1)['segments'][0]
    fact = {'kind': '人物现况', 'captured': 10, 'owner': '小林', 'details': '{}',
            'track_binding': json.dumps({'state': '本段对应', 'segment': old})}
    m = observation(20, 18, 2, weak=True)
    p, seg = m['tracks'][0], m['segments'][0]
    if case == 'stale':
        p['identity_at'] = 19
    elif case == 'different':
        p['object_id'] = seg['candidate_owner'] = 'OBJ-B'
    elif case == 'overlap':
        seg['start'] = p['segment_start'] = 9
    elif case == 'camera':
        seg['run'] = 'other'
    elif case == 'disputed':
        seg['conflict'] = True
    elif case == 'authority':
        m['owners'] = {'OBJ-A': '小林'}
    elif case == 'multiple':
        m['tracks'].append(dict(p, track=3))
    assert not field_tracks.confirmed_presence(
        {'E1': {'source': '人物', 'captured': 20}}, {'E1': m}, {'F1': fact})


def test_retired_unnamed_crossing_cannot_survive_new_measurement():
    old = {'track': 1, 'presence': 'not_seen', 'identity_status': 'conflict',
           'last_seen': 14, 'conflicted_at': 16}
    now = observation(16, 16, 2)['tracks'][0]
    sample = [old, now]
    assert current_tracks(sample, 16) == [now]
    assert sample == [old, now]
    follow = dict(now, last_seen=18)
    assert current_tracks([old, follow], 18) == [follow]
    for disputed in (dict(old, disputed_frames=['previous']), dict(old, withheld_object_id='OBJ-A'),
                     dict(old, conflicted_at=17), dict(old, presence='present')):
        assert current_tracks([disputed, follow], 18) == [disputed, follow]
    assert old in current_tracks([old, dict(follow, identity_at=14)], 18)


def test_only_same_frame_body_and_face_can_be_resolved_together():
    before = observation(10, 10, 1)
    before.update(material_id='10:track:', owners={})
    before['tracks'][0].update(identity_status='conflict', object_id='', identity_evidence=[])
    before['segments'][0].update(confirmed_owner=None, conflict=True)
    after = dict(observation(10, 10, 1), material_id='10:identity:10')
    batch = {f'E{i}': {'id': i, 'source': '人物', 'captured': 10} for i in (2, 1)}
    result = field_tracks.confirmed_presence(batch, {'E1': before, 'E2': after}, {})
    assert result['E1'][0]['操作'] == '不写'
    assert result['E2'][0]['轨迹对应']['visual_owner'] == 'OBJ-A'
    for update in (dict(before, trigger='重新核对'), dict(before, sample_frame='other'),
                   dict(before, capture_id='other'), dict(before, owners={'OBJ-B': '小陈'})):
        assert not field_tracks.confirmed_presence(batch, {'E1': update, 'E2': after}, {})


@pytest.mark.parametrize('outage', [False, True])
def test_same_frame_face_can_withdraw_cached_positive_without_renewing_it(tmp_path, outage):
    worker = engine(tmp_path, lambda *a, **kw: pytest.fail('Same-frame update should settle locally'))
    worker.submit('stone', 'visit', '人物', '10', 10, _measurement(10))
    first, = _settle_pending(worker)
    carried = dict(_measurement(12, 10), material_id='12:track:')
    weak = dict(observation(12, 10, 1, weak=True), material_id='12:identity:12')
    weak['tracks'][0].update(identity_at=10, identity_pending=True)
    for data in (carried, weak):
        worker.submit('stone', 'visit', '人物', '12', 12, data)
    if outage:
        with worker.store._transaction() as db:
            row, = field_tracks.local_during_outage(db, 13)[2]
        assert len(row['members']) == 2
        assert field_tracks.settle_local_presence(worker.store, row, 13)
        with worker.store._transaction() as db:
            assert not db.execute('select 1 from field_inputs where done=0').fetchone()
            pending, = journal.facts(db, 'stone', 'visit')
    else:
        pending, = _settle_pending(worker)
    assert pending['id'] == first['id'] and pending['last_seen'] == 12
    assert not journal._saved_visual_identity(pending)
    assert json.loads(pending['details'])['身份'] == '待核（候选小林）'
    with worker.store._transaction() as db:
        rows = db.execute('select meta, receipt from field_inputs where captured=12 order by id').fetchall()
    before, after = rows
    assert json.loads(before['receipt'])[0]['操作'] == '不写'
    assert json.loads(after['meta'])['tracks'][0]['identity_at'] == 10
