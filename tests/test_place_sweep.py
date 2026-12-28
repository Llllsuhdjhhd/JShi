"""A verified return can add new angles of a place without assigning the whole interval."""

import json

import pytest

from jshi.situation import field_places, place_learning, place_segments as segments, place_sweep
from tests.test_place_grounding import finding, live, submit
from tests.test_place_reference_growth import active
from tests.test_place_walkthrough import S, geometry, photos, shot, tell


def sweep(live, monkeypatch, *, guided=True, witness=True, two_angles=False):
    """Introduce a gallery at the end of a tour, or turn back after an earlier introduction."""
    photos(live)
    if two_angles:
        pairs = [(1, 12), (3, 4), (9, 10)]
    else:
        pairs = [(1, 8), (3, 6)] if witness else [(1, 8)]
    geometry(monkeypatch, *pairs)
    first = shot(live, 1)
    if not guided:
        tell(live, 2, '这是展厅。')
        submit(live, finding('这是展厅。', noun='展厅'))
    middle = tuple(shot(live, n) for n in ((3, 4, 9, 10) if two_angles else (3, 6)))
    end = 12 if two_angles else 8
    last = shot(live, end)
    if two_angles:
        with live.store._transaction(write=True) as db:
            segments.start(db, S, 's', 9, middle[2], '视角中断')
    if guided:
        tour = '我带你环视了整个展厅。'
        tell(live, end + 1, '这是展厅。' + tour)
        submit(live, dict(finding('这是展厅。', noun='展厅'), 环看原话=tour, 同室补图=[]))
    # Use the live queue, including ordinary direct matches before the visual review.
    for _ in range(10):
        with live.store._transaction() as db:
            queued = place_learning.pending(db)
        assert queued, 'sweep was not queued after a closed pan'
        subject, job = queued
        assert subject == S
        if 'guided' in job:
            break
        place_learning.process(live.store, subject, job)
    else:
        pytest.fail('no sweep scheduled after a closed pan')
    assert bool(job['guided']) == guided
    assert (job['origin'], job['input_id']) == ((last, first) if guided else (first, last))
    with live.store._transaction() as db:
        profile = segments.owner(db, S, first)['room']
        assert field_places.unit(db, S, profile)['category'] == '展厅'
        assert segments.owner(db, S, last)['room'] == profile
        assert all(not segments.owner(db, S, ident)['revision'] for ident in middle)
    return job, profile, middle


def review(live, job, *, during=None, boundary='未见', detail='背景可辨', evidence='入口一侧有连续展板'):
    calls = []

    def ask(prompt, *, material, images, response_schema):
        calls.append(prompt)
        assert response_schema['name'] == 'place_sweep_review'
        assert material == {'带看': '已确认同一处' if job['guided'] else '无说明'}
        assert prompt == (place_sweep.TASK if job['guided'] else place_sweep.TASK + place_sweep.UNGUIDED)
        assert [label for label, _ in images] == ['起点', '图1', '回到起点']
        assert images[0][1] == live.original(S, 'f1') and images[-1][1] == live.original(S, 'f8')
        assert images[1][1] in (live.original(S, 'f3'), live.original(S, 'f6'))
        if during:
            # Concurrent writes must be possible while the model is running.
            with live.store._transaction(write=True) as db:
                during(db)
        return {'画面依据':evidence, '跨界':boundary, '图1':detail}

    place_learning.process(live.store, S, job, ask=ask)
    with live.store._transaction() as db:
        assert not db.execute('select 1 from field_place_sweeps').fetchone()
    return len(calls)


@pytest.mark.parametrize('guided', [True, False])
@pytest.mark.parametrize('withdraw', ['witness', 'origin', 'endpoint'])
def test_collects_one_witnessed_angle_of_a_gallery_after_return(live, monkeypatch, guided, withdraw):
    job, profile, middle = sweep(live, monkeypatch, guided=guided)
    assert review(live, job) == 1
    with live.store._transaction(write=True) as db:
        selected, witness = sorted(middle, key=lambda i: not segments.owner(db, S, i)['room'])
        assert segments.owner(db, S, selected)['room'] == profile
        assert not segments.owner(db, S, witness)['room']
        row = segments._latest(db, S, selected)
        assert row['reason'] == segments.GROWTH
        basis = [job['origin'], selected] + ([job['statement']] if guided else []) + [job['input_id'], witness]
        assert json.loads(row['basis']) == basis
        frame = db.execute('select frame from field_place_observations where input_id=?', (selected,)).fetchone()[0]
        assert (profile, frame) in active(db)
        source = {'witness': witness, 'origin': job['origin'], 'endpoint': job['input_id']}[withdraw]
        revision = segments.owner(db, S, source)['revision']
        segments.revise(db, S, {source:revision}, None, [source], '撤回环看依据')
        assert segments.owner(db, S, selected)['held']
        assert (profile, frame) not in active(db)


@pytest.mark.parametrize('reason', ['穿过', '不确定', '特写', '无说明依据', '缺少旁证', '旁证同图'])
def test_endpoints_alone_are_not_proof_of_intermediate_views(live, monkeypatch, reason):
    job, _, middle = sweep(live, monkeypatch, witness=reason != '缺少旁证')
    if reason == '旁证同图':
        with live.store._transaction(write=True) as db:
            db.execute("update field_frames set hash=(select hash from field_frames where frame='f3') where frame='f6'")
    calls = review(live, job, boundary=reason if reason in ('穿过', '不确定') else '未见',
                   detail='不足' if reason == '特写' else '背景可辨',
                   evidence=' ' if reason == '无说明依据' else '看到展板')
    assert calls == (0 if reason in ('缺少旁证', '旁证同图') else 1)
    with live.store._transaction() as db:
        assert all(not segments.owner(db, S, ident)['revision'] for ident in middle)


def test_two_directions_are_decided_individually_in_one_visual_call(live, monkeypatch):
    job, profile, middle = sweep(live, monkeypatch, two_angles=True)
    calls = []

    def ask(prompt, *, material, images, response_schema):
        calls.append(prompt)
        assert [k for k, _ in images] == ['起点', '图1', '图2', '回到起点']
        assert images[1][1] in (live.original(S, 'f3'), live.original(S, 'f4'))
        assert images[2][1] in (live.original(S, 'f9'), live.original(S, 'f10'))
        return {'画面依据':'第一方向被人遮挡，第二方向可见展板', '跨界':'未见', '图1':'不足', '图2':'背景可辨'}

    place_learning.process(live.store, S, job, ask=ask)
    assert calls == [place_sweep.TASK]
    with live.store._transaction() as db:
        assert all(not segments.owner(db, S, ident)['revision'] for ident in middle[:2])
        assert sum(segments.owner(db, S, ident)['room'] == profile for ident in middle[2:]) == 1


@pytest.mark.parametrize('change', ['conflict', 'withdrawn', 'cut', 'statement'])
def test_late_evidence_invalidates_an_inflight_review(live, monkeypatch, change):
    job, profile, middle = sweep(live, monkeypatch)

    def invalidate(db):
        if change == 'conflict':
            other = field_places.new_unit(db, S, category='庭院')
            segments.attach(db, S, [middle[0]], other)
        elif change == 'withdrawn':
            db.execute("delete from field_frames where frame='f6'")
        elif change == 'cut':
            segments.start(db, S, 's', 6, middle[1], '明确换房')
        else:
            db.execute('update field_place_statements set other=1 where input_id=?', (job['statement'],))

    assert review(live, job, during=invalidate) == 1
    with live.store._transaction() as db:
        assert all(segments.owner(db, S, ident)['room'] != profile for ident in middle)
        assert not db.execute('select 1 from field_place_assignments where profile=? and input_id in (?,?)',
                              (profile, *middle)).fetchone()


@pytest.mark.parametrize('erase', ['observation', 'pixels', 'statement'])
def test_expired_proof_cannot_leave_a_reference_behind(live, monkeypatch, erase):
    job, profile, middle = sweep(live, monkeypatch)
    assert review(live, job) == 1
    with live.store._transaction(write=True) as db:
        selected, witness = sorted(middle, key=lambda i: not segments.owner(db, S, i)['room'])
        if erase == 'observation':
            db.execute('delete from field_place_observations where input_id=?', (witness,))
        elif erase == 'statement':
            db.execute('delete from field_inputs where id=?', (job['statement'],))
        else:
            db.execute('''delete from field_pixels where hash in (
                select f.hash from field_frames f join field_place_observations o
                on f.subject=o.subject and f.frame=o.frame where o.input_id=?)''', (witness,))
        assert segments.owner(db, S, selected)['held']
