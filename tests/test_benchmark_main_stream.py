"""Offline tests for matched slow-speech replay. No service or microphone needed."""
import asyncio
import json

import pytest

from tools import benchmark_main_stream as bench


@pytest.mark.parametrize('reply, early', [
    ('温度是3.5度。再说一句。', True),
    ('他说“等等。”然后走了。', True),
    ('他是谁？我不确定。', False),
    ('小王，早上好。', False),
])
@pytest.mark.parametrize('streaming', [True, False])
def test_both_paths_produce_same_first_segment(reply, early, streaming):
    case = bench.Case('a', '问题', reply, 500, 2000)
    raw = json.dumps({'mode': 'respond', 'reply': reply}, ensure_ascii=False)
    emitted = []

    class Model:
        name = 'replay'

        def generate(self, req):
            assert not streaming
            return bench.ModelResponse(text=raw, model=self.name)

        def generate_stream(self, req):
            assert streaming
            yield from raw[:-2]
            assert bool(emitted) == early
            yield raw[-2:]

    async def check():
        bench.deliver(Model(), case, streaming, asyncio.get_running_loop(), emitted.append, spellings=('小王',))
        assert emitted == [bench.sentences(reply)[0]]

    asyncio.run(check())


def test_bad_pairs_cannot_change_paired_median():
    stats = bench.paired_metrics([
        {'full': {'replay_ms': 200}, 'stream': {'replay_ms': 100}},
        {'full': {'replay_ms': 100}, 'stream': {'replay_ms': 120}},
        {'full': {'replay_ms': 9000}, 'stream': {'error': 'ValueError'}},
    ])
    assert stats['pairs'] == 2 and stats['excluded'] == 1
    assert stats['median_saved_ms'] == 40 and stats['faster'] == 1


def test_historical_screen_excludes_ack_streamed_retried_or_missing_receipts(tmp_path):
    def write(name, *rows):
        (tmp_path / (name + '.jsonl')).write_text(''.join(json.dumps(r) + '\n' for r in rows))

    start = dict(stage='main_started', turn_key=[1, 1], input_id='a',
                 at_ms=1200, audio_end_received_at_ms=1000)
    played = dict(stage='browser_playback_started', turn_key=[1, 1], input_ids=['a'],
                  reply_id='b', browser_at_ms=3650)
    call = dict(purpose='subject_activity', voice_turn_key=[1, 1], stream=False)
    write('voice_latency', start, played)
    write('model_calls', call)
    write('voice_jev_diagnostics', dict(front_choice='main_silent', input_ids=['a']))
    write('voice_turn_diagnostics', dict(response_mode='respond', input={'source': 'microphone'},
          scene=[dict(text='早上好', speaker=dict(status='recognized'))], turn_reply_id='b',
          delivery=dict(pending_text='你好。'), response={'response_plan': {
              'items': [dict(channel='verbal', text='你好。')]}}))
    assert list(bench.read_cases(tmp_path, 's-')) == [bench.Case('s-1', '早上好', '你好。', 200, 2650)]
    write('model_calls', dict(call, stream=True))
    assert not list(bench.read_cases(tmp_path, 's-'))
    write('model_calls', call, call)
    assert not list(bench.read_cases(tmp_path, 's-'))
    write('model_calls', call)
    write('voice_jev_diagnostics', dict(front_choice='main_l2_ack', input_ids=['a']))
    assert not list(bench.read_cases(tmp_path, 's-'))
    write('voice_jev_diagnostics', dict(front_choice='main_silent', input_ids=['a']))
    write('voice_latency', start)
    assert not list(bench.read_cases(tmp_path, 's-'))
