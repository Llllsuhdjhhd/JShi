"""Keep the offline inspector aligned with the runtime's visual request variants."""

import json
from pathlib import Path
import subprocess
import sys

from jshi.situation import field_visual, field_protocol, field_watches
from jshi.situation.field import FAST_FIELD_NOTE, SLOW_FIELD_NOTE
from jshi.vision.brief_model import FIELD_COMPARISON, FIVE_FRAME_TASK, OBSERVATION
from jshi.vision.fixed_room import ROOM_REVIEW_TASK
from jshi.vision.look_result import LOOK_FORMAT, look_schema
from jshi.vision.slow_views import CORRECTION_TASK, GROUP_TASK, RETIRE_TASK, SINGLE_TASK, WINDOW_TASK
from jshi.voice.jev_prompts import DEEPSEEK_COMPACT_FRONT_EXAMPLE, DEEPSEEK_FRONT_EXAMPLE, FRONT_ORDER

INSPECTOR = Path(__file__).resolve().parents[1] / 'tools/debug_inspector'


def test_visual_requests_and_archive_conditions(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(INSPECTOR))
    monkeypatch.delenv('JSHI_VISION_PROCESSING_MODE', raising=False)
    from build import collect_prompts, prompt_usage_states

    rows = {row['code']: row for row in collect_prompts(0)[0]}
    for code, row in rows.items():
        if code.startswith(('P40-', 'P70-', 'P75-')) or code in ('P80-30.0', 'P80-40.0'):
            continue
        assert all(row['review'][key].strip() for key in ('purpose', 'basis', 'advice')), code
        assert row['current'] or row['status'] == '已退役', code

    from jshi.reflection.thoughts import RecallEvaluationThought
    from jshi.reflection.place_review import PlaceReviewThought
    from jshi.situation.place_recall import LAYOUT, TASK as place_task, SERIES, recognition_schema
    recognition, supplement, layout = rows['P10-29.5.0']['current']
    assert recognition['parts'][0]['text'].splitlines()[0] == place_task
    assert supplement['parts'][0]['text'].splitlines()[0] == place_task + SERIES
    assert '当前原图\n同段补图\nL1 参考图1' in supplement['parts'][0]['text']
    assert layout['parts'][0]['text'] == recognition['parts'][0]['text'].replace(place_task, LAYOUT, 1)
    for item, codes in [(recognition, ['未知','L1','L2','L3']), (supplement, ['未知','L1']),
                        (layout, ['未知','L1','L2','L3'])]:
        schema = json.loads(item['parts'][1]['text'])['json_schema']['schema']
        assert schema['properties']['所在']['enum'] == codes
        assert schema == recognition_schema(codes[1:])['schema']
    assert '跨视角' in recognition['condition'] and '人体遮挡' in supplement['condition']
    assert '名称不参与比较' in recognition['condition']
    assert '成组陈设' in layout['condition'] and '不据此建档' in layout['condition']
    assert '室外近景' in layout['condition'] and '室外近景' not in recognition['condition']
    assert '两张不同原图' in rows['P10-29.5.0']['review']['advice']
    assert '无有效绑定的候选后排' in recognition['condition']
    assert '完整播出' in rows['P10-27.0']['current'][0]['condition']
    assert '重新交给 SayHello 仲裁' in rows['P10-27.0']['current'][0]['condition']
    assert '本帧所见' in rows['P20-10.0']['current'][0]['condition']
    for n, request in enumerate(rows['P80-72.0']['current'], 1):
        assert request['parts'][0]['text'].startswith(field_protocol.ARCHIVE_PLACE_IMAGES)
        assert json.loads(request['parts'][1]['text'])['json_schema'] == field_protocol.place_image_schema(n)
    assert len(rows['P80-72.0']['current']) == 2
    attribution, = rows['P80-74.0']['current']
    assert attribution['parts'][0]['text'] == PlaceReviewThought(None).system_extra()
    assert '对应交谈' in attribution['parts'][1]['text']
    recall = rows['P80-30.0']
    assert recall['current'][0]['parts'][0]['text'] == RecallEvaluationThought.instruction
    assert '迟到回执' in recall['current'][0]['condition']
    assert '同一例' in recall['review']['basis']
    assert '无反证' in recall['current'][0]['condition']
    assert '新旧原件' in rows['P80-40.0']['current'][0]['condition']
    assert '备选超额' in rows['P80-80.0']['current'][0]['condition']
    assert '收紧线' in rows['P80-50.0']['current'][0]['condition']
    assert '知识缺口' in rows['P80-10.0']['review']['advice']
    assert '人工确认' in rows['P80-10.0']['current'][0]['condition']
    assert '快答也重计空闲时间' in recall['current'][0]['condition']
    lanes = rows['P80-70.0']['current']
    assert '35%' in lanes[2]['condition']
    assert [x['parts'][0]['text'] for x in lanes] == [
        field_protocol.ARCHIVE_IDENTITY, field_protocol.ARCHIVE_PERSON,
        field_protocol.ARCHIVE_PLACE, field_protocol.ARCHIVE_PORTRAIT]
    archive = rows['P80-70.0']['otherModes'][0]
    assert field_protocol.EXPERIENCE in archive['parts'][0]['text']
    assert '2400 token' in archive['condition']
    assert '介绍人与被介绍人' in archive['condition']
    assert '迟到介绍不绑定当前面孔' in archive['condition']
    assert '不能把同一次招呼或履约改成疑问' in field_protocol.FIELD
    assert '不能把同一次招呼或履约改成疑问' in field_visual.TASK
    fast = rows['P10-30.0']
    assert '保存回执' in fast['current'][0]['condition']
    assert any('15 秒' in v['condition'] for v in rows['P10-36.0']['current'])
    assert '后续交代按输入合并' in rows['P10-36.0']['current'][0]['condition']
    assert any('图片预处理' in v['condition'] for v in rows['P10-29.5.0']['current'])
    first, = fast['current']
    assert first['label'] == '分步模式 · 第一步判断'
    assert '同一输入的开播回执' in first['condition']
    assert '首句完整即可播' in first['condition']
    assert '先写 front：没有要说的话写 null' in first['parts'][0]['text']
    assert first['parts'][0]['text'].count(FRONT_ORDER + DEEPSEEK_FRONT_EXAMPLE) == 1
    assert [p['text'] for p in first['parts'] if p['optional'] and '替换直答顺序示例' in p['label']] == [
        DEEPSEEK_COMPACT_FRONT_EXAMPLE]
    assert 'DeepSeek' in first['condition'] and 'DeepSeek' in fast['review']['purpose']
    assert not any(item['optional'] and item['text'] == '{"front":' for item in first['parts'])
    assert '后置的 front' in fast['review']['purpose']
    assert '不重复交接' in rows['P10-35.0']['current'][0]['condition']
    assert '视觉主动提问已让位' in rows['P10-35.0']['current'][0]['condition']
    assert '通用许可' in first['condition'] and 'redirect 已让位' in first['condition']
    assert '近期原话与事件' in first['materialGuide']
    assert all(code in first['materialGuide'] for code in ('P10-35.0', 'P60-10.0'))
    assert '按本轮原话核对环境场、信封和近期原话' in first['parts'][0]['text']
    assert [part['label'] for part in first['parts'] if not part['optional']] == ['第一步 · System', '第一步 · User']
    combined, native = fast['otherModes']
    for mode in (first, combined):
        fragment, = (p['text'] for p in mode['parts'] if p['label'] == '语音输入 · 人物项可选字段')
        assert json.loads('{' + fragment + '}')['media_playback']['type'] == 'boolean'
        assert 'media_playback' in mode['condition']
    assert not any('media_playback' in p['text'] for p in native['parts'])
    assert all(DEEPSEEK_FRONT_EXAMPLE not in part['text'] for mode in (combined, native) for part in mode['parts'])
    for mode in (first, combined, native):
        assert any('上次输出未通过校验' in item['text'] and item['optional'] for item in mode['parts'])
    for mode in (first, combined, native):
        assert any('当面介绍第三人' in part['text'] for part in mode['parts'])
        assert any('典故不能证明取名动机' in part['text'] for part in mode['parts'])
        assert '快答不能声称已检索' in mode['condition']
        assert '静默 1.2 秒' in mode['condition']
    assert any('内部引文和轨迹核对问题不主动询问' in item['condition']
               for item in rows['P10-27.0']['current'])
    assert '分开核对创建者、取名人和取名原因' in rows['P10-35.0']['current'][0]['parts'][0]['text']
    assert '明确指认或记人请求不生成短答' in native['condition']
    assert '待播、播放中或暂停' in first['parts'][0]['text']
    assert '相邻原话' in first['parts'][0]['text']
    assert '符合快答条件就直接答完' in first['parts'][0]['text']
    assert '地点经验或往事' in first['parts'][0]['text'] and '先查地点经验' in first['condition']
    assert any('先说时机再说动作' in item['text'] for item in first['parts'])
    assert '一句确认就能答完' in rows['P10-35.0']['current'][0]['parts'][0]['text']
    assert '沿用原时机' in rows['P10-35.0']['current'][0]['condition']
    assert '查以往的地点经验' in rows['P10-35.0']['current'][0]['parts'][0]['text']
    from tools.start_mlx_chat import warm_prefixes
    for route, prefix in warm_prefixes(['fast-entry', 'fast-combined', 'fast-handoff']):
        assert prefix in rows['P90-20.0']['text'], route
    for code in ('P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
        for variant in rows[code]['current']:
            handoff = [p for p in variant['parts'] if p['optional'] and '本轮抢播交接' in p['text']]
            assert bool(handoff) == ('主动' not in variant['label'])
            assert ('后续交代按输入合并' in variant['condition']) == bool(handoff)
            assert any('本人明确更正过的' in p['text'] for p in variant['parts']) == bool(handoff)
            assert ('previous_correction' in variant['parts'][0]['text']) == ('主动' not in variant['label'])
            assert ('previous_correction' in variant['condition']) == ('主动' not in variant['label'])
    scene = rows['P10-27.0']['current'][-1]
    assert '用户发言进入判断后让路' in scene['condition']
    assert '单人新轨迹' in rows['P10-27.0']['current'][0]['condition']
    for mode in (first, combined):
        assert '句首称呼线索' in mode['condition']
        assert any('与已知人名或留心对象同名' in part['text'] for part in mode['parts'])
        assert any('先看原话叫谁' in part['text'] for part in mode['parts'])
    from jshi.voice.jev import FACE_REVIEW_INSTRUCTION, SCENE_REVIEW, WAITING_FOR_ANSWER
    local = rows['P10-25.0']['current']
    assert len(local) == 2 and local[0]['parts'] == local[1]['parts']
    assert '本机' in local[1]['condition'] and '不写档' in local[1]['condition']
    visual = {item['label']: item for item in rows['P10-27.0']['current']}
    assert {'本轮人脸复核 · 支持并核对', '本轮人脸复核 · 看不清'} <= visual.keys()
    for label, variant in visual.items():
        assert ('不重排失效观察' in variant['condition']) == (not label.startswith('本轮人脸复核'))
        assert ('起播前都要复查现场和约定' in variant['condition']) == ('独立视觉审视' in label or variant is scene)
        system, user = (p['text'] for p in variant['parts'][:2])
        if not label.startswith('本轮人脸复核'):
            assert SCENE_REVIEW in system
            continue
        confirm = '支持并核对' in label
        base = SCENE_REVIEW.replace('向这位声音候选核实称呼', '向这位候选人核实称呼') if confirm else SCENE_REVIEW
        assert system.startswith(base + '\n' + FACE_REVIEW_INSTRUCTION)
        packet = json.loads(user)
        review = packet['本轮人脸复核']
        assert 0 <= review['距本帧秒数'] <= 2.5
        if confirm:
            assert review['本机双图比对'] == '支持'
            assert packet['受话对象依据'] == {'核对': review['候选人物']}
        else:
            assert review['本机双图比对'] == '看不清' and '候选人物' not in review
            assert '核对' not in packet.get('受话对象依据', {})
    assert '语音当时判断' in scene['condition']
    assert '已应答' in scene['condition']
    assert any('对应答复已播完' in part['text'] for part in scene['parts'])
    assert all('续播' in item['condition'] for item in (first, combined))
    assert any('语音当时判断为' in p['text'] for p in scene['parts'])
    assert any(WAITING_FOR_ANSWER == part['text'] for part in scene['parts'])
    assert '前20秒' in scene['condition']
    for template in [first, combined, *(v for key in ('P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0')
                                      for v in rows[key]['current'])]:
        system = next(part['text'] for part in template['parts'] if 'JSON Schema：' in part['text']
                      and (SLOW_FIELD_NOTE in part['text'] or FAST_FIELD_NOTE in part['text']))
        assert field_watches.WATCH_ACTION_NOTE in system
        schema = json.loads(system.split('JSON Schema：', 1)[1].splitlines()[0])
        assert schema.get('anyOf', [schema])[0]['properties']['留心'] == field_watches.watch_action_schema()
    assert '须先见离开' in rows['P10-27.0']['current'][0]['parts'][0]['text']
    assert '无须全画面无人' in scene['condition']
    assert any('本帧人脸再次确认' in p['text'] and p['optional'] for p in scene['parts'])
    assert any('先用新观察核对' in p['text'] for p in scene['parts'])
    assert '等待语和撤回' in scene['condition']
    assert any('"已应答":true' in item['text'] for item in scene['parts'])
    assert combined['label'] == '合并模式' and any(FAST_FIELD_NOTE in part['text'] for part in combined['parts'])
    assert native['label'] == '原生决策模式' and not any('materialGuide' in v for v in fast['otherModes'])
    assert {code for code, row in rows.items() if row.get('otherModeOnly')} == {'P10-80.0', 'P10-100.0'}
    assert '第一步冻结的环境场依据' in rows['P10-35.0']['current'][0]['parts'][1]['text']
    writer = rows['P60-10.0']['current'][0]
    assert '实际交付记录' in writer['materialGuide']
    assert '本轮只整理交往片场。' in writer['parts'][0]['text']
    assert '当前环境场' in writer['parts'][1]['text']

    current_quick, = rows['P10-22.0']['current']
    assert current_quick['label'] == '结构化 · 只有当前图'
    assert '仅送当前图' in current_quick['condition']
    assert '当前图（此刻的完整视野）' in current_quick['parts'][0]['text']
    five_variant, *other_quick = rows['P10-22.0']['otherModes']
    five = five_variant['parts']
    assert FIVE_FRAME_TASK in five[0]['text']
    assert '五帧已合成为1张拼图' in five[0]['text']
    assert json.loads(five[1]['text']) == look_schema(5)
    legacy_quick = [current_quick, *other_quick]
    assert len(legacy_quick) == 6
    for variant, image_count in zip(legacy_quick[:3], [1, 2, 1]):
        assert json.loads(variant['parts'][1]['text']) == look_schema(image_count)
    for group in (legacy_quick[:3], legacy_quick[3:]):
        for variant, task in zip(group, (OBSERVATION, FIELD_COMPARISON, FIELD_COMPARISON)):
            assert task in variant['parts'][0]['text']
    assert all(LOOK_FORMAT in v['parts'][0]['text'] for v in legacy_quick[:3])
    with monkeypatch.context() as context:
        context.setenv('JSHI_VISION_PROCESSING_MODE', 'five_frame')
        selected = next(row for row in collect_prompts(0)[0] if row['code'] == 'P10-22.0')
        assert selected['current'] == [five_variant]
        assert selected['otherModes'] == legacy_quick
    assert {'P10-21.0', 'P10-23.0', 'P10-24.0'} <= rows.keys()
    single, rolling, full = rows['P10-20.0']['current']
    for variant, size in ((single, 1), (rolling, 3), (full, 12)):
        prompt, contract = variant['parts']
        body = prompt['text']
        assert (SINGLE_TASK if size == 1 else GROUP_TASK) in body
        assert '此前已知环境' not in body and '已有单帧描述' not in body
        assert body.count('〔末图 JPEG〕') == 1
        assert body.count('〔历史拼图 JPEG〕') == int(size > 1)
        assert body.index(f'图{size}（最新）') < body.index('〔末图 JPEG〕')
        fields = json.loads(contract['text'])['json_schema']['schema']['properties']
        assert ('淘汰旧图' in fields) == (size == 12)
        assert ('随身物复核' in fields) == (CORRECTION_TASK in body) == (variant is full)
        if size > 1:
            assert WINDOW_TASK in body
            assert body.index(f'图{size - 1} {{') < body.index('〔历史拼图 JPEG〕') < body.index(f'图{size}（最新）')
            changes = fields['过程变化']['items']['anyOf'][1]['properties']
            assert changes['images']['items']['enum'] == list(range(1, size + 1))
            assert changes['notes']['items']['enum'] == ([1] if size == 3 else [1, 2, 3])
    assert RETIRE_TASK in full['parts'][0]['text']
    full_body = full['parts'][0]['text']
    assert '同材料1' in full_body and full_body.count('{快看原观察}') == 1
    assert full_body.index('〔末图 JPEG〕') < full_body.index('待复核旧项 {"物1"')
    assert '"原认为随身"' in full_body and '"旧判断"' not in full_body
    full_fields = json.loads(full['parts'][1]['text'])['json_schema']['schema']['properties']
    assert full_fields['淘汰旧图']['enum'] == [1,2,3,4]
    review = full_fields['随身物复核']
    assert review['required'] == list(review['properties']) == ['物1']
    correction = review['properties']['物1']
    assert correction['required'] == ['对照图', '判别', '现物词']
    assert correction['properties']['对照图']['enum'] == list(range(12))
    assert correction['properties']['判别']['enum'] == ['仍随人', '与人分离的固定背景', '看清连接处的固定背景', '无法判断']
    assert correction['properties']['现物词']['maxLength'] == 20
    manual, = rows['P10-15.0']['current']
    assert '较早' in manual['parts'][0]['text']
    assert json.loads(manual['parts'][1]['text']) == {'type':'json_object'}
    room, schema = rows['P10-28.0']['current'][0]['parts']
    assert ROOM_REVIEW_TASK in room['text']
    sequence = json.loads(schema['text'])['schema']['properties']['逐图']
    assert sequence['minItems'] == sequence['maxItems'] == 2
    visual, history, refresh, general, online_talk, local_talk, place, first_view, watch_eval = rows['P10-29.0']['current']
    repair, tracks = rows['P10-29.0']['otherModes']
    assert field_watches.WATCH_EVAL_INSTRUCTION in watch_eval['parts'][0]['text']
    assert '最多六项' in watch_eval['condition']
    assert '最近更新超过半秒' in watch_eval['condition']
    assert all('保留同次带看' in item['condition'] for item in (online_talk, local_talk))
    assert '同批地点复核共享 1 秒排队时限' in visual['condition']
    assert all('未播草稿' in item['condition'] for item in (online_talk, local_talk))
    assert all('匹配待观察的留心信号' in item['condition'] and '比旧场更长' in item['condition']
               for item in (visual, history, general, online_talk, local_talk, place))
    assert all('本场已播完的约定回应' in item['condition'] for item in (visual, history, general))
    assert all('上次会话已结束的约定' in item['condition'] for item in (visual, history, general, place))
    assert all('发言归属' in item['condition'] for item in (general, place))
    assert field_visual.TASK in visual['parts'][0]['text']
    assert json.loads(visual['parts'][1]['text'])['json_schema']['name'] == 'environment_visual_facts'
    assert '接续前段' in history['parts'][1]['text']
    assert field_visual.REFRESH_TASK in refresh['parts'][0]['text']
    assert field_visual.LABEL_TASK in repair['parts'][0]['text']
    assert field_protocol.FIELD in general['parts'][0]['text']
    assert field_protocol.FIRST_VIEW in first_view['parts'][0]['text']
    assert field_protocol.PLACE_ANSWER in place['parts'][0]['text']
    from jshi.situation import place_grounding
    for variant in (online_talk, local_talk):
        assert place_grounding.POINTING in variant["parts"][0]["text"]
        assert "回指" in variant["condition"]
        assert (field_protocol.FIELD + field_protocol.DIALOGUE_PROOF) in variant['parts'][0]['text']
        assert '话号' in variant['condition']
        assert '先选操作再填目标' in variant['condition'] and '本条 E 号依据' in variant['condition']
        assert '一至八条操作' in variant['condition'] and '分句只作原话引用' in variant['condition']
    assert field_protocol.DIALOGUE_PROOF not in general['parts'][0]['text']
    talk = json.loads(online_talk['parts'][1]['text'])
    online_system, _, retry = online_talk['parts']
    assert '普通材料E号每项至少1条操作，不超过各自数组上限' in online_system['text']
    assert retry['optional'] and '每个普通E号至少1条操作，不超过各自数组上限' in retry['text']
    assert "全部键['地点指认', 'E1']" in retry['text'] and '{校验错误}' in retry['text']
    assert '不写只填{"操作":"不写","依据":["该E号"]}' in retry['text']
    assert json.loads(local_talk['parts'][0]['text'].splitlines()[-1]) == talk
    statement = talk['新材料']['E1']
    assert statement['原描述'] == '{对方本句原话}' and statement['共同出处'] == ['话1']
    assert statement['发言归属']['代号'] == 'A1'
    local_schema = json.loads(local_talk['parts'][1]['text'])['json_schema']
    assert local_schema == field_protocol.field_schema(
        {'E1': {'source': '交谈陈述'}}, {}, pointing=place_grounding.Context({'E1':{}}, {}))
    # The online example embeds the same one-statement schema with repeated fields factored out.
    compact = json.loads(next(line for line in online_talk['parts'][0]['text'].splitlines() if '"$defs"' in line))
    definitions = compact.pop('$defs')

    def expand(spec):
        if isinstance(spec, dict):
            if '$ref' in spec:
                return expand(definitions[spec['$ref'].removeprefix('#/$defs/')])
            return {k: expand(v) for k, v in spec.items()}
        if isinstance(spec, list):
            return [expand(item) for item in spec]
        return spec

    online_schema = expand(compact)
    assert online_schema == local_schema['schema']
    for schema in (online_schema, local_schema['schema']):
        assert schema['properties']['E1']['minItems'] == 1 and schema['properties']['E1']['maxItems'] == 8
        *full, skip = schema['properties']['E1']['items']['anyOf']
        assert all(list(item['properties'])[:2] == ['操作', '目标'] for item in full)
        assert all('不写' not in item['properties']['操作']['enum'] for item in full)
        assert list(skip['properties']) == ['操作', '依据']
        assert skip['properties']['操作']['enum'] == ['不写']
        assert skip['properties']['依据']['items']['enum'] == ['E1']
    dispute, fallback = rows['P20-65.0']['current']
    assert field_protocol.SLOW in dispute['parts'][0]['text']
    assert json.loads(fallback['parts'][1]['text'])['当时依据'][0]['原描述'] == statement['原描述']
    _, online_review, local_review = rows['P80-70.0']['otherModes']
    for variant in (online_review, local_review):
        assert field_protocol.EXPERIENCE in variant['parts'][0]['text'] and '自身 V 号' in variant['condition']
    review = json.loads(online_review['parts'][1]['text'])
    assert json.loads(local_review['parts'][0]['text'].splitlines()[-1]) == review
    assert review['原描述']['E1']['内容'] == statement['原描述']
    change = review['待回顾']['V1']
    assert change['对象'] == change['内容'] == '' and change['依据'] == ['E1']
    for code in ('P10-30.0', 'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
        current = rows[code]['current'][0]
        assert (FAST_FIELD_NOTE if code == 'P10-30.0' else SLOW_FIELD_NOTE) in current['parts'][0]['text']
        assert '待整理证据' in current['parts'][1]['text']
    (tmp_path / 'model_settings.local.json').write_text('{"jev_mode": "legacy"}')
    states = prompt_usage_states([tmp_path])
    assert states['P10-70.0']['archived'] and not states['P10-75.0']['archived']


def test_combined_template_matches_complete_request(monkeypatch):
    """Check the displayed schema, common prefix and filtered input against one offline call."""
    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    from jshi.models.prompt import build_system, build_user
    from jshi.voice.jev import VoiceJEV
    from tests.test_jev_split_modes import Model, entry, preparation

    rows = {row['code']: row for row in collect_prompts(0)[0]}
    combined = next(v for v in rows['P10-30.0']['otherModes'] if v['label'] == '合并模式')
    parts = {p['label']: p['text'] for p in combined['parts']}
    warm = next(v for v in rows['P90-20.0']['otherModes'] if v['label'] == '快思考合并模式')
    field = {'当前环境场': {k: {} for k in ('所处环境', '现场人物', '关系', '近期经过', '未解疑问')},
             '环境场版本': 1, '待整理证据': [], '本轮可引用材料': ['I1'],
             '历史经验': ['仅供主认知'], '近半小时变化': ['较早观察'], '相关人物的以往经验': ['旧档案']}
    line = {'n': 1, 'who': 'unknown', 'text': '{本轮原话}', 'at': 1800000000000, 'source': 'web_text',
            'voice_evidence': {'strength': 'unavailable', 'basis': '非声音输入，无声纹证据'}}
    model = Model([entry(preparation=preparation(),
                         items=[{'i': 1, 'person': 'unknown', 'certainty': 'unknown', 'why': '无声纹'}])])
    gate = VoiceJEV(model, mode='combined', fallback_models=[])
    result = gate.decide_batch('stone', [line], [], {'state': 'completed', 'now': line['at'],
                                                    '_situation_material': field})
    assert not result.model_error
    request, = model.requests
    assert build_system(request) == parts['带环境场的完整组包 · System']
    assert build_user(request) == parts['带环境场的完整组包 · User']
    assert build_system(request).startswith(warm['parts'][0]['text'])
    assert field['历史经验'] == ['仅供主认知']


def test_room_archive_parent_is_separate_from_current_residence(monkeypatch):
    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    from jshi.situation.field_journal import view

    state = {'facts': {}, 'live_space': {'location_status': '已确认', 'recorded_home': '{住宅名}'}}
    field = view(state, 2000)
    sample = {key: field[key] for key in ('现场清晰度', '实时现场')}
    assert sample['实时现场']['空间'] == {'状态': '已确认', '档案归属': '{住宅名}'}
    rows = {row['code']: row for row in collect_prompts(0)[0]}
    for code in ('P10-27.0', 'P10-30.0', 'P10-35.0', 'P10-80.0',
                 'P20-10.0', 'P20-20.0', 'P20-50.0', 'P20-60.0'):
        row = rows[code]
        for mode in row['current'] + row.get('otherModes', []):
            shown, = [p for p in mode['parts'] if p['label'] == 'User · 已确认房间的档案归属']
            assert shown['optional'] and json.loads(shown['text']) == sample, (code, mode['label'])


def test_field_templates_follow_batch_schemas(monkeypatch):
    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    row = next(item for item in collect_prompts(0)[0] if item['code'] == 'P10-29.0')
    visual, history, _, general = row['current'][:4]
    for variant in (visual, history, general):
        user, schema = variant['parts']
        material = json.loads(user['text'].splitlines()[-1])
        expected = json.loads(schema['text'])['json_schema']
        targets = {k: {'kind': item['类别']} for k, item in material['旧场'].items()}
        predecessors = material['近半小时变化']['变化']
        batch = {k: {'source': item['来源'], 'part': item['栏目']} for k, item in material['新材料'].items()}
        if variant is general:
            assert expected == field_protocol.field_schema(batch, targets, predecessors)
            continue

        # Rebuild the original observations from this template's short quote references.
        quotes = material.pop('引文')
        for key, item in batch.items():
            item['text'] = '。'.join(t for ref, t in quotes.items() if ref.startswith(key + '.'))

        def ask(prompt, *, material, response_schema):
            assert prompt == field_visual.TASK
            assert material['引文'] == quotes
            assert response_schema == expected
            return {key: [] for key in response_schema['schema']['properties']}

        field_visual.settle(ask, material, batch, targets, segments=material['轨迹段'], predecessors=predecessors)


def test_place_layout_template_matches_visual_request(monkeypatch, tmp_path):
    from base64 import b64decode
    from jshi.situation import place_recall
    from jshi.vision import scene
    from jshi.vision.config import VisionConfig
    from jshi.vision.model import VisionModel

    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    row = next(row for row in collect_prompts(0)[0] if row['code'] == 'P10-29.5.0')
    user, schema = row['current'][2]['parts']
    monkeypatch.setattr(scene, 'encoded_view', lambda data, *, side: data)
    groups = [[(bytes([i, n]), dict(anchor=f'private-{i}', name='家中卧室', description='旧的地点描述'))
               for n in (1, 2)] for i in (1, 2, 3)]
    images, aliases, material = place_recall._comparison(b'current', groups)
    assert aliases == {f'L{i}': f'private-{i}' for i in (1, 2, 3)}
    calls = []

    def capture(payload):
        calls.append(payload)
        answer = dict(首图范围='室内', 支持与反证='仅有一件共同物品', 证据判断='不足', 所在='未知')
        return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    model = VisionModel(VisionConfig(), capture, data_dir=tmp_path)
    model.background_json(place_recall.LAYOUT, images=images, material=material,
                          response_schema=place_recall.recognition_schema(aliases))
    payload, = calls
    message, = payload['messages']
    assert message['role'] == 'user'
    content = message['content']
    expected = user['text']
    for code in aliases:
        expected = expected.replace('{' + code + '结构句数组}', '[]')
    assert expected == '\n'.join(item['text'] for item in content if item['type'] == 'text')
    assert json.loads(schema['text']) == payload['response_format']
    assert [b64decode(item['image_url']['url'].split(',')[1]) for item in content
            if item['type'] == 'image_url'] == [b'current'] + [data for group in groups for data, _ in group]


def test_place_sweep_templates_follow_visual_request(monkeypatch, tmp_path):
    from base64 import b64decode
    from contextlib import nullcontext
    from types import SimpleNamespace

    from jshi.situation import place_sweep
    from jshi.vision import scene
    from jshi.vision.config import VisionConfig
    from jshi.vision.model import VisionModel

    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    row = next(row for row in collect_prompts(0)[0] if row['code'] == 'P10-29.6.0')
    guided, ordinary, pan = row['current']
    assert '过渡图' in pan['condition']
    assert '带看原话' in guided['condition'] and '共同背景' in ordinary['condition']
    assert '穿门再返回' in row['review']['advice']

    # Exercise both camera orders, retaining the real user packing and transport schema.
    views = [SimpleNamespace(frame=f'private-{i}') for i in range(place_sweep.LIMIT + 2)]
    pairs = [(i, view, None) for i, view in enumerate(views[1:-1])]
    db = SimpleNamespace(execute=lambda *args: SimpleNamespace(rowcount=0))
    store = SimpleNamespace(_transaction=lambda **kw: nullcontext(db))
    monkeypatch.setattr(place_sweep.resolution, 'strong_overlap', lambda *args: True)
    monkeypatch.setattr(place_sweep, '_select', lambda *args: pairs)
    monkeypatch.setattr(place_sweep.place_recall, 'image', lambda db, subject, frame: frame.encode())
    monkeypatch.setattr(scene, 'encoded_view', lambda data, *, side: data)
    calls = []

    def capture(payload):
        calls.append(payload)
        fields = payload['response_format']['json_schema']['schema']['required']
        answer = {k: '不足' for k in fields}
        answer.update(画面依据='无法判断途中经过', 跨界='不确定')
        return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    model = VisionModel(VisionConfig(), capture, data_dir=tmp_path)
    for variant, touring in ((guided, True), (ordinary, False)):
        root, end = (views[-1], views[0]) if touring else (views[0], views[-1])
        monkeypatch.setattr(place_sweep, '_window', lambda *args: place_sweep.Window(root, end, ()))
        job = dict(guided=touring, statement=21 if touring else None, version=7, input_id=42)
        place_sweep.process(store, 'test', job, model.background_json)
        payload = calls.pop()
        message, = payload['messages']
        assert message['role'] == 'user'
        content = message['content']
        user, schema = variant['parts']
        assert user['text'] == '\n'.join(item['text'] for item in content if item['type'] == 'text')
        assert json.loads(schema['text']) == payload['response_format']
        assert [b64decode(item['image_url']['url'].split(',')[1]).decode() for item in content
                if item['type'] == 'image_url'] == [v.frame for v in views]

    images = place_sweep.pan_images(db, 'test', *views[:3])
    assert not place_sweep.check_pan(model.background_json, images)
    payload = calls.pop()
    msg, = payload['messages']
    user, schema = pan['parts']
    assert user['text'] == '\n'.join(item['text'] for item in msg['content'] if item['type'] == 'text')
    assert json.loads(schema['text']) == payload['response_format']


def test_place_concept_reviews_follow_visual_requests(monkeypatch, tmp_path):
    from base64 import b64decode
    from contextlib import nullcontext
    from copy import deepcopy
    from types import SimpleNamespace

    from jshi.situation import place_concept
    from jshi.vision import scene
    from jshi.vision.config import VisionConfig
    from jshi.vision.model import VisionModel

    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts
    rows = {r['code']: r for r in collect_prompts(0)[0]}
    monkeypatch.setattr(place_concept.place_evidence, 'withdrawn', lambda *args: False)
    monkeypatch.setattr(place_concept.place_recall, 'image', lambda db, subject, frame: frame.encode())
    monkeypatch.setattr(place_concept.place_segments, 'active', lambda *args: {'started': 95})
    monkeypatch.setattr(scene, 'encoded_view', lambda data, *, side: data)
    store = SimpleNamespace(_transaction=nullcontext)
    ctx = SimpleNamespace(speakers={}, views={'景1': {'frame': 'old', 'text': '旧图描述'}})
    batch, claims, calls = {}, {}, []
    cases = [
        ('这里是松涛谷。', '松涛谷', '陌生地名', {'所指': '镜头所在场所'}),
        ('刚刚经过门廊，现在是另一个展厅。', '展厅', '路过', {'判断': '已到另一处', '分句': '句2'}),
        ('刚才有花架的那处是另一个房间，是茶室。', '房间', '旧图撤回',
         {'明确另一处': '是', '分句': '句1', '场所名词': '茶室'}),
    ]

    def capture(payload):
        calls.append(payload)
        return {'choices': [{'message': {'content': json.dumps(answer, ensure_ascii=False)}}]}

    model = VisionModel(VisionConfig(), capture, data_dir=tmp_path)
    for n, (words, noun, advice, answer) in enumerate(cases, 7):
        row = rows[f'P10-29.{n}.0']
        variant = row['current'][0]
        assert len(row['current']) == (2 if n == 8 else 1)
        assert '每批至多一次' in variant['condition'] and advice in row['review']['advice']
        key = f'E{n}'
        clauses = field_protocol.speech_clauses(words)
        ctx.speakers[key] = dict(speaker='private-name', current={'frame': 'now', 'captured': 99}, clauses=clauses,
                                 prior={'地点': '大厅', '距本句秒': 5.0}, confirmed_at=95.01, state=[3, 0, 'private-digest'])
        batch[key] = dict(text='自述：' + words + '；匠石回复：旧回答', meta='{}', session='test', captured=100)
        claim = dict(指向='眼前', 关系='本处', 场所名词=noun, 回指图='无', 原话=words, 称呼='')
        if n == 9:
            claim.update(指向='回指', 关系='另一处', 参照词=['花架'], 回指图='景1')
        claims[key] = claim
        place_concept.check(store, 'test', batch, ctx, {key: deepcopy(claim)}, model.background_json)
        payload = calls.pop()
        message, = payload['messages']
        assert message['role'] == 'user'
        content = message['content']
        assert [item['type'] for item in content] == ['text', 'text', 'text', 'image_url']
        assert b64decode(content[-1]['image_url']['url'].split(',')[1]) == (b'old' if n == 9 else b'now')
        user, schema = variant['parts']
        template = user['text'].replace('{本句原话}', words).replace('{候选场所名词}', noun)
        template = template.replace('{上一处地点}', '大厅').replace('{原话分句一}', clauses['句1'])
        template = template.replace('{原话分句二}', clauses.get('句2', ''))
        assert template == '\n'.join(item['text'] for item in content if item['type'] == 'text')
        assert json.loads(schema['text']) == payload['response_format']

    # Both 94.99 and 95.01 round to 5.0 seconds ago. Only the first precedes the new segment.
    state = ctx.speakers['E8']
    state['prior']['地点'] = '小展厅'
    repeat = dict(claims['E8'], 关系='另一处')
    answer = {'判断': '本处说明', '分句': '无'}
    place_concept.check(store, 'test', batch, ctx, {'E8': repeat}, model.background_json)
    assert not calls
    state['confirmed_at'] = 94.99
    place_concept.check(store, 'test', batch, ctx, {'E8': repeat}, model.background_json)
    assert len(calls) == 1 and repeat['指向'] == '待核'
    calls.clear()

    # Only a same-speaker plan immediately before a fresh view may accompany the current clauses.
    ordinary, planned = rows['P10-29.8.0']['current']
    assert '同一分句' in ordinary['condition'] and '不能补出' in ordinary['condition']
    assert '同词且初判本处' in planned['condition'] and '10 秒' in planned['condition']
    assert '末尾往前逐字' in rows['P10-29.9.0']['current'][0]['condition']
    plan = '我带你去下一个展厅。'
    state.update(at=100, confirmed_at=89)
    ctx.speakers['E1'] = {'speaker': state['speaker']}
    answer = {'判断': '已到另一处', '分句': '句2'}

    def review(*, when=90, previous=plan, speaker='private-name', relation='本处', quote='', interrupted=False):
        ctx.speakers['E1']['speaker'] = speaker
        inputs = {
            'E1': dict(id=1, source='交谈陈述', captured=when, meta='{}', text=f'自述：{previous}；匠石回复：旧回答'),
            'E8': dict(batch['E8'], id=8, source='交谈陈述'),
        }
        if interrupted:
            inputs['E2'] = dict(id=2, source='交谈陈述', captured=97, text='旁人插话', meta='{}')
        current = dict(claims['E8'], 关系=relation, 换处原话=quote)
        pending = {'E1': {'指向': '计划或邀请'}, 'E8': current}
        place_concept.check(store, 'test', inputs, ctx, pending, model.background_json)
        assert len(calls) == 1
        payload = calls.pop()
        message, = payload['messages']
        assert message['role'] == 'user'
        content = message['content']
        assert [item['type'] for item in content] == ['text', 'text', 'text', 'image_url']
        assert b64decode(content[-1]['image_url']['url'].split(',')[1]) == b'now'
        actual = '\n'.join(item['text'] for item in content if item['type'] == 'text')
        template = planned if '同人前句计划' in actual else ordinary
        user, schema = template['parts']
        expected = user['text'].replace('{上一处地点}', state['prior']['地点']).replace('{同人前句计划原话}', previous)
        expected = expected.replace('{原话分句一}', state['clauses']['句1']).replace('{原话分句二}', state['clauses']['句2'])
        assert actual == expected and json.loads(schema['text']) == payload['response_format']
        return template, current

    selected, arrived = review()
    assert selected is planned and arrived['关系'] == '另一处' and arrived['换处原话'] == '句2'
    selected, conflicting = review(quote='句1')
    assert selected is planned and conflicting['指向'] == '待核'
    state['confirmed_at'] = 90
    selected, too_early = review()
    assert selected is ordinary and too_early['指向'] == '待核'
    state['confirmed_at'] = 89
    for invalid in [dict(when=89.99), dict(when=99), dict(previous='问' * 121),
                    dict(speaker='someone-else'), dict(interrupted=True)]:
        selected, unconfirmed = review(**invalid)
        assert selected is ordinary and unconfirmed['指向'] == '待核'
    for quote in ('', '句1', '句2'):
        selected, current = review(relation='另一处', quote=quote)
        assert selected is ordinary and current['指向'] == ('眼前' if quote == '句2' else '待核')
    state['prior']['地点'] = '大厅'
    selected, distinct = review()
    assert selected is ordinary and distinct['关系'] == '另一处'

    # A confirmed old view can keep the quoted noun when the second model paraphrases it.
    old = dict(claims['E9'], 称呼='房间')
    answer = {'明确另一处': '是', '分句': '句1', '场所名词': '茶馆'}
    place_concept.check(store, 'test', batch, ctx, {'E9': old}, model.background_json)
    assert len(calls) == 1 and old['场所名词'] == '房间' and old['换处原话'] == '句1'
    calls.clear()

    # A real mixed batch has one shared review slot.
    answer = cases[0][-1]
    place_concept.check(store, 'test', batch, ctx, claims, model.background_json)
    assert len(calls) == 1


def test_refresh_preserves_runtime_snapshot(tmp_path):
    output = tmp_path / 'inspector'
    command = [sys.executable, str(INSPECTOR / 'build.py'), '--refresh-prompts',
               '--versions', '0', '--output', str(output)]
    subprocess.run(command, check=True)
    data = output / 'data'

    def read(name):
        script = (data / f'{name}.js').read_text()
        return json.loads(script.split('=', 1)[1].rstrip().removesuffix(';'))

    manifest = read('manifest')
    captured = {'group': '提示词实录', 'id': 'existing', 'source': 'offline',
                'purpose': 'introspection', 'system': '评价匠石这次看到的自省候选',
                'user': 'already captured', 'date': None}
    history = read('history') + [captured]
    (data / 'history.js').write_text('window.inspectorData["history"]=' + json.dumps(history) + ';')
    recordings = output / 'media' / 'isolation-fixture.wav'
    recordings.write_bytes(b'already captured')
    runtime = {name: (data / name).read_bytes() for name in ('scenes.js', 'timings.js', 'audio.js', 'database.js')}
    subprocess.run(command, check=True)
    assert recordings.read_bytes() == b'already captured'
    for name, original in runtime.items():
        assert (data / name).read_bytes() == original
    entry = next(row for row in read('history') if row['id'] == 'existing')
    assert entry['code'] == 'P80-50.0' and entry['user'] == captured['user']
    assert read('manifest')['built'] == manifest['built']
    assert read('manifest')['promptsBuilt']
    assert any(row['code'] == 'P10-29.0' and row['review'] for row in read('prompts'))
