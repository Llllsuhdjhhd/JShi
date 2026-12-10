"""Keep the offline inspector aligned with the runtime's visual request variants."""

import json
from pathlib import Path
import subprocess
import sys

from jshi.situation.organizer import FIELD_TASK, field_contract
from jshi.vision.brief_model import FIELD_COMPARISON, FIVE_FRAME_TASK, OBSERVATION
from jshi.vision.fixed_room import ROOM_REVIEW_TASK
from jshi.vision.look_result import LOOK_FORMAT, look_schema
from jshi.vision.model import SLOW_TASK, observation_format, slow_observation_format

INSPECTOR = Path(__file__).resolve().parents[1] / 'tools/debug_inspector'


def test_visual_requests_and_archive_conditions(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(INSPECTOR))
    from build import collect_prompts, prompt_usage_states

    rows = {row['code']: row for row in collect_prompts(0)[0]}
    for code, row in rows.items():
        if code.startswith(('P40-', 'P70-', 'P75-')) or code in ('P80-30.0', 'P80-40.0'):
            continue
        assert all(row['review'][key].strip() for key in ('purpose', 'basis', 'advice')), code
        assert row['current'] or row['status'] == '已退役', code

    variants = rows['P10-22.0']['current']
    assert len(variants) == 7
    five = variants[0]['parts']
    assert FIVE_FRAME_TASK in five[0]['text']
    assert json.loads(five[1]['text']) == look_schema(5)
    for variant, image_count in zip(variants[1:4], [1, 2, 1]):
        assert json.loads(variant['parts'][1]['text']) == look_schema(image_count)
    for group in (variants[1:4], variants[4:]):
        for variant, task in zip(group, (OBSERVATION, FIELD_COMPARISON, FIELD_COMPARISON)):
            assert task in variant['parts'][0]['text']
    assert all(LOOK_FORMAT in v['parts'][0]['text'] for v in variants[1:4])
    assert not set(rows).intersection({'P10-21.0','P10-23.0','P10-24.0'})
    slow, = rows['P10-20.0']['current']
    assert SLOW_TASK in slow['parts'][0]['text']
    assert '逐图' in slow['parts'][1]['text'] and '最早四张' in slow['condition']
    assert json.loads(slow['parts'][2]['text']) == slow_observation_format(12)
    manual, = rows['P10-15.0']['current']
    assert '图片1是当前帧，图片2是较早帧' in manual['parts'][0]['text']
    assert json.loads(manual['parts'][1]['text']) == observation_format()
    room, schema = rows['P10-28.0']['current'][0]['parts']
    assert ROOM_REVIEW_TASK in room['text']
    sequence = json.loads(schema['text'])['schema']['properties']['逐图']
    assert sequence['minItems'] == sequence['maxItems'] == 2
    field, schema = rows['P10-29.0']['current'][0]['parts']
    assert FIELD_TASK in field['text']
    assert json.loads(schema['text']) == field_contract(
        ['E1', 'E2'], ['F1'], ['Q1'], room_refs=['E1'], appearance_only=False)
    (tmp_path / 'model_settings.local.json').write_text('{"jev_mode": "legacy"}')
    states = prompt_usage_states([tmp_path])
    assert states['P10-70.0']['archived'] and not states['P10-75.0']['archived']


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
