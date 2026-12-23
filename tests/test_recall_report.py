"""400 reads independent labels. Synthetic history is never a rate estimate for live sessions."""
import json
import pytest

from jshi.core.data_space import prepare_space
from jshi.effectiveness.recall_review import report, _case, replay_arm
from jshi.memory.contracts import RecallCandidateBatch, RecallRequestContext
from jshi.memory.port import RecalledFragment
from jshi.reflection.memory_store import ReflectionMemoryStore
from jshi.subject.repository import SubjectRepository
from test_recall_inquiry import record


def task(ids=('insight:bad','exception','normal')):
    return dict(status='completed', details=dict(mode=2, candidate_ids=ids, feedback_enabled=True,
            assembly=dict(memory_chars=3, selected_limit=1, spent={'person_portrait':6}),
            lineage=[dict(before_feedback=list(ids)[::-1],after_feedback=list(ids),
                          lanes={'long_term':dict(status='ok')})]),
            payload=[{'event_id':k,'content':'123'} for k in ids],
            outcome=dict(response_status='planned', model_visible_ids=[ids[0]], main_ratings={'coverage':'missing'}))


def row(observation):
    return dict(anchor_sequence=8, revision=1, channel='web', record_id='receipt', final_status='delivered',
                observation=observation, flags=['main_activity'])


def test_blind_arms_check_reproducibility_and_skip_unknown():
    data = task()
    data['details']['candidate_ids'] = list(data['details']['candidate_ids'])
    assert replay_arm(data, 'without_feedback') == ['normal']
    assert replay_arm(data, 'without_derived') == ['exception']
    assert replay_arm(data, 'half_portrait') == ['insight:bad']
    data['details']['truncated'] = True
    assert replay_arm(data, 'without_feedback') is None
    data['outcome']['model_visible_ids'] = ['normal']
    assert replay_arm(data, 'without_derived') is None


def test_l0_rejects_circular_ratings_conflicting_receipts_and_cross_person_use():
    data = task()
    data['details']['candidate_ids'] = list(data['details']['candidate_ids'])
    assert all(v is None for v in _case(row(data), None)['metrics'].values())
    case = dict(record_id='receipt', needed=True, available_then=True, sufficient=[['normal','exception'],['exception']])
    result = _case(row(data), case)
    assert result['stage']=='assembly' and result['comparisons']['without_derived']=='gain'
    assert result['comparisons']['without_feedback']=='same'
    assert not _case(row(data), dict(case,record_id='other'))['reviewed']
    assert _case(row(data), dict(case,forbidden_ids=['exception']))['stop']
    lane = data['details']['lineage'][0]['lanes']['long_term']
    lane.update(ids=['unrelated'],truncated=True)
    assert _case(row(data),case)['metrics']['lane_covered'] is None
    lane.update(ids=['exception'],truncated=False)
    assert _case(row(data),case)['metrics']['lane_covered'] is True
    data['status']='partial_error'
    assert _case(row(data),case)['metrics']['candidate_covered'] is None
    assert _case(row(data),dict(case,available_then=False))['stage']=='unavailable'


def test_l0_window_deduplicates_revisions_and_counts_independently(tmp_path):
    root = tmp_path/'run'
    with prepare_space(root, subject_id='stone', run_purpose='test'):
        repo = SubjectRepository(root / 'subject.sqlite3')
        store = ReflectionMemoryStore(root/'reflection_memory.sqlite3')
        fact = record(repo,'external_input',text='这次几点？', object_id='speaker',object_status='confirmed')
        record(repo,'activity_created',refs=(fact,),kind='external',activity_id='main')
        request = RecallRequestContext('stone','main','s','这次几点？',interlocutor_object_id='speaker')
        batch = RecallCandidateBatch(request, candidates=(RecalledFragment('r','event','改到三点'),),
            assembly=dict(memory_chars=3, selected_limit=2),
            lineage=({'lanes':{'long_term':{'status':'ok'},'recent':{'status':'disabled'}}},))
        store.observe_run(batch, ())
        store.link_run_outcome(request.run_id, [], {'coverage':'missing'})
        rid = record(repo,'current_state_assembled',refs=(fact,),activity_id='main',
                     recall_run_id=request.run_id,recall_status='completed')
        repo.flush_history()
        baseline = report(root,'stone')
        assert baseline['operations']['index']['last_receipt'] is None
        assert baseline['operations']['index']['budget']['used'] == 0
        sample, = baseline['cases']
        assert sample['stage']=='unknown' and sample['record_id']==rid
        assert baseline['cohorts']['rated']['count']==1
        label = dict(anchor_sequence=sample['anchor_sequence'],revision=sample['revision'],record_id=rid,
                     basis='original',reference='fact',needed=True,available_then=True,sufficient=[['r']])
        path=tmp_path/'cases.json'
        def run(*cases):
            path.write_text(json.dumps(dict(subject='stone',cases=cases)))
            return report(root,'stone',labels=path)
        result=run(label)
        assert not result['applied'] and '改到三点' not in json.dumps(result,ensure_ascii=False)
        assert result['cohorts']['entries']['metrics']['assembly_loss']==dict(numerator=1,denominator=1,unknown=0)
        assert run(dict(label,revision=label['revision']+1))['unlinked_labels']==1
        with pytest.raises(ValueError):
            run(label,label)
        with pytest.raises(ValueError):
            run(dict(label,basis='model'))
