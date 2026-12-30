"""Let foreground voice and camera work finish before local scene maintenance."""
import asyncio
from time import monotonic


# Bound only the wait before normal model admission. New ACKs cannot restart it.
MAX_WRITE_DELAY_S = 15.0
VISION_QUIET_S = 2.5
POLL_S = .15


def local_writer(process):
    writer = getattr(process, 'write_zone', None)
    model = getattr(getattr(writer, '_skill', None), '_model', writer)
    chain = getattr(model, 'chain', ())
    selected = chain[0] if chain else model
    return (getattr(selected, 'service', None) or {}).get('protocol') == 'mlx'


def _visual_busy(vision):
    if not vision or getattr(vision, 'closed', False):
        return False
    brief = getattr(vision, 'brief_worker', None)
    last = getattr(brief, 'last_arrival', 0)
    if last and monotonic() - last < VISION_QUIET_S:
        return True
    # The camera may be connected for hours. Only actual work and the short
    # gaps between observations should count, not a stale frame or capture ID.
    return any(future is not None and not future.done() for future in (
        getattr(brief, 'future', None), getattr(vision, 'online_future', None),
        getattr(vision, 'action_future', None)))


def _foreground_busy(c, *, playback=True):
    return (c.pending_voice or c.speech_active() or monotonic() < c._autonomous_asr_until
            or not c.input_idle.is_set() or c.turn_busy or c.active_turn is not None
            or not c.turn_queue.empty() or not c.queue.empty()
            or c.judging or bool(c.judge_pending)
            or (playback and c.delivery.snapshot().get('state') in {'playing', 'paused', 'queued'})
            or _visual_busy(getattr(c.process, 'vision', None)))


def reflection_busy(c):
    # This callback also runs on the reflection thread, including immediately
    # before admitting its model request. Do not block on a scene or GPU lock.
    return (c.closed or c._scene_write_active or not c.write_queue.empty()
            or c._pending_played_write is not None or _foreground_busy(c))


async def coalesce_local_writes(c, job):
    """Queue entries only wake a flush of the same durable per-subject journal."""
    if c.closed or not local_writer(c.process):
        return job
    deadline = monotonic() + MAX_WRITE_DELAY_S
    kind = None
    while not c.closed and (remaining := deadline - monotonic()) > 0:
        while not c.write_queue.empty():
            # The first wakeup remains unfinished until the flush returns.
            job = c.write_queue.get_nowait()
            c.write_queue.task_done()
            kind = None
        if kind is None:
            kind = await asyncio.to_thread(c.process.pending_scene_kind, c.subject_id)
        # A receipt-only wakeup already waited for the playback batch timer.
        if kind == 'priority' or not _foreground_busy(c, playback=kind != 'receipts'):
            break
        await asyncio.sleep(min(POLL_S, remaining))
    return job
