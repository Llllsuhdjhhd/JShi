"""The day exercise never needs a real credential, model, clock wait or production store in tests."""
import json
import socket
from types import SimpleNamespace

import pytest

from jshi.app import cli
from jshi.core import param_overlay
from jshi.core.data_space import context_for
from jshi.core.skillconfig import SkillConfigStore
from jshi.models import ModelResponse
from tools import recall_day as day
from tools.recall_day_report import render, _mark


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail('Offline day-test attempted network access')

    monkeypatch.setattr(socket.socket, 'connect', refuse)
    monkeypatch.setenv('JSHI_DIAGNOSTICS', 'full')
    monkeypatch.setenv('JSHI_VISION_ENABLED', '0')
    model = SimpleNamespace(name='offline', generate=lambda r: ModelResponse(text='未知', model='offline'))
    monkeypatch.setattr(cli, '_model_from_environment', lambda: (model, None, SkillConfigStore()))
    monkeypatch.setattr(cli, 'build_model_port', lambda profile: model)
    file = tmp_path / 'memory-modules.json'
    file.write_text(json.dumps({'default':'inprocess', 'modules':{
        'inprocess':{'backend':'inprocess', 'data_dir':'trial/memory'}}}))
    return file


def test_controlled_day(tmp_path, sandbox):
    waits = []
    state = day.run(tmp_path, sandbox, mode='offline', sleep=waits.append)
    assert waits == [31*60, 6*60] + [31*60]*3
    assert state['status'] == 'complete' and len(state['windows']) == 4
    assert all(0 < window['polls'] <= 6 for window in state['windows'])
    assert state['review']['run_purpose'] == 'trial'
    assert len(state['recall']['cases']) == len(state['turns']) == 8
    assert {t['activity_id'] for t in state['turns']} == {s['activity_id'] for s in state['review']['cognition']['samples']}
    assert all(t['answer'] == '未知' for t in state['turns'])
    assert state['calls']['checks'] >= 1
    assert context_for(tmp_path / 'trial') is None
    assert param_overlay.current_snapshot() is None
    page = (tmp_path / '报告.html').read_text()
    assert '已结束' in page and '不代表真实模型表现' in page
    assert '两次均未答出' in page and '缺少对应的回忆记录' not in page
    with pytest.raises(ValueError, match='只能使用新目录'):
        day.run(tmp_path, sandbox, mode='offline', sleep=waits.append)


def test_interrupted(tmp_path, sandbox):
    def cancel(seconds):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        day.run(tmp_path, sandbox, mode='offline', sleep=cancel)
    assert context_for(tmp_path / 'trial') is None
    assert param_overlay.current_snapshot() is None
    page = (tmp_path / '报告.html').read_text()
    assert '已中断' in page and '两次都对' not in page and '尚无记录' in page


def test_report_has_no_invented_marks():
    state = day.new_state('preview')
    assert '无试跑成绩' in render(state) and '两次都对' not in render(state)
    state.update(mode='offline', status='complete')
    for i, answer in enumerate(['15：00。','14:00','14:00','<script>14:00</script>', '', '15:00'], start=2):
        state['turns'][i]['answer'] = answer
    page = render(state)
    assert '由对到错' in page and '待核对' in page and '另一位测试者' in page
    assert '<script>' not in page and '&lt;script&gt;' in page
    assert _mark(dict(answer='我猜下午3点', expected='15:00')) is None
    assert _mark(dict(answer=' 15：00。', expected='15:00')) is True
    assert _mark(dict(answer='未知', expected='未知')) is True


def test_trial_uses_only_new_dual_storage(tmp_path):
    source = tmp_path / 'memory-src'
    module = day.registry(tmp_path, source)
    entry = json.loads(module.read_text())['modules']['dual']
    assert entry['source_root'] == str(source)
    assert (tmp_path / entry['data_dir']).resolve() == tmp_path / 'trial/memory'
    assert entry['settings']['REMS_RECENT_MEMORY__ENABLED'] is True


def test_idle_windows_use_normal_scheduler(tmp_path, sandbox, monkeypatch, caplog):
    """Advance only the test clocks. Verify 300 really takes a topic and 400 sees each window."""
    from datetime import datetime, timedelta, timezone
    from jshi.reflection.executor import ReflectionExecutor
    import time
    elapsed = 0
    calls = []
    old = ReflectionExecutor.poll

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def poll(self, subject):
        return old(self, subject, now=time.time() + elapsed)

    def generate(req):
        calls.append(req.cognition_mode)
        if req.cognition_mode == 'conversation':
            return ModelResponse(model='offline', text='{"feedback":[],"coverage":"unknown"}')
        return ModelResponse(model='offline', text=json.dumps(dict(decision='irrelevant',
            reason='没有新的补证线索', query='', refs=[], alternative=[])))

    model = SimpleNamespace(name='check', generate=generate)
    monkeypatch.setattr(cli, 'build_model_port', lambda profile: model)
    monkeypatch.setattr(ReflectionExecutor, 'poll', poll)
    monkeypatch.setattr('jshi.memorycontrol.inprocess.InProcessMemoryControl._in_night_window', lambda *args: False)
    monkeypatch.setattr('jshi.memorycontrol.inprocess.local_now',
                        lambda: datetime.now(timezone.utc) + timedelta(seconds=elapsed))
    state = day.run(tmp_path, sandbox, mode='offline', sleep=advance)
    assert not [r.message for r in caplog.records if r.levelname == 'ERROR']
    assert 'recall_inquiry' in calls
    assert state['calls']['checks'] == len(day.SLOTS) + 1
    assert state['review']['cognition']['observations_linked'] == 8
    assert state['recall']['operations']['inquiries']
    assert 'ingested' in state['ingest'] and not state['issues']
