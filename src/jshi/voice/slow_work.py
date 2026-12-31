"""Session-local ownership of slow answers and the input versions that reviewed them."""
from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic

STALE_HOLD_SECONDS = 25.0


def _preview(text, limit, *, tail=False):
    if len(text) <= limit:
        return text
    return '（前文省略）' + text[-limit:] if tail else text[:limit] + '（后文省略）'


@dataclass
class WorkHistory:
    # Shared by all versions of one W. Later ASR corrections and cumulative player
    # snapshots replace the row belonging to that source or expression.
    additions: dict = field(default_factory=dict)
    origins: dict = field(default_factory=dict)
    original_recipient: str = ''
    confirmed_owner: str = ''
    playback: dict = field(default_factory=dict)
    answered_waiters: tuple = ()


@dataclass
class PlayedExpression:
    text: str
    partial: str
    acknowledgment: bool
    audience: tuple = ()


@dataclass(frozen=True)
class QuickCoverage:
    claim_id: str
    sources: tuple
    scope: str
    remaining: str
    review: int


@dataclass
class WaiterReview:
    work: SlowAnswer
    iid: str
    revision: int
    label: str
    text: str
    owner: str
    utterance: object
    receipts: tuple
    status: str = 'ready'


@dataclass
class SlowAnswer:
    ref: str
    version: int
    key: tuple
    question: str
    recipient: str
    owner: str
    source_ids: tuple
    field_version: int | None
    disposition: str = 'keep'
    phase: str = '慢思考进行中'
    reason: str = ''
    hold_reasons: dict = field(default_factory=dict)
    last_decision: str = 'keep'
    history: WorkHistory = field(default_factory=WorkHistory)
    acknowledgment: str = ''
    played: str = ''
    partial: str = ''
    revised_by: tuple = ()
    revision_reason: str = ''
    revision_review: int = 0
    revision_paused: bool = False
    last_review: int = 0
    pending: dict = field(default_factory=dict)
    closed: bool = False
    created_at: float = field(default_factory=monotonic)
    held_since: float | None = None
    calculation_done: bool = False
    output_done: bool = False
    delivered: bool = False
    delivered_to: frozenset | None = None
    delivery_review: int = 0
    delivery_evidence: tuple = ()
    last_receipt_key: object = None
    resume_after_review: bool = False
    failed: bool = False
    waiters: dict = field(default_factory=dict)
    waiter_sources: dict = field(default_factory=dict)
    audience_revision: bool = False
    unknown_followups: dict = field(default_factory=dict)
    deferred_waiters: set = field(default_factory=set)
    remaining: str = ''
    after_delivery_remaining: str = ''
    needs_coverage_review: bool = False
    coverage: QuickCoverage | None = None
    candidate_reply: str = ''
    origin_source: str = ''

    @property
    def corrections(self):
        return tuple(self.history.additions.values())

    @property
    def reply_waiters(self):
        # A shared unidentified-voice ID cannot establish that a *different*
        # person is owed another announcement. Keep the question for review.
        return tuple(iid for iid in self.waiters if iid not in self.deferred_waiters)

    def track_unassigned(self, source):
        if (not source.overlap and source.speaker.status == 'unknown'
                and source.speaker.method == 'unassigned_audio' and source.speaker.object_id != self.owner):
            self.unknown_followups[source.input_id] = source

    def defer_unknown_followups(self, recipients, receipt_key, sources):
        # An unassigned microphone track is not evidence of another listener.
        # Defer only on this version's actual, complete, single-owner receipt.
        receipt = self.history.playback.get(receipt_key)
        if (not self.owner or self.owner != self.history.confirmed_owner
                or recipients != {self.owner} or not receipt or not receipt.text
                or receipt.acknowledgment or receipt.partial):
            return
        for iid in sources:
            source = self.unknown_followups.get(iid)
            if source and iid not in self.pending and self.waiter_sources.get(iid) == source:
                self.deferred_waiters.add(iid)

    @property
    def answered_waiters(self):
        return self.history.answered_waiters

    def note_playback(self, expression, played, partial='', *, acknowledgment=False, audience=None):
        if played or partial:
            previous = self.history.playback.get(expression)
            if previous and not previous.acknowledgment:
                # The same player receipt can also be associated with a later
                # main turn as its waiting acknowledgment. Keep the answered work.
                acknowledgment = False
            # The final ownership callback may have only the text receipt. Keep the
            # segment targets already obtained from that same player's acknowledgments.
            segments = tuple((text, tuple(labels)) for text, labels in (audience or ()))
            if audience is None and previous and previous.audience and played.startswith(previous.text):
                segments = previous.audience
                if suffix := played[len(previous.text):]:
                    segments = (*segments, (suffix, ()))
            self.history.playback[expression] = PlayedExpression(played, partial, acknowledgment, segments)
            spoken, uncertain, acks = self._playback_text()
            self.played = _preview(spoken, 240, tail=True)
            self.partial = _preview(uncertain, 160, tail=True)
            self.acknowledgment = _preview(acks, 120, tail=True)

    def _playback_text(self):
        receipts = self.history.playback.values()
        return ('\n'.join(row.text for row in receipts if row.text and not row.acknowledgment),
                ' / '.join(row.partial for row in receipts if row.partial),
                ' / '.join(row.text for row in receipts if row.acknowledgment and row.text))

    def delivered_expressions(self, *, full=False):
        """References are stable within this W across versions, including unfinished playback."""
        records = []
        for n, receipt in enumerate(self.history.playback.values(), 1):
            if not receipt.text:
                continue
            segments = receipt.audience or ((receipt.text, ()),)
            shown = segments if full else segments[-4:]
            record = {'编号':f'{self.ref}.D{n}', '用途':'接话' if receipt.acknowledgment else '作答',
                      '已播片段':[{'原话':text if full else _preview(text,120), '受话人':list(labels)}
                                for text, labels in shown]}
            if len(shown) < len(segments):
                record['较早已播片段省略数'] = len(segments)-len(shown)
            records.append(record)
        return records

    def note_candidate(self, items):
        spoken = ' '.join(item.text.strip() for item in items
                          if getattr(item, 'channel', '') == 'verbal' and item.text).strip()
        if spoken:
            self.candidate_reply = spoken[:160]

    def card(self, *, full=False, followups=None):
        row = {'版本':self.version, '为谁处理':self.recipient,
               '问题和条件':self.question if full else _preview(self.question, 400),
               '进度':self.phase, '上次处置':self.last_decision}
        if self.candidate_reply and not self.delivered:
            row['待播候选答语'] = self.candidate_reply if full else _preview(self.candidate_reply, 120)
        if self.history.original_recipient and self.history.original_recipient != self.recipient:
            row['原委托人'] = self.history.original_recipient
        if self.field_version is not None:
            row['入口环境场版本'] = self.field_version
        if followups:
            row['后续交代'] = followups
        elif self.corrections:
            changes = list(self.corrections)
            row['补充或更正'] = changes if full else (
                ([f'（较早的{len(changes)-4}条省略）'] if len(changes) > 4 else [])
                + [_preview(text,180) for text in changes[-4:]])
        if self.revision_reason and self.reason != self.revision_reason:
            row['最近修订的依据'] = self.revision_reason if full else _preview(self.revision_reason,180)
        hold_reasons = list(dict.fromkeys(self.hold_reasons.values()))
        if hold_reasons:
            if not full and len(hold_reasons) > 4:
                hold_reasons = [hold_reasons[0], f'（中间{len(hold_reasons)-3}条暂放依据省略）', *hold_reasons[-2:]]
            reasons = hold_reasons if full else [_preview(reason,180) for reason in hold_reasons]
            row['处置依据或接回条件'] = (reasons[0] if len(reasons) == 1 else
                                     '最初暂放：' + reasons[0] + '\n后续暂放：' + '\n'.join(reasons[1:]))
        elif self.reason:
            row['处置依据或接回条件'] = self.reason if full else _preview(self.reason,180)
        spoken, uncertain, acks = (self._playback_text() if full and self.history.playback
                                   else (self.played, self.partial, self.acknowledgment))
        if any(receipt.audience for receipt in self.history.playback.values()):
            records = self.delivered_expressions(full=full)
            if full or len(records) <= 3:
                row['已交付表达'] = records
            else:
                row['已交付表达'] = records[-3:]
                row['较早已交付表达省略数'] = len(records)-3
        else:
            if acks:
                row['已播的接话'] = acks
            if spoken:
                row['确认已播'] = spoken
        if uncertain:
            row['已开播但未确认播完'] = uncertain
        if self.waiters and not followups:
            row['等这份结果的追问'] = [f'{who}：{text if full else _preview(text, 180)}'
                                  for who, text, *_ in self.waiters.values()]
        if self.answered_waiters:
            row['此前已答到的追问人'] = list(self.answered_waiters)
        if self.remaining:
            row['仍需处理'] = self.remaining
        if self.coverage:
            row['快答交付'] = '等待播放回执'
        return row


class SlowWork:
    def __init__(self):
        self.by_key = {}
        self.current = {}
        self.sequence = 0
        self.highest_turn = 0
        self.review_sequence = 0
        self.reviewed = {}
        self.waiter_reviews = {}

    def active(self):
        return any(not work.closed for work in self.current.values())

    def revision_for(self, envelope):
        call = envelope.jev_calls[-1] if envelope.jev_calls else {}
        target = self.current.get(call.get('work_target'))
        sources = {u.input_id for u in envelope.current_utterances} or {envelope.input_id}
        if envelope.source == 'slow_revision':
            sources = set(call.get('input_ids') or (envelope.input_id,))
            if target and (sources != set(target.revised_by) or
                           call.get('revision_review', target.revision_review) != target.revision_review):
                return None
        versions = call.get('reviewed_work') or {}
        if (target and not target.closed and target.disposition == 'revise'
                and versions.get(target.ref, target.version) == target.version
                and sources.intersection(target.revised_by)):
            return target
        return None

    def open(self, key, envelope):
        self.expire_stale_holds()
        call = envelope.jev_calls[-1] if envelope.jev_calls else {}
        target = call.get('work_target')
        source_ids = tuple(u.input_id for u in envelope.current_utterances) or (envelope.input_id,)
        previous = self.revision_for(envelope)
        rows = envelope.current_utterances
        if len(rows) > 1:
            words = ' / '.join(f'{u.speaker.label}：{u.text}' for u in rows)
        else:
            words = rows[0].text if rows else envelope.text or envelope.wake_context
        recipient = envelope.speaker.label or '当前交谈者'
        owner = envelope.speaker.object_id
        question = words
        if target:
            if previous is None or previous.pending or previous.revision_paused:
                return None
            ref, version = previous.ref, previous.version + 1
            previous.closed = True
            question, recipient, owner = previous.question, previous.recipient, previous.owner
            if previous.delivered and previous.reply_waiters:
                who, _, *identity = previous.waiters[previous.reply_waiters[0]]
                recipient, owner = who, (identity[0] if identity else '')
            if envelope.source == 'slow_revision':
                source_ids = previous.revised_by
            elif rows:
                previous.history.additions.update((u.input_id, f'{u.speaker.label}：{u.text}') for u in rows)
            elif words:
                previous.history.additions[envelope.input_id] = f'{envelope.speaker.label}：{words}'
        else:
            self.sequence += 1
            ref, version = 'W' + str(self.sequence), 1
        # The JEV read receipt is a real entry version, even if the slow model later reads a newer field.
        field_version = call.get('situation_read_version')
        work = SlowAnswer(
            ref, version, key, question, recipient, owner, source_ids, field_version,
            origin_source=previous.origin_source if previous else str(getattr(envelope, 'source', '') or ''),
        )
        if previous:
            work.history = previous.history
            work.played = previous.played
            work.partial = previous.partial
            work.acknowledgment = previous.acknowledgment
            work.waiters = previous.waiters.copy()
            work.waiter_sources = previous.waiter_sources.copy()
            work.deferred_waiters = previous.deferred_waiters.copy()
            work.audience_revision = bool(previous.delivered and work.reply_waiters)
            if (call.get('mode') == 'combined' and call.get('judged')
                    and call.get('route') == 'main' and call.get('interaction') == 'direct'
                    and len(rows) == 1 and not envelope.overlap and not rows[0].overlap
                    and tuple(call.get('input_ids') or ()) == source_ids
                    and (call.get('work_links') or {}).get('I1') == target):
                work.track_unassigned(rows[0])
            work.remaining = previous.remaining
            work.needs_coverage_review = previous.needs_coverage_review
            work.last_decision = 'revise'
            work.reason = work.revision_reason = previous.revision_reason
        else:
            work.history.original_recipient = recipient
            method = getattr(envelope.speaker, 'method', '')
            if (getattr(envelope.speaker, 'status', '') == 'recognized' and method
                    and method not in {'unassigned_audio', 'unidentified', 'voice_scene', 'visual_scene'}):
                work.history.confirmed_owner = owner
            if rows:
                work.history.origins.update((u.input_id, u.text) for u in rows)
            else:
                work.history.origins[envelope.input_id] = words
        self.highest_turn = max(self.highest_turn, key[1])
        self.by_key[key] = self.current[ref] = work
        # Closed, delivery-complete items do not participate in later judgment.
        for old in list(self.by_key.values()):
            if len(self.by_key) <= 64:
                break
            if old.closed and not old.pending:
                self.by_key.pop(old.key)
                if self.current.get(old.ref) is old:
                    self.current.pop(old.ref)
        return work

    def begin_review(self, input_ids, *, force=False):
        # A busy session may never be idle for periodic cleanup. Retire expired
        # holds before a new review ticket would temporarily protect them.
        self.expire_stale_holds()
        ids = tuple(i for i in input_ids if i)
        for iid in ids:
            if iid in self.reviewed and not force:
                continue
            if force:
                self.waiter_reviews.pop(iid, None)
            self.review_sequence += 1
            captured = False
            for work in self.current.values():
                if not work.closed and (force or iid not in work.source_ids):
                    work.pending[iid] = self.review_sequence
                    if force and work.coverage and iid in work.coverage.sources:
                        self._revoke_coverage(work)
                    captured = True
            if captured:
                self.reviewed[iid] = self.review_sequence
        if len(self.reviewed) > 256:
            active_ids = set(self.waiter_reviews) | {iid for work in self.current.values() if not work.closed
                                                    for iid in (*work.pending, *work.waiters)}
            for iid in list(self.reviewed):
                if len(self.reviewed) <= 256:
                    break
                if iid not in active_ids:
                    del self.reviewed[iid]
        return self.material(ids)

    def withdraw_pending(self, ticket):
        """Retire only the captured inputs, without inventing a keep/hold decision."""
        removed = False
        for work in self.current.values():
            for iid, serial in ticket.items():
                if work.pending.get(iid) == serial:
                    del work.pending[iid]
                    removed = True
        return removed

    def material(self, input_ids):
        ids = set(input_ids)
        return {work.ref: work.card() for work in self.current.values()
                if not work.closed and ids.intersection(work.pending)}

    def ticket(self, input_ids):
        return {iid: self.reviewed[iid] for iid in input_ids if iid in self.reviewed}

    def settle(self, input_ids, updates, *, clear_missing=False, reason='', evidence='', ticket=None,
               links=None, inputs=None, coverage=None, claim_id=None, utterances=None):
        ids = set(input_ids)
        applied = []
        superseded = False
        for work in tuple(self.by_key.values()):
            covered = [iid for iid in work.pending if iid in ids]
            if not covered:
                continue
            if ticket is not None and any(ticket.get(iid) != work.pending[iid] for iid in covered):
                superseded = True
                continue
            arrivals = {iid: work.pending.pop(iid) for iid in covered}
            serial = max(arrivals.values())
            if work.closed or self.current.get(work.ref) is not work:
                superseded = True
                continue
            action = updates.get(work.ref)
            linked = []
            # Each utterance owns its own wait. A later, unrelated ticket can change this
            # work's disposition without consuming the earlier utterance's obligation.
            if links is not None and action:
                for iid in covered:
                    work.deferred_waiters.discard(iid)
                    if links.get(iid) == work.ref and (inputs or {}).get(iid):
                        if (action in ('keep', 'hold') and len(ids) == 1 and iid not in work.waiters
                                and iid in (utterances or {})):
                            work.track_unassigned(utterances[iid])
                        work.waiters[iid] = inputs[iid]
                        if iid in (utterances or {}):
                            work.waiter_sources[iid] = utterances[iid]
                        linked.append(iid)
                    elif links.get(iid) != work.ref:
                        work.waiters.pop(iid, None)
                        work.waiter_sources.pop(iid, None)
            if action in ('keep', 'hold') and linked and (work.delivered or work.delivery_evidence):
                # Playback may have finished before the fast decision linked this
                # input. The source still owns its receipt even if a newer input
                # has already decided the W's disposition.
                heard = [iid for iid in linked if arrivals[iid] <= work.delivery_review]
                if work.delivered:
                    work.defer_unknown_followups(work.delivered_to, work.last_receipt_key, heard)
                self._settle_recipients(work, work.delivered_to, heard)
            linked_waiter = any(i in work.waiters and i not in work.deferred_waiters for i in linked)
            # A later keep cannot rehabilitate an invalid premise. Conversely an older keep
            # or pause cannot override a newer decision. Decisions never transfer to a new version.
            if serial < work.last_review:
                superseded = True
                if action not in ('end', 'revise') or serial < work.revision_review:
                    if work.delivered and linked_waiter and work.disposition != 'revise' and not work.coverage:
                        self._revise_for_recipients(work)
                        work.resume_after_review = True
                    self._finish_if_ready(work)
                    applied.append(work)
                    continue
            elif any(n > serial for n in work.pending.values()) and action not in ('end','revise'):
                superseded = True
                continue
            work.last_review = max(serial, work.last_review)
            if not action and clear_missing:
                self._finish_if_ready(work)
                applied.append(work)
                continue
            if action not in {'keep', 'hold', 'revise', 'end'}:
                action = 'hold'
            supplied = False
            if updates.get(work.ref):
                for iid in covered:
                    if iid in (inputs or {}):
                        label, words, *_ = inputs[iid]
                        supplied = True
                        if (action == 'revise' or iid in work.history.additions or
                                iid in work.history.origins and words != work.history.origins[iid]):
                            work.history.additions[iid] = f'{label}：{words}'
            work.last_decision = action
            work.reason = str(reason or '')
            if action == 'hold':
                if work.reason:
                    sources = frozenset(covered)
                    for earlier in tuple(work.hold_reasons):
                        if sources != earlier and not sources.isdisjoint(earlier):
                            del work.hold_reasons[earlier]
                    work.hold_reasons[sources] = work.reason
            else:
                work.hold_reasons.clear()
            if work.disposition == 'revise':
                # This input can postpone or release the replacement, never the old answer itself.
                work.revision_paused = action == 'hold'
                work.phase = '新版待重新核对' if work.revision_paused else '已登记修订，等待新版'
            if work.disposition != 'revise' or action in ('revise', 'end'):
                work.disposition = action
            # Age suspended revisions too. A keep on a finished task cannot
            # resume its player. Only new obligations renew that hold.
            if action == 'hold':
                work.held_since = work.held_since or monotonic()
            elif action != 'keep' or linked or not (work.calculation_done and work.output_done):
                work.held_since = None
            if action == 'revise':
                self._revoke_coverage(work)
                work.revision_reason = work.reason
                if not supplied and (evidence or reason):
                    source = covered[0] if len(covered) == 1 else tuple(covered)
                    work.history.additions[source] = evidence or reason
                work.revised_by = tuple(covered)
                work.phase = '已登记修订，等待新版'
                work.revision_review = serial
            if action == 'end':
                self._revoke_coverage(work)
                work.closed = True
            offer = (coverage or {}).get(work.ref) or {}
            if (claim_id and (not work.delivered or work.waiters) and offer.get('scope') in ('full', 'partial')
                    and work.disposition in ('keep', 'hold')):
                self._revoke_coverage(work)
                work.coverage = QuickCoverage(claim_id, tuple(covered), offer['scope'],
                                              str(offer.get('remaining') or ''), serial)
            if (work.delivered and linked_waiter and action in ('hold', 'keep')
                    and work.disposition != 'revise' and not work.coverage):
                self._revise_for_recipients(work)
                work.resume_after_review = True
            elif (work.failed and work.calculation_done and work.output_done and not work.delivered
                    and work.disposition != 'revise' and not work.coverage
                    and (action == 'keep' or (action == 'hold' and linked))):
                # A failed turn has no running calculation left; keeping or linking
                # new user utterances to it would deadlock the session forever.
                self._revise_for_recipients(work)
                work.resume_after_review = True
            self._finish_if_ready(work)
            applied.append(work)
        if coverage and claim_id:
            reserved = self.claim_works(claim_id)
            if superseded or {work.ref for work in reserved} != set(coverage):
                if reserved:
                    self._revoke_coverage(reserved[0])
                    for work in reserved:
                        self._finish_if_ready(work)
                superseded = True
        return applied, bool(applied) and not superseded

    def claim_works(self, claim_id):
        return tuple(work for work in self.current.values()
                     if not work.closed and work.coverage and work.coverage.claim_id == claim_id)

    def claim_state(self, claim_id):
        works = self.claim_works(claim_id)
        if not works:
            return 'stale'
        if any(work.pending or (work.last_review > work.coverage.review and work.disposition == 'hold')
               for work in works):
            return 'waiting'
        return 'ready'

    def _revoke_coverage(self, work):
        # A single spoken expression can address more than one purpose. Invalidating
        # any part revokes permission to broadcast that whole expression.
        if work.coverage:
            for target in self.claim_works(work.coverage.claim_id):
                target.coverage = None
                if target is not work:
                    self._finish_if_ready(target)

    def _settle_recipients(self, work, recipients, sources):
        # The original purpose can be an action directed to a third person.
        # Explicit waiters, in contrast, each requested a result for themselves.
        for iid in sources:
            if iid in work.deferred_waiters:
                continue
            label, work_text, *identity = work.waiters[iid]
            owner = identity[0] if identity else work.owner if label == work.recipient else ''
            if recipients is None or (owner and owner in recipients) or (not identity and label == '现场'):
                del work.waiters[iid]
                source = work.waiter_sources.pop(iid, None)
                if source is not None or label != '现场':
                    self.waiter_reviews[iid] = WaiterReview(work, iid, self.reviewed.get(iid, 0), label,
                        work_text, owner, source, work.delivery_evidence)

    def _revise_for_recipients(self, work):
        if work.delivered and work.waiters and not work.reply_waiters:
            work.disposition = 'hold'
            work.held_since = work.held_since or monotonic()
            work.phase = '已交付原委托人，追问者身份待核'
            return work
        work.remaining = '向仍在等答的人交代原问题的结果，已有交付按受话人保留。'
        work.revision_paused = work.disposition == 'hold'
        work.disposition = work.last_decision = 'revise'
        if not work.revision_paused:
            work.held_since = None
        work.revision_reason = work.reason = work.remaining
        work.revised_by = work.reply_waiters or tuple(work.waiters)
        work.phase = '部分受话人已得到答复，等待续办'
        work.revision_review = work.last_review
        return work

    def _after_delivery(self, work, recipients, receipt_key, records=None, *, remaining=''):
        waiting_before = len(work.waiters)
        work.delivered = True
        work.delivered_to = None if recipients is None else frozenset(recipients)
        work.delivery_review = self.review_sequence
        work.last_receipt_key = receipt_key
        if records is not None:
            work.delivery_evidence = tuple((r['text'], tuple(r['recipients'])) for r in records)
        else:
            receipt = work.history.playback.get(receipt_key)
            work.delivery_evidence = (receipt.audience or ((receipt.text, ()),)) if receipt and receipt.text else ()
        self._settle_recipients(work, work.delivered_to, tuple(work.waiters))
        if remaining:
            work.delivered = False
            work.disposition = work.last_decision = 'hold'
            work.held_since = work.held_since or monotonic()
            work.reason = work.remaining = remaining
            work.hold_reasons[frozenset(work.source_ids)] = remaining
            work.phase = '当前答复已交付，余项等待新材料'
            return work
        if work.waiters:
            if work.audience_revision and len(work.waiters) == waiting_before:
                # The replacement still missed all its intended listeners. A fresh
                # semantic decision is needed before speaking again.
                work.disposition = 'hold'
                work.held_since = work.held_since or monotonic()
                work.phase = '仍未答到等候者，待重新核对'
                return work
            return self._revise_for_recipients(work)

    def coverage_receipt(self, claim_id, *, delivered=False, played='', partial='', recipients=None,
                         receipt_key=None):
        """Consume this quick expression's receipt once, on the exact versions it owns."""
        revisions = []
        for work in self.current.values():
            claim = work.coverage
            if work.closed or not claim or claim.claim_id != claim_id:
                continue
            work.coverage = None
            if not delivered and not (played or partial):
                self._finish_if_ready(work)
                continue
            expression = receipt_key if receipt_key is not None else ('quick', claim_id)
            work.note_playback(expression, played, partial)
            if delivered and claim.scope == 'full':
                rest = self._after_delivery(work, recipients, expression)
                if rest and rest.disposition == 'revise':
                    revisions.append(rest)
                elif not rest:
                    work.calculation_done = work.output_done = True
                    self._finish_if_ready(work)
                continue
            # A partially played replacement may have stopped before *any* of the
            # promised facts. Only the confirmed prefix can be taken as heard.
            work.remaining = claim.remaining if delivered else '核对原问题，只补足确认已播内容之外的目的'
            work.needs_coverage_review = True
            work.revision_paused = work.disposition == 'hold' and work.last_review > claim.review
            work.disposition = work.last_decision = 'revise'
            if not work.revision_paused:
                work.held_since = None
            work.revised_by = claim.sources
            work.revision_reason = work.reason = work.remaining
            work.revision_review = claim.review
            work.phase = '已登记修订，等待新版'
            revisions.append(work)
        return revisions

    def permits(self, key):
        work = self.by_key.get(key)
        if work is None:
            # A forgotten positive slow-turn key cannot regain permission through a late callback.
            return not (isinstance(key, tuple) and len(key) == 2
                        and isinstance(key[1], int) and 0 < key[1] <= self.highest_turn)
        return (not work.closed and not work.pending and work.coverage is None
                and work.disposition == 'keep')

    def expire_stale_holds(self, *, max_hold_s=STALE_HOLD_SECONDS, now=None):
        """Close aged held items so stale slow_work cannot block later independent replies."""
        now = monotonic() if now is None else now
        expired = []
        for work in list(self.current.values()):
            if work.closed or work.pending or work.coverage:
                continue
            if work.disposition == 'hold' or (work.disposition == 'revise' and work.revision_paused):
                if work.held_since is None:
                    work.held_since = now
                if now - work.held_since < max_hold_s:
                    continue
                work.closed = True
                work.phase = '旧暂放事项已过期自动关闭'
                expired.append(work)
        return expired

    def _finish_if_ready(self, work):
        if (work.closed or work.pending or work.coverage or work.disposition == 'revise'
                or not work.calculation_done or not work.output_done):
            return
        if work.waiters or ((work.remaining or work.failed or work.disposition == 'hold') and not work.delivered):
            work.disposition = 'hold'
            work.held_since = work.held_since or monotonic()
            work.phase = ('上次计算失败，已停止运行（须改用 revise 重办或 end 结束，不可继续 keep 干等）'
                          if (work.failed and not work.delivered) else '结果未交付，仍待处理')
            return work
        work.closed = True

    def finish(self, key, *, calculation=True, output=True, delivered=False, failed=False, recipients=None,
               receipt_key=None, records=None):
        work = self.by_key.get(key)
        if not work or work.closed or self.current.get(work.ref) is not work:
            return
        work.calculation_done |= calculation
        work.output_done |= output
        work.failed |= failed
        if delivered:
            work.candidate_reply = ''
            if work.disposition == 'revise' or receipt_key is not None and work.last_receipt_key == receipt_key:
                return
            self._revoke_coverage(work)
            remaining, work.after_delivery_remaining = work.after_delivery_remaining, ''
            if receipt_key is not None and records is None and not remaining:
                # Only a completed main answer to this exact input can pause
                # automatic retries. Do not assume the speaker was the owner.
                work.defer_unknown_followups(recipients, receipt_key, work.waiters)
            outstanding = self._after_delivery(work, recipients, receipt_key, records, remaining=remaining)
            if outstanding:
                return outstanding
        return self._finish_if_ready(work)
