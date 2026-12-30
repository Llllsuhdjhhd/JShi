"""Paired, local-only slow speech replay. Prints numeric metrics, never transcript data.

Run with one or more paths to diagnostic run directories. --live opts in to
a preloaded loopback MLX server, macOS say and an isolated muted Chrome.
This measures text delivery and browser start for a fixed reference answer.
It does not re-run ASR/JEV or estimate the latency of a different provider.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from http.client import HTTPConnection
import json
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from jshi.core import SubjectState
from jshi.models import ModelRequest, ModelResponse
from jshi.skill.base import SkillModelPort
from jshi.skill.cognition import CognitionSkill
from jshi.voice.delivery import sentences
from jshi.voice.speech_stream import SentenceFeed, main_speech

MODEL = 'mlx-community/Qwen4-35B-A3B-4bit'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'


@dataclass(frozen=True)
class Case:
    key: str
    question: str
    reply: str
    upstream_ms: float
    historical_ms: float


def read_cases(directory, label):
    """Original non-streaming, one-speaker voice replies with no filler and actual browser receipts."""
    def rows(name):
        with (directory / (name + '.jsonl')).open() as src:
            return [json.loads(line) for line in src if line.strip()]

    latency = rows('voice_latency')
    calls = rows('model_calls')
    judgments = rows('voice_jev_diagnostics')
    for index, turn in enumerate(rows('voice_turn_diagnostics'), 1):
        if turn['response_mode'] != 'respond' or turn['input']['source'] != 'microphone':
            continue
        scene = turn['scene']
        if len(scene) != 1 or scene[0].get('overlap') or scene[0]['speaker']['status'] != 'recognized':
            continue
        played = next((r for r in latency if r['stage'] == 'browser_playback_started'
                       and r['reply_id'] == turn['turn_reply_id']), None)
        if not played or not played.get('browser_at_ms') or len(played['input_ids']) != 1:
            continue
        key = played['turn_key']
        started = next((r for r in latency if r['stage'] == 'main_started' and r.get('turn_key') == key
                        and r['input_id'] in played['input_ids']), None)
        if not started or not started.get('audio_end_received_at_ms'):
            continue
        decisions = [r for r in judgments if r['input_ids'] == played['input_ids']]
        if len(decisions) != 1 or decisions[0].get('front_choice') != 'main_silent':
            continue
        streaming = [r.get('stream') for r in calls if r.get('purpose') == 'subject_activity'
                     and r.get('voice_turn_key') == key]
        if streaming != [False]:
            continue
        answer = turn['delivery'].get('pending_text', '').strip()
        original = [i['text'] for i in turn['response']['response_plan']['items'] if i['channel'] == 'verbal']
        if not answer or original != [answer]:
            continue
        end = started['audio_end_received_at_ms']
        if end <= started['at_ms'] < played['browser_at_ms']:
            yield Case(f'{label}{index}', scene[0]['text'], answer,
                       round(started['at_ms'] - end, 1), round(played['browser_at_ms'] - end, 1))


class LocalCopy:
    """Restrict traffic to an already-running local model, no proxy or cloud fallback."""
    name = MODEL

    def __init__(self, port, case):
        self.port, self.case = port, case

    def _request(self, stream):
        answer = json.dumps({'mode': 'respond', 'reply': self.case.reply}, ensure_ascii=False)
        schema = {'type': 'object', 'additionalProperties': False,
                  'properties': {'mode': {'type': 'string', 'enum': ['respond']}, 'reply': {'type': 'string'}},
                  'required': ['mode', 'reply']}
        body = {'model': self.name, 'temperature': 0, 'max_tokens': 512,
                'response_format': {'type': 'json_schema', 'json_schema': {'name': 'replay', 'schema': schema}},
                'enable_thinking': False, 'stream': stream, 'messages': [
                    {'role': 'system', 'content': '逐字复制最后一行的 JSON，保持汉字与标点不变。仅返回 JSON。'},
                    {'role': 'user', 'content': '以下为对话。原问：' + self.case.question + '\n完整复制下行 JSON，不能改字：\n' + answer}]}
        with closing(HTTPConnection('127.0.0.1', self.port, timeout=45)) as client:
            client.request('POST', '/v1/chat/completions', json.dumps(body, ensure_ascii=False).encode(),
                           {'Content-Type': 'application/json'})
            with client.getresponse() as resp:
                if resp.status != 200:
                    raise RuntimeError(f'local HTTP {resp.status}')
                if not stream:
                    choice = json.load(resp)['choices'][0]
                    if choice['finish_reason'] != 'stop':
                        raise ValueError('unfinished completion')
                    yield choice['message']['content']
                    return
                for line in resp:
                    if not line.startswith(b'data:'):
                        continue
                    data = line[5:].strip()
                    if data == b'[DONE]':
                        return
                    choice = (json.loads(data).get('choices') or [{}])[0]
                    if choice.get('finish_reason') not in (None, 'stop'):
                        raise ValueError('unfinished stream')
                    if token := choice.get('delta', {}).get('content'):
                        yield token
                raise ValueError('missing end of stream')

    def generate(self, request):
        return ModelResponse(text=''.join(self._request(False)), model=self.name)

    def generate_stream(self, request):
        yield from self._request(True)


def deliver(model, case, streaming, loop, start, *, spellings=()):
    request = ModelRequest(purpose='subject_activity', input_text=case.question,
                           subject_state=SubjectState(subject_id='stone', identity_summary='', current_stance=''),
                           persona_schema={'type': 'object'})
    port = SkillModelPort(CognitionSkill(model), streaming=streaming)
    feed = SentenceFeed(loop)
    # The replay has no name or question store. Hold every question for
    # final validation, even if the original turn did not require that.
    def safe(text):
        return '?' not in text and '？' not in text and not text.lstrip().startswith(spellings)

    feed.guard = safe
    sent = []

    def publish(text):
        first = sentences(text)[0]
        if sent or first != sentences(case.reply)[0]:
            raise ValueError('first segment mismatch or duplicate')
        sent.append(first)
        start(first)

    try:
        with main_speech(feed):
            result = port.generate_stream(request, on_reply=publish)
        final = result.response_plan.verbal_text()
        if final != case.reply:
            raise ValueError('reference changed')
        feed.resolve(final)
        if feed.first and feed.text != final:
            raise ValueError('inconsistent delivery')
        if not sent:
            publish(final)
    finally:
        feed.resolve('')


def player_source():
    html = (ROOT / 'src/jshi/app/voice_ui.html').read_text()
    # Use the app's actual source.start and played/started acknowledgment, in a
    # blank tab. No microphone, avatar, network app or personal profile.
    functions = html[html.index('function ack(segment,phase)'):html.index('function pause()')]
    return """
    const outputContext = new AudioContext(), playbackBus = outputContext.createGain();
    playbackBus.gain.value = 0;
    playbackBus.connect(outputContext.destination);
    const nextHolds = new Set(), startedSegments = new Set(), playbackClocks = new Map();
    let queue=[], paused=false, source=null, playing=null, replyId=0, receipt=null;
    const $ = () => ({}), playbackReceipt = () => {}, send = msg => { receipt = msg; };
    """ + functions + """
    function benchPlay(b64) {
        if (outputContext.state !== 'running') throw Error('AudioContext is not running');
        if (source) {source.onended=null;source.stop();source.disconnect();}
        source=null;playing=null;startedSegments.clear();replyId++;receipt=null;
        const data = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
        const samples = Float32Array.from(new Int16Array(data.buffer), v => v / 32768);
        queue=[{samples,rate:24000,segment:0}];
        play();
        source.onended=null;
        return receipt?.phase === 'started';
    }
    outputContext.resume().then(() => true)
    """


@asynccontextmanager
async def browser(temp):
    import aiohttp
    profile = temp / 'profile'
    proc = await asyncio.create_subprocess_exec(
        CHROME, '--headless', '--mute-audio', '--no-first-run', '--disable-extensions',
        '--disable-background-networking', '--disable-sync', '--autoplay-policy=no-user-gesture-required',
        '--remote-debugging-port=0', f'--user-data-dir={profile}', 'about:blank',
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f'isolated Chrome pid {proc.pid}', file=sys.stderr, flush=True)
    try:
        async with asyncio.timeout(15):
            while not (profile / 'DevToolsActivePort').exists():
                if proc.returncode is not None:
                    raise RuntimeError('headless Chrome exited')
                await asyncio.sleep(.05)
        port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
        print(f'Chrome loopback {port}', file=sys.stderr, flush=True)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            url = f'http://127.0.0.1:{port}'
            async with http.get(url + '/json/list', allow_redirects=False) as res:
                tab = next(t for t in await res.json() if t['type'] == 'page')
            async with http.ws_connect(url + '/devtools/page/' + tab['id']) as socket:
                async def evaluate(js):
                    await socket.send_json({'id': 1, 'method': 'Runtime.evaluate',
                                            'params': {'expression': js, 'awaitPromise': True, 'returnByValue': True}})
                    async with asyncio.timeout(10):
                        while True:
                            msg = await socket.receive_json()
                            if msg.get('id') == 1:
                                if msg.get('result', {}).get('result', {}).get('value') is not True:
                                    raise RuntimeError('browser did not acknowledge start')
                                return
                try:
                    await evaluate(player_source())
                    yield evaluate
                finally:
                    if not socket.closed:
                        await socket.send_json({'id': 2, 'method': 'Browser.close'})
    finally:
        try:
            await asyncio.wait_for(proc.wait(), 4)
        except asyncio.TimeoutError:
            proc.terminate()
            await proc.wait()


def synthesize(path, text):
    subprocess.run(['/usr/bin/say', '-v', 'Tingting', '-o', str(path), '--data-format=LEI16@24000'],
                   input=text.encode(), timeout=12, check=True, stderr=subprocess.DEVNULL)
    with wave.open(str(path)) as f:
        if (f.getframerate(), f.getnchannels(), f.getsampwidth()) != (24000, 1, 2):
            raise ValueError('unexpected PCM format')
        pcm = f.readframes(f.getnframes())
        if not any(pcm):
            raise ValueError('no synthesized audio')
    return base64.b64encode(pcm).decode()


async def trial(case, port, streaming, evaluate, temp):
    loop = asyncio.get_running_loop()
    first = loop.create_future()
    t0 = perf_counter()

    def run():
        def start(text):
            loop.call_soon_threadsafe(first.set_result, text)
        try:
            deliver(LocalCopy(port, case), case, streaming, loop, start)
        finally:
            loop.call_soon_threadsafe(lambda: None if first.done() else first.set_result(None))
        return perf_counter()

    task = asyncio.create_task(asyncio.to_thread(run))
    try:
        sentence = await first
        ready = perf_counter()
        if sentence:
            data = await asyncio.to_thread(synthesize, temp / 'first.wav', sentence)
            await evaluate(f'benchPlay("{data}")')
            ack = perf_counter()
    finally:
        done = await task
    return {'ready_ms': round((ready - t0)*1000, 1), 'model_ms': round((done - t0)*1000, 1),
            'browser_ms': round((ack - t0)*1000, 1), 'replay_ms': round(case.upstream_ms + (ack - t0)*1000, 1)}


def paired_metrics(results):
    pairs = [r for r in results if 'error' not in r['stream'] and 'error' not in r['full']]
    stats = {'pairs': len(pairs), 'excluded': len(results) - len(pairs)}
    if pairs:
        for mode in ['full', 'stream']:
            stats[mode + '_median_ms'] = round(statistics.median(r[mode]['replay_ms'] for r in pairs), 1)
        saved = [r['full']['replay_ms'] - r['stream']['replay_ms'] for r in pairs]
        stats.update(median_saved_ms=round(statistics.median(saved), 1),
                     mean_saved_ms=round(statistics.mean(saved), 1), faster=sum(d > 0 for d in saved))
    return stats


async def compare(cases, port, reverse):
    with closing(HTTPConnection('127.0.0.1', port, timeout=8)) as client:
        client.request('GET', '/v1/models')
        with client.getresponse() as response:
            if not any(m['id'] == MODEL and m.get('loaded') for m in json.load(response)['data']):
                raise RuntimeError('expected preloaded local model')
    results = []
    with tempfile.TemporaryDirectory() as name:
        temp = Path(name)
        async with browser(temp) as evaluate:
            for mode in (False, True):
                await trial(Case('warm', '你好。', '你好。很高兴见到你。', 0, 0), port, mode, evaluate, temp)
            random.Random(73).shuffle(cases)
            for i, case in enumerate(cases):
                row = {'id': case.key, 'chars': len(case.reply), 'segments': len(sentences(case.reply)),
                       'historical_ms': case.historical_ms, 'upstream_ms': case.upstream_ms}
                order = ['full', 'stream'] if i % 2 == int(reverse) else ['stream', 'full']
                for mode in order:
                    try:
                        row[mode] = await trial(case, port, mode == 'stream', evaluate, temp)
                    except Exception as exc:
                        row[mode] = {'error': type(exc).__name__}
                results.append(row)
                print(json.dumps(row), flush=True)
    print(json.dumps(paired_metrics(results)))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('directories', nargs='+', type=Path)
    p.add_argument('--live', action='store_true')
    p.add_argument('--reverse', action='store_true', help='swap A/B order on every case for a second run')
    p.add_argument('--port', type=int, default=18765)
    args = p.parse_args()
    cases = [case for i, root in enumerate(args.directories, 1) for case in read_cases(root, f's{i}-')]
    print(json.dumps({'cases': [c.key for c in cases], 'model': MODEL, 'reverse': args.reverse}), flush=True)
    if args.live and cases:
        asyncio.run(compare(cases, args.port, args.reverse))


if __name__ == '__main__':
    main()
