"""A body track, the face in a crop and the speaker are different evidence."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jshi.situation import field_journal as journal, field_tracks
from jshi.situation.field import PEOPLE
from jshi.vision import trajectory
from tests.test_field_speaker_attribution import engine, inputs, person, seed_visual, spoken
from tests.test_field_tracker_measurements import _measurement, _settle_pending
from tests.test_fixed_room_and_people_pipeline import _person_camera


def hit(face, owner=''):
    return [{'track': 1, 'face': face, 'object_id': owner, 'score': .799, 'box': [.1, .2, .3, .5]}]


def test_lone_walkthrough_keeps_only_a_short_hint_and_preserves_raw_anonymous_hit(tmp_path, monkeypatch):
    def measure(i, compare_only):
        assert compare_only
        return hit('F1', 'OBJ-lux') if i in (0, 21) else hit('F5')

    worker, submit, frames = _person_camera(tmp_path, measure)
    try:
        first, = submit(0)
        item = SimpleNamespace(subject='stone', captured=first['last_seen'], frame=frames[0])
        trajectory.record(worker.store, item, frames[0], [first])
        assert first['identity_status'] == 'confirmed'
        current, = submit(8)  # Four seconds later, the old unbound F5 wins.
        assert current['identity_status'] == 'candidate' and current['object_id'] == 'OBJ-lux'
        assert current['identity_at'] == first['identity_at'] and not current['identity_evidence']
        assert not current['conflicted_at']
        evidence, = worker.store.evidence(frames[8], 'stone')
        face, = evidence['result']['faces']
        assert face['face'] == 'F5' and not face['object_id'] and not face.get('track_disagreement')
        item.captured, item.frame = current['last_seen'], frames[8]
        trajectory.record(worker.store, item, frames[0], [current])
        segment, = trajectory.read(worker.store, 'stone', frames[8], since=first['last_seen'])['segments']
        assert segment['identity_pending'] and not segment['confirmed_owner'] and not segment['conflict']
        assert segment['candidate_owner'] == 'OBJ-lux'
        monkeypatch.setattr(worker.store, 'known_visual_names', lambda: {'OBJ-lux': 'lux'})
        summary = trajectory.compact_summary(worker.store, 'stone', frames[8], since=first['last_seen'])
        assert '候选:lux' in summary and '已确认' not in summary and 'OBJ-' not in summary
        assert not journal._visual_identity({'state': '本段对应', 'segment': segment},
                                            previous={'称呼': 'lux', '状态': '已确认'})
        assert submit(16)[0]['identity_status'] == 'candidate'
        stale, = worker.snapshot('stone', 'browser', 'camera', first['last_seen'] + 10)['result']
        assert stale['identity_status'] == 'unknown' and not stale['object_id']
        expired, = submit(20)
        assert not expired['object_id'] and not expired['identity_evidence']
        restored, = submit(21)
        assert restored['identity_status'] == 'confirmed' and restored['identity_evidence'] == [frames[21]]
    finally:
        worker.close()


def test_familiar_unbound_hit_does_not_hide_a_new_weak_match_or_block_confirmation(tmp_path):
    def measure(i, compare_only):
        if i == 0:
            return hit('F5')
        if i == 1:
            return [dict(hit('F1', 'OBJ-lux')[0], ambiguous=True)]
        return hit('F1', 'OBJ-lux')

    worker, submit, frames = _person_camera(tmp_path, measure)
    try:
        assert submit(0)[0]['identity_status'] == 'familiar'
        weak, = submit(1)
        assert weak['identity_status'] == 'candidate' and weak['object_id'] == 'OBJ-lux'
        assert not weak['identity_evidence']
        confirmed, = submit(2)
        assert confirmed['identity_status'] == 'confirmed' and confirmed['identity_evidence'] == [frames[2]]
    finally:
        worker.close()


def test_unbound_number_does_not_disable_real_owner_disputes(tmp_path):
    def measure(i, compare_only):
        return (hit('F1', 'OBJ-lux'), hit('F5'), hit('F8', 'OBJ-luguang'))[i]

    worker, submit, frames = _person_camera(tmp_path, measure)
    try:
        submit(0)
        assert submit(1)[0]['identity_status'] == 'candidate'
        conflicted, = submit(2)
        assert conflicted['identity_status'] == 'conflict' and not conflicted['object_id']
        assert conflicted['withheld_object_id'] == 'OBJ-lux'
        assert conflicted['disputed_frames'] == [frames[0]]
    finally:
        worker.close()


def test_new_person_or_reused_track_drops_hint(tmp_path):
    def measure(i, compare_only):
        return hit('F1', 'OBJ-lux') if i in (0, 4) else hit('F5') if i in (1, 5) else []

    worker, submit, _ = _person_camera(tmp_path, measure)
    try:
        submit(0)
        assert submit(1)[0]['identity_status'] == 'candidate'
        assert not any(p['object_id'] for p in submit(2, (1, 2)))
        assert not submit(3)[0]['object_id']
        submit(4)
        assert submit(5)[0]['identity_status'] == 'candidate'
        submit(6, ())
        reused = submit(7)[0]
        assert not reused['object_id'] and not reused.get('identity_pending')
    finally:
        worker.close()


def test_weak_speaker_is_context_only_not_a_named_statement_or_a_profile_claim(tmp_path):
    seen = []

    def ask(prompt, *, material, response_schema):
        seen.append(material)
        return {'E1': [person('lux', 称呼='陆兴', 称呼来源='自述', 内容='lux自称陆兴。', 接续前段='无')],
                **{k: [{'操作': '不写', '依据': [k]}] for k in material['新材料'] if k != 'E1'}}

    worker = engine(tmp_path, ask)
    tentative = spoken(1, 'lux', '我叫陆兴。', 'provisional')
    tentative = replace(tentative, speaker=replace(tentative.speaker, method='jev_attribution'))
    mixed = replace(spoken(2, 'lux', '两人重叠。', 'provisional'), overlap=True)
    rejected = spoken(3, 'luguang', '已撤销身份。', 'provisional')
    worker.record_dialogue_turn('stone', 's', 'walk', 5, utterances=(tentative, mixed, rejected))
    worker.profile_repo.update_status('OBJ-luguang', 'rejected')
    rows = inputs(worker)
    assert json.loads(rows[0]['meta'])['speaker_candidate'] == 'OBJ-lux'
    assert 'speaker_candidate' not in json.loads(rows[1]['meta'])
    for row in rows:
        meta = json.loads(row['meta'])
        assert not journal.statement_speaker(meta) and not meta['owners'] and not meta['speaker_object']
        assert row['text'].startswith('对方说：')
    worker._settle('stone', rows)
    material, = seen
    assert 'OBJ-' not in str(material) and 'input-' not in str(material)
    evidence = material['新材料']
    assert all(item['发言归属'] == '待核' for item in evidence.values())
    assert evidence['E1']['发言候选'] == {'称呼': 'lux', '限制': '仅供衔接，不证明发言或画面归属'}
    assert '发言候选' not in evidence['E2'] and '发言候选' not in evidence['E3']
    with worker.store._transaction() as db:
        assert not db.execute('select * from field_identity_claims').fetchall()
        assert not journal.facts(db, 'stone', 's')


def test_candidate_update_retracts_visual_confirmation_on_existing_card(tmp_path):
    worker = engine(tmp_path, None)
    seed_visual(worker)
    segment = {'start': 10, 'run': 'front', 'track': 1, 'from': 10, 'to': 14,
               'confirmed_owner': None, 'identity_pending': True}
    worker.submit('stone', 's', '人物', 'next', 14, {PEOPLE: '同轨迹，身份候选 lux', 'segments': [segment]})
    row, = inputs(worker)
    with worker.store._transaction(write=True) as db:
        old, = journal.facts(db, 'stone', 's')
        assert journal._saved_visual_identity(dict(old)) == 'lux'
        item = person('lux', 操作='刷新', 目标='F1', 实见人体=True, 依据性质='识别结果')
        journal.commit_field(db, 'stone', 's', {'E1': row}, {'F1': dict(old)}, {'E1': [item]}, 1)
        updated, = journal.facts(db, 'stone', 's')
        assert not journal._saved_visual_identity(dict(updated))
        assert json.loads(updated['details'])['身份'] == '待核'
        assert '1人待核' in journal.clarity_header({'facts': {'F1': updated}})

    def recheck(owner, checked):
        meta = _measurement(16, checked)
        meta['owners'] = {owner: 'lux'}
        meta['tracks'][0]['object_id'] = owner
        meta['segments'][0].update(run='front', confirmed_owner=owner)
        return field_tracks.confirmed_presence({'E1': {'source': '人物', 'captured': 16}},
                                               {'E1': meta}, {'F1': updated})

    assert not recheck('OBJ-lux', 10) and not recheck('OBJ-luguang', 16)
    restored, = recheck('OBJ-lux', 16)['E1']
    assert restored['目标'] == 'F1' and restored['轨迹对应']['visual_owner'] == 'OBJ-lux'


@pytest.mark.parametrize('change', ['echo', 'second_face', 'crossing', 'strong', 'two_raw', 'lateral'])
def test_brief_weak_duplicate_must_not_start_a_crossing(tmp_path, change):
    from tests.test_fixed_room_and_people_pipeline import picture

    worker, submit, _ = _person_camera(tmp_path, lambda i, compare_only: hit('F1', 'A') if not i else [])
    try:
        first, = submit(0)
        if change == 'second_face':
            worker.faces.modules['face'].analyze = lambda image, subject: {'faces': [], 'multiple_faces': True}
        body = {'class': 'person', 'track': 1, 'box': first['box'], 'confidence': .788}
        extra = {'class': 'person', 'track': 2, 'box': [.09, .53, .39, .9], 'confidence': .23}
        if change == 'crossing':
            extra['box'] = [.12, .1, .4, .9]
        if change == 'lateral':
            extra['box'] = [.19, .53, .49, .9]
        if change == 'strong':
            extra['confidence'] = .67

        def observe(index):
            at = first['last_seen'] + index * 2
            image = picture((40, 40, index))
            frame = worker.store.add_frame('stone', image, at, 'browser', capture_id='camera')
            item = SimpleNamespace(subject='stone', source='browser', clock={'capture_id': 'camera'},
                                   captured=at, frame=frame, image=image)
            worker.tracked(item, [body, extra], 2 if change == 'two_raw' else 1)
            worker.executor.submit(lambda: None).result(timeout=2)
            assert not worker.store.errors('stone')
            return worker.snapshot('stone', 'browser', 'camera', at)['result']

        samples = observe(1)
        if change == 'echo':
            for held in (samples, observe(2)):
                one, = held
                assert one['identity_status'] == 'confirmed'
                assert one['identity_at'] == first['identity_at']
            samples = observe(3)  # A persistent second box must be reviewed.
        assert samples[0]['identity_status'] == 'conflict'
        assert not samples[0]['object_id']
    finally:
        worker.close()


def test_two_different_anonymous_clusters_do_not_dispute_ownership(tmp_path):
    worker, submit, frames = _person_camera(tmp_path, lambda i, compare_only: hit(f'F{i}'))
    try:
        submit(0)
        last, = submit(1)
        assert last['identity_status'] == 'familiar' and not last['object_id']
        assert last['identity_evidence'] == [frames[1]]
    finally:
        worker.close()


def test_inconclusive_face_weakens_but_cannot_renew_the_last_direct_measurement(tmp_path):
    def measure(i, compare_only):
        return hit('F1', 'A') if not i else [{**hit('')[0], 'ambiguous': True}]

    worker, submit, _ = _person_camera(tmp_path, measure)
    try:
        first, = submit(0)
        for i in (8, 16):
            weak, = submit(i)
            assert weak['identity_status'] == 'candidate' and weak['object_id'] == 'A'
            assert weak['identity_at'] == first['identity_at'] and not weak['identity_evidence']
        last, = submit(20)
        assert not last['object_id'] and last['identity_status'] == 'unknown'
    finally:
        worker.close()


def test_delayed_batch_cannot_restore_old_face_and_candidate_expires_locally(tmp_path):
    def no_cloud(*a, **kw):
        raise AssertionError('A measured change on this same track should settle locally')

    worker = engine(tmp_path, no_cloud)

    def track(at, event, status):
        m = _measurement(at, checked=at)
        if status != 'confirmed':
            m['owners'] = {}
            m['tracks'][0].update(identity_status=status, identity_pending=True, identity_evidence=[],
                                  identity_at=10 if status == 'candidate' else None,
                                  object_id='OBJ-A' if status == 'candidate' else '')
            m['segments'][0].update(confirmed_owner=None, identity_pending=True)
            if status == 'candidate':
                m['segments'][0]['candidate_owner'] = 'OBJ-A'
        worker.submit('stone', 'visit', '人物', event, at, m)
        fact, = _settle_pending(worker)
        return fact

    first = track(10, 'first', 'confirmed')
    weak = track(14, 'weak', 'candidate')
    assert weak['id'] == first['id'] and not journal._saved_visual_identity(weak)
    assert json.loads(weak['details'])['身份'] == '待核（候选小林）'
    worker.submit('stone', 'visit', '慢看', 'lag', 15, {PEOPLE: '小林仍可见。'})
    row, = inputs(worker)
    old = _measurement(12)['segments'][0]
    item = person('小林', 操作='刷新', 目标='F1', 实见人体=True, 依据性质='目击',
                  轨迹对应={'state': '本段对应', 'segment': old, 'visual_owner': 'OBJ-A', 'reason': '旧图。'})
    with worker.store._transaction(write=True) as db:
        assert journal.commit_field(db, 'stone', 'visit', {'E1': row}, {'F1': weak}, {'E1': [item]}, 2)
        current, = journal.facts(db, 'stone', 'visit')
        assert current['last_seen'] == 14 and not journal._saved_visual_identity(current)
        assert json.loads(current['track_binding'])['segment']['to'] == 14
        action, = json.loads(db.execute('select changes from field_versions where version=3').fetchone()[0])
        assert action['处置'] == '补记当时' and action['时刻'] == 12
    expired = track(20, 'expired', 'unknown')
    assert expired['id'] == first['id'] and json.loads(expired['details'])['身份'] == '待核'
    assert not json.loads(expired['track_binding'])['segment'].get('candidate_owner')
    # The track callback and its face comparison can share the same frame time.
    current = track(20, 'face', 'confirmed')
    assert current['id'] == first['id'] and journal._saved_visual_identity(current) == '小林'


def test_outage_settles_only_latest_eligible_measurement_and_keeps_cloud_work(tmp_path, monkeypatch):
    def no_cloud(*a, **kw):
        pytest.fail('No model during a provider outage')

    worker = engine(tmp_path, no_cloud)
    monkeypatch.setattr('jshi.situation.environment.time', lambda: 25)
    worker.field_retry = 85

    def send(frame, at, *, multiple=False, past=False):
        m = _measurement(at, at)
        if multiple:
            m['tracks'].append({**m['tracks'][0], 'track': 2})
        if past:
            m['tracks'].append({'track': 2, 'presence': 'not_seen', 'identity_status': 'conflict',
                                'last_seen': at - 2})
            m['conflicts'] = ['T2']
            m['segments'][0]['start'] = m['tracks'][0]['segment_start'] = at
            m['tracks'][0]['before_crossing'] = {'object_id': 'OBJ-A'}
        worker.submit('stone', 'visit', '人物', frame, at, m)

    worker.submit('stone', 'visit', '交谈陈述', 'speech:pending', 9,
                  {PEOPLE: '我希望你记住', 'speaker_words': '我希望你记住'})
    send('first', 10)
    job, _ = worker._next('field')
    assert job[2][0]['local_presence']
    # A second person appears before the worker gets the transaction.
    send('multiple', 11, multiple=True)
    worker._settle(job[1], job[2])
    with worker.store._transaction() as db:
        assert not journal.facts(db, 'stone', 'visit')
    assert worker._next('field') == (None, 60)
    for frame, at, past in [('alone', 12, False), ('rechecked', 19, True)]:
        send(frame, at, past=past)
        job, _ = worker._next('field')
        assert job[2][0]['event'] == frame and job[2][0]['local_presence']
        worker._settle(job[1], job[2])
        assert worker._next('field') == (None, 60)
        with worker.store._transaction() as db:
            fact, = journal.facts(db, 'stone', 'visit')
            assert journal._saved_visual_identity(fact) == '小林' and fact['last_seen'] == at
    assert [r['event'] for r in inputs(worker)] == ['speech:pending', 'first', 'multiple']


def test_camera_reconciliation_is_scoped_to_a_named_track_and_never_answers_who_spoke(tmp_path):
    worker = engine(tmp_path, None)
    item = {'细项': {}, '内容': '灰衣人与小林是同一人吗？', '对象': '灰衣人', '缺口': ''}
    segment = _measurement(12)['segments'][0]
    labels = {'OBJ-A': '小林'}
    with worker.store._transaction(write=True) as db:
        def check(seg, question=item):
            meta = {'aligned_path': {'segments': [seg] if seg else []}}
            cited = [{'source': '慢看', 'meta': json.dumps(meta)}]
            return journal._camera_check(db, 'stone', 's', question, cited, labels, 15)

        assert check(segment)
        assert not check(segment, dict(item, 缺口='说话人待确认'))
        assert not check(segment, dict(item, 内容='照片里的灰衣人与小林是同一人吗？'))
        assert not check(dict(segment, conflict=True))
        anonymous = dict(segment, confirmed_owner=None)
        assert not check(anonymous)
        db.execute("""insert into field_inputs(id,subject,session,source,event,part,captured,received,
                      text,meta,lane,urgent,done) values(1,'stone','s','快看','look','人物',12,12,
                      '',?,'field',0,1)""", (json.dumps({'segments': [anonymous]}),))
        db.execute("""insert into field_facts(subject,session,version,kind,owner,text,gap,captured,sources,active)
                      values('stone','s',1,'疑问','灰衣人',?,'',13,'[1]',0)""", (item['内容'],))
        assert check(anonymous)
        assert not check(dict(anonymous, start=13))  # A reused track number can be another person.
        assert not check(dict(anonymous, candidate_owner='OBJ-A'))  # A newly arrived candidate can reopen it.
        assert not check(dict(anonymous, candidate_owner='OBJ-B'))
        assert check(None, dict(item, 细项={'仅内部核对': True}, 选中原句=[{'原句': '无可见人体'}]))
