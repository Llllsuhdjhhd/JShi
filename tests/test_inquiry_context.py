"""Input-bound scene reconstruction, including old receipts and ASR revisions."""
from __future__ import annotations

import json
import time

from jshi.core.data_space import prepare_space
from jshi.core.evidence import origin
from jshi.core.param_overlay import override_snapshot
from jshi.core.withdrawal import WithdrawalPolicy
from jshi.core.withdrawal_records import database
from jshi.reflection.inquiry_context import _dialogue
from jshi.reflection.inquiry_prompt import render
from jshi.reflection.inquiry_replay import replay
from jshi.reflection.inquiry_sources import _input, make_task, parse_dialogue, scene_context
from jshi.subject.repository import SubjectRepository
from tests.test_recall_inquiry import answer, record, seed_segment, selection


PREFIX = '【共享近期对话·原话与实际交付】\n已播=确认整句播出。\n'
NOTE = (PREFIX + '15秒前 甲（收到的原话）：此前约几点？\n'
        '13秒前 匠石（页面已显示，未确认阅读或播出）：问的是周五吗？\n'
        '12秒前 匠石（已生成但未确认播出）：不该推断听到。\n'
        '10秒前 声音归属待定（收到的原话）：嗯。\n'
        '8秒前 匠石（已播）：是下午。\n'
        '【回应处理】\n2秒前 控制（已播）：不要带进模型。')


def envelope(text='几点？', *, sources=('previous', 'reply'), note=NOTE):
    return dict(session_id='s', current_utterances=[dict(input_id='current', text=text,
                speaker=dict(object_id='who', label='甲'))], delivery_context=note,
                delivery_source_ids=list(sources), visual_snapshot_id='snapshot',
                environment_scene={'视觉观察与新采样': {
                    '最新采样距今秒数': 0.2, '较早采样的快看结果':'不明时间的画面。',
                    '慢看结果': '60秒前：曾经是走廊。\n5秒前（画面人物候选：图123面1）：红灯在闪。正在判人。'}})


def fact(repo, env, text='甲：几点？'):
    return record(repo, 'external_input', text=text, object_id='who', object_status='confirmed',
                  **({'envelope':env} if env else {}))


def request(root, ident):
    details = dict(input_revision=ident, origin=origin(root/'subject.sqlite3'), input_text='几点？')
    task = dict(subject='stone', created=time.time(), activity_id='a', object_id='who', run_id='recall')
    return task, details, WithdrawalPolicy(root)


def test_conversation_is_bound_to_fact_and_not_current_window(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        first = fact(repo, envelope())
        task, details, policy = request(tmp_path, first)
        record(repo, 'current_state_assembled', refs=(first,), recall_run_id='recall')
        for n in range(65):
            record(repo, 'current_state_assembled', activity_id=str(n))
        fact(repo, envelope(note=PREFIX+'2秒前 匠石（已播）：后来的新答案。'))
        repo.flush_history()
        assert len(parse_dialogue(NOTE)) == 5
        for wording in ('几点？', '甲：几点？'):
            refs, view = scene_context(tmp_path,'stone',task,dict(details,input_text=wording),policy)
            assert view['status']=='linked' and view['input_text']=='甲：几点？'
            assert view['input_at'] <= task['created']
            assert {first,'current','previous','reply','snapshot'} <= set(refs)
            assert view['dialogue_cut'] and [x['speaker'] for x in view['dialogue']] == ['甲','匠石','声音归属待定','匠石']
            assert view['dialogue'][1]['delivery']=='页面已显示，未确认阅读或播出'
            assert view['dialogue'][-1]['delivery']=='已播'
            assert '红灯在闪' in view['scene'] and '5秒前' in view['scene']
            assert not any(s in str(view) for s in ['图123','0.2','新答案','推断听到','控制','正在判人','走廊'])
        refs, view = scene_context(tmp_path,'stone',task,
                dict(details,input_text='几点',input_truncated=True),policy)
        assert view['input_text']=='甲：几点？'
        for wrong in (dict(details,input_text='别的原话'),dict(details,session_id='other'),
                      dict(details,origin=dict(details['origin'],run_id='other'))):
            assert scene_context(tmp_path,'stone',task,wrong,policy) == ([],dict(status='mismatch'))
        for wrong in (dict(task,created=1),dict(task,object_id='other')):
            assert scene_context(tmp_path,'stone',wrong,details,policy) == ([],dict(status='mismatch'))
        policy.refs['stone'] = {'reply'}
        assert scene_context(tmp_path,'stone',task,details,policy)==([],dict(status='withdrawn'))


def test_missing_sources_withdrawal_cut_and_reverse_blinding(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        lines = ''.join(f'{n}秒前 甲（收到的原话）：第{n}句\n' for n in range(35,0,-1))
        first = fact(repo, envelope(sources=[],note=PREFIX+lines))
        long = fact(repo, envelope(note=PREFIX+'3秒前 甲（收到的原话）：'+'长'*6001+'\n1秒前 甲（收到的原话）：短句'))
        repo.flush_history()
        task, details, policy = request(tmp_path,first)
        task.update(target={'content':'甲：第3句'},method='reverse')
        _, view = scene_context(tmp_path,'stone',task,details,policy)
        assert view['dialogue_cut'] and len(view['dialogue'])==32
        assert view['dialogue'][0]['ago']=='33秒前' and '第3句' not in str(view)
        _, view = scene_context(tmp_path,'stone',task,dict(details,input_revision=long),policy)
        assert [x['text'] for x in view['dialogue']]==['短句'] and view['dialogue_cut']
        policy.refs['stone']={'unlinked-record'}
        _, view = scene_context(tmp_path,'stone',task,details,policy)
        assert not view['dialogue'] and view['dialogue_cut'] and not view['scene']
        policy.refs['stone']={first}
        assert scene_context(tmp_path,'stone',task,details,policy)==([],dict(status='withdrawn'))


def test_whole_dialogue_boundaries():
    # Count attribution, timestamp and delivery label together with the text.
    recent = '1秒前 匠石（已播）：谈到的是周五。'
    old = '2秒前 甲（收到的原话）：'
    cost = sum(len(v) for line in parse_dialogue(PREFIX + old + '字\n' + recent) for v in line.values())
    text = '字' * (6001 - cost)
    turns, cut = _dialogue(dict(delivery_context=PREFIX + old + text + '\n' + recent), {})
    assert not cut and [line['text'] for line in turns] == [text, '谈到的是周五。']
    turns, cut = _dialogue(dict(delivery_context=PREFIX + old + text + '字\n' + recent), {})
    assert cut and [line['text'] for line in turns] == ['谈到的是周五。']


def test_review_trims_oldest_whole_turns_only_after_measuring_the_final_packet(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        lines = ''.join(f'{n}秒前 匠石（已播）：第{n}句' + '会' * 90 + '。\n' for n in range(32,0,-1))
        first = fact(repo, envelope(note=PREFIX + lines))
        repo.flush_history()
        task, details, _ = request(tmp_path, first)
        sample = selection()
        task.update(payload=sample['payload'], details={**json.loads(sample['details']), **details})
        sent = []

        def ask(packet):
            sent.append(packet)
            return answer('irrelevant')

        full = replay(task, root=tmp_path, subject='stone', ask=ask)
        assert full['context_status'] == dict(source='linked', turns=32, clipped=False, scene=True)
        assert len(sent[0]['context']) == 32 and not sent[0]['dialogue_cut']
        with override_snapshot({'REFLECTION_CONTEXT_CHARS': 1300}):
            small = replay(task, root=tmp_path, subject='stone', ask=ask)
        limited = sent[1]
        n = len(limited['context'])
        assert 0 < n < 32 and limited['dialogue_cut']
        assert limited['context'] == sent[0]['context'][-n:]
        assert small['context_status'] == dict(source='linked', turns=n, clipped=True, scene=True)
        assert limited['events'] == sent[0]['events'] and limited['input'] == '甲：几点？'
        assert max(len(json.dumps(limited, ensure_ascii=False)), len(render(limited))) <= 1300
        one_more = dict(limited, context=sent[0]['context'][-n-1:])
        assert max(len(json.dumps(one_more, ensure_ascii=False)), len(render(one_more))) > 1300
        assert '只保留较近的完整发言' in render(limited)
        # Even with every turn removed, a large candidate must remain intact or stop the request.
        events = json.loads(task['payload'])
        events[0]['content'] = '长' * 1301
        with override_snapshot({'REFLECTION_CONTEXT_CHARS': 1300}):
            stopped = replay(dict(task, payload=events), root=tmp_path, subject='stone', ask=ask)
        assert stopped['stop'] == 'material_budget' and not stopped['calls'] and len(sent) == 2
        assert stopped['context_status']['turns'] == 0 and stopped['context_status']['clipped']


def test_revision_must_precede_same_input_and_match_text_and_session(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        old = fact(repo,envelope('七点？'),text='甲：七点？')
        revision = record(repo,'voice_asr_revision',text='几点？',input_ids=['current'],session_id='s')
        revised = fact(repo,envelope())
        repo.flush_history()
        with database(tmp_path,False,'subject.sqlite3') as db:
            rows = {r['id']:dict(r) for r in db.execute("SELECT * FROM histories")}
        item = _input([rows[revision],rows[revised]],{'revision':1})
        item.update(anchor_sequence=12,revision=1,known_activity_ids=['a'],retrieval='disabled',final_status='unknown')
        task = make_task('stone',item,'forward')
        assert item['input_id']==revision and task['details']['input_id']==revised
        assert task['source_ids']==[revision,revised]
        _, view = scene_context(tmp_path,'stone',task,task['details'],WithdrawalPolicy(tmp_path))
        assert view['status']=='linked' and view['dialogue']
        for changes in ({'text':'另一句'}, {'session_id':'other'}, {'input_ids':['other']}):
            entry=dict(rows[revision],content=json.dumps(dict(json.loads(rows[revision]['content']),**changes)))
            assert not _input([entry,rows[revised]],{'revision':1})['fact_id']
        assert not _input([rows[old],rows[revision]],{'revision':1})['fact_id']
        assert not _input(list(rows.values()),{'revision':1})['fact_id']


def test_mixed_speakers_preserve_labels(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        env = envelope()
        env['current_utterances'].append(dict(input_id='second',speaker=dict(object_id='other',label='乙'),text='不知道。'))
        text = '甲：几点？\n乙：不知道。'
        first = fact(repo,env,text)
        repo.flush_history()
        task, details, policy = request(tmp_path,first)
        _, view = scene_context(tmp_path,'stone',task,dict(details,input_text=text),policy)
        assert view['mixed_speakers'] and view['input_text']==text
        assert scene_context(tmp_path,'stone',task,details,policy)==([],dict(status='mismatch'))


def test_exact_active_fallback_not_limited_to_recent_assemblies(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        seed_segment(tmp_path)
        first = record(repo,'external_input',text='几点？',object_id='speaker',object_status='confirmed')
        task, details, policy = request(tmp_path,first)
        task.update(object_id='speaker')
        record(repo,'current_state_assembled',refs=(first,'segment'),activity_id='a',
               segment_ids=['segment'],recall_run_id='recall')
        for n in range(66):
            record(repo,'current_state_assembled',refs=('other',),activity_id=str(n))
        repo.flush_history()
        refs, view = scene_context(tmp_path,'stone',task,details,policy)
        assert [x['text'] for x in view['dialogue']]==['只有本周改到三点']
        assert {'segment','original','recalled'} <= set(refs)
        _, reverse = scene_context(tmp_path,'stone',dict(task,source_ids=['segment']),details,policy)
        assert not reverse['dialogue']


def test_withdrawn_history_is_checked_against_transport_sources(tmp_path):
    with prepare_space(tmp_path, subject_id='stone',run_purpose='test'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        old = record(repo, 'withdrawn')
        current = fact(repo, envelope())
        repo.flush_history()
        task, details, policy = request(tmp_path,current)
        policy.refs['stone']={old}
        # The direct input is still known. Missing provenance cannot certify the older lines.
        with database(tmp_path,True,'subject.sqlite3') as db:
            db.execute('CREATE TABLE IF NOT EXISTS person_provenance(subject TEXT,id TEXT,sources TEXT)')
            db.execute('INSERT INTO person_provenance VALUES(?,?,?)', ('stone',old,json.dumps(['previous'])))
        _, view = scene_context(tmp_path,'stone',task,details,policy)
        assert view['input_text']=='甲：几点？' and not view['dialogue'] and view['dialogue_cut']
        assert scene_context(tmp_path,'stone',task,dict(details,input_revision='missing'),policy) == (
            [], dict(status='missing'))


def test_legacy_pre_manifest_and_missing_origin_observations(tmp_path):
    from datetime import datetime, timedelta, timezone
    from jshi.core.data_space import MANIFEST, write_manifest
    with prepare_space(tmp_path, subject_id='stone', run_purpose='live'):
        repo = SubjectRepository(tmp_path/'subject.sqlite3')
        current_id = fact(repo, envelope(), text='甲：几点？')
        legacy_id = fact(repo, envelope(), text='甲：以前几点？')
        late_legacy_id = fact(repo, envelope(), text='甲：后来几点？')
        repo.flush_history()
        manifest_path = tmp_path / MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        cutoff = datetime.now(timezone.utc)
        manifest.update(legacy_origin='unknown', created_at=cutoff.isoformat())
        write_manifest(manifest_path, manifest)
        with database(tmp_path, True, 'subject.sqlite3') as db:
            db.execute(
                'UPDATE histories SET space_id=NULL, run_id=NULL, run_purpose=NULL, created_at=? WHERE id=?',
                ((cutoff - timedelta(days=2)).isoformat(), legacy_id),
            )
            db.execute(
                'UPDATE histories SET space_id=NULL, run_id=NULL, run_purpose=NULL, created_at=? WHERE id=?',
                ((cutoff + timedelta(days=2)).isoformat(), late_legacy_id),
            )
        policy = WithdrawalPolicy(tmp_path)
        task = dict(subject='stone', created=(cutoff + timedelta(days=5)).timestamp(),
                    activity_id='a', object_id='who', run_id='recall')
        # Valid current run row without details['origin'] -> linked.
        _, view = scene_context(tmp_path, 'stone', task, dict(input_revision=current_id, input_text='几点？'), policy)
        assert view['status'] == 'linked'
        # Pre-manifest NULL provenance row without details['origin'] in live+legacy_origin space -> linked.
        _, view = scene_context(tmp_path, 'stone', task, dict(input_revision=legacy_id, input_text='几点？'), policy)
        assert view['status'] == 'linked'
        # Same NULL row timestamped after manifest created_at -> mismatch.
        _, view = scene_context(tmp_path, 'stone', task, dict(input_revision=late_legacy_id, input_text='几点？'), policy)
        assert view['status'] == 'mismatch'
        # When details explicitly includes 'origin', strict equality remains enforced.
        _, view = scene_context(tmp_path, 'stone', task,
                                dict(input_revision=current_id, input_text='几点？', origin={}), policy)
        assert view['status'] == 'mismatch'
        _, view = scene_context(tmp_path, 'stone', task,
                                dict(input_revision=legacy_id, input_text='几点？', origin={'run_id': 'other'}), policy)
        assert view['status'] == 'mismatch'
