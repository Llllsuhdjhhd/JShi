"""Replay a private camera and dialogue fixture in a new isolated journal.

events.json contains ordered frame / words / question (audibly played) records with
id, at and ready (seconds). captions.jsonl contains independent single-frame observations
from the local camera model, never the original multi-image descriptions. The harness
replaces the clock, speech recognition, text provider and live scheduler. It exercises
the normal inbox, dialogue field settlement, picture matching and durable reopen.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'src'), str(Path(__file__).resolve().parents[1])]
from tools.replay_place_benchmark import local_model
from jshi.situation import place_learning, place_recall, place_segments, place_view_audit
from jshi.situation.environment import EnvironmentField, FieldInbox
from jshi.situation.field import PLACE
from jshi.situation.store import SituationStore


def replay(root, dest, text_model, visual_model, brief=None, all_views=False):
    events = json.loads((root / 'events.json').read_text())

    def records(path):
        data = [json.loads(line) for line in path.read_text().splitlines()]
        result = {str(r['id']): r for r in data}
        if len(data) != len(result) or any(r.get('error') for r in data):
            raise ValueError('Invalid or repeated observation')
        return result

    captions = records(root / 'captions.jsonl')
    quick = records(brief) if brief else {}
    pixels = {}
    for r in events:
        if r['type'] != 'frame':
            continue
        key = str(r['id'])
        photo = (root / f'{key}.jpg').resolve()
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', key) or photo.parent != root.resolve() or key in pixels:
            raise ValueError('Invalid frame')
        pixels[key] = photo.read_bytes()
        if r.get('sha256') and sha256(pixels[key]).hexdigest() != r['sha256']:
            raise ValueError('Image does not match fixture')
    if pixels.keys() != captions.keys() or brief and quick.keys() != {
            str(r['id']) for r in events if r['type'] == 'frame' and not r['slow']}:
        raise ValueError('Missing observations')
    path = dest / 'tour.sqlite3'
    if path.exists():
        raise ValueError('Output must be a fresh database')
    store = SituationStore(path)

    def log(**data):
        print(json.dumps(data, ensure_ascii=False), flush=True)

    def drain():
        for _ in range(80):
            with store._transaction() as db:
                job = place_learning.pending(db)
            if not job:
                return
            begin = monotonic()
            added = place_learning.process(store, *job, ask=visual_model.background_json)
            log(learn=job[1]['input_id'], added=added, origin=job[1]['origin'],
                ms=round(1000 * (monotonic() - begin), 1))
        raise ValueError("queue did not empty")

    def ask(prompt, **kwargs):
        begin = monotonic()
        result = (visual_model if kwargs.get('images') else text_model).background_json(prompt, **kwargs)
        log(request=kwargs['response_schema']['name'], answer=result, seconds=round(monotonic() - begin, 3))
        return result

    def settle():
        with store._transaction() as db:
            rows = [dict(r) for r in db.execute("""select * from field_inputs where source='交谈陈述'
                       and done=0 order by captured,id limit 8""")]
        if not rows:
            return False
        worker._settle('stone', rows)
        drain()
        with store._transaction() as db:
            for r in rows:
                done, decision = db.execute("""select done,json_extract(meta,'$.place_decision')
                            from field_inputs where id=?""", (r['id'],)).fetchone()
                if not done:
                    raise RuntimeError('A dialogue record did not settle')
                log(utterance=r['event'], decision=json.loads(decision) if decision else None)
        return True

    # Drive settlement explicitly, never spawn a live speech or memory service.
    worker = EnvironmentField(store, ask, None, original=lambda _, key: pixels.get(key))
    worker.close()

    def recognize(frame, session, at, meta, observation=None):
        begin = monotonic()
        result = place_recall.recognize(store, 'stone', dict(source='慢看', session=session, captured=at),
                                       meta, visual_model.background_json)
        log(frame=frame, session=session, result=result, seconds=round(monotonic() - begin, 3))
        if session == 'tour' and observation and result and result.get('recognized_unit'):
            with store._transaction(write=True) as db:
                place_segments.recognize(db, 'stone', observation, result['recognized_unit'])

    held = []
    deadline = None
    for r in sorted(events, key=lambda row: row['ready']):
        frame = str(r['id'])
        if deadline is not None and r['ready'] >= deadline:
            settle()
            deadline = None
        if r['type'] == 'frame':
            observation = quick.get(frame, captions[frame])
            part, text = observation.get('part', PLACE), observation['text'] or observation.get('observation')
            if not part or not text:
                log(skipped=frame)
                continue
            meta = dict(sample_frame=frame, evidence=[frame], capture_id='tour',
                        observation_frames=[frame], independent_view=observation.get('independent', True),
                        tracks=r.get('tracks', []))
            if part != PLACE:
                meta['原描述'] = text
            worker.submit('stone', 'tour', '慢看' if r['slow'] else '快看', frame, r['at'],
                          {part:text, **meta})
            if not r['slow']:
                if all_views:
                    held.append((frame, r['at'], meta))
                continue
            with store._transaction() as db:
                ident = db.execute("select input_id from field_place_observations where frame=?", (frame,)).fetchone()[0]
            recognize(frame, 'tour', r['at'], meta, ident)
            drain()
            held.append((frame, r['at'], meta))
        elif r['type']=='question':
            worker.record_dialogue_turn('stone','tour',frame,r['at'],reply_text=r['words'],playback_confirmed=True)
        else:
            worker.record_dialogue_turn('stone','tour',frame,r['at'],speaker_id='speaker' if r['identified'] else '',
                                        speaker_status=r['status'],speaker_label='参与者' if r['identified'] else '',
                                        user_text=r['words'])
            with store._transaction() as db:
                urgent = db.execute("select 1 from field_inputs where done=0 and urgent=1").fetchone()
            if urgent:
                settle()
                deadline = None
            elif deadline is None:
                deadline = r['ready']+10
    while settle():
        pass
    drain()
    store = SituationStore(path)
    with store._transaction() as db:
        gallery = {r['frame'] for r in place_view_audit.references(db, 'stone') if not r['reasons']}
        log(profiles=[dict(r) for r in db.execute("select id,name,category,parent,anchor from field_profiles")],
            gallery=sorted(gallery), statements=[dict(r) for r in db.execute("""select i.event, f.frame, s.other
              from field_place_statements s join field_inputs i on i.id=s.input_id
              left join field_place_observations f on f.input_id=s.target""")])
    # New session, new keys and no earlier ownership. Never use gallery pixels
    # as questions, including exact copies under different file names.
    excluded = {sha256(pixels[key]).digest() for key in gallery}
    worker = FieldInbox(store, original=lambda _, key: pixels.get(key))
    for frame, at, meta in sorted(held, key=lambda item: item[1]):
        if sha256(pixels[frame]).digest() in excluded:
            continue
        key = 'return:' + frame
        pixels[key] = pixels[frame]
        again = dict(capture_id='return', sample_frame=key, evidence=[key], observation_frames=[key],
                     independent_view=True, tracks=meta['tracks'])
        worker.submit('stone', 'return', '慢看', key, at + 600, {PLACE: captions[frame]['text'], **again})
        with store._transaction() as db:
            ident = db.execute('select input_id from field_place_observations where frame=?', (key,)).fetchone()[0]
        recognize(frame, 'return', at + 600, again, ident)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('fixture', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--brief', type=Path, help='Optional per-frame quick observation JSONL')
    p.add_argument('--all-views', action='store_true', help='Also probe unseen quick views on return')
    options = p.parse_args()
    os.umask(0o077)
    options.output.mkdir()
    models = []
    for port, name in [(18765, 'mlx-community/Qwen4-35B-A3B-4bit'), (18768, 'mlx-community/Qwen3-VL-4B-Instruct-4bit')]:
        os.environ['JSHI_MLX_ENDPOINT'] = f'http://127.0.0.1:{port}/v1'
        os.environ['JSHI_MLX_MODEL'] = name
        models.append(local_model(name, options.output))
    replay(options.fixture, options.output, *models, brief=options.brief, all_views=options.all_views)


if __name__ == '__main__':
    main()
