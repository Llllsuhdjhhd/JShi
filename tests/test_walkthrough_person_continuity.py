"""A body track, the face in a crop and the speaker are different evidence."""

import json
from dataclasses import replace
from types import SimpleNamespace

from jshi.situation import field_journal as journal, field_tracks
from jshi.situation.field import PEOPLE
from jshi.vision import trajectory
from tests.test_field_speaker_attribution import engine, inputs, person, seed_visual, spoken
from tests.test_field_tracker_measurements import _measurement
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
