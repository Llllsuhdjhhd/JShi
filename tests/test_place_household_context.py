"""A room reference and a household declaration are separate decisions."""
import json

import pytest

from jshi.situation import field_places, place_resolution, place_segments
from tests.test_place_grounding import finding, live, submit
from tests.test_place_pan_continuity import panel
from tests.test_place_segments import see, tell


@pytest.mark.parametrize('home', ['无关', '本人家'])
@pytest.mark.parametrize('relation,words', [
    ('同一处', '这还是刚才那个客厅。'),
    ('另一处', '这里是另一个客厅。'),
])
def test_room_reference_across_views_without_a_household_claim(live, home, relation, words):
    live.original = lambda _, key: panel(0) if key == 'f1' else panel(3, seed=870)
    first = see(live, 1, '粉色台面', field_stream='cam')
    opening = '我已经在客厅了呀。' if home == '无关' else '这是我家的客厅。'
    tell(live, 2, opening)
    submit(live, finding(opening, noun='客厅', name='客厅', home=home))
    second = see(live, 48, '白墙上的电视', field_stream='cam')
    repeated = '这个，这个就是说是客厅，你看这个。'
    tell(live, 49, repeated)
    submit(live, finding(repeated, noun='客厅', name='客厅', home='无关'))

    with live.store._transaction() as db:
        assert place_segments.active(db, 'stone', 's', 49)['reason'] == '视角中断'
        original = place_segments.owner(db, 'stone', first)
        assert original['room'] and bool(original['home']) == (home == '本人家')
        assert db.execute("select count(*) from field_profiles where name='客厅'").fetchone()[0] == 1
        assert not place_segments.owner(db, 'stone', second)['room']
        meta = db.execute('select meta from field_inputs where captured=49').fetchone()[0]
        assert json.loads(meta)['place_decision']['pending'] == place_resolution.UNCERTAIN
        assert db.execute("select 1 from field_facts where kind='疑问' and active").fetchone()

    # The speaker clarifies on their own before the queued question is asked.
    tell(live, 50, words)
    submit(live, finding(words, noun='客厅', name='客厅', home='无关', relation=relation))
    with live.store._transaction() as db:
        current = place_segments.owner(db, 'stone', second)
        visit = field_places.current_visit(db, 'stone', 's', 50)
        assert current['room'] and visit['room'] == current['room'] and not visit['home']
        rooms = db.execute("select count(*) from field_profiles where name='客厅'").fetchone()[0]
        assert rooms == (2 if relation == '另一处' else 1)
        if relation == '同一处':
            assert current['room'] == original['room']
        else:
            assert field_places.different(db, 'stone', original['room'], current['room'])
            assert not field_places.unit(db, 'stone', current['room'])['parent']
        assert not db.execute("select 1 from field_facts where kind='疑问' and active").fetchone()


@pytest.mark.parametrize('restart', [False, True])
def test_same_room_cannot_reach_across_departure_or_capture_restart(live, restart):
    see(live, 1)
    tell(live, 2, '这是我家的客厅。')
    submit(live, finding('这是我家的客厅。', noun='客厅', name='客厅', home='本人家'))
    if not restart:
        tell(live, 3, '我已经离开家了。')
        submit(live, finding('我已经离开家了。', scope='口述住宅', noun='', home='离开或否认'))
    second = see(live, 4, capture='b' if restart else 'a')
    tell(live, 5, '这还是那个客厅。')
    submit(live, finding('这还是那个客厅。', noun='客厅', name='客厅', home='无关', relation='同一处'))
    with live.store._transaction() as db:
        assert not place_segments.owner(db, 'stone', second)['room']
        assert not field_places.current_visit(db, 'stone', 's', 5)
        meta = db.execute('select meta from field_inputs where captured=5').fetchone()[0]
        assert json.loads(meta)['place_decision']['pending'] == '缺少此前确认的房间'
