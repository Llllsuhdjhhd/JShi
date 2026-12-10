import json

import pytest

from jshi.models.schema_check import mlx_schema, validate
from jshi.situation import field_journal, field_tracks
from jshi.situation.environment import FieldInbox
from jshi.situation.field import PEOPLE
from jshi.situation.field_protocol import TRACK_KIND
from jshi.situation.store import SituationStore
from jshi.vision.people import single_frame_tracks


def test_tracker_frames_keep_measured_boxes_and_late_receipts(tmp_path):
    store = SituationStore(tmp_path / 'subject.sqlite3')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    inbox = FieldInbox(store)

    def frame(at, action, *, capture='camera', left=0.2, hidden=False):
        track = {
            'track': 7,
            'identity_status': 'unknown',
            'presence': 'not_seen' if hidden else 'present',
            'box': [left, 0.3, 0.6, 0.8],
        }
        inbox.submit(
            's',
            'visit',
            '人物',
            str(at),
            at,
            {
                PEOPLE: field_tracks.observation([track]),
                'tracks': [track],
                'capture_id': capture,
            },
        )
        with store._transaction() as db:
            rows = [
                dict(r) for r in db.execute('select * from field_inputs where done=0')
            ]

        def choose(prompt, *, material, response_schema):
            if capture == 'new':
                assert (
                    '复见' not in response_schema['schema']['properties']['E1']['enum']
                )
            return {'E1': action}

        field_tracks.settle(store, 's', rows, choose)

    frame(10, '登记')
    frame(12, '复见', left=0.21)
    frame(11, '复见')
    with store._transaction() as db:
        fact = dict(db.execute('select * from field_facts').fetchone())
        assert fact['kind'] == TRACK_KIND and fact['captured'] == 12
        assert '[21,30,60,80]' in fact['text']
        row = db.execute(
            'select receipt from field_inputs where captured=11'
        ).fetchone()
        assert json.loads(row[0])[0]['处置'] == '补记当时'
    frame(13, '登记', capture='new', hidden=True)
    with store._transaction() as db:
        fact = db.execute('select * from field_facts').fetchone()
        assert fact['text'] == '本次取样未检出可见人体框。'
        assert db.execute('select count(*) from field_facts').fetchone()[0] == 1
        assert (
            db.execute('select count(*) from field_inputs where done=0').fetchone()[0]
            == 0
        )


def test_identity_evidence_keeps_semantic_route_and_single_frame_keeps_space():
    raw = {'identity_status': 'conflict'}
    assert field_tracks.anonymous({'tracks': [raw]})
    for extra in (
        {'before_crossing': {'track': 3}},
        {'withheld_object_id': 'actual-person'},
        {'identity_status': 'candidate'},
        {'identity_status': 'familiar'},
    ):
        assert not field_tracks.anonymous({'tracks': [{**raw, **extra}]})
    tracks = [{'轨迹': 'T7', '框': [1, 2, 3, 4], '可见': False, '距实见秒': 1.2}]
    assert single_frame_tracks(tracks) == [
        {'框': [1, 2, 3, 4], '可见': False, '距实见秒': 1.2}
    ]
    assert tracks[0]['轨迹'] == 'T7'


def test_nested_feedback_unique_items_checked_after_mlx_projection():
    array = {'type': 'array', 'uniqueItems': True, 'items': {}}
    schema = {'type': 'object', 'properties': {'反馈': {'anyOf': [array]}}}
    wire = mlx_schema(schema)
    assert 'uniqueItems' not in wire['properties']['反馈']['anyOf'][0]
    validate({'反馈': [True, 1]}, schema)
    with pytest.raises(ValueError):
        validate({'反馈': [{'目标': 'E1'}, {'目标': 'E1'}]}, schema)
    assert array['uniqueItems']


def test_new_visual_person_chooses_observed_phrase_and_needs_temporal_basis():
    from jshi.situation.field_protocol import field_schema

    row = {
        'source': '快看',
        'text': '栏杆前，一人向右走。',
        'meta': '{"evidence":["img"]}',
        'event': 'img',
    }
    schema = field_schema({'E1': row}, {})
    variants = schema['schema']['properties']['E1']['items']['anyOf']
    person = next(
        v['properties']
        for v in variants
        if v['properties'].get('类别', {}).get('enum') == ['人物现况']
    )
    assert person['对象']['enum'] == ['栏杆前', '一人向右走']
    assert '自述' not in person['依据性质']['enum']
    assert '确认离场' not in person['细项']['properties']['在场']['enum']


def test_first_view_preserves_selected_observation_and_allows_unknown():
    from types import SimpleNamespace
    from jshi.situation.environment import EnvironmentField
    from jshi.situation.field import PLACE

    row = {'source': '慢看', 'part': PLACE, 'text': '前面是玻璃栏杆，远端有挂衣架。'}
    for choice in ['未知', '句2']:

        def choose(prompt, *, material, response_schema):
            assert material == {'句1': '前面是玻璃栏杆', '句2': '远端有挂衣架'}
            return {'所见依据': choice}

        answer = {'E1': [{'操作': '不写', '依据': ['E1']}]}
        EnvironmentField._first_view(SimpleNamespace(ask=choose), {'E1': row}, answer)
        if choice == '未知':
            assert answer['E1'][0]['操作'] == '不写'
        else:
            assert answer['E1'][0]['内容'] == '远端有挂衣架'
            assert answer['E1'][0]['依据'] == ['E1']
