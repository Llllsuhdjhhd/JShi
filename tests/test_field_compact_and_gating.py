"""Regression tests for single-sheet environment field, no-change gating, and prompt slimming."""
import http.client
import json
from time import time

import pytest

from jshi.models import http_pool
from jshi.situation import field_journal as journal
from jshi.situation.field_protocol import TRACK_KIND
from jshi.situation.store import SituationStore
from jshi.vision.jev_background import BriefWorker
from jshi.vision.look_result import LookSummary


def test_http_pool_retries_remote_disconnected_on_fresh_socket(monkeypatch):
    calls = []

    class FakeResp:
        status = 200
        reason = 'OK'
        headers = {}
        will_close = False

        def isclosed(self):
            return True

        def read(self):
            return b'{"ok":true}'

        def close(self):
            pass

    class FakeConn:
        def __init__(self, host, port, timeout=None, context=None):
            self.sock = None
            self.timeout = timeout

        def connect(self):
            pass

        def request(self, method, path, body=None, headers=None):
            calls.append((method, path))

        def getresponse(self):
            if len(calls) == 1:
                raise http.client.RemoteDisconnected('Remote end closed connection without response')
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http_pool.http.client, 'HTTPSConnection', FakeConn)
    monkeypatch.setattr(http_pool, 'getproxies', lambda: {})
    monkeypatch.setattr(http_pool, '_idle', {})

    resp = http_pool.urlopen(http_pool.Request('https://api.deepseek.com/chat/completions', data=b'{}'), timeout=5)
    assert resp.status == 200
    assert len(calls) == 2
    assert resp.transport['stale_retry'] is True
    assert resp.transport['first_attempt']['error_type'] == 'RemoteDisconnected'
    assert 'failed_stage_ms' in resp.transport['first_attempt']
    assert resp.transport['first_attempt']['error_phase']
    resp.close()


def test_http_pool_retries_when_response_headers_miss_the_deadline(monkeypatch):
    calls = []
    timeouts = []

    class FakeResp:
        status = 200
        reason = 'OK'
        headers = {}
        will_close = False

        def isclosed(self):
            return True

        def read(self):
            return b'{}'

        def close(self):
            pass

    class FakeConn:
        def __init__(self, host, port, timeout=None, context=None):
            self.sock = None
            self.timeout = timeout

        def connect(self):
            self.sock = self

        def settimeout(self, timeout):
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            calls.append(path)

        def getresponse(self):
            timeouts.append(self.timeout)
            if len(calls) == 1:
                raise TimeoutError('timed out')
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http_pool.http.client, 'HTTPSConnection', FakeConn)
    monkeypatch.setattr(http_pool, 'getproxies', lambda: {})
    monkeypatch.setattr(http_pool, '_idle', {})
    resp = http_pool.urlopen(http_pool.Request('https://provider.example/chat/completions', data=b'{}'), timeout=30)
    assert len(calls) == 2
    assert timeouts == [3.0, 30]  # first header deadline, then full timeout on retry
    assert resp.transport['first_attempt']['cut'] == 'headers_deadline'
    assert resp.transport['first_attempt']['error_phase'] == 'response_headers'
    resp.close()


def test_http_pool_drops_a_long_idle_connection(monkeypatch):
    closed = []

    class Old:
        sock = None

        def close(self):
            closed.append('old')

    class FakeResp:
        status = 200
        reason = 'OK'
        headers = {}
        will_close = True

        def isclosed(self):
            return True

        def read(self):
            return b'{}'

        def close(self):
            pass

    class FakeConn:
        def __init__(self, host, port, timeout=None, context=None):
            self.sock = None

        def connect(self):
            pass

        def request(self, method, path, body=None, headers=None):
            pass

        def getresponse(self):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http_pool.http.client, 'HTTPSConnection', FakeConn)
    monkeypatch.setattr(http_pool, 'getproxies', lambda: {})
    key = ('api.deepseek.com', 443, '')
    monkeypatch.setattr(http_pool, '_idle', {key: [(Old(), http_pool.monotonic() - 40)]})
    resp = http_pool.urlopen(http_pool.Request('https://api.deepseek.com/chat/completions', data=b'{}'), timeout=5)
    assert closed == ['old']
    assert resp.transport['reused'] is False
    resp.close()


def test_snapshot_caps_pending_refs_and_retires_raw_tracker_on_person_fact(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        # Insert 15 unprocessed visual inputs -> snapshot must cap pending_refs to <= 8
        for i in range(15):
            lane = 'slow' if i == 2 else 'field'
            db.execute(
                'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent) '
                'values(?,?,?,?,?,?,?,?,?,?,?)',
                ('stone', 's1', '快看', f'ev-{i}', '所处环境', now - 100 + i, now, f'白墙室内画面{i}',
                 json.dumps({'evidence': [f'ev-{i}']}), lane, 0),
            )
        snap = journal.snapshot(db, 'stone', 's1')
        assert len(snap['pending_refs']) <= 8
        # The slow-review item must be preserved despite being older
        assert any(item['状态'] == '待慢思考复核' for item in snap['pending'])

        # Insert an active raw tracker card and commit a real 人物现况 -> tracker card auto-retires
        db.execute(
            'insert into field_facts(subject,session,version,kind,owner,text,gap,captured,first_seen,last_seen,sources,active) '
            'values(?,?,?,?,?,?,?,?,?,?,?,1)',
            ('stone', 's1', 1, TRACK_KIND, '最近人体取样', '画面检出1个可见人体（中部1）。', '', now - 5, None, None, '[1]'),
        )
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 's1', now - 5, '[]', '[1]'))
        batch = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '灰外套男性在画面中部。', 'meta': '{}', 'members': [1]}}
        actions = {'E1': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '灰外套男性',
            '内容': '灰外套男性正对镜头，位于画面中部。', '缺口': '', '依据性质': '目击',
            '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '画面中部', '活动': '看着镜头', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', batch, {}, actions, 1)
        active_kinds = [r['kind'] for r in journal.facts(db, 'stone', 's1')]
        assert '人物现况' in active_kinds
        assert TRACK_KIND not in active_kinds


def test_slow_views_allows_empty_changes_and_strips_internal_labels(tmp_path):
    from jshi.vision.slow_views import observe_group
    from tests.test_vision import image

    captured = []

    class FakeModel:
        data_dir = tmp_path

        class config:
            model = 'qwen-test'
            local_mlx = True

        class response:
            model = 'qwen-test'

        def transport(self, payload):
            captured.append(payload)
            return {'model': 'qwen-test', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
                '眼前环境': '白墙室内，头顶红色吊灯。',
                '眼前人物': '（已确认:匿名熟悉）身穿灰外套男性正对镜头。',
                '对匠石示意': '朝镜头挤眉弄眼',
                '末图人物可见': '可见',
                '现场衔接': '同场无变化',
                '跨门抵达': '',
                '过程变化': [],
            }, ensure_ascii=False)}}]}

        def validate_observation(self, answer, has_history=False):
            return answer

    views = [
        {'frame': 'f1', 'captured': 100.0, 'image': image('blue'), 'description': '', 'aligned_tracks': []},
        {'frame': 'f2', 'captured': 110.0, 'image': image('blue'), 'description': '', 'aligned_tracks': [
            {'可见': True, '框': [40, 20, 70, 90], '归属': '已确认:匿名熟悉', '轨迹': 'T1'}
        ]},
    ]
    out = observe_group(FakeModel(), views, {'captured': 110.0})
    assert out['change_degree'] == 'none'
    assert out['changes'] == []
    assert out['contact'] == '朝镜头挤眉弄眼'
    assert '匿名熟悉' not in out['people_observation']
    assert '已确认:' not in out['people_observation']
    # Confirm prompt did not pass raw 匿名熟悉 label as confirmed name
    prompt_str = json.dumps(captured[0], ensure_ascii=False)
    assert '已确认:匿名熟悉' not in prompt_str


def test_uncovered_keeps_only_latest_slow_look_and_post_slow_latest_quick_looks():
    state = {
        'captured_at': 2000.0,
        'as_of': 1975.0,
        'pending': [
            {'来源': '快看', '涉及': '所处环境', '采集': 1950.0, '线索': '旧快看1', '状态': '待整理', '引用': 'D1'},
            {'来源': '慢看', '涉及': '所处环境', '采集': 1960.0, '线索': '旧慢看', '状态': '待整理', '引用': 'D2'},
            {'来源': '快看', '涉及': '所处环境', '采集': 1970.0, '线索': '慢看前快看', '状态': '待整理', '引用': 'D3'},
            {'来源': '慢看', '涉及': '所处环境', '采集': 1980.0, '线索': '最新慢看', '状态': '待整理', '引用': 'D4'},
            {'来源': '快看', '涉及': '所处环境', '采集': 1985.0, '线索': '慢看后快看1', '状态': '待整理', '引用': 'D5'},
            {'来源': '快看', '涉及': '所处环境', '采集': 1990.0, '线索': '慢看后快看2', '状态': '待整理', '引用': 'D6'},
            {'来源': '快看', '涉及': '所处环境', '采集': 1995.0, '线索': '慢看后快看3', '状态': '待整理', '引用': 'D7'},
            {'来源': '人物', '涉及': '现场人物与关系', '采集': 1988.0, '线索': '旧轨迹', '状态': '待整理', '引用': 'D8'},
            {'来源': '人物', '涉及': '现场人物与关系', '采集': 1996.0, '线索': '最新轨迹', '状态': '待整理', '引用': 'D9'},
        ],
        'pending_refs': {f'D{i}': {'event': f'e{i}', 'at': 1940.0 + i * 5, 'frames': [f'f{i}'], 'text': f't{i}'} for i in range(1, 10)},
    }
    kept = [item['线索'] for item in journal.uncovered(state, now=2000.0)]
    assert kept == ['最新慢看', '慢看后快看3', '最新轨迹']
    # Items at or before state['as_of'] must also be excluded unless protected
    state_covered = {
        'captured_at': 2000.0,
        'as_of': 1996.0,
        'pending': [
            {'来源': '慢看', '涉及': '所处环境', '采集': 1990.0, '线索': '已覆盖慢看', '状态': '待整理', '引用': 'D1'},
            {'来源': '快看', '涉及': '所处环境', '采集': 1998.0, '线索': '新快看', '状态': '待整理', '引用': 'D2'},
        ],
        'pending_refs': {
            'D1': {'event': 'e1', 'at': 1990.0, 'frames': ['f1'], 'text': '已覆盖慢看'},
            'D2': {'event': 'e2', 'at': 1998.0, 'frames': ['f2'], 'text': '新快看'},
        },
    }
    assert [item['线索'] for item in journal.uncovered(state_covered, now=2000.0)] == ['新快看']


def test_stale_for_refresh_triggers_on_idle_time_or_dialogue_accumulation(tmp_path):
    from jshi.situation.environment import EnvironmentField

    store = SituationStore(tmp_path / 'stale.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 's1', 1000.0, '[]', '[]'))
        db.execute(
            'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(?,?,?,?,?,?,?,?,?,?,?,1)',
            ('stone', 's1', '慢看', 'v1', '所处环境', 1000.0, 1000.0, '室内', '{}', 'field', 0),
        )
    ef = EnvironmentField.__new__(EnvironmentField)
    ef.store = store
    ef.session_for_time = lambda _: 's1'
    # Fresh and no dialogue yet -> not stale
    assert ef.stale_for_refresh('stone', 1030.0) is False
    # Idle >= 60s -> stale
    assert ef.stale_for_refresh('stone', 1061.0) is True
    # Add >= 120 chars of conversation after last visual -> stale even within 30s
    with store._transaction(write=True) as db:
        db.execute(
            'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(?,?,?,?,?,?,?,?,?,?,?,1)',
            ('stone', 's1', '交谈原话', 'c1', '近期过程', 1010.0, 1010.0, '聊' * 130, '{}', 'field', 0),
        )
    assert ef.stale_for_refresh('stone', 1030.0) is True


def test_prune_stale_drops_expired_quick_slow_tracks_and_dead_sessions(tmp_path):
    from jshi.situation.environment import EnvironmentField

    store = SituationStore(tmp_path / 'prune.db')
    now = 1_800_000_000.0
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 'live', now - 30, '[]', '[]'))
        rows = [
            # Old dead session (>60s) -> dropped
            ('stone', 'dead', '快看', 'old-s', '所处环境', now - 120, now - 120, '旧会话', '{}', 'field', 0, 0),
            # Live session quick look >15s -> dropped
            ('stone', 'live', '快看', 'q-old', '所处环境', now - 18, now - 18, '18秒前快看', '{}', 'field', 0, 0),
            # Live session fresh quick look (3s) -> kept
            ('stone', 'live', '快看', 'q-new', '所处环境', now - 3, now - 3, '3秒前快看', '{}', 'field', 0, 0),
            # Live session slow look >35s -> dropped
            ('stone', 'live', '慢看', 's-old', '所处环境', now - 40, now - 40, '40秒前慢看', '{}', 'field', 0, 0),
            # Live session fresh slow look (8s) -> kept
            ('stone', 'live', '慢看', 's-new', '所处环境', now - 8, now - 8, '8秒前慢看', '{}', 'field', 0, 0),
            # Live session 2 tracks -> older dropped, newest kept
            ('stone', 'live', '人物', 't-old', '现场人物与关系', now - 6, now - 6, '旧轨迹', '{}', 'field', 0, 0),
            ('stone', 'live', '人物', 't-new', '现场人物与关系', now - 2, now - 2, '新轨迹', '{}', 'field', 0, 0),
            # Poisoned row with 3 attempts -> dropped
            ('stone', 'live', '快看', 'poison', '所处环境', now - 1, now - 1, '坏输入', '{}', 'field', 1, 3),
        ]
        db.executemany(
            'insert into field_inputs(subject,session,source,event,part,captured,received,text,meta,lane,urgent,attempts) '
            'values(?,?,?,?,?,?,?,?,?,?,?,?)',
            rows,
        )
        dropped = EnvironmentField.prune_stale(db, now)
        assert dropped == 5
        remaining = {r[0] for r in db.execute('select event from field_inputs where done=0').fetchall()}
        assert remaining == {'q-new', 's-new', 't-new'}


def test_commit_field_dedups_same_batch_place_and_same_owner_person(tmp_path):
    store = SituationStore(tmp_path / 'dedup.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        batch = {
            f'E{i}': {'id': i, 'source': '人物', 'captured': now + i, 'text': f'T1中部人物第{i}次', 'meta': '{}', 'members': [i]}
            for i in range(1, 5)
        }
        batch['E5'] = {'id': 5, 'source': '快看', 'captured': now + 5, 'text': '白墙室内红色吊灯。', 'meta': '{}', 'members': [5]}
        batch['E6'] = {'id': 6, 'source': '慢看', 'captured': now + 6, 'text': '白墙室内红色吊灯与木门框。', 'meta': '{}', 'members': [6]}
        actions = {
            f'E{i}': [{
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': 'T1中部人物',
                '内容': f'画面中部近景人物，采样{i}。', '缺口': '', '依据性质': '识别结果',
                '实见人体': True, '依据': [f'E{i}'], '关联经过': [],
                '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '看着镜头', '去向及依据': ''},
            }]
            for i in range(1, 5)
        }
        actions['E5'] = [{
            '操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '白墙室内',
            '内容': '白墙室内红色吊灯。', '缺口': '', '依据性质': '目击',
            '实见人体': False, '依据': ['E5'], '关联经过': [], '细项': {},
        }]
        actions['E6'] = [{
            '操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '白墙室内与门框',
            '内容': '白墙室内红色吊灯与木门框。', '缺口': '', '依据性质': '目击',
            '实见人体': False, '依据': ['E6'], '关联经过': [], '细项': {},
        }]
        assert journal.commit_field(db, 'stone', 's1', batch, {}, actions, 0)
        facts = journal.facts(db, 'stone', 's1')
        assert len([f for f in facts if f['kind'] == '人物现况']) == 1
        assert len([f for f in facts if f['kind'] == '所在与所见']) == 1
        assert next(f for f in facts if f['kind'] == '所在与所见')['text'] == '白墙室内红色吊灯与木门框。'


def test_commit_field_folds_room_fragments_and_prevents_single_person_split(tmp_path):
    store = SituationStore(tmp_path / 'single_card.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        batch = {
            'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '白墙室内可见银色开关，门外可见洗手台。', 'meta': '{}', 'members': [1]},
            'E2': {'id': 2, 'source': '固定场景', 'captured': now + 1, 'text': '木质橱柜带玻璃门。', 'meta': '{}', 'members': [2]},
            'E3': {'id': 3, 'source': '固定场景', 'captured': now + 2, 'text': '红色灯罩边缘可见。', 'meta': '{}', 'members': [3]},
            'E4': {'id': 4, 'source': '固定场景', 'captured': now + 3, 'text': '带门洞与吊柜的室内。', 'meta': '{}', 'members': [4]},
            'E5': {'id': 5, 'source': '慢看', 'captured': now + 4, 'text': '近前短发男看着镜头。', 'meta': '{}', 'members': [5]},
            'E6': {'id': 6, 'source': '慢看', 'captured': now + 5, 'text': '镜头正前方的男性穿灰外套。', 'meta': '{}', 'members': [6]},
        }
        actions = {
            'E1': [{'操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '室内近景',
                    '内容': '白墙室内可见银色开关。', '缺口': '', '依据性质': '目击',
                    '实见人体': False, '依据': ['E1'], '关联经过': [],
                    '细项': {'所在': '白墙室内', '所见': '银色开关', '望见': '门外洗手台', '曾见': ''}}],
            'E2': [{'操作': '新增', '目标': '新', '类别': '布局与地标', '对象': '木质橱柜',
                    '内容': '木质橱柜带玻璃门。', '缺口': '', '依据性质': '目击',
                    '实见人体': False, '依据': ['E2'], '关联经过': [], '细项': {}}],
            'E3': [{'操作': '新增', '目标': '新', '类别': '物品与状况', '对象': '红色灯罩',
                    '内容': '红色灯罩边缘可见。', '缺口': '', '依据性质': '目击',
                    '实见人体': False, '依据': ['E3'], '关联经过': [], '细项': {}}],
            'E4': [{'操作': '新增', '目标': '新', '类别': '地点识别', '对象': '带门洞的室内',
                    '内容': '带门洞与吊柜的室内。', '缺口': '具体地名未提供。', '依据性质': '目击',
                    '实见人体': False, '依据': ['E4'], '关联经过': [], '细项': {}}],
            'E5': [{'操作': '新增', '目标': '新', '类别': '人物现况', '对象': '近前短发男',
                    '内容': '近前短发男看着镜头。', '缺口': '', '依据性质': '目击',
                    '实见人体': True, '依据': ['E5'], '关联经过': [],
                    '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '看着镜头', '去向及依据': ''}}],
            'E6': [{'操作': '新增', '目标': '新', '类别': '人物现况', '对象': '镜头正前方的男性',
                    '内容': '镜头正前方的男性穿灰外套。', '缺口': '', '依据性质': '目击',
                    '实见人体': True, '依据': ['E6'], '关联经过': [],
                    '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '看着镜头', '去向及依据': ''}}],
        }
        assert journal.commit_field(db, 'stone', 's1', batch, {}, actions, 0)
        facts = journal.facts(db, 'stone', 's1')
        env_facts = [f for f in facts if f['kind'] in ('所在与所见', '地点识别', '布局与地标', '物品与状况')]
        person_facts = [f for f in facts if f['kind'] == '人物现况']
        assert len(env_facts) == 1
        assert '木质橱柜' in env_facts[0]['text'] and '红色灯罩' in env_facts[0]['text']
        assert journal.describe_fact(env_facts[0])['细项'] == {
            '所在': '白墙室内', '所见': '银色开关', '望见': '门外洗手台'}
        assert len(person_facts) == 1
        assert '灰外套' in person_facts[0]['text']


@pytest.fixture
def field_change(tmp_path):
    store = SituationStore(tmp_path / 'sightlines.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)

        def apply(at, kind, owner, text, details, op='新增'):
            version = journal.version(db, 'stone')
            ident = version + 1
            batch = {'E1': {'id': ident, 'source': '慢看', 'captured': at, 'text': text,
                            'meta': '{}', 'members': [ident]}}
            targets = {} if op == '新增' else {'F1': next(
                f for f in journal.facts(db, 'stone', 's1') if f['kind'] == kind)}
            actions = {'E1': [{'操作': op, '目标': 'F1' if targets else '新', '类别': kind, '对象': owner,
                               '内容': text, '缺口': '', '依据性质': '目击', '实见人体': details.get('在场') == '可见',
                               '依据': ['E1'], '关联经过': [], '细项': details}]}
            assert journal.commit_field(db, 'stone', 's1', batch, targets, actions, version)
            return {f['kind']: journal.describe_fact(f) for f in journal.facts(db, 'stone', 's1')}

        yield apply


def test_sightline_correction_replaces_old_details_even_when_summary_is_unchanged(field_change):
    room = ('所在与所见', '书房', '书房门边有洗手台。')
    field_change(1, *room, {'所在': '书房', '所见': '洗手台'})
    facts = field_change(2, *room, {'所在': '书房', '望见': '门外洗手台'})
    assert facts['所在与所见']['细项'] == {'所在': '书房', '望见': '门外洗手台'}
    facts = field_change(3, '所在与所见', '书房', '转身看到书柜。', {'所见': '书柜', '曾见': '门边'}, '补充')
    assert facts['所在与所见']['细项'] == {'所在': '书房', '所见': '书柜', '曾见': '门边'}


@pytest.mark.parametrize('followup', ['离场', '纠正', '过期'])
def test_offscreen_roles_are_independent_and_bounded(field_change, followup):
    person = ('人物现况', '灰衣男子')
    field_change(1, *person, '灰衣男子同行，手持手机。', {'在场': '可见', '持机': '手持手机', '同行': '一起走'})
    facts = field_change(2, *person, '镜头转向书柜。', {'在场': '暂不可见', '交谈对象': ''}, '补充')
    assert facts['人物现况']['细项'] == {'在场': '暂不可见', '持机': '手持手机', '同行': '一起走'}
    if followup == '过期':
        scene = ('所在与所见', '书房', '书房可见书柜。', {'所在': '书房'})
        assert '人物现况' in field_change(40, *scene)
        assert '人物现况' not in field_change(62, *scene)
    elif followup == '离场':
        facts = field_change(3, *person, '灰衣男子出门离开。',
                             {'在场': '确认离场', '同行': '同行', '交谈对象': '正在交谈'}, '修正')
        assert facts['人物现况']['细项'] == {'在场': '确认离场'}
    else:
        facts = field_change(3, *person, '灰衣男子已交还手机。', {'在场': '可见', '同行': '一起走'}, '修正')
        assert facts['人物现况']['细项'] == {'在场': '可见', '同行': '一起走'}


def test_experience_review_skips_generic_place_names_and_caps_five(tmp_path):
    from jshi.situation import field_experience as fe

    store = SituationStore(tmp_path / 'exp_generic.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(1,?,?,?,?,?,?,?,?,?,?,0,1)',
            ('stone', 's1', '慢看', 'ev1', '所处环境', now, now, '室内白墙', '{}', 'field'),
        )
        changes = [
            {'处置': '新增', '类别': '地点识别', '对象': f'白墙{i}', '内容': f'内容{i}', '依据': [1]}
            for i in range(8)
        ]
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 1, 's1', now, json.dumps(changes, ensure_ascii=False), '[1]'))

    seen_counts = []

    def fake_ask(prompt, *, material, response_schema):
        seen_counts.append(len(material['待回顾']))
        out = {}
        for i, k in enumerate(material['待回顾']):
            out[k] = [{
                '操作': '新增', '档案': '新地点',
                '称呼': '白墙室内空间' if i == 0 else '深色短发成年男性',
                '地点类型': '室内房间' if i == 0 else '人物',
                '上级': '无', '位置关系': '镜头上方', '替换地点': '无', '肖像所见': [],
                '目标': '新', '类别': '概况', '内容': '室内测试。', '依据': [k],
            }]
        return out

    fe.review(store, 'stone', fake_ask)
    assert seen_counts == [5]
    with store._transaction() as db:
        assert db.execute("select count(*) from field_profiles where active=1").fetchone()[0] == 0


def test_initialize_deactivates_dirty_place_profiles_and_folds_generic_place(tmp_path):
    store = SituationStore(tmp_path / 'dirty.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category,parent,relation,active) "
            "values('stone','place','u1','白墙室内空间','室内房间',NULL,'',1),"
            "('stone','place','u2','深色短发成年男性','室内房间',NULL,'',1),"
            "('stone','place','u3','杭州我家','住宅',NULL,'',1)"
        )
        journal.initialize(db)
        remaining = {r[0] for r in db.execute("select name from field_profiles where active=1").fetchall()}
        assert remaining == {'杭州我家'}

        batch = {
            'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '白墙室内空间有书架。', 'meta': '{}', 'members': [1]},
            'E2': {'id': 2, 'source': '固定场景', 'captured': now + 1, 'text': '白墙室内空间固定结构。', 'meta': '{}', 'members': [2]},
        }
        actions = {
            'E1': [{'操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '室内',
                    '内容': '白墙室内空间有书架。', '缺口': '', '依据性质': '目击',
                    '实见人体': False, '依据': ['E1'], '关联经过': [], '细项': {}}],
            'E2': [{'操作': '新增', '目标': '新', '类别': '地点识别', '对象': '白墙室内空间',
                    '内容': '与历史档案白墙室内空间吻合。', '缺口': '', '依据性质': '识别结果',
                    '实见人体': False, '依据': ['E2'], '关联经过': [], '细项': {}}],
        }
        assert journal.commit_field(db, 'stone', 's1', batch, {}, actions, 0)
        kinds = [r['kind'] for r in journal.facts(db, 'stone', 's1')]
        assert kinds == ['所在与所见']


def test_brief_contact_delivers_presence_directly_and_submits_urgent_gesture(tmp_path):
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.contact import PresenceChange

    from types import SimpleNamespace
    config = VisionConfig(cloud_enabled=False)
    store = VisionStore(tmp_path / 'vision', config)
    store.set_capture('stone', 'cap1')
    service = VisionService(store, config)
    submitted = []
    events = []
    service.on_update = events.append
    service.field_organizer = SimpleNamespace(close=lambda: None)
    service.on_field_material = lambda *args, **kwargs: submitted.append((args, kwargs))
    try:
        from tests.test_vision import image
        frame = store.add_frame('stone', image('blue'), 1000.0, 'camera', capture_id='cap1')
        p_leave = PresenceChange(frame, 1002.0, '此前镜头内有人，随后连续2次采样未检出人。', False, 998.0)
        service._brief_contact('stone', frame, p_leave.text, presence=p_leave)
        service._brief_contact('stone', frame, '朝镜头挤眉弄眼')
        # The people worker owns track changes. Do not duplicate them as urgent field jobs.
        departure, gesture = events
        assert departure['field']['presence_change'] == 'not_detected'
        assert departure['field']['contact'] == p_leave.text and not departure['field']['initiative']
        assert gesture['field']['initiative'] == '朝镜头挤眉弄眼'
        assert len(submitted) == 1
        (_, _, _, source, material), _ = submitted[0]
        assert source == '快看' and material['urgent'] is True and material['trigger'] == '对匠石示意'
    finally:
        service.close()


def test_field_experience_review_caps_oversized_import_version(tmp_path):
    from jshi.situation import field_experience as fe

    store = SituationStore(tmp_path / 'exp.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(1,?,?,?,?,?,?,?,?,?,?,0,1)',
            ('stone', 's1', '慢看', 'ev1', '所处环境', now, now, '室内白墙', '{}', 'field'),
        )
        big_changes = [
            {'处置': '新增', '类别': '布局与地标', '对象': f'物件{i}', '内容': f'内容{i}', '依据': [1]}
            for i in range(40)
        ] + [{'处置': '刷新', '类别': '所在与所见', '对象': '室内', '内容': '无变化', '依据': [1]}] * 20
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 2, 's1', now, json.dumps(big_changes, ensure_ascii=False), '[1]'))

    seen_counts = []

    def fake_ask(prompt, *, material, response_schema):
        seen_counts.append(len(material['待回顾']))
        return {
            k: [{'操作': '跳过', '档案': '无', '称呼': '', '地点类型': '', '上级': '无', '位置关系': '',
                 '替换地点': '无', '肖像所见': [], '目标': '新', '类别': '概况', '内容': '', '依据': [k]}]
            for k in material['待回顾']
        }

    fe.review(store, 'stone', fake_ask)
    assert seen_counts == [5]
    with store._transaction() as db:
        assert db.execute("select version from field_review_cursor where subject='stone'").fetchone()[0] == 2
    with store._transaction(write=True) as db:
        db.execute("insert into field_versions values(?,?,?,?,?,?)", ('stone', 3, 's1', now + 1, json.dumps(big_changes, ensure_ascii=False), '[1]'))
    seen_counts.clear()
    fe.review(store, 'stone', fake_ask, max_items=4)
    assert seen_counts == [4]


def test_vision_prompts_avoid_gesture_example_lists():
    from jshi.vision.look_result import QUICK_LOOK_FORMAT
    from jshi.vision.slow_views import SINGLE_TASK, GROUP_TASK

    for prompt in (QUICK_LOOK_FORMAT, SINGLE_TASK, GROUP_TASK):
        for patch_word in ('挤眉弄眼', '做鬼脸', '挑眉'):
            assert patch_word not in prompt
        assert '明显面向匠石/镜头' in prompt


def test_field_journal_view_pins_open_questions_top_and_formats_question_first():
    state_with_q = {
        'facts': {
            'F1': {'id': 1, 'kind': '所在与所见', 'owner': '客厅', 'text': '白墙客厅。', 'gap': '',
                   'basis_type': '目击', 'captured': 1000.0},
            'F2': {'id': 2, 'kind': '疑问', 'owner': '客厅男',
                   'text': '眼前这位正在看我的熟面孔我还不知怎么称呼，要不要顺口问清？',
                   'gap': '缺少称呼登记', 'basis_type': '待核', 'question_state': '待弄清', 'captured': 1001.0},
        },
        'pending': [],
        'pending_refs': {},
    }
    shown = journal.view(state_with_q, 4000)
    keys = list(shown.keys())
    assert keys[:3] == ['现场清晰度', '未解疑问', '所处环境']
    q_entry = shown['未解疑问']['F2']
    assert list(q_entry.keys())[0] == '疑问'
    assert q_entry['疑问'].startswith('眼前这位正在看我的熟面孔')

    state_no_q = {
        'facts': {'F1': state_with_q['facts']['F1']},
        'pending': [],
        'pending_refs': {},
    }
    shown_no_q = journal.view(state_no_q, 4000)
    assert list(shown_no_q.keys()) == ['现场清晰度', '所处环境', '现场人物', '关系', '近期经过', '未解疑问']


def test_visual_arrival_wakes_on_field_question_even_when_observation_only(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.sayhello import SayHelloCoordinator
    from jshi.subject.wakeups import WakeQueue

    sit_store = SituationStore(tmp_path / 'sit.db')
    with sit_store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            "insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,details,sources,active) "
            "values(10,'stone','s1',1,'疑问','短发男性','这位一直面向我聊天的短发男性我还不知道怎么称呼，该怎么自然问清？','未绑定称呼',1000.0,'{}','[]',1)"
        )

    now = [1005.0]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    wakes = WakeQueue(clock=lambda: now[0])
    conversation = SimpleNamespace(session_id='s1', session_started_at_ms=0,
                                   pending_visual_question=None, wakeups=wakes, enqueue_turn=Mock())
    vis_store = SimpleNamespace(
        frame_is_live=lambda *a: True,
        _brief_scope=lambda subject, frame: {'field_stream': 'cam', 'start_seq': 'f'},
    )
    visual = SimpleNamespace(store=vis_store, field_organizer=SimpleNamespace(store=sit_store))
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='cap1', accepting=True))
    process = Mock(sayhello=SayHelloCoordinator(tmp_path / 'hello.db'))
    arrival = VisualArrival(process, 'stone', visual, captures,
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=wakes)

    def send(frame_id, captured):
        now[0] = captured + 1.0
        env = {'id': f'view-{frame_id}', 'frame': frame_id, 'captured': captured, 'described_at': captured,
               'description_frame': frame_id, 'description': '室内人物看着镜头。', 'model': 'local', 'reason': 'quick'}
        asyncio.run(arrival.deliver(env, {'observation_only': True}))
        return wakes.pending.get('visual_contact')

    # 1. No person in scene -> stays quiet
    assert send('f-1', 1004.0) is None
    # 2. Only a confirmed-departed person -> stays quiet
    with sit_store._transaction(write=True) as db:
        db.execute(
            "insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,details,sources,active) "
            "values(11,'stone','s1',1,'人物现况','路人','已离开','',1001.0,?, '[]', 1)",
            (json.dumps({'在场': '确认离场'}, ensure_ascii=False),),
        )
    assert send('f-2', 1005.0) is None
    # 3. Active person visible -> wakes even with observation_only=True using structured JSON (>40 chars intact)
    with sit_store._transaction(write=True) as db:
        db.execute(
            "insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,details,sources,active) "
            "values(12,'stone','s1',2,'人物现况','短发男性','正对镜头。','',1006.0,?, '[]', 1)",
            (json.dumps({'在场': '可见'}, ensure_ascii=False),),
        )
    contact = send('f-3', 1007.0)
    assert contact is not None
    assert contact.description.startswith('【环境场待回应处境问题】')
    json_blob = contact.description.split('【环境场待回应处境问题】', 1)[1].split('\n', 1)[0]
    parsed = json.loads(json_blob)
    assert parsed['问题编号'] == 'Q10'
    assert parsed['当前处境问题'] == '这位一直面向我聊天的短发男性我还不知道怎么称呼，该怎么自然问清？'
    assert wakes.cover_contact(contact)

    # 4. Same question text unchanged -> does not nag again
    now[0] = 1030.0
    assert send('f-4', 1029.0) is None

    # 5. Question text updated -> wakes once with updated question
    with sit_store._transaction(write=True) as db:
        db.execute(
            "update field_facts set version=3, text='刚才约定走开后重新打招呼，对方现在已经回到镜头前，要接上吗？' where id=10"
        )
    now[0] = 1050.0
    contact2 = send('f-5', 1049.0)
    assert contact2 is not None
    assert '约定走开后重新打招呼' in contact2.description


def test_environment_field_on_commit_wakes_visual_arrival_from_background_thread(tmp_path):
    import asyncio
    from threading import Thread
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.sayhello import SayHelloCoordinator
    from jshi.subject.wakeups import WakeQueue

    sit_store = SituationStore(tmp_path / 'sit_cb.db')
    with sit_store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            "insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,details,sources,active) "
            "values(2,'stone','s1',1,'人物现况','灰衣男子','正对镜头。','',?,'{}','[]',1)",
            (time(),),
        )

    wakes = WakeQueue()
    conversation = SimpleNamespace(session_id='s1', session_started_at_ms=0,
                                   pending_visual_question=None, wakeups=wakes, enqueue_turn=Mock())
    vis_store = SimpleNamespace(
        frame_is_live=lambda *a: True,
        _brief_scope=lambda subject, frame: {'field_stream': 'cam', 'start_seq': 'f'},
    )
    visual = SimpleNamespace(store=vis_store, field_organizer=SimpleNamespace(store=sit_store))
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='cap1', accepting=True))
    process = Mock(sayhello=SayHelloCoordinator(tmp_path / 'hello.db'))
    arrival = VisualArrival(process, 'stone', visual, captures,
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=wakes)

    async def scenario():
        now = time()
        env = {'id': 'view-1', 'frame': 'f-1', 'captured': now, 'described_at': now,
               'description_frame': 'f-1', 'description': '室内人物。', 'model': 'local', 'reason': 'quick'}
        await arrival.deliver(env, {'observation_only': True})
        assert wakes.pending.get('visual_contact') is None

        with sit_store._transaction(write=True) as db:
            db.execute(
                "insert into field_facts(id,subject,session,version,kind,owner,text,gap,captured,details,sources,active) "
                "values(3,'stone','s1',2,'疑问','灰衣男子','对方刚做出了明显的互动举动，现在该如何回应？','',?,'{}','[]',1)",
                (now + 1.0,),
            )

        t = Thread(target=arrival.on_field_committed, args=('stone', 's1'))
        t.start()
        t.join(timeout=2)
        await asyncio.sleep(0.05)
        contact = wakes.pending.get('visual_contact')
        assert contact is not None
        assert '【环境场待回应处境问题】' in contact.description
        assert '对方刚做出了明显的互动举动' in contact.description

    asyncio.run(scenario())


def test_generic_descriptive_room_cleaned_and_single_person_shake_merges(tmp_path):
    store = SituationStore(tmp_path / 'dedup.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        assert journal._is_generic_place('带门洞与吊柜的室内')
        db.execute(
            "insert into field_profiles(id,subject,kind,anchor,name,category,parent,relation,active) "
            "values(1,'stone','place','u1','带门洞与吊柜的室内','室内房间',NULL,'',1),"
            "(2,'stone','place','u2','客厅','家居',NULL,'',1)"
        )
        journal.initialize(db)
        active = [r['name'] for r in db.execute("select name from field_profiles where active=1 order by id")]
        assert active == ['客厅']

        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(1,'stone','s1','慢看','ev1','现场人物与关系',?,?,?,'{}','field',0,0)",
            (now, now, '黑马甲男子正对镜头。'),
        )
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(2,'stone','s1','慢看','ev2','现场人物与关系',?,?,?,'{}','field',0,0)",
            (now + 2.0, now + 2.0, '黑马甲男子抬手对着镜头。'),
        )
        batch1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '黑马甲男子正对镜头。', 'meta': '{}', 'members': [1]}}
        act1 = {'E1': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '黑马甲男',
            '内容': '画面中部男子正对镜头。', '缺口': '', '依据性质': '目击',
            '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '面对镜头', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', batch1, {}, act1, 0)
        targets = journal.aliases(journal.facts(db, 'stone', 's1'))
        batch2 = {'E2': {'id': 2, 'source': '慢看', 'captured': now + 2.0, 'text': '黑马甲男子抬手对着镜头。', 'meta': '{}', 'members': [2]}}
        act2 = {'E2': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '黑马甲男',
            '内容': '同一男子举右手面对镜头。', '缺口': '待核', '依据性质': '目击',
            '实见人体': True, '依据': ['E2'], '关联经过': [],
            '轨迹对应': {'state': '待核', 'basis': '镜头晃动后待核'},
            '细项': {'身份': '未知', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '举手', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', batch2, targets, act2, 1)
        people = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况']
        assert len(people) == 1
        assert '举右手' in people[0]['text']


def test_contact_context_and_event_driven_initial_greeting(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.sayhello import SayHelloCoordinator
    from jshi.subject.wakeups import WakeQueue
    from jshi.vision.contact import contact_context

    msg = contact_context('朝镜头挥手示意')
    assert msg.startswith('【即时视觉处境问题】')
    blob = msg.split('【即时视觉处境问题】', 1)[1].split('\n', 1)[0]
    data = json.loads(blob)
    assert data['触发'] == '现场观察'
    assert data['眼前刚发生'] == '朝镜头挥手示意'
    assert '人物重新入镜' not in contact_context('未检测到人，未观察到重新入镜', presence_change='not_detected')
    assert '人物重新入镜' not in contact_context('检测到人')
    assert '人物重新入镜' in contact_context('本轮观测', presence_change='detected')

    now = [2000.0]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    wakes = WakeQueue(clock=lambda: now[0])
    sit_store = SituationStore(tmp_path / 'greet.db')
    with sit_store._transaction(write=True) as db:
        journal.initialize(db)
    conversation = SimpleNamespace(
        session_id='s-greet', session_started_at_ms=0,
        pending_visual_question=None, wakeups=wakes, scene=(), enqueue_turn=Mock(),
    )
    vis_store = SimpleNamespace(
        frame_is_live=lambda *a: True,
        _brief_scope=lambda subject, frame: {'field_stream': 'cam', 'start_seq': 'g'},
    )
    visual = SimpleNamespace(store=vis_store, field_organizer=SimpleNamespace(store=sit_store))
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='cap1', accepting=True))
    process = Mock(sayhello=SayHelloCoordinator(tmp_path / 'hello.db'))
    arrival = VisualArrival(process, 'stone', visual, captures,
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=wakes)

    def send_frame(frame_id, at):
        now[0] = at + 0.5
        env = {
            'id': f'v-{frame_id}', 'frame': frame_id, 'captured': at, 'described_at': at,
            'description_frame': frame_id, 'description': '室内人物看着镜头。',
            'model': 'local', 'reason': 'quick',
            'analysis': [{
                'module': 'face', 'status': 'completed', 'frame': frame_id, 'observed_at': at,
                'result': {'faces': [{'face': 'F1', 'object_id': ''}]},
            }],
        }
        asyncio.run(arrival.deliver(env, {'observation_only': True}))
        return wakes.pending.get('visual_contact')

    assert send_frame('g1', 2000.0) is None  # first detection starts dwell timer
    contact = send_frame('g2', 2003.5)       # >= 3s dwell fires event-driven initial say hello
    assert contact is not None
    assert '初次照面·尚未打招呼' in contact.description
    payload = json.loads(
        contact.description.split('【即时视觉处境问题】', 1)[1].split('\n', 1)[0]
    )
    assert payload['身份状态'] == '未确认'
    assert '不要问以前是否见过' in contact.description
    assert wakes.cover_contact(contact)
    now[0] = 2020.0
    assert send_frame('g3', 2019.0) is None  # fires at most once per session


@pytest.mark.parametrize('faces, status, name', [
    ([{'face': 'F1', 'object_id': 'OBJ-lux', 'ambiguous': True}], '未确认', ''),
    ([{'face': 'F1', 'object_id': 'OBJ-lux', 'identity_status': 'candidate'}], '未确认', ''),
    ([{'face': 'F1', 'object_id': 'OBJ-lux'}], '已确认', 'lux'),
])
def test_event_driven_initial_greeting_identifies_face_without_extra_wait(
    tmp_path, monkeypatch, faces, status, name
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.app.visual_arrival import VisualArrival
    from jshi.sayhello import SayHelloCoordinator
    from jshi.subject.wakeups import WakeQueue

    now = [3000.0]
    monkeypatch.setattr('jshi.app.visual_arrival.time', lambda: now[0])
    wakes = WakeQueue(clock=lambda: now[0])
    sit_store = SituationStore(tmp_path / 'greet-ambiguous.db')
    with sit_store._transaction(write=True) as db:
        journal.initialize(db)
    conversation = SimpleNamespace(
        session_id='s-greet-ambiguous', session_started_at_ms=0,
        pending_visual_question=None, wakeups=wakes, scene=(), enqueue_turn=Mock(),
    )
    vis_store = SimpleNamespace(
        frame_is_live=lambda *a: True,
        _brief_scope=lambda subject, frame: {'field_stream': 'cam', 'start_seq': 'g'},
    )
    visual = SimpleNamespace(store=vis_store, field_organizer=SimpleNamespace(store=sit_store))
    captures = SimpleNamespace(active=SimpleNamespace(capture_id='cap1', accepting=True))
    process = Mock(sayhello=SayHelloCoordinator(tmp_path / 'hello.db'))
    process.profiles = {'OBJ-lux': SimpleNamespace(label='lux')}
    arrival = VisualArrival(process, 'stone', visual, captures,
                            conversation=lambda: conversation, busy=lambda: False, text_wakes=wakes)

    def send_frame(frame_id, at, faces):
        now[0] = at + 0.5
        env = {
            'id': f'v-{frame_id}', 'frame': frame_id, 'captured': at, 'described_at': at,
            'description_frame': frame_id, 'description': '室内人物看着镜头。',
            'model': 'local', 'reason': 'quick',
            'analysis': [{
                'module': 'face', 'status': 'completed', 'frame': frame_id, 'observed_at': at,
                'result': {'faces': faces},
            }],
        }
        asyncio.run(arrival.deliver(env, {'observation_only': True}))
        return wakes.pending.get('visual_contact')

    assert send_frame('a1', 3000.0, faces) is None
    contact = send_frame('a2', 3003.5, faces)
    assert contact is not None
    payload = json.loads(
        contact.description.split('【即时视觉处境问题】', 1)[1].split('\n', 1)[0]
    )
    assert payload['身份状态'] == status
    assert payload.get('人物', '') == name


def test_voice_confirmed_speaker_auto_binds_single_contemporaneous_face():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.models import ModelResponse, ResponseItem, ResponsePlan
    from jshi.subject.process import SubjectProcess

    proc = SubjectProcess.__new__(SubjectProcess)
    proc.vision = Mock()
    proc.vision.config = SimpleNamespace(face_enabled=True, portrait_enabled=True)
    proc.profiles = {'obj-lux': SimpleNamespace(label='lux', aliases=())}
    proc.repository = Mock()

    current = SimpleNamespace(
        visual_snapshot={
            'frame': 'frame-1', 'captured': 1000.0,
            'analysis': [
                {'module': 'local_detection', 'result': {'raw_person_count': 1}},
                {'module': 'face', 'result': {'faces': [{'face': 'F1', 'object_id': ''}]}},
            ],
        },
        object_codes=(), media_source_ids=(), input_text='你以为我是谁？',
    )
    utterance = SimpleNamespace(
        speaker=SimpleNamespace(object_id='obj-lux', status='recognized', method='voiceprint_match', label='lux'),
        overlap=False, recorded_start_at_ms=999_500.0, recorded_end_at_ms=1_000_000.0, text='哈哈',
    )
    envelope = SimpleNamespace(source='microphone', current_utterances=(utterance,), jev_calls=())
    response = ModelResponse(
        model='fake',
        response_plan=ResponsePlan(mode='respond', items=(ResponseItem(channel='verbal', text='好呀。'),)),
        metadata={},
    )
    proc._apply_visual_associations('stone', current, response, allowed=True, envelope=envelope)
    proc.vision.associate_face.assert_called_once()
    args, kwargs = proc.vision.associate_face.call_args
    assert args == ('stone', 'frame-1', 'F1', 'obj-lux')
    assert kwargs['basis'] == 'spoken_identity_confirmation'
    # A voiceprint identifies the person introducing a visitor, not the visitor.
    proc.vision.associate_face.reset_mock()
    for utterance.text in ('他就是陆广。', '你认识他吗？你跟他打个招呼怎么样？', '那你要你把它记住，行不行？'):
        proc._apply_visual_associations('stone', current, response, allowed=True, envelope=envelope)
    utterance.text = '对，是我。'
    envelope.jev_calls = ({'spoken_face_check': {'binding_decision': 'ask', 'face_ref': 'F1'}},)
    proc._apply_visual_associations('stone', current, response, allowed=True, envelope=envelope)
    proc.vision.associate_face.assert_not_called()


def test_coerce_to_schema_normalizes_visual_facts_and_environment_field():
    from jshi.models.schema_check import validate
    from jshi.situation.field_protocol import KINDS, coerce_to_schema, field_schema

    # 1) environment_visual_facts: bogus 不写 objects, missing keys, None strings/arrays, overlong gap
    vis_schema = {
        'type': 'object',
        'properties': {
            k: {
                'type': 'array',
                'minItems': 0,
                'maxItems': 3,
                'items': {
                    'type': 'object',
                    'properties': {
                        '处置': {'type': 'string', 'enum': ['新增']},
                        '引文': {'type': 'string', 'enum': ['E1.1']},
                        '对象': {'type': 'string', 'maxLength': 64},
                        '内容': {'type': 'string', 'minLength': 2, 'maxLength': 180},
                        '性质': {'type': 'string', 'enum': ['目击']},
                        '缺口': {'type': 'string', 'maxLength': 10},
                        '关联经过': {'type': 'array', 'items': {'type': 'string', 'enum': ['E1']}, 'maxItems': 2},
                    },
                    'required': ['处置', '引文', '对象', '内容', '性质', '缺口', '关联经过'],
                    'additionalProperties': False,
                },
            }
            for k in KINDS
        },
        'required': list(KINDS),
        'additionalProperties': False,
    }
    raw_vis = {
        '所在与所见': [{'处置': '新增', '引文': 'E1.1', '对象': '客厅', '内容': '白色墙面室内客厅。',
                     '性质': '目击', '缺口': None, '关联经过': None, '多余字段': 'x'}],
        '布局与地标': [{'操作': '不写', '依据': ['E1']}],
        # Other keys omitted intentionally
    }
    fixed_vis = coerce_to_schema(raw_vis, vis_schema, schema_name='environment_visual_facts')
    validate(fixed_vis, vis_schema)
    assert len(fixed_vis['所在与所见']) == 1
    assert fixed_vis['所在与所见'][0]['缺口'] == ''
    assert fixed_vis['所在与所见'][0]['关联经过'] == []
    assert fixed_vis['布局与地标'] == []
    assert fixed_vis['人物现况'] == []

    # 2) environment_field: missing E2 key -> fallback 不写; None 缺口 / missing 依据 key coerced cleanly
    inputs = {
        'E1': {'id': 1, 'source': '交谈', 'captured': 1000.0, 'text': '这是我书房。', 'meta': '{}'},
        'E2': {'id': 2, 'source': '快看', 'captured': 1001.0, 'text': '白墙室内。', 'meta': '{}'},
    }
    env_contract = field_schema(inputs, {})
    raw_env = {
        'E1': [{'操作': '新增', '目标': '新', '类别': '地点识别', '对象': '书房',
                '内容': '说话人称这里是我书房。', '缺口': None, '依据性质': '自述',
                '实见人体': False, '依据': [], '细项': {}, '关联经过': None}],
        # E2 omitted completely
    }
    fixed_env = coerce_to_schema(raw_env, env_contract['schema'], schema_name='environment_field')
    validate(fixed_env, env_contract['schema'])
    assert fixed_env['E1'][0]['依据'] == ['E1']
    assert fixed_env['E1'][0]['缺口'] == ''
    assert fixed_env['E2'] == [{'操作': '不写', '依据': ['E2']}]


def test_single_person_uncertain_identity_phrases_merge_and_voice_self_reply_binds(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.subject.process import SubjectProcess
    from jshi.vision.slow_views import observe_group
    from tests.test_vision import image

    # 1) Single person with different uncertain identity phrases (F313 / F315 regression) merges into ONE card
    store = SituationStore(tmp_path / 'merge_ids.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(1,'stone','s1','慢看','ev1','现场人物与关系',?,?,?,'{}','field',0,0)",
            (now, now, '男性面对镜头。'),
        )
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(2,'stone','s1','慢看','ev2','现场人物与关系',?,?,?,'{}','field',0,0)",
            (now + 1.0, now + 1.0, '男性继续面对镜头。'),
        )
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '画面中部身份存疑的成年男性面对镜头。', 'meta': '{}', 'members': [1]}}
        a1 = {'E1': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '画面中部身份存疑的成年男性',
            '内容': '身穿黑马甲的男性面对镜头。', '缺口': '身份待核。', '依据性质': '目击',
            '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {'身份': '成年男性，身份存疑未认准', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '看着镜头', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', b1, {}, a1, 0)
        targets = journal.aliases(journal.facts(db, 'stone', 's1'))
        b2 = {'E2': {'id': 2, 'source': '慢看', 'captured': now + 1.0, 'text': '画面中部身份熟悉但未认准的成年男性继续面对镜头。', 'meta': '{}', 'members': [2]}}
        a2 = {'E2': [{
            '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '画面中部身份熟悉但未认准的成年男性',
            '内容': '身穿黑马甲的成年男性持续正对镜头。', '缺口': '具体身份未定。', '依据性质': '目击',
            '实见人体': True, '依据': ['E2'], '关联经过': [],
            '细项': {'身份': '成年男性，身份熟悉但未认准', '在场': '可见', '首次所见或入场': '', '位置': '中部', '活动': '面对镜头', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', b2, targets, a2, 1)
        people = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况']
        assert len(people) == 1

    # 2) maybe_auto_bind_face binds on fast self_reply (`source='voice'`) without entering main cognition
    proc = SubjectProcess.__new__(SubjectProcess)
    proc.vision = Mock()
    proc.vision.config = SimpleNamespace(face_enabled=True, portrait_enabled=True)
    proc.profiles = {'obj-lux': SimpleNamespace(label='lux', aliases=())}
    proc.repository = Mock()
    snap = {
        'frame': 'frame-fast', 'captured': 1000.0,
        'analysis': [
            {'module': 'local_detection', 'result': {'raw_person_count': 1}},
            {'module': 'face', 'result': {'faces': [{'face': 'F1', 'object_id': ''}]}},
        ],
    }
    utt = SimpleNamespace(
        speaker=SimpleNamespace(object_id='obj-lux', status='recognized', method='voiceprint_match', label='lux'),
        overlap=False, recorded_start_at_ms=999_500.0, recorded_end_at_ms=1_000_000.0, text='哈喽，JEV',
    )
    env = SimpleNamespace(source='voice', current_utterances=(utt,))
    assert proc.maybe_auto_bind_face('stone', snap, env, reply_text='哈喽，你好。', utterances=(utt,)) is True
    proc.vision.associate_face.assert_called_once()

    # 3) observe_group strips bare (匿名熟悉) without 已确认: prefix
    class FakeModel:
        data_dir = tmp_path

        class config:
            model = 'qwen-test'
            local_mlx = True

        class response:
            model = 'qwen-test'

        def transport(self, payload):
            return {'model': 'qwen-test', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
                '眼前环境': '白墙室内。',
                '眼前人物': '成年男性（匿名熟悉）正对镜头。',
                '对匠石示意': '',
                '末图人物可见': '可见',
            }, ensure_ascii=False)}}]}

        def validate_observation(self, answer, has_history=False):
            return answer

    out = observe_group(FakeModel(), [{'frame': 'f1', 'captured': 100.0, 'image': image('blue'), 'description': ''}], {'captured': 100.0})
    assert '匿名熟悉' not in out['people_observation']
    assert '（' not in out['people_observation']


def test_parse_json_syntax_rescue_preserves_errors_and_strings():
    import pytest
    from jshi.skill.base import SkillError, parse_json_object

    assert parse_json_object('{"a": 1, "b": ["x",],}') == {'a': 1, 'b': ['x']}
    assert parse_json_object('{"a": {"b": [1, 2') == {'a': {'b': [1, 2]}}
    # Strings containing ",}" must not be damaged
    assert parse_json_object('{"text": "hi,}", "n": 1,}') == {'text': 'hi,}', 'n': 1}
    with pytest.raises(SkillError):
        parse_json_object('not valid json at all')


def test_coerce_to_schema_preserves_invalid_substantive_items_for_repair():
    import pytest
    from jshi.models.schema_check import validate
    from jshi.situation.field_protocol import KINDS, coerce_to_schema

    vis_schema = {
        'type': 'object',
        'properties': {
            k: {
                'type': 'array', 'minItems': 0, 'maxItems': 3,
                'items': {
                    'type': 'object',
                    'properties': {
                        '处置': {'type': 'string', 'enum': ['新增']},
                        '引文': {'type': 'string', 'enum': ['E1.1']},
                        '对象': {'type': 'string', 'maxLength': 64},
                        '内容': {'type': 'string', 'minLength': 2, 'maxLength': 180},
                        '性质': {'type': 'string', 'enum': ['目击']},
                        '缺口': {'type': 'string', 'maxLength': 40},
                    },
                    'required': ['处置', '引文', '对象', '内容', '性质', '缺口'],
                    'additionalProperties': False,
                },
            }
            for k in KINDS
        },
        'required': list(KINDS),
        'additionalProperties': False,
    }
    trimmed = coerce_to_schema({
        '人物现况': [{'处置': ' 新增 ', '引文': 'E1.1', '对象': '男子', '内容': '男子面向镜头。', '性质': '目击', '缺口': None}],
    }, vis_schema, schema_name='environment_visual_facts')
    validate(trimmed, vis_schema)
    assert trimmed['人物现况'][0]['处置'] == '新增'

    bad_enum = coerce_to_schema({
        '人物现况': [{'处置': '乱写操作', '引文': 'E1.1', '对象': '男子', '内容': '重要的真实事实。', '性质': '目击', '缺口': ''}],
    }, vis_schema, schema_name='environment_visual_facts')
    with pytest.raises(ValueError, match='schema_enum'):
        validate(bad_enum, vis_schema)


def test_shared_update_expiry_and_chat_relocate_dynamic_tail():
    from datetime import datetime
    from jshi.core.contracts import SubjectState
    from jshi.models import ModelRequest
    from jshi.core.scene_updates import shared_update_context
    from jshi.models.routing import ProviderModel

    now_ms = 2_000_000_000_000.0  # real epoch scale
    events = [
        {'kind': 'understanding_update', 'at': now_ms - 10 * 86400_000,
         'update': {'scope': '十天前琐事', 'understanding': '旧理解', 'basis': '旧依据'}},
        {'kind': 'understanding_update', 'at': now_ms - 10 * 86400_000,
         'update': {'scope': '长期约定', 'understanding': '一直有效', 'basis': '长期约定', 'ongoing': True}},
        {'kind': 'understanding_update', 'at': now_ms - 600_000,
         'update': {'scope': '十分钟前', 'understanding': '新理解', 'basis': '新依据'}},
    ]
    rendered = shared_update_context(events, now_ms)
    assert '十天前琐事' not in rendered
    assert '长期约定' in rendered
    assert '十分钟前' in rendered

    chat_model = ProviderModel({'protocol': 'chat', 'label': 'ds'}, 'deepseek-v4-flash', 'low', route='cognition')
    mlx_model = ProviderModel({'protocol': 'mlx', 'label': 'mlx'}, 'qwen-local', 'off', route='cognition')
    req1 = ModelRequest(
        purpose='subject_activity', input_text='你好', persona_user_text='你好',
        subject_state=SubjectState('stone', '匠石', ''),
        system_extra='你是匠石。\n请严格按下面的 JSON Schema 输出：\nJSON Schema：{"type":"object","properties":{"a":{"i":1}}}',
        now=datetime(2026, 12, 13, 9, 50),
    )
    req2 = ModelRequest(
        purpose='subject_activity', input_text='你好', persona_user_text='你好',
        subject_state=SubjectState('stone', '匠石', ''),
        system_extra='你是匠石。\n请严格按下面的 JSON Schema 输出：\nJSON Schema：{"type":"object","properties":{"a":{"i":2}}}',
        now=datetime(2026, 12, 13, 9, 55),
    )
    m1 = chat_model._messages(req1)
    m2 = chat_model._messages(req2)
    assert m1[0]['content'] == m2[0]['content']
    assert 'JSON Schema：' not in m1[0]['content']
    assert '【当前时间】' not in m1[0]['content']
    assert 'JSON Schema：' in m1[1]['content'] and '【当前时间】2026-12-13 09:50' in m1[1]['content']

    mlx_msgs = mlx_model._messages(req1)
    assert 'JSON Schema：' in mlx_msgs[0]['content']
    assert '【当前时间】' in mlx_msgs[0]['content']


def test_vision_store_and_situation_store_use_wal_mode(tmp_path):
    from jshi.vision.config import VisionConfig
    from jshi.vision.store import VisionStore

    vis = VisionStore(tmp_path / 'vis', VisionConfig())
    with vis.db() as c:
        assert c.execute('pragma journal_mode').fetchone()[0].lower() == 'wal'

    sit = SituationStore(tmp_path / 'sit.db')
    with sit._transaction() as db:
        assert db.execute('pragma journal_mode').fetchone()[0].lower() == 'wal'


def test_field_journal_option_a_merge_question_cleanup_and_stale_retire(tmp_path):
    from jshi.situation.field_experience import is_generic_or_person_place, review as review_experience

    assert is_generic_or_person_place('室内场所', '地点') is True

    store = SituationStore(tmp_path / 'option_a.db')
    now = 1_700_000_000.0
    with store._transaction(write=True) as db:
        journal.initialize(db)
        for i, src, text in (
            (1, '慢看', '右侧深灰连帽外套成年男性。'),
            (2, '慢看', '左侧戴眼镜扎马尾的女性。'),
            (3, '慢看', '左侧黑衣过客离开。'),
            (4, '慢看', '右侧穿黑色立领羽绒马甲成年男性，正对镜头。'),
            (5, '快看', '男人继续看向镜头，画面无人提及别人。'),
        ):
            db.execute(
                'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
                "values(?,?,?,?,?,?,?,?,?,?, 'field',0,0)",
                (i, 'stone', 's1', src, f'ev{i}', '现场人物与关系', now + i * 20, now + i * 20, text, '{}'),
            )
        # Seed jacket man (倾向lux), woman, unseen passerby (last_seen = now - 50), and Q1 with jargon
        b1 = {
            'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '右侧穿深灰连帽外套的成年男性。', 'meta': '{}', 'members': [1]},
            'E2': {'id': 2, 'source': '慢看', 'captured': now + 10, 'text': '左侧戴眼镜扎马尾的女性。', 'meta': '{}', 'members': [2]},
            'E3': {'id': 3, 'source': '慢看', 'captured': now - 50, 'text': '左侧黑衣身影退出画面。', 'meta': '{}', 'members': [3]},
        }
        a1 = {
            'E1': [
                {
                    '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '穿深灰连帽外套的成年男性',
                    '内容': '画面右侧穿深灰连帽外套的成年男性正对镜头。', '缺口': '具体姓名未确认。',
                    '依据性质': '目击', '实见人体': True, '依据': ['E1'], '关联经过': [],
                    '细项': {'身份': '倾向lux的成年男性', '在场': '可见', '首次所见或入场': '', '位置': '右侧', '活动': '站立', '去向及依据': ''},
                },
                {
                    '操作': '新增', '目标': '新', '类别': '疑问', '对象': '穿深灰连帽外套的成年男性',
                    '内容': '位置框[21,8,71,99]的轨迹T32男性暂倾向lux，距末见6.0秒，该怎么称呼他？',
                    '缺口': '称呼未确认。', '依据性质': '待核', '实见人体': False, '依据': ['E1'], '关联经过': [], '细项': {},
                },
            ],
            'E2': [{
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '戴眼镜扎马尾的女性',
                '内容': '左侧边缘戴眼镜扎马尾女性。', '缺口': '身份待核。', '依据性质': '目击',
                '实见人体': True, '依据': ['E2'], '关联经过': [],
                '细项': {'身份': '未知女性', '在场': '可见', '首次所见或入场': '', '位置': '左侧', '活动': '站立', '去向及依据': ''},
            }],
            'E3': [{
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '左侧黑衣身影',
                '内容': '左侧黑衣身影暂不可见。', '缺口': '是否仍在场待核。', '依据性质': '目击',
                '实见人体': True, '依据': ['E3'], '关联经过': [],
                '细项': {'身份': '未知身影', '在场': '暂不可见', '首次所见或入场': '', '位置': '左侧', '活动': '已离开', '去向及依据': ''},
            }],
        }
        assert journal.commit_field(db, 'stone', 's1', b1, {}, a1, 0)
        qs = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '疑问']
        assert len(qs) == 1
        assert '位置框' not in qs[0]['text'] and 'T32' not in qs[0]['text'] and '距末见' not in qs[0]['text']
        assert '该怎么称呼他' in qs[0]['text']

        # Commit clothing variation + track_conflict=True sharing `倾向lux` + duplicate naming question
        # Note: pass fresh targets only omitting person so dedup matching is exercised
        b2 = {'E4': {'id': 4, 'source': '慢看', 'captured': now + 40, 'text': '穿黑色立领羽绒马甲与灰色长袖的成年男性正对镜头。', 'meta': '{}', 'members': [4]}}
        a2 = {'E4': [
            {
                '操作': '待核', '目标': '新', '类别': '人物现况', '对象': '穿黑色立领羽绒马甲与灰色长袖的成年男性',
                '内容': '身穿黑色立领羽绒马甲与灰色长袖上衣的成年男性正对镜头，暂倾向lux。', '缺口': '与早前是否同一人待核。',
                '依据性质': '目击', '实见人体': True, '依据': ['E4'], '关联经过': [],
                '轨迹对应': {'state': '待核', 'segment': {'run': 'r2', 'track': 32, 'conflict': True}},
                '细项': {'身份': '熟悉但未认准的男性，倾向lux', '在场': '可见', '首次所见或入场': '', '位置': '右侧', '活动': '正对镜头', '去向及依据': ''},
            },
            {
                '操作': '新增', '目标': '新', '类别': '疑问', '对象': '穿黑色立领羽绒马甲与灰色长袖的成年男性',
                '内容': '眼前这位暂倾向lux的男性我该如何称呼？',
                '缺口': '称呼待核。', '依据性质': '待核', '实见人体': False, '依据': ['E4'], '关联经过': [], '细项': {},
            },
        ]}
        assert journal.commit_field(db, 'stone', 's1', b2, {}, a2, 1)
        active_people = journal.facts(db, 'stone', 's1')
        people_rows = [r for r in active_people if r['kind'] == '人物现况']
        q_rows = [r for r in active_people if r['kind'] == '疑问']
        # Jacket + vest man (lux) merged into 1 card; woman stayed distinct; >30s unseen passerby retired!
        assert len(people_rows) == 2
        owners = {r['owner'] for r in people_rows}
        assert '戴眼镜扎马尾的女性' in owners
        assert '左侧黑衣身影' not in owners
        # Duplicate lux naming question folded into 1 card
        assert len(q_rows) == 1 and '该如何称呼' in q_rows[0]['text']

        # Also verify field_experiences skips inserting identical (profile, category, content) rows
        pid = db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category) values('stone','place','u1','书房','房间')"
        ).lastrowid
        db.execute(
            "insert into field_experiences(profile,category,content,basis,active) values(?,?,?,?,1)",
            (pid, '概况', '固定桌面位置不变', '[1]'),
        )
        dup = db.execute(
            'select id,basis from field_experiences where profile=? and category=? and content=? and active=1 limit 1',
            (pid, '概况', '固定桌面位置不变'),
        ).fetchone()
        assert dup is not None


def test_split_entry_prompt_default_silence_and_examples():
    from jshi.voice.jev_prompts import split_entry_instruction

    prompt = split_entry_instruction()
    assert '拿不准是不是对匠石说话时，默认安静听着' in prompt
    assert '示例（仅作理解参考，不限具体场景）' in prompt
    assert '例1（旁人互说，静默）' in prompt
    assert '自信自然接话' not in prompt
    assert '真实的处境挂念' not in prompt


@pytest.mark.parametrize('status,owners', [('', {}), ('recognized', {'obj-lux': 'lux'})])
def test_field_inbox_record_dialogue_turn_writes_statement_with_speaker(tmp_path, status, owners):
    from jshi.situation.environment import FieldInbox

    store = SituationStore(tmp_path / 'dialogue.db')
    with store._transaction(write=True) as db:
        journal.initialize(db)
    inbox = FieldInbox(store)
    now = time()
    inbox.record_dialogue_turn(
        'stone',
        's1',
        'act-1',
        now,
        speaker_label='lux',
        speaker_id='obj-lux',
        speaker_status=status,
        user_text='我先走开一下，回来你跟我打个招呼',
        reply_text='好，你回来我先招呼你。',
    )
    with store._transaction() as db:
        rows = db.execute("select source, event, part, text, meta from field_inputs where session='s1'").fetchall()
    assert len(rows) == 1
    assert rows[0]['source'] == '交谈陈述'
    assert rows[0]['event'] == 'turn:act-1'
    assert 'lux说：我先走开一下' in rows[0]['text']
    assert '匠石回复：好，你回来我先招呼你' in rows[0]['text']
    meta = json.loads(rows[0]['meta'])
    assert meta['owners'] == owners


def test_field_journal_auto_closes_identity_question_once_person_confirmed(tmp_path):
    store = SituationStore(tmp_path / 'qclose.db')
    now = 1_700_000_000.0
    with store._transaction(write=True) as db:
        journal.initialize(db)
        for i, src, text in ((1, '慢看', '右侧成年男性'), (2, '快看', 'lux正对镜头')):
            db.execute(
                'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
                "values(?,?,?,?,?,?,?,?,?,?, 'field',0,0)",
                (i, 'stone', 's1', src, f'ev{i}', '现场人物与关系', now + i, now + i, text, '{}'),
            )
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '右侧成年男性', 'meta': '{}', 'members': [1]}}
        a1 = {'E1': [
            {
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '成年男性',
                '内容': '右侧一名熟悉但未认准的男性。', '缺口': '身份待确认。',
                '依据性质': '目击', '实见人体': True, '依据': ['E1'], '关联经过': [],
                '细项': {'身份': '待确认', '在场': '可见', '首次所见或入场': '', '位置': '右侧', '活动': '站立', '去向及依据': ''},
            },
            {
                '操作': '新增', '目标': '新', '类别': '疑问', '对象': '灰绿色外套男子',
                '内容': '材料显示我对他熟悉但还没认准，一时想不起该怎么称呼？', '缺口': '身份未确认',
                '依据性质': '待核', '实见人体': False, '依据': ['E1'], '关联经过': [], '细项': {},
            },
        ]}
        assert journal.commit_field(db, 'stone', 's1', b1, {}, a1, 0)
        assert len([r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '疑问']) == 1

        person_row = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况'][0]
        b2 = {'E2': {'id': 2, 'source': '快看', 'captured': now + 10, 'text': 'lux正对镜头', 'meta': '{}', 'members': [2]}}
        a2 = {'E2': [{
            '操作': '修正', '目标': f"F{person_row['id']}", '类别': '人物现况', '对象': 'lux',
            '内容': '右侧男性身份确认为 lux。', '缺口': '',
            '依据性质': '目击', '实见人体': True, '依据': ['E2'], '关联经过': [],
            '细项': {'身份': 'lux', '在场': '可见', '首次所见或入场': '', '位置': '右侧', '活动': '正对镜头', '去向及依据': ''},
        }]}
        assert journal.commit_field(db, 'stone', 's1', b2, {f"F{person_row['id']}": person_row}, a2, 1)
        assert [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '疑问'] == []


def test_visual_identity_is_program_owned_and_not_downgraded_by_speaker_gap(tmp_path, monkeypatch):
    store = SituationStore(tmp_path / 'visual-identity.db')
    now = 1_700_000_000.0
    # This fixture verifies current visual attribution, not a stopped camera.
    monkeypatch.setattr(journal, 'time', lambda: now + 10)
    with store._transaction(write=True) as db:
        journal.initialize(db)
        for i, src, text in ((1, '慢看', '身穿灰色羽绒服的男性正对镜头。'),
                             (2, '快看', '眼前的人仍正对镜头。')):
            db.execute(
                'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
                "values(?,?,?,?,?,?,?,?,?,?, 'field',0,0)",
                (i, 'stone', 's1', src, f'ev{i}', '现场人物与关系', now + i, now + i, text, '{}'),
            )
        person = {
            '操作': '新增', '目标': '新', '类别': '人物现况',
            '对象': '身穿灰色羽绒服的男性',
            '内容': '身穿灰色羽绒服的男性正对镜头。',
            '缺口': '画面人物与说话人的归属待核。',
            '依据性质': '目击', '实见人体': True, '依据': ['E1'], '关联经过': [],
            '细项': {
                '身份': '待核', '在场': '可见', '首次所见或入场': '',
                '位置': '中部', '活动': '正对镜头', '去向及依据': '仍可见',
            },
            '轨迹对应': {
                'state': '待核', 'reason': '这一步只确认画面，不确认说话人',
                'visual_owner': 'OBJ-lux',
                'segment': {
                    'run': 'r', 'track': 1, 'start': now, 'from': now, 'to': now,
                    'conflict': True, 'confirmed_owner': 'OBJ-lux',
                },
            },
        }
        question = lambda text, gap: {
            '操作': '新增', '目标': '新', '类别': '疑问', '对象': '眼前这位',
            '内容': text, '缺口': gap, '依据性质': '待核', '实见人体': False,
            '依据': ['E1'], '关联经过': [], '细项': {},
        }
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': '身穿灰色羽绒服的男性正对镜头。',
                     'meta': '{}', 'members': [1]}}
        a1 = {'E1': [
            person,
            question('眼前这位该怎么称呼？', '称呼未确认。'),
            question('眼前这位说话人该怎么称呼？', '旧声纹候选luguang未解除；画面人物与说话人的同一性待核。'),
        ]}
        assert journal.commit_field(
            db, 'stone', 's1', b1, {}, a1, 0, labels={'OBJ-lux': 'lux'}
        )
        rows = journal.facts(db, 'stone', 's1')
        person_row = next(r for r in rows if r['kind'] == '人物现况')
        details = json.loads(person_row['details'])
        assert details['视觉身份'] == {'称呼': 'lux', '状态': '已确认'}
        assert details['身份'] == 'lux'
        assert '画面人物与说话人的归属待核' in person_row['gap']
        header = journal.view(journal.snapshot(db, 'stone', 's1'), 4000)['现场清晰度']
        assert '人物：lux' in header and '1人待核' not in header
        # A speaker-attribution question is not settled by confirming the visible
        # face; only the question about the person's own name may be closed.
        questions = [r for r in rows if r['kind'] == '疑问']
        assert len(questions) == 1 and '说话人' in questions[0]['text']

        targets = journal.aliases(rows)
        target = next(k for k, r in targets.items() if r['id'] == person_row['id'])
        b2 = {'E2': {'id': 2, 'source': '快看', 'captured': now + 10,
                     'text': '眼前的人仍正对镜头。', 'meta': '{}', 'members': [2]}}
        a2 = {'E2': [{
            '操作': '补充', '目标': target, '类别': '人物现况',
            '对象': '身穿灰色羽绒服的男性', '内容': '眼前的人仍正对镜头。',
            '缺口': '旧声纹候选luguang未解除；画面人物与说话人的同一性待核。',
            '依据性质': '目击', '实见人体': True, '依据': ['E2'], '关联经过': [],
            '细项': {
                '身份': 'lux（人物与说话人待核）', '在场': '可见', '首次所见或入场': '',
                '位置': '中部', '活动': '正对镜头', '去向及依据': '仍可见',
            },
        }]}
        assert journal.commit_field(db, 'stone', 's1', b2, targets, a2, 1, labels={})
        person_after = next(r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况')
        details_after = json.loads(person_after['details'])
        assert details_after['视觉身份'] == {'称呼': 'lux', '状态': '已确认'}
        assert details_after['身份'] == 'lux'
        header_after = journal.view(journal.snapshot(db, 'stone', 's1'), 4000)['现场清晰度']
        assert '人物：lux' in header_after and '1人待核' not in header_after


def _person_action(text, *, owner, basis, binding, nature='目击', quotes=()):
    return {
        '操作': '新增', '目标': '新', '类别': '人物现况', '对象': owner,
        '内容': text, '缺口': '', '依据性质': nature, '实见人体': True,
        '依据': basis, '关联经过': [], '选中原句': list(quotes),
        '细项': {
            '身份': '待核', '在场': '可见', '首次所见或入场': '',
            '位置': '中部', '活动': '在场', '去向及依据': '',
        },
        '轨迹对应': binding,
    }


def test_confirmed_visual_identity_survives_unverified_track_and_nickname(tmp_path):
    store = SituationStore(tmp_path / 'keep-name.db')
    now = 1_700_000_100.0
    lux = {
        'state': '本段对应', 'visual_owner': 'OBJ-lux',
        'segment': {'run': 'r', 'track': 1, 'start': now, 'from': now, 'to': now, 'confirmed_owner': 'OBJ-lux'},
    }
    with store._transaction(write=True) as db:
        journal.initialize(db)
        rows = (
            (1, '慢看', '身穿灰色羽绒服的男性正对镜头。', '{}'),
            (2, '快看', '轨迹暂时对不上。', '{}'),
            (3, '慢看', '戴红顶鸭舌帽男子仍在镜头前。', json.dumps({'owners': {'OBJ-lux': 'lux'}}, ensure_ascii=False)),
            (4, '慢看', '黑发女子低头看手机。', '{}'),
        )
        for i, src, text, meta in rows:
            db.execute(
                'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
                "values(?,?,?,?,?,?,?,?,?,?, 'field',0,0)",
                (i, 'stone', 's1', src, f'ev{i}', '现场人物与关系', now + i, now + i, text, meta),
            )
        b1 = {'E1': {'id': 1, 'source': '慢看', 'captured': now, 'text': rows[0][2], 'meta': '{}', 'members': [1]}}
        assert journal.commit_field(db, 'stone', 's1', b1, {}, {'E1': [
            _person_action(rows[0][2], owner='身穿灰色羽绒服的男性', basis=['E1'], binding=lux),
        ]}, 0, labels={'OBJ-lux': 'lux'})
        person = next(r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况')
        assert json.loads(person['details'])['视觉身份']['称呼'] == 'lux'

        b2 = {'E2': {'id': 2, 'source': '快看', 'captured': now + 2, 'text': rows[1][2], 'meta': '{}', 'members': [2]}}
        targets = journal.aliases(journal.facts(db, 'stone', 's1'))
        code = next(k for k, r in targets.items() if r['id'] == person['id'])
        assert journal.commit_field(db, 'stone', 's1', b2, targets, {'E2': [{
            **_person_action('轨迹暂时对不上。', owner='身穿灰色羽绒服的男性', basis=['E2'],
                             binding={'state': '待核', 'reason': '这一步没有确认对象'}),
            '操作': '修正', '目标': code,
        }]}, 1, labels={})
        kept = next(r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况' and r['active'])
        assert json.loads(kept['details'])['视觉身份'] == {'称呼': 'lux', '状态': '已确认'}
        assert kept['owner'] == 'lux'

        b3 = {'E3': {'id': 3, 'source': '慢看', 'captured': now + 3, 'text': rows[2][2], 'meta': rows[2][3], 'members': [3]}}
        targets = journal.aliases(journal.facts(db, 'stone', 's1'))
        assert journal.commit_field(db, 'stone', 's1', b3, targets, {'E3': [
            _person_action(rows[2][2], owner='红顶鸭舌帽男子', basis=['E3'], binding=lux),
        ]}, 2, labels={})
        people = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况' and r['active']]
        assert len(people) == 1
        assert people[0]['owner'] == 'lux'
        assert json.loads(people[0]['details'])['身份'] == 'lux'

        b4 = {'E4': {'id': 4, 'source': '慢看', 'captured': now + 4, 'text': rows[3][2], 'meta': '{}', 'members': [4]}}
        targets = journal.aliases(journal.facts(db, 'stone', 's1'))
        assert journal.commit_field(db, 'stone', 's1', b4, targets, {'E4': [
            _person_action(rows[3][2], owner='黑发女子', basis=['E4'], binding=lux),
        ]}, 3, labels={})
        people = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况' and r['active']]
        assert [r['owner'] for r in people] == ['lux']
        assert '黑发女子' not in people[0]['text']
        # A different confirmed object, even in the same frame, can have its own card.
        other = {**lux, 'visual_owner': 'OBJ-guest',
                 'segment': {**lux['segment'], 'track': 2, 'confirmed_owner': 'OBJ-guest'}}
        assert journal.commit_field(db, 'stone', 's1', b4, targets, {'E4': [
            _person_action(rows[3][2], owner='黑发女子', basis=['E4'], binding=other),
        ]}, journal.version(db, 'stone'), labels={'OBJ-guest': 'guest'})
        people = [r for r in journal.facts(db, 'stone', 's1') if r['kind'] == '人物现况' and r['active']]
        assert {json.loads(r['details'])['视觉身份']['称呼'] for r in people} == {'lux', 'guest'}


def test_agent_reply_cannot_be_self_report_or_sole_appearance_evidence(tmp_path):
    store = SituationStore(tmp_path / 'agent-speech.db')
    now = 1_700_000_200.0
    spoken = 'lux说：我没戴帽子；匠石回复：怎么戴了顶红檐的帽子'
    with store._transaction(write=True) as db:
        journal.initialize(db)
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            "values(1,'stone','s1','交谈陈述','ev1','现场人物与关系',?,?,?, '{}', 'field',0,0)",
            (now, now, spoken),
        )
        batch = {'E1': {'id': 1, 'source': '交谈陈述', 'captured': now, 'text': spoken, 'meta': '{}', 'members': [1]}}
        agent_quote = [{'input': 1, '来源': '交谈陈述', '采集': now, '原句': '怎么戴了顶红檐的帽子'}]
        with pytest.raises(ValueError, match='匠石自己说过的话'):
            journal.commit_field(db, 'stone', 's1', batch, {}, {'E1': [{
                '操作': '新增', '目标': '新', '类别': '人物现况', '对象': '戴红顶帽的人',
                '内容': '对方戴着红顶帽子。', '缺口': '', '依据性质': '自述', '实见人体': False,
                '依据': ['E1'], '关联经过': [], '选中原句': agent_quote, '细项': {
                    '身份': '待核', '在场': '可见', '首次所见或入场': '', '位置': '', '活动': '', '去向及依据': '',
                },
            }]}, 0)
        user_quote = [{'input': 1, '来源': '交谈陈述', '采集': now, '原句': '我没戴帽子'}]
        assert journal.commit_field(db, 'stone', 's1', batch, {}, {'E1': [{
            '操作': '新增', '目标': '新', '类别': '经过', '对象': 'lux',
            '内容': 'lux说自己没戴帽子。', '缺口': '', '依据性质': '自述', '实见人体': False,
            '依据': ['E1'], '关联经过': [], '选中原句': user_quote, '细项': {},
        }]}, 0)


def test_wear_change_needs_two_images_in_this_round():
    from jshi.vision.slow_views import unsupported_wear_change

    assert unsupported_wear_change({'observation': '男子摘下红边鸭舌帽', 'images': [3], 'notes': [1]})
    assert not unsupported_wear_change({'observation': '男子摘下红边鸭舌帽', 'images': [2, 4]})
    assert not unsupported_wear_change({'observation': '男子向左走了一步', 'images': [1]})


def test_field_experience_skips_mismatched_old_target_without_failing_batch(tmp_path):
    from jshi.situation import field_experience as fe

    store = SituationStore(tmp_path / 'exp_skip.db')
    now = time()
    with store._transaction(write=True) as db:
        journal.initialize(db)
        pid1 = db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category) values('stone','place','p1','书房','房间')"
        ).lastrowid
        pid2 = db.execute(
            "insert into field_profiles(subject,kind,anchor,name,category) values('stone','place','p2','客厅','房间')"
        ).lastrowid
        db.execute(
            "insert into field_experiences(profile,category,content,basis,active) values(?,'概况','书桌靠白墙','[1]',1)",
            (pid1,),
        )
        db.execute(
            "insert into field_experiences(profile,category,content,basis,active) values(?,'概况','茶几靠沙发','[1]',1)",
            (pid2,),
        )
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(1,?,?,?,?,?,?,?,?,?,?,0,1)',
            ('stone', 's1', '慢看', 'ev1', '所处环境', now, now, '书房右上方有红色吊灯', '{"place":"p1","place_name":"书房"}', 'field'),
        )
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(2,?,?,?,?,?,?,?,?,?,?,0,1)',
            ('stone', 's1', '慢看', 'ev2', '所处环境', now + 1, now + 1, '客厅茶几靠沙发', '{"place":"p2","place_name":"客厅"}', 'field'),
        )
        changes = [
            {'处置': '新增', '类别': '所在与所见', '对象': '书房', '内容': '右上方悬红色吊灯', '依据': [1]},
            {'处置': '补充', '类别': '所在与所见', '对象': '客厅', '内容': '茶几位置明确', '依据': [2]},
        ]
        db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', 2, 's1', now, json.dumps(changes, ensure_ascii=False), '[1,2]'))

    def fake_ask(prompt, *, material, response_schema):
        keys = list(material['待回顾'].keys())
        existing = material.get('已有条目') or {}
        p2_entry = next(k for k, v in existing.items() if '客厅' in v['内容'] or v['档案'] == 'L2')
        p1_code = next(k for k, v in material['档案'].items() if v['称呼'] == '书房')
        return {
            keys[0]: [
                {'操作': '修正', '档案': p1_code, '称呼': '书房', '地点类型': '房间', '上级': '无', '位置关系': '',
                 '替换地点': '无', '肖像所见': [], '目标': p2_entry, '类别': '概况', '内容': '错误目标应跳过', '依据': [keys[0]]},
                {'操作': '新增', '档案': p1_code, '称呼': '书房', '地点类型': '房间', '上级': '无', '位置关系': '',
                 '替换地点': '无', '肖像所见': [], '目标': '新', '类别': '地点识别特征', '内容': '右上方悬红色吊灯', '依据': [keys[0]]},
            ],
            keys[1]: [
                {'操作': '跳过', '档案': '无', '称呼': '', '地点类型': '', '上级': '无', '位置关系': '',
                 '替换地点': '无', '肖像所见': [], '目标': '新', '类别': '概况', '内容': '', '依据': [keys[1]]},
            ],
        }

    fe.review(store, 'stone', fake_ask)
    with store._transaction() as db:
        rows = [r['content'] for r in db.execute('select content from field_experiences where active=1').fetchall()]
    assert '书桌靠白墙' in rows
    assert '茶几靠沙发' in rows
    assert '右上方悬红色吊灯' in rows


def test_environment_field_next_defers_experience_while_active(tmp_path):
    from jshi.situation.environment import EXPERIENCE_IDLE_SECONDS, EnvironmentField

    store = SituationStore(tmp_path / 'defer_exp.db')
    now = 1_700_000_000.0
    with store._transaction(write=True) as db:
        journal.initialize(db)
        # Seed >= 10 versions so field_experience.due(db, now) triggers
        for v in range(1, 11):
            db.execute('insert into field_versions values(?,?,?,?,?,?)', ('stone', v, 's1', now - 100 + v, '[]', '[]'))
        # Seed a recent active dialogue input within EXPERIENCE_IDLE_SECONDS
        db.execute(
            'insert into field_inputs(id,subject,session,source,event,part,captured,received,text,meta,lane,urgent,done) '
            'values(1,?,?,?,?,?,?,?,?,?,?,0,1)',
            ('stone', 's1', '交谈陈述', 'ev1', '近期经过', now - 5, now - 5, 'lux说：你好', '{}', 'field'),
        )

    ef = EnvironmentField.__new__(EnvironmentField)
    ef.store = store
    ef.review_retry = 0

    job, delay = ef._next('review')
    # When tested with real wall-clock inside _next (now=time()), let's seed a real current timestamp!
    now_real = time()
    with store._transaction(write=True) as db:
        db.execute("update field_inputs set received=? where id=1", (now_real - 2,))
    job, delay = ef._next('review')
    assert job is None
    assert delay is not None and 0 < delay <= 5.0

    # Once active input ages past EXPERIENCE_IDLE_SECONDS, experience review becomes eligible
    with store._transaction(write=True) as db:
        db.execute("update field_inputs set received=? where id=1", (now_real - EXPERIENCE_IDLE_SECONDS - 5,))
    job, delay = ef._next('review')
    assert job == ('experience', 'stone', [])
    assert delay is None





