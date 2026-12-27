"""The sampled picture and the description a comparator wrote are different evidence."""
from base64 import b64decode
from copy import deepcopy
from dataclasses import replace
import json
from time import monotonic, time
from types import SimpleNamespace

import pytest

from jshi.models.mlx_scheduler import LocalQueueBusy
from jshi.situation import field_journal, place_segments
from jshi.situation.environment import FieldInbox
from jshi.situation.field import EVENTS, PEOPLE, PLACE
from jshi.situation.field_protocol import KINDS
from jshi.situation.place_read import independent_view, sight_scope
from jshi.situation.store import SituationStore
from jshi.subject.process import SubjectProcess
from jshi.subject.situation import situation_material
from jshi.subject.turn_prompt import TurnPromptMixin
from jshi.vision import VisionConfig, VisionService, VisionStore
from jshi.vision.brief_sheet import prepare_brief_inputs
from jshi.vision.main_media import MainImageGate
from jshi.vision.model import VisionModel
from jshi.vision.slow_views import window_notes
from jshi.voice.interaction import requires_visual_grounding
from tests.test_field_prior_context import inbox, pending
from tests.test_place_read_boundaries import reading, scene, state
from tests.test_slow_views import model_reply
from tests.test_vision import image


@pytest.mark.parametrize('question', [
    '看见那个黑色的架子了吗？', '这个房间里有哪些陈设？', '桌上摆的是不是模型？',
    '墙面上挂了什么？', '这间屋的布局怎么样？', '身后有什么东西？', '左边有没有一个架子？',
    '门上挂了几件东西？', '那边放的是什么？', '柜子上有灯吗', '现在这里有红灯没',
])
def test_current_furnishing_question_uses_the_same_voice_gate(question):
    assert sight_scope(question) == 'current'
    assert requires_visual_grounding(question)


@pytest.mark.parametrize('question', [
    '你有几个名字？', '我刚才说到哪里？', '你还记得上一间房里有什么吗？',
    '今天见过几个人？', '这是哪里？', '你下次看见我时提醒我带钥匙。',
    '这里是不是我家？', '你知道这里是什么房间吗？', '这里是什么地方？', '墙上没有挂着东西。',
    '你看到我你直接打招呼，你可以吗？',
])
def test_other_questions_remain_ordinary_questions(question):
    assert sight_scope(question) == ''


def test_same_frame_legacy_text_is_not_independent():
    meta = {'sample_frame': 'a', 'evidence': ['a']}
    assert not independent_view('慢看', 'a', meta)
    assert independent_view('慢看', 'a', dict(meta, independent_view=True))
    assert not independent_view('慢看', 'a', dict(meta, independent_view=True, observation_frames=['b', 'a']))
    assert not independent_view('快看', 'b', dict(meta, independent_view=True))
    snap = scene()
    raw = snap['field_state']
    del raw['current_view'][0]['independent']
    raw['pending'].append({'来源': '慢看', '涉及': PEOPLE, '线索': '人后是旧搁架', '采集': time()})
    question = '桌子旁边有什么？'
    for material in (str(reading(snap, question)), situation_material(None, state(snap, question))):
        assert '本帧暂无可核对' in material and '保留不确定' in material
        assert '旧搁架' not in material and '浅木门' not in material


def test_a_stale_view_and_an_open_place_question_are_not_present_evidence():
    snap = scene()
    field = snap['field_state']
    field['captured_at'] = time()
    field['current_view'][0]['captured'] -= 86400
    field['facts']['F2'] = {'kind': '疑问', 'owner': '当前地点', 'text': '旧房里有几个古董？'}
    query = '那你现在看见了什么？'
    for material in (str(reading(snap, query)), situation_material(None, state(snap, query))):
        assert '暂无可核对' in material and '古董' not in material and '浅木门' not in material


def test_inbox_preserves_citations_and_boundary_without_promoting_text(tmp_path):
    store = SituationStore(tmp_path / 'field.db')
    with store._transaction(write=True) as db:
        field_journal.initialize(db)
    worker = FieldInbox(store)
    worker.submit('stone', 'test', '快看', 'new', 100, {
        PLACE: '旧搁架', EVENTS: '门口有人', 'evidence': ['new', 'old'],
        'evidence_by_part': {PLACE: ['old']}, 'independent_view': True})
    worker.submit('stone', 'test', '快看', 'next', 101, {
        PEOPLE: '侧身', EVENTS: '到达', 'look': {'judgment': '突然换场'}})
    with store._transaction() as db:
        rows = db.execute('select * from field_place_observations order by input_id').fetchall()
        assert [(r['frame'], r['original']) for r in rows] == [('new', ''), ('next', '')]
        original = db.execute('select * from field_inputs where id=?', (rows[0]['input_id'],)).fetchone()
        assert original['text'] == '旧搁架' and json.loads(original['meta'])['evidence'] == ['old']
        assert rows[0]['segment'] != rows[1]['segment']
        assert not place_segments.views(db, 'stone', 'test', 101)['current_view'][0]['independent']


def test_live_brief_does_not_send_a_previous_capture_or_rehydrate_its_notes(tmp_path):
    store = VisionStore(tmp_path, VisionConfig())
    now = time()
    store.set_capture('stone', 'first')
    old = store.add_frame('stone', image('red'), now-86400, 'camera', capture_id='first')
    store.publish('stone', old, '旧门帘。', model='fixture')
    store.set_capture('stone', 'second')
    frame = store.add_frame('stone', image('green'), now, 'camera', capture_id='second')
    scope = store._brief_scope('stone', frame)
    brief = prepare_brief_inputs(store, 'stone', frame, scope, {}, live_only=True)
    assert brief.frames == [frame] and brief.since == now
    assert '旧门帘' not in str(brief.context) and brief.history_frame is None
    store.save_jev_background('stone', frame, '沿用旧门帘', [old, frame], now-86400,
                              scope['start_seq'], monotonic()+1, witnesses=[old])
    assert not window_notes(store, 'stone', frame, '')


@pytest.fixture
def camera(tmp_path):
    config = VisionConfig(face_enabled=False, brief_enabled=False)
    calls = []

    def answer(payload):
        calls.append(payload)
        if payload.get('response_format'):
            return model_reply(payload, 眼前环境='门旁有旧搁架。')
        return {'choices': [{'message': {'content': '只能辨认木门，门旁被遮挡。'}}]}

    store = VisionStore(tmp_path / 'camera', config)
    service = VisionService(store, config, VisionModel(config, answer))
    if service.room_review:
        service.room_review.close()
        service.room_review = None
    store.set_capture('stone', 'active')
    process = SimpleNamespace(vision=service, _main_images=MainImageGate(), _media_context='visit')
    try:
        yield process, calls
    finally:
        service.close()


def turn(process):
    store = process.vision.store
    first = store.add_frame('stone', image('blue'), time()-1, 'camera', capture_id='active')
    anchor = store.add_frame('stone', image('green'), time(), 'camera', capture_id='active')
    snap = scene()
    snap['visual_anchor'] = anchor
    snap['field_state']['current_view'][0].update(frame=anchor, independent=False, text='错误的旧搁架')
    current = state(snap, '门口有没有一个架子？')
    return replace(current, visual_snapshot=None, input_parts=(
        {'kind': 'image', 'reference': first, 'handoff_at': time()-1},
        {'kind': 'image', 'reference': anchor, 'handoff_at': time()})), anchor


def test_single_vs_multiframe_provenance_reaches_both_snapshot_and_field(camera):
    process, calls = camera
    service = process.vision
    sent = []
    service.on_field_material = lambda *args, **kwargs: sent.append(args[4])
    first = service.store.add_frame('stone', image('blue'), time()-1, 'camera', capture_id='active')
    one = service._observe_and_publish('stone', first, [], ('stone', 'camera'), 'periodic_refresh')
    assert one['field']['independent_view'] and sent[-1]['independent_view']
    second = service.store.add_frame('stone', image('green'), time(), 'camera', capture_id='active')
    many = service._observe_and_publish('stone', second, [], ('stone', 'camera'), 'periodic_refresh')
    assert not many['field']['independent_view'] and not sent[-1]['independent_view']
    assert sent[-1]['evidence_by_part'][PLACE] == [second]
    assert sent[-1]['observation_frames'] == [first, second]
    assert sent[-1]['observation_since'] == one['captured']
    assert len(calls) == 2
    current = state(scene(), '你现在能看到什么？')
    fake = SimpleNamespace(vision=SimpleNamespace(field_organizer=True, store=service.store, config=service.config))
    outcome = TurnPromptMixin._visual_material(fake, current, many, 'stone', current.input_text, None, {}, False)
    assert '旧搁架' not in outcome.transport_context


def test_text_only_rechecks_just_the_frozen_picture_once(camera):
    process, calls = camera
    current, anchor = turn(process)
    original = deepcopy(current.situation_snapshot)
    for _ in range(2):
        candidate, media = SubjectProcess._prepare_media(process, current)
        result = situation_material(process, candidate)
        assert '单图核对' in result and '门旁被遮挡' in result
        assert '错误的旧搁架' not in result and not media.media_references
    assert current.situation_snapshot == original and len(calls) == 1
    note, picture = calls[0]['messages'][0]['content']
    assert current.input_text in note['text'] and '旧搁架' not in note['text']
    assert b64decode(picture['image_url']['url'].split(',')[1]) == process.vision.store.image(anchor, 'stone')
    SubjectProcess._prepare_media(process, replace(current, input_text='旁边有什么？'))
    assert len(calls) == 2


@pytest.mark.parametrize('overtaken', [False, True])
def test_turn_uses_the_sample_even_when_the_last_completed_snapshot_disagrees(tmp_path, camera, overtaken):
    from jshi.models.prompt import build_user
    from tests.test_main_situation import utterance
    from tests.test_write_zone_split import ReplyModel, runtime

    received = []

    class Thinking(ReplyModel):
        def generate(self, request):
            received.append(build_user(request))
            return super().generate(request)

    stub, calls = camera
    service = stub.vision
    thinking = Thinking()
    initial, repo = runtime(tmp_path, thinking, None)
    process = SubjectProcess(repo, initial.identities, thinking, vision=service)
    process.visual_field_session = lambda at: 'visit'
    service.field_organizer.close()
    old = service.store.add_frame('stone', image('blue'), time()-1, 'camera', capture_id='active')
    snap = service.store.publish('stone', old, '错误的旧搁架', model='fixture',
                                 field={'independent_view': False, 'scene_account': '柜旁有灯'})
    service.on_field_material('stone', old, snap['captured'], '慢看', {
        PLACE: snap['description'], 'capture_id': 'active', 'independent_view': False,
        'observation_frames': ['previous', old]})
    anchor = (service.store.add_frame('stone', image('green'), time(), 'camera', capture_id='active')
              if overtaken else old)
    envelope = replace(utterance('visit', '门口有没有一个架子？'), visual_snapshot_id=snap['id'],
                       visual_field_anchor=anchor, visual_context_fixed=True)
    process.experience('stone', envelope.text, envelope=envelope, defer_write=True)
    assert '门旁被遮挡' in received[-1] and '旧搁架' not in received[-1] and '柜旁有灯' not in received[-1]
    assert len(calls) == 1
    _, picture = calls[0]['messages'][0]['content']
    assert b64decode(picture['image_url']['url'].split(',')[1]) == service.store.image(anchor, 'stone')


def test_main_image_is_the_only_new_read_and_can_be_seen_again(camera):
    process, calls = camera
    process.vision.config = replace(process.vision.config, cognition_images=True)
    current, anchor = turn(process)
    for _ in range(2):
        candidate, media = SubjectProcess._prepare_media(process, current)
        process._main_images.commit('stone', 'visit', media.media_tokens)
        assert media.media_references == (anchor,) and not media.video_window
        assert '旧搁架' not in situation_material(process, candidate)
    assert not calls


def test_reuse_independent_text_and_abstain_on_lost_capture(camera):
    process, calls = camera
    current, anchor = turn(process)
    current.situation_snapshot['field_state']['current_view'][0].update(independent=True, text='墙角有窗框。')
    prepared, _ = SubjectProcess._prepare_media(process, current)
    assert '墙角有窗框' in situation_material(process, prepared) and not calls
    current.situation_snapshot['field_state']['current_view'][0]['independent'] = False
    process.vision.store.set_capture('stone', 'restart')
    process.vision.store.add_frame('stone', image('red'), time(), 'camera', capture_id='restart')
    prepared, media = SubjectProcess._prepare_media(process, current)
    assert '暂无可核对' in situation_material(process, prepared)
    assert not calls and not media.media_references


def test_withdrawn_photo_cannot_be_read_from_cache_or_snapshot(camera, tmp_path):
    process, calls = camera
    current, anchor = turn(process)
    process.situation = SituationStore(tmp_path / 'field.db')
    process.vision.field_organizer = SimpleNamespace(close=lambda: None)
    prepared, _ = SubjectProcess._prepare_media(process, current)
    assert '门旁被遮挡' in situation_material(process, prepared)
    with process.situation._transaction(write=True) as db:
        db.execute('create table if not exists withdrawn_frames(subject text, frame text)')
        db.execute('insert into withdrawn_frames values(?,?)', ('stone', anchor))
    visual = process.vision.store.publish('stone', anchor, '不能再读的场景', model='fixture',
                                          field={'independent_view': True})
    current = TurnPromptMixin._visual_material(process, current, visual, 'stone', current.input_text, None, {}, False)
    assert '不能再读' not in current.transport_context
    projected, media = SubjectProcess._prepare_media(process, current)
    assert '暂无可核对' in situation_material(process, projected)
    assert len(calls) == 1 and not media.media_references


@pytest.mark.parametrize('reason', ['no_evidence', 'no_reference', 'no_pixels', 'stale', 'busy'])
def test_replayed_match_does_not_survive_an_unfinished_new_check(tmp_path, monkeypatch, reason):
    def recognize(store, subject, row, meta, ask):
        assert 'recognized_unit' not in meta and 'unit_basis' not in meta and 'unit_name' not in meta
        if reason == 'busy':
            raise LocalQueueBusy(1000)
        return {'place_recall': reason}

    def ask(prompt, *, material, response_schema):
        if response_schema['name'] == 'environment_first_view':
            return {'所见依据': '未知'}
        assert '地点复核' not in material['新材料']['E1']
        return {k: [] for k in KINDS}

    monkeypatch.setattr('jshi.situation.place_recall.recognize', recognize)
    worker = inbox(tmp_path, ask)
    worker.submit('stone', 'visit', '慢看', 'sample', time(), {
        PLACE: '边缘遮挡。', 'recognized_unit': 'old', 'unit_name': '旧房', 'unit_basis': '旧挂件',
        'place_recall': 'matched'})
    worker._settle('stone', pending(worker))
    with worker.store._transaction() as db:
        meta = json.loads(db.execute('select meta from field_inputs').fetchone()[0])
        assert meta['place_recall'] == reason
        assert not any(key in meta for key in ('recognized_unit', 'unit_name', 'unit_basis'))
