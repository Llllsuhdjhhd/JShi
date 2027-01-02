"""Coalesced review opportunities, separate from durable task/delivery state."""
from dataclasses import dataclass, replace
from time import monotonic
import os

@dataclass(frozen=True)
class WakeSignal:
    source: str
    key: str
    description: str
    snapshot: str = ""
    expires: float = 0.
    first_snapshot: str = ""
    scene_scope: tuple = ()
    review_anchor: str = ""
    presence_change: bool = False
    urgent: bool = False
    route: str = ""
    opportunities: tuple = ()
    return_key: tuple = ()
    place_target: tuple = ()
    review_watch: tuple = ()  # active (id, revision) that prompted a look, not a delivery

class WakeQueue:
    def __init__(self, *, clock=monotonic, seconds=None, notify=None):
        self.clock = clock
        self.notify = notify
        self.seconds = max(1., float(seconds if seconds is not None else os.getenv("JSHI_IDLE_SECONDS", "180")))
        self.enabled = os.getenv("JSHI_IDLE_DISABLE", "").lower() not in {"true", "1", "yes", "on"}
        self.last_review = clock()
        self.next_allowed = self.last_review
        self.next_event_allowed = self.last_review
        self.next_contact_allowed = self.last_review
        self.pending = {}
        self.audience = None
        self.audience_at = 0.
        self.last_fingerprints = {}
        self.recent_contacts = {}
        self.last_spoken_return = ()
        self.quiet_rounds = 0
        self._aborted_contact_snapshot = None

    @property
    def interval(self):
        return min(self.seconds * 2 ** max(0, self.quiet_rounds - 1), max(self.seconds, 1800.))

    def note_activity(self):
        """A human interaction or reviewed result makes an old timer obsolete."""
        self.last_review = self.clock()
        self.quiet_rounds = 0
        self.next_allowed = self.last_review + min(30., self.seconds)
        self.pending.pop('timer', None)
        pending = self.pending.get('visual_contact')
        if pending and pending.review_anchor:
            self.pending.pop('visual_contact')

    def offer(self, source, key, description, *, fingerprint=None, snapshot="", ttl=0., scene_scope=(), review_anchor="",
              presence_change=False, urgent=False, route="", opportunities=(), return_key=(), place_target=(), review_watch=()):
        # Evidence itself stays in shared scene; this is only a wakeup marker.
        now = self.clock()
        if return_key and return_key == self.last_spoken_return:
            return
        previous = self.pending.get(source)
        pending = previous and (not previous.expires or now < previous.expires)
        if (source == 'visual_contact' and pending and previous.urgent and previous.presence_change
                and not presence_change and previous.scene_scope == scene_scope):
            return
        if fingerprint is not None:
            if self.last_fingerprints.get(source) == fingerprint:
                return
            if source == 'visual_contact' and ttl > 0:
                self.recent_contacts = {frame: end for frame, end in self.recent_contacts.items() if end > now}
                if fingerprint in self.recent_contacts:
                    return
                self.recent_contacts[fingerprint] = now + ttl
            self.last_fingerprints[source] = fingerprint
        first_snapshot = snapshot
        if source == 'visual_contact' and scene_scope:
            if previous and previous.expires > now and previous.scene_scope == scene_scope and previous.description == description:
                first_snapshot = previous.first_snapshot
        self.pending[source] = WakeSignal(source, key, description, snapshot, now+ttl if ttl else 0.,
                                          first_snapshot, scene_scope, review_anchor, presence_change, urgent,
                                          route, opportunities, return_key, place_target, review_watch)
        if source != 'timer':
            self.quiet_rounds = 0
            self.pending.pop("timer", None)
            if source == 'visual_contact' and self.enabled and self.notify and (not pending or urgent):
                self.notify()

    def claim(self, *, allow_timer=True, only_contact=False):
        now = self.clock()
        if not self.enabled:
            return ()
        contact = self.pending.get('visual_contact')
        if contact and (now >= contact.expires or contact.route == 'speech_only'):
            self.pending.pop('visual_contact')
            contact = None
        # A measured change in who is visible may invalidate active work even
        # if another social cue was reviewed only moments ago. A newer snapshot
        # may also retry immediately after an earlier review aborted without speaking.
        newer_after_abort = bool(
            contact and self._aborted_contact_snapshot is not None
            and contact.snapshot and contact.snapshot != self._aborted_contact_snapshot
        )
        if contact and (now >= self.next_contact_allowed or contact.urgent
                        or newer_after_abort
                        or only_contact and contact.presence_change):
            self.pending.pop('visual_contact')
            self.pending.pop('perception', None)
            self.next_contact_allowed = now + 12
            return (contact,)
        if only_contact:
            return ()
        events = tuple(signal for signal in self.pending.values() if signal.source not in ('timer','visual_contact'))
        if events:
            if now < self.next_event_allowed:
                return ()
            self.pending.pop('timer', None)
            batch = events
        else:
            if contact or not allow_timer or now < self.next_allowed:
                return ()
            if now - self.last_review >= self.interval:
                self.offer("timer", "timer", f"距上次交谈或审视约{int(now-self.last_review)}秒；本轮没有新增人物发言。")
            batch = tuple(v for k,v in self.pending.items() if k != 'visual_contact')
        for signal in batch:
            self.pending.pop(signal.source, None)
        return batch

    def pending_contact(self):
        signal = self.pending.get('visual_contact')
        return signal if signal and not signal.review_anchor and self.clock() < signal.expires else None

    def return_started(self, key):
        """A later face can replace an unspoken detection, never a heard greeting."""
        if not key:
            return
        self.last_spoken_return = key
        pending = self.pending_contact()
        if pending and pending.return_key == key:
            self.cover_contact(pending)

    def cover_contact(self, signal):
        if signal is not None and self.pending_contact() is signal:
            del self.pending['visual_contact']
            return True
        return False

    def finish(self, batch, *, success, quiet=False, stale_contact=False):
        now = self.clock()
        self.next_allowed = now + min(30., self.seconds)
        self.next_event_allowed = self.next_allowed
        if success:
            self.last_review = now
            if any(signal.source == 'visual_contact' for signal in batch):
                self._aborted_contact_snapshot = None
            unchanged = all(x.source == 'timer' for x in batch) and not self.pending
            self.quiet_rounds = min(self.quiet_rounds + 1, 16) if quiet and unchanged else 0
        else:
            for signal in batch:
                if signal.source == 'visual_contact':
                    # Keep the cooldown for the same failed frame (avoid tight
                    # retry loops), but allow a newer snapshot to re-evaluate immediately.
                    self._aborted_contact_snapshot = signal.snapshot or ''
                    self.next_contact_allowed = now + 12
                    # A retry that cannot run before expiry must not occupy
                    # the only slot for newer evidence.
                    if stale_contact or signal.expires <= self.next_contact_allowed:
                        continue
                    # Urgency authorizes the first look, not an unlimited
                    # bypass of the cooldown on retries of this same signal.
                    signal = replace(signal, urgent=False, presence_change=False)
                if signal.source == 'timer' and now - self.last_review < self.interval:
                    continue  # A newer human turn/result has already reset this timer.
                self.pending.setdefault(signal.source, signal)


def review_reason(signals, *, conversation_active):
    if any(signal.source != 'timer' for signal in signals):
        reason = '交谈间隙，现场观察有了更新。' if conversation_active else '现场观察有了更新。'
    else:
        reason = '空闲定时审视。'
    return '\n'.join([reason, *(signal.description for signal in signals)])


def tool_mode(conversation_active):
    return "conversation" if conversation_active else "initiative"
