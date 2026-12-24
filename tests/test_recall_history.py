import json
import time

import pytest

from jshi.core.data_space import prepare_space, offline_lock
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.subject.repository import SubjectRepository
from tests.test_recall_inquiry import answer, record
from tools import recall_history as hist


def test_local_only_and_pressure(monkeypatch, tmp_path):
    calls = []
    def endpoint(path, body=None):
        calls.append(path)
        if path == '/health':
            return dict(model_ready=True, loaded_model=hist.MODEL)
        return dict(server=dict(loaded_model=hist.MODEL, request_queue_depth=1))

    monkeypatch.setattr(hist, 'local', endpoint)
    with pytest.raises(hist.Pause):
        hist.LocalQwen(tmp_path, {}).ask({'task':'need', 'input':'private'})
    assert calls == ['/health','/metrics']
    monkeypatch.setattr(hist, 'local', lambda path: {'model_ready':True,'loaded_model':'other'})
    with pytest.raises(hist.Pause):
        hist.ready()
    with offline_lock(tmp_path):
        with pytest.raises(hist.Pause):
            with hist.reading(tmp_path):
                pytest.fail('must defer to foreground')


def historical_profile(root):
    with prepare_space(root, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(root/'subject.sqlite3')
        store = ReflectionMemoryStore(root/'reflection_memory.sqlite3')
        fact = record(repo, 'external_input', text='周五几点出发？', object_id='speaker', object_status='confirmed')
        record(repo, 'activity_created', refs=(fact,), kind='external', activity_id='main')
        request = RecallRequestContext('stone','main','s','周五出发时间',interlocutor_object_id='speaker',
                                       input_revision=fact)
        candidate = RecalledFragment('recalled','event','本周改三点')
        store.observe_run(RecallCandidateBatch(request,candidates=(candidate,)), ())
        store.link_run_outcome(request.run_id, [], {})
        record(repo, 'current_state_assembled', refs=(fact,), recall_run_id=request.run_id,
               recalled_event_ids=[], recall_status='completed')
        repo.flush_history()
        with store.connect() as db:
            db.execute("UPDATE observations SET details=json_remove(details,'$.origin','$.assembly')")


def test_older_receipts_and_idempotence(tmp_path, monkeypatch):
    root = tmp_path/'profile'
    historical_profile(root)
    # Keep the fixture a test profile on disk. Only simulate provenance after testing rejection.
    assert hist.linked(root)[1] == []
    monkeypatch.setattr(hist, '_purpose', lambda *args:'live')
    count, items = hist.linked(root)
    assert count == len(items) == 1
    item, obs = items[0]
    assert item['input_text'] == '周五几点出发？'
    assert hist.compare(obs)['budget'] is None
    monkeypatch.setattr(hist, 'checkpoint', lambda root, marker=None:{'space':'test'})
    class Local:
        def __init__(self, root, marker):
            self.root = root
            self.calls = 0
        def ask(self, packet):
            self.calls += 1
            assert not {'model_visible_ids','planned_response','score'}.intersection(packet)
            return answer(refs=['E1'])
    output = tmp_path / 'results'
    output.mkdir()
    state = hist.review_history(root,output,factory=Local)
    assert state['counts']['completed'] == 1
    assert state['rows'][0]['same'] is False
    assert state['rows'][0]['candidates'][0]['code'] == 'E1'
    resumed = hist.review_history(root,output,factory=Local,resume=state['tag'])
    assert resumed['counts']['calls'] == 1
    page = output / state['tag'] / '报告.html'
    assert not (page.stat().st_mode & 0o077)
    with hist.database(root, True, 'reflection_memory.sqlite3') as db:
        db.execute("UPDATE observations SET activity_id='unrelated'")
    assert hist.linked(root)[1] == []


def test_gate_and_boundary(tmp_path,monkeypatch):
    root = tmp_path/'profile'
    historical_profile(root)
    real_read = hist._read
    monkeypatch.setattr(hist,'_read',lambda r:dict(real_read(r),run_purpose='live'))
    with pytest.raises(hist.Pause):
        hist.checkpoint(root)
    base = time.time()
    monkeypatch.setattr(hist.time, 'time', lambda: base + 1900)
    mark = hist.checkpoint(root)
    with pytest.raises(hist.Pause):
        hist.checkpoint(root, dict(mark, through=mark['through']+1))


def test_history_view_only_extracts_delivery_and_assembly_facts():
    context = ('【共享近期对话·原话与实际交付】\n已播=确认整句播出\n'
               '21秒前 甲（收到的原话）：你还记得我吧？\n'
               '16秒前 匠石（已播）：记得。\n【回应处理】\n1秒前 内部（已播）：不要展示。\n')
    source = dict(source='memory', budget=1500,
                  skipped_reasons=[['memory:second', 'budget'], ['memory:other', 'selected_limit']])
    details = dict(candidate_ids=['first', 'second', 'third'], skipped=[['first','budget']],
                   query_runs=[dict(query='称呼', returned=3, status='completed')])
    view = hist.history_view(dict(envelope=dict(delivery_context=context)), dict(sources=[source]),
                             details, 'completed')
    assert [line['text'] for line in view['dialogue']] == ['你还记得我吧？','记得。']
    assert view['dialogue'][1]['delivery'] == '已播'
    assert view['skipped'] == {'2':'budget'}
    assert view['queries'][0]['query'] == '称呼'
    assert hist.history_view({}, {}, details, 'disabled')['budget'] is None


def test_readable_report_distinguishes_original_and_later_choice():
    from tools.recall_history_report import _case, _translate, render
    items = [dict(rank=n, code=code, text=text, visible=seen, selected=False, alternative=False)
             for n, (code, text, seen) in enumerate(
                 [('E3','之前打招呼',True), ('E1','很长的片段',False), ('E2','短',True)],1)]
    row = dict(seq=72, method='selection', question='甲：你还记得什么？', at='昨天',
               reply='我们打过招呼。', delivery='已播放', finding='E1 和 E2-E3', candidates=items,
               calls=1, review_context=False, review_note='核查 E3',
               history=dict(dialogue=[dict(ago='5秒前',speaker='甲',delivery='收到的原话',
                                           text='<script>前文</script>')],
                            queries=[dict(query='搜索词',returned=3)], skipped={'2':'budget'}, budget=1500))
    assert _translate(row, row['finding']) == '第 2 条 和 第 1、3 条'
    assert _translate(dict(row,calls=2), 'E1') == 'E1'
    page = render(dict(status='完成', rows=[row], counts=dict(eligible=1,completed=1,observations=1,linked=1,skipped=0)))
    assert '第 1、3 条' in page and '核查 第 1 条' in page
    assert page.index('前文&lt;') < page.index('搜索词') < page.index('之前打招呼') < page.index('我们打过招呼。')
    assert page.index('我们打过招呼。') < page.index('没有列出主选或备选材料')
    assert '这次复查没有收到前面的对话' in page and '未送入回答模型 · 空间不足' in page
    assert '<script>' not in page and '<table>' not in page
    assert 'E3' not in page.split('看模型原话')[0]
    assert all(f'href="#{method}"' in page and f'id="{method}"' in page
               for method in ('selection','forward','reverse'))
    reverse = _case(dict(row, method='reverse',target='之前下雪',candidates=[],history={'retrieval':'disabled'}), True)
    assert '没有启动回忆检索' in reverse and '没有可核实的前文' in reverse
    assert '之前下雪' in reverse and '这批候选' not in reverse


def test_original_and_visual_costs_remain_distinct():
    from tools.recall_history_report import _cost, _excerpt
    text = '我在家。\n【本地检测】[{"class":"person"}]\n【视觉模块证据】[{"module":"face"}]'
    row = dict(candidates=[dict(selected=True,text=text)], history=dict(budget=19))
    assert _cost(row) == (len(text), 4, 19)
    preview, original = _excerpt(text).split('查看记录原文')
    assert '按现在的读取方式预览（4 字符）' in preview and '【本地检测】' not in preview
    assert '【本地检测】' in original and '【视觉模块证据】' in original
    assert row['candidates'][0]['text'] == text
    assert _cost(dict(row,history={})) is None


def test_fixed_comparison_refuses_changed_material(tmp_path):
    batch = [(dict(anchor_sequence=1,input_text='原话'), {},
              dict(method='selection',payload=[dict(content='原材料')]))]
    prev = dict(marker={}, model=hist.MODEL, rows=[dict(seq=1,question='原话',target='',method='selection',
                candidates=[dict(text='别的事',selected=False)],decision='材料足够',finding='待核实')])
    with pytest.raises(hist.Pause):
        hist.fixed_cases(tmp_path,{},batch,prev,[])
    prev['rows'][0]['candidates'][0]['text']='原材料'
    prev['rows'][0]['steps'] = [dict(stage='select',turns=8)]
    prev['rows'].append(dict(directed=True,seq=12,method='reverse'))
    fixed, = hist.fixed_cases(tmp_path,{},batch,prev,[])
    assert fixed[2]['previous']['selected']==[]
    assert fixed[2]['previous']['turns']==8


def test_fixed_comparison_accepts_errored_baseline_row(tmp_path):
    from tools.recall_history_report import _review
    batch = [(dict(anchor_sequence=1, input_text='原话'), {},
              dict(method='selection', payload=[dict(content='原材料')]))]
    prev = dict(marker={}, model=hist.MODEL, rows=[dict(
        seq=1, question='原话', target='', method='selection',
        candidates=[], decision='', finding='', error='本机模型的输出或引用未通过检查，不作判断。')])
    fixed, = hist.fixed_cases(tmp_path, {}, batch, prev, [])
    assert fixed[2]['previous']['error'] == '本机模型的输出或引用未通过检查，不作判断。'
    html = _review(dict(method='selection', previous=fixed[2]['previous'], error=''))
    assert '未完成（本机模型的输出或引用未通过检查，不作判断。）' in html


def _local_choice(level='off', *, model=hist.MODEL):
    return dict(choices=[dict(service='mlx', model=model)], effort=level, effort_explicit=True)


@pytest.mark.parametrize('profile,native,budget', [
    (None, 'high', None),
    (_local_choice(), None, None),
    (_local_choice('minimal'), None, 128),
    (_local_choice('low'), None, 256),
    (dict(_local_choice(), mlx_effort='native_low'), 'low', None),
    (_local_choice('xhigh'), 'xhigh', None),
    (_local_choice(model='other-mlx'), 'high', None),
    (dict(_local_choice(), effort_explicit=False), 'high', None),
    (dict(_local_choice(), choices=[dict(service='deepseek', model='remote')]), 'high', None),
])
def test_offline_effort_uses_only_matching_explicit_local_profile(tmp_path, monkeypatch, profile, native, budget):
    if profile:
        (tmp_path / 'model_settings.local.json').write_text(json.dumps(dict(
            profiles=dict(introspection=profile, cognition=_local_choice('xhigh')),
            services=dict(mlx=dict(endpoint='remote', api_key='fixture-secret')))))
    sent = []

    def endpoint(path, body=None):
        if path == '/health':
            return dict(model_ready=True, loaded_model=hist.MODEL)
        if path == '/metrics':
            return dict(server=dict(loaded_model=hist.MODEL, request_queue_depth=0))
        assert path == '/v1/chat/completions'
        sent.append(body)
        return dict(model=hist.MODEL, choices=[dict(finish_reason='length', message=dict(content='{}'))])

    (tmp_path / hist.LOCK).touch()
    monkeypatch.setattr(hist, 'checkpoint', lambda *_: None)
    monkeypatch.setattr(hist, 'local', endpoint)
    model = hist.LocalQwen(tmp_path, {})
    with pytest.raises(hist.SkillError):
        model.ask(dict(task='need', input='还记得吗？'))
    body, = sent
    assert body['model'] == hist.MODEL and body['temperature'] == 0 and not body['stream']
    assert 'fixture-secret' not in str(body) and 'endpoint' not in body
    assert body['enable_thinking'] is bool(native or budget)
    assert body.get('reasoning_effort') == native and body.get('thinking_budget') == budget
    assert body['max_tokens'] == 900 + (8192 if native else budget or 0)
    assert model.responses[0]['finish'] == 'length'


def test_offline_effort_ignores_global_and_fails_closed_on_invalid_settings(tmp_path):
    path = tmp_path / 'model_settings.local.json'
    path.write_text(json.dumps(dict(global_profile=_local_choice())))
    assert hist.review_effort(tmp_path) == 'high'
    path.write_text(json.dumps(dict(global_profile=_local_choice(), profiles=dict(introspection=_local_choice()))))
    assert hist.review_effort(tmp_path) == 'high'
    path.write_text(json.dumps(dict(profiles=dict(introspection=_local_choice('fixture-secret')))))
    with pytest.raises(hist.Pause, match='思考档位') as caught:
        hist.review_effort(tmp_path)
    assert 'fixture-secret' not in str(caught.value)


def test_history_keeps_one_generation_setting_across_resume(tmp_path, monkeypatch):
    root, output = tmp_path / 'profile', tmp_path / 'out'
    historical_profile(root)
    output.mkdir()
    monkeypatch.setattr(hist, '_purpose', lambda *_: 'live')
    monkeypatch.setattr(hist, 'checkpoint', lambda *args: dict(space='test'))
    monkeypatch.setattr(hist, 'ready', lambda: None)
    replies = iter(('length', 'stop'))

    def endpoint(path, body):
        assert path == '/v1/chat/completions' and body['reasoning_effort'] == 'high'
        message = dict(content=json.dumps(answer('use_candidates', refs=['E1'])))
        return dict(model=hist.MODEL, choices=[dict(finish_reason=next(replies), message=message)])

    monkeypatch.setattr(hist, 'local', endpoint)
    state = hist.review_history(root, output)
    assert state['effort'] == 'high' and state['counts']['errors'] == 1
    folder = output / state['tag']
    page = (folder / '报告.html').read_text()
    assert '原生高档（high）' in page and '9,092 tokens' in page
    before = (folder / '记录.json').read_bytes()
    path = root / 'model_settings.local.json'
    path.write_text(json.dumps(dict(profiles=dict(introspection=_local_choice()))))
    with pytest.raises(hist.Pause, match='思考档位'):
        hist.review_history(root, output, resume=state['tag'])
    assert (folder / '记录.json').read_bytes() == before
    path.write_text(json.dumps(dict(profiles=dict(introspection=_local_choice('high')))))
    resumed = hist.review_history(root, output, resume=state['tag'])
    assert resumed['counts']['calls'] == 2 and resumed['counts']['completed'] == 1
    assert len(resumed['rows'][0]['requests']) == 1
    assert resumed['rows'][0]['responses'][0]['finish'] == 'stop'
