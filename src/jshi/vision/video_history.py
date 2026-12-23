"""A bounded window of original, independently decodable camera recordings."""
from __future__ import annotations

import base64
import math
from dataclasses import dataclass
from io import BytesIO
from threading import Lock
from time import time

from jshi.capabilities import video_review_capability


@dataclass(frozen=True)
class VideoClip:
    source: tuple  # subject, capture, lens, recording run
    start: float
    end: float
    format: str
    data: bytes

    def picture(self, target):
        import av

        best = None
        with av.open(BytesIO(self.data), format=self.format, options={'protocol_whitelist': 'pipe'}) as container:
            if len(container.streams) != 1 or len(container.streams.video) != 1:
                raise ValueError('片段缺少单独的视频轨')
            stream = container.streams.video[0]
            if not 0 < stream.width * stream.height <= 12_000_000:
                raise ValueError('片段画面尺寸不可用')
            origin = None
            for index, frame in enumerate(container.decode(stream)):
                if index > 360 or frame.time is None:
                    break
                if origin is None:
                    origin = frame.time
                at = self.start + frame.time - origin
                if at > self.end + .05:
                    break
                if best is None or abs(target-at) < abs(target-best[0]):
                    best = at, frame
                if at >= target:
                    break
            if best is None or abs(best[0]-target) > .25:
                raise ValueError('所选时刻没有邻近视频帧')
            output = BytesIO()
            best[1].to_image().convert('RGB').save(output, 'JPEG', quality=88)
            return best[0], output.getvalue()


@dataclass(frozen=True)
class VideoWindow:
    anchor: float
    since: float
    clips: tuple[VideoClip, ...]

    def uniform_history(self, capacity):
        """Allocate slots along recorded time only. Reserve the last slot for the live JPEG."""
        intervals = []
        for clip in self.clips:
            lo, hi = max(self.since, clip.start), min(self.anchor, clip.end)
            if hi <= lo:
                continue
            if intervals and lo <= intervals[-1][1]:
                intervals[-1] = (intervals[-1][0], max(intervals[-1][1], hi))
            else:
                intervals.append((lo, hi))
        if not intervals:
            return
        duration = sum(hi-lo for lo, hi in intervals)
        divisions = capacity-1 if intervals[-1][1] == self.anchor else capacity-2
        seen = set()
        for index in range(capacity-1):
            offset = duration * index / divisions
            for lo, hi in intervals:
                if offset <= hi-lo or hi == intervals[-1][1]:
                    target = min(hi, lo+offset)
                    break
                offset -= hi-lo
            for clip in reversed(self.clips):
                if clip.start <= target <= clip.end:
                    try:
                        stamp, image = clip.picture(target)
                    except (ValueError, OSError, EOFError, ImportError, OverflowError):
                        continue
                    if self.since <= stamp < self.anchor and stamp not in seen:
                        seen.add(stamp)
                        yield stamp, image
                    break

    def hint(self):
        ranges = []
        for clip in self.clips:
            left, right = max(self.since, clip.start), min(self.anchor, clip.end)
            if ranges and left <= ranges[-1][1] + .001:
                ranges[-1] = (ranges[-1][0], max(right, ranges[-1][1]))
            else:
                ranges.append((left, right))
        coverage = '、'.join(f'{self.anchor-end:.2f}至{self.anchor-start:.2f}秒' for start, end in ranges)
        return {'kind':'media_status', 'video_hint': True, 'text':
                f'本轮镜头在锚帧之前留有原视频，实际可选范围（距锚帧）：{coverage}。'
                '动作细节重要时，可单独给一个 embodied 动作“回看近期视频 秒数 [第二个秒数]”，'
                '按指定时刻取一或两帧后再回答。'}

    def feedback(self, command, parts, budget, *, describe=None, pictures=None):
        from .main_media import map_picture

        # A review replaces the old media attachments for this follow-up request.
        result = [p for p in parts if p.get('kind') not in ('image', 'media_status')]
        args = command.split()[1:]
        if not 1 <= len(args) <= 2:
            args = []
        seen = set()
        for arg in args:
            try:
                seconds = float(arg)
                target = self.anchor - seconds
                if not math.isfinite(seconds) or not self.since <= target <= self.anchor:
                    continue
                clip = next((c for c in reversed(self.clips) if c.start <= target <= c.end), None)
                if not clip:
                    continue
                at, data = clip.picture(target)
                if at > self.anchor or at < self.since or at in seen or len(data) > budget:
                    continue
                seen.add(at)
                budget -= len(data)
                label = f'本轮原视频取帧 · 距锚帧前 {self.anchor-at:.2f} 秒'
                if describe is None:
                    ref = f'M{len(seen)}'
                    map_picture(pictures, ref, 'video_frame', captured=at)
                    result.append({'kind':'image', 'role':'video_detail', 'label':label, 'reference':ref,
                                   'image_url':'data:image/jpeg;base64,' + base64.b64encode(data).decode()})
                else:
                    try:
                        text = describe(data)
                    except Exception:
                        text = ''
                    result.append({'kind':'media_status','video_description':True,
                                   'text':label + '，视觉模块描述：' + (text[:1200] if text else '未取得描述')})
            except (ValueError, OSError, EOFError, ImportError, OverflowError):
                continue
        times = '、'.join(f'{self.anchor-at:.2f}' for at in sorted(seen))
        result.append({'kind':'media_status','video_report':True, 'text':f'本次从原视频实际取得 {len(seen)} 帧'
                       + (f'（距锚帧前 {times} 秒）' if seen else '') + '。请按已取得的材料回应。'})
        return tuple(result)


class RecentVideo:
    def __init__(self, config):
        self.capability = video_review_capability(config)
        self.clips = []
        self.pruned_at = 0.0
        self.lock = Lock()

    def prune(self, now=None):
        from .slow_views import WINDOW
        now = time() if now is None else now
        cutoff = now - max(WINDOW, self.capability['window_seconds'])
        with self.lock:
            self.pruned_at = now
            self.clips = [c for c in self.clips if c.end >= cutoff]

    def clear(self, subject):
        with self.lock:
            self.clips = [c for c in self.clips if c.source[0] != subject]

    def add(self, clip):
        now = time()
        from .slow_views import WINDOW
        window = max(WINDOW, self.capability['window_seconds']) if self.capability['supported'] else 0
        if (not window or not now-window <= clip.end <= now+1 or not 0 < clip.end-clip.start <= 4
                or not 0 < len(clip.data) <= 4*1024*1024):
            raise ValueError('视频片段过期或大小、时长无效')
        with self.lock:
            clips = [c for c in self.clips if c.end >= now-window
                     and (c.source, c.start) != (clip.source, clip.start)]
            clips.append(clip)
            clips.sort(key=lambda c: c.start)
            size = sum(len(c.data) for c in clips)
            while size > 32*1024*1024 or len(clips) > 128:
                size -= len(clips.pop(0).data)
            self.clips = clips

    def freeze(self, source, anchor, *, slow=False):
        from .slow_views import WINDOW
        now = time()
        since = anchor-WINDOW if slow else max(now, anchor, self.pruned_at) - self.capability['window_seconds']
        with self.lock:
            clips = tuple(c for c in self.clips if c.source == source and c.start <= anchor and c.end >= since)
        if clips and since <= anchor <= now+1:
            return VideoWindow(anchor, since, clips)
