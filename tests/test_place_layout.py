"""A layout proposal buys a comparison, never ownership of a picture."""
import json

import numpy as np
import pytest

from jshi.situation import place_alignment, place_concept, place_overlap_match, place_recall
from jshi.situation import place_resolution, place_segments
from tests.test_place_learning import anchor, drain, sample
from tests.test_place_reference_growth import active, room, store, SUBJECT as S


@pytest.mark.parametrize('case', ['agreement', 'wrong_clause', 'no_clause', 'repeat', 'new_noun'])
def test_transition_needs_two_readers_for_repeated_noun(case):
    here = '茶室' if case == 'new_noun' else '展厅'
    words = f'现在是另一个{here}'
    state = dict(prior={'地点': '大展厅'}, clauses={'句1': words, '句2': '请看'})
    claim = dict(指向='眼前', 关系='另一处', 换处原话='句1', 场所名词=here, 原话=words)
    if case == 'wrong_clause':
        claim['换处原话'] = '句2'
    if case in ('no_clause', 'repeat', 'new_noun'):
        claim['换处原话'] = ''
    if case in ('repeat', 'new_noun'):
        claim['关系'] = '本处'
    place_concept._review_transition(claim, state, lambda *a, **kw: {'判断': '已到另一处', '分句': '句1'})
    if case in ('agreement', 'new_noun'):
        assert claim['指向'] == '眼前' and claim['关系'] == '另一处' and claim['换处原话'] == '句1'
    else:
        assert claim['指向'] == '待核'


@pytest.mark.parametrize('missing', [None, (1, 5), (1, 20), (5, 20), 'too_old'])
def test_arrival_before_speech_needs_three_matches(store, monkeypatch, missing):
    end = 28 if missing == 'too_old' else 20
    with store._transaction(write=True) as db:
        target = room(db)
        for n in (1, 5, end):
            sample(db, n)
        place_segments.revise(db, S, {end: 0}, target, [end], '原件确认')
    def overlaps(db, subject, a, b):
        return tuple(sorted(int(f.rsplit('-', 1)[1]) for f in (a, b))) != missing
    monkeypatch.setattr(place_resolution, 'strong_overlap', overlaps)
    drain(store)
    with store._transaction() as db:
        assert ((target, 'private-frame-1') in active(db)) == (missing is None)
        if missing is None:
            assert json.loads(place_segments._latest(db, S, 1)['basis']) == [end, 1, 5]


def test_three_tiles_must_agree_pairwise_and_be_unmasked():
    # Displacements of -4, 0 and +4 all agree with the middle but not each other.
    rng = np.random.default_rng(43)
    image = rng.integers(0, 255, size=(36, 64, 3)).astype('float32')
    visible = np.zeros((36, 64), dtype=bool)
    other = np.zeros_like(image)
    for x, y, shift in ((16, 0, -4), (32, 0, 0), (0, 20, 4)):
        visible[y:y+16, x:x+16] = True
        other[y:y+16, x+shift:x+shift+16] = image[y:y+16, x:x+16]
    mask = np.ones_like(visible)
    assert place_alignment.coarse_proposal((image, visible), (image, mask)) > 0
    assert not place_alignment.coarse_proposal((image, visible), (other, mask))
    mask[20:] = False
    assert not place_alignment.coarse_proposal((image, visible), (image, mask))


@pytest.mark.parametrize('case', ['match', 'fast', 'one', 'conflict', 'withdrawn', 'distant', 'outdoor_pair', 'outdoor_single', 'no_proposal'])
def test_layout_is_a_single_optional_model_call_never_training_data(store, monkeypatch, case):
    with store._transaction(write=True) as db:
        target = anchor(db)
        if case != 'one':
            sample(db, 2)
            place_segments.revise(db, S, {2: 0}, target, [2], '原件确认')
        sample(db, 7, session='return')
        before = active(db)
    monkeypatch.setattr(place_recall, '_corroborated', lambda *args: ([], (), False))
    scores = iter([1, 0] if case == 'outdoor_single' else [int(case != 'no_proposal')] * 2)
    monkeypatch.setattr(place_overlap_match, 'proposal', lambda *args: next(scores))
    monkeypatch.setattr(place_alignment, 'coarse_proposal', lambda *args: 0)
    calls = []
    def judge(prompt, **kwargs):
        calls.append(prompt)
        assert len(kwargs['images']) == (2 if case == 'outdoor_single' else 3)
        if case == 'withdrawn':
            with store._transaction(write=True) as db:
                db.execute("delete from field_frames where frame='private-frame-2'")
        scope = '室外近景' if case.startswith('outdoor') else '室内'
        return {'所在':'L1', '证据判断':'冲突' if case == 'conflict' else '支持',
                '首图范围':'远景' if case == 'distant' else scope, '支持与反证':'左边架子下两只箱，右边柜侧有花盆'}
    result = place_recall.recognize(store, S, dict(source='慢看', captured=7, session='return'),
                                   dict(evidence=['private-frame-7'], sample_frame='private-frame-7'),
                                   judge, thorough=case != 'fast')
    assert calls == ([] if case in ('fast', 'one', 'no_proposal') else [place_recall.LAYOUT])
    assert bool(result.get('recognized_unit')) == (case in ('match', 'outdoor_pair'))
    if case == 'withdrawn':
        assert result['place_recall'] == 'stale'
    with store._transaction() as db:
        assert active(db) <= before and not place_segments.owner(db, S, 7)['room']
        assert not db.execute('select 1 from field_place_overlaps').fetchone()


def test_grounding_skip_cannot_expand_into_dummy_facts():
    from jshi.situation import field_protocol, place_grounding
    from jshi.models.schema_check import validate

    batch = {'E1': {'source': '交谈陈述'}, 'E2': {'source': '交谈陈述'}}
    ctx = place_grounding.Context({'E1': {}, 'E2': {'clauses': {'句1': '第一句。', '句2': '第二句。'}}}, {})
    schema = field_protocol.field_schema(batch, {'Q1': {'kind': '疑问'}}, pointing=ctx)['schema']
    for key in batch:
        entries = schema['properties'][key]
        assert (entries['minItems'], entries['maxItems']) == (1, 8)
        branches = [r['properties'] for r in entries['items']['anyOf']]
        skips = [p for p in branches if '不写' in p['操作']['enum']]
        assert len(skips) == 1 and set(skips[0]) == {'操作', '依据'}
        assert all(next(iter(p)) == '操作' for p in branches)
        assert any('已解决' in p['操作']['enum'] for p in branches)
    # Existing full-form skips from older providers remain safe to read.
    raw = {k: [{'操作':'不写','目标':'新','内容':'不应落档','依据':['E2']}] for k in batch}
    clean = field_protocol.coerce_to_schema(raw, schema, schema_name='environment_field')
    validate(clean, schema)
    assert clean['E1'] == [{'操作':'不写', '依据':['E1']}]
    fact = dict(操作='新增', 目标='新', 类别='疑问', 对象='场所', 内容='哪个位置？', 缺口='位置未明',
                称呼='', 称呼来源='', 介绍人='', 称呼性质='', 依据性质='待核', 实见人体=False, 依据=['E1'],
                原话作用='提问或其他', 对方原话='', 细项={}, 关联经过=[])
    raw['E1'].extend([fact, fact])
    clean = field_protocol.coerce_to_schema(raw, schema, schema_name='environment_field')
    validate(clean, schema)
    assert clean['E1'] == [fact]
    # The limit counts distinct actions, independent of ASR punctuation.
    raw['E1'].extend(dict(fact, 内容=f'问题{i}') for i in range(7))
    clean = field_protocol.coerce_to_schema(raw, schema, schema_name='environment_field')
    validate(clean, schema)
    assert len(clean['E1']) == 8
    raw['E1'].append(dict(fact, 内容='是否还有另一处？'))
    clean = field_protocol.coerce_to_schema(raw, schema, schema_name='environment_field')
    with pytest.raises(ValueError, match='schema_array'):
        validate(clean, schema)
