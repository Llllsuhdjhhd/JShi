"""Resolve a direct anonymous face match to a distinct, dated reference."""
from contextlib import closing, nullcontext
from datetime import datetime
import sqlite3


def prior_reference(refs, vision_path, subject, face, matches, *, capture, observed, image_hash):
    if not capture or not observed or not matches:
        return ''
    samples = refs.execute("""select s.hash,s.frame,s.observed,h.capture_id,o.description from samples s
        left join sample_captures h on h.subject=s.subject and h.frame=s.frame
        left join sample_observations o on o.subject=s.subject and o.frame=s.frame
        where s.subject=? and s.face=?""", (subject, face)).fetchall()
    if any(digest == image_hash for digest, *_ in samples):
        return ''  # Re-presenting the same crop is not another independently seen face.
    samples = [row for row in samples if row[0] in matches and row[1] and row[2]
               and 0 < row[2] < observed and row[3] != capture]
    if not samples:
        return ''
    samples.sort(key=lambda row: matches.get(row[0], -1), reverse=True)
    archive = (closing(sqlite3.connect(vision_path.resolve().as_uri() + '?mode=ro', uri=True))
               if any(not row[3] for row in samples) and vision_path.is_file() else nullcontext(None))
    with archive as vision:
        for digest, frame, at, prior_capture, caption in samples:
            if not prior_capture and vision is not None:
                row = vision.execute('select capture_id,source from frames where subject=? and id=? and captured=?',
                                     (subject, frame, at)).fetchone()
                if row:
                    if row[1] == 'photo':
                        continue
                    prior_capture = row[0]
            if prior_capture == capture:
                continue
            stamp = datetime.fromtimestamp(at).astimezone().isoformat(sep=' ', timespec='minutes')
            if prior_capture:
                note = f'本地直接比对吻合另一次采集在{stamp}留下的匿名面孔参考照。'
            elif vision is not None and vision.execute("""select 1 from frames where subject=? and captured>? and captured<?
                    and capture_id not in ('',?) and source!='photo' limit 1""", (subject, at, observed, capture)).fetchone():
                # Old enrollment kept the crop after its scene was evicted. An intervening
                # capture establishes prior history, not the circumstances of the old photo.
                note = f'本地直接比对吻合{stamp}保存的匿名参考照。原采集来源未保留，当时是否有过交谈未知。'
            else:
                continue
            if caption:
                note += '旧图的画面记录：' + str(caption)[:140]
            return note
    return ''
